"""When the worker queues the `recognize` batch job (plan §6.9 step 4, §6.11).

Recognition is due once the `faces` stage has nothing left to do and an item's
faces have changed since the last recognition, or there's been none: the same rule
as clustering's (`photo_triage.worker.cluster_schedule`), which waits for it, so
the faces recognition leaves unassigned are the ones clustered. The worker checks
after each `faces` job and each reconcile.

A change to the labels, naming, merging, renaming or un-naming people, queues it
straight away (`queue_now`), since it can give other faces a person.
"""

import sqlalchemy as sa
from sqlalchemy.orm import Session

from photo_triage.db.models import JOB_IS_OPEN, Job, JobStatus
from photo_triage.worker.queue import JobQueue, Stage


def _open(session: Session, stage: Stage) -> bool:
    return bool(
        session.scalar(sa.select(sa.exists().where(Job.stage == stage, sa.text(JOB_IS_OPEN))))
    )


def due(session: Session) -> bool:
    """Whether no `faces` job is open and one changed its output since the last
    recognition, or there's been no recognition since one did."""
    if _open(session, Stage.FACES):
        return False
    changed_at = session.scalar(
        sa.select(sa.func.max(Job.output_changed_at)).where(
            Job.stage == Stage.FACES, Job.status == JobStatus.DONE
        )
    )
    recognized_at = session.scalar(
        sa.select(sa.func.max(Job.finished_at)).where(
            Job.stage == Stage.RECOGNIZE, Job.status == JobStatus.DONE
        )
    )
    return changed_at is not None and (recognized_at is None or recognized_at < changed_at)


def waiting(session: Session) -> bool:
    """Whether a recognition is queued already, or has failed too often and is parked."""
    return bool(
        session.scalar(
            sa.select(
                sa.exists().where(
                    Job.stage == Stage.RECOGNIZE,
                    sa.or_(sa.text(JOB_IS_OPEN), Job.status == JobStatus.PARKED),
                )
            )
        )
    )


def queue_if_due(session: Session, queue: JobQueue) -> bool:
    """Queue a recognition if one is due and none is waiting. Returns whether it did."""
    if waiting(session) or not due(session):
        return False
    queue.enqueue(session, Stage.RECOGNIZE)
    return True


def queue_now(session: Session, queue: JobQueue) -> bool:
    """Queue a recognition, the labels having changed, unless one is queued already.
    Returns whether it did. The caller commits."""
    if _open(session, Stage.RECOGNIZE):
        return False
    queue.enqueue(session, Stage.RECOGNIZE)
    return True
