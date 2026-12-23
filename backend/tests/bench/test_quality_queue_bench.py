"""How long the quality review queue takes to work out over 100k scored items
(#174, plan §6.8).

Not in the default suite: `just bench` runs it. The queue is worked out on each
`POST /api/quality/next`, since whether an item is flagged depends on weights and
thresholds that can change: it reads every active item's signals, flags them
(`photo_triage.flagging`) and orders the flagged ones. Target: 1 s.
"""

import time

import pytest
from scored import ITEMS, insert_scored
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from photo_triage.api.quality import queue
from photo_triage.flagging import QualityRules

pytestmark = pytest.mark.bench

TARGET_S = 1.0
RULES = QualityRules(
    weights={"blur": 0.35, "exposure": 0.2, "resolution": 0.15, "aesthetic": 0.3},
    quality_threshold=0.35,
    junk_threshold=0.7,
)


def test_the_queue_over_100k_items(migrated: Engine) -> None:
    insert_scored(migrated, 174)

    with Session(migrated) as session:
        started = time.perf_counter()
        waiting = queue(session, RULES)
        elapsed_s = time.perf_counter() - started

    print(f"\n{len(waiting)} of {ITEMS} queued in {elapsed_s * 1000:.0f} ms")
    assert len(waiting) > ITEMS // 20
    assert elapsed_s < TARGET_S
