"""Faces for labelling (plan §6.9 step 3): cluster cards, people, face crops, and the
actions on them, each recording its actor (plan §10).

- **Cards** are the clusters with no person, largest first, counting the faces in
  them still to label: no person, not marked "not a face".
- **Naming** a cluster gives it and its faces the person, new or existing, with
  `assigned_by = cluster`.
- **Merging** moves the faces of several cards into the largest, and **splitting**
  moves selected faces into a new cluster. Either marks the cluster made with the
  actor, so clustering leaves it as it was shaped. The card faces were split from
  isn't marked: it goes back to clustering (#239).
- **"Not a face"** hides faces for good: the `faces` stage keeps them so it doesn't
  find them again, and clustering and recognition skip them.
- **"Ignore this person"** gives a cluster's faces to a new ignored person, with no
  name: hidden from labelling, and matched to by recognition like anyone else, so
  the stranger's new faces stay hidden. Ignored people aren't listed or written to
  files.
- **Crops** are cut from the original and cached (`photo_triage.pipeline.face_crops`).
- **A person's items** (`GET /api/people/items`) are what the map's person chips
  light: the active items with a face of each person asked for (plan §6.4
  "Filters"). Search finds people's names in its query with `people_in_query`
  (plan §6.5 step 1).

- **A person** (`GET /api/people/{id}`, `…/faces`) is their faces, for the People
  page's person view (#219). **Renaming** them to a name someone else has merges
  them into that person. **Un-naming** a person, or selected faces of theirs, puts
  the faces back as one card, shaped (with the actor) so clustering keeps them
  together; a person left with no faces is deleted.

Naming a card, renaming, un-naming, and marking a named face "not a face" queue a
write of each changed file's people, face regions and keywords
(`photo_triage.pipeline.people_writes`), dropping a name that left it. Changes to
who is labelled (naming or ignoring a card, a merge, an un-naming, rejecting a named
face) queue recognition too (`photo_triage.worker.recognize_schedule.queue_now`).
"""

import datetime as dt
import logging
import re
import unicodedata
from collections.abc import Iterator
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import numpy as np
import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from numpy.typing import NDArray
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session
from starlette.responses import FileResponse, Response

from photo_triage.api.deps import Actor, AppClock, DbSession, get_settings
from photo_triage.db.models import (
    ConfirmAnswer,
    Face,
    FaceAssignment,
    FaceCluster,
    FaceConfirmation,
    Item,
    ItemFrame,
    ItemStatus,
    MediaType,
    Person,
)
from photo_triage.pipeline import face_crops
from photo_triage.pipeline.background_faces import BACKGROUND_STEPS
from photo_triage.pipeline.embed import from_blob
from photo_triage.pipeline.face_clusters import COHESION, cohesion
from photo_triage.pipeline.frames import frame_path
from photo_triage.pipeline.people_writes import queue_people_writes
from photo_triage.pipeline.regions import Box
from photo_triage.pipeline.thumbnails import Thumbnail, thumbnail_path
from photo_triage.settings import Settings
from photo_triage.worker import recognize_schedule
from photo_triage.worker.queue import JobQueue

logger = logging.getLogger(__name__)

router = APIRouter()

CACHE_CONTROL = "private, no-cache"
"""Kept by the browser, but checked with the server before each use."""
CARD_FACES = 12
"""Face ids on each card by default."""

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]

_TO_LABEL = (Face.person_id.is_(None), Face.rejected_at.is_(None))
"""A face still to label: no person, and not marked "not a face"."""


class ClusterCard(BaseModel):
    id: int
    size: int
    """Faces in it still to label."""
    face_ids: list[int]
    """The first of them, best detected first."""


class ClusterPage(BaseModel):
    clusters: list[ClusterCard]
    total: int
    """Cards there are in all, those listed by `background` counted."""
    hidden: int = 0
    """Cards of background faces left out (#238): 0 when they're shown."""


class PersonSummary(BaseModel):
    id: int
    name: str
    face_count: int
    recognised: bool = True
    """False with "Don't recognise" on (#234)."""


class SetRecognition(BaseModel):
    recognise: bool


class PersonRef(BaseModel):
    id: int
    name: str


class PersonItems(BaseModel):
    item_ids: list[int]
    """The active items with a face of every person asked for, by id."""


class NameCluster(BaseModel):
    name: Name


class MergeClusters(BaseModel):
    cluster_ids: Annotated[list[int], Field(min_length=2)]


class SelectedFaces(BaseModel):
    face_ids: Annotated[list[int], Field(min_length=1)]


class Assigned(BaseModel):
    person_id: int
    name: str | None
    """None for an ignored person."""
    faces: int
    """Faces given the person."""


class Rejected(BaseModel):
    faces: int


class Renamed(BaseModel):
    person_id: int
    """The person the faces are now: the one renamed, or the one merged into."""
    name: str
    merged: bool
    """Whether the name was someone else's, so the two are now one."""


class PersonColouring(BaseModel):
    people: list[PersonSummary]
    """The people coloured, in their colour's order: those in the most items. Their
    `face_count` is the items they're in."""
    item_ids: list[int]
    person_ids: list[int]
    """Each item's person, by position: the coloured person with the most faces in
    it, the one in more items on a tie."""


class AssignFaces(BaseModel):
    item_ids: Annotated[list[int], Field(min_length=1, max_length=10_000)]
    person_id: int


class AssignSkipped(BaseModel):
    id: int
    reason: str


class AssignedFaces(BaseModel):
    assigned: list[int]
    """Items whose one unassigned face was given the person."""
    skipped: list[AssignSkipped]


class Suggestion(BaseModel):
    card: ClusterCard
    similarity: float
    """The nearest of the card's faces to any of the person's: cosine, 0 to 1."""


class Unnamed(BaseModel):
    cluster_id: int
    """The card the faces went back to."""
    faces: int
    person_left: bool
    """Whether the person still has faces; one with none is deleted."""


def _sizes() -> sa.Subquery:
    """Each card's cluster id, its faces still to label, and how large its largest
    face is in its picture, as a share of the picture's shorter side (`largest`,
    null if no picture's size is known)."""
    short = sa.func.min(Item.width, Item.height)
    share = sa.case(
        (short > 0, sa.func.min(Face.bbox_w * Item.width, Face.bbox_h * Item.height) / short),
        else_=None,
    )
    return (
        sa.select(
            Face.cluster_id.label("id"),
            sa.func.count().label("size"),
            sa.func.max(share).label("largest"),
        )
        .join(FaceCluster, FaceCluster.id == Face.cluster_id)
        .join(Item, Item.id == Face.item_id)
        .where(FaceCluster.person_id.is_(None), *_TO_LABEL)
        .group_by(Face.cluster_id)
        .subquery()
    )


def _in_view(sizes: sa.Subquery) -> sa.ColumnElement[bool]:
    """A card that isn't of background faces: its largest face is big enough for how
    many faces it holds (`background_faces.needed_share`), or its size is unknown."""
    needed = sa.case(
        *((sizes.c.size >= fewest, share) for fewest, share in BACKGROUND_STEPS[:-1]),
        else_=BACKGROUND_STEPS[-1][1],
    )
    return sa.or_(sizes.c.largest.is_(None), sizes.c.largest >= needed)


def _face_ids(session: Session, cluster_ids: list[int], per_cluster: int) -> dict[int, list[int]]:
    """The first `per_cluster` faces still to label in each cluster, best first."""
    ranked = (
        sa.select(
            Face.cluster_id,
            Face.id,
            sa.func.row_number()
            .over(
                partition_by=Face.cluster_id,
                order_by=(sa.func.coalesce(Face.det_score, 0).desc(), Face.id),
            )
            .label("rank"),
        )
        .where(Face.cluster_id.in_(cluster_ids), *_TO_LABEL)
        .subquery()
    )
    found: dict[int, list[int]] = {cluster_id: [] for cluster_id in cluster_ids}
    rows = session.execute(
        sa.select(ranked.c.cluster_id, ranked.c.id)
        .where(ranked.c.rank <= per_cluster)
        .order_by(ranked.c.cluster_id, ranked.c.rank)
    )
    for cluster_id, face_id in rows:
        found[cluster_id].append(face_id)
    return found


@router.get("/faces/clusters")
def clusters(
    session: DbSession,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    faces: Annotated[int, Query(ge=0, le=100)] = CARD_FACES,
    background: bool = False,
) -> ClusterPage:
    """The cards: clusters with no person, largest first, then oldest first. Cards of
    background faces (`photo_triage.pipeline.background_faces`) are left out and
    counted in `hidden`, unless `background` asks for them too."""
    sizes = _sizes()
    shown = _in_view(sizes)
    everything = session.scalar(sa.select(sa.func.count()).select_from(sizes)) or 0
    listed = sa.select(sizes.c.id, sizes.c.size)
    if background:
        total, hidden = everything, 0
    else:
        listed = listed.where(shown)
        total = session.scalar(sa.select(sa.func.count()).select_from(sizes).where(shown)) or 0
        hidden = everything - total
    rows = session.execute(
        listed.order_by(sizes.c.size.desc(), sizes.c.id).offset(offset).limit(limit)
    ).all()
    ids = _face_ids(session, [row.id for row in rows], faces) if rows and faces else {}
    return ClusterPage(
        clusters=[ClusterCard(id=r.id, size=r.size, face_ids=ids.get(r.id, [])) for r in rows],
        total=total,
        hidden=hidden,
    )


@router.get("/faces/clusters/{cluster_id}/faces", responses={404: {"description": "No such card"}})
def cluster_faces(
    session: DbSession,
    cluster_id: int,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[int]:
    """A page of the card's faces still to label, best detected first."""
    _card(session, cluster_id)
    return list(
        session.scalars(
            sa.select(Face.id)
            .where(Face.cluster_id == cluster_id, *_TO_LABEL)
            .order_by(sa.func.coalesce(Face.det_score, 0).desc(), Face.id)
            .offset(offset)
            .limit(limit)
        )
    )


@router.get("/people")
def people(
    session: DbSession,
    q: Annotated[str, Query(max_length=255)] = "",
) -> list[PersonSummary]:
    """The named people, by name, with how many faces each has. `q` keeps those
    whose name starts with it, ignoring case, for autocomplete."""
    counts = (
        sa.select(Face.person_id, sa.func.count().label("faces"))
        .where(Face.rejected_at.is_(None))
        .group_by(Face.person_id)
        .subquery()
    )
    query = (
        sa.select(Person.id, Person.name, sa.func.coalesce(counts.c.faces, 0))
        .outerjoin(counts, counts.c.person_id == Person.id)
        .where(Person.ignored.is_(False), Person.name.is_not(None))
        .order_by(sa.func.lower(Person.name), Person.id)
    )
    if prefix := q.strip():
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.where(Person.name.ilike(f"{escaped}%", escape="\\"))
    return [
        PersonSummary(id=person_id, name=name, face_count=count)
        for person_id, name, count in session.execute(query)
        if name is not None  # never, by the query
    ]


MAX_PEOPLE = 20
"""People in one filter: more than anyone picks as chips."""


@router.get("/people/items")
def person_items(
    session: DbSession,
    ids: Annotated[list[int], Query(min_length=1, max_length=MAX_PEOPLE)],
) -> PersonItems:
    """The items with every one of the people `ids` in them, for the person chips."""
    return PersonItems(item_ids=items_with_people(session, ids))


@router.get("/people/colouring")
def colouring(session: DbSession) -> PersonColouring:
    """Who colours each item when the map is coloured by person: the people in the
    most items, and each of their items' person among them. The rest are grey."""
    counted = session.execute(
        sa.select(Person.id, Person.name, sa.func.count(sa.distinct(Face.item_id)).label("n"))
        .join(Face, Face.person_id == Person.id)
        .join(Item, Item.id == Face.item_id)
        .where(
            Person.ignored.is_(False),
            Person.name.is_not(None),
            Face.rejected_at.is_(None),
            Item.status == ItemStatus.ACTIVE,
        )
        .group_by(Person.id)
        .order_by(sa.desc("n"), Person.id)
        .limit(COLOURED_PEOPLE)
    ).all()
    top = [PersonSummary(id=pid, name=name, face_count=n) for pid, name, n in counted if name]
    rank = {p.id: n for n, p in enumerate(top)}
    best: dict[int, tuple[int, int]] = {}  # item -> (faces, -rank) of its person so far
    chosen: dict[int, int] = {}
    if rank:
        rows = session.execute(
            sa.select(Face.item_id, Face.person_id, sa.func.count())
            .where(Face.person_id.in_(list(rank)), Face.rejected_at.is_(None))
            .group_by(Face.item_id, Face.person_id)
        ).all()
        for item_id, person_id, faces in rows:
            if person_id is None:
                continue  # by the query, never
            key = (faces, -rank[person_id])
            if item_id not in best or key > best[item_id]:
                best[item_id], chosen[item_id] = key, person_id
    items = sorted(chosen)
    return PersonColouring(people=top, item_ids=items, person_ids=[chosen[i] for i in items])


@router.get("/people/{person_id}", responses={404: {"description": "No such person"}})
def person(session: DbSession, person_id: int) -> PersonSummary:
    """A named person and how many faces they have."""
    found = _named(session, person_id)
    count = session.scalar(
        sa.select(sa.func.count())
        .select_from(Face)
        .where(Face.person_id == person_id, Face.rejected_at.is_(None))
    )
    assert found.name is not None
    return PersonSummary(
        id=found.id,
        name=found.name,
        face_count=count or 0,
        recognised=found.recognition_off_at is None,
    )


@router.post("/people/{person_id}/recognition", responses={404: {"description": "No such person"}})
def set_recognition(
    session: DbSession, person_id: int, body: SetRecognition, actor: Actor, clock: AppClock
) -> PersonSummary:
    """Turn "Don't recognise" off (`recognise`) or on for the person (#234). With it on,
    recognition gives no face to them and their faces don't vote, so the queue never
    asks about them, and they're never suggested. Turning it on also takes them off
    the faces recognition gave them, its guesses (a pet's are mostly junk), and
    clears the faces marked as maybe them; the faces named by hand keep them."""
    with session.begin():
        found = _named(session, person_id)
        assert found.name is not None
        if body.recognise:
            if found.recognition_off_at is not None:
                found.recognition_off_at = found.recognition_off_by = None
                logger.info("%s turned recognition back on for %s", actor, found.name)
        elif found.recognition_off_at is None:
            found.recognition_off_at, found.recognition_off_by = clock(), actor
            guessed = list(
                session.scalars(
                    sa.select(Face).where(
                        Face.person_id == person_id,
                        Face.assigned_by == FaceAssignment.RECOGNITION,
                    )
                )
            )
            for face in guessed:
                face.person_id = face.assigned_by = face.actor = None
            session.execute(
                sa.update(Face)
                .where(Face.candidate_person_id == person_id)
                .values(candidate_person_id=None, candidate_similarity=None)
            )
            session.flush()
            dropped = {f.item_id: {found.name} for f in guessed}
            if dropped:
                queue_people_writes(
                    session,
                    JobQueue(clock),
                    sorted(dropped),
                    dropped=dropped,
                    actor=actor,
                    now=clock(),
                )
            logger.info(
                "%s turned recognition off for %s, taking them off %d faces it gave them",
                actor,
                found.name,
                len(guessed),
            )
        recognize_schedule.queue_now(session, JobQueue(clock))
        count = session.scalar(
            sa.select(sa.func.count())
            .select_from(Face)
            .where(Face.person_id == person_id, Face.rejected_at.is_(None))
        )
        return PersonSummary(
            id=found.id,
            name=found.name,
            face_count=count or 0,
            recognised=found.recognition_off_at is None,
        )


@router.get("/people/{person_id}/faces", responses={404: {"description": "No such person"}})
def person_faces(
    session: DbSession,
    person_id: int,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[int]:
    """A page of the person's faces, best detected first."""
    _named(session, person_id)
    return list(
        session.scalars(
            sa.select(Face.id)
            .where(Face.person_id == person_id, Face.rejected_at.is_(None))
            .order_by(sa.func.coalesce(Face.det_score, 0).desc(), Face.id)
            .offset(offset)
            .limit(limit)
        )
    )


MAX_SUGGESTIONS = 5
SUGGESTION_QUANTILE = 0.75
"""A card is as alike to a person as this quantile of its faces' similarities to
them: as its most alike face for a card of one, and for a bigger card, as alike as
a quarter of its faces are at least. So a card partly the person is still asked
about ("Some of them"), and a mixed card with one face like them isn't (#239)."""


class SuggestionAnswer(StrEnum):
    """An answer to "Is this also NAME?": the whole card, none of it, or the faces
    picked."""

    YES = "yes"
    NO = "no"
    SOME = "some"


class AnswerSuggestion(BaseModel):
    answer: SuggestionAnswer
    face_ids: list[int] = Field(default_factory=list[int], max_length=10_000)
    """For `some`: the faces that are the person."""


class SuggestionAnswered(BaseModel):
    """What an answer did, to send back to undo it."""

    named: list[int]
    """Faces given the person."""
    declined: list[int]
    """Faces recorded as not the person."""


class UndoSuggestion(BaseModel):
    named: list[int] = Field(default_factory=list[int], max_length=10_000)
    declined: list[int] = Field(default_factory=list[int], max_length=10_000)


def _declined(person_id: int) -> sa.Select[int]:
    """The faces answered no for the person, and not undone."""
    return sa.select(FaceConfirmation.face_id).where(
        FaceConfirmation.person_id == person_id,
        FaceConfirmation.answer == ConfirmAnswer.NO,
        FaceConfirmation.undone_at.is_(None),
    )


COLOURED_PEOPLE = 3
"""People the map colours by person: the categorical palette's three slots that stay
apart on a scatter for colour-blind readers too (dataviz reference palette)."""


@router.post("/faces/assign", responses={404: {"description": "No such person"}})
def assign_faces(
    session: DbSession, body: AssignFaces, actor: Actor, clock: AppClock
) -> AssignedFaces:
    """Assign the person to the items' faces, from the map's lasso: an item with one
    unassigned face gets it; one with none or several is skipped, saying why."""
    assigned: list[int] = []
    skipped: list[AssignSkipped] = []
    with session.begin():
        person = session.get(Person, body.person_id)
        if person is None or person.ignored or person.name is None:
            raise HTTPException(404, f"No person {body.person_id}")
        ids = list(dict.fromkeys(body.item_ids))
        open_faces: dict[int, list[Face]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            for face in session.scalars(
                sa.select(Face).where(Face.item_id.in_(chunk), *_TO_LABEL).order_by(Face.id)
            ):
                open_faces.setdefault(face.item_id, []).append(face)
        for item_id in ids:
            faces = open_faces.get(item_id, [])
            if len(faces) == 1:
                faces[0].person_id = person.id
                faces[0].assigned_by = FaceAssignment.MANUAL
                faces[0].actor = actor
                faces[0].candidate_person_id = faces[0].candidate_similarity = None
                assigned.append(item_id)
            elif not faces:
                skipped.append(AssignSkipped(id=item_id, reason="no face to name"))
            else:
                skipped.append(
                    AssignSkipped(id=item_id, reason=f"{len(faces)} faces to name, not one")
                )
        session.flush()
        if assigned:
            queue = JobQueue(clock)
            queue_people_writes(session, queue, assigned, actor=actor, now=clock())
            recognize_schedule.queue_now(session, queue)
    logger.info("%s assigned %s to %d items", actor, person.name, len(assigned))
    return AssignedFaces(assigned=assigned, skipped=skipped)


@router.get("/people/{person_id}/suggestions", responses={404: {"description": "No such person"}})
def suggestions(
    session: DbSession,
    person_id: int,
    settings: Annotated[Settings, Depends(get_settings)],
) -> list[Suggestion]:
    """The cards most likely to be the person too ("Is this also NAME?"), nearest
    first: those at least `FACE_MATCH_BORDERLINE` alike to them, each face by its
    cosine similarity to the nearest of theirs and the card by the
    `SUGGESTION_QUANTILE` of its faces'. A card whose faces aren't alike enough to
    each other (`face_clusters.COHESION`) isn't asked about. Faces answered no for
    them don't count. Nobody is suggested for a person with "Don't recognise" on."""
    if _named(session, person_id).recognition_off_at is not None:
        return []
    theirs = [
        from_blob(blob)
        for blob in session.scalars(
            sa.select(Face.embedding)
            .where(
                Face.person_id == person_id,
                Face.embedding.is_not(None),
                Face.rejected_at.is_(None),
            )
            .order_by(Face.id)
        )
        if blob is not None
    ]
    if not theirs:
        return []
    rows = session.execute(
        sa.select(Face.cluster_id, Face.embedding)
        .join(FaceCluster, FaceCluster.id == Face.cluster_id)
        .where(
            FaceCluster.person_id.is_(None),
            Face.embedding.is_not(None),
            Face.id.not_in(_declined(person_id)),
            *_TO_LABEL,
        )
        .order_by(Face.cluster_id)
    ).all()
    if not rows:
        return []
    person = np.stack(theirs).astype(np.float32)
    vectors = np.stack([from_blob(r.embedding) for r in rows]).astype(np.float32)
    cards = np.fromiter((r.cluster_id for r in rows), dtype=np.int64, count=len(rows))
    nearest = np.concatenate(
        [
            (vectors[start : start + 1024] @ person.T).max(axis=1)
            for start in range(0, len(rows), 1024)
        ]
    )
    ranked = sorted(
        (
            (sim, cluster_id)
            for cluster_id, sim, first, count in _card_quantiles(cards, nearest)
            if sim >= settings.face_match_borderline
            and cohesion(vectors[first : first + count]) >= COHESION
        ),
        key=lambda pair: (-pair[0], pair[1]),
    )
    chosen = [(c, sim) for sim, c in ranked]
    chosen = chosen[:MAX_SUGGESTIONS]
    if not chosen:
        return []
    ids = [cluster_id for cluster_id, _ in chosen]
    sizes = dict(
        session.execute(
            sa.select(Face.cluster_id, sa.func.count())
            .where(Face.cluster_id.in_(ids), *_TO_LABEL)
            .group_by(Face.cluster_id)
        ).all()
    )
    faces = _face_ids(session, ids, CARD_FACES)
    return [
        Suggestion(
            card=ClusterCard(id=c, size=sizes.get(c, 0), face_ids=faces.get(c, [])),
            similarity=round(sim, 4),
        )
        for c, sim in chosen
    ]


def _card_quantiles(
    cards: NDArray[np.int64], sims: NDArray[np.float32]
) -> Iterator[tuple[int, float, int, int]]:
    """Each card's `SUGGESTION_QUANTILE` of its faces' `sims` (numpy's "higher"
    method), with where its faces start in the rows and how many there are. `cards`
    is sorted. All cards at once: one `np.quantile` per card took most of the time
    for a person with few faces (#249)."""
    ids, firsts, counts = np.unique(cards, return_index=True, return_counts=True)
    ordered = sims[np.lexsort((sims, cards))]
    picks = firsts + np.ceil(SUGGESTION_QUANTILE * (counts - 1)).astype(np.int64)
    yield from zip(
        ids.tolist(), ordered[picks].tolist(), firsts.tolist(), counts.tolist(), strict=True
    )


@router.post(
    "/people/{person_id}/suggestions/{cluster_id}/answer",
    responses={
        404: {"description": "No such person or card"},
        409: {"description": "A face picked isn't on the card to label"},
    },
)
def answer_suggestion(
    session: DbSession,
    person_id: int,
    cluster_id: int,
    body: AnswerSuggestion,
    actor: Actor,
    clock: AppClock,
) -> SuggestionAnswered:
    """Answer "Is this also NAME?" about a card. Yes names all of its faces still to
    label; no records each of them as not the person, and takes the person off any
    recognition gave them; some names the faces picked and records the rest as not
    the person. Returns the faces named and declined, for Undo."""
    with session.begin():
        person = _named(session, person_id)
        cluster = _card(session, cluster_id)
        open_faces = list(
            session.scalars(
                sa.select(Face).where(Face.cluster_id == cluster.id, *_TO_LABEL).order_by(Face.id)
            )
        )
        guessed: list[Face] = []
        if body.answer == SuggestionAnswer.YES:
            naming, declining = open_faces, []
        elif body.answer == SuggestionAnswer.SOME:
            picked = set(body.face_ids)
            if not picked or not picked <= {f.id for f in open_faces}:
                raise HTTPException(409, "Pick faces of the card still to label")
            naming = [f for f in open_faces if f.id in picked]
            declining = [f for f in open_faces if f.id not in picked]
        else:
            naming, declining = [], open_faces
            guessed = list(
                session.scalars(
                    sa.select(Face).where(
                        Face.cluster_id == cluster.id,
                        Face.person_id == person.id,
                        Face.assigned_by == FaceAssignment.RECOGNITION,
                    )
                )
            )
            for face in guessed:
                face.person_id = face.assigned_by = face.actor = None
            declining = declining + guessed
        how = (
            FaceAssignment.CLUSTER if body.answer == SuggestionAnswer.YES else FaceAssignment.MANUAL
        )
        for face in naming:
            face.person_id, face.assigned_by, face.actor = person.id, how, actor
            face.candidate_person_id = face.candidate_similarity = None
        if body.answer == SuggestionAnswer.YES:
            cluster.person_id = person.id
        session.add_all(
            FaceConfirmation(
                face_id=face.id,
                person_id=person.id,
                answer=ConfirmAnswer.NO,
                actor=actor,
                decided_at=clock(),
            )
            for face in declining
        )
        session.flush()
        assert person.name is not None
        unnamed = {f.item_id: {person.name} for f in guessed}
        changed = {f.item_id for f in naming} | set(unnamed)
        if changed:
            queue_people_writes(
                session, JobQueue(clock), sorted(changed), dropped=unnamed, actor=actor, now=clock()
            )
        recognize_schedule.queue_now(session, JobQueue(clock))
    logger.info(
        "%s answered %s about card %d for %s", actor, body.answer.value, cluster_id, person.name
    )
    return SuggestionAnswered(named=[f.id for f in naming], declined=[f.id for f in declining])


@router.post(
    "/people/{person_id}/suggestions/{cluster_id}/undo",
    responses={404: {"description": "No such person or card"}},
)
def undo_suggestion(
    session: DbSession,
    person_id: int,
    cluster_id: int,
    body: UndoSuggestion,
    actor: Actor,
    clock: AppClock,
) -> SuggestionAnswered:
    """Take back an answer about a card: the faces it named lose the person and stay
    on the card, and its noes no longer count. Returns what was taken back."""
    with session.begin():
        person = _named(session, person_id)
        cluster = session.get(FaceCluster, cluster_id)  # named, if the answer was yes
        if cluster is None:
            raise HTTPException(404, "No such card")
        named = list(
            session.scalars(
                sa.select(Face).where(
                    Face.id.in_(body.named),
                    Face.cluster_id == cluster.id,
                    Face.person_id == person.id,
                )
            )
        )
        for face in named:
            face.person_id = face.assigned_by = face.actor = None
        if cluster.person_id == person.id:
            cluster.person_id = None
        noes = list(
            session.scalars(
                sa.select(FaceConfirmation).where(
                    FaceConfirmation.face_id.in_(body.declined),
                    FaceConfirmation.person_id == person.id,
                    FaceConfirmation.answer == ConfirmAnswer.NO,
                    FaceConfirmation.undone_at.is_(None),
                )
            )
        )
        for no in noes:
            no.undone_at = clock()
        session.flush()
        assert person.name is not None
        dropped = {f.item_id: {person.name} for f in named}
        if dropped:
            queue_people_writes(
                session, JobQueue(clock), sorted(dropped), dropped=dropped, actor=actor, now=clock()
            )
        recognize_schedule.queue_now(session, JobQueue(clock))
    logger.info("%s took back an answer about card %d for %s", actor, cluster_id, person.name)
    return SuggestionAnswered(named=[f.id for f in named], declined=[n.face_id for n in noes])


@router.post(
    "/people/{person_id}/rename",
    responses={404: {"description": "No such person"}},
)
def rename_person(
    session: DbSession, person_id: int, body: NameCluster, actor: Actor, clock: AppClock
) -> Renamed:
    """Rename the person. A name someone else has (ignoring case) merges them into
    that person: their faces and clusters become theirs, and they're deleted."""
    with session.begin():
        renamed = _named(session, person_id)
        old = renamed.name
        assert old is not None
        other = session.scalar(
            sa.select(Person).where(
                sa.func.lower(Person.name) == body.name.lower(),
                Person.ignored.is_(False),
                Person.id != person_id,
            )
        )
        items = list(
            session.scalars(sa.select(Face.item_id).where(Face.person_id == person_id).distinct())
        )
        if other is None:
            renamed.name = body.name
            target = renamed
        else:
            session.execute(
                sa.update(Face).where(Face.person_id == person_id).values(person_id=other.id)
            )
            session.execute(
                sa.update(FaceCluster)
                .where(FaceCluster.person_id == person_id)
                .values(person_id=other.id)
            )
            session.delete(renamed)
            target = other
            recognize_schedule.queue_now(session, JobQueue(clock))
        session.flush()
        if body.name != old:
            dropped = {item_id: {old} for item_id in items}
            queue_people_writes(
                session, JobQueue(clock), items, dropped=dropped, actor=actor, now=clock()
            )
        assert target.name is not None
        return Renamed(person_id=target.id, name=target.name, merged=other is not None)


@router.post("/people/{person_id}/unname", responses={404: {"description": "No such person"}})
def unname_person(session: DbSession, person_id: int, actor: Actor, clock: AppClock) -> Unnamed:
    """Un-name all of the person's faces, back to one card, and delete the person."""
    with session.begin():
        _named(session, person_id)
        faces = list(
            session.scalars(
                sa.select(Face).where(Face.person_id == person_id, Face.rejected_at.is_(None))
            )
        )
        return _unname(session, faces, actor, clock)


@router.post(
    "/faces/unname",
    responses={404: {"description": "No such face"}, 409: {"description": "A face has no person"}},
)
def unname_faces(session: DbSession, body: SelectedFaces, actor: Actor, clock: AppClock) -> Unnamed:
    """Un-name the faces ("Not NAME"), back to one card."""
    with session.begin():
        faces = _faces(session, body.face_ids)
        if any(f.person_id is None or f.rejected_at is not None for f in faces):
            raise HTTPException(409, "Only named faces can be un-named")
        return _unname(session, faces, actor, clock)


def _unname(session: Session, faces: list[Face], actor: str, clock: AppClock) -> Unnamed:
    """Take the faces' person off them, into one new shaped card; delete a person
    left with no faces, and clusters left empty. Queue the files' writes."""
    if not faces:
        raise HTTPException(409, "The person has no faces")
    names = {
        p.id: p.name
        for p in session.scalars(
            sa.select(Person).where(Person.id.in_({f.person_id for f in faces}))
        )
    }
    dropped: dict[int, set[str]] = {}
    for face in faces:
        if (name := names.get(face.person_id)) is not None:  # pyright: ignore[reportArgumentType]
            dropped.setdefault(face.item_id, set()).add(name)
    sources = sorted({f.cluster_id for f in faces if f.cluster_id is not None})
    people = sorted({f.person_id for f in faces if f.person_id is not None})
    card = FaceCluster(created_at=clock(), actor=actor)
    session.add(card)
    session.flush()
    for face in faces:
        face.person_id = face.assigned_by = face.actor = None
        face.cluster_id = card.id
    session.flush()
    left = set(
        session.scalars(sa.select(Face.person_id).where(Face.person_id.in_(people)).distinct())
    )
    for person_id in people:
        if person_id not in left:
            session.execute(sa.delete(Person).where(Person.id == person_id))
    held = sa.select(Face.cluster_id).where(Face.cluster_id.in_(sources))
    session.execute(
        sa.delete(FaceCluster).where(FaceCluster.id.in_(sources), FaceCluster.id.not_in(held))
    )
    queue_people_writes(
        session, JobQueue(clock), dropped, dropped=dropped, actor=actor, now=clock()
    )
    recognize_schedule.queue_now(session, JobQueue(clock))
    return Unnamed(cluster_id=card.id, faces=len(faces), person_left=bool(left))


def _named(session: Session, person_id: int) -> Person:
    found = session.get(Person, person_id)
    if found is None or found.ignored or found.name is None:
        raise HTTPException(404, f"No person {person_id}")
    return found


def items_with_people(session: Session, person_ids: list[int]) -> list[int]:
    """The active items with a face, not marked "not a face", of each of the people."""
    wanted = list(dict.fromkeys(person_ids))
    return list(
        session.scalars(
            sa.select(Face.item_id)
            .join(Item, Item.id == Face.item_id)
            .where(
                Face.person_id.in_(wanted),
                Face.rejected_at.is_(None),
                Item.status == ItemStatus.ACTIVE,
            )
            .group_by(Face.item_id)
            .having(sa.func.count(sa.distinct(Face.person_id)) == len(wanted))
            .order_by(Face.item_id)
        )
    )


def _fold(text: str) -> str:
    """Lower case, with accents taken off, for matching names."""
    decomposed = unicodedata.normalize("NFD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


_WORD = re.compile(r"[^\W_]+(?:['\u2019-][^\W_]+)*")
"""A word of a query or a name: letters and digits, with ' (straight or curly) or -
inside it."""


def people_in_query(session: Session, query: str) -> tuple[list[PersonRef], str]:
    """The named people `query` names, and the rest of it.

    A person is named by their whole name, as words of the query in order, ignoring
    case and accents, or by their first word alone when no one else's name starts
    with it. Longer names are matched first, so "Ada Lovelace" isn't taken for
    "Ada"."""
    people = [
        (person_id, name)
        for person_id, name in session.execute(
            sa.select(Person.id, Person.name).where(
                Person.ignored.is_(False), Person.name.is_not(None)
            )
        )
        if name is not None
    ]
    words = _WORD.findall(query)
    folded = [_fold(w) for w in words]
    used = [False] * len(words)
    found: dict[int, PersonRef] = {}

    def claim(person_id: int, name: str, start: int, length: int) -> None:
        for i in range(start, start + length):
            used[i] = True
        found.setdefault(person_id, PersonRef(id=person_id, name=name))

    by_length = sorted(people, key=lambda p: -len(_WORD.findall(p[1])))
    for person_id, name in by_length:
        parts = [_fold(w) for w in _WORD.findall(name)]
        for start in range(len(words) - len(parts) + 1):
            span = range(start, start + len(parts))
            if parts and all(not used[i] and folded[i] == parts[i - start] for i in span):
                claim(person_id, name, start, len(parts))
    firsts: dict[str, list[tuple[int, str]]] = {}
    for person_id, name in people:
        if parts := _WORD.findall(name):
            firsts.setdefault(_fold(parts[0]), []).append((person_id, name))
    for i, word in enumerate(folded):
        owners = firsts.get(word, [])
        if not used[i] and len(owners) == 1:
            claim(owners[0][0], owners[0][1], i, 1)
    rest = " ".join(w for w, taken in zip(words, used, strict=True) if not taken)
    return list(found.values()), rest


@router.post(
    "/faces/clusters/{cluster_id}/name",
    responses={404: {"description": "No such card"}, 409: {"description": "Already named"}},
)
def name_cluster(
    session: DbSession, cluster_id: int, body: NameCluster, actor: Actor, clock: AppClock
) -> Assigned:
    """Name the card: an existing person of that name (ignoring case), or a new one."""
    with session.begin():
        cluster = _card(session, cluster_id)
        person = person_named(session, body.name, actor, clock())
        items = _items_to_label(session, cluster.id)
        faces = _assign(session, cluster, person, actor)
        queue_people_writes(session, JobQueue(clock), items, actor=actor, now=clock())
        recognize_schedule.queue_now(session, JobQueue(clock))
        return Assigned(person_id=person.id, name=person.name, faces=faces)


def person_named(session: Session, name: str, actor: str, now: dt.datetime) -> Person:
    """The person of that name, ignoring case, or a new one, as naming a card finds
    them."""
    person = session.scalar(
        sa.select(Person).where(
            sa.func.lower(Person.name) == name.lower(), Person.ignored.is_(False)
        )
    )
    if person is None:
        person = Person(name=name, created_at=now, actor=actor)
        session.add(person)
        session.flush()
    return person


@router.post(
    "/faces/clusters/{cluster_id}/ignore",
    responses={404: {"description": "No such card"}, 409: {"description": "Already named"}},
)
def ignore_cluster(session: DbSession, cluster_id: int, actor: Actor, clock: AppClock) -> Assigned:
    """Ignore this person: the card's faces go to a new ignored person."""
    with session.begin():
        cluster = _card(session, cluster_id)
        person = Person(name=None, ignored=True, created_at=clock(), actor=actor)
        session.add(person)
        session.flush()
        faces = _assign(session, cluster, person, actor)
        recognize_schedule.queue_now(session, JobQueue(clock))
        return Assigned(person_id=person.id, name=None, faces=faces)


@router.post(
    "/faces/clusters/merge",
    responses={404: {"description": "No such card"}, 409: {"description": "A card is named"}},
)
def merge_clusters(session: DbSession, body: MergeClusters, actor: Actor) -> ClusterCard:
    """Merge the cards into the largest (the oldest, of equal ones)."""
    ids = list(dict.fromkeys(body.cluster_ids))
    if len(ids) < 2:
        raise HTTPException(422, "Merging takes two cards or more")
    with session.begin():
        for cluster_id in ids:
            _card(session, cluster_id)
        counted = session.execute(
            sa.select(Face.cluster_id, sa.func.count())
            .where(Face.cluster_id.in_(ids), *_TO_LABEL)
            .group_by(Face.cluster_id)
        )
        sizes: dict[int, int] = {cluster_id: n for cluster_id, n in counted if cluster_id}
        target = min(ids, key=lambda c: (-sizes.get(c, 0), c))
        others = [c for c in ids if c != target]
        session.execute(
            sa.update(Face).where(Face.cluster_id.in_(others), *_TO_LABEL).values(cluster_id=target)
        )
        _shaped(session, [target], actor)
        _drop_if_empty(session, others)
        size = sum(sizes.values())
        [face_ids] = _face_ids(session, [target], CARD_FACES).values()
        return ClusterCard(id=target, size=size, face_ids=face_ids)


@router.post(
    "/faces/split",
    responses={
        404: {"description": "No such face"},
        409: {"description": "A face has a person or isn't a face"},
    },
)
def split_faces(
    session: DbSession, body: SelectedFaces, actor: Actor, clock: AppClock
) -> ClusterCard:
    """Move the faces into a new cluster of their own."""
    with session.begin():
        faces = _faces(session, body.face_ids)
        if any(f.person_id is not None or f.rejected_at is not None for f in faces):
            raise HTTPException(409, "Only faces still to label can be split out")
        sources = sorted({f.cluster_id for f in faces if f.cluster_id is not None})
        cluster = FaceCluster(created_at=clock(), actor=actor)
        session.add(cluster)
        session.flush()
        for face in faces:
            face.cluster_id = cluster.id
        session.flush()
        _drop_if_empty(session, sources)
        [face_ids] = _face_ids(session, [cluster.id], CARD_FACES).values()
        return ClusterCard(id=cluster.id, size=len(faces), face_ids=face_ids)


@router.post("/faces/reject", responses={404: {"description": "No such face"}})
def reject_faces(
    session: DbSession, body: SelectedFaces, actor: Actor, clock: AppClock
) -> Rejected:
    """Mark the faces "not a face": hidden, and never clustered or recognised."""
    with session.begin():
        faces = _faces(session, body.face_ids)
        sources = sorted({f.cluster_id for f in faces if f.cluster_id is not None})
        named = [f for f in faces if f.person_id is not None]
        people = {
            person.id: person.name
            for person in session.scalars(
                sa.select(Person).where(Person.id.in_({f.person_id for f in named}))
            )
        }
        dropped: dict[int, set[str]] = {}
        for face in named:
            if (name := people.get(face.person_id)) is not None:  # pyright: ignore[reportArgumentType]
                dropped.setdefault(face.item_id, set()).add(name)
        now = clock()
        for face in faces:
            if face.rejected_at is None:
                face.rejected_at, face.rejected_by = now, actor
            face.cluster_id = face.person_id = face.assigned_by = face.actor = None
        session.flush()
        _drop_if_empty(session, sources)
        queue_people_writes(
            session, JobQueue(clock), dropped, dropped=dropped, actor=actor, now=now
        )
        if dropped:
            recognize_schedule.queue_now(session, JobQueue(clock))
        return Rejected(faces=len(faces))


@router.get(
    "/faces/{face_id}/crop",
    response_class=FileResponse,
    responses={
        200: {"content": {"image/jpeg": {}}, "description": "The face, a JPEG"},
        304: {"description": "Unchanged since the copy the browser has"},
        404: {"description": "No such face, or its picture is gone"},
    },
)
def crop(
    request: Request,
    session: DbSession,
    face_id: int,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """The face, `face_crops.CROP_PX` square, with a margin around it. A video's
    face on no frame (an imported region, or a named face whose frame was sampled
    again and that no new face matched) is the video's thumbnail instead."""
    face = session.get(Face, face_id)
    item = session.get(Item, face.item_id) if face is not None else None
    if face is None or item is None or item.status != ItemStatus.ACTIVE:
        raise HTTPException(404, "No such face")
    if item.media_type == MediaType.VIDEO and face.frame_id is None:
        path = thumbnail_path(settings.derived_dir, item.id, Thumbnail.LARGE)
        if not path.is_file():
            raise HTTPException(404, "The video has no thumbnail")
    else:
        source = _source(session, settings, face, item)
        box = Box(face.bbox_x, face.bbox_y, face.bbox_w, face.bbox_h)
        if not source.is_file():
            raise HTTPException(404, "The face's picture is gone")
        try:
            path = face_crops.cached(settings.derived_dir, face.id, box, source)
        except face_crops.CropError as e:
            raise HTTPException(404, str(e)) from e
    stat = path.stat()
    etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
    headers = {"Cache-Control": CACHE_CONTROL, "ETag": etag}
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="image/jpeg", headers=headers, stat_result=stat)


def _source(session: Session, settings: Settings, face: Face, item: Item) -> Path:
    """The picture the face was found in: the photo, or the video frame."""
    if item.media_type == MediaType.PHOTO or face.frame_id is None:
        return settings.photo_dir / item.path
    frame = session.get(ItemFrame, face.frame_id)
    if frame is None:
        raise HTTPException(404, "The face's frame is gone")
    return frame_path(settings.derived_dir, item.id, frame.frame_index)


def _card(session: Session, cluster_id: int) -> FaceCluster:
    cluster = session.get(FaceCluster, cluster_id)
    if cluster is None:
        raise HTTPException(404, f"No cluster {cluster_id}")
    if cluster.person_id is not None:
        raise HTTPException(409, f"Cluster {cluster_id} is named already")
    return cluster


def _faces(session: Session, face_ids: list[int]) -> list[Face]:
    ids = list(dict.fromkeys(face_ids))
    faces = list(session.scalars(sa.select(Face).where(Face.id.in_(ids)).order_by(Face.id)))
    if len(faces) != len(ids):
        missing = sorted(set(ids) - {f.id for f in faces})
        raise HTTPException(404, f"No face {', '.join(map(str, missing))}")
    return faces


def _items_to_label(session: Session, cluster_id: int) -> list[int]:
    """The items with a face still to label in the cluster."""
    return list(
        session.scalars(
            sa.select(Face.item_id).where(Face.cluster_id == cluster_id, *_TO_LABEL).distinct()
        )
    )


def _assign(session: Session, cluster: FaceCluster, person: Person, actor: str) -> int:
    """Give the cluster and its faces still to label the person. Returns how many."""
    cluster.person_id = person.id
    result: CursorResult[tuple[()]] = session.execute(  # pyright: ignore[reportAssignmentType]
        sa.update(Face)
        .where(Face.cluster_id == cluster.id, *_TO_LABEL)
        .values(person_id=person.id, assigned_by=FaceAssignment.CLUSTER, actor=actor)
    )
    return result.rowcount


def _shaped(session: Session, cluster_ids: list[int], actor: str) -> None:
    """Mark the clusters as shaped by `actor`, so clustering leaves them."""
    if cluster_ids:
        session.execute(
            sa.update(FaceCluster).where(FaceCluster.id.in_(cluster_ids)).values(actor=actor)
        )


def _drop_if_empty(session: Session, cluster_ids: list[int]) -> None:
    """Delete those of the clusters with no person that no face is in any more."""
    if not cluster_ids:
        return
    held = sa.select(Face.cluster_id).where(Face.cluster_id.in_(cluster_ids))
    session.execute(
        sa.delete(FaceCluster).where(
            FaceCluster.id.in_(cluster_ids),
            FaceCluster.person_id.is_(None),
            FaceCluster.id.not_in(held),
        )
    )
