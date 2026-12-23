"""Scored items for the quality benches: 100k by default, with signals drawn so a
realistic share is flagged."""

import datetime as dt

import numpy as np
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from photo_triage.db.models import Item, MediaType, Quality

ITEMS = 100_000
NOW = dt.datetime(2026, 11, 29, tzinfo=dt.UTC)


def insert_scored(migrated: Engine, seed: int) -> None:
    """`ITEMS` active photos, each with quality signals."""
    rng = np.random.default_rng(seed)

    def signal() -> list[float]:
        return rng.beta(1.2, 1.2, ITEMS).tolist()

    blur, exposure, resolution, aesthetic = signal(), signal(), signal(), signal()
    junk, brightness = rng.beta(1, 4, ITEMS).tolist(), rng.random(ITEMS).tolist()
    with Session(migrated) as session, session.begin():
        session.execute(
            sa.insert(Item),
            [
                {
                    "id": i + 1,
                    "content_hash": f"{i:064x}",
                    "path": f"photos/{i}.jpg",
                    "media_type": MediaType.PHOTO,
                    "status": "active",
                    "file_size_bytes": 1,
                    "file_mtime_ns": 0,
                    "first_seen_at": NOW,
                    "last_seen_at": NOW,
                    "damaged": False,
                }
                for i in range(ITEMS)
            ],
        )
        session.execute(
            sa.insert(Quality),
            [
                {
                    "item_id": i + 1,
                    "blur": blur[i],
                    "exposure": exposure[i],
                    "dark_clipped_fraction": 0.0,
                    "bright_clipped_fraction": 0.0,
                    "mean_brightness": brightness[i],
                    "resolution": resolution[i],
                    "aesthetic": aesthetic[i],
                    "junk_label": "screenshot",
                    "junk_score": junk[i],
                }
                for i in range(ITEMS)
            ],
        )
