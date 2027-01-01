"""The persistent, priority-ordered job queue on the `jobs` table (plan §6.11).

A job's life:

    pending ─claim─► running ─complete─► done
                        │
                       fail ─► error ─(backoff passes)─claim─► running ...
                        │
                        └─(after `max_attempts` failures)─► parked ─retry─► pending

Every state lives in SQLite, so nothing is lost when the process stops. Only the
latest done job, and the latest parked one, is kept for each stage and item (see
`complete`). Done and failed runs of item stages record the stage's version, which
`photo_triage.worker.reconcile` compares with the current one.

Methods take the caller's `Session` and don't commit, so enqueueing can share a
transaction with the change that caused it. Keep transactions short: SQLite has
one write lock, so the worker commits a claim before running the job (see `claim`).

`complete` and `fail` also add the run to its hour's `job_stats` row, in the same
transaction as the job's new status, so the two can't disagree after a crash.
"""

import datetime as dt
import traceback
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from photo_triage.db.models import JOB_IS_OPEN, Job, JobStats, JobStatus
from photo_triage.worker.clock import Clock, utc_now


class Stage(StrEnum):
    METADATA_WRITE = "metadata_write"
    WALK = "walk"
    """Lists the library and queues a `scan` job per new or changed file."""
    SCAN = "scan"
    METADATA_READ = "metadata_read"
    """Reads dimensions, duration, capture time and keywords. Each scan queues it."""
    FRAMES = "frames"
    """Samples a video's frames, which the stages after it read. Videos only."""
    THUMBNAIL = "thumbnail"
    CLIP = "clip"
    QUALITY = "quality"
    FACES = "faces"
    FACE_CLUSTERS = "face_clusters"
    """Groups the faces with no person, once `faces` has nothing left to do."""
    RECOGNIZE = "recognize"
    """Gives unassigned faces the people they look like, once `faces` has nothing
    left to do or the labels change."""
    LAYOUT = "layout"
    DUPLICATES = "duplicates"
    PURGE = "purge"
    """Deletes trashed files past retention, daily (`photo_triage.worker.purge_schedule`)."""
    ATLASES = "atlases"
    LLM_TAG = "llm_tag"
    NOOP = "noop"
    """Does nothing, for exercising the worker by hand. Runs only when enabled
    (`WORKER_NOOP_STAGE`)."""


PRIORITY: dict[Stage, int] = {
    Stage.METADATA_WRITE: 0,
    Stage.WALK: 1,
    # Ahead of the scans still to do, so capture dates appear early in a first pass.
    Stage.METADATA_READ: 2,
    Stage.SCAN: 3,
    Stage.FRAMES: 4,  # a video's input to its thumbnails
    Stage.THUMBNAIL: 4,
    Stage.CLIP: 5,
    Stage.QUALITY: 6,
    Stage.FACES: 7,
    Stage.RECOGNIZE: 7,
    # The map's batch jobs, ahead of CLIP, so the map grows during a backfill.
    Stage.LAYOUT: 4,
    Stage.ATLASES: 4,
    Stage.DUPLICATES: 8,  # batch
    Stage.FACE_CLUSTERS: 8,  # batch, after the faces it groups
    Stage.PURGE: 8,  # batch, daily
    Stage.LLM_TAG: 9,
    Stage.NOOP: 10,
}
"""Lower runs first: metadata writes > walk > reading metadata > scan > thumbnails,
layout and atlases > CLIP > quality > faces > duplicate grouping, face clustering and
the purge > LLM tagging, so the map and search become usable first, and the map grows while CLIP
works through a backfill. Reading metadata comes before the scans still to do, so an
item's capture date is read soon after its scan rather than after the last scan. A
layout fit is queued only when one is due (`photo_triage.worker.layout_schedule`),
so it costs CLIP little time.

Each job stores its priority when it's queued; a change here needs a migration that
re-prioritises the open jobs, as `0023` does."""

BATCH_STAGES = frozenset(
    {
        Stage.WALK,
        Stage.LAYOUT,
        Stage.DUPLICATES,
        Stage.FACE_CLUSTERS,
        Stage.RECOGNIZE,
        Stage.PURGE,
        Stage.ATLASES,
        Stage.NOOP,
    }
)
"""Stages whose jobs cover the whole library rather than one item."""

LAST_ERROR_MAX_CHARS = 4096

INTERRUPTED_ERROR = (
    "Interrupted: the worker stopped while running this job "
    "(killed, crashed, or ran out of memory)."
)


class JobStateError(Exception):
    """The job isn't in a state that allows the requested transition."""


@dataclass(frozen=True)
class RetryPolicy:
    """A failed job waits `first_backoff`, doubling after each further failure up to
    `max_backoff`. It's parked once it has failed `max_attempts` times."""

    max_attempts: int = 5
    first_backoff: dt.timedelta = dt.timedelta(minutes=1)
    max_backoff: dt.timedelta = dt.timedelta(hours=1)

    def backoff(self, attempts: int) -> dt.timedelta:
        """The wait after the `attempts`-th failure."""
        wait = self.first_backoff
        for _ in range(attempts - 1):
            if wait >= self.max_backoff:
                break  # doubling without limit would overflow timedelta
            wait *= 2
        return min(wait, self.max_backoff)


def describe_error(exc: BaseException) -> str:
    """The exception and its traceback, for `last_error`.

    Long tracebacks keep their end, where the exception and the innermost frames are.
    """
    text = "".join(traceback.format_exception(exc)).rstrip()
    if len(text) <= LAST_ERROR_MAX_CHARS:
        return text
    return "…" + text[-(LAST_ERROR_MAX_CHARS - 1) :]


def _same_item(item_id: int | None) -> sa.ColumnElement[bool]:
    """Jobs for `item_id`, or batch jobs when it's None."""
    return Job.item_id.is_(None) if item_id is None else Job.item_id == item_id


class JobQueue:
    def __init__(self, clock: Clock = utc_now, retry_policy: RetryPolicy | None = None) -> None:
        self._clock = clock
        self._policy = retry_policy or RetryPolicy()

    def enqueue(
        self,
        session: Session,
        stage: Stage,
        item_id: int | None = None,
        *,
        actor: str | None = None,
    ) -> int:
        """Queue `stage` for an item, or as a batch job when `item_id` is None.
        `actor` is who asked for it, when a person did.

        If the same stage is already open (pending, or waiting to retry) for that
        item, nothing is added, and its actor stays as it was. Returns the id of the
        open job either way. `noop` jobs are never merged, so queueing N of them for a
        test load gives N jobs.
        """
        if stage != Stage.NOOP:
            existing = self._open_job_id(session, stage, item_id)
            if existing is not None:
                return existing
        inserted = session.scalar(
            insert(Job)
            .values(
                item_id=item_id,
                stage=stage,
                priority=PRIORITY[stage],
                status=JobStatus.PENDING,
                attempts=0,
                actor=actor,
                enqueued_at=self._clock(),
            )
            .on_conflict_do_nothing()
            .returning(Job.id)
        )
        if inserted is not None:
            return inserted
        # Another connection queued it between our check and the insert.
        existing = self._open_job_id(session, stage, item_id)
        assert existing is not None
        return existing

    def claim(
        self,
        session: Session,
        stages: Collection[str] | None = None,
        *,
        machine_id: int | None = None,
        lease: dt.timedelta | None = None,
    ) -> Job | None:
        """Mark the next runnable job as running and return it, or None if there's
        nothing to do. Highest priority first, then oldest first. With `stages`, only
        jobs for those stages are considered. With `machine_id` and `lease`, another
        machine holds it (#277) until the lease runs out (`release_expired`).

        Commit before running the job, and again after `complete` or `fail`. Until
        then this transaction holds SQLite's only write lock, and every other writer
        (the API, the scanner enqueueing) fails after `BUSY_TIMEOUT_MS`.
        """
        now = self._clock()
        claimable = self.claimable(now)
        if stages is not None:
            claimable = claimable.where(Job.stage.in_(stages))
        next_job = claimable.limit(1).scalar_subquery()
        return session.scalars(
            sa.update(Job)
            .where(Job.id == next_job)
            .values(
                status=JobStatus.RUNNING,
                started_at=now,
                finished_at=None,
                retry_at=None,
                machine_id=machine_id,
                lease_expires_at=None if lease is None else now + lease,
            )
            .returning(Job),
            execution_options={"synchronize_session": False},
        ).one_or_none()

    @staticmethod
    def claimable(now: dt.datetime) -> sa.Select[int]:
        """Ids of the jobs that may run at `now`, in the order they should.

        The status condition is literal SQL so SQLite serves this from
        `ix_jobs_open_by_priority`.
        """
        return (
            sa.select(Job.id)
            .where(sa.text(JOB_IS_OPEN), sa.or_(Job.retry_at.is_(None), Job.retry_at <= now))
            .order_by(Job.priority, Job.enqueued_at, Job.id)
        )

    def release_expired(self, session: Session) -> int:
        """Put every job whose lease has run out back in its place in the queue, with
        no attempt counted: the machine that held it went away. Returns how many."""
        now = self._clock()
        result = session.execute(
            sa.update(Job)
            .where(
                Job.lease_expires_at <= now,
                Job.status == JobStatus.RUNNING,
            )
            .values(
                status=JobStatus.PENDING, started_at=None, machine_id=None, lease_expires_at=None
            ),
            execution_options={"synchronize_session": False},
        )
        return int(getattr(result, "rowcount", 0) or 0)

    def release(self, session: Session, job_id: int) -> None:
        """Put a running job back in its place in the queue, as if it hadn't been
        claimed: no attempt counted, no backoff, nothing in `job_stats`. For a job that
        couldn't run because something it needs isn't answering
        (`photo_triage.worker.waits`)."""
        session.execute(
            sa.update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.RUNNING)
            .values(status=JobStatus.PENDING, started_at=None),
            execution_options={"synchronize_session": False},
        )

    def recover(self, session: Session, versions: Mapping[str, str] | None = None) -> list[Job]:
        """Deal with jobs left running by a worker that stopped mid-run, and return
        them in their new state.

        Each interrupted run counts as a failed attempt, so a job that kills the
        worker every time (running it out of memory, say) is parked after
        `max_attempts` rather than retried forever. Until then the job goes back to
        pending in its old place, with no backoff, so a restart costs no time. How
        long it ran is unknown, so its `job_stats` row gets an error and no busy time.

        Call it only at worker startup: there's a single worker, so at that point
        nothing is really running. `versions` gives each item stage's version, which
        a parked job records as the version it failed at.
        """
        jobs = session.scalars(
            # Not the jobs another machine holds: their lease says when they come back.
            sa.select(Job)
            .where(Job.status == JobStatus.RUNNING, Job.lease_expires_at.is_(None))
            .order_by(Job.id),
            execution_options={"populate_existing": True},  # claim() bypasses the session
        ).all()
        now = self._clock()
        for job in jobs:
            job.attempts += 1
            job.last_error = INTERRUPTED_ERROR
            self._record_stats(session, job.stage, now, processed=0, errors=1, duration_s=0.0)
            if job.attempts >= self._policy.max_attempts:
                job.status = JobStatus.PARKED
                job.finished_at = now
                job.stage_version = (versions or {}).get(job.stage)
                self._delete_others(session, job, JobStatus.PARKED)
            else:
                job.status = JobStatus.PENDING
                job.started_at = None
        session.flush()
        return list(jobs)

    def complete(
        self,
        session: Session,
        job_id: int,
        duration_s: float,
        *,
        version: str | None = None,
        output_changed: bool = True,
    ) -> None:
        """Mark a running job done at the stage's `version`, and delete older done
        and parked jobs for the same stage and item (or batch stage). `duration_s` is
        how long the run took.

        Its `output_changed_at` is now, unless `output_changed` is False and an older
        done job holds one: then that time carries over, so a run that reproduced the
        same output doesn't make later stages run again.

        Counting done jobs then counts items finished, not runs, and the table can't
        grow past one done row per stage per item. `job_stats` keeps the history. A
        parked job is dropped since the stage has now succeeded. Noop jobs are kept:
        each stands for a unit of work of its own, so the Activity page counts them
        as they finish.
        """
        job = self._get(session, job_id, JobStatus.RUNNING)
        now = self._clock()
        job.status = JobStatus.DONE
        job.finished_at = now
        job.lease_expires_at = None
        job.stage_version = version
        job.output_changed_at = now
        self._record_stats(session, job.stage, now, processed=1, errors=0, duration_s=duration_s)
        if job.stage == Stage.NOOP:
            session.flush()
            return
        if not output_changed:
            previous = session.scalar(
                sa.select(Job.output_changed_at).where(
                    Job.status == JobStatus.DONE,
                    Job.stage == job.stage,
                    _same_item(job.item_id),
                    Job.id != job.id,
                )
            )
            if previous is not None:
                job.output_changed_at = previous
        self._delete_others(session, job, JobStatus.DONE, JobStatus.PARKED)
        session.flush()

    def fail(
        self,
        session: Session,
        job_id: int,
        exc: BaseException,
        duration_s: float,
        *,
        version: str | None = None,
    ) -> JobStatus:
        """Record a failed run at the stage's `version` that took `duration_s`.
        Returns `ERROR` if the job will be retried after its backoff, or `PARKED` if it
        has used up its attempts. A parked job replaces any older one for the same
        stage and item."""
        job = self._get(session, job_id, JobStatus.RUNNING)
        job.lease_expires_at = None
        now = self._clock()
        job.attempts += 1
        job.last_error = describe_error(exc)
        job.finished_at = now
        job.stage_version = version
        self._record_stats(session, job.stage, now, processed=0, errors=1, duration_s=duration_s)
        if job.attempts >= self._policy.max_attempts:
            job.status = JobStatus.PARKED
            self._delete_others(session, job, JobStatus.PARKED)
        else:
            job.status = JobStatus.ERROR
            job.retry_at = now + self._policy.backoff(job.attempts)
        session.flush()
        return job.status

    def retry(self, session: Session, job_id: int) -> int:
        """Put a parked job back in the queue, behind the open jobs of its priority,
        with a fresh set of attempts.

        `last_error` is kept until the job next fails. If the same stage has been
        queued again for the item meanwhile, the parked job is dropped in favour of
        that one. Returns the id of the job that's now open.
        """
        job = self._get(session, job_id, JobStatus.PARKED)
        stage = Stage(job.stage)
        if (existing := self._open_job_id(session, stage, job.item_id)) is not None:
            session.delete(job)
            session.flush()
            return existing
        job.status = JobStatus.PENDING
        job.attempts = 0
        job.retry_at = None
        job.enqueued_at = self._clock()
        job.started_at = None
        job.finished_at = None
        session.flush()
        return job.id

    @property
    def max_attempts(self) -> int:
        return self._policy.max_attempts

    @staticmethod
    def _record_stats(
        session: Session,
        stage: str,
        finished_at: dt.datetime,
        *,
        processed: int,
        errors: int,
        duration_s: float,
    ) -> None:
        """Add a run to the `job_stats` row for its stage and the hour it finished."""
        hour_start_at = finished_at.astimezone(dt.UTC).replace(minute=0, second=0, microsecond=0)
        row = insert(JobStats).values(
            hour_start_at=hour_start_at,
            stage=stage,
            processed=processed,
            errors=errors,
            busy_seconds=duration_s,
        )
        session.execute(
            row.on_conflict_do_update(
                index_elements=[JobStats.hour_start_at, JobStats.stage],
                set_={
                    JobStats.processed: JobStats.processed + row.excluded.processed,
                    JobStats.errors: JobStats.errors + row.excluded.errors,
                    JobStats.busy_seconds: JobStats.busy_seconds + row.excluded.busy_seconds,
                },
            )
        )

    @staticmethod
    def _delete_others(session: Session, job: Job, *statuses: JobStatus) -> None:
        """Delete the other jobs in `statuses` for `job`'s stage and item. Noop jobs
        are each their own unit of work, so they're never merged."""
        if job.stage == Stage.NOOP:
            return
        session.execute(
            sa.delete(Job).where(
                Job.status.in_(statuses),
                Job.stage == job.stage,
                _same_item(job.item_id),
                Job.id != job.id,
            )
        )

    @staticmethod
    def _open_job_id(session: Session, stage: Stage, item_id: int | None) -> int | None:
        return session.scalar(
            sa.select(Job.id).where(
                sa.text(JOB_IS_OPEN),
                Job.stage == stage,
                _same_item(item_id),
            )
        )

    @staticmethod
    def _get(session: Session, job_id: int, expected: JobStatus) -> Job:
        job = session.get(Job, job_id, populate_existing=True)
        if job is None:
            raise JobStateError(f"job {job_id} doesn't exist")
        if job.status != expected:
            raise JobStateError(f"job {job_id} is {job.status}, not {expected}")
        return job
