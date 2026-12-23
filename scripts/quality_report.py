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

With `--top N`, the verdicts on the N worst flagged items, in the review queue's
order (kept items included, so the N stay the same as they're reviewed): each one
kept on the Quality page is a false positive, the rest rightly flagged, by reason.
It also lists the N, as dry-run lightbox links to work through, after the numbers.
The links are for the dev machine: don't paste them anywhere.

`--top N --keep P [P ...]` records your false positives: a Keep, through the dry
run's API (`POST /api/quality/{id}/decide`), for the items at those positions in
the list. The positions don't move as items are kept, since kept items stay in it.
Keep only writes the dry run's database: its metadata writes are dry runs.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.error
import urllib.request
import uuid
from collections import Counter
from pathlib import Path

import numpy as np

from photo_triage.flagging import Columns, QualityRules, count_reasons, judge_columns
from photo_triage.settings import QUALITY_SIGNALS, Settings, check_weights

DEFAULT_DB = Path.home() / ".cache/photo-triage/dry-run/data/photo-triage.db"
PERCENTILES = (1, 5, 10, 25, 50, 75, 90, 95, 99)
QUALITY_THRESHOLDS = (0.25, 0.30, 0.35, 0.40, 0.45, 0.50)
JUNK_THRESHOLDS = (0.5, 0.6, 0.7, 0.8, 0.9)


DRY_RUN = "http://localhost:8010"
"""The dry run's app (`DRY_RUN_PORT`'s default)."""
LIGHTBOX = DRY_RUN + "/?item={}"


def read(db: Path) -> tuple[np.ndarray, Columns, dict[str, float] | None, set[int]]:
    """The active items' ids and signals, scored or damaged; the saved weights if
    any; and the items kept on the Quality page (a quality Keep not undone)."""
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        kept = {
            r[0]
            for r in connection.execute(
                "SELECT item_id FROM reviews WHERE kind = 'quality' AND decision = 'keep' "
                "AND undone_at IS NULL"
            )
        }
        rows = connection.execute(
            "SELECT items.id, items.damaged, quality.blur, quality.exposure, quality.resolution, "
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
    ids, damaged, blur, exposure, resolution, brightness, aesthetic, junk, label = zip(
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
        weights = dict(check_weights(json.loads(saved[0])))
    return np.array(ids, dtype=np.int64), columns, weights, kept


def percentiles(name: str, values: np.ndarray) -> str:
    present = values[~np.isnan(values)]
    if not len(present):
        return f"{name:<16} (none)"
    cells = " ".join(f"{np.percentile(present, p):5.2f}" for p in PERCENTILES)
    return f"{name:<16} {cells}   n={len(present):,}"


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("db", nargs="?", type=Path, default=DEFAULT_DB)
    parser.add_argument("--top", type=int, metavar="N", help="tally verdicts on the N worst")
    parser.add_argument(
        "--keep", type=int, nargs="+", metavar="P", help="keep the items at these positions"
    )
    args = parser.parse_args()
    if args.keep and not args.top:
        parser.error("--keep needs --top, whose list the positions are in")
    ids, columns, saved, kept = read(args.db)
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

    if args.keep:
        rows = worst_first(ids, columns, current)[: args.top]
        for position in args.keep:
            if not 1 <= position <= len(rows):
                sys.exit(f"No item {position} in the top {len(rows)}")
            keep(int(ids[rows[position - 1]]))
        ids, columns, saved, kept = read(args.db)
    if args.top:
        verdicts(ids, columns, current, kept, args.top)


def keep(item_id: int) -> None:
    """Keep an item through the dry run's API, as the Quality page would."""
    body = json.dumps({"reviewer": uuid.uuid4().hex[:16], "action": "keep"}).encode()
    request = urllib.request.Request(
        f"{DRY_RUN}/api/quality/{item_id}/decide",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
    except urllib.error.HTTPError as e:
        if e.code != 404:  # 404: already kept, so no longer waiting
            sys.exit(f"Keeping item {item_id} failed: HTTP {e.code} {e.read().decode()}")
    print(f"Kept item {item_id}")


def worst_first(ids: np.ndarray, columns: Columns, rules: QualityRules) -> list[int]:
    """The flagged rows, worst first, as the review queue orders them
    (`photo_triage.api.quality.queue`): damaged, then by the lower of the composite
    and one less the junk score, then by id."""
    judged = judge_columns(columns, rules)
    badness = np.fmin(judged.composite, 1.0 - np.nan_to_num(columns.junk_score, nan=0.0))
    badness = np.where(columns.damaged, -1.0, badness)
    flagged = np.flatnonzero(judged.flagged)
    return [int(r) for r in flagged[np.lexsort((ids[flagged], badness[flagged]))]]


def verdicts(
    ids: np.ndarray, columns: Columns, rules: QualityRules, kept: set[int], top: int
) -> None:
    rows = worst_first(ids, columns, rules)[:top]
    reasons = judge_columns(columns, rules).reasons
    by_reason: dict[str, list[int]] = {}
    for row in rows:
        for reason in reasons.get(row, ()):
            counts = by_reason.setdefault(reason, [0, 0])
            counts[int(ids[row]) in kept] += 1
    false_positives = sum(int(ids[r]) in kept for r in rows)
    print(f"\nVerdicts on the {len(rows)} worst flagged (kept = false positive):")
    right = len(rows) - false_positives
    share = 100 * right / max(len(rows), 1)
    print(f"  rightly flagged {right}, false positives {false_positives} ({share:.0f}% right)")
    print(f"  {'reason':<26} {'right':>6} {'false':>6} {'right %':>8}")
    for reason, (r, f) in sorted(by_reason.items(), key=lambda kv: -sum(kv[1])):
        print(f"  {reason:<26} {r:>6} {f:>6} {100 * r / (r + f):>7.0f}%")
    print("\nThe items, worst first, for the dev machine only (don't paste these):")
    for n, row in enumerate(rows, 1):
        mark = "kept" if int(ids[row]) in kept else ""
        print(f"  {n:>3}. {LIGHTBOX.format(int(ids[row]))} {mark}")


if __name__ == "__main__":
    main()
