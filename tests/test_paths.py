import os
from pathlib import Path

import pytest

from provelume.paths import (
    UnsafePathError,
    long_path_for_io,
    native_path,
    normalise_locator,
    safe_instance_path,
)
from provelume.service import ProvelumeInstance


def test_windows_like_locator_normalisation() -> None:
    assert normalise_locator(r"Folder\Sub Folder\note.md") == "Folder/Sub Folder/note.md"
    with pytest.raises(UnsafePathError):
        normalise_locator(r"C:\private\note.md")
    with pytest.raises(UnsafePathError):
        normalise_locator(r"..\escape.txt")


def test_safe_instance_path_rejects_traversal(tmp_path: Path) -> None:
    instance = ProvelumeInstance.initialise(tmp_path / "instance")
    with pytest.raises(UnsafePathError):
        safe_instance_path(instance.root, "../outside")


@pytest.mark.skipif(os.name != "nt", reason="Win32 counts UTF-16 code units")
def test_long_unicode_path_uses_native_io(tmp_path: Path) -> None:
    component = "\U0001f4c2" * 64
    relative = Path(component) / (component + ".txt")
    probe = Path(tmp_path.anchor) / "synthetic" / relative
    assert len(str(probe)) < 248 and len(str(probe).encode("utf-16-le")) // 2 >= 260
    assert long_path_for_io(probe) == native_path(probe)

    target = safe_instance_path(tmp_path, relative.as_posix())
    assert target == native_path(tmp_path / relative)
    target.parent.mkdir()
    try:
        target.write_bytes(b"synthetic")
        assert target.read_bytes() == b"synthetic"
    finally:
        target.unlink(missing_ok=True)
        target.parent.rmdir()
