"""`GET /api/map/points`: the current layout, for the map (plan §6.4).

The browser takes every point at once as one compact binary array, which it reads
with typed arrays and no parsing. Little-endian throughout:

    offset  size  field
    0       4     magic, b"PTMP"
    4       2     u16 format version, `FORMAT_VERSION`
    6       2     u16 reserved, 0
    8       4     u32 layout version, or 0 when there's no layout yet
    12      4     u32 N, the number of points
    16      4N    u32 item ids, ascending
    16+4N   4N    f32 x, in [0, 1] (the longer axis spans it)
    16+8N   4N    f32 y
    16+12N  4N    i32 capture day: days from 1970-01-01 to `taken_at_local`'s date,
                  or `NO_DAY` when it's unknown
    16+16N  N     u8 media type: 0 photo, 1 video
    16+17N  N     u8 composite quality score, 0 to `QUALITY_STEPS` for 0 to 1, by
                  the weights in force (`photo_triage.tuning`), or `NOT_SCORED`

So 18 bytes a point, 1.8 MB for 100k, and every 4-byte column starts on a 4-byte
boundary. The layout version also goes in the ETag, so a browser that has this
layout gets a 304. Capture dates and scores change without a new layout (a re-read
of the metadata, a new score, saved weights), so the ETag also covers the body.
"""

import datetime as dt
import hashlib
import struct
from collections.abc import Mapping, Sequence
from typing import Annotated, cast

import numpy as np
import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from starlette.responses import Response

from photo_triage.api.deps import DbSession, get_settings
from photo_triage.db.models import Item, ItemStatus, Layout, MediaType, Quality
from photo_triage.flagging import weighted_composite
from photo_triage.settings import QUALITY_SIGNALS, Settings
from photo_triage.tuning import rules_in_force
from photo_triage.worker.layout_schedule import latest_version

router = APIRouter()

MAGIC = b"PTMP"
FORMAT_VERSION = 2
HEADER = struct.Struct("<4sHHII")
NO_DAY = -(2**31)
"""The capture day of an item with no `taken_at_local`."""
MEDIA_TYPES = {MediaType.PHOTO: 0, MediaType.VIDEO: 1}
QUALITY_STEPS = 254
"""A composite of 1 is this; 0 is 0. A step is about 0.004, finer than a colour ramp
shows."""
NOT_SCORED = 255
"""The quality byte of an item with no composite yet."""
CACHE_CONTROL = "private, no-cache"
_EPOCH = dt.date(1970, 1, 1)


def points_query(
    version: int,
) -> sa.Select[int, float, float, dt.datetime | None, MediaType, float, float, float, float | None]:
    """The points of layout `version` whose items are still active, by item id, with
    their quality signals (None until scored)."""
    return (
        sa.select(
            Layout.item_id,
            Layout.x,
            Layout.y,
            Item.taken_at_local,
            Item.media_type,
            Quality.blur,
            Quality.exposure,
            Quality.resolution,
            Quality.aesthetic,
        )
        .join(Item, Item.id == Layout.item_id)
        .outerjoin(Quality, Quality.item_id == Layout.item_id)
        .where(Layout.layout_version == version, Item.status == ItemStatus.ACTIVE)
        .order_by(Layout.item_id)
    )


type Row = tuple[
    int,
    float,
    float,
    dt.datetime | None,
    MediaType,
    float | None,
    float | None,
    float | None,
    float | None,
]
"""Item id, x, y, capture time, media type, then each of `QUALITY_SIGNALS` (blur,
exposure, resolution, aesthetic), None until scored."""


def quality_bytes(rows: Sequence[Row], weights: Mapping[str, float]) -> np.ndarray:
    """Each row's composite as a byte: 0 to `QUALITY_STEPS`, or `NOT_SCORED`."""
    count = len(rows)
    signals = {
        name: np.fromiter(
            (np.nan if (v := r[5 + i]) is None else float(v) for r in rows),  # pyright: ignore[reportArgumentType]
            dtype=np.float64,
            count=count,
        )
        for i, name in enumerate(QUALITY_SIGNALS)
    }
    composite = weighted_composite(signals, weights) if count else np.empty(0)
    scaled = np.rint(np.clip(np.nan_to_num(composite, nan=0.0), 0, 1) * QUALITY_STEPS)
    return np.where(np.isnan(composite), NOT_SCORED, scaled).astype("u1")


def encode(version: int, rows: Sequence[Row], weights: Mapping[str, float]) -> bytes:
    """The binary array in the module docstring."""
    count = len(rows)
    ids = np.fromiter((r[0] for r in rows), dtype="<u4", count=count)
    xs = np.fromiter((r[1] for r in rows), dtype="<f4", count=count)
    ys = np.fromiter((r[2] for r in rows), dtype="<f4", count=count)
    days = np.fromiter(
        (NO_DAY if r[3] is None else (r[3].date() - _EPOCH).days for r in rows),
        dtype="<i4",
        count=count,
    )
    kinds = np.fromiter((MEDIA_TYPES[r[4]] for r in rows), dtype="u1", count=count)
    quality = quality_bytes(rows, weights)
    header = HEADER.pack(MAGIC, FORMAT_VERSION, 0, version, count)
    return b"".join([header, *(a.tobytes() for a in (ids, xs, ys, days, kinds, quality))])


@router.get(
    "/map/points",
    response_class=Response,
    responses={
        200: {
            "content": {"application/octet-stream": {}},
            "description": "Every point of the current layout, in the binary format "
            "described in `photo_triage.api.map_points`",
        },
        304: {"description": "Unchanged since the copy the browser has"},
    },
)
def points(
    request: Request, session: DbSession, settings: Annotated[Settings, Depends(get_settings)]
) -> Response:
    """The current map layout as a compact binary array: item id, x, y, capture day,
    media type and composite quality score per point."""
    version = session.scalar(latest_version()) or 0
    rows = cast(Sequence[Row], session.execute(points_query(version)).all())
    body = encode(version, rows, rules_in_force(session, settings).weights)
    etag = f'"{version:x}-{hashlib.blake2b(body, digest_size=8).hexdigest()}"'
    headers = {"Cache-Control": CACHE_CONTROL, "ETag": etag}
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/octet-stream", headers=headers)
