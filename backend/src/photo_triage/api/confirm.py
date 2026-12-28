"""The confirmation queue (plan §6.9 step 4): one borderline face at a time, asked as
"Is this NAME?", leased to the reviewer looking at it (plan §10).

The queue is the faces recognition marked with a candidate person
(`photo_triage.pipeline.recognize`), still with no person and not "not a face",
the most alike first, less those answered no for that person. A face is held for
`LEASE` by a reviewer token the page makes, as in the duplicate and quality
reviews, and let go when the page is left.

- **Yes** gives the face the person, `assigned_by = manual` with the actor, writes
  the file's people, and queues recognition, since the labels changed.
- **No** records the answer, so the face isn't asked about or given that person
  again, and clears its candidate. **"No, it's…"** (#233) is a no with a `name`: the
  face is also given that person, existing (ignoring case) or new, as naming a card
  does, `assigned_by = manual` with the actor; its file's people are written and
  recognition is queued.
- **Undo** takes the face's last answer back: a yes takes the person off again, and
  so does a "No, it's…" the person it named (deleted if they're left with no
  faces); the candidate comes back, so the face is in the queue again.
"""

import datetime as dt
import logging
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from photo_triage.api.deps import Actor, AppClock, DbSession
from photo_triage.api.duplicates import LEASE, Reviewer
from photo_triage.api.faces import Name, PersonRef, person_named
from photo_triage.db.models import (
    ConfirmAnswer,
    Face,
    FaceAssignment,
    FaceConfirmation,
    FaceLease,
    Person,
)
from photo_triage.pipeline.people_writes import queue_people_writes
from photo_triage.worker import recognize_schedule
from photo_triage.worker.queue import JobQueue

logger = logging.getLogger(__name__)

router = APIRouter()

PERSON_FACES = 6
"""Of the person's faces shown beside the face asked about."""


class ConfirmItem(BaseModel):
    face_id: int
    person: PersonRef
    similarity: float
    """How alike the face is to the person's nearest faces: cosine, 0 to 1."""
    person_face_ids: list[int]
    """Some of the person's labelled faces, best detected first."""


class ConfirmNext(BaseModel):
    item: ConfirmItem | None
    """None when nothing is left that nobody else holds."""
    lease_expires_at: dt.datetime | None
    remaining: int
    """Faces waiting, this one included."""


class ConfirmAnswerRequest(BaseModel):
    reviewer: Reviewer
    answer: ConfirmAnswer
    name: Name | None = None
    """With a no, who the face is instead ("No, it's…")."""


class ConfirmAnswered(BaseModel):
    confirmation_id: int
    named: PersonRef | None = None
    """Who "No, it's…" gave the face to."""


class ConfirmUndone(BaseModel):
    face_id: int


class ConfirmRelease(BaseModel):
    reviewer: Reviewer


def _waiting() -> sa.Select[tuple[int, int, float]]:
    """The queue: each face's id, candidate and similarity, the most alike first."""
    declined = (
        sa.select(FaceConfirmation.id)
        .where(
            FaceConfirmation.face_id == Face.id,
            FaceConfirmation.person_id == Face.candidate_person_id,
            FaceConfirmation.answer == ConfirmAnswer.NO,
            FaceConfirmation.undone_at.is_(None),
        )
        .exists()
    )
    return (
        sa.select(Face.id, Face.candidate_person_id, Face.candidate_similarity)
        .where(
            Face.candidate_similarity.is_not(None),
            Face.candidate_person_id.is_not(None),
            Face.person_id.is_(None),
            Face.rejected_at.is_(None),
            ~declined,
        )
        # The most alike first. Equal ones come in the index's order, which holds.
        .order_by(Face.candidate_similarity.desc())
    )  # pyright: ignore[reportReturnType]


class ConfirmCount(BaseModel):
    count: int


@router.get("/faces/confirm/count")
def count(session: DbSession) -> ConfirmCount:
    """How many faces are waiting to be confirmed, for the People page's link."""
    waiting = _waiting().order_by(None).subquery()
    return ConfirmCount(count=session.scalar(sa.select(sa.func.count()).select_from(waiting)) or 0)


@router.get("/faces/confirm/next")
def next_face(
    session: DbSession,
    reviewer: Annotated[Reviewer, Query()],
    clock: AppClock,
) -> ConfirmNext:
    """The face for this reviewer to answer, now held for them for `LEASE`: the one
    they hold already, or the most alike that nobody else holds."""
    now = clock()
    with session.begin():
        waiting = session.execute(_waiting()).all()
        leases = {
            lease.face_id: lease.reviewer
            for lease in session.scalars(sa.select(FaceLease).where(FaceLease.expires_at > now))
        }
        mine = next((row for row in waiting if leases.get(row.id) == reviewer), None)
        chosen = mine or next((row for row in waiting if row.id not in leases), None)
        if chosen is None:
            return ConfirmNext(item=None, lease_expires_at=None, remaining=len(waiting))
        expires_at = now + LEASE
        session.execute(sa.delete(FaceLease).where(FaceLease.reviewer == reviewer))
        session.merge(FaceLease(face_id=chosen.id, reviewer=reviewer, expires_at=expires_at))
        person = session.get(Person, chosen.candidate_person_id)
        assert person is not None
        theirs = list(
            session.scalars(
                sa.select(Face.id)
                .where(Face.person_id == person.id, Face.rejected_at.is_(None))
                .order_by(sa.func.coalesce(Face.det_score, 0).desc(), Face.id)
                .limit(PERSON_FACES)
            )
        )
        item = ConfirmItem(
            face_id=chosen.id,
            person=PersonRef(id=person.id, name=person.name or "someone you ignored"),
            similarity=chosen.candidate_similarity,
            person_face_ids=theirs,
        )
    return ConfirmNext(item=item, lease_expires_at=expires_at, remaining=len(waiting))


@router.post(
    "/faces/confirm/{face_id}/answer",
    responses={
        404: {"description": "That face isn't waiting to be confirmed"},
        409: {"description": "Another reviewer has it, or the name is the person asked about"},
        422: {"description": "A name with a yes"},
    },
)
def answer(
    face_id: int,
    body: ConfirmAnswerRequest,
    session: DbSession,
    actor: Actor,
    clock: AppClock,
) -> ConfirmAnswered:
    """Yes, it's the person; or no, it isn't, and maybe who it is instead."""
    if body.name is not None and body.answer != ConfirmAnswer.NO:
        raise HTTPException(422, "Only a no can say who it is instead")
    now = clock()
    with session.begin():
        face = _waiting_face(session, face_id)
        lease = session.get(FaceLease, face_id)
        if lease is not None and lease.expires_at > now and lease.reviewer != body.reviewer:
            raise HTTPException(409, "Another reviewer has this face")
        person_id = face.candidate_person_id
        assert person_id is not None
        instead = None
        if body.name is not None:
            instead = person_named(session, body.name, actor, now)
            if instead.id == person_id:
                raise HTTPException(409, "That's the person asked about: answer yes")
        confirmation = FaceConfirmation(
            face_id=face_id,
            person_id=person_id,
            answer=body.answer,
            similarity=face.candidate_similarity,
            actor=actor,
            decided_at=now,
            named_person_id=None if instead is None else instead.id,
        )
        session.add(confirmation)
        face.candidate_person_id = face.candidate_similarity = None
        given = person_id if body.answer == ConfirmAnswer.YES else None
        if instead is not None:
            given = instead.id
        if given is not None:
            face.person_id = given
            face.assigned_by = FaceAssignment.MANUAL
            face.actor = actor
        session.execute(sa.delete(FaceLease).where(FaceLease.face_id == face_id))
        session.flush()
        if given is not None:
            queue = JobQueue(clock)
            queue_people_writes(session, queue, [face.item_id], actor=actor, now=now)
            recognize_schedule.queue_now(session, queue)
        confirmation_id = confirmation.id
        named = None
        if instead is not None:
            assert instead.name is not None
            named = PersonRef(id=instead.id, name=instead.name)
    logger.info(
        "%s answered %s for face %d%s",
        actor,
        body.answer.value,
        face_id,
        "" if named is None else f": it's {named.name}",
    )
    return ConfirmAnswered(confirmation_id=confirmation_id, named=named)


@router.post(
    "/faces/confirm/answers/{confirmation_id}/undo",
    responses={
        404: {"description": "No such answer"},
        409: {"description": "Undone already, or not the face's last answer"},
    },
)
def undo(confirmation_id: int, session: DbSession, actor: Actor, clock: AppClock) -> ConfirmUndone:
    """Take back a face's last answer: it's waiting to be confirmed again."""
    now = clock()
    with session.begin():
        confirmation = session.get(FaceConfirmation, confirmation_id)
        if confirmation is None:
            raise HTTPException(404, "No such answer")
        if confirmation.undone_at is not None:
            raise HTTPException(409, "That answer is undone already")
        last = session.scalar(
            sa.select(sa.func.max(FaceConfirmation.id)).where(
                FaceConfirmation.face_id == confirmation.face_id,
                FaceConfirmation.undone_at.is_(None),
            )
        )
        if last != confirmation.id:
            raise HTTPException(409, "Only a face's last answer can be undone")
        face = session.get(Face, confirmation.face_id)
        assert face is not None
        confirmation.undone_at = now
        dropped: dict[int, set[str]] = {}
        given = (
            confirmation.person_id
            if confirmation.answer == ConfirmAnswer.YES
            else confirmation.named_person_id
        )
        if given is not None and face.person_id == given:
            person = session.get(Person, given)
            if person is not None and person.name is not None:
                dropped[face.item_id] = {person.name}
            face.person_id = face.assigned_by = face.actor = None
            session.flush()
            left = session.scalar(sa.select(Face.id).where(Face.person_id == given).limit(1))
            if confirmation.named_person_id == given and left is None and person is not None:
                # A person "No, it's…" made, by a slip of the keyboard, say.
                session.delete(person)
        face.candidate_person_id = confirmation.person_id
        face.candidate_similarity = confirmation.similarity
        session.flush()
        if dropped:
            queue_people_writes(
                session, JobQueue(clock), dropped, dropped=dropped, actor=actor, now=now
            )
        face_id = face.id
    logger.info("%s undid answer %d on face %d", actor, confirmation_id, face_id)
    return ConfirmUndone(face_id=face_id)


@router.post("/faces/confirm/{face_id}/release", status_code=204)
def release(face_id: int, body: ConfirmRelease, session: DbSession) -> None:
    """Let another reviewer have the face, if this reviewer holds it."""
    with session.begin():
        session.execute(
            sa.delete(FaceLease).where(
                FaceLease.face_id == face_id, FaceLease.reviewer == body.reviewer
            )
        )


def _waiting_face(session: Session, face_id: int) -> Face:
    face = session.get(Face, face_id)
    if (
        face is None
        or face.person_id is not None
        or face.rejected_at is not None
        or face.candidate_person_id is None
    ):
        raise HTTPException(404, "That face isn't waiting to be confirmed")
    return face
