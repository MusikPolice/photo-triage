"""How people and face regions are written (plan §6.10): exiftool's structure syntax,
the file's other regions kept, and names composed with the file's."""

from photo_triage.pipeline.writeback import (
    Container,
    Field,
    exiftool_args,
    file_regions,
    merged_region_info,
)

ADA = {"name": "Ada", "x": 0.5, "y": 0.4, "w": 0.2, "h": 0.3}
CAMERA_FACE = {
    "Area": {"X": 0.1, "Y": 0.1, "W": 0.05, "H": 0.05, "Unit": "normalized"},
    "Type": "Face",
}
FOCUS = {"Area": {"X": 0.9, "Y": 0.9, "W": 0.1, "H": 0.1, "Unit": "normalized"}, "Type": "Focus"}
OLD_NAME = {
    "Area": {"X": 0.3, "Y": 0.3, "W": 0.1, "H": 0.1, "Unit": "normalized"},
    "Name": "Old Name",
    "Type": "Face",
}


def test_people_are_a_list_tag() -> None:
    assert exiftool_args(Container.JPEG, {Field.PEOPLE: ["Ada", "Bo"]}) == [
        "-XMP-iptcExt:PersonInImage=Ada",
        "-XMP-iptcExt:PersonInImage=Bo",
    ]
    assert exiftool_args(Container.HEIC, {Field.PEOPLE: []}) == ["-XMP-iptcExt:PersonInImage="]


def test_regions_are_written_whole_in_structure_syntax() -> None:
    info = merged_region_info(None, [ADA], (640, 480))
    [arg] = exiftool_args(Container.JPEG, {Field.REGIONS: [ADA]}, info)
    assert arg == (
        "-XMP-mwg-rs:RegionInfo={AppliedToDimensions={W=640,H=480,Unit=pixel},"
        "RegionList=[{Area={X=0.5,Y=0.4,W=0.2,H=0.3,Unit=normalized},Name=Ada,Type=Face}]}"
    )


def test_a_name_s_structure_characters_are_escaped() -> None:
    odd = {**ADA, "name": " O'Brien, Jr. {x}[=|]"}
    [arg] = exiftool_args(
        Container.JPEG, {Field.REGIONS: [odd]}, merged_region_info(None, [odd], None)
    )
    assert "Name=| O'Brien|, Jr. |{x|}|[|=|||]," in arg


def test_no_regions_left_clears_the_tag() -> None:
    info = merged_region_info({"RegionList": [OLD_NAME]}, [], (640, 480))
    assert exiftool_args(Container.JPEG, {Field.REGIONS: []}, info) == ["-XMP-mwg-rs:RegionInfo="]


def test_the_file_s_other_regions_and_size_stay_and_its_named_faces_are_replaced() -> None:
    file_info = {
        "AppliedToDimensions": {"W": 4032, "H": 3024, "Unit": "pixel"},
        "RegionList": [CAMERA_FACE, OLD_NAME, FOCUS],
    }
    info = merged_region_info(file_info, [ADA], (640, 480))
    assert info["AppliedToDimensions"] == {"W": 4032, "H": 3024, "Unit": "pixel"}
    assert info["RegionList"] == [
        CAMERA_FACE,
        FOCUS,
        {
            "Area": {"X": 0.5, "Y": 0.4, "W": 0.2, "H": 0.3, "Unit": "normalized"},
            "Name": "Ada",
            "Type": "Face",
        },
    ]


def test_a_list_of_one_region_is_read() -> None:
    # exiftool gives a list of one as the item alone.
    assert file_regions({"RegionList": OLD_NAME}) == [
        {"name": "Old Name", "x": 0.3, "y": 0.3, "w": 0.1, "h": 0.1}
    ]
    assert file_regions({"RegionList": [CAMERA_FACE, FOCUS]}) == []
    assert file_regions(None) == []
