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
from typing import Annotated, Self

import numpy as np
import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ValidationError, model_validator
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
from photo_triage.flagging import (
    Columns,
    QualityRules,
    count_reasons,
    judge_columns,
    quality_rules,
)
from photo_triage.pipeline import writeback
from photo_triage.settings import QUALITY_SIGNALS, Settings, check_weights
from photo_triage.tuning import reset, rules_in_force, save, saved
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


def _waiting_columns(session: Session) -> tuple[np.ndarray, Columns] | None:
    """The ids and signals of the items that could be in the queue: active, scored
    or damaged, not marked and not kept. None if there are none."""
    # The DB-API cursor and whole columns: a row object for each of 100k items, or
    # a NaN check for each value, would take as long again as the query.
    cursor = session.connection().connection.driver_connection.cursor()  # pyright: ignore[reportOptionalMemberAccess]
    try:
        cursor.execute(
            "SELECT items.id, items.damaged, quality.blur, quality.exposure, "
            "quality.resolution, quality.mean_brightness, quality.aesthetic, "
            "quality.junk_score, quality.junk_label "
            "FROM items LEFT OUTER JOIN quality ON quality.item_id = items.id "
            "WHERE items.status = ? AND (quality.item_id IS NOT NULL OR items.damaged) "
            # `reviewed` is JSON text; the marker is a word no other kind contains.
            "AND (items.reviewed IS NULL OR items.reviewed NOT LIKE ?)",
            (ItemStatus.ACTIVE.value, f'%"{REVIEWED_MARKER}"%'),
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()
    if not rows:
        return None
    ids, damaged, blur, exposure, resolution, brightness, aesthetic, junk, label = zip(
        *rows, strict=True
    )
    id_array = np.array(ids, dtype=np.int64)
    kept = np.fromiter(
        session.scalars(
            sa.select(Review.item_id).where(
                Review.kind == ReviewKind.QUALITY,
                Review.decision == Decision.KEEP,
                Review.undone_at.is_(None),
            )
        ),
        dtype=np.int64,
    )
    keep = ~np.isin(id_array, kept)

    def column(values: tuple[float | None, ...]) -> np.ndarray:
        return np.array(values, dtype=np.float64)[keep]  # None is NaN

    columns = Columns(
        blur=column(blur),
        exposure=column(exposure),
        resolution=column(resolution),
        mean_brightness=column(brightness),
        aesthetic=column(aesthetic),
        junk_score=column(junk),
        junk_label=[x for x, k in zip(label, keep.tolist(), strict=True) if k],
        damaged=np.array(damaged, dtype=np.bool_)[keep],
    )
    if not keep.any():
        return None
    return id_array[keep], columns


def queue(session: Session, rules: QualityRules) -> list[int]:
    """The ids of the items waiting for review, worst first."""
    found = _waiting_columns(session)
    if found is None:
        return []
    ids, columns = found
    judged = judge_columns(columns, rules)
    # A damaged photo not scored yet has no composite: it's flagged, and first.
    badness = np.fmin(judged.composite, 1.0 - np.nan_to_num(columns.junk_score, nan=0.0))
    badness = np.where(columns.damaged, -1.0, badness)
    flagged = np.flatnonzero(judged.flagged)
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
    with session.begin():
        rules = rules_in_force(session, settings)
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
        if not _waiting(session, item_id, rules_in_force(session, settings)):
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


class Weights(BaseModel):
    """Each signal's weight in the composite (plan §6.8)."""

    blur: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    exposure: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    resolution: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    aesthetic: Annotated[float, Field(ge=0, allow_inf_nan=False)]


class Tuning(BaseModel):
    """The weights and the two thresholds that decide which items are flagged."""

    weights: Weights
    quality_threshold: Annotated[float, Field(ge=0, le=1)]
    """Composite quality score below which an item is flagged."""
    junk_threshold: Annotated[float, Field(ge=0, le=1)]
    """Junk probability above which an item is flagged."""

    @model_validator(mode="after")
    def _some_weight_counts(self) -> Self:
        check_weights(self.weights.model_dump())
        return self

    @classmethod
    def of(cls, rules: QualityRules) -> "Tuning":
        return cls(
            weights=Weights(**{n: rules.weights.get(n, 0.0) for n in QUALITY_SIGNALS}),
            quality_threshold=rules.quality_threshold,
            junk_threshold=rules.junk_threshold,
        )

    def rules(self) -> QualityRules:
        return QualityRules(
            weights=dict(check_weights(self.weights.model_dump())),
            quality_threshold=self.quality_threshold,
            junk_threshold=self.junk_threshold,
        )


class QualitySettingsView(BaseModel):
    in_force: Tuning
    defaults: Tuning
    """The environment's: `QUALITY_WEIGHTS`, `QUALITY_THRESHOLD`, `JUNK_THRESHOLD`."""
    saved_by: str | None
    """Who saved the values in force, or None when they're the defaults."""
    saved_at: dt.datetime | None


def _settings_view(session: Session, settings: Settings) -> QualitySettingsView:
    found = saved(session)
    defaults = quality_rules(settings)
    return QualitySettingsView(
        in_force=Tuning.of(defaults if found is None else found.rules),
        defaults=Tuning.of(defaults),
        saved_by=None if found is None else found.actor,
        saved_at=None if found is None else found.changed_at,
    )


@router.get("/quality/settings")
def get_quality_settings(
    session: DbSession, settings: Annotated[Settings, Depends(get_settings)]
) -> QualitySettingsView:
    """The weights and thresholds in force, and the environment's defaults."""
    with session.begin():
        return _settings_view(session, settings)


@router.put("/quality/settings")
def put_quality_settings(
    body: Tuning,
    session: DbSession,
    settings: Annotated[Settings, Depends(get_settings)],
    actor: Actor,
    clock: AppClock,
) -> QualitySettingsView:
    """Save weights and thresholds for everyone, in place of the defaults."""
    with session.begin():
        save(session, body.rules(), actor, clock())
    logger.info("%s saved quality settings: %s", actor, body.model_dump_json())
    with session.begin():
        return _settings_view(session, settings)


@router.delete("/quality/settings")
def delete_quality_settings(
    session: DbSession, settings: Annotated[Settings, Depends(get_settings)], actor: Actor
) -> QualitySettingsView:
    """Go back to the environment's defaults."""
    with session.begin():
        reset(session)
    logger.info("%s reset the quality settings to the defaults", actor)
    with session.begin():
        return _settings_view(session, settings)


class ReasonCount(BaseModel):
    reason: str
    count: int


class QualityPreview(BaseModel):
    flagged: int
    """Items that would wait for review with these values: flagged, active, and
    neither kept nor marked."""
    reasons: list[ReasonCount]
    """How many of them give each reason, in the order reasons are shown. An item
    counts once for each of its reasons."""


@router.get("/quality/preview")
def preview(
    session: DbSession,
    blur: Annotated[float, Query(ge=0, allow_inf_nan=False)],
    exposure: Annotated[float, Query(ge=0, allow_inf_nan=False)],
    resolution: Annotated[float, Query(ge=0, allow_inf_nan=False)],
    aesthetic: Annotated[float, Query(ge=0, allow_inf_nan=False)],
    quality_threshold: Annotated[float, Query(ge=0, le=1)],
    junk_threshold: Annotated[float, Query(ge=0, le=1)],
) -> QualityPreview:
    """How many items would wait for review with candidate values, by reason,
    before they're saved."""
    try:
        tuning = Tuning(
            weights=Weights(
                blur=blur, exposure=exposure, resolution=resolution, aesthetic=aesthetic
            ),
            quality_threshold=quality_threshold,
            junk_threshold=junk_threshold,
        )
    except ValidationError as e:
        raise RequestValidationError(e.errors()) from None
    with session.begin():
        found = _waiting_columns(session)
    if found is None:
        return QualityPreview(flagged=0, reasons=[])
    counted = count_reasons(found[1], tuning.rules())
    return QualityPreview(
        flagged=counted.flagged,
        reasons=[ReasonCount(reason=r, count=n) for r, n in counted.reasons.items()],
    )
