from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import time
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from .domain import (
    Acquisition,
    ConnectorDefinition,
    ConnectorInstance,
    ConnectorSource,
    DerivedArtifact,
    Document,
    DocumentClassification,
    DocumentDisposition,
    DocumentVersion,
    EmailAttachmentEvidence,
    EmailMessageEvidence,
    EmailMessageObservation,
    HierarchyNode,
    Original,
    ProvenanceEdge,
    Source,
    as_record,
)
from .instance_schema import (
    CURRENT_INSTANCE_SCHEMA_VERSION,
    build_instance_manifest,
    manifest_validation_errors,
)
from .knowledge_object_contract import OBJECT_CANONICAL_KINDS
from .ocr_contract import default_ocr_config, ocr_settings_from_config
from .paths import (
    long_path_for_io,
    native_path,
    portable_config_path,
    resolve_config_path,
    safe_instance_path,
)


def replace_file(source: str | Path, target: str | Path) -> None:
    """Atomically replace a validated path, including long Windows destinations."""
    source, target = native_path(source), native_path(target)
    deadline = time.monotonic() + 0.2
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            # Short-lived CRT readers (including another process) can deny a
            # Windows rename. Retry only the same atomic rename, never the
            # surrounding operation, and retain the original error when bounded
            # waiting cannot resolve it. No permissions or writer locks change.
            remaining = deadline - time.monotonic()
            if os.name != "nt" or getattr(exc, "winerror", None) not in {5, 32} or remaining <= 0:
                raise
            time.sleep(min(0.01, remaining))


@lru_cache(maxsize=1)
def _windows_snapshot_api():
    """Bind immutable OS entrypoints once; never retain a file or its contents."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


def _windows_snapshot_bytes(path: Path) -> bytes:
    """Share existing DELETE access and close one snapshot before decoding."""
    import ctypes
    import msvcrt

    kernel = _windows_snapshot_api()
    # GENERIC_READ; share READ/WRITE/DELETE, including an already-open writer's
    # DELETE access. MoveFileEx can still deny replacement until this closes;
    # the writer retains its existing bound and genuine errors propagate.
    # OPEN_EXISTING and non-inheritable handles grant no write/create access.
    handle = kernel.CreateFileW(str(native_path(path)), 0x80000000, 7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    # Keep one descriptor owner even if io.open closes a partial wrapper before
    # raising: wrapper cleanup must not close a descriptor this finally owns.
    try:
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(descriptor)


def read_json_snapshot(path: Path) -> Any:
    """Close the snapshot before parsing, so a UI read does not pin a journal file.

    Writers publish complete files by atomic replacement. Reading the bytes from
    one handle retains the old or new complete snapshot, without holding a Windows
    CRT handle during decoding/validation or taking the journal mutation lock.
    """
    payload = (_windows_snapshot_bytes(path) if os.name == "nt"
               else native_path(path).read_bytes())
    return json.loads(payload.decode("utf-8"))


SCHEMA_VERSION = CURRENT_INSTANCE_SCHEMA_VERSION
REQUIRED_CANONICAL_KINDS = (
    "sources",
    "acquisitions",
    "originals",
    "documents",
    "versions",
    "provenance",
)
ADDITIVE_CANONICAL_KINDS = (
    "hierarchy",
    "classifications",
    "dispositions",
    "connector-definitions",
    "connector-instances",
    "email-messages",
    "email-observations",
    "email-attachments",
    "google-gmail-observations",
    "google-drive-files",
    "google-drive-revisions",
    "transcript-revisions",
    "qualification-decisions",
    "review-origins",
)
CANONICAL_KINDS = REQUIRED_CANONICAL_KINDS + ADDITIVE_CANONICAL_KINDS + OBJECT_CANONICAL_KINDS


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class InstancePaths:
    root: Path

    @property
    def config(self) -> Path:
        return self.root / "provelume.yml"

    @property
    def manifest(self) -> Path:
        return self.root / "instance-manifest.json"

    @property
    def originals(self) -> Path:
        return self.root / "originals"

    @property
    def knowledge(self) -> Path:
        return self.root / "knowledge"

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def indexes(self) -> Path:
        return self.root / "indexes"

    @property
    def library(self) -> Path:
        return self.root / "library"

    @property
    def migration_receipts(self) -> Path:
        return self.state / "migrations" / "receipts"

    @property
    def lifecycle_recovery_receipts(self) -> Path:
        return self.state / "lifecycle" / "recovery-receipts"

    def canonical_dir(self, kind: str) -> Path:
        return self.knowledge / kind

    @property
    def derived_artifacts(self) -> Path:
        return self.state / "derived" / "artifacts"

    @property
    def derived_text(self) -> Path:
        return self.state / "derived" / "text"

    @property
    def derived_provenance(self) -> Path:
        return self.state / "derived" / "provenance"


class _ConfigBuffer(io.BytesIO):
    def __init__(self, payload: bytes, name: str):
        super().__init__(payload)
        self.name = name


def validate_instance_name(value: str) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > 120
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise ValueError("Instance name must contain 1 to 120 characters without controls")
    return value.strip()


class InstanceStore:
    def __init__(self, root: Path | str):
        self.paths = InstancePaths(Path(root).expanduser().resolve())
        self._open_preparation: dict[str, Any] | None = None
        self._config_decoding: tuple[bytes, dict[str, Any]] | None = None

    @classmethod
    def initialise(
        cls,
        root: Path | str,
        *,
        name: str = "Provelume Instance",
    ) -> InstanceStore:
        store = cls(root)
        existing = store.paths.config.exists()
        if existing:
            return cls.open(root)
        name = validate_instance_name(name)
        store.paths.root.mkdir(parents=True, exist_ok=True)
        for path in (
            store.paths.originals,
            store.paths.indexes,
            store.paths.state,
            store.paths.derived_artifacts,
            store.paths.derived_text,
            store.paths.derived_provenance,
        ):
            path.mkdir(parents=True, exist_ok=True)
        for kind in CANONICAL_KINDS:
            store.paths.canonical_dir(kind).mkdir(parents=True, exist_ok=True)
        if not existing:
            created_at = utc_now()
            config = {
                "schema_version": SCHEMA_VERSION,
                "instance": {
                    "id": f"inst_{uuid4().hex}",
                    "name": name,
                    "created_at": created_at,
                },
                "ui": {"language": "en"},
                "network": {"external_access": False, "update_checks": False},
                "ocr": default_ocr_config(),
                "sources": {},
            }
            store._atomic_text(
                store.paths.config,
                yaml.safe_dump(config, sort_keys=False),
            )
            store._atomic_json(
                store.paths.manifest,
                build_instance_manifest(config),
            )
        store.validate()
        return store

    @classmethod
    def open(cls, root: Path | str) -> InstanceStore:
        store = cls(root)
        from .instance_lifecycle import InstanceLifecycleManager

        store._open_preparation = InstanceLifecycleManager(store).prepare()
        store.validate()
        return store

    def validate(self) -> None:
        if not self.paths.config.is_file():
            raise FileNotFoundError(f"not a Provelume Instance: {self.paths.config}")
        config = self.read_config()
        if config.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("unsupported Provelume Instance schema version")
        instance = config.get("instance")
        if (
            not isinstance(instance, dict)
            or not isinstance(instance.get("id"), str)
            or not instance["id"].startswith("inst_")
            or not isinstance(instance.get("name"), str)
            or not instance["name"].strip()
            or not isinstance(instance.get("created_at"), str)
            or not instance["created_at"].strip()
        ):
            raise ValueError("invalid Provelume Instance identity")
        ocr_settings_from_config(config)
        transcript_sources = config.get("transcript_sources")
        if transcript_sources is not None:
            if not isinstance(transcript_sources, dict):
                raise ValueError("transcript_sources must be a mapping")
            from .transcript_sources import TranscriptSourceManager

            manager = TranscriptSourceManager(self)
            for source_id in transcript_sources:
                manager.public_view(str(source_id))
        manifest = self.read_manifest()
        errors = manifest_validation_errors(manifest, config=config)
        if errors:
            raise ValueError(errors[0])

    def _reuse_config_decoding_from(self, source: InstanceStore) -> None:
        """Reuse only a private successful decode for the same resolved config path."""
        if self.paths.config == source.paths.config:
            self._config_decoding = source._config_decoding

    def read_config(self) -> dict[str, Any]:
        try:
            # Always observe the file, including replacement, removal and access errors.
            with self.paths.config.open("rb") as handle:
                payload = handle.read()
                name = handle.name
            previous = self._config_decoding
            if previous is not None and previous[0] == payload:
                return deepcopy(previous[1])
            # Keep the real stream name and TextIOWrapper's UTF-8/newline semantics.
            with io.TextIOWrapper(_ConfigBuffer(payload, name), encoding="utf-8") as handle:
                value = yaml.safe_load(handle) or {}
            if not isinstance(value, dict):
                raise ValueError("invalid provelume.yml")
            # A reader uses its own pair even if another reader replaces the cache.
            self._config_decoding = (payload, value)
            return deepcopy(value)
        except (OSError, ValueError, yaml.YAMLError):
            self._config_decoding = None
            raise

    def read_manifest(self) -> dict[str, Any]:
        if not self.paths.manifest.is_file():
            raise FileNotFoundError(
                f"missing Provelume Instance manifest: {self.paths.manifest}"
            )
        return self._read_json(self.paths.manifest)

    def write_config(self, config: dict[str, Any]) -> None:
        self._atomic_text(self.paths.config, yaml.safe_dump(config, sort_keys=False))

    def register_source_path(self, source_id: str, path: Path, *, name: str) -> None:
        config = self.read_config()
        sources = config.setdefault("sources", {})
        current = sources.get(source_id)
        preserved = dict(current) if isinstance(current, dict) else {}
        sources[source_id] = {
            **preserved,
            "kind": "filesystem",
            "name": name,
            "path": portable_config_path(self.paths.root, path),
        }
        self.write_config(config)

    def find_source_for_path(self, path: Path) -> str | None:
        target = path.resolve()
        for source_id, item in (self.read_config().get("sources") or {}).items():
            configured = item.get("path")
            if not isinstance(configured, str):
                continue
            if resolve_config_path(self.paths.root, configured) == target:
                return str(source_id)
        return None

    def source_path(self, source_id: str) -> Path | None:
        item = (self.read_config().get("sources") or {}).get(source_id)
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            return None
        return resolve_config_path(self.paths.root, item["path"])

    def write_canonical(self, kind: str, record: Any) -> None:
        payload = as_record(record)
        path = self.paths.canonical_dir(kind) / f"{payload['id']}.json"
        self._atomic_json(path, payload)

    def read_canonical(self, kind: str, record_id: str) -> dict[str, Any] | None:
        if kind in OBJECT_CANONICAL_KINDS:
            from .knowledge_object_store import load_object_file

            if (
                not isinstance(record_id, str)
                or not record_id
                or any(char in record_id for char in "/\\:")
            ):
                raise ValueError("invalid canonical object ID")
            path = long_path_for_io(self.paths.canonical_dir(kind) / f"{record_id}.json")
            if path.parent.is_symlink() or path.parent.is_junction():
                raise ValueError("canonical object directories cannot traverse links")
            if path.is_symlink() or path.is_junction():
                raise ValueError("canonical object records cannot traverse links")
            return load_object_file(path, kind) if path.is_file() else None
        path = self.paths.canonical_dir(kind) / f"{record_id}.json"
        if not long_path_for_io(path).is_file():
            return None
        return self._read_json(path)

    def list_canonical(self, kind: str) -> list[dict[str, Any]]:
        directory = self.paths.canonical_dir(kind)
        directory_io = native_path(directory)
        if not directory_io.exists():
            return []
        if kind in OBJECT_CANONICAL_KINDS:
            from .knowledge_object_store import MAX_OBJECT_RECORDS

            if directory_io.is_symlink() or directory_io.is_junction():
                raise ValueError("canonical object directories cannot traverse links")
            result = []
            for path in sorted(directory_io.iterdir()):
                if (
                    not path.is_file()
                    or path.suffix != ".json"
                    or len(result) >= MAX_OBJECT_RECORDS
                ):
                    raise ValueError("invalid canonical object directory entry")
                result.append(self.read_canonical(kind, path.stem))
            return result
        return [
            self._read_json(directory / path.name)
            for path in sorted(directory_io.glob("*.json"))
        ]

    def write_source(self, source: Source) -> None:
        self.write_canonical("sources", source)

    def write_connector_definition(self, definition: ConnectorDefinition) -> None:
        self.write_canonical("connector-definitions", definition)

    def write_connector_instance(self, instance: ConnectorInstance) -> None:
        self.write_canonical("connector-instances", instance)

    def write_connector_source(self, source: ConnectorSource) -> None:
        self.write_canonical("sources", source)

    def write_acquisition(self, acquisition: Acquisition) -> None:
        self.write_canonical("acquisitions", acquisition)

    def write_original(self, original: Original) -> None:
        self.write_canonical("originals", original)

    def write_document(self, document: Document) -> None:
        self.write_canonical("documents", document)

    def write_version(self, version: DocumentVersion) -> None:
        self.write_canonical("versions", version)

    def write_provenance(self, edge: ProvenanceEdge) -> None:
        self.write_canonical("provenance", edge)

    def write_hierarchy_node(self, node: HierarchyNode) -> None:
        if node.kind in {"project", "collection"} and self.read_config()["schema_version"] == 3:
            from .knowledge_object_store import write_hierarchy_object_locked

            write_hierarchy_object_locked(self, node)
            return
        self.write_canonical("hierarchy", node)

    def write_classification(self, classification: DocumentClassification) -> None:
        self.write_canonical("classifications", classification)

    def write_disposition(self, disposition: DocumentDisposition) -> None:
        self.write_canonical("dispositions", disposition)

    def write_email_message_evidence(self, evidence: EmailMessageEvidence) -> None:
        self.write_canonical("email-messages", evidence)

    def write_email_message_observation(
        self,
        observation: EmailMessageObservation,
    ) -> None:
        self.write_canonical("email-observations", observation)

    def write_email_attachment_evidence(
        self,
        evidence: EmailAttachmentEvidence,
    ) -> None:
        self.write_canonical("email-attachments", evidence)

    def write_derived_artifact(self, artifact: DerivedArtifact) -> None:
        path = self.paths.derived_artifacts / f"{artifact.id}.json"
        self._atomic_json(path, as_record(artifact))

    def write_derived_provenance(self, edge: ProvenanceEdge) -> None:
        path = self.paths.derived_provenance / f"{edge.id}.json"
        self._atomic_json(path, as_record(edge))

    def list_derived_artifacts(self) -> list[dict[str, Any]]:
        paths = sorted(self.paths.derived_artifacts.glob("*.json"))
        return [self._read_json(path) for path in paths]

    def list_derived_provenance(self) -> list[dict[str, Any]]:
        paths = sorted(self.paths.derived_provenance.glob("*.json"))
        return [self._read_json(path) for path in paths]

    def store_original_bytes(self, data: bytes) -> Original:
        digest = hashlib.sha256(data).hexdigest()
        original_id = f"sha256_{digest}"
        relative = f"originals/sha256/{digest[:2]}/{digest}"
        target = safe_instance_path(self.paths.root, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            self._atomic_bytes(target, data)
        existing = self.read_canonical("originals", original_id)
        if existing is None:
            original = Original(
                id=original_id,
                sha256=digest,
                size_bytes=len(data),
                storage_ref=relative,
                created_at=utc_now(),
            )
            self.write_original(original)
            return original
        return Original(**existing)

    def original_bytes(self, original_id: str) -> bytes:
        record = self.read_canonical("originals", original_id)
        if record is None:
            raise KeyError(original_id)
        path = safe_instance_path(self.paths.root, record["storage_ref"])
        return path.read_bytes()

    def find_document(self, source_id: str, locator: str) -> dict[str, Any] | None:
        for document in self.list_canonical("documents"):
            if document["source_id"] == source_id and document["locator"] == locator:
                return document
        return None

    def versions_for_document(self, document_id: str) -> list[dict[str, Any]]:
        versions = [
            item
            for item in self.list_canonical("versions")
            if item["document_id"] == document_id
        ]
        return sorted(versions, key=lambda item: int(item["sequence"]))

    def derived_artifact_for_version(
        self,
        version_id: str,
        kind: str = "extracted_text",
    ) -> dict[str, Any] | None:
        for artifact in self.list_derived_artifacts():
            if artifact["version_id"] == version_id and artifact["kind"] == kind:
                path = safe_instance_path(self.paths.root, artifact["storage_ref"])
                if path.exists():
                    return artifact
        return None

    def read_derived_text(self, artifact: dict[str, Any]) -> str:
        path = safe_instance_path(self.paths.root, artifact["storage_ref"])
        return path.read_text(encoding="utf-8")

    def write_derived_text(self, artifact_id: str, text: str) -> tuple[str, str]:
        relative = f"state/derived/text/{artifact_id}.txt"
        target = safe_instance_path(self.paths.root, relative)
        encoded = text.encode("utf-8")
        self._atomic_bytes(target, encoded)
        return relative, hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        with native_path(path).open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        if not isinstance(value, dict):
            raise ValueError(f"expected JSON object in {path}")
        return value

    def _atomic_json(self, path: Path, payload: dict[str, Any]) -> None:
        self._atomic_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")

    @staticmethod
    def _atomic_text(path: Path, content: str) -> None:
        InstanceStore._atomic_bytes(path, content.encode("utf-8"))

    @staticmethod
    def _atomic_bytes(path: Path, content: bytes) -> None:
        path = native_path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            replace_file(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def knowledge_fingerprint(self) -> str:
        pairs = sorted(
            f"{item['id']}:{item['current_version_id']}"
            for item in self.list_canonical("documents")
        )
        return hashlib.sha256("\n".join(pairs).encode("utf-8")).hexdigest()

    def provenance_for_ids(self, ids: Iterable[str]) -> list[dict[str, Any]]:
        wanted = set(ids)
        edges = self.list_canonical("provenance") + self.list_derived_provenance()
        return [
            edge
            for edge in edges
            if edge["from_id"] in wanted or edge["to_id"] in wanted
        ]
