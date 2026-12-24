"""The composite quality score, and whether an item is flagged and why (plan §6.8).

Both are worked out when they're read, from the signals the `quality` stage stores
(`photo_triage.pipeline.quality`), and never stored. So changing a weight or a
threshold needs no run over the library.

- **The composite** is the weighted mean of the signals an item has, by
  the weights in force (`QUALITY_WEIGHTS`, or those saved from the Quality page:
  `photo_triage.tuning`). An item with no aesthetic score is scored on the others.
- **Flagged:** the composite is below `QUALITY_THRESHOLD`, or the junk score is
  above `JUNK_THRESHOLD`, or the photo is damaged (plan §6.1), whatever its scores.
- **A blank frame has no edges.** CLIP calls a washed-out sky or a greyscale photo
  a "blank frame" too, but those are sharp. So a junk score whose likeliest kind
  is a blank frame counts only when the blur score is below `BLANK_FRAME_BLUR_BELOW`
  (`junk_scores`); otherwise the item is judged as if it had no junk score. On the
  real library, 913 of the 920 items CLIP called blank frames at 0.6 or more
  measured sharp (#179).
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

BLANK_FRAME = "blank frame"
"""The junk kind that must also have no edges (`junk_scores`)."""
BLANK_FRAME_BLUR_BELOW = 0.2
"""A blank frame's blur score is below this: almost no edges."""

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
    """The environment's weights and thresholds: `QUALITY_WEIGHTS`,
    `QUALITY_THRESHOLD` and `JUNK_THRESHOLD`. They're the defaults; values saved
    from the Quality page replace them (`photo_triage.tuning.rules_in_force`)."""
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


@dataclass(frozen=True)
class _Masks:
    composite: NDArray[np.float64]
    flagged: NDArray[np.bool_]
    junk: NDArray[np.bool_]
    blurry: NDArray[np.bool_]
    overexposed: NDArray[np.bool_]
    underexposed: NDArray[np.bool_]
    low: dict[str, NDArray[np.bool_]]
    """By signal: below `REASON_BELOW`."""


def junk_scores(columns: Columns) -> NDArray[np.float64]:
    """Each item's junk score as it counts: 0 with none, and 0 for a "blank frame"
    that has edges (its blur score at or above `BLANK_FRAME_BLUR_BELOW`)."""
    scores = np.nan_to_num(columns.junk_score, nan=0.0)
    blank = np.fromiter(
        (label == BLANK_FRAME for label in columns.junk_label), dtype=np.bool_, count=len(scores)
    )
    sharp = np.nan_to_num(columns.blur, nan=1.0) >= BLANK_FRAME_BLUR_BELOW
    return np.where(blank & sharp, 0.0, scores)


def weighted_composite(
    signals: Mapping[str, NDArray[np.float64]], weights: Mapping[str, float]
) -> NDArray[np.float64]:
    """Each row's composite: the weighted mean of the signals it has (NaN is one it
    lacks). NaN for a row with none, such as an item not scored yet."""
    first = next(iter(signals.values()))
    total = np.zeros_like(first)
    weight = np.zeros_like(first)
    for name, values in signals.items():
        w = weights.get(name, 0.0)
        if w == 0:
            continue
        present = ~np.isnan(values)
        total += np.where(present, values, 0.0) * w
        weight += present * w
    # The weights make the weight above 0 for a scored item.
    with np.errstate(invalid="ignore"):
        return total / weight


def _masks(columns: Columns, rules: QualityRules) -> _Masks:
    signals = {name: getattr(columns, name) for name in QUALITY_SIGNALS}
    composite = weighted_composite(signals, rules.weights)

    junk = junk_scores(columns) > rules.junk_threshold
    flagged = (composite < rules.quality_threshold) | junk | columns.damaged

    low = {name: np.nan_to_num(values, nan=1.0) < REASON_BELOW for name, values in signals.items()}
    dark = columns.mean_brightness < 0.5
    underexposed = low["exposure"] & dark
    overexposed = low["exposure"] & ~dark
    blurry = low["blur"] & ~underexposed
    return _Masks(composite, flagged, junk, blurry, overexposed, underexposed, low)


def judge_columns(columns: Columns, rules: QualityRules) -> Judged:
    m = _masks(columns, rules)
    reasons: dict[int, tuple[str, ...]] = {}
    for row in np.flatnonzero(m.flagged).tolist():
        found: list[str] = []
        if columns.damaged[row]:
            found.append("damaged")
        if m.junk[row]:
            found.append(f"likely {columns.junk_label[row]}")
        if m.blurry[row]:
            found.append(SIGNAL_REASONS["blur"])
        if m.overexposed[row]:
            found.append("overexposed")
        if m.underexposed[row]:
            found.append("underexposed")
        for name in ("resolution", "aesthetic"):
            if m.low[name][row]:
                found.append(SIGNAL_REASONS[name])
        reasons[row] = tuple(found)
    return Judged(m.composite, m.flagged, reasons)


@dataclass(frozen=True)
class Counted:
    flagged: int
    reasons: dict[str, int]
    """How many flagged items give each reason, in the order reasons are shown. An
    item counts once for each of its reasons."""


def count_reasons(columns: Columns, rules: QualityRules) -> Counted:
    """How many items are flagged, and by each reason: what `judge_columns` would
    say, summed, without a reason list for each item."""
    m = _masks(columns, rules)
    f = m.flagged
    counts: dict[str, int] = {}

    def add(reason: str, mask: NDArray[np.bool_]) -> None:
        n = int(np.count_nonzero(mask & f))
        if n:
            counts[reason] = counts.get(reason, 0) + n

    add("damaged", columns.damaged)
    junk_rows = np.flatnonzero(m.junk & f)
    if len(junk_rows):
        labels = np.array([str(columns.junk_label[i]) for i in junk_rows.tolist()])
        kinds, numbers = np.unique(labels, return_counts=True)
        for kind, n in sorted(
            zip(kinds.tolist(), numbers.tolist(), strict=True), key=lambda kn: (-kn[1], kn[0])
        ):
            counts[f"likely {kind}"] = int(n)
    add(SIGNAL_REASONS["blur"], m.blurry)
    add("overexposed", m.overexposed)
    add("underexposed", m.underexposed)
    for name in ("resolution", "aesthetic"):
        add(SIGNAL_REASONS[name], m.low[name])
    return Counted(int(np.count_nonzero(f)), counts)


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
