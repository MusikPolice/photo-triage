"""The Activity page's data, and pausing and resuming the worker (plan §7, §6.11).

`GET /api/activity` gives the worker's state and one row per stage, counted from
`jobs`. `POST /api/scan` queues a walk of the library ("Scan now"). It and the
pause and resume endpoints answer with the new activity, and the event
stream (`photo_triage.api.events`) pushes it to every open tab, read by an
`ActivityReader`.
"""

import datetime as dt
from collections.abc import Mapping
from typing import Literal, cast

import sqlalchemy as sa
from fastapi import APIRouter, Request
from pydantic import AwareDatetime, BaseModel
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from photo_triage.api.deps import (
    Actor,
    AppClock,
    DbSession,
    get_clock,
    get_real_clock,
    get_settings,
)
from photo_triage.api.feed import Feed
from photo_triage.db.models import (
    DuplicateGroup,
    GroupStatus,
    Item,
    ItemStatus,
    Job,
    JobStats,
    JobStatus,
    StageWait,
)
from photo_triage.eta import finish_at
from photo_triage.pipeline.thumbnails import Thumbnail, thumbnail_path
from photo_triage.settings import Settings
from photo_triage.worker import controls, heartbeat, purge_schedule, waits
from photo_triage.worker.atlas_schedule import current_set
from photo_triage.worker.clock import Clock
from photo_triage.worker.layout_schedule import latest_version
from photo_triage.worker.queue import BATCH_STAGES, PRIORITY, JobQueue, Stage
from photo_triage.worker.scan_schedule import last_run, queue_walk
from photo_triage.worker.state import WorkerStatus, observed_state

router = APIRouter()


class WorkerActivity(BaseModel):
    status: WorkerStatus
    """`stopped` when the worker process isn't running, else `paused`, `quiet` or
    `running`."""
    paused: bool
    """Paused globally. Also while stopped, since the pause applies when it starts."""
    quiet_until_at: AwareDatetime | None
    """When quiet hours end, while `status` is `quiet`."""
    last_seen_at: AwareDatetime | None
    """The worker's latest heartbeat, or None if it has never run."""


class CurrentItem(BaseModel):
    """The item a stage's running job is working on."""

    id: int
    path: str
    """Relative to `PHOTO_DIR`."""
    has_thumbnail: bool
    """Whether its 64 px thumbnail exists yet, at `/api/items/{id}/thumbnail?size=64`."""


class StageActivity(BaseModel):
    stage: Stage
    kind: Literal["item", "batch"]
    """Whether a job covers one item or the whole library."""
    paused: bool
    """Paused on its own, as opposed to with the whole worker."""
    waiting: str | None = None
    """Why the worker isn't claiming the stage's jobs for now, when something it needs
    isn't answering (`llm_tag`: "Ollama at … can't be reached: …";
    `photo_triage.worker.waits`). None when it isn't waiting."""
    waiting_until_at: AwareDatetime | None = None
    """When the worker tries the stage again, while `waiting`."""
    done: int
    total: int
    """Every job: done, pending, running, errored and parked."""
    pending: int
    running: int
    errored: int
    """Failed, and waiting to be retried."""
    parked: int
    """Failed too many times, and waiting for someone to look."""
    last_finished_at: AwareDatetime | None = None
    """Batch stages: when the latest run finished, if any has."""
    last_actor: str | None = None
    """Batch stages: who asked for the latest finished run. None when the schedule
    or the pipeline queued it."""
    next_scheduled_at: AwareDatetime | None = None
    """When the schedule queues the stage next: the walk, on `SCAN_SCHEDULE`, and
    the purge, a day after its last run."""
    throughput_per_min: float | None = None
    """Item stages (and noop): items done per minute of the worker's time on them, over the
    last `THROUGHPUT_WINDOW`. None with no work in that time."""
    eta_at: AwareDatetime | None = None
    """Item stages with work left and a throughput: when it will be done, after the
    work queued ahead of it at its priority or higher (`work_ahead`), counting only
    the time outside quiet hours. None while the stage or the worker is paused, or
    the worker is stopped."""
    eta_is_minimum: bool = False
    """The ETA leaves out a stage ahead that has work but no throughput yet, so it's
    the soonest it could be."""
    current: CurrentItem | None = None
    """Item stages: the item its running job is working on. None while no job runs,
    and always for batch stages."""
    eta_windows: int | None = None
    """With quiet hours, how many working windows the work left spans (1: this one,
    or the next during quiet hours). None without quiet hours."""


class LibraryEta(BaseModel):
    """When the worker will be through all the work queued now, every stage's
    (plan §7): the stages share one worker, so each one's ETA alone understates it."""

    eta_at: AwareDatetime
    """Counting only the time outside quiet hours."""
    eta_windows: int | None = None
    """With quiet hours, how many working windows the work spans. None without."""
    eta_is_minimum: bool = False
    """A stage with work has no throughput yet, so its work isn't counted."""


class Coverage(BaseModel):
    """What can be done yet (plan §7, "Library coverage summary")."""

    active_items: int
    """Items in the library: the whole for the shares below."""
    embedded: int
    """Items with CLIP done: on the map and found by search. At most `active_items`."""
    faces: int
    """Items looked at for faces. At most `active_items`."""
    tagged: int
    """Items the model has tagged. At most `active_items`."""
    duplicate_groups: int
    duplicate_groups_reviewed: int
    """Groups resolved: kept, or the rest sent to the trash."""


class Activity(BaseModel):
    worker: WorkerActivity
    coverage: Coverage | None = None
    stages: list[StageActivity]
    """In priority order."""
    library_eta: LibraryEta | None = None
    """None with nothing timed left, no throughput for any of it, or the worker
    paused or stopped."""
    layout_version: int | None
    """The current map layout's version (`GET /api/map/points`), or None before the
    first fit. Open maps reload their points when it changes."""
    atlas_version: int | None
    """The layout version of the newest complete set of atlas sheets
    (`GET /api/map/atlases`), or None before the first. It trails `layout_version`
    while a new set is drawn. Open maps reload the manifest when it changes."""


type JobCounts = dict[tuple[Stage, JobStatus], int]
type Running = dict[str, tuple[int, str]]
"""Each stage's running item job: its item's id and path."""
type Throughputs = dict[str, float]
"""Items per busy minute, by stage."""

THROUGHPUT_WINDOW = dt.timedelta(hours=24)
"""How far back throughput looks: long enough to span a night's run during the
day, short enough to follow a change of pace."""


def read_running(session: Session, stages: list[Stage]) -> Running:
    """The item each stage is working on, from its running job. One worker means one
    at most, over `ix_jobs_stage_status`."""
    rows = session.execute(
        sa.select(Job.stage, Item.id, Item.path)
        .join(Item, Item.id == Job.item_id)
        .where(Job.stage.in_(stages), Job.status == JobStatus.RUNNING)
    )
    return {stage: (item_id, path) for stage, item_id, path in rows}


def read_throughputs(session: Session, now: dt.datetime) -> Throughputs:
    """Each stage's items per busy minute over `THROUGHPUT_WINDOW`, from the hourly
    `job_stats` rows (a range over its primary key). Busy time, not wall-clock time,
    so pauses and quiet hours don't drag it down."""
    since = (now - THROUGHPUT_WINDOW).replace(minute=0, second=0, microsecond=0)
    rows = session.execute(
        sa.select(
            JobStats.stage, sa.func.sum(JobStats.processed), sa.func.sum(JobStats.busy_seconds)
        )
        .where(JobStats.hour_start_at >= since)
        .group_by(JobStats.stage)
    )
    return {
        stage: processed / (busy_s / 60)
        for stage, processed, busy_s in rows
        if processed and busy_s
    }


class LastRun(BaseModel):
    finished_at: AwareDatetime | None = None
    actor: str | None = None


type LastRuns = dict[Stage, LastRun]
"""The latest finished run of each batch stage that has one."""


def read_last_runs(session: Session) -> LastRuns:
    """The latest finished run of each batch stage: one lookup each over
    `ix_jobs_stage_status`, since the queue keeps one done job per batch stage."""
    runs: LastRuns = {}
    for stage in BATCH_STAGES:
        job = last_run(session, stage)
        if job is not None:
            runs[stage] = LastRun(finished_at=job.finished_at, actor=job.actor)
    return runs


def shown_stages(settings: Settings) -> list[Stage]:
    """The stages the Activity page lists, in priority order."""
    return [s for s in Stage if s != Stage.NOOP or settings.worker_noop_stage]


def count_jobs(session: Session, stages: list[Stage]) -> JobCounts:
    """How many jobs each stage has in each status.

    One count per stage and status over `ix_jobs_stage_status`, in a single
    statement. On a large table that's several times faster than a `GROUP BY`,
    which aggregates every row rather than counting index ranges (#24).
    """
    keys = [(stage, status) for stage in stages for status in JobStatus]
    counts = [
        sa.select(sa.func.count()).where(Job.stage == stage, Job.status == status).scalar_subquery()
        for stage, status in keys
    ]
    row = session.execute(sa.select(*counts)).one()
    return dict(zip(keys, row, strict=True))


def read_activity(
    session: Session,
    settings: Settings,
    now: dt.datetime,
    real_now: dt.datetime,
    counts: JobCounts | None = None,
    last_runs: LastRuns | None = None,
    throughputs: Throughputs | None = None,
    running: Running | None = None,
) -> Activity:
    """The activity at `now` (the app's clock), judging the heartbeat at `real_now`.
    Jobs are counted, the last batch runs read and the throughputs worked out, unless
    `counts` (from `count_jobs`), `last_runs` (from `read_last_runs`), `throughputs`
    (from `read_throughputs`) and `running` (from `read_running`) are given."""
    state = observed_state(session, settings.worker_quiet_hours, settings.tz, now, real_now)
    paused = controls.paused_scopes(session)
    last = heartbeat.last(session)
    stages = shown_stages(settings)
    if counts is None:
        counts = count_jobs(session, stages)
    if last_runs is None:
        last_runs = read_last_runs(session)
    if throughputs is None:
        throughputs = read_throughputs(session, now)
    if running is None:
        running = read_running(session, stages)
    held = state.status != WorkerStatus.RUNNING and state.status != WorkerStatus.QUIET
    stage_waits = waits.waiting(session, now)
    rows = [
        _with_wait(
            stage_waits,
            _with_runs(settings, now, last_runs, _stage_activity(stage, counts, stage in paused)),
        )
        for stage in stages
    ]
    ahead = work_ahead(rows, throughputs)
    return Activity(
        coverage=read_coverage(session, counts),
        layout_version=session.scalar(latest_version()),
        atlas_version=current_set(settings.derived_dir),
        worker=WorkerActivity(
            status=state.status,
            paused=controls.GLOBAL in paused,
            quiet_until_at=state.quiet_until_at,
            last_seen_at=None if last is None else last.seen_at,
        ),
        stages=[
            _with_current(
                settings, running, _with_eta(settings, now, throughputs, ahead, held, row)
            )
            for row in rows
        ],
        library_eta=None if held else library_eta(settings, now, ahead),
    )


def read_coverage(session: Session, counts: JobCounts) -> Coverage:
    """The coverage figures. Each stage's share is its done jobs, from `counts` (one
    indexed count per stage and status, already read for the stage rows), against
    the active items (`ix_items_status`), at most all of them: an item trashed after
    it was done still counts until it's purged, which overstates a share by at most
    the size of the trash. Counting only active items' jobs took 55 ms on the real
    library, which every recount would pay. The groups come from
    `ix_duplicate_groups_status_id`."""

    def groups(*statuses: GroupStatus) -> sa.ScalarSelect[int]:
        return (
            sa.select(sa.func.count())
            .select_from(DuplicateGroup)
            .where(DuplicateGroup.status.in_(statuses))
            .scalar_subquery()
        )

    active, all_groups, reviewed = session.execute(
        sa.select(
            sa.select(sa.func.count())
            .select_from(Item)
            .where(Item.status == ItemStatus.ACTIVE)
            .scalar_subquery(),
            groups(*GroupStatus),
            groups(GroupStatus.RESOLVED),
        )
    ).one()

    def done(stage: Stage) -> int:
        return min(counts.get((stage, JobStatus.DONE), 0), active)

    return Coverage(
        active_items=active,
        embedded=done(Stage.CLIP),
        faces=done(Stage.FACES),
        tagged=done(Stage.LLM_TAG),
        duplicate_groups=all_groups,
        duplicate_groups_reviewed=reviewed,
    )


def _with_wait(stage_waits: Mapping[str, StageWait], row: StageActivity) -> StageActivity:
    """Add why the stage is waiting, if it is."""
    wait = stage_waits.get(row.stage)
    if wait is None:
        return row
    return row.model_copy(update={"waiting": wait.reason, "waiting_until_at": wait.until_at})


def _with_current(settings: Settings, running: Running, row: StageActivity) -> StageActivity:
    """Add the item the stage's running job is on, if any."""
    if row.stage not in running:
        return row
    item_id, path = running[row.stage]
    thumbnail = thumbnail_path(settings.derived_dir, item_id, Thumbnail.MAP)
    current = CurrentItem(id=item_id, path=path, has_thumbnail=thumbnail.exists())
    return row.model_copy(update={"current": current})


def _timed(row: StageActivity) -> bool:
    """Whether a stage gets a throughput and an ETA: item stages, and noop, whose
    jobs each stand for one unit of work (dev only). A batch run covers the whole
    library, so it has neither."""
    return row.kind == "item" or row.stage == Stage.NOOP


def work_ahead(
    rows: list[StageActivity], throughputs: Throughputs
) -> dict[str, tuple[float, bool]]:
    """For each timed stage with work left: the worker's minutes until it's done,
    and whether that's only a minimum.

    The worker claims jobs by priority, interleaving a tier's stages by when they
    were queued. So a stage is done once its own work and that of every stage at
    its priority or higher is: the sum of each one's work left over its throughput.
    A paused stage's work counts, since it runs on resume. A stage with work but no
    throughput yet can't be timed, so the total is then a minimum.
    """
    ahead: dict[str, tuple[float, bool]] = {}
    for row in rows:
        if not _timed(row) or _left(row) == 0:
            continue
        minutes, minimum = 0.0, False
        for other in rows:
            if not _timed(other) or _left(other) == 0:
                continue
            if PRIORITY[other.stage] > PRIORITY[row.stage]:
                continue
            rate = throughputs.get(other.stage)
            if rate is None:
                minimum = True
            else:
                minutes += _left(other) / rate
        ahead[row.stage] = (minutes, minimum)
    return ahead


def library_eta(
    settings: Settings, now: dt.datetime, ahead: dict[str, tuple[float, bool]]
) -> LibraryEta | None:
    """When all the queued work is done: the work ahead of the last stage to finish
    (`work_ahead`), which is every timed stage's work left over its throughput,
    through quiet hours. None if none of it can be timed."""
    if not ahead:
        return None
    last = max(ahead, key=lambda stage: PRIORITY[Stage(stage)])
    minutes, minimum = ahead[last]
    if minutes == 0:
        return None
    eta = finish_at(now, dt.timedelta(minutes=minutes), settings.worker_quiet_hours, settings.tz)
    if eta is None:
        return None
    return LibraryEta(eta_at=eta.done_at, eta_windows=eta.windows, eta_is_minimum=minimum)


def _left(row: StageActivity) -> int:
    """Jobs that will still run: pending, running and waiting to retry."""
    return row.pending + row.running + row.errored


def _with_eta(
    settings: Settings,
    now: dt.datetime,
    throughputs: Throughputs,
    ahead: dict[str, tuple[float, bool]],
    held: bool,
    row: StageActivity,
) -> StageActivity:
    """Add a timed stage's throughput, and its ETA (`work_ahead`) unless it can't
    run now: it's paused, or the worker is paused or stopped. Quiet hours are
    counted in."""
    if not _timed(row):
        return row
    rate = throughputs.get(row.stage)
    if rate is None or row.stage not in ahead or held or row.paused:
        return row.model_copy(update={"throughput_per_min": rate})
    minutes, minimum = ahead[row.stage]
    eta = finish_at(now, dt.timedelta(minutes=minutes), settings.worker_quiet_hours, settings.tz)
    return row.model_copy(
        update={
            "throughput_per_min": rate,
            "eta_at": None if eta is None else eta.done_at,
            "eta_windows": None if eta is None else eta.windows,
            "eta_is_minimum": minimum,
        }
    )


def _with_runs(
    settings: Settings, now: dt.datetime, last_runs: LastRuns, row: StageActivity
) -> StageActivity:
    """Add a batch stage's last run, and the next scheduled one of the walk and the
    daily purge. The other batch stages have no schedule: the pipeline queues them."""
    if row.kind != "batch":
        return row
    last = last_runs.get(row.stage, LastRun())
    update: dict[str, object] = {"last_finished_at": last.finished_at, "last_actor": last.actor}
    if row.stage == Stage.WALK:
        update["next_scheduled_at"] = settings.scan_schedule.next_at(now, settings.tz)
    elif row.stage == Stage.PURGE:
        update["next_scheduled_at"] = purge_schedule.next_at(last.finished_at)
    return row.model_copy(update=update)


def _stage_activity(stage: Stage, counts: JobCounts, paused: bool) -> StageActivity:
    by_status = {status: counts[stage, status] for status in JobStatus}
    return StageActivity(
        stage=stage,
        kind="batch" if stage in BATCH_STAGES else "item",
        paused=paused,
        done=by_status[JobStatus.DONE],
        total=sum(by_status.values()),
        pending=by_status[JobStatus.PENDING],
        running=by_status[JobStatus.RUNNING],
        errored=by_status[JobStatus.ERROR],
        parked=by_status[JobStatus.PARKED],
    )


class ActivityReader:
    """Reads the activity for the event feed, recounting jobs only after a commit.

    `PRAGMA data_version` changes on a connection only when another connection
    commits, so the reader keeps a connection of its own, on which it only reads.
    So are the batch stages' last runs. The worker's state and heartbeat are read every time, and
    the next scheduled walk worked out, since quiet hours, a stale heartbeat and the
    schedule change with the clock and not with the data. Not thread-safe:
    the feed never runs two reads at once.
    """

    def __init__(self, engine: Engine, settings: Settings, clock: Clock, real_clock: Clock) -> None:
        self._engine = engine
        self._settings = settings
        self._clock = clock
        self._real_clock = real_clock
        self._connection: Connection | None = None
        self._data_version: int | None = None
        self._counts: JobCounts | None = None
        self._last_runs: LastRuns | None = None
        self._throughputs: Throughputs | None = None
        self._running: Running | None = None

    def __call__(self) -> Activity:
        if self._connection is None:
            self._connection = self._engine.connect()
            self._data_version = None
        try:
            with Session(bind=self._connection) as session:
                # Before counting, so a commit in between is counted again next time.
                version = session.execute(sa.text("PRAGMA data_version")).scalar_one()
                if version != self._data_version or self._counts is None:
                    self._counts = count_jobs(session, shown_stages(self._settings))
                    self._last_runs = read_last_runs(session)
                    self._throughputs = read_throughputs(session, self._clock())
                    self._running = read_running(session, shown_stages(self._settings))
                    self._data_version = version
                return read_activity(
                    session,
                    self._settings,
                    self._clock(),
                    self._real_clock(),
                    self._counts,
                    self._last_runs,
                    self._throughputs,
                    self._running,
                )
        except Exception:
            self.close()  # start again on a fresh connection
            raise

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None


def current_activity(request: Request, session: Session) -> Activity:
    now, real_now = get_clock(request)(), get_real_clock(request)()
    return read_activity(session, get_settings(request), now, real_now)


def get_feed(request: Request) -> Feed[Activity]:
    return cast(Feed[Activity], request.app.state.feed)


@router.get("/activity")
def get_activity(request: Request, session: DbSession) -> Activity:
    return current_activity(request, session)


@router.post("/scan")
def scan_now(request: Request, session: DbSession, actor: Actor, clock: AppClock) -> Activity:
    """Queue a walk of the library, unless one is waiting or running."""
    with session.begin():
        queue_walk(session, JobQueue(clock), actor)
    get_feed(request).poke()
    return current_activity(request, session)


@router.post("/worker/pause")
def pause_worker(request: Request, session: DbSession, actor: Actor, clock: AppClock) -> Activity:
    """Pause every stage. A job already running finishes."""
    return _set_paused(request, session, controls.GLOBAL, True, actor, clock)


@router.post("/worker/resume")
def resume_worker(request: Request, session: DbSession, actor: Actor, clock: AppClock) -> Activity:
    """Undo a global pause. Stages paused on their own stay paused."""
    return _set_paused(request, session, controls.GLOBAL, False, actor, clock)


@router.post("/worker/stages/{stage}/pause")
def pause_stage(
    request: Request, stage: Stage, session: DbSession, actor: Actor, clock: AppClock
) -> Activity:
    """Pause one stage. A job of that stage already running finishes."""
    return _set_paused(request, session, stage, True, actor, clock)


@router.post("/worker/stages/{stage}/resume")
def resume_stage(
    request: Request, stage: Stage, session: DbSession, actor: Actor, clock: AppClock
) -> Activity:
    return _set_paused(request, session, stage, False, actor, clock)


def _set_paused(
    request: Request, session: Session, scope: str, paused: bool, actor: str, clock: Clock
) -> Activity:
    set_control = controls.pause if paused else controls.resume
    with session.begin():
        set_control(session, scope, actor, clock())
    get_feed(request).poke()
    return current_activity(request, session)
