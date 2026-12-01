import multiprocessing
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from provelume.google_contract import GOOGLE_CAPABILITY_SCOPES, GoogleAdapterError
from provelume.google_credentials import (
    GoogleCredentialError,
    GoogleCredentialVault,
    delete_google_grant,
)
from provelume.google_oauth import TOKEN_ENDPOINT, GoogleConnectionError, resolve_google_credential

SLOT = "google_grant_0123456789abcdef0123456789abcdef"


class SyntheticVault(GoogleCredentialVault):
    """Exercise the system vault's lock and conditional update over disposable bytes."""

    def _grant_lock_path(self):
        if os.name == "nt":
            return super()._grant_lock_path()
        home = SimpleNamespace(pw_dir=str(self.windows_root))
        with patch("pwd.getpwuid", return_value=home):
            return super()._grant_lock_path()

    def _access(self, slot, action, value=None):
        path = self.windows_root / f"{slot}.fixture"
        if action == "read":
            return path.read_text("utf-8") if path.exists() else None
        if action == "write":
            path.write_text(value, "utf-8")
        else:
            path.unlink(missing_ok=True)


def _credential():
    return {
        "expires_at": 0, "access_token": "fixture-old", "refresh_token": "fixture-first",
        "capability": "calendar", "scopes": list(GOOGLE_CAPABILITY_SCOPES["calendar"]),
        "client": {"client_id": "fixture-id", "client_secret": "fixture-secret"},
    }


@pytest.mark.parametrize(
    "change", ["delete", "replace", "denied-after-delete", "denied-after-rotation", "unchanged"]
)
def test_refresh_only_rotates_the_same_existing_grant(tmp_path, change):
    first = SyntheticVault(windows_root=tmp_path, forbidden_root=tmp_path / "instance-a")
    second = SyntheticVault(windows_root=tmp_path, forbidden_root=tmp_path / "instance-b")
    initial = _credential()
    replacement = {**initial, "refresh_token": "fixture-new-owner"}
    first.write(SLOT, initial)
    observed = []

    class Transport:
        def request(self, endpoint, *, fields):
            assert observed == ["before"]
            observed.append("request")
            assert endpoint == TOKEN_ENDPOINT
            assert fields["refresh_token"] == initial["refresh_token"]
            if change in {"delete", "denied-after-delete"}:
                second.delete(SLOT)
            elif change in {"replace", "denied-after-rotation"}:
                second.write(SLOT, replacement)
            if change in {"denied-after-delete", "denied-after-rotation"}:
                raise GoogleConnectionError("google_reconnect_required")
            return {
                "access_token": "fixture-updated", "refresh_token": "fixture-rotated",
                "expires_in": 900, "token_type": "Bearer",
            }

    ref = {"name": SLOT, "kind": "system_keyring"}
    options = {
        "vault": first,
        "transport": Transport(),
        "before_refresh": lambda: observed.append("before"),
    }
    if change == "unchanged":
        assert resolve_google_credential(ref, **options) == "fixture-updated"
        stored = second.read(SLOT)
        assert stored["refresh_token"] == "fixture-rotated"
        assert stored["access_token"] == "fixture-updated"
        assert stored["client"] == initial["client"]
        assert resolve_google_credential(ref, **options) == "fixture-updated"
    else:
        with pytest.raises(GoogleAdapterError) as error:
            resolve_google_credential(ref, **options)
        assert error.value.code == "google_input_changed"
        assert second.read(SLOT) == (None if change in {"delete", "denied-after-delete"}
                                     else replacement)
    assert first._grant_lock_path().read_bytes() == b""
    assert observed == ["before", "request"]


def _competing_mutations(root, channel):
    from provelume import instance_lifecycle

    vault = SyntheticVault(windows_root=Path(root), forbidden_root=Path(root) / "instance-b")
    acquire = instance_lifecycle._acquire_os_lock
    signalled = False

    def observe_acquisition(descriptor):
        nonlocal signalled
        try:
            acquire(descriptor)
        except instance_lifecycle.InstanceLifecycleBusy:
            if not signalled:
                channel.send("contended")
                signalled = True
            raise

    with channel, patch.object(instance_lifecycle, "_acquire_os_lock", observe_acquisition):
        for action in ("write", "replace", "delete"):
            assert channel.recv() == action
            signalled = False
            if action == "write":
                vault.write(SLOT, {"version": 1})
            elif action == "replace":
                assert vault.replace_if_unchanged(SLOT, {"version": 1}, {"version": 2})
            else:
                vault.delete(SLOT)
            channel.send("done")


def test_grant_mutations_in_a_second_process_share_the_lock(tmp_path):
    vault = SyntheticVault(windows_root=tmp_path, forbidden_root=tmp_path / "instance-a")
    context = multiprocessing.get_context("spawn")
    reader, writer = context.Pipe()
    process = context.Process(target=_competing_mutations, args=(str(tmp_path), writer))
    process.start()
    writer.close()
    try:
        with reader:
            for action, expected in (("write", None), ("replace", {"version": 1}),
                                     ("delete", {"version": 2})):
                with vault._hold_grants():
                    reader.send(action)
                    assert reader.poll(30) and reader.recv() == "contended"
                    assert vault.read(SLOT) == expected
                assert reader.poll(30) and reader.recv() == "done"
        process.join(30)
        assert process.exitcode == 0
        assert vault.read(SLOT) is None
        assert not vault.replace_if_unchanged(SLOT, {"version": 2}, {"version": 3})
        assert vault._grant_lock_path().read_bytes() == b""
    finally:
        if process.is_alive():
            process.terminate()
            process.join(10)
        process.close()


def test_grant_cleanup_rejects_configuration_slots(tmp_path):
    vault = SyntheticVault(windows_root=tmp_path)
    vault.write("google_client", {"version": 1})
    with pytest.raises(GoogleCredentialError):
        delete_google_grant(vault, "google_client")
    assert vault.read("google_client") == {"version": 1}
