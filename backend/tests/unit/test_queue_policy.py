import datetime as dt
import importlib.util
from pathlib import Path

from photo_triage.worker.queue import (
    LAST_ERROR_MAX_CHARS,
    PRIORITY,
    RetryPolicy,
    Stage,
    describe_error,
)


def test_every_stage_has_a_priority() -> None:
    assert PRIORITY.keys() == set(Stage)


def test_stage_priorities_follow_the_plan() -> None:
    # plan §6.11: metadata writes > walk > metadata reads > scan > thumbnails, layout
    # and atlases > CLIP > quality > faces > duplicate grouping > LLM tagging. Lower
    # runs first.
    plan_order = [
        [Stage.METADATA_WRITE],
        [Stage.WALK],
        [Stage.METADATA_READ],
        [Stage.SCAN],
        [Stage.THUMBNAIL, Stage.LAYOUT, Stage.ATLASES],
        [Stage.CLIP],
        [Stage.QUALITY],
        [Stage.FACES, Stage.RECOGNIZE],
        [Stage.DUPLICATES],
        [Stage.LLM_TAG],
    ]
    for group in plan_order:
        assert len({PRIORITY[s] for s in group}) == 1, group
    group_priorities = [PRIORITY[group[0]] for group in plan_order]
    assert group_priorities == sorted(set(group_priorities))


def test_default_backoff_doubles_from_one_minute() -> None:
    policy = RetryPolicy()
    waits = [policy.backoff(n) for n in range(1, policy.max_attempts)]
    assert waits == [dt.timedelta(minutes=m) for m in (1, 2, 4, 8)]


def test_backoff_is_capped() -> None:
    policy = RetryPolicy(first_backoff=dt.timedelta(minutes=10), max_backoff=dt.timedelta(hours=1))
    assert policy.backoff(4) == dt.timedelta(hours=1)
    assert policy.backoff(40) == dt.timedelta(hours=1)


def _raise(message: str) -> BaseException:
    try:
        raise ValueError(message)
    except ValueError as exc:
        return exc


def test_errors_are_described_with_their_traceback() -> None:
    text = describe_error(_raise("corrupt file"))
    assert text.startswith("Traceback")
    assert text.endswith("ValueError: corrupt file")


def test_long_errors_keep_their_end() -> None:
    text = describe_error(_raise("x" * 10_000 + " the end"))
    assert len(text) == LAST_ERROR_MAX_CHARS
    assert text.startswith("…")
    assert text.endswith(" the end")


def test_the_latest_priority_migration_matches_the_priorities() -> None:
    # Each job stores its priority, so a change to PRIORITY needs a migration that
    # re-prioritises the jobs already queued.
    path = Path(__file__).parents[2] / (
        "src/photo_triage/db/migrations/versions/0023_metadata_reads_before_scans.py"
    )
    spec = importlib.util.spec_from_file_location("priority_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    # A stage added since has no jobs to re-prioritise, so needs no migration.
    added = {Stage.FACE_CLUSTERS}
    assert {stage.value: n for stage, n in PRIORITY.items() if stage not in added} == (
        migration.AFTER
    )
