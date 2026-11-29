"""How long flagging 100k scored items takes, reasons included (#173, plan §6.8).

Not in the default suite: `just bench` runs it. The composite and the flags are
worked out when read, so the review queue does this on every load. The signals are
random, spread so that about a sixth of the items are flagged, each with its
reasons. Target: 200 ms.
"""

import time

import numpy as np
import pytest

from photo_triage.flagging import Columns, QualityRules, judge_columns

pytestmark = pytest.mark.bench

ITEMS = 100_000
TARGET_S = 0.2
RULES = QualityRules(
    weights={"blur": 0.35, "exposure": 0.2, "resolution": 0.15, "aesthetic": 0.3},
    quality_threshold=0.35,
    junk_threshold=0.7,
)


def test_flagging_100k_items() -> None:
    rng = np.random.default_rng(173)

    def signal() -> np.ndarray:
        return rng.beta(1.2, 1.2, ITEMS)

    aesthetic = signal()
    aesthetic[rng.random(ITEMS) < 0.1] = np.nan
    columns = Columns(
        blur=signal(),
        exposure=signal(),
        resolution=signal(),
        mean_brightness=rng.random(ITEMS),
        aesthetic=aesthetic,
        junk_score=rng.beta(1, 4, ITEMS),
        junk_label=["screenshot"] * ITEMS,
        damaged=rng.random(ITEMS) < 0.001,
    )

    started = time.perf_counter()
    judged = judge_columns(columns, RULES)
    elapsed_s = time.perf_counter() - started

    flagged = int(judged.flagged.sum())
    print(f"\n{flagged} of {ITEMS} flagged in {elapsed_s * 1000:.0f} ms")
    assert len(judged.reasons) == flagged > ITEMS // 20
    assert elapsed_s < TARGET_S
