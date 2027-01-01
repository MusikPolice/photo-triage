"""`GET /api/activity`, "Scan now", and the pause and resume endpoints (plan §7, §6.11)."""

import asyncio
import datetime as dt
from collections.abc import AsyncIterator, Iterator
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from photo_triage.api.activity import Activity, ActivityReader, StageActivity
from photo_triage.api.app import create_app
from photo_triage.api.deps import current_actor
from photo_triage.api.feed import Feed
from photo_triage.db.models import (
    DuplicateGroup,
    GroupStatus,
    Item,
    ItemStatus,
    Job,
    JobStats,
    JobStatus,
    Layout,
    MediaType,
    WorkerControl,
)
from photo_triage.pipeline.thumbnails import Thumbnail, thumbnail_path
from photo_triage.quiet_hours import parse
from photo_triage.settings import Settings
from photo_triage.worker import controls, heartbeat
from photo_triage.worker.atlas_schedule import MANIFEST, set_path
from photo_triage.worker.loop import Worker
from photo_triage.worker.queue import PRIORITY, JobQueue, Stage

pytestmark = pytest.mark.anyio

START = dt.datetime(2026, 10, 5, 12, tzinfo=dt.UTC)  # a Monday

STAGES_IN_ORDER = [
    "metadata_write",
    "walk",
    "scan",
    "metadata_read",
    "frames",
    "thumbnail",
    "clip",
    "quality",
    "faces",
    "face_clusters",
    "recognize",
    "layout",
    "duplicates",
    "purge",
    "atlases",
    "llm_tag",
]


class FakeClock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> dt.datetime:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def real_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def app(settings: Settings, clock: FakeClock, real_clock: FakeClock) -> Iterator[FastAPI]:
    app = create_app(settings, clock=clock, real_clock=real_clock)
    yield app
    app.state.engine.dispose()


@pytest.fixture
async def client(app: FastAPI, migrated: Engine) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


def _add_jobs(engine: Engine, stage: Stage, **counts: int) -> None:
    with Session(engine) as session:
        for status, count in counts.items():
            for _ in range(count):
                session.add(
                    Job(
                        stage=stage,
                        priority=PRIORITY[stage],
                        status=JobStatus(status),
                        attempts=0,
                        enqueued_at=START,
                    )
                )
        session.commit()


def _beat(engine: Engine, at: dt.datetime) -> None:
    with Session(engine) as session, session.begin():
        heartbeat.beat(session, started_at=at, now=at)


def _stages(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["stage"]: row for row in body["stages"]}


async def test_every_stage_is_listed_in_priority_order_with_its_counts(
    client: AsyncClient, migrated: Engine
) -> None:
    _add_jobs(migrated, Stage.CLIP, done=3, pending=2, running=1, error=4, parked=5)
    _add_jobs(migrated, Stage.LAYOUT, done=1)

    response = await client.get("/api/activity")

    assert response.status_code == 200
    body = response.json()
    assert [row["stage"] for row in body["stages"]] == STAGES_IN_ORDER
    stages = _stages(body)
    assert stages["clip"] == {
        "stage": "clip",
        "kind": "item",
        "paused": False,
        "waiting": None,
        "waiting_until_at": None,
        "done": 3,
        "total": 15,
        "pending": 2,
        "running": 1,
        "errored": 4,
        "parked": 5,
        "last_finished_at": None,
        "last_actor": None,
        "next_scheduled_at": None,
        "throughput_per_min": None,
        "eta_at": None,
        "eta_is_minimum": False,
        "current": None,
        "eta_windows": None,
    }
    assert stages["layout"]["kind"] == "batch"
    assert (stages["layout"]["done"], stages["layout"]["total"]) == (1, 1)
    # A stage with no jobs still has its row.
    assert stages["scan"] == {
        "stage": "scan",
        "kind": "item",
        "paused": False,
        "waiting": None,
        "waiting_until_at": None,
        "done": 0,
        "total": 0,
        "pending": 0,
        "running": 0,
        "errored": 0,
        "parked": 0,
        "last_finished_at": None,
        "last_actor": None,
        "next_scheduled_at": None,
        "throughput_per_min": None,
        "eta_at": None,
        "eta_is_minimum": False,
        "current": None,
        "eta_windows": None,
    }


async def test_the_noop_stage_is_listed_only_when_enabled(
    settings: Settings, migrated: Engine
) -> None:
    app = create_app(settings.model_copy(update={"worker_noop_stage": True}))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = (await client.get("/api/activity")).json()
    app.state.engine.dispose()

    assert [row["stage"] for row in body["stages"]] == [*STAGES_IN_ORDER, "noop"]


async def test_a_worker_that_has_never_run_is_stopped(client: AsyncClient) -> None:
    worker = (await client.get("/api/activity")).json()["worker"]

    assert worker == {
        "status": "stopped",
        "paused": False,
        "quiet_until_at": None,
        "last_seen_at": None,
    }


async def test_the_worker_is_stopped_once_its_heartbeat_is_stale(
    client: AsyncClient, migrated: Engine, real_clock: FakeClock
) -> None:
    _beat(migrated, START)

    worker = (await client.get("/api/activity")).json()["worker"]
    assert (worker["status"], worker["last_seen_at"]) == ("running", "2026-10-05T12:00:00Z")

    real_clock.now = START + heartbeat.STALE_AFTER - dt.timedelta(seconds=1)
    assert (await client.get("/api/activity")).json()["worker"]["status"] == "running"

    real_clock.now = START + heartbeat.STALE_AFTER
    worker = (await client.get("/api/activity")).json()["worker"]
    assert (worker["status"], worker["last_seen_at"]) == ("stopped", "2026-10-05T12:00:00Z")


async def test_a_clean_stop_shows_at_once(client: AsyncClient, migrated: Engine) -> None:
    _beat(migrated, START)
    with Session(migrated) as session, session.begin():
        heartbeat.stopped(session, START)

    assert (await client.get("/api/activity")).json()["worker"]["status"] == "stopped"


async def test_quiet_hours_show_when_they_end(
    settings: Settings, migrated: Engine, clock: FakeClock, real_clock: FakeClock
) -> None:
    settings = settings.model_copy(update={"worker_quiet_hours": parse("Mon 11:00-14:00")})
    app = create_app(settings, clock=clock, real_clock=real_clock)
    _beat(migrated, START)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        worker = (await client.get("/api/activity")).json()["worker"]
    app.state.engine.dispose()

    assert (worker["status"], worker["quiet_until_at"]) == ("quiet", "2026-10-05T14:00:00Z")


async def test_pausing_and_resuming_the_worker(
    app: FastAPI, client: AsyncClient, migrated: Engine
) -> None:
    _beat(migrated, START)
    app.dependency_overrides[current_actor] = lambda: "alice@example.com"

    response = await client.post("/api/worker/pause")

    assert response.status_code == 200
    assert response.json()["worker"]["status"] == "paused"
    assert response.json()["worker"]["paused"] is True
    assert (await client.get("/api/activity")).json()["worker"]["status"] == "paused"
    with Session(migrated) as session:
        control = session.get_one(WorkerControl, controls.GLOBAL)
        assert (control.paused, control.actor, control.changed_at) == (
            True,
            "alice@example.com",
            START,
        )
    # The worker sees it too.
    _add_jobs(migrated, Stage.LAYOUT, pending=1)
    worker = Worker(migrated, {Stage.LAYOUT: lambda job: None}, queue=JobQueue(lambda: START))
    assert worker.drain() == 0

    response = await client.post("/api/worker/resume")

    assert response.json()["worker"]["status"] == "running"
    assert worker.drain() == 1


async def test_pausing_and_resuming_a_stage(
    app: FastAPI, client: AsyncClient, migrated: Engine
) -> None:
    _beat(migrated, START)

    response = await client.post("/api/worker/stages/layout/pause")

    stages = _stages(response.json())
    assert stages["layout"]["paused"] is True
    assert stages["clip"]["paused"] is False
    assert response.json()["worker"]["status"] == "running"
    with Session(migrated) as session:
        assert session.get_one(WorkerControl, "layout").actor == "anonymous"
    _add_jobs(migrated, Stage.LAYOUT, pending=1)
    _add_jobs(migrated, Stage.ATLASES, pending=1)
    ran: list[str] = []
    worker = Worker(
        migrated,
        dict.fromkeys([Stage.LAYOUT, Stage.ATLASES], lambda job: ran.append(job.stage)),
        queue=JobQueue(lambda: START),
    )
    assert worker.drain() == 1
    assert ran == ["atlases"]

    response = await client.post("/api/worker/stages/layout/resume")

    assert _stages(response.json())["layout"]["paused"] is False
    assert worker.drain() == 1
    assert ran == ["atlases", "layout"]


async def test_a_global_pause_is_shown_while_the_worker_is_stopped(
    client: AsyncClient,
) -> None:
    worker = (await client.post("/api/worker/pause")).json()["worker"]

    assert (worker["status"], worker["paused"]) == ("stopped", True)


async def test_an_unknown_stage_is_rejected(client: AsyncClient) -> None:
    response = await client.post("/api/worker/stages/bogus/pause")

    assert response.status_code == 422


async def test_the_openapi_schema_describes_the_responses(client: AsyncClient) -> None:
    schema = (await client.get("/api/openapi.json")).json()

    def response_schema(path: str, method: str, media_type: str) -> Any:
        return schema["paths"][path][method]["responses"]["200"]["content"][media_type]

    activity = {"$ref": "#/components/schemas/Activity"}
    assert response_schema("/api/activity", "get", "application/json")["schema"] == activity
    for path in [
        "/api/worker/pause",
        "/api/worker/resume",
        "/api/worker/stages/{stage}/pause",
        "/api/worker/stages/{stage}/resume",
    ]:
        assert response_schema(path, "post", "application/json")["schema"] == activity
    events = response_schema("/api/events", "get", "text/event-stream")
    assert events["itemSchema"]["properties"]["data"]["contentSchema"] == activity
    components = schema["components"]["schemas"]
    assert set(components["Activity"]["properties"]) == {
        "worker",
        "stages",
        "layout_version",
        "atlas_version",
        "library_eta",
        "coverage",
    }
    assert set(components["WorkerActivity"]["properties"]) == {
        "status",
        "paused",
        "quiet_until_at",
        "last_seen_at",
    }
    assert components["StageActivity"]["properties"]["total"]["type"] == "integer"


# --- the event feed's reader (#24) ------------------------------------------


class CountQueries:
    """Counts the statements on `engine` that count jobs."""

    def __init__(self, engine: Engine) -> None:
        self.n = 0
        event.listen(engine, "before_cursor_execute", self._seen)

    def _seen(self, *args: Any) -> None:
        statement: str = args[2]
        if "count(" in statement.lower() and "jobs" in statement:
            self.n += 1


def _stage(activity: Activity, stage: Stage) -> StageActivity:
    return next(s for s in activity.stages if s.stage == stage)


async def _next(updates: AsyncIterator[Activity]) -> Activity:
    return await asyncio.wait_for(anext(updates), timeout=5)


async def test_the_feed_recounts_jobs_only_after_a_commit(
    settings: Settings, migrated: Engine
) -> None:
    app = create_app(settings, poll_s=0.01)
    counted = CountQueries(app.state.engine)
    feed: Feed[Activity] = app.state.feed
    async with app.router.lifespan_context(app):  # polls, and closes the reader after
        updates = feed.updates()
        try:
            first = await _next(updates)
            assert counted.n == 1

            await asyncio.sleep(0.2)  # about 20 polls, and nothing committed

            assert counted.n == 1

            _add_jobs(migrated, Stage.CLIP, pending=1)

            second = await _next(updates)
            assert counted.n == 2
        finally:
            await updates.aclose()
    assert _stage(first, Stage.CLIP).pending == 0
    assert _stage(second, Stage.CLIP).pending == 1


def test_the_reader_sees_a_stale_heartbeat_without_recounting(
    settings: Settings, migrated: Engine, clock: FakeClock, real_clock: FakeClock
) -> None:
    counted = CountQueries(migrated)
    reader = ActivityReader(migrated, settings, clock, real_clock)
    _beat(migrated, START)
    try:
        assert reader().worker.status == "running"

        real_clock.now = START + heartbeat.STALE_AFTER

        assert reader().worker.status == "stopped"
    finally:
        reader.close()
    assert counted.n == 1


def test_the_reader_sees_quiet_hours_start_and_end_without_recounting(
    settings: Settings, migrated: Engine, clock: FakeClock, real_clock: FakeClock
) -> None:
    settings = settings.model_copy(update={"worker_quiet_hours": parse("Mon 13:00-14:00")})
    counted = CountQueries(migrated)
    reader = ActivityReader(migrated, settings, clock, real_clock)
    _beat(migrated, START)
    statuses: list[str] = []
    try:
        for hour in (12, 13, 14):
            clock.now = START.replace(hour=hour)
            statuses.append(reader().worker.status)
    finally:
        reader.close()
    assert statuses == ["running", "quiet", "running"]
    assert counted.n == 1


def test_the_reader_reconnects_after_closing(
    settings: Settings, migrated: Engine, clock: FakeClock, real_clock: FakeClock
) -> None:
    reader = ActivityReader(migrated, settings, clock, real_clock)
    reader()
    reader.close()
    _add_jobs(migrated, Stage.SCAN, done=2)
    try:
        scan = _stage(reader(), Stage.SCAN)
    finally:
        reader.close()
    assert scan.done == 2


async def test_the_walk_shows_its_next_scheduled_run_in_tz(
    settings: Settings, migrated: Engine, clock: FakeClock, real_clock: FakeClock
) -> None:
    # START is Monday 12:00 UTC, 08:00 EDT; 02:00 EDT on Tuesday is 06:00 UTC.
    settings = settings.model_copy(update={"tz": ZoneInfo("America/Toronto")})
    app = create_app(settings, clock=clock, real_clock=real_clock)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        walk = _stages((await client.get("/api/activity")).json())["walk"]
    app.state.engine.dispose()

    assert walk["next_scheduled_at"] == "2026-10-06T06:00:00Z"
    assert (walk["last_finished_at"], walk["last_actor"]) == (None, None)


async def test_the_walk_shows_its_last_finished_run_and_who_asked(
    client: AsyncClient, migrated: Engine
) -> None:
    finished_at = START - dt.timedelta(hours=3)
    with Session(migrated) as session, session.begin():
        session.add(
            Job(
                stage=Stage.WALK,
                priority=PRIORITY[Stage.WALK],
                status=JobStatus.DONE,
                attempts=0,
                actor="alice@example.com",
                enqueued_at=finished_at - dt.timedelta(minutes=5),
                finished_at=finished_at,
            )
        )

    walk = _stages((await client.get("/api/activity")).json())["walk"]

    assert walk["last_finished_at"] == "2026-10-05T09:00:00Z"
    assert walk["last_actor"] == "alice@example.com"


@pytest.mark.parametrize("stage", [Stage.LAYOUT, Stage.ATLASES, Stage.DUPLICATES])
async def test_layout_atlases_and_grouping_show_their_last_run_and_no_schedule(
    client: AsyncClient, migrated: Engine, stage: Stage
) -> None:
    finished_at = START - dt.timedelta(minutes=30)
    with Session(migrated) as session, session.begin():
        session.add(
            Job(
                stage=stage,
                priority=PRIORITY[stage],
                status=JobStatus.DONE,
                attempts=0,
                enqueued_at=finished_at - dt.timedelta(minutes=1),
                finished_at=finished_at,
            )
        )

    row = _stages((await client.get("/api/activity")).json())[stage]

    assert row["last_finished_at"] == "2026-10-05T11:30:00Z"
    assert (row["last_actor"], row["next_scheduled_at"]) == (None, None)


async def test_the_purge_shows_its_last_run_and_the_next_a_day_later(
    client: AsyncClient, migrated: Engine
) -> None:
    row = _stages((await client.get("/api/activity")).json())[Stage.PURGE]
    assert (row["last_finished_at"], row["next_scheduled_at"]) == (None, None)

    finished_at = START - dt.timedelta(hours=3)
    with Session(migrated) as session, session.begin():
        session.add(
            Job(
                stage=Stage.PURGE,
                priority=PRIORITY[Stage.PURGE],
                status=JobStatus.DONE,
                attempts=0,
                enqueued_at=finished_at,
                finished_at=finished_at,
            )
        )

    row = _stages((await client.get("/api/activity")).json())[Stage.PURGE]

    assert row["last_finished_at"] == "2026-10-05T09:00:00Z"
    assert row["next_scheduled_at"] == "2026-10-06T09:00:00Z"


async def test_the_current_layout_version_is_reported(
    client: AsyncClient, migrated: Engine
) -> None:
    assert (await client.get("/api/activity")).json()["layout_version"] is None

    with Session(migrated) as session, session.begin():
        item = Item(
            content_hash="0" * 64,
            path="photo.jpg",
            media_type=MediaType.PHOTO,
            file_size_bytes=1,
            file_mtime_ns=0,
            first_seen_at=START,
            last_seen_at=START,
        )
        session.add(item)
        session.flush()
        session.add(Layout(layout_version=3, item_id=item.id, x=0, y=0))

    assert (await client.get("/api/activity")).json()["layout_version"] == 3


async def test_the_newest_complete_atlas_set_is_reported(
    client: AsyncClient, settings: Settings
) -> None:
    assert (await client.get("/api/activity")).json()["atlas_version"] is None

    for version in (2, 3):
        set_path(settings.derived_dir, version).mkdir(parents=True)
    (set_path(settings.derived_dir, 2) / MANIFEST).write_bytes(b"")
    # Version 3's set has no manifest yet, so it isn't complete.
    assert (await client.get("/api/activity")).json()["atlas_version"] == 2

    (set_path(settings.derived_dir, 3) / MANIFEST).write_bytes(b"")
    assert (await client.get("/api/activity")).json()["atlas_version"] == 3


async def test_scan_now_queues_one_walk_and_records_who_asked(
    app: FastAPI, client: AsyncClient, migrated: Engine
) -> None:
    app.dependency_overrides[current_actor] = lambda: "alice@example.com"

    first = await client.post("/api/scan")
    second = await client.post("/api/scan")

    assert first.status_code == second.status_code == 200
    assert _stages(first.json())["walk"]["pending"] == 1
    assert _stages(second.json())["walk"]["pending"] == 1
    with Session(migrated) as session:
        walks = session.execute(
            sa.select(Job.status, Job.actor, Job.enqueued_at).where(Job.stage == Stage.WALK)
        ).all()
    assert [tuple(w) for w in walks] == [(JobStatus.PENDING, "alice@example.com", START)]


async def test_scan_now_adds_nothing_while_a_walk_runs(
    client: AsyncClient, migrated: Engine
) -> None:
    _add_jobs(migrated, Stage.WALK, running=1)

    walk = _stages((await client.post("/api/scan")).json())["walk"]

    assert (walk["running"], walk["pending"]) == (1, 0)


def test_the_reader_reads_the_last_walk_again_only_after_a_commit(
    settings: Settings, migrated: Engine, clock: FakeClock, real_clock: FakeClock
) -> None:
    reader = ActivityReader(migrated, settings, clock, real_clock)
    try:
        assert _stage(reader(), Stage.WALK).last_finished_at is None
        _add_jobs(migrated, Stage.WALK, done=1)
        with Session(migrated) as session, session.begin():
            session.execute(sa.update(Job).values(finished_at=START))

        assert _stage(reader(), Stage.WALK).last_finished_at == START
    finally:
        reader.close()


def _stats(
    engine: Engine, stage: Stage, hour_start_at: dt.datetime, processed: int, busy_s: float
) -> None:
    with Session(engine) as session, session.begin():
        session.add(
            JobStats(
                hour_start_at=hour_start_at,
                stage=stage,
                processed=processed,
                errors=0,
                busy_seconds=busy_s,
            )
        )


async def test_throughput_is_items_per_busy_minute_over_the_last_day(
    client: AsyncClient, migrated: Engine
) -> None:
    _beat(migrated, START)
    # 600 in 5 busy minutes, plus 600 in 15: 1,200 in 20 minutes is 60/min.
    _stats(migrated, Stage.CLIP, START.replace(hour=11), 600, 300)
    _stats(migrated, Stage.CLIP, START - dt.timedelta(hours=20), 600, 900)
    # Older than a day: left out.
    _stats(migrated, Stage.CLIP, START - dt.timedelta(hours=30), 10_000, 60)

    clip = _stages((await client.get("/api/activity")).json())["clip"]

    assert clip["throughput_per_min"] == pytest.approx(60.0)


async def test_eta_is_the_work_left_at_that_rate(client: AsyncClient, migrated: Engine) -> None:
    _beat(migrated, START)
    _stats(migrated, Stage.CLIP, START.replace(hour=11), 600, 600)  # 60/min
    _add_jobs(migrated, Stage.CLIP, pending=170, running=1, error=9, parked=5)

    clip = _stages((await client.get("/api/activity")).json())["clip"]

    # 180 left (parked jobs won't run) at 60/min: 3 minutes.
    assert clip["eta_at"] == "2026-10-05T12:03:00Z"
    assert clip["eta_windows"] is None


async def test_eta_counts_only_the_time_outside_quiet_hours(
    settings: Settings, migrated: Engine, clock: FakeClock, real_clock: FakeClock
) -> None:
    # START is Monday 12:00 UTC. Quiet from 13:00 to 01:00 UTC each day.
    settings = settings.model_copy(update={"worker_quiet_hours": parse("Mon-Sun 13:00-01:00")})
    _beat(migrated, START)
    _stats(migrated, Stage.CLIP, START.replace(hour=11), 60, 3600)  # 1/min
    _add_jobs(migrated, Stage.CLIP, pending=120)  # 2 h: 1 h today, 1 h from 01:00
    app = create_app(settings, clock=clock, real_clock=real_clock)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        clip = _stages((await client.get("/api/activity")).json())["clip"]
    app.state.engine.dispose()

    assert (clip["eta_at"], clip["eta_windows"]) == ("2026-10-06T02:00:00Z", 2)


@pytest.mark.parametrize("hold", ["stage paused", "worker paused", "worker stopped"])
async def test_a_held_stage_shows_throughput_but_no_eta(
    client: AsyncClient, migrated: Engine, hold: str
) -> None:
    if hold != "worker stopped":
        _beat(migrated, START)
    with Session(migrated) as session, session.begin():
        if hold == "stage paused":
            controls.pause(session, Stage.CLIP, "alice", START)
        elif hold == "worker paused":
            controls.pause(session, controls.GLOBAL, "alice", START)
    _stats(migrated, Stage.CLIP, START.replace(hour=11), 60, 60)
    _add_jobs(migrated, Stage.CLIP, pending=10)

    body = (await client.get("/api/activity")).json()
    clip = _stages(body)["clip"]

    assert clip["throughput_per_min"] == pytest.approx(60.0)
    assert (clip["eta_at"], clip["eta_windows"]) == (None, None)
    if hold != "stage paused":
        assert body["library_eta"] is None


async def test_batch_stages_get_no_throughput_or_eta(client: AsyncClient, migrated: Engine) -> None:
    _beat(migrated, START)
    _stats(migrated, Stage.LAYOUT, START.replace(hour=11), 1, 60)
    _add_jobs(migrated, Stage.LAYOUT, pending=1)

    layout = _stages((await client.get("/api/activity")).json())["layout"]

    assert (layout["throughput_per_min"], layout["eta_at"]) == (None, None)


def _running_item(engine: Engine, stage: Stage, path: str) -> int:
    """An item, with a running `stage` job for it. Returns the item's id."""
    with Session(engine) as session, session.begin():
        item = Item(
            content_hash="0" * 64,
            path=path,
            media_type=MediaType.PHOTO,
            file_size_bytes=1,
            file_mtime_ns=0,
            first_seen_at=START,
            last_seen_at=START,
        )
        session.add(item)
        session.flush()
        session.add(
            Job(
                item_id=item.id,
                stage=stage,
                priority=PRIORITY[stage],
                status=JobStatus.RUNNING,
                attempts=0,
                enqueued_at=START,
                started_at=START,
            )
        )
        return item.id


async def test_a_running_item_job_shows_its_item(client: AsyncClient, migrated: Engine) -> None:
    item_id = _running_item(migrated, Stage.THUMBNAIL, "2024/June/a long folder name/IMG_0001.HEIC")

    stages = _stages((await client.get("/api/activity")).json())

    assert stages["thumbnail"]["current"] == {
        "id": item_id,
        "path": "2024/June/a long folder name/IMG_0001.HEIC",
        "has_thumbnail": False,
    }
    assert stages["clip"]["current"] is None


async def test_the_current_item_says_when_its_thumbnail_exists(
    client: AsyncClient, migrated: Engine, settings: Settings
) -> None:
    item_id = _running_item(migrated, Stage.CLIP, "a.jpg")
    thumbnail = thumbnail_path(settings.derived_dir, item_id, Thumbnail.MAP)
    thumbnail.parent.mkdir(parents=True)
    thumbnail.write_bytes(b"jpeg")

    clip = _stages((await client.get("/api/activity")).json())["clip"]

    assert clip["current"]["has_thumbnail"] is True


async def test_batch_jobs_show_no_item(client: AsyncClient, migrated: Engine) -> None:
    _add_jobs(migrated, Stage.WALK, running=1)

    walk = _stages((await client.get("/api/activity")).json())["walk"]

    assert (walk["running"], walk["current"]) == (1, None)


def test_the_reader_sees_a_new_running_item_after_a_commit(
    settings: Settings, migrated: Engine, clock: FakeClock, real_clock: FakeClock
) -> None:
    reader = ActivityReader(migrated, settings, clock, real_clock)
    try:
        assert _stage(reader(), Stage.SCAN).current is None
        item_id = _running_item(migrated, Stage.SCAN, "b.jpg")

        current = _stage(reader(), Stage.SCAN).current
    finally:
        reader.close()
    assert current is not None and current.id == item_id


async def test_a_stage_waits_for_the_work_queued_ahead_of_it(
    client: AsyncClient, migrated: Engine
) -> None:
    _beat(migrated, START)
    _stats(migrated, Stage.SCAN, START.replace(hour=11), 60, 60)  # 60/min
    _stats(migrated, Stage.CLIP, START.replace(hour=11), 30, 60)  # 30/min
    _add_jobs(migrated, Stage.SCAN, pending=120)  # 2 min
    _add_jobs(migrated, Stage.CLIP, pending=30)  # 1 min, after the scans

    stages = _stages((await client.get("/api/activity")).json())

    assert stages["scan"]["eta_at"] == "2026-10-05T12:02:00Z"
    assert stages["clip"]["eta_at"] == "2026-10-05T12:03:00Z"
    assert stages["clip"]["eta_is_minimum"] is False


async def test_the_library_estimate_covers_every_stage_s_queued_work(
    client: AsyncClient, migrated: Engine
) -> None:
    _beat(migrated, START)
    _stats(migrated, Stage.SCAN, START.replace(hour=11), 60, 60)  # 60/min
    _stats(migrated, Stage.CLIP, START.replace(hour=11), 30, 60)  # 30/min
    _add_jobs(migrated, Stage.SCAN, pending=120)  # 2 min
    _add_jobs(migrated, Stage.CLIP, pending=30)  # 1 min
    _add_jobs(migrated, Stage.QUALITY, pending=10)  # no pace yet

    body = (await client.get("/api/activity")).json()

    assert body["library_eta"] == {
        "eta_at": "2026-10-05T12:03:00Z",
        "eta_windows": None,
        "eta_is_minimum": True,
    }


async def test_coverage_says_what_can_be_done_yet(client: AsyncClient, migrated: Engine) -> None:
    with Session(migrated) as session, session.begin():
        for n in range(4):
            session.add(
                Item(
                    content_hash=f"{n:064x}",
                    path=f"p/{n}.jpg",
                    media_type=MediaType.PHOTO,
                    file_size_bytes=1,
                    file_mtime_ns=0,
                    first_seen_at=START,
                    last_seen_at=START,
                    status=ItemStatus.TRASHED if n == 3 else ItemStatus.ACTIVE,
                )
            )
        for n, status in enumerate(
            [GroupStatus.RESOLVED, GroupStatus.PENDING, GroupStatus.SKIPPED]
        ):
            session.add(DuplicateGroup(id=n + 1, status=status, created_at=START))
    _add_jobs(migrated, Stage.CLIP, done=3)
    _add_jobs(migrated, Stage.FACES, done=2, pending=1)
    _add_jobs(migrated, Stage.LLM_TAG, done=4)  # one is the trashed item's: capped

    body = (await client.get("/api/activity")).json()

    assert body["coverage"] == {
        "active_items": 3,
        "embedded": 3,
        "faces": 2,
        "tagged": 3,
        "duplicate_groups": 3,
        "duplicate_groups_reviewed": 1,
    }


def test_the_coverage_counts_read_indexes(migrated: Engine) -> None:
    queries = [
        "SELECT count(*) FROM items WHERE status = 'active'",
        "SELECT count(*) FROM duplicate_groups WHERE status = 'resolved'",
    ]
    with migrated.connect() as conn:
        for sql in queries:
            details = [row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}")]
            assert any("COVERING INDEX" in d for d in details), details
