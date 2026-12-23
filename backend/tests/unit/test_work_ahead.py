"""A stage's ETA counts the work queued ahead of it (`work_ahead`, plan §7, §6.11)."""

import datetime as dt
from pathlib import Path

import pytest

from photo_triage.api.activity import (
    StageActivity,
    Throughputs,
    library_eta,
    work_ahead,
)
from photo_triage.quiet_hours import parse
from photo_triage.settings import Settings
from photo_triage.worker.queue import BATCH_STAGES, Stage


def _row(stage: Stage, pending: int = 0, *, paused: bool = False) -> StageActivity:
    return StageActivity(
        stage=stage,
        kind="batch" if stage in BATCH_STAGES else "item",
        paused=paused,
        done=0,
        total=pending,
        pending=pending,
        running=0,
        errored=0,
        parked=0,
    )


def test_a_later_stage_adds_the_work_of_the_stages_before_it() -> None:
    rows = [_row(Stage.SCAN, 120), _row(Stage.THUMBNAIL, 60), _row(Stage.CLIP, 30)]
    rates: Throughputs = {Stage.SCAN: 60.0, Stage.THUMBNAIL: 30.0, Stage.CLIP: 10.0}

    ahead = work_ahead(rows, rates)

    assert ahead == {
        Stage.SCAN: (2.0, False),
        Stage.THUMBNAIL: (pytest.approx(4.0), False),
        Stage.CLIP: (pytest.approx(7.0), False),
    }


def test_stages_in_one_tier_are_done_together() -> None:
    # Video frames and thumbnails share a priority, so the worker interleaves them.
    rows = [_row(Stage.FRAMES, 60), _row(Stage.THUMBNAIL, 120)]
    rates: Throughputs = {Stage.FRAMES: 60.0, Stage.THUMBNAIL: 120.0}

    ahead = work_ahead(rows, rates)

    assert ahead[Stage.FRAMES] == ahead[Stage.THUMBNAIL] == (2.0, False)


def test_metadata_reads_are_done_before_the_scans_left() -> None:
    rows = [_row(Stage.SCAN, 60), _row(Stage.METADATA_READ, 120)]
    rates: Throughputs = {Stage.SCAN: 60.0, Stage.METADATA_READ: 120.0}

    ahead = work_ahead(rows, rates)

    assert ahead[Stage.METADATA_READ] == (1.0, False)
    assert ahead[Stage.SCAN] == (2.0, False)


def test_a_stage_ahead_without_a_throughput_makes_it_a_minimum() -> None:
    rows = [_row(Stage.SCAN, 100), _row(Stage.CLIP, 30)]

    ahead = work_ahead(rows, {Stage.CLIP: 10.0})

    assert ahead[Stage.CLIP] == (3.0, True)


def test_a_paused_stage_ahead_still_counts() -> None:
    rows = [_row(Stage.SCAN, 60, paused=True), _row(Stage.CLIP, 10)]

    ahead = work_ahead(rows, {Stage.SCAN: 60.0, Stage.CLIP: 10.0})

    assert ahead[Stage.CLIP] == (2.0, False)


def test_stages_without_work_get_nothing_and_batch_stages_are_left_out() -> None:
    rows = [_row(Stage.WALK, 1), _row(Stage.SCAN, 0), _row(Stage.CLIP, 10)]

    ahead = work_ahead(rows, {Stage.SCAN: 60.0, Stage.CLIP: 10.0})

    assert ahead == {Stage.CLIP: (1.0, False)}


# A Monday, 10:00 UTC.
NOW = dt.datetime(2026, 12, 21, 10, tzinfo=dt.UTC)


def test_the_library_estimate_sums_every_stage_s_work_through_quiet_hours(
    tmp_path: Path,
) -> None:
    # 120 scans at 60/min (2 min) and 30 CLIP jobs at 10/min (3 min): 5 min of work.
    rows = [_row(Stage.SCAN, 120), _row(Stage.CLIP, 30)]
    ahead = work_ahead(rows, {Stage.SCAN: 60.0, Stage.CLIP: 10.0})
    quiet = parse("Mon 10:02-11:00")
    settings = Settings(photo_dir=tmp_path, worker_quiet_hours=quiet)

    found = library_eta(settings, NOW, ahead)

    # 2 minutes before the quiet hour, the other 3 after it.
    assert found is not None
    assert found.eta_at == dt.datetime(2026, 12, 21, 11, 3, tzinfo=dt.UTC)
    assert found.eta_windows == 2
    assert found.eta_is_minimum is False


def test_the_library_estimate_without_quiet_hours_is_wall_clock(tmp_path: Path) -> None:
    rows = [_row(Stage.SCAN, 120), _row(Stage.CLIP, 30)]
    ahead = work_ahead(rows, {Stage.SCAN: 60.0, Stage.CLIP: 10.0})

    found = library_eta(Settings(photo_dir=tmp_path), NOW, ahead)

    assert found is not None
    assert (found.eta_at, found.eta_windows) == (NOW + dt.timedelta(minutes=5), None)


def test_the_library_estimate_is_a_minimum_without_every_stage_s_pace(tmp_path: Path) -> None:
    rows = [_row(Stage.SCAN, 120), _row(Stage.CLIP, 30)]
    settings = Settings(photo_dir=tmp_path)

    partial = library_eta(settings, NOW, work_ahead(rows, {Stage.SCAN: 60.0}))
    untimed = library_eta(settings, NOW, work_ahead(rows, {}))

    assert partial is not None
    assert (partial.eta_at, partial.eta_is_minimum) == (NOW + dt.timedelta(minutes=2), True)
    assert untimed is None
    assert library_eta(settings, NOW, {}) is None
