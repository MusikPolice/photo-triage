"""Writing who is in a file to the file (plan §6.9 "Naming writes to the file", §6.10).

When a face's person is set, changed or cleared, by naming, recognition or the
confirmation queue, the caller passes the items whose faces changed. Each gets one
metadata write (`photo_triage.pipeline.writeback`) of what the database now says:

- `people`: the names of everyone with a face in it, but ignored people and faces
  marked "not a face". Names that left it (`dropped`) are taken out of the file's
  `PersonInImage`; others there stay.
- `regions` (photos only): each of those faces as an MWG region, turned from the
  upright picture's box back to the picture as stored. A video's faces are on
  sampled frames, not the whole video, so a video gets names but no regions.
- `tags`: the item's tags, with the names added and the dropped ones taken out, as
  the plan has a person's name written as a keyword too. A dropped name's rows in
  `tags` are deleted, so a later tag write doesn't put it back.

The writes are coalesced per file by the write queue, so naming a cluster writes
each of its files once.
"""

import datetime as dt
from collections.abc import Iterable, Mapping

import sqlalchemy as sa
from sqlalchemy.orm import Session

from photo_triage.db.models import Face, Item, ItemStatus, MediaType, Person, Tag
from photo_triage.pipeline import writeback
from photo_triage.pipeline.regions import Box, upright
from photo_triage.worker.queue import JobQueue

_UNDO_TURN = {6: 8, 8: 6}
"""The orientation that turns an upright picture back as stored; the others undo
themselves."""


def names(session: Session, item_id: int) -> list[str]:
    """The names of everyone with a face in the item, by name."""
    return list(
        session.scalars(
            sa.select(Person.name)
            .join(Face, Face.person_id == Person.id)
            .where(
                Face.item_id == item_id,
                Face.rejected_at.is_(None),
                Person.ignored.is_(False),
                Person.name.is_not(None),
            )
            .distinct()
            .order_by(sa.func.lower(Person.name), Person.name)
        )
    )  # pyright: ignore[reportReturnType]


def keywords(session: Session, item_id: int, people: Iterable[str]) -> list[str]:
    """The item's whole keyword list, as its file should have it: every tag it has,
    from the file, a person or the model, and the people's names, flat."""
    tags = session.scalars(sa.select(Tag.tag).where(Tag.item_id == item_id).distinct())
    return sorted(set(tags) | set(people), key=lambda t: (t.lower(), t))


def regions(session: Session, item: Item) -> list[dict[str, object]]:
    """The item's named faces as MWG areas in the picture as stored."""
    rows = session.execute(
        sa.select(Person.name, Face.bbox_x, Face.bbox_y, Face.bbox_w, Face.bbox_h)
        .join(Person, Person.id == Face.person_id)
        .where(
            Face.item_id == item.id,
            Face.rejected_at.is_(None),
            Person.ignored.is_(False),
            Person.name.is_not(None),
        )
        .order_by(Face.id)
    ).all()
    undo = _UNDO_TURN.get(item.orientation or 1, item.orientation)
    found: list[dict[str, object]] = []
    for name, x, y, w, h in rows:
        stored = upright(Box(x, y, w, h), undo)
        found.append(
            {
                "name": name,
                "x": round(stored.x + stored.w / 2, 6),
                "y": round(stored.y + stored.h / 2, 6),
                "w": round(stored.w, 6),
                "h": round(stored.h, 6),
            }
        )
    return found


def queue_people_writes(
    session: Session,
    queue: JobQueue,
    item_ids: Iterable[int],
    *,
    dropped: Mapping[int, Iterable[str]] | None = None,
    actor: str | None,
    now: dt.datetime,
) -> list[int]:
    """Queue writing each item's people, regions and tags to its file. `dropped`
    has, by item, the names whose faces left it. Items not in the library are
    skipped. Returns the items written. The caller commits."""
    written: list[int] = []
    for item_id in dict.fromkeys(item_ids):
        item = session.get(Item, item_id)
        if item is None or item.status != ItemStatus.ACTIVE:
            continue
        people = names(session, item_id)
        gone = sorted(set((dropped or {}).get(item_id, ())) - set(people))
        if gone:
            session.execute(sa.delete(Tag).where(Tag.item_id == item_id, Tag.tag.in_(gone)))
        fields: dict[writeback.Field, list[object]] = {
            writeback.Field.PEOPLE: list(people),
            writeback.Field.PEOPLE_DROPPED: list(gone),
            writeback.Field.TAGS: list[object](keywords(session, item_id, people)),
        }
        if item.media_type == MediaType.PHOTO:
            fields[writeback.Field.REGIONS] = list(regions(session, item))
        writeback.queue_write(session, queue, item_id, fields, actor=actor, now=now)
        written.append(item_id)
    return written
