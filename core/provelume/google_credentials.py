from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import sys
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from typing import Any
from uuid import uuid4


class GoogleCredentialError(ValueError):
    """Closed diagnostic; backend exceptions and secret material never escape."""


_SLOT = re.compile(r"google_[a-z0-9_]{1,160}\Z")
MAX_SECRET_BYTES = 16 * 1024
_INJECTED_GRANT_LOCK = Lock()
_OBSERVED_GRANT = ContextVar("google_observed_grant", default=None)


def _grant_digest(record):
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).digest()


class _ObservedGrant:
    """Version of the last device grant actually used by this operation."""

    def __init__(self):
        self.vault = None

    @contextmanager
    def if_current(self):
        if self.vault is None:
            # A legacy external reference or adapter can authorize without this vault.
            yield True
            return
        if callable(getattr(self.vault, "replace_if_unchanged", None)):
            hold = getattr(self.vault, "_hold_grants", None)
            if not callable(hold):
                # A custom CAS backend must expose the same guard for a dependent write.
                yield False
                return
            guard = hold()
        else:
            guard = _INJECTED_GRANT_LOCK
        with guard:
            yield _grant_digest(self.vault.read(self.slot)) == self.digest


@contextmanager
def observe_google_grant():
    observation = _ObservedGrant()
    token = _OBSERVED_GRANT.set(observation)
    try:
        yield observation
    finally:
        _OBSERVED_GRANT.reset(token)


def note_google_grant(vault, slot, record):
    observation = _OBSERVED_GRANT.get()
    if observation is not None:
        observation.vault = vault
        observation.slot = slot
        observation.digest = _grant_digest(record)


def _is_grant(slot: str) -> bool:
    return (
        isinstance(slot, str) and slot.startswith("google_grant_") and bool(_SLOT.fullmatch(slot))
    )


def _check_grant(slot: str) -> None:
    if not _is_grant(slot):
        raise GoogleCredentialError("google_secure_store_unavailable")


def _injected_grant_lock(vault):
    # Durable backends implement their own conditional update and coordinate
    # it with write/delete. Legacy injected in-memory backends share this mutex.
    if callable(getattr(vault, "replace_if_unchanged", None)):
        return nullcontext()
    return _INJECTED_GRANT_LOCK


def write_google_grant(vault, slot: str, value: dict[str, Any]) -> None:
    _check_grant(slot)
    with _injected_grant_lock(vault):
        vault.write(slot, value)


def delete_google_grant(vault, slot: str) -> None:
    _check_grant(slot)
    with _injected_grant_lock(vault):
        vault.delete(slot)


def replace_google_grant(vault, slot: str, expected: dict, value: dict) -> bool:
    _check_grant(slot)
    replace = getattr(vault, "replace_if_unchanged", None)
    if callable(replace):
        return replace(slot, expected, value) is True
    with _INJECTED_GRANT_LOCK:
        current = vault.read(slot)
        if current is None or current != expected:
            return False
        vault.write(slot, value)
        return True


def _dpapi(value: bytes, *, decrypt: bool = False) -> bytes:
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
    source = Blob(len(value), buffer)
    target = Blob()
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    function = library.CryptUnprotectData if decrypt else library.CryptProtectData
    function.argtypes = [
        ctypes.POINTER(Blob),
        ctypes.c_void_p,
        ctypes.POINTER(Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(Blob),
    ]
    function.restype = wintypes.BOOL
    # UI forbidden; current Windows user scope, never CRYPTPROTECT_LOCAL_MACHINE.
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise GoogleCredentialError("google_secure_store_unavailable")
    try:
        if target.size > MAX_SECRET_BYTES * 2:
            raise GoogleCredentialError("google_secure_store_unavailable")
        return ctypes.string_at(target.data, target.size)
    finally:
        free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        free(target.data)


class GoogleCredentialVault:
    """User-owned system storage outside every Instance; no plaintext fallback.

    Windows uses current-user DPAPI without a Python or shell subprocess. Other
    platforms instantiate the supported OS keyring backend directly, so an
    installed plaintext or null plugin cannot silently become the secret store.
    Construction and status-page reads never unlock or read the vault.
    """

    def __init__(self, *, windows_root: Path | None = None, forbidden_root: Path | None = None,
                 namespace: str = "google"):
        if namespace not in {"google", "productivity", "mirror"}:
            raise GoogleCredentialError("google_secure_store_unavailable")
        self.namespace = namespace
        self.windows_root = windows_root
        self.forbidden_root = forbidden_root

    def _path(self, slot: str) -> Path:
        root = self.windows_root
        if root is None:
            local = os.environ.get("LOCALAPPDATA")
            if not local or not Path(local).is_absolute():
                raise GoogleCredentialError("google_secure_store_unavailable")
            root = Path(local) / "Provelume" / (self.namespace.capitalize() + "Credentials")
        if not root.is_absolute() or any(
            p.is_symlink() or p.is_junction() for p in (root, *root.parents)
        ):
            raise GoogleCredentialError("google_secure_store_unavailable")
        if self.forbidden_root and root.resolve().is_relative_to(self.forbidden_root.resolve()):
            raise GoogleCredentialError("google_secure_store_unavailable")
        path = root / f"{slot}.dpapi"
        if path.is_symlink():
            raise GoogleCredentialError("google_secure_store_unavailable")
        return path

    @staticmethod
    def _backend():
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
        else:
            from keyring.backends.SecretService import Keyring
        return Keyring()

    def _grant_lock_path(self) -> Path:
        if os.name == "nt":
            # The physical DPAPI directory identifies the current user's vault.
            root = self._path("google_coordination").parent
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            return root / "grants.lock"
        # Keyring entries belong to the OS user independently of the Instance
        # and of HOME/XDG overrides in individual launcher environments.
        import pwd

        root = Path(pwd.getpwuid(os.geteuid()).pw_dir)
        if not root.is_absolute():
            raise GoogleCredentialError("google_secure_store_unavailable")
        return root / ".provelume-google-grants.lock"

    @contextmanager
    def _hold_grants(self):
        from .instance_lifecycle import InstanceLifecycleBusy, _acquire_os_lock
        from .maintenance_local_files import MaintenanceTargetError, open_local_lock

        try:
            path = self._grant_lock_path()
            if self.forbidden_root and path.resolve().is_relative_to(
                self.forbidden_root.resolve()
            ):
                raise GoogleCredentialError("google_secure_store_unavailable")
            with open_local_lock(path) as descriptor:
                info = os.fstat(descriptor)
                if info.st_nlink != 1 or (os.name != "nt" and info.st_uid != os.geteuid()):
                    raise GoogleCredentialError("google_secure_store_unavailable")
                deadline = monotonic() + 2
                while True:
                    try:
                        _acquire_os_lock(descriptor)
                        break
                    except InstanceLifecycleBusy:
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise
                        sleep(min(0.025, remaining))
                        if monotonic() >= deadline:
                            raise
                # Closing this descriptor releases the lock, including on error.
                yield
        except (OSError, KeyError, MaintenanceTargetError, InstanceLifecycleBusy):
            raise GoogleCredentialError("google_secure_store_unavailable") from None

    def _access(self, slot: str, action: str, value: str | None = None) -> str | None:
        if not isinstance(slot, str) or not re.fullmatch(
            self.namespace + r"_[a-z0-9_]{1,160}", slot
        ):
            raise GoogleCredentialError("google_secure_store_unavailable")
        try:
            if os.name != "nt":
                backend = self._backend()
                if action == "read":
                    return backend.get_password("provelume." + self.namespace, slot)
                if action == "write":
                    backend.set_password("provelume." + self.namespace, slot, value)
                elif backend.get_password("provelume." + self.namespace, slot) is not None:
                    backend.delete_password("provelume." + self.namespace, slot)
                return None
            path = self._path(slot)
            if action == "read":
                if not path.exists():
                    return None
                with path.open("rb") as handle:
                    raw = handle.read(MAX_SECRET_BYTES * 2 + 1)
                if len(raw) > MAX_SECRET_BYTES * 2:
                    raise GoogleCredentialError("google_secure_store_unavailable")
                return _dpapi(raw, decrypt=True).decode("utf-8")
            if action == "delete":
                path.unlink(missing_ok=True)
                return None
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f"{slot}.{uuid4().hex}.tmp")
            try:
                with temporary.open("xb") as handle:
                    handle.write(_dpapi(value.encode("utf-8")))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            return None
        except Exception:
            raise GoogleCredentialError("google_secure_store_unavailable") from None

    def read(self, slot: str) -> dict[str, Any] | None:
        raw = self._access(slot, "read")
        if raw is None:
            return None
        try:
            if len(raw.encode("utf-8")) > MAX_SECRET_BYTES:
                raise ValueError
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (ValueError, UnicodeError):
            raise GoogleCredentialError("google_secure_store_unavailable") from None

    def write(self, slot: str, value: dict[str, Any]) -> None:
        with self._hold_grants() if _is_grant(slot) else nullcontext():
            self._write(slot, value)

    def _write(self, slot: str, value: dict[str, Any]) -> None:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if len(raw.encode("utf-8")) > MAX_SECRET_BYTES:
            raise GoogleCredentialError("google_secure_store_unavailable")
        self._access(slot, "write", raw)

    def delete(self, slot: str) -> None:
        with self._hold_grants() if _is_grant(slot) else nullcontext():
            self._access(slot, "delete")

    def replace_if_unchanged(self, slot: str, expected: dict, value: dict) -> bool:
        _check_grant(slot)
        with self._hold_grants():
            current = self.read(slot)
            if current is None or current != expected:
                return False
            self._write(slot, value)
            return True


def write_windows_credential_smoke(output: Path) -> bool:
    """Explicit packaged-platform qualification with disposable synthetic material only."""
    from tempfile import TemporaryDirectory

    from .build_info import current_build_info

    evidence = {
        "schema_version": 1,
        "status": "FAIL",
        "checks": {},
        "exact_head": current_build_info().get("commit"),
        "frozen_executable": bool(getattr(sys, "frozen", False)),
        "network_used": False,
        "private_content_logged": False,
        "real_google_qualified": False,
    }
    try:
        if os.name != "nt":
            raise GoogleCredentialError("google_secure_store_unavailable")
        with TemporaryDirectory(prefix="provelume-google-vault-") as temporary:
            root = Path(temporary) / "credentials"
            vault = GoogleCredentialVault(windows_root=root)
            slot = "google_synthetic_smoke"
            value = {
                "access_token": "synthetic-smoke-access",
                "refresh_token": "synthetic-smoke-refresh",
            }
            vault.write(slot, value)
            encrypted = (root / f"{slot}.dpapi").read_bytes()
            if b"synthetic-smoke" in encrypted:
                raise GoogleCredentialError("google_secure_store_unavailable")
            evidence["checks"]["encrypted_outside_instance"] = "PASS"
            if GoogleCredentialVault(windows_root=root).read(slot) != value:
                raise GoogleCredentialError("google_secure_store_unavailable")
            evidence["checks"]["reopened_current_user"] = "PASS"
            (root / f"{slot}.dpapi").write_bytes(encrypted[:-20] + b"tampered")
            try:
                vault.read(slot)
            except GoogleCredentialError:
                evidence["checks"]["tamper_rejected"] = "PASS"
            else:
                raise GoogleCredentialError("google_secure_store_unavailable")
            vault.delete(slot)
            if vault.read(slot) is not None:
                raise GoogleCredentialError("google_secure_store_unavailable")
            evidence["checks"]["credential_deleted"] = "PASS"
        evidence["status"] = "PASS"
    except Exception:
        evidence["failure_code"] = "google_packaged_credential_store_failed"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(evidence, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return evidence["status"] == "PASS"
