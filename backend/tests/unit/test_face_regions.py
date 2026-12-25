"""Named face regions from a file's metadata (plan §6.9 step 1, §6.10): which are
read, how they're turned upright, and which detected face each one is."""

from typing import Any

import pytest
from PIL import Image, ImageOps

from photo_triage.pipeline.regions import Box, Region, matches, named_regions, people, upright


def _region(name: Any = "Alex Example", kind: str = "Face", **area: Any) -> dict[str, Any]:
    return {
        "Area": {"X": 0.6, "Y": 0.425, "W": 0.2, "H": 0.35, "Unit": "normalized", **area},
        "Name": name,
        "Type": kind,
    }


def _info(*regions: dict[str, Any]) -> dict[str, Any]:
    return {
        "AppliedToDimensions": {"W": 640, "H": 480, "Unit": "pixel"},
        "RegionList": list(regions),
    }


def _close(a: Box, b: Box, within: float = 1e-9) -> bool:
    pairs = zip((a.x, a.y, a.w, a.h), (b.x, b.y, b.w, b.h), strict=True)
    return all(abs(p - q) <= within for p, q in pairs)


def test_an_area_is_read_from_its_centre() -> None:
    [region] = named_regions([_info(_region())], None)
    assert region.name == "Alex Example"
    assert _close(region.box, Box(0.5, 0.25, 0.2, 0.35))


def test_only_named_face_regions_are_read() -> None:
    found = named_regions(
        [
            _info(
                _region(),
                _region(name=""),  # unnamed
                _region(name="  "),
                {k: v for k, v in _region().items() if k != "Name"},
                _region(kind="Pet"),
                _region(Unit="pixel"),
                _region(W=0),
                {"Name": "No Area", "Type": "Face"},
                _region(),  # the same region again
            )
        ],
        None,
    )
    assert [r.name for r in found] == ["Alex Example"]


def test_a_list_of_one_and_a_numeric_name_are_read() -> None:
    # exiftool gives a list of one as the item alone, and a name like "1984" as a number.
    info = {"RegionList": _region(name=1984)}
    assert [r.name for r in named_regions([info], None)] == ["1984"]


def test_an_area_over_the_edge_is_cut_to_the_picture() -> None:
    [region] = named_regions([_info(_region(X=0.95, W=0.2))], None)
    assert _close(region.box, Box(0.85, 0.25, 0.15, 0.35))


def test_people_are_the_listed_names_then_the_regions() -> None:
    regions = (Region("Alex Example", Box(0, 0, 0.1, 0.1)), Region("Sam", Box(0, 0, 0.1, 0.1)))
    assert people([["Robin", "Alex Example", ""]], regions) == ("Robin", "Alex Example", "Sam")
    assert people(["Robin"], ()) == ("Robin",)


@pytest.mark.parametrize("orientation", [None, 1, 2, 3, 4, 5, 6, 7, 8])
def test_a_box_is_turned_as_the_picture_is(orientation: int | None) -> None:
    # A white box in a 200 by 100 picture as stored, turned upright by Pillow.
    stored = Box(0.1, 0.2, 0.3, 0.5)
    image = Image.new("L", (200, 100))
    image.paste(255, (20, 20, 80, 70))
    exif = image.getexif()
    if orientation is not None:
        exif[0x0112] = orientation
    image.info["exif"] = exif.tobytes()
    turned = ImageOps.exif_transpose(image)
    left, top, right, bottom = turned.getbbox() or (0, 0, 0, 0)
    w, h = turned.size
    seen = Box(left / w, top / h, (right - left) / w, (bottom - top) / h)

    assert _close(upright(stored, orientation), seen)


def test_each_region_is_the_face_it_overlaps_most() -> None:
    faces = [Box(0.1, 0.1, 0.2, 0.2), Box(0.6, 0.1, 0.2, 0.2)]
    regions = [Box(0.62, 0.12, 0.2, 0.2), Box(0.11, 0.1, 0.2, 0.2), Box(0.4, 0.7, 0.1, 0.1)]
    # The third is over no face.
    assert matches(regions, faces) == {0: 1, 1: 0}


def test_a_region_must_overlap_by_half() -> None:
    face = Box(0.0, 0.0, 0.2, 0.2)
    assert matches([Box(0.1, 0.0, 0.2, 0.2)], [face]) == {}  # IoU 1/3
    assert matches([Box(0.04, 0.0, 0.2, 0.2)], [face]) == {0: 0}  # IoU 2/3


def test_of_two_regions_over_one_face_the_closer_has_it() -> None:
    face = Box(0.4, 0.4, 0.2, 0.2)
    assert matches([Box(0.43, 0.4, 0.2, 0.2), Box(0.41, 0.4, 0.2, 0.2)], [face]) == {1: 0}


def test_a_region_in_a_turned_photo_matches_the_face_in_the_upright_one() -> None:
    # Stored on its side (orientation 6), the region is near the top left; upright,
    # the face the detector finds is near the top right.
    [region] = named_regions([_info(_region(X=0.2, Y=0.3, W=0.2, H=0.2))], 6)
    detected = Box(0.6, 0.1, 0.2, 0.2)
    assert _close(region.box, Box(0.6, 0.1, 0.2, 0.2))
    assert matches([region.box], [detected, Box(0.1, 0.1, 0.2, 0.2)]) == {0: 0}
