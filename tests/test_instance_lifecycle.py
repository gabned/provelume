from __future__ import annotations

import json
import os
import socket
import stat
import tempfile
import threading
import zipfile
from pathlib import Path

import pytest
import yaml

from provelume import instance_backup, instance_lifecycle
from provelume.cli import main
from provelume.instance_backup import BackupError, create_backup, verify_backup
from provelume.instance_lifecycle import (
    InstanceLifecycleBusy,
    InstanceLifecycleError,
    InstanceLifecycleManager,
)
from provelume.instance_schema import (
    CURRENT_INSTANCE_SCHEMA_VERSION,
    DERIVED_STATE_POLICY,
    MIGRATION_1_TO_2,
    MIGRATION_2_TO_3,
)
from provelume.instance_validation import inspect_instance
from provelume.paths import native_path
from provelume.service import ProvelumeInstance
from provelume.storage import CANONICAL_KINDS, InstanceStore


def _legacy_instance(instance: ProvelumeInstance) -> None:
    config = instance.store.read_config()
    config["schema_version"] = 1
    instance.store.write_config(config)
    instance.store.paths.manifest.unlink()


def _seed(tmp_path: Path, *, name: str = "Lifecycle fixture") -> tuple[ProvelumeInstance, Path]:
    source = tmp_path / "source"
    source.mkdir()
    note = source / "note.md"
    note.write_text("# Alpha\n\nPortable recovery.\n", encoding="utf-8")
    instance = ProvelumeInstance.initialise(tmp_path / "instance", name=name)
    instance.ingest(source)
    return instance, note


def _canonical_snapshot(store: InstanceStore) -> dict[str, list[dict[str, object]]]:
    return {kind: store.list_canonical(kind) for kind in CANONICAL_KINDS}


def test_initialise_writes_current_manifest_and_deep_validation(tmp_path: Path) -> None:
    instance = ProvelumeInstance.initialise(tmp_path / "instance", name="Manifest fixture")

    config = instance.store.read_config()
    manifest = instance.store.read_manifest()
    report = instance.validate_instance()

    assert config["schema_version"] == CURRENT_INSTANCE_SCHEMA_VERSION
    assert manifest == {
        "schema_version": 1,
        "instance_schema_version": CURRENT_INSTANCE_SCHEMA_VERSION,
        "instance": {
            "id": config["instance"]["id"],
            "created_at": config["instance"]["created_at"],
        },
        "derived_state": DERIVED_STATE_POLICY,
        "migrations": [],
    }
    assert report["status"] == "valid"
    assert report["migration_required"] is False
    assert report["content_fingerprint"] == (
        "e3b0c44298fc1c149afbf4c8996fb924"
        "27ae41e4649b934ca495991b7852b855"
    )
    assert report["counts"] == {"canonical_records": 0, "original_files": 0}
    assert instance.instance_summary()["derived_state"] == DERIVED_STATE_POLICY
    assert instance.instance_summary()["manifest_schema_version"] == 1


def test_validation_is_read_only_and_detects_tampered_original(tmp_path: Path) -> None:
    instance, _note = _seed(tmp_path)
    config_before = instance.store.paths.config.read_bytes()
    manifest_before = instance.store.paths.manifest.read_bytes()
    original = instance.store.list_canonical("originals")[0]
    original_path = instance.root / original["storage_ref"]
    original_path.write_bytes(b"tampered")

    fast = inspect_instance(instance.root, deep=False)
    report = inspect_instance(instance.root, deep=True)

    assert fast["status"] == "valid"
    assert report["status"] == "invalid"
    assert report["content_fingerprint"] is None
    assert {item["code"] for item in report["errors"]} == {
        "original_integrity_mismatch"
    }
    assert instance.store.paths.config.read_bytes() == config_before
    assert instance.store.paths.manifest.read_bytes() == manifest_before


@pytest.mark.parametrize(
    ("field", "value"),
    (("content_hash", "0" * 64), ("size_bytes", 999_999)),
)
def test_deep_validation_binds_version_metadata_to_original(
    tmp_path: Path,
    field: str,
    value: str | int,
) -> None:
    instance, _note = _seed(tmp_path)
    version = instance.store.list_canonical("versions")[0]
    version[field] = value
    instance.store._atomic_json(
        instance.store.paths.canonical_dir("versions") / f"{version['id']}.json",
        version,
    )

    report = inspect_instance(instance.root, deep=True)

    assert report["status"] == "invalid"
    assert "version_original_integrity_mismatch" in {
        error["code"] for error in report["errors"]
    }


def test_opening_current_schema_does_not_hash_every_original(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, _note = _seed(tmp_path)

    def forbidden_deep_original_validation(*args, **kwargs):
        raise AssertionError("ordinary open performed deep Original validation")

    monkeypatch.setattr(
        "provelume.instance_validation._validate_originals",
        forbidden_deep_original_validation,
    )

    assert ProvelumeInstance(instance.root).instance_summary()["id"] == (
        instance.instance_summary()["id"]
    )


def test_explicit_migrate_retains_schema_1_to_2_before_objects(tmp_path: Path) -> None:
    instance, _note = _seed(tmp_path)
    before = _canonical_snapshot(instance.store)
    instance_id = instance.instance_summary()["id"]
    _legacy_instance(instance)

    result = InstanceLifecycleManager(InstanceStore(instance.root)).prepare(migrate_objects=True)

    reopened = InstanceStore(instance.root)
    reopened.validate()
    backup = verify_backup(result["backup"]["archive"])
    receipt_path = reopened.paths.migration_receipts / f"{MIGRATION_1_TO_2}.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    manifest = reopened.read_manifest()
    assert result["status"] == "migrated"
    assert backup["status"] == "valid"
    assert backup["instance_schema_version"] == 1
    assert backup["instance_id"] == instance_id
    assert reopened.read_config()["schema_version"] == CURRENT_INSTANCE_SCHEMA_VERSION
    assert manifest["instance"]["id"] == instance_id
    assert manifest["migrations"][0] == {
        "id": MIGRATION_1_TO_2,
        "applied_at": receipt["completed_at"],
        "receipt": f"state/migrations/receipts/{MIGRATION_1_TO_2}.json",
    }
    assert [m["id"] for m in manifest["migrations"]] == [MIGRATION_1_TO_2, MIGRATION_2_TO_3]
    assert receipt["to_instance_schema_version"] == 2
    assert receipt["backup"]["sha256"] == backup["archive_sha256"]
    assert receipt["preflight_content_fingerprint"] == backup["content_fingerprint"]
    assert _canonical_snapshot(reopened) == before
    assert not InstanceLifecycleManager(reopened).pending_path.exists()
    assert InstanceLifecycleManager(reopened).lock_path.is_file()


def test_unknown_future_schema_fails_before_backup_or_mutation(tmp_path: Path) -> None:
    instance = ProvelumeInstance.initialise(tmp_path / "instance")
    config = instance.store.read_config()
    config["schema_version"] = CURRENT_INSTANCE_SCHEMA_VERSION + 1
    instance.store.write_config(config)
    before = instance.store.paths.config.read_bytes()

    report = inspect_instance(instance.root)
    with pytest.raises(InstanceLifecycleError, match="unsupported Instance schema"):
        InstanceLifecycleManager(InstanceStore(instance.root)).prepare()

    assert report["status"] == "invalid"
    assert report["errors"][0]["code"] == "unsupported_future_schema"
    assert instance.store.paths.config.read_bytes() == before
    control = InstanceLifecycleManager(instance.store).control_root
    assert not (control / "backups").exists()


def test_failed_migration_restores_schema_1_and_canonical_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, _note = _seed(tmp_path)
    _legacy_instance(instance)
    root = instance.root
    canonical_before = _canonical_snapshot(instance.store)

    def fail_after_first_write(self, *, backup):
        config = self.store.read_config()
        config["schema_version"] = 2
        self.store.write_config(config)
        raise OSError("synthetic migration interruption")

    monkeypatch.setattr(
        InstanceLifecycleManager,
        "_apply_migration_1_to_2",
        fail_after_first_write,
    )
    manager = InstanceLifecycleManager(InstanceStore(root))
    with pytest.raises(
        InstanceLifecycleError,
        match="verified pre-migration image was retained",
    ):
        manager.prepare(migrate_objects=True)

    restored = InstanceStore(root)
    assert restored.read_config()["schema_version"] == 1
    assert not restored.paths.manifest.exists()
    assert _canonical_snapshot(restored) == canonical_before
    assert not manager.pending_path.exists()
    assert manager.lock_path.is_file()
    archives = sorted((manager.control_root / "backups").glob("*.zip"))
    assert len(archives) == 1
    assert verify_backup(archives[0])["status"] == "valid"


def test_pending_migration_is_rolled_back_then_retried(tmp_path: Path) -> None:
    instance, _note = _seed(tmp_path)
    _legacy_instance(instance)
    manager = InstanceLifecycleManager(instance.store)
    rollback = create_backup(instance.store, reason="synthetic_interruption")
    config = instance.store.read_config()
    config["schema_version"] = 2
    instance.store.write_config(config)
    manager._write_pending(operation="migration", rollback=rollback)
    pending = json.loads(manager.pending_path.read_text(encoding="utf-8"))
    pending["pid"] = 2_000_000_000
    pending["hostname"] = socket.gethostname()
    instance.store._atomic_json(manager.pending_path, pending)

    result = InstanceLifecycleManager(InstanceStore(instance.root)).prepare(migrate_objects=True)

    assert result["status"] == "migrated"
    recovery = result["recovery"]
    assert recovery["schema_version"] == 1
    assert recovery["status"] == "recovered"
    assert recovery["operation"] == "migration"
    assert recovery["action"] == "restored_verified_pre_operation_backup"
    assert recovery["rollback_archive_sha256"] == rollback["archive_sha256"]
    assert (instance.root / recovery["receipt"]).is_file()
    InstanceStore(instance.root).validate()


def test_backup_restore_round_trip_rebuilds_excluded_index(tmp_path: Path) -> None:
    instance, note = _seed(tmp_path)
    document_id = instance.list_documents()[0]["id"]
    backup = instance.backup(destination=tmp_path / "snapshots")
    assert verify_backup(backup["archive"])["excluded_prefixes"] == [
        "indexes/",
        "library/",
        "state/locks/",
    ]

    note.write_text("# Beta\n\nChanged after the backup.\n", encoding="utf-8")
    instance.ingest(note.parent)
    assert len(instance.versions(document_id)) == 2

    restored = instance.restore(backup["archive"])

    assert restored["status"] == "restored"
    assert Path(restored["rollback_backup"]["archive"]).is_file()
    assert len(instance.versions(document_id)) == 1
    assert instance.search("portable recovery")[0]["document_id"] == document_id
    assert instance.search("changed after") == []
    assert inspect_instance(instance.root)["status"] == "valid"


@pytest.mark.skipif(os.name != "nt", reason="Windows extended path handling")
def test_deep_validation_reads_long_object_revision_paths(tmp_path: Path) -> None:
    revision_ref = Path("knowledge", "object-revisions", f"objrev_{'0' * 64}.json")
    padding = max(1, 215 - len(str(tmp_path / "instance" / revision_ref)))
    parent = tmp_path / ("i" * padding)
    if len(str(parent / "instance" / revision_ref)) >= 248:
        pytest.skip("temporary directories are too long to isolate the restore stage")
    parent.mkdir()
    instance = ProvelumeInstance.initialise(parent / "instance")
    area = instance.create_hierarchy_node("area", "Synthetic Area")
    instance.create_hierarchy_node("project", "Synthetic Project", parent_id=area["id"])
    staged_root = parent / (".instance.restore-stage-" + "0" * 32)
    assert len(str(staged_root / revision_ref)) > 260

    before = inspect_instance(instance.root)
    assert before["status"] == "valid"
    backup = instance.backup(destination=parent / "snapshots")
    instance_backup.extract_backup(backup["archive"], staged_root)
    after = inspect_instance(staged_root)
    assert after["status"] == "valid"
    assert after["counts"] == before["counts"]
    assert after["content_fingerprint"] == before["content_fingerprint"]


@pytest.mark.skipif(os.name != "nt", reason="Windows extended path handling")
def test_backup_restore_preserves_long_canonical_paths(tmp_path: Path) -> None:
    original_ref = Path("knowledge", "originals", f"sha256_{'0' * 64}.json")
    revision_ref = Path("knowledge", "object-revisions", f"objrev_{'0' * 64}.json")
    padding = max(1, 219 - len(str(tmp_path / "instance" / revision_ref)))
    parent = tmp_path / ("i" * padding)
    if len(str(parent / "instance" / revision_ref)) >= 248:
        pytest.skip("temporary directories are too long to isolate the restore stage")
    parent.mkdir()
    instance, _ = _seed(parent)
    area = instance.create_hierarchy_node("area", "Synthetic Area")
    instance.create_hierarchy_node("project", "Synthetic Project", parent_id=area["id"])
    stage = parent / (".instance.restore-stage-" + "0" * 32)
    assert len(str(stage / original_ref)) > 260
    assert len(str(stage / revision_ref)) > 260

    before = inspect_instance(instance.root)
    assert before["status"] == "valid"
    backup = instance.backup(destination=parent / "snapshots")
    assert instance.restore(backup["archive"])["status"] == "restored"
    after = inspect_instance(instance.root)
    assert after["status"] == "valid"
    assert after["counts"] == before["counts"]
    assert after["content_fingerprint"] == before["content_fingerprint"]


def test_backup_and_verification_stream_files_without_path_read_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = ProvelumeInstance.initialise(tmp_path / "instance")
    retained = instance.root / "state" / "retained.bin"
    retained.parent.mkdir(parents=True, exist_ok=True)
    retained.write_bytes(b"streamed-state" * 100_000)

    def forbidden_read_bytes(self):
        raise AssertionError(f"Path.read_bytes loaded a complete file: {self}")

    monkeypatch.setattr(Path, "read_bytes", forbidden_read_bytes)
    backup = instance.backup(destination=tmp_path / "streamed.zip")

    assert verify_backup(backup["archive"])["status"] == "valid"


@pytest.mark.skipif(os.name != "nt", reason="Windows long path I/O")
def test_backup_archives_and_restores_known_long_paths(tmp_path: Path) -> None:
    # The caller supplies ordinary paths. Only the private fixture cleanup needs
    # an extended path on Windows hosts without global long-path support.
    with tempfile.TemporaryDirectory(dir=native_path(tmp_path)) as temporary:
        work = tmp_path / Path(temporary).name
        instance = ProvelumeInstance.initialise(work / "instance")
        relative = Path("originals") / ("a" * 96) / ("b" * 96) / "original.txt"
        source = instance.root / relative
        expected = b"synthetic Original, independent of the manifest\n"
        native_path(source.parent).mkdir(parents=True)
        native_path(source).write_bytes(expected)
        destination = work / ("c" * 96) / ("d" * 96)
        assert len(str(source)) >= 260

        backup = create_backup(instance.store, destination=destination)
        archive = Path(backup["archive"])
        assert archive.parent == destination and len(str(archive)) >= 260
        with zipfile.ZipFile(native_path(archive)) as bundle:
            member = f"payload/{relative.as_posix()}"
            assert bundle.namelist().count(member) == 1
            assert bundle.read(member) == expected
        assert verify_backup(archive)["archive"] == str(archive)
        restored = work / "restored"
        instance_backup.extract_backup(archive, restored)
        assert native_path(restored / relative).read_bytes() == expected


def test_backup_aborts_if_directory_enumeration_fails(tmp_path, monkeypatch):
    instance = ProvelumeInstance.initialise(tmp_path / "instance")
    retained = instance.root / "state" / "retained"
    retained.mkdir()
    (retained / "evidence.bin").write_bytes(b"keep")
    scandir = os.scandir

    def unavailable(path):
        if not isinstance(path, int) and native_path(path) == native_path(retained):
            raise PermissionError("synthetic unavailable directory")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", unavailable)
    archive = tmp_path / "snapshot.zip"
    with pytest.raises(BackupError, match="cannot be read"):
        create_backup(instance.store, destination=archive)
    assert not archive.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink and parent resolution")
def test_backup_directory_after_symlink_parent_can_end_in_zip(tmp_path: Path) -> None:
    instance = ProvelumeInstance.initialise(tmp_path / "instance")
    child = tmp_path / "selected" / "child"
    child.mkdir(parents=True)
    destination = child.parent / "snapshots.zip"
    destination.mkdir()
    link = tmp_path / "shortcut"
    link.symlink_to(child, target_is_directory=True)

    report = instance.backup(destination=link / ".." / destination.name)
    archive = Path(report["archive"])
    assert archive.parent == destination
    assert verify_backup(archive)["status"] == "valid"


def test_backup_refuses_to_overwrite_existing_archive(tmp_path: Path) -> None:
    instance = ProvelumeInstance.initialise(tmp_path / "instance")
    destination = tmp_path / "existing.zip"
    destination.write_bytes(b"operator-owned")

    with pytest.raises(BackupError, match="already exists"):
        instance.backup(destination=destination)

    assert destination.read_bytes() == b"operator-owned"


def test_backup_rejects_a_committed_write_after_payload_enumeration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, _note = _seed(tmp_path)
    original_payload_files = instance_backup._payload_files
    calls = 0

    def commit_after_snapshot(store):
        nonlocal calls
        calls += 1
        files = original_payload_files(store)
        if calls == 1:
            acquisition = dict(store.list_canonical("acquisitions")[0])
            acquisition["id"] = "acq_" + "f" * 32
            acquisition["observed_at"] = "2099-01-01T00:00:00+00:00"
            store._atomic_json(
                store.paths.canonical_dir("acquisitions")
                / f"{acquisition['id']}.json",
                acquisition,
            )
        return files

    monkeypatch.setattr(instance_backup, "_payload_files", commit_after_snapshot)
    destination = tmp_path / "unstable.zip"

    with pytest.raises(BackupError, match="changed while the backup snapshot"):
        instance.backup(destination=destination)

    assert calls == 2
    assert not destination.exists()
    assert inspect_instance(instance.root, deep=True)["status"] == "valid"


def test_restore_rejects_backup_from_another_instance_without_mutation(
    tmp_path: Path,
) -> None:
    first = ProvelumeInstance.initialise(tmp_path / "first")
    backup = first.backup(destination=tmp_path / "first.zip")
    second = ProvelumeInstance.initialise(tmp_path / "second")
    before = second.store.paths.config.read_bytes()

    with pytest.raises(InstanceLifecycleError, match="different Provelume Instance"):
        second.restore(backup["archive"])

    assert second.store.paths.config.read_bytes() == before
    assert inspect_instance(second.root)["status"] == "valid"


def test_backup_verifier_rejects_unsafe_manifest_path(tmp_path: Path) -> None:
    instance = ProvelumeInstance.initialise(tmp_path / "instance")
    backup = instance.backup(destination=tmp_path / "safe.zip")
    hostile = tmp_path / "hostile.zip"
    with zipfile.ZipFile(backup["archive"], "r") as source:
        values = {info.filename: source.read(info) for info in source.infolist()}
    manifest = json.loads(values["backup-manifest.json"])
    manifest["entries"].append(
        {"path": "../escape", "sha256": "0" * 64, "size_bytes": 0}
    )
    values["backup-manifest.json"] = (
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    ).encode()
    with zipfile.ZipFile(hostile, "w") as target:
        for name, data in values.items():
            target.writestr(name, data)

    with pytest.raises(BackupError, match="path is unsafe"):
        verify_backup(hostile)


def test_failed_restore_reinstalls_verified_pre_restore_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, note = _seed(tmp_path)
    old_backup = instance.backup(destination=tmp_path / "old.zip")
    document_id = instance.list_documents()[0]["id"]
    note.write_text("# New state\n\nMust survive failed restore.\n", encoding="utf-8")
    instance.ingest(note.parent)
    current = _canonical_snapshot(instance.store)
    original_replace = InstanceLifecycleManager._replace_from_archive
    calls = 0

    def fail_after_requested_install(self, archive, *, expected_instance_id, **kwargs):
        nonlocal calls
        calls += 1
        result = original_replace(
            self,
            archive,
            expected_instance_id=expected_instance_id,
            **kwargs,
        )
        if calls == 1:
            raise OSError("synthetic failure after requested archive install")
        return result

    monkeypatch.setattr(
        InstanceLifecycleManager,
        "_replace_from_archive",
        fail_after_requested_install,
    )
    manager = InstanceLifecycleManager(instance.store)
    with pytest.raises(
        InstanceLifecycleError,
        match="verified pre-restore backup was restored",
    ):
        manager.restore(old_backup["archive"])

    assert calls == 2
    assert _canonical_snapshot(instance.store) == current
    assert len(instance.versions(document_id)) == 2
    assert inspect_instance(instance.root)["status"] == "valid"
    assert not manager.pending_path.exists()
    assert manager.lock_path.is_file()


def test_lifecycle_os_lock_serializes_stale_metadata_contenders(
    tmp_path: Path,
) -> None:
    instance = ProvelumeInstance.initialise(tmp_path / "instance")
    first = InstanceLifecycleManager(instance.store)
    first.control_root.mkdir(parents=True, exist_ok=True)
    first.lock_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "token": "lifecycle_" + "0" * 32,
                "purpose": "stale synthetic owner",
                "pid": 2_000_000_000,
                "hostname": socket.gethostname(),
                "acquired_at": "2000-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    barrier = threading.Barrier(3)
    acquired = threading.Event()
    busy = threading.Event()
    release = threading.Event()
    results: list[str] = []

    def contend(label: str) -> None:
        manager = InstanceLifecycleManager(InstanceStore(instance.root))
        barrier.wait()
        try:
            with manager._hold(purpose=f"synthetic contender {label}"):
                results.append("acquired")
                acquired.set()
                release.wait(timeout=5)
        except InstanceLifecycleBusy:
            results.append("busy")
            busy.set()

    threads = [
        threading.Thread(target=contend, args=(label,)) for label in ("a", "b")
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    assert acquired.wait(timeout=5)
    assert busy.wait(timeout=5)
    release.set()
    for thread in threads:
        thread.join(timeout=5)

    assert sorted(results) == ["acquired", "busy"]
    assert all(not thread.is_alive() for thread in threads)
    with InstanceLifecycleManager(InstanceStore(instance.root))._hold(
        purpose="post-contention proof"
    ):
        pass
    assert first.lock_path.is_file()


def test_advisory_owner_flush_does_not_control_kernel_lock_or_data_durability(
    tmp_path, monkeypatch,
):
    instance = ProvelumeInstance.initialise(tmp_path / "instance")
    manager = InstanceLifecycleManager(instance.store)
    original = os.fsync
    acquire = instance_lifecycle._acquire_os_lock
    descriptor_state = {}
    data_barriers = []

    def observe_acquisition(descriptor):
        acquire(descriptor)
        descriptor_state["owner"] = descriptor

    def fail_owner_sync(descriptor):
        if descriptor == descriptor_state.get("owner"):
            raise OSError("synthetic advisory owner persistence failure")
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            data_barriers.append(descriptor)
        return original(descriptor)

    monkeypatch.setattr(instance_lifecycle, "_acquire_os_lock", observe_acquisition)
    monkeypatch.setattr(os, "fsync", fail_owner_sync)
    with manager._hold(purpose="synthetic owner") as owner:
        descriptor = descriptor_state["owner"]
        # Use the owning descriptor: Windows locks also exclude reads/writes
        # through a second handle. Do not bypass that native protection.
        position = os.lseek(descriptor, 0, os.SEEK_CUR)
        os.lseek(descriptor, 0, os.SEEK_SET)
        assert json.loads(os.read(descriptor, 65536))["token"] == owner["token"]
        os.lseek(descriptor, position, os.SEEK_SET)
        with (
            pytest.raises(InstanceLifecycleBusy),
            InstanceLifecycleManager(instance.store)._hold(purpose="contender"),
        ):
            pytest.fail("kernel ownership was lost")
        target = instance.root / "state/synthetic-durable-value.bin"
        data_barriers.clear()
        instance.store._atomic_bytes(target, b"durable synthetic value")
        # This isolated write must sync a regular data file, not only its directory.
        assert data_barriers
        # Corrupt diagnostic contents through the owning handle; contenders
        # must still be rejected by the kernel regardless of advisory text.
        os.lseek(descriptor, 0, os.SEEK_SET)
        changed = b"stale advisory metadata"
        assert os.write(descriptor, changed) == len(changed)
        os.ftruncate(descriptor, len(changed))
        with (
            pytest.raises(InstanceLifecycleBusy),
            InstanceLifecycleManager(instance.store)._hold(purpose="contender"),
        ):
            pytest.fail("advisory metadata supplied ownership")
    with InstanceLifecycleManager(instance.store)._hold(purpose="next owner"):
        assert target.read_bytes() == b"durable synthetic value"


def test_lifecycle_cli_validate_migrate_backup_and_restore(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance = ProvelumeInstance.initialise(tmp_path / "instance")
    _legacy_instance(instance)

    assert main(["validate", str(instance.root)]) == 0
    validation = json.loads(capsys.readouterr().out)
    assert validation["status"] == "valid"
    assert validation["migration_required"] is True
    assert yaml.safe_load(instance.store.paths.config.read_text())["schema_version"] == 1

    assert main(["migrate", str(instance.root)]) == 0
    migration = json.loads(capsys.readouterr().out)
    assert migration["status"] == "migrated"

    output = tmp_path / "cli-backup.zip"
    assert main(["backup", str(instance.root), "--output", str(output)]) == 0
    backup = json.loads(capsys.readouterr().out)
    assert backup["archive"] == str(output.resolve())
    assert output.is_file()

    assert main(["restore", str(instance.root), str(output)]) == 0
    restored = json.loads(capsys.readouterr().out)
    assert restored["status"] == "restored"


def test_public_lifecycle_documentation_states_authority_and_limits() -> None:
    root = Path(__file__).resolve().parents[1]
    contract = (root / "docs" / "architecture" / "portable-instance.md").read_text(
        encoding="utf-8"
    )
    readme = (root / "README.md").read_text(encoding="utf-8")

    for required in (
        "Read-only validation",
        "Forward-only schema migration",
        "Backup contract",
        "Restore, rollback and crash recovery",
        "does not rewrite canonical JSON or acquired Original bytes",
        "same-Instance operation, not cross-Instance import",
        "Configured Source, Drop or managed-copy directories",
        "state/lifecycle/recovery-receipts/",
        "separate deterministic portable bundle",
        "portable-export-import.md",
    ):
        assert required in contract
    for command in (
        "provelume validate",
        "provelume migrate",
        "provelume backup",
        "provelume restore",
        "provelume export",
        "provelume import",
    ):
        assert command in readme
