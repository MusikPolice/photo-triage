"""The `recognize` batch job: giving unassigned faces the people they look like (plan
§6.9 step 4).

Each face with an embedding and no person, not marked "not a face", is compared
with every face a person labelled: named on a card, confirmed, named by hand, or
named in its file (`assigned_by` anything but `recognition`), ignored people
included, so a stranger someone ignored stays hidden. Faces recognition labelled
itself don't vote, so a wrong guess can't lead to more of them. Its `NEIGHBOURS`
nearest labelled faces, by cosine similarity, vote by person, each with its
similarity, and the person with the most wins. How alike the face is to them is
its similarity to the nearest of their faces.

- At or above `FACE_MATCH_THRESHOLD` it's given the person, with `assigned_by =
  recognition` and no actor, and its file gets a write of its people
  (`photo_triage.pipeline.people_writes`).
- In the band down to `FACE_MATCH_BORDERLINE`, it keeps no person but records the
  person as its candidate, for the confirmation queue.
- Below, it has neither.

A face answered no for a person in the confirmation queue is never given that
person, nor marked with them again, even when the No comes while a run is under
way. A person with "Don't recognise" on (`recognition_off_at`) is left out: their
faces don't vote, so no face is given them or marked with them, and their old
candidates are cleared. Candidates are
worked out again on every run. Faces with a person, however they got it (by hand,
from a file, by recognition before), are never changed. Similarities
are computed a block of faces at a time, so memory stays at `BLOCK_ROWS` by the
labelled faces.

The results are written in batches, each its own short transaction
(`WRITE_BATCH_ITEMS`, `WRITE_BATCH_FACES`), so the API and the worker's heartbeat
never wait long for the database's one write lock (#257). Each batch leaves alone a
face someone gave a person, or marked "not a face", since the faces were read. A
run stopped between batches has written some faces; the next run finds the rest,
since it looks only at faces with no person.
"""

import datetime as dt
import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import cast

import numpy as np
import sqlalchemy as sa
from numpy.typing import NDArray
from sqlalchemy.orm import Session, sessionmaker

from photo_triage.db.models import (
    ConfirmAnswer,
    Face,
    FaceAssignment,
    FaceConfirmation,
    Person,
)
from photo_triage.pipeline.embed import from_blob
from photo_triage.pipeline.people_writes import queue_people_writes
from photo_triage.worker.queue import JobQueue

logger = logging.getLogger(__name__)

NEIGHBOURS = 5
"""Labelled faces each face's vote is taken among."""
BLOCK_ROWS = 256
"""Unassigned faces compared at once: 20 MB against 20,000 labelled faces."""

WRITE_BATCH_ITEMS = 200
"""Items whose faces one transaction gives people. Queuing each item's file write
takes about 2 ms on the real library, so a batch holds the write lock for about
0.5 s, well inside the 5 s another connection waits (`BUSY_TIMEOUT_MS`). In one
transaction, 11,529 items held it for 22 s and answers on the People page failed."""

WRITE_BATCH_FACES = 2000
"""Faces whose candidate one transaction changes: a single-row update each."""


@dataclass(frozen=True)
class Match:
    person_id: int
    similarity: float
    """To the nearest of the person's faces among the face's neighbours."""


@dataclass(frozen=True)
class Recognition:
    faces: int
    """Unassigned faces looked at."""
    assigned: int
    candidates: int
    changed: bool


def best_matches(
    faces: NDArray[np.float32],
    labelled: NDArray[np.float32],
    people: NDArray[np.int64],
    neighbours: int = NEIGHBOURS,
) -> list[Match | None]:
    """The person each of the unit `faces` looks most like among the unit `labelled`
    faces, whose people are `people`: the most votes among its `neighbours` nearest,
    each vote its similarity; ties to the nearer person, then the lower id. None
    with no labelled faces."""
    if len(labelled) == 0:
        return [None] * len(faces)
    k = min(neighbours, len(labelled))
    found: list[Match | None] = []
    for start in range(0, len(faces), BLOCK_ROWS):
        sims = faces[start : start + BLOCK_ROWS] @ labelled.T
        nearest = np.argpartition(-sims, k - 1, axis=1)[:, :k]
        for row, columns in enumerate(nearest):
            votes: dict[int, float] = defaultdict(float)
            best: dict[int, float] = defaultdict(lambda: -1.0)
            for column in columns.tolist():
                person = int(people[column])
                sim = float(sims[row, column])
                votes[person] += sim
                best[person] = max(best[person], sim)
            winner = min(votes, key=lambda p: (-votes[p], -best[p], p))
            found.append(Match(winner, best[winner]))
    return found


def recognize(
    sessions: sessionmaker[Session],
    queue: JobQueue,
    threshold: float,
    borderline: float,
    now: dt.datetime,
) -> Recognition:
    """Assign the unassigned faces like enough to someone, and mark the borderline
    ones' candidates. Returns what it did."""
    with sessions() as session:
        off = sa.select(Person.id).where(Person.recognition_off_at.is_not(None))
        labelled_rows = session.execute(
            sa.select(Face.person_id, Face.embedding).where(
                Face.person_id.is_not(None),
                Face.person_id.not_in(off),
                Face.embedding.is_not(None),
                Face.rejected_at.is_(None),
                sa.or_(
                    Face.assigned_by.is_(None),
                    Face.assigned_by != FaceAssignment.RECOGNITION,
                ),
            )
        ).all()
        unassigned_rows = session.execute(
            sa.select(
                Face.id,
                Face.item_id,
                Face.embedding,
                Face.candidate_person_id,
                Face.candidate_similarity,
            )
            .where(
                Face.person_id.is_(None),
                Face.embedding.is_not(None),
                Face.rejected_at.is_(None),
            )
            .order_by(Face.id)
        ).all()
        no_answers = sa.select(FaceConfirmation.face_id, FaceConfirmation.person_id).where(
            FaceConfirmation.answer == ConfirmAnswer.NO,
            FaceConfirmation.undone_at.is_(None),
        )
        declined = {(face_id, person_id) for face_id, person_id in session.execute(no_answers)}
    if not unassigned_rows:
        return Recognition(0, 0, 0, False)
    labelled = _stack([row.embedding for row in labelled_rows])
    people = np.array([row.person_id for row in labelled_rows], np.int64)
    faces = _stack([row.embedding for row in unassigned_rows])
    matches = best_matches(faces, labelled, people)

    assign: dict[int, int] = {}
    item_of = {row.id: row.item_id for row in unassigned_rows}
    candidates: dict[int, tuple[int | None, float | None]] = {}
    for row, found in zip(unassigned_rows, matches, strict=True):
        match = None if found is not None and (row.id, found.person_id) in declined else found
        if match is not None and match.similarity >= threshold:
            assign[row.id] = match.person_id
            continue
        wanted: tuple[int | None, float | None] = (None, None)
        if match is not None and match.similarity >= borderline:
            wanted = (match.person_id, round(match.similarity, 6))
        if (row.candidate_person_id, row.candidate_similarity) != wanted:
            candidates[row.id] = wanted

    by_item: dict[int, list[int]] = defaultdict(list)
    for face_id in assign:
        by_item[item_of[face_id]].append(face_id)
    items = list(by_item)
    assigned = 0
    for start in range(0, len(items), WRITE_BATCH_ITEMS):
        batch = items[start : start + WRITE_BATCH_ITEMS]
        faces_in = [face_id for item_id in batch for face_id in by_item[item_id]]
        with sessions.begin() as session:
            given = _assign(session, {face_id: assign[face_id] for face_id in faces_in})
            assigned += len(given)
            queue_people_writes(
                session, queue, sorted({item_of[f] for f in given}), actor=None, now=now
            )
    changes = list(candidates.items())
    for start in range(0, len(changes), WRITE_BATCH_FACES):
        with sessions.begin() as session:
            _mark(session, changes[start : start + WRITE_BATCH_FACES])
    with sessions() as session:
        marked = session.scalar(
            sa.select(sa.func.count())
            .select_from(Face)
            .where(Face.candidate_person_id.is_not(None), Face.person_id.is_(None))
        )
    result = Recognition(
        faces=len(unassigned_rows),
        assigned=assigned,
        candidates=marked or 0,
        changed=bool(assign or candidates),
    )
    logger.info(
        "Recognized %d of %d unassigned faces; %d await confirmation",
        result.assigned,
        result.faces,
        result.candidates,
    )
    return result


_FACES = cast(sa.Table, Face.__table__)
"""The table itself: an update by `bindparam` with extra conditions is Core's."""

_STILL_UNLABELLED = (
    _FACES.c.id == sa.bindparam("face_id"),
    _FACES.c.person_id.is_(None),
    _FACES.c.rejected_at.is_(None),
)
"""A face still with no person and not marked "not a face", as when it was read."""


def _not_declined(person: str) -> sa.ColumnElement[bool]:
    """No standing No for the face and the person bound as `person`, however recently
    it was answered: the No answers read at the start may be out of date (#261)."""
    return ~sa.exists().where(
        FaceConfirmation.face_id == _FACES.c.id,
        FaceConfirmation.person_id == sa.bindparam(person),
        FaceConfirmation.answer == ConfirmAnswer.NO,
        FaceConfirmation.undone_at.is_(None),
    )


def _assign(session: Session, assign: dict[int, int]) -> list[int]:
    """Give the faces their people, leaving out any labelled since they were read.
    Returns the faces given one."""
    if not assign:
        return []
    session.execute(
        sa.update(_FACES)
        .where(*_STILL_UNLABELLED, _not_declined("person"))
        .values(
            person_id=sa.bindparam("person"),
            assigned_by=FaceAssignment.RECOGNITION,
            actor=None,
            candidate_person_id=None,
            candidate_similarity=None,
        ),
        [{"face_id": face_id, "person": person_id} for face_id, person_id in assign.items()],
    )
    return list(
        session.scalars(
            sa.select(Face.id).where(
                Face.id.in_(list(assign)),
                Face.assigned_by == FaceAssignment.RECOGNITION,
                Face.actor.is_(None),
            )
        )
    )


def _mark(session: Session, changes: list[tuple[int, tuple[int | None, float | None]]]) -> None:
    """Set the faces' candidates, leaving out any labelled since they were read."""
    if not changes:
        return
    session.execute(
        sa.update(_FACES)
        .where(*_STILL_UNLABELLED, _not_declined("candidate"))
        .values(
            candidate_person_id=sa.bindparam("candidate"),
            candidate_similarity=sa.bindparam("similarity"),
        ),
        [
            {"face_id": face_id, "candidate": person, "similarity": similarity}
            for face_id, (person, similarity) in changes
        ],
    )


def _stack(blobs: list[bytes | None]) -> NDArray[np.float32]:
    vectors = [from_blob(b) for b in blobs if b is not None]
    return np.stack(vectors).astype(np.float32) if vectors else np.empty((0, 512), np.float32)
