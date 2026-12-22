"""The composite quality score, and whether an item is flagged and why (plan §6.8).

Both are worked out when they're read, from the signals the `quality` stage stores
(`photo_triage.pipeline.quality`), and never stored. So changing a weight or a
threshold needs no run over the library.

- **The composite** is the weighted mean of the signals an item has, by
  `QUALITY_WEIGHTS`. An item with no aesthetic score is scored on the others.
- **Flagged:** the composite is below `QUALITY_THRESHOLD`, or the junk score is
  above `JUNK_THRESHOLD`, or the photo is damaged (plan §6.1), whatever its scores.
- **The reasons** a flagged item shows, in this order:
  - "damaged";
  - "likely <junk kind>", when the junk score is above `JUNK_THRESHOLD`;
  - "blurry", "overexposed" or "underexposed", "low resolution" and "low aesthetic
    score", each when its signal is below `REASON_BELOW` (0.5).
  - The exposure reason's direction comes from the mean brightness: at or above
    half, overexposed.
  - "blurry" is left out when "underexposed" is shown. A dark picture's edges are
    faint, so it measures as soft too, and saying so adds nothing.

`judge_columns` does many items at once, with numpy; `judge` does one, through it.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from photo_triage.settings import QUALITY_SIGNALS, Settings

REASON_BELOW = 0.5
"""A signal below this gives its reason."""

SIGNAL_REASONS = {
    "blur": "blurry",
    "resolution": "low resolution",
    "aesthetic": "low aesthetic score",
}
"""Each signal's reason, but exposure's, which says which way it's off."""


@dataclass(frozen=True)
class QualityRules:
    weights: Mapping[str, float]
    quality_threshold: float
    junk_threshold: float


def quality_rules(settings: Settings) -> QualityRules:
    """The weights and thresholds in force: `QUALITY_WEIGHTS`, `QUALITY_THRESHOLD`
    and `JUNK_THRESHOLD`."""
    return QualityRules(
        weights=dict(settings.quality_weights),
        quality_threshold=settings.quality_threshold,
        junk_threshold=settings.junk_threshold,
    )


@dataclass(frozen=True)
class Scores:
    """One item's stored signals, each 0 to 1."""

    blur: float
    exposure: float
    resolution: float
    mean_brightness: float
    aesthetic: float | None
    junk_label: str | None
    junk_score: float | None


@dataclass(frozen=True)
class Verdict:
    composite: float | None
    """None until the item is scored."""
    flagged: bool
    reasons: tuple[str, ...]
    """Empty unless it's flagged."""


@dataclass(frozen=True)
class Columns:
    """Many items' signals, one array per signal. A null aesthetic or junk score is
    NaN, and a null junk label None."""

    blur: NDArray[np.float64]
    exposure: NDArray[np.float64]
    resolution: NDArray[np.float64]
    mean_brightness: NDArray[np.float64]
    aesthetic: NDArray[np.float64]
    junk_score: NDArray[np.float64]
    junk_label: Sequence[str | None]
    damaged: NDArray[np.bool_]


@dataclass(frozen=True)
class Judged:
    composite: NDArray[np.float64]
    flagged: NDArray[np.bool_]
    reasons: dict[int, tuple[str, ...]]
    """By row, for the flagged rows only."""


def judge_columns(columns: Columns, rules: QualityRules) -> Judged:
    signals = {name: getattr(columns, name) for name in QUALITY_SIGNALS}
    total = np.zeros_like(columns.blur)
    weight = np.zeros_like(columns.blur)
    for name, values in signals.items():
        w = rules.weights.get(name, 0.0)
        if w == 0:
            continue
        present = ~np.isnan(values)
        total += np.where(present, values, 0.0) * w
        weight += present * w
    composite = total / weight  # QUALITY_WEIGHTS makes the weight above 0

    junk = np.nan_to_num(columns.junk_score, nan=0.0) > rules.junk_threshold
    flagged = (composite < rules.quality_threshold) | junk | columns.damaged

    low = {name: np.nan_to_num(values, nan=1.0) < REASON_BELOW for name, values in signals.items()}
    dark = columns.mean_brightness < 0.5
    underexposed = low["exposure"] & dark
    overexposed = low["exposure"] & ~dark
    blurry = low["blur"] & ~underexposed

    reasons: dict[int, tuple[str, ...]] = {}
    for row in np.flatnonzero(flagged).tolist():
        found: list[str] = []
        if columns.damaged[row]:
            found.append("damaged")
        if junk[row]:
            found.append(f"likely {columns.junk_label[row]}")
        if blurry[row]:
            found.append(SIGNAL_REASONS["blur"])
        if overexposed[row]:
            found.append("overexposed")
        if underexposed[row]:
            found.append("underexposed")
        for name in ("resolution", "aesthetic"):
            if low[name][row]:
                found.append(SIGNAL_REASONS[name])
        reasons[row] = tuple(found)
    return Judged(composite, flagged, reasons)


def judge(scores: Scores | None, damaged: bool, rules: QualityRules) -> Verdict:
    """One item's verdict. An item not scored yet has no composite, and is flagged
    only if it's damaged."""
    if scores is None:
        return Verdict(None, damaged, ("damaged",) if damaged else ())

    judged = judge_columns(_columns([scores], [damaged]), rules)
    return Verdict(
        composite=float(judged.composite[0]),
        flagged=bool(judged.flagged[0]),
        reasons=judged.reasons.get(0, ()),
    )


def composites(scores: Mapping[int, Scores], rules: QualityRules) -> dict[int, float]:
    """Each item's composite score, by item id: for ranking items against each
    other, as the duplicate grouping does (`photo_triage.pipeline.duplicates`)."""
    if not scores:
        return {}
    ids = list(scores)
    rows = [scores[i] for i in ids]
    judged = judge_columns(_columns(rows, [False] * len(rows)), rules)
    return dict(zip(ids, judged.composite.tolist(), strict=True))


def _columns(rows: Sequence[Scores], damaged: Sequence[bool]) -> Columns:
    def column(values: Sequence[float | None]) -> NDArray[np.float64]:
        return np.array([np.nan if v is None else v for v in values], dtype=np.float64)

    return Columns(
        blur=column([r.blur for r in rows]),
        exposure=column([r.exposure for r in rows]),
        resolution=column([r.resolution for r in rows]),
        mean_brightness=column([r.mean_brightness for r in rows]),
        aesthetic=column([r.aesthetic for r in rows]),
        junk_score=column([r.junk_score for r in rows]),
        junk_label=[r.junk_label for r in rows],
        damaged=np.array(damaged, dtype=np.bool_),
    )
