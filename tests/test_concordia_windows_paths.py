import os

import pytest

from provelume.maintenance_local_files import (
    open_local_file,
    prepare_local_directory,
    write_local_bytes,
)
from provelume.service import ProvelumeInstance

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows extended path handling")


def test_google_identity_and_source_can_be_reopened_past_max_path(tmp_path):
    filename = "src_" + "0" * 32 + ".json"
    source_leaf = tmp_path / "state" / "google-adapters" / "sources" / filename
    root = tmp_path / ("p" * max(1, 261 - len(str(source_leaf))))
    instance = ProvelumeInstance.initialise(root)
    connector = instance.create_google_instance(name="Synthetic", account_identity="synthetic")
    identity = connector["connector"]["id"]
    source = instance.create_google_source(
        identity,
        name="Synthetic mailbox",
        capability="gmail",
        selection_kind="mailbox",
        selectors=["me"],
    )["id"]
    assert len(str(instance.google_sources.instances / f"{identity}.json")) > 260
    assert len(str(instance.google_sources.sources / f"{source}.json")) > 260

    reopened = ProvelumeInstance(root)
    assert [row["connector"]["id"] for row in reopened.list_google_instances()] == [identity]
    assert [row["id"] for row in reopened.list_google_sources()] == [source]


def test_pinned_long_directory_keeps_its_binding_after_writing(tmp_path):
    directory = tmp_path
    while len(str(directory)) <= 260:
        directory /= "synthetic-adapter-state"
    path = directory / "policy.json"
    with prepare_local_directory(directory, create=True) as (selected, binding):
        assert selected == directory
        write_local_bytes(path, b"synthetic", replace=True)
    with prepare_local_directory(directory) as (selected, reopened):
        assert selected == directory and reopened == binding
        with open_local_file(path) as handle:
            assert handle.read() == b"synthetic"
