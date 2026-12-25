"""Face crops for the People page (plan §6.9 step 3), cut on demand and cached.

A face can be a few pixels across in a thumbnail, so each crop is cut from the
original photo, turned upright, or from the video frame it was found in. It's a
square around the face's box with `MARGIN` of the box's longer side on every side,
moved inside the picture where it would run over an edge, and scaled to `CROP_PX`.
A JPEG is decoded only as large as the crop needs (Pillow's draft mode).

Crops are kept in `DATA_DIR/derived/face-crops`, named by the face and its box, so a
face whose box changes gets a new crop. They're written through
`photo_triage.files.replace_derived`, so a half-written crop is never served.
"""

import hashlib
import io
import math
import os
import tempfile
from pathlib import Path

from PIL import Image, ImageOps

from photo_triage.files import remove_derived, replace_derived
from photo_triage.pipeline.pictures import decode
from photo_triage.pipeline.regions import Box

CROPS_FOLDER = "face-crops"
CROP_PX = 160
MARGIN = 0.25
"""Around the box, as a share of its longer side, on each side."""
_JPEG_QUALITY = 85
_ORIENTATION = 0x0112
_SIDEWAYS = frozenset({5, 6, 7, 8})
"""EXIF orientations that turn the picture a quarter, so width and height swap."""


class CropError(Exception):
    """The picture the face is in can't be read."""


def crop_path(derived_dir: Path, face_id: int, box: Box) -> Path:
    key = hashlib.sha256(repr((box.x, box.y, box.w, box.h)).encode()).hexdigest()[:12]
    return derived_dir / CROPS_FOLDER / f"{face_id}-{key}.jpg"


def square(box: Box, width_px: int, height_px: int) -> tuple[int, int, int, int]:
    """The square to cut, in pixels of a `width_px` by `height_px` picture: around
    `box`, with the margin, and within the picture where it fits."""
    side = max(box.w * width_px, box.h * height_px) * (1 + 2 * MARGIN)
    side = max(1.0, min(side, width_px, height_px))
    centre_x = (box.x + box.w / 2) * width_px
    centre_y = (box.y + box.h / 2) * height_px
    left = min(max(centre_x - side / 2, 0.0), width_px - side)
    top = min(max(centre_y - side / 2, 0.0), height_px - side)
    return round(left), round(top), round(left + side), round(top + side)


def cut(source: Path, box: Box) -> bytes:
    """The crop of `box` in the picture at `source`, as JPEG bytes."""

    def crop(image: Image.Image) -> Image.Image:
        # Ask for just enough pixels for the crop to be CROP_PX across.
        upright_w, upright_h = image.size
        if image.getexif().get(_ORIENTATION) in _SIDEWAYS:
            upright_w, upright_h = upright_h, upright_w
        side_px = max(box.w * upright_w, box.h * upright_h) * (1 + 2 * MARGIN)
        scale = min(1.0, CROP_PX / side_px) if side_px > 0 else 1.0
        image.draft("RGB", (math.ceil(image.width * scale), math.ceil(image.height * scale)))
        upright = ImageOps.exif_transpose(image).convert("RGB")
        cropped = upright.crop(square(box, upright.width, upright.height))
        return cropped.resize((CROP_PX, CROP_PX), Image.Resampling.LANCZOS)

    try:
        picture, _ = decode(source, crop)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as e:
        raise CropError(f"can't read {source.name}: {e}") from e
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=_JPEG_QUALITY)
    return out.getvalue()


def cached(derived_dir: Path, face_id: int, box: Box, source: Path) -> Path:
    """The crop's file, cut from `source` and stored first if it isn't yet."""
    target = crop_path(derived_dir, face_id, box)
    if target.is_file():
        return target
    data = cut(source, box)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=target.parent, prefix=f"{target.stem}.", suffix=".tmp")
    staged = Path(name)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        replace_derived(derived_dir, staged, target)
    finally:
        remove_derived(derived_dir, staged)  # already gone once swapped in
    return target
