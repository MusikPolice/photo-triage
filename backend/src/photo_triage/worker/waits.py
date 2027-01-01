"""Stages waiting for something they need, such as Ollama for `llm_tag` (plan §6.11).

A runner raises `StageUnavailableError` when what it needs isn't answering. The
worker then puts the job back where it was in the queue, without counting an attempt,
and stops claiming that stage's jobs for a while (`wait`), so a stopped Ollama doesn't
park the whole library's tagging. Each wait is as long as the stage has been waiting
so far, at least `FIRST_WAIT` and at most `MAX_WAIT`, so a short outage is noticed
soon and a long one is tried only every few minutes. It ends when a job of the stage
next succeeds (`clear`). The other stages run as usual meanwhile.

The waits are in `stage_waits`, so the Activity page can say why a stage isn't
running (`waiting`).
"""

import datetime as dt

import sqlalchemy as sa
from sqlalchemy.orm import Session

from photo_triage.db.models import StageWait

FIRST_WAIT = dt.timedelta(minutes=1)
MAX_WAIT = dt.timedelta(minutes=15)


class StageUnavailableError(Exception):
    """Something the stage needs isn't answering. The message says what, for the
    Activity page."""


def wait(session: Session, stage: str, reason: str, now: dt.datetime) -> StageWait:
    """Stop claiming `stage`'s jobs for a while, for `reason`: as long as it has been
    waiting since the first call before `clear`, within `FIRST_WAIT` and `MAX_WAIT`."""
    row = session.get(StageWait, stage)
    if row is None:
        row = StageWait(stage=stage, reason=reason, since_at=now, until_at=now + FIRST_WAIT)
        session.add(row)
    else:
        row.reason = reason
        row.until_at = now + min(max(now - row.since_at, FIRST_WAIT), MAX_WAIT)
    session.flush()
    return row


def clear(session: Session, stage: str) -> bool:
    """End `stage`'s wait. Returns whether it was waiting."""
    result = session.execute(sa.delete(StageWait).where(StageWait.stage == stage))
    return bool(getattr(result, "rowcount", 0))


def waiting(session: Session, now: dt.datetime) -> dict[str, StageWait]:
    """The stages waiting at `now`, by name."""
    rows = session.scalars(sa.select(StageWait).where(StageWait.until_at > now)).all()
    return {row.stage: row for row in rows}
