"""Which descriptions `CAPTION_WRITES=empty` counts as empty (#269)."""

import pytest

from photo_triage.pipeline.writeback import is_placeholder


@pytest.mark.parametrize(
    "description",
    ["", "   ", "OLYMPUS DIGITAL CAMERA", "SONY DSC", "  Sony   DSC  ", "default", "<Untitled>"],
)
def test_empty_and_camera_placeholders_count_as_empty(description: str) -> None:
    assert is_placeholder(description)


@pytest.mark.parametrize(
    "description", ["Grandma's 80th", "SONY DSC at the lake", "Olympus digital camera test"]
)
def test_anything_a_person_wrote_does_not(description: str) -> None:
    assert not is_placeholder(description)
