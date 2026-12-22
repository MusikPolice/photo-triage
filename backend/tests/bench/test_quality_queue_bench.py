"""How long the quality review queue takes to work out over 100k scored items
(#174, plan §6.8).

Not in the default suite: `just bench` runs it. The queue is worked out on each
`POST /api/quality/next`, since whether an item is flagged depends on weights and
thresholds that can change: it reads every active item's signals, flags them
(`photo_triage.flagging`) and orders the flagged ones. Target: 1 s.
"""

import datetime as dt
import time

import numpy as np
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from photo_triage.api.quality import queue
from photo_triage.db.models import Item, MediaType, Quality
from photo_triage.flagging import QualityRules

pytestmark = pytest.mark.bench

ITEMS = 100_000
TARGET_S = 1.0
NOW = dt.datetime(2026, 11, 29, tzinfo=dt.UTC)
RULES = QualityRules(
    weights={"blur": 0.35, "exposure": 0.2, "resolution": 0.15, "aesthetic": 0.3},
    quality_threshold=0.35,
    junk_threshold=0.7,
)


def test_the_queue_over_100k_items(migrated: Engine) -> None:
    rng = np.random.default_rng(174)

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

    with Session(migrated) as session:
        started = time.perf_counter()
        waiting = queue(session, RULES)
        elapsed_s = time.perf_counter() - started

    print(f"\n{len(waiting)} of {ITEMS} queued in {elapsed_s * 1000:.0f} ms")
    assert len(waiting) > ITEMS // 20
    assert elapsed_s < TARGET_S
