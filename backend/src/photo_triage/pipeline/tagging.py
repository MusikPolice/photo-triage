"""The `llm_tag` stage: a caption and tags for each item, from a vision model (plan
§6.6).

A photo is read from the original, turned upright, and a video from its middle
sampled frame. The tagger (`photo_triage.ml.tagger`) is given the picture and the
names of the people labelled in the item now: faces with a named person, not
ignored, and not marked "not a face". So the caption can use their names.

The caption is stored in `captions`, one per item and model: a second run by the
same model replaces it. The tags go in `tags` with source `llm` and the model, and
accumulate: a later run adds the tags it finds that aren't there and keeps the
rest. Then the item's whole keyword list (its tags from every source and its
people's names) and the caption are queued as one metadata write
(`photo_triage.pipeline.writeback`), which applies `CAPTION_WRITES` to a description
the file already has. With `CAPTION_WRITES=off`, only the keywords are written.

A run that stores the same caption and adds no tag reports the output unchanged.
`TaggerUnavailableError` (Ollama not answering) is raised as the worker's
`StageUnavailableError`, so the job waits for Ollama instead of using up its
retries. A bad reply raises, so the job is retried and then parked.

Each photo tagged logs one INFO line with the model's timings, and `TaggingLog`
sums them up when the worker goes idle (`summarize`).

Reading is all it does to the file.
"""

import datetime as dt
import logging
import statistics
from dataclasses import dataclass, field
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from photo_triage.db.models import (
    Caption,
    Face,
    Item,
    ItemFrame,
    ItemStatus,
    Job,
    MediaType,
    Person,
    Tag,
    TagSource,
)
from photo_triage.ml.faces import Picture
from photo_triage.ml.tagger import Tagger, TaggerError, TaggerUnavailableError, Tagging
from photo_triage.pipeline import writeback
from photo_triage.pipeline.faces import FacesError, open_upright
from photo_triage.pipeline.frames import frame_path
from photo_triage.pipeline.people_writes import keywords
from photo_triage.worker.clock import Timer
from photo_triage.worker.queue import JobQueue
from photo_triage.worker.waits import StageUnavailableError

logger = logging.getLogger(__name__)

RELOAD_S = 5.0
"""A caption whose model took longer than this to load counts as a reload: the model
had been unloaded, or was pushed out of memory."""


class TaggingError(Exception):
    """The item's picture can't be read."""


@dataclass
class TaggingLog:
    """What `llm_tag` did since the last summary, for one INFO line when the worker
    goes idle: at the end of the queue, in quiet hours, or when paused."""

    seconds: list[float] = field(default_factory=list[float])
    reloads: int = 0
    unavailable: int = 0
    failures: int = 0
    started_s: float | None = None

    def tagged(self, seconds: float, tagging: Tagging, now_s: float) -> None:
        if self.started_s is None:
            self.started_s = now_s - seconds
        self.seconds.append(seconds)
        if tagging.timings is not None and tagging.timings.load_s > RELOAD_S:
            self.reloads += 1

    def summarize(self, now_s: float) -> None:
        """Log the summary, if anything happened, and start again."""
        if not self.seconds and not self.unavailable and not self.failures:
            return
        if self.seconds:
            assert self.started_s is not None
            elapsed_s = max(now_s - self.started_s, sum(self.seconds))
            rate = (
                f"median {statistics.median(self.seconds):.1f} s a photo, "
                f"{60 * len(self.seconds) / elapsed_s:.2f} a minute"
            )
        else:
            rate = "none tagged"
        logger.info(
            "Tagging summary: %d photo(s), %s, %d model reload(s), %d time(s) Ollama "
            "wasn't answering, %d failure(s)",
            len(self.seconds),
            rate,
            self.reloads,
            self.unavailable,
            self.failures,
        )
        self.seconds.clear()
        self.reloads = self.unavailable = self.failures = 0
        self.started_s = None


def tag(
    sessions: sessionmaker[Session],
    job: Job,
    tagger: Tagger,
    photo_dir: Path,
    derived_dir: Path,
    now: dt.datetime,
    log: TaggingLog,
    timer: Timer,
    queue: JobQueue,
    *,
    write_caption: bool = True,
) -> bool:
    """Caption and tag `job`'s item with `tagger`, store the result, and queue writing
    it to the file (the caption only with `write_caption`). Returns whether the
    caption or tags changed."""
    assert job.item_id is not None
    item_id = job.item_id
    with sessions() as session:
        item = session.get(Item, item_id)
        if item is None:
            return False  # deleted since the job was queued
        source = source_of(session, item, photo_dir, derived_dir)
        people = people_in(session, item_id)
    if not source.is_file():
        logger.info("Item %d's picture is gone before it's tagged", item_id)
        return False
    picture = read_picture(source)

    started_s = timer()
    try:
        tagging = tagger.tag(picture, people)
    except TaggerUnavailableError as e:
        log.unavailable += 1
        raise StageUnavailableError(str(e)) from e
    except TaggerError:
        log.failures += 1
        raise
    seconds = timer() - started_s
    log.tagged(seconds, tagging, timer())

    with sessions.begin() as session:
        if session.get(Item, item_id) is None:
            return False
        changed, added = store(
            session, queue, item_id, tagger.model, tagging, now, write_caption=write_caption
        )
    log_tagged(item_id, tagger.model, LOCAL_MACHINE, seconds, tagging, added)
    return changed


LOCAL_MACHINE = "nuc"
"""How the log names the worker's own Ollama, beside other machines' names (#277)."""


def store(
    session: Session,
    queue: JobQueue,
    item_id: int,
    model: str,
    tagging: Tagging,
    now: dt.datetime,
    *,
    write_caption: bool = True,
) -> tuple[bool, int]:
    """Store a tagging of the item and queue writing it to its file (the caption only
    with `write_caption`), as the stage does, whichever machine tagged it. Returns
    whether the caption or tags changed, and how many tags were added."""
    changed, added = _store(session, item_id, model, tagging, now)
    item = session.get(Item, item_id)
    if item is not None and item.status == ItemStatus.ACTIVE:
        fields: dict[writeback.Field, list[object]] = {
            writeback.Field.TAGS: list(keywords(session, item_id, people_in(session, item_id)))
        }
        if write_caption:
            fields[writeback.Field.CAPTION] = [tagging.description]
        writeback.queue_write(session, queue, item_id, fields, actor=None, now=now)
    return changed, added


def log_tagged(
    item_id: int, model: str, machine: str, seconds: float, tagging: Tagging, added: int
) -> None:
    """The INFO line for a photo tagged: the model, the machine, and its timings."""
    timings = f" ({tagging.timings.describe()})" if tagging.timings else ""
    logger.info(
        "Tagged item %d with %s on %s in %.1f s%s: %d tag(s), %d new",
        item_id,
        model,
        machine,
        seconds,
        timings,
        len(tagging.tags),
        added,
    )


def read_picture(path: Path) -> Picture:
    """The picture to tag, upright. Raises `TaggingError` if it can't be read."""
    try:
        return open_upright(path).picture
    except FacesError as e:
        raise TaggingError(str(e)) from e


def people_in(session: Session, item_id: int) -> list[str]:
    """The names of the people labelled in the item, in name order: faces with a
    named person, not ignored, not marked "not a face"."""
    names = session.scalars(
        sa.select(Person.name)
        .distinct()
        .join(Face, Face.person_id == Person.id)
        .where(
            Face.item_id == item_id,
            Face.rejected_at.is_(None),
            Person.name.is_not(None),
            sa.not_(Person.ignored),
        )
        .order_by(Person.name)
    ).all()
    return [name for name in names if name]


def source_of(session: Session, item: Item, photo_dir: Path, derived_dir: Path) -> Path:
    """The picture to tag: the photo, or a video's middle sampled frame."""
    if item.media_type != MediaType.VIDEO:
        return photo_dir / item.path
    indices = session.scalars(
        sa.select(ItemFrame.frame_index)
        .where(ItemFrame.item_id == item.id)
        .order_by(ItemFrame.frame_index)
    ).all()
    if not indices:
        raise TaggingError(f"item {item.id} is a video with no frames sampled")
    return frame_path(derived_dir, item.id, indices[len(indices) // 2])


def _store(
    session: Session, item_id: int, model: str, tagging: Tagging, now: dt.datetime
) -> tuple[bool, int]:
    """Store the caption and add the tags not already there. Returns whether either
    changed, and how many tags were added."""
    caption = session.get(Caption, (item_id, model))
    changed = caption is None or caption.text != tagging.description
    if caption is None:
        session.add(Caption(item_id=item_id, model=model, text=tagging.description, created_at=now))
    elif changed:
        caption.text = tagging.description
        caption.created_at = now
    have = set(
        session.scalars(
            sa.select(Tag.tag).where(Tag.item_id == item_id, Tag.source == TagSource.LLM)
        )
    )
    new = [t for t in tagging.tags if t not in have]
    session.add_all(
        Tag(item_id=item_id, source=TagSource.LLM, tag=t, model=model, created_at=now) for t in new
    )
    return changed or bool(new), len(new)
