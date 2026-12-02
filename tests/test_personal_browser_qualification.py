"""Regression controls for the independent S09 browser evidence."""
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from provelume.paths import native_path
from provelume.personal_qualification import _canonical
from scripts.qualify_concordia_personal_browser import (
    browser_passed,
    candidate_command,
    canonical_manifest,
)


def test_productivity_browser_requires_calendar_evidence_for_every_cell_and_shutdown():
    cells = [{"mode": mode, "language": language, "width": width, "result": "PASS"}
             for mode in ("current", "preview")
             for language in ("en", "it", "de", "es", "fr", "pt", "ro")
             for width in (1280, 320)]
    report = {"cells": cells, "external_requests": [], "canonical_unchanged": True,
              "browser_completed": True, "server_stopped": True, "include_productivity": False}
    assert browser_passed(report)
    report["include_productivity"] = True
    for cell in cells[:-1]:
        cell["source_surfaces"] = "AUTOMATIC_SYNTHETIC_PASS"
    assert not browser_passed(report)
    cells[-1]["source_surfaces"] = "AUTOMATIC_SYNTHETIC_PASS"
    assert browser_passed(report)
    assert not browser_passed({**report, "cells": [*cells[:-1], cells[0]]})
    for field in ("browser_completed", "server_stopped", "canonical_unchanged"):
        assert not browser_passed({**report, field: False})
    assert not browser_passed({**report, "external_requests": ["https://example.invalid/fixture"]})


@pytest.mark.parametrize("observer", [_canonical, canonical_manifest], ids=["personal", "browser"])
@pytest.mark.parametrize("name", [
    "provelume.yml", "instance-manifest.json", "knowledge", "originals", "originals/one",
])
def test_manifest_observes_exact_filename_spelling(tmp_path, observer, name):
    for filename in ("provelume.yml", "instance-manifest.json"):
        (tmp_path / filename).write_bytes(b"fixture")
    for directory in ("knowledge", "originals"):
        (tmp_path / directory).mkdir()
    (tmp_path / "originals" / "one").write_bytes(b"unchanged")
    before = observer(tmp_path)

    original = tmp_path / name
    renamed = original.with_name(original.name.upper())
    intermediate = original.with_name("temporary-name")
    original.rename(intermediate).rename(renamed)
    if original.parent == tmp_path:
        with pytest.raises(OSError):
            observer(tmp_path)
    else:
        assert observer(tmp_path) != before
    renamed.rename(intermediate).rename(original)
    assert observer(tmp_path) == before


def test_browser_inventory_observes_the_full_set_of_canonical_files(tmp_path, monkeypatch):
    for name in ("provelume.yml", "instance-manifest.json"):
        (tmp_path / name).write_bytes(b"fixture")
    for directory in ("knowledge", "originals"):
        (tmp_path / directory).mkdir()
    original = tmp_path / "originals" / "one"
    original.write_bytes(b"original")
    before = canonical_manifest(tmp_path)
    for directory in ("knowledge", "originals"):
        added = tmp_path / directory / "additional"
        added.write_bytes(b"original")
        assert canonical_manifest(tmp_path) != before
        added.unlink()
    original.write_bytes(b"changed")
    assert canonical_manifest(tmp_path) != before
    original.unlink()
    assert canonical_manifest(tmp_path) != before
    original.write_bytes(b"original")
    assert canonical_manifest(tmp_path) == before

    relative = Path("knowledge") / ("a" * 84) / ("b" * 84) / ("c" * 84) / "nested.json"
    assert len(str(tmp_path / relative)) > 260
    leaf = native_path(tmp_path / relative)
    leaf.parent.mkdir(parents=True)
    for content in (b"initial synthetic bytes", b"changed synthetic bytes"):
        leaf.write_bytes(content)
        digest = hashlib.sha256(content)
        assert canonical_manifest(tmp_path)[relative.as_posix()] == digest.digest()
        assert _canonical(tmp_path)[relative.as_posix()] == digest.hexdigest()
    leaf.unlink()
    assert canonical_manifest(tmp_path) == before
    assert relative.as_posix() not in _canonical(tmp_path)

    iterdir = Path.iterdir

    def unreadable_directory(path):
        if path == leaf.parent:
            raise PermissionError("cannot enumerate synthetic directory")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", unreadable_directory)
    for observer in (canonical_manifest, _canonical):
        with pytest.raises(PermissionError, match="cannot enumerate synthetic directory"):
            observer(tmp_path)


def test_candidate_runtime_loads_the_checked_source_and_preserves_arguments(tmp_path):
    def package(root, value):
        directory = root / "provelume"
        directory.mkdir(parents=True)
        (directory / "__init__.py").write_text(f"IDENTITY = {value!r}\n", encoding="utf-8")

    core = tmp_path / "candidate" / "core"
    other = tmp_path / "other"
    package(core, "candidate")
    package(other, "other")
    env = {**os.environ, "PYTHONPATH": str(other)}
    program = "\nimport provelume\nprint(provelume.IDENTITY, sys.argv[1:])"
    result = subprocess.run(candidate_command(sys.executable, core, program, "a b", 7),
                            cwd=other, env=env, capture_output=True, text=True, check=True,
                            timeout=15)
    assert result.stdout.strip() == "candidate ['a b', '7']"
    missing = subprocess.run(candidate_command(sys.executable, tmp_path / "missing", program),
                             cwd=other, env=env, capture_output=True, text=True, timeout=15)
    assert missing.returncode != 0
    assert "could not verify the application source" in missing.stderr
