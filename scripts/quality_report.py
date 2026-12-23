"""Quality scores over a library, for calibrating the thresholds (#179, plan §12
"Threshold calibration"). Dev only.

    uv run --no-sync --project backend python scripts/quality_report.py [DB]

Reads a database read-only (default: the dry run's,
~/.cache/photo-triage/dry-run/data/photo-triage.db, as `just dry-run-full` leaves
it) and prints numbers only, never a photo or a path, so its output can go in a PR:

- each signal's distribution over the active scored items, as percentiles;
- the junk kinds, and how many items score above each junk threshold;
- how many items each candidate pair of thresholds would flag, and by which
  reason, worked out by `photo_triage.flagging` as the app does, with the weights
  in force (saved from the Tune panel, or `QUALITY_WEIGHTS`).
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from pathlib import Path

import numpy as np

from photo_triage.flagging import Columns, QualityRules, count_reasons, judge_columns
from photo_triage.settings import QUALITY_SIGNALS, Settings, check_weights

DEFAULT_DB = Path.home() / ".cache/photo-triage/dry-run/data/photo-triage.db"
PERCENTILES = (1, 5, 10, 25, 50, 75, 90, 95, 99)
QUALITY_THRESHOLDS = (0.25, 0.30, 0.35, 0.40, 0.45, 0.50)
JUNK_THRESHOLDS = (0.5, 0.6, 0.7, 0.8, 0.9)


def read(db: Path) -> tuple[Columns, dict[str, float] | None]:
    """The active items' signals, scored or damaged, and the saved weights if any."""
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT items.damaged, quality.blur, quality.exposure, quality.resolution, "
            "quality.mean_brightness, quality.aesthetic, quality.junk_score, "
            "quality.junk_label FROM items LEFT JOIN quality ON quality.item_id = items.id "
            "WHERE items.status = 'active' AND (quality.item_id IS NOT NULL OR items.damaged)"
        ).fetchall()
        try:
            saved = connection.execute("SELECT weights FROM quality_settings").fetchone()
        except sqlite3.OperationalError:
            saved = None
    finally:
        connection.close()
    if not rows:
        sys.exit(f"No scored items in {db}")
    damaged, blur, exposure, resolution, brightness, aesthetic, junk, label = zip(
        *rows, strict=True
    )

    def column(values: tuple[float | None, ...]) -> np.ndarray:
        return np.array(values, dtype=np.float64)

    columns = Columns(
        blur=column(blur),
        exposure=column(exposure),
        resolution=column(resolution),
        mean_brightness=column(brightness),
        aesthetic=column(aesthetic),
        junk_score=column(junk),
        junk_label=list(label),
        damaged=np.array(damaged, dtype=np.bool_),
    )
    weights = None
    if saved is not None:
        import json

        weights = dict(check_weights(json.loads(saved[0])))
    return columns, weights


def percentiles(name: str, values: np.ndarray) -> str:
    present = values[~np.isnan(values)]
    if not len(present):
        return f"{name:<16} (none)"
    cells = " ".join(f"{np.percentile(present, p):5.2f}" for p in PERCENTILES)
    return f"{name:<16} {cells}   n={len(present):,}"


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("db", nargs="?", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    columns, saved = read(args.db)
    defaults = Settings.model_construct()  # no .env: the field defaults
    weights = saved or dict(defaults.quality_weights)
    total = len(columns.blur)
    print(
        f"{total:,} active items scored or damaged; weights {weights}"
        f" ({'saved' if saved else 'QUALITY_WEIGHTS default'})\n"
    )

    print(f"{'Percentiles':<16} " + " ".join(f"{'p' + str(p):>5}" for p in PERCENTILES))
    signals = {name: getattr(columns, name) for name in QUALITY_SIGNALS}
    for name, values in signals.items():
        print(percentiles(name, values))
    print(percentiles("mean brightness", columns.mean_brightness))
    print(percentiles("junk score", columns.junk_score))
    composite = judge_columns(columns, QualityRules(weights, 0.0, 1.0)).composite
    print(percentiles("composite", composite))
    print(f"damaged          {int(columns.damaged.sum()):,}\n")

    labels = Counter(columns.junk_label)
    print("Junk kinds (the likeliest for each item):")
    for kind, n in labels.most_common():
        print(f"  {kind or '(none)':<22} {n:,}")
    junk = np.nan_to_num(columns.junk_score, nan=0.0)
    print(
        "Above each junk threshold: "
        + ", ".join(f"{t}: {int((junk > t).sum()):,}" for t in JUNK_THRESHOLDS)
    )
    print()

    print(f"Flagged at each pair of thresholds (quality below / junk above), of {total:,}:")
    header = f"{'':>8}" + "".join(f"{'junk ' + str(j):>12}" for j in JUNK_THRESHOLDS)
    print(header)
    for q in QUALITY_THRESHOLDS:
        cells = []
        for j in JUNK_THRESHOLDS:
            rules = QualityRules(weights=weights, quality_threshold=q, junk_threshold=j)
            counted = count_reasons(columns, rules)
            cells.append(f"{counted.flagged:>7,} {100 * counted.flagged / total:3.0f}%")
        print(f"{'q ' + format(q, '.2f'):>8}" + "".join(f"{c:>12}" for c in cells))
    print()

    current = QualityRules(
        weights=weights,
        quality_threshold=defaults.quality_threshold,
        junk_threshold=defaults.junk_threshold,
    )
    counted = count_reasons(columns, current)
    print(
        f"At the defaults (quality {current.quality_threshold}, junk "
        f"{current.junk_threshold}): {counted.flagged:,} flagged, by reason:"
    )
    for reason, n in counted.reasons.items():
        print(f"  {reason:<26} {n:,}")


if __name__ == "__main__":
    main()
