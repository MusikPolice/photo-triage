"""The composite quality score, flagging and flag reasons (plan §6.8)."""

import dataclasses

import pytest
from hypothesis import given
from hypothesis import strategies as st

from photo_triage.flagging import QualityRules, Scores, composites, judge, quality_rules
from photo_triage.settings import Settings

RULES = QualityRules(
    weights={"blur": 0.35, "exposure": 0.2, "resolution": 0.15, "aesthetic": 0.3},
    quality_threshold=0.35,
    junk_threshold=0.7,
)
GOOD = Scores(
    blur=0.9,
    exposure=1.0,
    resolution=0.95,
    mean_brightness=0.45,
    aesthetic=0.7,
    junk_label="screenshot",
    junk_score=0.1,
)

unit = st.floats(0, 1)
SIGNALS = ("blur", "exposure", "resolution", "aesthetic")


def _scores(**changes: object) -> Scores:
    return dataclasses.replace(GOOD, **changes)  # pyright: ignore[reportArgumentType]


def test_the_rules_come_from_the_settings(settings: Settings) -> None:
    rules = quality_rules(settings)
    assert rules.weights == {"blur": 0.35, "exposure": 0.2, "resolution": 0.15, "aesthetic": 0.3}
    assert (rules.quality_threshold, rules.junk_threshold) == (0.35, 0.7)


def test_the_composite_is_the_weighted_mean_of_the_signals() -> None:
    verdict = judge(GOOD, damaged=False, rules=RULES)
    expected = 0.35 * 0.9 + 0.2 * 1.0 + 0.15 * 0.95 + 0.3 * 0.7
    assert verdict.composite == pytest.approx(expected)
    assert (verdict.flagged, verdict.reasons) == (False, ())


def test_a_null_aesthetic_score_is_skipped() -> None:
    verdict = judge(_scores(aesthetic=None), damaged=False, rules=RULES)
    expected = (0.35 * 0.9 + 0.2 * 1.0 + 0.15 * 0.95) / 0.7
    assert verdict.composite == pytest.approx(expected)


@given(blur=unit, exposure=unit, resolution=unit, aesthetic=st.none() | unit)
def test_the_composite_stays_in_0_to_1(
    blur: float, exposure: float, resolution: float, aesthetic: float | None
) -> None:
    scores = _scores(blur=blur, exposure=exposure, resolution=resolution, aesthetic=aesthetic)
    composite = judge(scores, damaged=False, rules=RULES).composite
    assert composite is not None
    assert -1e-12 <= composite <= 1 + 1e-12


@given(
    values=st.fixed_dictionaries({name: unit for name in SIGNALS}),
    signal=st.sampled_from(SIGNALS),
    rise=unit,
    weights=st.fixed_dictionaries({name: st.floats(0, 5) for name in SIGNALS}).filter(
        lambda w: w["blur"] + w["exposure"] + w["resolution"] > 0
    ),
)
def test_the_composite_never_falls_when_a_signal_rises(
    values: dict[str, float], signal: str, rise: float, weights: dict[str, float]
) -> None:
    rules = dataclasses.replace(RULES, weights=weights)
    before = judge(_scores(**values), damaged=False, rules=rules).composite
    raised = {**values, signal: min(1.0, values[signal] + rise)}
    after = judge(_scores(**raised), damaged=False, rules=rules).composite
    assert before is not None and after is not None
    assert after >= before - 1e-12


def test_a_low_composite_flags_the_item_with_each_low_signal_s_reason() -> None:
    scores = _scores(blur=0.1, exposure=0.2, mean_brightness=0.8, resolution=0.3, aesthetic=0.4)
    verdict = judge(scores, damaged=False, rules=RULES)
    assert verdict.flagged
    assert verdict.reasons == ("blurry", "overexposed", "low resolution", "low aesthetic score")


@pytest.mark.parametrize(
    ("changes", "reasons"),
    [
        ({"blur": 0.49}, ("blurry",)),
        ({"blur": 0.5}, ()),
        ({"exposure": 0.49, "mean_brightness": 0.5}, ("overexposed",)),
        ({"exposure": 0.49, "mean_brightness": 0.49}, ("underexposed",)),
        ({"exposure": 0.5, "mean_brightness": 0.1}, ()),
        ({"resolution": 0.49}, ("low resolution",)),
        ({"aesthetic": 0.49}, ("low aesthetic score",)),
        ({"aesthetic": None}, ()),
        # A dark picture measures as soft, so it's only called underexposed.
        ({"blur": 0.1, "exposure": 0.3, "mean_brightness": 0.1}, ("underexposed",)),
        ({"blur": 0.1, "exposure": 0.3, "mean_brightness": 0.9}, ("blurry", "overexposed")),
    ],
)
def test_each_reason_appears_exactly_when_its_signal_is_below_half(
    changes: dict[str, float | None], reasons: tuple[str, ...]
) -> None:
    """Flagged by the junk score, so every reason shows whatever the composite."""
    scores = _scores(junk_score=0.9, **changes)
    verdict = judge(scores, damaged=False, rules=RULES)
    assert verdict.flagged
    assert verdict.reasons == ("likely screenshot", *reasons)


@pytest.mark.parametrize(("junk_score", "flagged"), [(0.7, False), (0.71, True), (None, False)])
def test_a_junk_score_above_the_threshold_flags_the_item_as_likely_its_kind(
    junk_score: float | None, flagged: bool
) -> None:
    verdict = judge(_scores(junk_score=junk_score), damaged=False, rules=RULES)
    assert verdict.flagged is flagged
    assert verdict.reasons == (("likely screenshot",) if flagged else ())


def test_an_unflagged_item_shows_no_reasons_even_with_a_low_signal() -> None:
    verdict = judge(_scores(resolution=0.2), damaged=False, rules=RULES)
    assert (verdict.flagged, verdict.reasons) == (False, ())


def test_a_damaged_photo_is_flagged_whatever_its_scores() -> None:
    verdict = judge(GOOD, damaged=True, rules=RULES)
    assert (verdict.flagged, verdict.reasons) == (True, ("damaged",))


def test_a_damaged_photo_not_scored_yet_is_flagged_too() -> None:
    assert judge(None, damaged=True, rules=RULES).reasons == ("damaged",)
    unscored = judge(None, damaged=False, rules=RULES)
    assert (unscored.composite, unscored.flagged, unscored.reasons) == (None, False, ())


def test_the_thresholds_decide() -> None:
    strict = dataclasses.replace(RULES, quality_threshold=0.95, junk_threshold=0.05)
    verdict = judge(GOOD, damaged=False, rules=strict)
    assert verdict.flagged
    assert verdict.reasons == ("likely screenshot",)


def test_composites_match_each_item_s_verdict() -> None:
    worse = dataclasses.replace(GOOD, blur=0.1, aesthetic=None)
    found = composites({7: GOOD, 3: worse}, RULES)

    assert found == pytest.approx(
        {7: judge(GOOD, False, RULES).composite, 3: judge(worse, False, RULES).composite}
    )
    assert composites({}, RULES) == {}


@pytest.mark.parametrize(
    ("blur", "flagged", "reasons"),
    [
        (0.05, True, ("likely blank frame", "blurry")),  # no edges: a blank frame
        (0.9, False, ()),  # a washed-out sky: sharp, so not one
    ],
)
def test_a_blank_frame_counts_only_without_edges(
    blur: float, flagged: bool, reasons: tuple[str, ...]
) -> None:
    scores = dataclasses.replace(
        GOOD, blur=blur, junk_label="blank frame", junk_score=0.95, aesthetic=None
    )
    verdict = judge(scores, False, RULES)
    assert (verdict.flagged, verdict.reasons) == (flagged, reasons)


def test_other_junk_kinds_count_however_sharp() -> None:
    scores = dataclasses.replace(GOOD, blur=0.95, junk_label="screenshot", junk_score=0.95)
    assert judge(scores, False, RULES).reasons == ("likely screenshot",)
