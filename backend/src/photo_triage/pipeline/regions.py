"""Named face regions in a file's metadata, imported as labelled faces (plan §6.9 step 1).

The names are in `XMP-iptcExt:PersonInImage` and in the MWG regions'
(`XMP-mwg-rs:RegionInfo`, plan §6.10), as Apple Photos, digiKam and Lightroom export
them. Only regions of type `Face` with a name are imported. An MWG area is
normalised, with `X` and `Y` at its centre, and is in the picture's stored
orientation: the MWG guidelines put the EXIF orientation outside it. So it's turned
by the orientation here, to be a share of the upright picture as the faces' boxes
are.

The `faces` stage then matches each imported region to the detected face it overlaps
most (`matches`), since ArcFace embeds a face from the detector's landmarks, which a
region doesn't have.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

REGION_TAG = "XMP-mwg-rs:RegionInfo"
PEOPLE_TAG = "XMP-iptcExt:PersonInImage"
SAME_FACE_IOU = 0.5
"""Boxes that overlap by at least this much (intersection over union) are one face."""


@dataclass(frozen=True)
class Box:
    """A share of the picture's width and height, from its top left."""

    x: float
    y: float
    w: float
    h: float

    def iou(self, other: "Box") -> float:
        """Their intersection over their union, 0 to 1."""
        w = max(0.0, min(self.x + self.w, other.x + other.w) - max(self.x, other.x))
        h = max(0.0, min(self.y + self.h, other.y + other.h) - max(self.y, other.y))
        both = w * h
        either = self.w * self.h + other.w * other.h - both
        return both / either if either > 0 else 0.0


@dataclass(frozen=True)
class Region:
    """A named face, its box in the upright picture."""

    name: str
    box: Box


def named_regions(infos: Sequence[Any], orientation: int | None) -> tuple[Region, ...]:
    """The named `Face` regions in `infos`, the values of `REGION_TAG` as exiftool
    reads them with `-struct`, turned by the EXIF `orientation`, each once. A region
    with no name, another type, or an area that's missing, not normalised or empty
    is left out."""
    found: dict[Region, None] = {}
    for info in infos:
        if not isinstance(info, Mapping):
            continue
        for region in _listed(info.get("RegionList")):  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            name = _name(region.get("Name"))
            box = _area(region.get("Area"))
            if str(region.get("Type", "")).lower() == "face" and name and box is not None:
                found[Region(name, upright(box, orientation))] = None
    return tuple(found)


def people(listed: Sequence[Any], regions: Sequence[Region]) -> tuple[str, ...]:
    """Everyone the file names: `listed`, the values of `PEOPLE_TAG`, then the
    `regions`' names, each once."""
    names = [_name(name) for value in listed for name in _flat(value)]
    names += [region.name for region in regions]
    return tuple(dict.fromkeys(name for name in names if name))


def upright(box: Box, orientation: int | None) -> Box:
    """`box`, in the picture as stored, in the picture turned by the EXIF
    `orientation` (1 to 8) as `PIL.ImageOps.exif_transpose` turns it."""
    ends = ((box.x, box.y), (box.x + box.w, box.y + box.h))
    corners = [_turn(x, y, orientation) for x, y in ends]
    left, right = sorted(x for x, _ in corners)
    top, bottom = sorted(y for _, y in corners)
    return Box(left, top, right - left, bottom - top)


def matches(regions: Sequence[Box], faces: Sequence[Box]) -> dict[int, int]:
    """Which of `faces` each of `regions` is, by index: the face it overlaps most,
    by at least `SAME_FACE_IOU`. Each face is one region's at most, so of two
    regions over one face, the one overlapping it more has it."""
    pairs = sorted(
        (
            (-region.iou(face), r, f)
            for r, region in enumerate(regions)
            for f, face in enumerate(faces)
            if region.iou(face) >= SAME_FACE_IOU
        ),
    )
    found: dict[int, int] = {}
    taken: set[int] = set()
    for _, r, f in pairs:
        if r not in found and f not in taken:
            found[r] = f
            taken.add(f)
    return found


def _turn(x: float, y: float, orientation: int | None) -> tuple[float, float]:
    """Where the point (`x`, `y`) of the stored picture is once it's upright."""
    match orientation:
        case 2:  # mirrored left to right
            return 1 - x, y
        case 3:  # turned 180°
            return 1 - x, 1 - y
        case 4:  # mirrored top to bottom
            return x, 1 - y
        case 5:  # mirrored along the diagonal from the top left
            return y, x
        case 6:  # to be turned 90° clockwise
            return 1 - y, x
        case 7:  # mirrored along the other diagonal
            return 1 - y, 1 - x
        case 8:  # to be turned 90° anticlockwise
            return y, 1 - x
        case _:
            return x, y


def _area(area: Any) -> Box | None:
    """An MWG area as a box from its top left, within the picture, or None."""
    if not isinstance(area, Mapping):
        return None
    if str(area.get("Unit", "normalized")).lower() != "normalized":  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        return None
    try:
        x, y, w, h = (float(area[key]) for key in ("X", "Y", "W", "H"))  # pyright: ignore[reportUnknownArgumentType]
    except (KeyError, TypeError, ValueError):
        return None
    left, top = max(x - w / 2, 0.0), max(y - h / 2, 0.0)
    right, bottom = min(x + w / 2, 1.0), min(y + h / 2, 1.0)
    if right <= left or bottom <= top:
        return None
    return Box(left, top, right - left, bottom - top)


def _name(value: Any) -> str:
    # exiftool gives a name that looks like a number as one.
    return str(value).strip() if isinstance(value, str | int | float) else ""


def _flat(value: Any) -> list[Any]:
    """A list's items; exiftool gives a list of one as the item alone."""
    return value if isinstance(value, list) else [value]  # pyright: ignore[reportUnknownVariableType]


def _listed(value: Any) -> list[Mapping[str, Any]]:
    """A struct list's items."""
    return [item for item in _flat(value) if isinstance(item, Mapping)]  # pyright: ignore[reportUnknownVariableType]
