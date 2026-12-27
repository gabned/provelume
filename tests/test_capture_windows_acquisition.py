"""Windows Capture still calls each directory hook before acknowledging."""

import os
import threading
from uuid import uuid4

import pytest

from provelume import atomic_commit
from provelume.capture_adapter import CaptureAdapter
from provelume.storage import InstanceStore


@pytest.mark.skipif(os.name != "nt", reason="Windows directory sync is a no-op")
@pytest.mark.parametrize("fail", [False, True])
def test_windows_acquisition_directory_hooks_are_inline(tmp_path, monkeypatch, fail):
    store = InstanceStore.initialise(tmp_path / "i")
    adapter = CaptureAdapter(store, authorize=lambda *args: None)
    device, client, channel = "dev_" + "a" * 32, str(uuid4()), "local_browser"
    adapter.submit(device, b"synthetic", {
        "schema_version": 1, "client_submission_id": client,
        "captured_at": "2026-10-03T12:00:00+00:00", "mode": "text", "channel": channel,
    }, channel=channel)

    calls = []
    sync = atomic_commit._fsync_directory
    owner = threading.get_ident()

    def observe(path):
        if path.is_relative_to(store.paths.root):
            calls.append((path, threading.get_ident()))
            if fail and len(calls) == 1:
                raise OSError("synthetic directory failure")
        sync(path)

    with monkeypatch.context() as patch:
        patch.setattr(atomic_commit, "_fsync_directory", observe)
        if fail:
            with pytest.raises(atomic_commit.AtomicCommitError):
                adapter.process(device, client, channel=channel)
            assert adapter.detail(device, client, channel=channel)["acquisition"] is None
        else:
            assert adapter.process(device, client, channel=channel)["receipt"]
            assert store.paths.root / "knowledge/acquisitions" in {p for p, _ in calls}
            assert store.paths.root / "state/capture-processing" in {p for p, _ in calls}
    assert calls and all(identity == owner for _, identity in calls)
    assert adapter.process(device, client, channel=channel)["receipt"]
    assert len(store.list_canonical("acquisitions")) == 1
