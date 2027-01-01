"""The tags the model added, listed and removed in bulk (plan §6.6, #273).

Every tag the app writes is recorded with its source, so the model's (`llm`) can be
listed and taken back although the file doesn't tell them apart. `GET /model-tags`
lists each with how many items the model put it on, most first. Removing one deletes
its `llm` rows from every item and records them in `tag_removals`. An item where the
file or a person also has the tag keeps it, through those rows, and its file isn't
written; every other item gets a metadata write of its new keyword list. Undo puts
the removed rows back and writes those items again.
"""

import datetime as dt
import logging

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from photo_triage.api.deps import Actor, AppClock, DbSession
from photo_triage.db.models import Item, ItemStatus, Tag, TagRemoval, TagSource
from photo_triage.pipeline import people_writes, writeback
from photo_triage.worker.queue import JobQueue

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_LISTED = 1000
"""Tags listed at once, the most used first: far more than a page shows."""


class ModelTag(BaseModel):
    tag: str
    items: int
    """How many items the model gave it to."""


class ModelTags(BaseModel):
    tags: list[ModelTag]
    """Most items first, then alphabetically."""


class RemoveTag(BaseModel):
    tag: str = Field(min_length=1, max_length=255)


class TagRemoved(BaseModel):
    removal_id: int
    """For undo."""
    removed: int
    """Items the tag left, each with a metadata write queued."""
    kept: int
    """Items that keep it, because the file or a person has it too."""


class RemovalUndone(BaseModel):
    restored: int
    """Items the tag is back on, each with a metadata write queued."""


@router.get("/model-tags")
def list_model_tags(session: DbSession, q: str = "") -> ModelTags:
    """The model's tags with how many items each is on, those starting with `q`
    (ignoring case) if given."""
    count = sa.func.count().label("items")
    query = sa.select(Tag.tag, count).where(Tag.source == TagSource.LLM)
    if q.strip():
        query = query.where(sa.func.lower(Tag.tag).startswith(q.strip().lower(), autoescape=True))
    rows = session.execute(
        query.group_by(Tag.tag).order_by(count.desc(), Tag.tag).limit(MAX_LISTED)
    )
    return ModelTags(tags=[ModelTag(tag=tag, items=items) for tag, items in rows])


@router.post("/model-tags/remove")
def remove_model_tag(
    body: RemoveTag, session: DbSession, actor: Actor, clock: AppClock
) -> TagRemoved:
    """Take the tag off every item the model gave it to, and queue their writes."""
    now = clock()
    with session.begin():
        rows = session.scalars(
            sa.select(Tag).where(Tag.source == TagSource.LLM, Tag.tag == body.tag)
        ).all()
        if not rows:
            raise HTTPException(404, f"The model gave no item the tag {body.tag!r}")
        removal = TagRemoval(
            tag=body.tag,
            rows=[
                {"item_id": r.item_id, "model": r.model, "created_at": r.created_at.isoformat()}
                for r in rows
            ],
            actor=actor,
            removed_at=now,
        )
        session.add(removal)
        item_ids = [r.item_id for r in rows]
        session.execute(sa.delete(Tag).where(Tag.source == TagSource.LLM, Tag.tag == body.tag))
        still = _still_tagged(session, item_ids, body.tag)
        left = [i for i in item_ids if i not in still]
        _write(session, JobQueue(clock), left, actor, now)
        session.flush()
        removal_id = removal.id
    logger.info(
        "%s removed the model's tag %r from %d items (%d keep it)",
        actor,
        body.tag,
        len(left),
        len(still),
    )
    return TagRemoved(removal_id=removal_id, removed=len(left), kept=len(still))


@router.post("/model-tags/removals/{removal_id}/undo")
def undo_removal(
    removal_id: int, session: DbSession, actor: Actor, clock: AppClock
) -> RemovalUndone:
    """Put a removed tag back on the items it was taken from, and queue their writes."""
    now = clock()
    with session.begin():
        removal = session.get(TagRemoval, removal_id)
        if removal is None:
            raise HTTPException(404, "No such removal")
        if removal.undone_at is not None:
            raise HTTPException(409, "That removal was undone already")
        item_ids = [int(row["item_id"]) for row in removal.rows]
        had = _still_tagged(session, item_ids, removal.tag)
        existing = set(session.scalars(sa.select(Item.id).where(Item.id.in_(item_ids))))
        back: list[int] = []
        for row in removal.rows:
            item_id = int(row["item_id"])
            if item_id not in existing:
                continue  # deleted since
            session.merge(
                Tag(
                    item_id=item_id,
                    source=TagSource.LLM,
                    tag=removal.tag,
                    model=row["model"],
                    created_at=_parse(row["created_at"]),
                )
            )
            if item_id not in had:
                back.append(item_id)
        removal.undone_at = now
        _write(session, JobQueue(clock), back, actor, now)
    logger.info("%s undid removing %r: back on %d items", actor, removal.tag, len(back))
    return RemovalUndone(restored=len(back))


def _still_tagged(session: DbSession, item_ids: list[int], tag: str) -> set[int]:
    """Those of `item_ids` that have `tag` from any source."""
    found: set[int] = set()
    for start in range(0, len(item_ids), 500):
        chunk = item_ids[start : start + 500]
        found |= set(
            session.scalars(sa.select(Tag.item_id).where(Tag.item_id.in_(chunk), Tag.tag == tag))
        )
    return found


def _write(
    session: DbSession, queue: JobQueue, item_ids: list[int], actor: str, now: dt.datetime
) -> None:
    """Queue writing each active item's keyword list to its file."""
    for item_id in item_ids:
        item = session.get(Item, item_id)
        if item is None or item.status != ItemStatus.ACTIVE:
            continue
        keywords = people_writes.keywords(session, item_id, people_writes.names(session, item_id))
        writeback.queue_write(
            session, queue, item_id, {writeback.Field.TAGS: list(keywords)}, actor=actor, now=now
        )


def _parse(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value)
