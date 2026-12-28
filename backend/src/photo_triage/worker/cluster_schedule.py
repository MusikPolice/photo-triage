"""When the worker queues the `face_clusters` batch job (plan §6.9 step 2, §6.11).

Clustering is due once the `faces` stage has nothing left to do, and an item's faces
have changed since the last clustering, or there's been none. The worker checks
after each `faces` job and each reconcile, so a library whose faces were found
before clustering existed is clustered at the next start.

A `faces` job still queued or running holds clustering back, so a backfill is
clustered once at its end rather than after every item. One parked after failing
doesn't. So does a `recognize` job, which runs first, so the faces clustered are
those recognition left unassigned; one that changed assignments makes clustering
due again (`photo_triage.worker.recognize_schedule`).

It's due as well once the clustering's `VERSION` changes, so a library is clustered
again by new rules without waiting for its faces to change.
"""

import sqlalchemy as sa
from sqlalchemy.orm import Session

from photo_triage.db.models import JOB_IS_OPEN, Job, JobStatus
from photo_triage.worker.queue import JobQueue, Stage

VERSION = "2+leaf, cohesion"
"""The clustering's rules (`photo_triage.pipeline.face_clusters`), recorded on its
jobs: "leaf" selection and the cohesion guard (#239). Here, not there, so checking
it doesn't import scikit-learn."""


def due(session: Session) -> bool:
    """Whether no `faces` or `recognize` job is open, and one changed its output
    since the last clustering, or there's been no clustering since one did, or the
    last was by another `VERSION`."""
    waiting_on = session.scalar(
        sa.select(
            sa.exists().where(Job.stage.in_([Stage.FACES, Stage.RECOGNIZE]), sa.text(JOB_IS_OPEN))
        )
    )
    if waiting_on:
        return False
    changed_at = session.scalar(
        sa.select(sa.func.max(Job.output_changed_at)).where(
            Job.stage.in_([Stage.FACES, Stage.RECOGNIZE]), Job.status == JobStatus.DONE
        )
    )
    clustered_at = session.scalar(
        sa.select(sa.func.max(Job.finished_at)).where(
            Job.stage == Stage.FACE_CLUSTERS, Job.status == JobStatus.DONE
        )
    )
    if changed_at is None:
        return False
    if clustered_at is None or clustered_at < changed_at:
        return True
    last_version = session.scalar(
        sa.select(Job.stage_version)
        .where(Job.stage == Stage.FACE_CLUSTERS, Job.status == JobStatus.DONE)
        .order_by(Job.finished_at.desc())
        .limit(1)
    )
    return last_version != VERSION


def waiting(session: Session) -> bool:
    """Whether a clustering is queued already, or has failed too often and is parked."""
    return bool(
        session.scalar(
            sa.select(
                sa.exists().where(
                    Job.stage == Stage.FACE_CLUSTERS,
                    sa.or_(sa.text(JOB_IS_OPEN), Job.status == JobStatus.PARKED),
                )
            )
        )
    )


def queue_if_due(session: Session, queue: JobQueue) -> bool:
    """Queue a clustering if one is due and none is waiting. Returns whether it did."""
    if waiting(session) or not due(session):
        return False
    queue.enqueue(session, Stage.FACE_CLUSTERS)
    return True
