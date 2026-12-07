"""Exercise the same packaged diagnostic entry without pretending Windows exists."""

import pytest

from provelume.maintenance_local_files import MaintenanceTargetError, prepare_local_directory
from provelume.review_effects import ReviewError, ReviewUnavailable
from provelume.setup_qualification import qualify_setup


def test_qualification_requires_exclusive_creation_of_only_the_final_directory(tmp_path):
    parent = tmp_path / "new parent"
    root = parent / "synthetic target"
    with prepare_local_directory(root, require_new=True) as (selected, binding):
        assert selected == root and binding
        marker = selected / "marker.txt"
        marker.write_bytes(b"synthetic sentinel")

    with (pytest.raises(MaintenanceTargetError, match="target_exists"),
          prepare_local_directory(root, require_new=True)):
        pytest.fail("The existing target was acquired again")
    with pytest.raises(ReviewUnavailable, match="requires a new synthetic target"):
        qualify_setup(root, retention="keep", ocr_required=False)
    assert list(root.iterdir()) == [marker]
    assert marker.read_bytes() == b"synthetic sentinel"
    with prepare_local_directory(parent / "second target", require_new=True) as (selected, _):
        assert selected.is_dir()


def test_explicit_new_synthetic_target_uses_six_distinct_real_routes(tmp_path):
    report = qualify_setup(tmp_path / "new", retention="keep", ocr_required=False,
                           languages=["eng"])
    assert report["result"] == "PASS"
    assert set(report["six_template_responses"]) == {
        "space", "folders", "ocr", "automation", "test", "summary"}
    assert len({row["sha256"] for row in report["six_template_responses"].values()}) == 6
    assert report["documents"][0]["text_kind"] == "embedded"
    assert report["documents"][0]["inbox_outcome"] == "input_kept"
    assert report["sentinel"] == "UNCHANGED"
    assert report["manual_windows_11_home_pro_25h2"] == "NOT_RUN"
    with pytest.raises(ReviewError):
        qualify_setup(tmp_path / "new", retention="keep", ocr_required=False)
