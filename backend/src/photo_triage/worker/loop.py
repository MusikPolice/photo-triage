"""The worker loop: claim the next job, run it, record the result (plan §6.11).

There's a single worker. Each job takes three short transactions: the claim is
committed before the job runs, and the result straight after, so the API and the
scanner can write to the database while a job runs. If the process dies mid-run, the
job stays `running` until `recover` puts it back at the next start.

Before each claim the worker checks whether it's paused (`controls`) or in quiet
hours, so a job that's running when either starts is finished first. Before that,
it queues a walk if `SCAN_SCHEDULE` says one is due, even when paused or quiet
(`photo_triage.worker.scan_schedule`), and with `purge_daily`, the daily purge of
the trash (`photo_triage.worker.purge_schedule`).

When an item stage's job finishes, it queues the stages after it that are now due
for the item (`reconcile.chain`), so new items flow straight through. After each
walk it reconciles the item stages (`photo_triage.worker.reconcile`).

With `layout_model`, it also queues a layout fit when one is due
(`photo_triage.worker.layout_schedule`), after each job that leads to an embedding,
whether it succeeded or failed, and after each reconcile. With `derived_dir`, it
queues the atlases after each layout job and each reconcile, when the newest set
isn't the current layout's (`photo_triage.worker.atlas_schedule`), and with
`layout_model`, duplicate grouping after each layout job and each reconcile, when a
fit has finished since the last grouping (`photo_triage.worker.duplicate_schedule`).
If it runs `recognize`, it queues one after each `faces` job and each reconcile,
when no faces are left to find and they've changed since the last recognition
(`photo_triage.worker.recognize_schedule`); and if it runs `face_clusters`, one
after each `faces` or `recognize` job and each reconcile, likewise, once
recognition is done (`photo_triage.worker.cluster_schedule`).

A runner that raises `StageUnavailableError` (Ollama not answering, for `llm_tag`)
has its job put back without counting an attempt, and its stage waits a while before
the worker claims its jobs again (`photo_triage.worker.waits`). The other stages run
meanwhile. Each time the worker goes idle after running jobs, it calls its `on_idle`
hooks, such as the tagging summary.
"""

import datetime as dt
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from photo_triage.db.models import JOB_IS_OPEN, Job, JobStatus
from photo_triage.quiet_hours import UTC_ZONE, QuietHours
from photo_triage.schedule import Schedule
from photo_triage.worker import (
    atlas_schedule,
    cluster_schedule,
    duplicate_schedule,
    layout_schedule,
    purge_schedule,
    recognize_schedule,
    waits,
)
from photo_triage.worker.clock import Clock, Timer, utc_now
from photo_triage.worker.queue import JobQueue, Stage
from photo_triage.worker.reconcile import chain, reconcile
from photo_triage.worker.scan_schedule import scheduled_walk_due
from photo_triage.worker.stages import ItemStage, Runner
from photo_triage.worker.state import WorkerState, WorkerStatus, read_state

logger = logging.getLogger(__name__)

SUMMARY_INTERVAL_S = 300.0
"""How often a progress summary is logged at INFO while jobs are running."""

PURGE_RECHECK = dt.timedelta(minutes=1)
"""How soon to look again for the next purge while one is open."""

IDLE_POLL_S = 2.0
"""How long the worker waits before looking again when there's nothing to run."""


class Worker:
    def __init__(
        self,
        engine: Engine,
        runners: Mapping[str, Runner],
        *,
        queue: JobQueue | None = None,
        clock: Clock = utc_now,
        timer: Timer = time.monotonic,
        quiet_hours: QuietHours | None = None,
        zone: ZoneInfo = UTC_ZONE,
        summary_interval_s: float = SUMMARY_INTERVAL_S,
        item_stages: Mapping[str, ItemStage] | None = None,
        scan_schedule: Schedule | None = None,
        layout_model: str | None = None,
        derived_dir: Path | None = None,
        purge_daily: bool = False,
        on_idle: Sequence[Callable[[], None]] = (),
    ) -> None:
        """`clock` should be the queue's clock. `zone` is the one quiet hours and
        `scan_schedule` are in. `item_stages` are the stages to reconcile, whose
        versions jobs record. Without `scan_schedule`, walks are queued only by hand.
        `layout_model` is `CLIP_MODEL`, whose embeddings are laid out; without it,
        layout fits are queued only by hand. `derived_dir` holds the atlases;
        without it, they're queued only by hand. With `purge_daily`, the trash is
        purged daily; without it, only by hand."""
        self._engine = engine
        self._sessions = sessionmaker(engine, expire_on_commit=False)
        self._runners = dict(runners)
        self._item_stages = dict(item_stages or {})
        self._versions = {name: stage.version for name, stage in self._item_stages.items()}
        self._versions[Stage.FACE_CLUSTERS] = cluster_schedule.VERSION
        self._queue = queue or JobQueue(clock)
        self._clock = clock
        self._timer = timer
        self._quiet_hours = quiet_hours
        self._zone = zone
        self._scan_schedule = scan_schedule
        self._schedule_checked_to: dt.datetime | None = None
        """The schedule has nothing due before this, unless a walk is deleted."""
        self._state = WorkerState()
        self._progress = _Progress(timer, summary_interval_s)
        self._layout_model = layout_model
        self._derived_dir = derived_dir
        self._growth_checked_s: float | None = None
        self._purge_daily = purge_daily
        self._purge_checked_to: dt.datetime | None = None
        """No purge is due before this, unless a purge job is deleted."""
        self._on_idle = tuple(on_idle)
        self._ran_since_idle = False

    @property
    def state(self) -> WorkerState:
        """As of the last attempt to claim a job."""
        return self._state

    def recover(self) -> int:
        """Count jobs left running when the worker last stopped as failed attempts,
        requeueing or parking them. Call at startup. Returns how many there were."""
        with self._sessions.begin() as session:
            jobs = self._queue.recover(session, self._versions)
        for job in jobs:
            if job.status == JobStatus.PARKED:
                # No traceback: the process that ran it is gone.
                logger.error(
                    "Parked %s after %d failed attempts, the last interrupted when the "
                    "worker stopped",
                    _describe(job),
                    job.attempts,
                )
            else:
                logger.warning(
                    "%s was interrupted when the worker stopped (attempt %d of %d), queued again",
                    _describe(job).capitalize(),
                    job.attempts,
                    self._queue.max_attempts,
                )
        return len(jobs)

    def reconcile(self) -> dict[str, int]:
        """Queue every item stage that's due, a layout fit if one is, the atlases if
        they're behind the layout, duplicate grouping if a fit has finished since the
        last, and face clustering if the faces have changed. Returns how many jobs each
        stage got."""
        queued = reconcile(self._engine, self._item_stages, self._clock())
        with self._sessions.begin() as session:
            if self._queue_layout(session, check_growth=True):
                queued[Stage.LAYOUT] = 1
            if self._queue_atlases(session):
                queued[Stage.ATLASES] = 1
            if self._queue_duplicates(session):
                queued[Stage.DUPLICATES] = 1
            if self._queue_recognize(session):
                queued[Stage.RECOGNIZE] = 1
            if self._queue_face_clusters(session):
                queued[Stage.FACE_CLUSTERS] = 1
        return queued

    def run_one(self) -> bool:
        """Claim the next job for a stage this worker runs, run it, and record the
        result. Returns False if there was nothing to run, or the worker is paused or
        in quiet hours."""
        self._queue_scheduled_walk()
        self._queue_purge()
        with self._sessions.begin() as session:
            now = self._clock()
            # Jobs another machine held and let lapse come back first (#277).
            self._queue.release_expired(session)
            state = read_state(session, self._quiet_hours, self._zone, now)
            job = None
            if state.status == WorkerStatus.RUNNING:
                held = state.paused_stages | waits.waiting(session, now).keys()
                stages = [stage for stage in self._runners if stage not in held]
                job = self._queue.claim(session, stages=stages)
        self._set_state(state)
        if job is None:
            if self._ran_since_idle:
                self._ran_since_idle = False
                for hook in self._on_idle:
                    hook()
            return False
        self._ran_since_idle = True

        logger.debug("Running %s", _describe(job))
        started_s = self._timer()
        try:
            changed = self._runners[job.stage](job)
        except waits.StageUnavailableError as exc:
            self._wait(job, exc)
        except Exception as exc:
            self._record_failure(job, exc, self._timer() - started_s)
        else:
            duration_s = self._timer() - started_s
            with self._sessions.begin() as session:
                if session.get(Job, job.id) is None:
                    # Deleted with its item while it ran, so there's nothing to record.
                    logger.info("%s finished, but its item is gone", _describe(job).capitalize())
                    return True
                self._queue.complete(
                    session,
                    job.id,
                    duration_s,
                    version=self._versions.get(job.stage),
                    output_changed=changed is not False,
                )
                if waits.clear(session, job.stage):
                    logger.info("%s is running again", job.stage)
                chained = self._chain(session, job)
                if job.stage in layout_schedule.EMBEDDING_PIPELINE and self._queue_layout(session):
                    chained.append(Stage.LAYOUT)
                if job.stage == Stage.LAYOUT and self._queue_atlases(session):
                    chained.append(Stage.ATLASES)
                if job.stage == Stage.LAYOUT and self._queue_duplicates(session):
                    chained.append(Stage.DUPLICATES)
                if job.stage == Stage.FACES and self._queue_recognize(session):
                    chained.append(Stage.RECOGNIZE)
                if job.stage in (Stage.FACES, Stage.RECOGNIZE) and self._queue_face_clusters(
                    session
                ):
                    chained.append(Stage.FACE_CLUSTERS)
            logger.debug("Finished %s in %.3f s", _describe(job), duration_s)
            if chained:
                logger.debug("Queued %s after it", ", ".join(chained))
            self._progress.processed[job.stage] += 1
            if job.stage == Stage.WALK:
                self.reconcile()
        self._summarize_if_due()
        return True

    def drain(self) -> int:
        """Run jobs until none is ready (`--once`). Returns how many ran.

        Jobs waiting out a backoff aren't ready, so they're left for a later run.
        """
        count = 0
        while self.run_one():
            count += 1
        self._summarize()
        return count

    def run(self, stop: threading.Event, idle_poll_s: float = IDLE_POLL_S) -> None:
        """Run jobs until `stop` is set. The job in progress is finished first."""
        while not stop.is_set():
            if not self.run_one():
                self._summarize_if_due()
                stop.wait(idle_poll_s)
        if self._ran_since_idle:
            self._ran_since_idle = False
            for hook in self._on_idle:
                hook()
        self._summarize()

    def _queue_scheduled_walk(self) -> None:
        """Queue a walk if one is due on `SCAN_SCHEDULE`. Looks in the database only
        once each scheduled time has passed, not before every claim."""
        if self._scan_schedule is None:
            return
        now = self._clock()
        if self._schedule_checked_to is not None and now < self._schedule_checked_to:
            return
        with self._sessions.begin() as session:
            due_at = scheduled_walk_due(session, self._scan_schedule, self._zone, now)
            if due_at is not None:
                self._queue.enqueue(session, Stage.WALK)
        if due_at is not None:
            logger.info(
                "Queued the walk scheduled for %s",
                f"{due_at.astimezone(self._zone):%a %Y-%m-%d %H:%M %Z}",
            )
        self._schedule_checked_to = self._scan_schedule.next_at(now, self._zone)

    def _queue_purge(self) -> None:
        """Queue the daily purge if it's due. Looks in the database only once it
        might be: a minute after the last look while a purge is open."""
        if not self._purge_daily:
            return
        now = self._clock()
        if self._purge_checked_to is not None and now < self._purge_checked_to:
            return
        with self._sessions.begin() as session:
            next_at = purge_schedule.queue_if_due(session, self._queue, now)
        self._purge_checked_to = next_at or now + PURGE_RECHECK
        if next_at is None:
            logger.debug("Purge queued or still open; looking again at %s", self._purge_checked_to)

    def _chain(self, session: Session, job: Job) -> list[str]:
        """Queue the item stages that `job`, just done, makes due for its item."""
        if job.stage not in self._item_stages:
            return []
        # Its item now, which a move may have changed while it ran (`scan`).
        item_id = session.scalar(sa.select(Job.item_id).where(Job.id == job.id))
        if item_id is None:
            return []
        return chain(session, self._item_stages, job.stage, item_id, self._clock())

    def _queue_layout(self, session: Session, *, check_growth: bool | None = None) -> bool:
        """Queue a layout fit if one is due. The growth rule is checked at most once
        per `GROWTH_CHECK_INTERVAL_S`, unless `check_growth` says otherwise."""
        if self._layout_model is None:
            return False
        if check_growth is None:
            now_s = self._timer()
            last_s = self._growth_checked_s
            check_growth = (
                last_s is None or now_s - last_s >= layout_schedule.GROWTH_CHECK_INTERVAL_S
            )
            if check_growth:
                self._growth_checked_s = now_s
        queued = layout_schedule.queue_if_due(
            session, self._queue, self._layout_model, check_growth=check_growth
        )
        if queued:
            logger.info("Queued a layout fit: the embedded items have changed")
        return queued

    def _queue_duplicates(self, session: Session) -> bool:
        """Queue a duplicate grouping if a layout fit has finished since the last."""
        if self._layout_model is None:
            return False
        queued = duplicate_schedule.queue_if_due(session, self._queue)
        if queued:
            logger.info("Queued duplicate grouping: the embedded items have changed")
        return queued

    def _queue_recognize(self, session: Session) -> bool:
        """Queue a recognition if the faces have changed and none are left to find."""
        if Stage.RECOGNIZE not in self._runners:
            return False
        queued = recognize_schedule.queue_if_due(session, self._queue)
        if queued:
            logger.info("Queued recognition: the faces have changed")
        return queued

    def _queue_face_clusters(self, session: Session) -> bool:
        """Queue a face clustering if the faces have changed and none are left to find."""
        if Stage.FACE_CLUSTERS not in self._runners:
            return False
        queued = cluster_schedule.queue_if_due(session, self._queue)
        if queued:
            logger.info("Queued face clustering: the faces have changed")
        return queued

    def _queue_atlases(self, session: Session) -> bool:
        """Queue an atlases job if the newest set isn't the current layout's."""
        if self._derived_dir is None:
            return False
        queued = atlas_schedule.queue_if_due(session, self._queue, self._derived_dir)
        if queued:
            logger.info("Queued the atlases: the layout has changed")
        return queued

    def _set_state(self, state: WorkerState) -> None:
        if state != self._state:
            logger.info("%s", state.describe(self._zone))
            self._state = state

    def _wait(self, job: Job, exc: waits.StageUnavailableError) -> None:
        """Put the job back, and hold its stage for a while."""
        now = self._clock()
        with self._sessions.begin() as session:
            self._queue.release(session, job.id)
            wait = waits.wait(session, job.stage, str(exc), now)
            first = wait.since_at == now
            until_at = wait.until_at
        log = logger.warning if first else logger.debug
        log(
            "%s is waiting until %s: %s",
            job.stage,
            until_at.isoformat().replace("+00:00", "Z"),
            exc,
        )

    def _record_failure(self, job: Job, exc: Exception, duration_s: float) -> None:
        with self._sessions.begin() as session:
            status = self._queue.fail(
                session, job.id, exc, duration_s, version=self._versions.get(job.stage)
            )
            failed = session.get_one(Job, job.id)
            attempts, retry_at = failed.attempts, failed.retry_at
            if job.stage in layout_schedule.EMBEDDING_PIPELINE:
                # The pipeline's last job may be one that failed.
                self._queue_layout(session)
        self._progress.errors[job.stage] += 1
        if status == JobStatus.PARKED:
            logger.error(
                "Parked %s after %d failed attempts", _describe(job), attempts, exc_info=exc
            )
        else:
            assert retry_at is not None
            logger.warning(
                "%s failed (attempt %d of %d), retrying after %s: %s",
                _describe(job).capitalize(),
                attempts,
                self._queue.max_attempts,
                retry_at.isoformat().replace("+00:00", "Z"),
                _one_line(exc),
            )

    def _summarize_if_due(self) -> None:
        if self._progress.due():
            self._summarize()

    def _summarize(self) -> None:
        """Log what was done since the last summary, if anything."""
        progress = self._progress
        if not progress.processed and not progress.errors:
            progress.restart()
            return
        stages = sorted(progress.processed.keys() | progress.errors.keys())
        done = "; ".join(
            f"{stage} {progress.processed[stage]} done, {progress.errors[stage]} failed"
            for stage in stages
        )
        with self._sessions() as session:
            open_jobs = session.scalar(
                sa.select(sa.func.count()).select_from(Job).where(sa.text(JOB_IS_OPEN))
            )
        logger.info(
            "Progress in the last %.0f s: %s. %d job(s) waiting.",
            progress.elapsed_s(),
            done,
            open_jobs,
        )
        progress.restart()


class _Progress:
    """Runs per stage since the last summary."""

    def __init__(self, timer: Timer, interval_s: float) -> None:
        self._timer = timer
        self._interval_s = interval_s
        self.restart()

    def restart(self) -> None:
        self.processed: Counter[str] = Counter()
        self.errors: Counter[str] = Counter()
        self._since_s = self._timer()

    def elapsed_s(self) -> float:
        return self._timer() - self._since_s

    def due(self) -> bool:
        return self.elapsed_s() >= self._interval_s


def _describe(job: Job) -> str:
    item = "batch" if job.item_id is None else f"item {job.item_id}"
    return f"{job.stage} job {job.id} ({item})"


def _one_line(exc: BaseException) -> str:
    return " ".join(f"{type(exc).__name__}: {exc}".split())
