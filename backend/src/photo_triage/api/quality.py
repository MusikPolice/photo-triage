"""The quality review queue (plan §6.8 "Review UI"): flagged items one at a time,
worst first, leased to the reviewer looking at it, and their decision on it.

- **Keep** records the item as a false positive. It leaves the queue for good, and
  the `quality` reviewed marker is queued for its file
  (`photo_triage.pipeline.writeback`), so a rebuilt database doesn't ask again.
- **Delete** moves it to the trash (`trash_items`).

Every decision records a `reviews` row with the actor. The last decision on an item
can be undone: a Keep's marker write is cancelled if it hasn't been made, or its
removal queued if it has; a Delete's item is restored from the trash. Either way the
item comes back to the queue.

The queue is worked out on each request, since whether an item is flagged depends
on weights and thresholds that can change (`photo_triage.flagging`). It's every
active item that's flagged, less those whose file has the marker and those with a
Keep that stands. Worst first: damaged photos, then by the lower of the composite
and one less the junk score, so a sure screenshot comes before a middling photo.

Leases work as the duplicate review's do (`photo_triage.api.duplicates`): held by a
reviewer token the page makes, for `LEASE`, and let go when the page closes.
"""

import datetime as dt
import logging
from enum import StrEnum
from typing import Annotated

import numpy as np
import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from photo_triage.api.deps import Actor, AppClock, DbSession, get_settings
from photo_triage.api.duplicates import LEASE, Reviewer
from photo_triage.api.items import ItemQuality, item_quality
from photo_triage.api.trash import ItemIds, Skipped, restore, trash_items
from photo_triage.db.models import (
    Decision,
    Item,
    ItemStatus,
    MediaType,
    MetadataWrite,
    QualityLease,
    Review,
    ReviewKind,
    WriteStatus,
)
from photo_triage.flagging import Columns, QualityRules, judge_columns, quality_rules
from photo_triage.pipeline import writeback
from photo_triage.settings import Settings
from photo_triage.worker.queue import JobQueue

logger = logging.getLogger(__name__)

router = APIRouter()

REVIEWED_MARKER = "quality"
"""The review kind in a file's `XMP-phototriage:Reviewed` once it's kept."""


class QueuedItem(BaseModel):
    id: int
    media_type: MediaType
    path: str
    width: int | None
    height: int | None
    taken_at_local: dt.datetime | None
    damaged: bool
    thumbnail_url: str
    view_url: str
    quality: ItemQuality


class QualityNext(BaseModel):
    item: QueuedItem | None
    """None when every flagged item is reviewed, or held by another reviewer."""
    lease_expires_at: dt.datetime | None
    remaining: int
    """Flagged items waiting for review, this one and those others hold included."""


class QualityNextRequest(BaseModel):
    reviewer: Reviewer


class QualityAction(StrEnum):
    KEEP = "keep"
    DELETE = "delete"


class QualityDecideRequest(BaseModel):
    reviewer: Reviewer
    action: QualityAction


class QualityDecided(BaseModel):
    review_id: int | None
    """To undo it with. None if the item couldn't be moved to the trash."""
    skipped: list[Skipped]
    """For a Delete, why the item couldn't be moved to the trash, if it couldn't. It
    stays in the queue."""


class QualityUndone(BaseModel):
    item_id: int
    skipped: list[Skipped]
    """For a Delete, why the item couldn't be restored, if it couldn't."""


def queue(session: Session, rules: QualityRules) -> list[int]:
    """The ids of the items waiting for review, worst first."""
    # Plain SQL and tuples: building ORM rows for 100k items would double the time.
    rows = (
        session.connection()
        .exec_driver_sql(
            "SELECT items.id, items.damaged, items.reviewed, quality.blur, quality.exposure, "
            "quality.resolution, quality.mean_brightness, quality.aesthetic, "
            "quality.junk_score, quality.junk_label "
            "FROM items LEFT OUTER JOIN quality ON quality.item_id = items.id "
            "WHERE items.status = ? AND (quality.item_id IS NOT NULL OR items.damaged)",
            (ItemStatus.ACTIVE.value,),
        )
        .all()
    )
    kept = set(
        session.scalars(
            sa.select(Review.item_id).where(
                Review.kind == ReviewKind.QUALITY,
                Review.decision == Decision.KEEP,
                Review.undone_at.is_(None),
            )
        )
    )
    # `reviewed` is JSON text; the marker is a word that no other kind contains.
    rows = [r for r in rows if r[0] not in kept and f'"{REVIEWED_MARKER}"' not in (r[2] or "")]
    if not rows:
        return []

    def column(index: int) -> np.ndarray:
        return np.array([np.nan if r[index] is None else r[index] for r in rows], dtype=np.float64)

    columns = Columns(
        blur=column(3),
        exposure=column(4),
        resolution=column(5),
        mean_brightness=column(6),
        aesthetic=column(7),
        junk_score=column(8),
        junk_label=[r[9] for r in rows],
        damaged=np.array([bool(r[1]) for r in rows]),
    )
    judged = judge_columns(columns, rules)
    # A damaged photo not scored yet has no composite: it's flagged, and first.
    badness = np.fmin(judged.composite, 1.0 - np.nan_to_num(columns.junk_score, nan=0.0))
    badness = np.where(columns.damaged, -1.0, badness)
    flagged = np.flatnonzero(judged.flagged)
    ids = np.array([r[0] for r in rows])
    order = flagged[np.lexsort((ids[flagged], badness[flagged]))]
    return [int(i) for i in ids[order]]


@router.post("/quality/next")
def next_item(
    body: QualityNextRequest,
    session: DbSession,
    settings: Annotated[Settings, Depends(get_settings)],
    clock: AppClock,
) -> QualityNext:
    """The item for this reviewer to look at, now held for them for `LEASE`: the one
    they hold already, or the worst nobody else holds."""
    now = clock()
    rules = quality_rules(settings)
    with session.begin():
        waiting = queue(session, rules)
        leases = {
            lease.item_id: lease
            for lease in session.scalars(
                sa.select(QualityLease).where(QualityLease.expires_at > now)
            )
        }
        held = {i for i, lease in leases.items() if lease.reviewer == body.reviewer}
        mine = next((i for i in waiting if i in held), None)
        chosen = mine if mine is not None else next((i for i in waiting if i not in leases), None)
        if chosen is None:
            return QualityNext(item=None, lease_expires_at=None, remaining=len(waiting))
        expires_at = now + LEASE
        session.execute(sa.delete(QualityLease).where(QualityLease.reviewer == body.reviewer))
        session.merge(QualityLease(item_id=chosen, reviewer=body.reviewer, expires_at=expires_at))
        item = session.get(Item, chosen)
        assert item is not None
        size = settings.thumbnail_size
        found = QueuedItem(
            id=item.id,
            media_type=item.media_type,
            path=item.path,
            width=item.width,
            height=item.height,
            taken_at_local=item.taken_at_local,
            damaged=item.damaged,
            thumbnail_url=f"/api/items/{item.id}/thumbnail?size={size}",
            view_url=f"/api/items/{item.id}/view",
            quality=item_quality(session, item, rules),
        )
    return QualityNext(item=found, lease_expires_at=expires_at, remaining=len(waiting))


@router.post(
    "/quality/{item_id}/decide",
    responses={
        404: {"description": "No such item in the queue"},
        409: {"description": "Another reviewer has it"},
    },
)
def decide(
    item_id: int,
    body: QualityDecideRequest,
    session: DbSession,
    settings: Annotated[Settings, Depends(get_settings)],
    actor: Actor,
    clock: AppClock,
) -> QualityDecided:
    """Keep the item, or move it to the trash."""
    now = clock()
    with session.begin():
        if not _waiting(session, item_id, quality_rules(settings)):
            raise HTTPException(404, "That item isn't waiting for review")
        lease = session.get(QualityLease, item_id)
        if lease is not None and lease.expires_at > now and lease.reviewer != body.reviewer:
            raise HTTPException(409, "Another reviewer has this item")
    skipped: list[Skipped] = []
    if body.action == QualityAction.DELETE:
        moved = trash_items(session, settings, [item_id], actor=actor, now=now)
        skipped = moved.skipped
    with session.begin():
        session.execute(sa.delete(QualityLease).where(QualityLease.item_id == item_id))
        review = Review(
            item_id=item_id,
            kind=ReviewKind.QUALITY,
            decision=Decision.KEEP if body.action == QualityAction.KEEP else Decision.DELETE,
            actor=actor,
            decided_at=now,
        )
        if body.action == QualityAction.DELETE and skipped:
            # Not moved: nothing was decided, and the item stays in the queue.
            return QualityDecided(review_id=None, skipped=skipped)
        session.add(review)
        if body.action == QualityAction.KEEP:
            item = session.get(Item, item_id)
            assert item is not None
            _write_marker(session, item, [*_kinds(session, item), REVIEWED_MARKER], actor, now)
        session.flush()
        review_id = review.id
    logger.info("%s decided quality item %d: %s", actor, item_id, body.action.value)
    return QualityDecided(review_id=review_id, skipped=[])


@router.post(
    "/quality/reviews/{review_id}/undo",
    responses={
        404: {"description": "No such quality decision"},
        409: {"description": "QualityUndone already, or not the item's last decision"},
    },
)
def undo(
    review_id: int,
    session: DbSession,
    settings: Annotated[Settings, Depends(get_settings)],
    actor: Actor,
    clock: AppClock,
) -> QualityUndone:
    """Undo a decision, the last on its item: the item comes back to the queue."""
    now = clock()
    with session.begin():
        review = session.get(Review, review_id)
        if review is None or review.kind != ReviewKind.QUALITY:
            raise HTTPException(404, "No such quality decision")
        if review.undone_at is not None:
            raise HTTPException(409, "That decision is undone already")
        last = session.scalar(
            sa.select(sa.func.max(Review.id)).where(
                Review.item_id == review.item_id,
                Review.kind == ReviewKind.QUALITY,
                Review.undone_at.is_(None),
            )
        )
        if last != review.id:
            raise HTTPException(409, "Only an item's last decision can be undone")
        item_id, decision = review.item_id, review.decision
    skipped: list[Skipped] = []
    if decision == Decision.DELETE:
        skipped = restore(ItemIds(item_ids=[item_id]), session, settings, actor).skipped
        if skipped:
            return QualityUndone(item_id=item_id, skipped=skipped)
    with session.begin():
        review = session.get(Review, review_id)
        assert review is not None
        review.undone_at = now
        if decision == Decision.KEEP:
            _unkeep(session, item_id, actor, now)
    logger.info("%s undid quality decision %d on item %d", actor, review_id, item_id)
    return QualityUndone(item_id=item_id, skipped=[])


class QualityReleaseRequest(BaseModel):
    reviewer: Reviewer


@router.post("/quality/{item_id}/release", status_code=204)
def release(item_id: int, body: QualityReleaseRequest, session: DbSession) -> None:
    """Let another reviewer have the item, if this reviewer holds it."""
    with session.begin():
        session.execute(
            sa.delete(QualityLease).where(
                QualityLease.item_id == item_id, QualityLease.reviewer == body.reviewer
            )
        )


def _waiting(session: Session, item_id: int, rules: QualityRules) -> bool:
    """Whether the item is in the queue: active, flagged, not marked and not kept."""
    item = session.get(Item, item_id)
    if item is None or item.status != ItemStatus.ACTIVE:
        return False
    if REVIEWED_MARKER in (item.reviewed or []):
        return False
    kept = session.scalar(
        sa.select(Review.id).where(
            Review.item_id == item_id,
            Review.kind == ReviewKind.QUALITY,
            Review.decision == Decision.KEEP,
            Review.undone_at.is_(None),
        )
    )
    return kept is None and item_quality(session, item, rules).flagged


def _file_kinds(session: Session, item: Item) -> list[str]:
    """The review kinds the file has: as the last applied write left them, or the
    last read found them."""
    applied = session.scalars(
        sa.select(MetadataWrite)
        .where(MetadataWrite.item_id == item.id, MetadataWrite.status == WriteStatus.APPLIED)
        .order_by(MetadataWrite.id.desc())
    )
    for write in applied:
        if writeback.Field.REVIEWED in write.fields:
            return [str(k) for k in write.fields[writeback.Field.REVIEWED]]
    return list(item.reviewed or [])


def _kinds(session: Session, item: Item) -> list[str]:
    """The review kinds the file will have once its queued writes are made."""
    queued = session.scalars(
        sa.select(MetadataWrite)
        .where(
            MetadataWrite.item_id == item.id,
            MetadataWrite.status.in_([WriteStatus.QUEUED, WriteStatus.ERROR]),
        )
        .order_by(MetadataWrite.id.desc())
    )
    for write in queued:
        if writeback.Field.REVIEWED in write.fields:
            return [str(k) for k in write.fields[writeback.Field.REVIEWED]]
    return _file_kinds(session, item)


def _write_marker(
    session: Session, item: Item, kinds: list[str], actor: str, now: dt.datetime
) -> None:
    writeback.queue_write(
        session,
        JobQueue(lambda: now),
        item.id,
        {writeback.Field.REVIEWED: list(dict.fromkeys(kinds))},
        actor=actor,
        now=now,
    )


def _unkeep(session: Session, item_id: int, actor: str, now: dt.datetime) -> None:
    """Take the marker a Keep queued back out: cancel its write if it's still
    queued, and if the file may have the marker anyway, queue one without it."""
    item = session.get(Item, item_id)
    assert item is not None
    for write in session.scalars(
        sa.select(MetadataWrite).where(
            MetadataWrite.item_id == item_id,
            MetadataWrite.status.in_([WriteStatus.QUEUED, WriteStatus.ERROR]),
        )
    ).all():
        if (
            set(write.fields) == {writeback.Field.REVIEWED}
            and REVIEWED_MARKER in write.fields[writeback.Field.REVIEWED]
        ):
            session.delete(write)
    session.flush()
    kinds = _kinds(session, item)
    if REVIEWED_MARKER in kinds or REVIEWED_MARKER in _file_kinds(session, item):
        _write_marker(session, item, [k for k in kinds if k != REVIEWED_MARKER], actor, now)
    # The last read may have found the marker; it's going.
    item.reviewed = [k for k in (item.reviewed or []) if k != REVIEWED_MARKER]
