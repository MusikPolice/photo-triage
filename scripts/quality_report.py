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

The junk sample uses the junk scores as they count (`flagging.junk_scores`), so a
"blank frame" with edges, which isn't flagged, isn't in it.

With `--near junk` or `--near composite`, a sample near a cutoff, where a threshold
is decided: a seeded random `SAMPLES` items scoring in the band around it, so the
same items come back each run, listed by score as dry-run lightbox links to look
at. The links are for the dev machine: don't paste them anywhere. Write the
positions of the ones that really are junk (or, for the composite, really are
poor photos) into a file, and `--verdicts FILE` adds, for each slice of the band,
how many there are and the share really junk: what places the cutoff. For junk,
by kind too. The verdict file is any whitespace- or comma-separated positions;
`#` starts a comment.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

import numpy as np

from photo_triage.flagging import (
    Columns,
    QualityRules,
    count_reasons,
    judge_columns,
    junk_scores,
)
from photo_triage.settings import QUALITY_SIGNALS, Settings, check_weights

DEFAULT_DB = Path.home() / ".cache/photo-triage/dry-run/data/photo-triage.db"
PERCENTILES = (1, 5, 10, 25, 50, 75, 90, 95, 99)
QUALITY_THRESHOLDS = (0.25, 0.30, 0.35, 0.40, 0.45, 0.50)
JUNK_THRESHOLDS = (0.5, 0.6, 0.7, 0.8, 0.9)


LIGHTBOX = "http://localhost:8010/?item={}"
"""An item in the dry run's lightbox (`DRY_RUN_PORT`'s default)."""

SAMPLES = {"junk": (0.6, 0.8, 100), "composite": (0.3, 0.5, 50)}
"""Each sample's band, low to high, and its size."""
SEED = 179
SLICE = 0.05
"""The verdicts are counted in slices of the band this wide."""


def read(db: Path) -> tuple[np.ndarray, Columns, dict[str, float] | None]:
    """The active items' ids and signals, scored or damaged, and the saved weights
    if any."""
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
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
    return np.array(ids, dtype=np.int64), columns, weights


def percentiles(name: str, values: np.ndarray) -> str:
    present = values[~np.isnan(values)]
    if not len(present):
        return f"{name:<16} (none)"
    cells = " ".join(f"{np.percentile(present, p):5.2f}" for p in PERCENTILES)
    return f"{name:<16} {cells}   n={len(present):,}"


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("db", nargs="?", type=Path, default=DEFAULT_DB)
    parser.add_argument("--near", choices=sorted(SAMPLES), help="a sample near this cutoff")
    parser.add_argument("--verdicts", type=Path, metavar="FILE", help="the really-junk positions")
    args = parser.parse_args()
    if args.verdicts and not args.near:
        parser.error("--verdicts needs --near, whose list the positions are in")
    ids, columns, saved = read(args.db)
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
    counted_junk = junk_scores(columns)
    print(percentiles("junk, counted", counted_junk))
    composite = judge_columns(columns, QualityRules(weights, 0.0, 1.0)).composite
    print(percentiles("composite", composite))
    print(f"damaged          {int(columns.damaged.sum()):,}\n")

    labels = Counter(columns.junk_label)
    print("Junk kinds (the likeliest for each item):")
    for kind, n in labels.most_common():
        print(f"  {kind or '(none)':<22} {n:,}")
    gated = int(((np.nan_to_num(columns.junk_score, nan=0.0) > 0) & (counted_junk == 0)).sum())
    print(f"Blank frames with edges, whose junk score doesn't count: {gated:,}")
    print(
        "Above each junk threshold, as counted: "
        + ", ".join(f"{t}: {int((counted_junk > t).sum()):,}" for t in JUNK_THRESHOLDS)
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

    if args.near:
        values = composite if args.near == "composite" else counted_junk
        rows = sample(values, args.near)
        junk = None if args.verdicts is None else positions(args.verdicts, len(rows))
        report_sample(args.near, rows, ids, values, columns.junk_label, junk)


def sample(values: np.ndarray, near: str) -> list[int]:
    """`SAMPLES[near]` rows scoring in its band, seeded, sorted by score."""
    low, high, size = SAMPLES[near]
    in_band = np.flatnonzero((values >= low) & (values < high))
    chosen = np.random.default_rng(SEED).choice(
        in_band, size=min(size, len(in_band)), replace=False
    )
    return sorted((int(r) for r in chosen), key=lambda r: (float(values[r]), r))


def positions(path: Path, count: int) -> set[int]:
    """The positions in a verdicts file, each from 1 to `count`."""
    text = "\n".join(line.split("#", 1)[0] for line in path.read_text().splitlines())
    found = {int(p) for p in re.split(r"[\s,]+", text) if p}
    wrong = sorted(p for p in found if not 1 <= p <= count)
    if wrong:
        sys.exit(f"{path}: no position {wrong[0]} in a list of {count}")
    return found


def report_sample(
    near: str,
    rows: list[int],
    ids: np.ndarray,
    values: np.ndarray,
    labels: Sequence[str | None],
    junk: set[int] | None,
) -> None:
    low, high, _ = SAMPLES[near]
    print(f"\nA sample near the {near} cutoff: {len(rows)} items scoring {low} to {high}.")
    if junk is not None:
        really = {rows[p - 1] for p in junk}
        print(f"  really junk: {len(really)} of {len(rows)}")
        print(f"  {'slice':<12} {'items':>6} {'junk':>6} {'junk %':>7}")
        for start in np.arange(low, high - 1e-9, SLICE):
            here = [r for r in rows if start <= values[r] < start + SLICE]
            n = sum(r in really for r in here)
            share = f"{100 * n / len(here):.0f}%" if here else "-"
            print(f"  {start:.2f}-{start + SLICE:.2f}  {len(here):>6} {n:>6} {share:>7}")
        if near == "junk":
            print(f"  {'kind':<22} {'items':>6} {'junk':>6}")
            for kind, n in Counter(labels[r] for r in rows).most_common():
                hits = sum(r in really for r in rows if labels[r] == kind)
                print(f"  {kind or '(none)':<22} {n:>6} {hits:>6}")
    print("\nThe items, by score, for the dev machine only (don't paste these):")
    for n, row in enumerate(rows, 1):
        kind = f" {labels[row]}" if near == "junk" else ""
        mark = " junk" if junk is not None and n in junk else ""
        print(f"  {n:>3}. {values[row]:.3f}{kind} {LIGHTBOX.format(int(ids[row]))}{mark}")


if __name__ == "__main__":
    main()
