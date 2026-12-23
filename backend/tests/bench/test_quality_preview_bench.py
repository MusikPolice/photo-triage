"""How long the Tune panel's preview takes over 100k scored items (#176, plan §6.8).

Not in the default suite: `just bench` runs it. `GET /api/quality/preview` reads
the signals of every item that could wait for review, and counts how many candidate
weights and thresholds would flag, by reason (`photo_triage.flagging.count_reasons`),
as a slider moves. Target: 300 ms.
"""

import time

import pytest
from scored import ITEMS, insert_scored
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from photo_triage.api.quality import preview

pytestmark = pytest.mark.bench

TARGET_S = 0.3


def test_the_preview_over_100k_items(migrated: Engine) -> None:
    insert_scored(migrated, 176)

    with Session(migrated) as session:
        started = time.perf_counter()
        found = preview(
            session,
            blur=0.35,
            exposure=0.2,
            resolution=0.15,
            aesthetic=0.3,
            quality_threshold=0.35,
            junk_threshold=0.7,
        )
        elapsed_s = time.perf_counter() - started

    print(f"\n{found.flagged} of {ITEMS} flagged, {found.reasons}, in {elapsed_s * 1000:.0f} ms")
    assert found.flagged > ITEMS // 20
    assert elapsed_s < TARGET_S
