"""Regression controls for the independent S09 browser evidence."""
import os
import subprocess
import sys

from scripts.qualify_concordia_personal_browser import candidate_command, canonical_manifest


def test_browser_inventory_observes_the_full_set_of_canonical_files(tmp_path):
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
