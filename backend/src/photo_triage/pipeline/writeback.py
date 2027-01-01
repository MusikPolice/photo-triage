"""Metadata write-back (plan §6.10): queuing changes to what's in an item's file, and
the `metadata_write` stage that makes them.

`queue_write` records a change in `metadata_writes` and queues the item's
`metadata_write` job. The queue keeps one open job per item, so every write queued
before the job runs is made in one exiftool call. The stage reads the fields'
values from the file first, so the log has them before and after. With
`EXIF_WRITES_ENABLED` off it stops there, logging each write as a dry run.

Fields, and where each goes, by container (plan §6.10's table):

- `tags`, a list: `XMP-dc:Subject` everywhere; also `IPTC:Keywords` in a JPEG
  (HEIC has no IPTC), and `Keys:Keywords` in a video, as one comma-separated
  string.
- `reviewed`, a list of review kinds such as `duplicates`:
  `XMP-phototriage:Reviewed`, comma-separated.
- `people`, a list of names: `XMP-iptcExt:PersonInImage`. The names the file has
  that a write's `people_dropped` lists are taken out, and the write's added: a name
  another tool put there, which photo-triage doesn't hold, stays.
- `regions`, a list of named faces, each `{name, x, y, w, h}`: an MWG area as the
  file holds it (centred, normalised, in the picture as stored), photos only. They
  replace the file's named `Face` regions in `XMP-mwg-rs:RegionInfo`, which are all
  photo-triage's (`photo_triage.pipeline.regions` imports every one), and every
  other region, unnamed or of another type, stays as it was, as does the file's
  `AppliedToDimensions` (the picture's stored size, if it had none).
- `caption`, one description or none: `XMP-dc:Description` everywhere, and
  `EXIF:ImageDescription` in a JPEG or HEIC too. What it does to a description the
  file already has is `CAPTION_WRITES`' choice, made when the write is applied
  (`caption_allowed`): `overwrite` replaces it, `empty` writes only over nothing, a
  camera's placeholder (`CAMERA_PLACEHOLDERS`) or a caption this app wrote, and
  `off` writes none. The description replaced is in the write log.

A field's value is otherwise the whole new value: the tags written replace the
file's. People's names go into the tags too (`photo_triage.pipeline.people_writes`).
"""

import datetime as dt
import logging
import os
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from photo_triage.db.models import Item, ItemStatus, Job, MetadataWrite, WriteStatus
from photo_triage.files import MetadataWriter
from photo_triage.pipeline.identity import VIDEO_SUFFIXES
from photo_triage.pipeline.metadata import (
    KEYWORD_TAGS,
    REVIEWED_TAG,
    keywords,
    reviewed_kinds,
    values,
)
from photo_triage.pipeline.regions import PEOPLE_TAG, REGION_TAG
from photo_triage.worker.queue import JobQueue, Stage

logger = logging.getLogger(__name__)

CAPTION_TAGS = ("XMP-dc:Description", "EXIF:ImageDescription")
"""Where a file's description is read from, the first with a value."""

CaptionWrites = Literal["overwrite", "empty", "off"]

CAMERA_PLACEHOLDERS = frozenset(
    {
        "olympus digital camera",
        "sony dsc",
        "kodak digital still camera",
        "digital camera",
        "minolta digital camera",
        "samsung digital camera",
        "samsung camera pictures",
        "default",
        "untitled",
        "<untitled>",
        "image",
        "picture",
    }
)
"""Descriptions cameras write by themselves, compared ignoring case and spaces: the
make or model, or a generic word, not something a person wrote. With
`CAPTION_WRITES=empty` the model's caption replaces them as it does an empty one."""


class Field(StrEnum):
    TAGS = "tags"
    REVIEWED = "reviewed"
    PEOPLE = "people"
    PEOPLE_DROPPED = "people_dropped"
    """Not a field of the file: the names `people` takes out of it."""
    REGIONS = "regions"
    CAPTION = "caption"


Fields = Mapping[Field, list[Any]]

_ESCAPED = frozenset(",[]{}|=")
"""Characters exiftool's structure syntax needs escaped (with `|`) in a value."""


class Container(StrEnum):
    JPEG = "jpeg"
    HEIC = "heic"
    QUICKTIME = "quicktime"


def container(path: str) -> Container:
    suffix = Path(path).suffix.lower()
    if suffix in VIDEO_SUFFIXES:
        return Container.QUICKTIME
    if suffix in (".heic", ".heif"):
        return Container.HEIC
    return Container.JPEG


def queue_write(
    session: Session,
    queue: JobQueue,
    item_id: int,
    fields: Fields,
    *,
    actor: str | None,
    now: dt.datetime,
) -> MetadataWrite:
    """Queue setting `fields` in the item's file. The caller commits."""
    if not fields:
        raise ValueError("a write needs at least one field")
    write = MetadataWrite(
        item_id=item_id,
        fields={str(name): list(value) for name, value in fields.items()},
        status=WriteStatus.QUEUED,
        actor=actor,
        created_at=now,
    )
    session.add(write)
    queue.enqueue(session, Stage.METADATA_WRITE, item_id)
    return write


def exiftool_args(
    kind: Container,
    fields: Fields,
    region_info: Mapping[str, Any] | None = None,
) -> list[str]:
    """The exiftool assignments that set `fields` in a file of this kind. An empty
    list clears the field. `regions` needs the whole `RegionInfo` to write,
    `region_info`, with the other regions in it (`merged_region_info`)."""
    args: list[str] = []
    if (tags := fields.get(Field.TAGS)) is not None:
        args += _list_args("XMP-dc:Subject", tags)
        if kind == Container.JPEG:
            args += ["-charset", "iptc=UTF8", "-IPTC:CodedCharacterSet=UTF8"]
            args += _list_args("IPTC:Keywords", tags)
        elif kind == Container.QUICKTIME:
            args.append(f"-Keys:Keywords={', '.join(tags)}")
    if (reviewed := fields.get(Field.REVIEWED)) is not None:
        args.append(f"-{REVIEWED_TAG}={','.join(reviewed)}")
    if (people := fields.get(Field.PEOPLE)) is not None:
        args += _list_args(PEOPLE_TAG, people)
    if Field.REGIONS in fields:
        has_regions = region_info is not None and region_info.get("RegionList")
        info = _struct(region_info) if has_regions else ""
        args.append(f"-{REGION_TAG}={info}")
    if (caption := fields.get(Field.CAPTION)) is not None:
        text = str(caption[0]) if caption else ""
        args.append(f"-XMP-dc:Description={text}")
        if kind != Container.QUICKTIME:
            args.append(f"-EXIF:ImageDescription={text}")
    return args


def is_placeholder(description: str) -> bool:
    """Whether a file's description is empty or a camera's placeholder."""
    return " ".join(description.lower().split()) in CAMERA_PLACEHOLDERS | {""}


def caption_allowed(
    session: Session, item_id: int, current: Sequence[Any], policy: CaptionWrites
) -> bool:
    """Whether `CAPTION_WRITES` lets a caption replace the file's description,
    `current` (none, or one)."""
    if policy == "off":
        return False
    if policy == "overwrite" or not current or is_placeholder(str(current[0])):
        return True
    # `empty`: also over a caption this app wrote, as the write log has it.
    written = session.scalars(
        sa.select(MetadataWrite.after).where(
            MetadataWrite.item_id == item_id, MetadataWrite.status == WriteStatus.APPLIED
        )
    )
    return any(list((after or {}).get(Field.CAPTION, [])) == list(current) for after in written)


def _struct(value: Any) -> str:
    """`value` in exiftool's structure syntax: `{Field=value,...}` and `[a,b]`."""
    if isinstance(value, Mapping):
        return "{" + ",".join(f"{k}={_struct(v)}" for k, v in value.items()) + "}"  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    if isinstance(value, list):
        return "[" + ",".join(_struct(v) for v in value) + "]"  # pyright: ignore[reportUnknownVariableType]
    text = str(value)
    escaped = "".join(f"|{c}" if c in _ESCAPED else c for c in text)
    return f"|{escaped}" if text[:1].isspace() else escaped


def region_entry(region: Mapping[str, Any]) -> dict[str, Any]:
    """One of `regions`' named faces as an MWG region."""
    area = {k: round(float(region[k]), 6) for k in ("x", "y", "w", "h")}
    return {
        "Area": {
            "X": area["x"],
            "Y": area["y"],
            "W": area["w"],
            "H": area["h"],
            "Unit": "normalized",
        },
        "Name": region["name"],
        "Type": "Face",
    }


def merged_region_info(
    file_info: Mapping[str, Any] | None,
    regions: Sequence[Mapping[str, Any]],
    stored_size: tuple[int, int] | None,
) -> dict[str, Any]:
    """The `RegionInfo` to write: the file's regions but its named faces, then
    `regions`, with the file's `AppliedToDimensions`, or `stored_size` (width,
    height) if it had none."""
    kept = [r for r in _region_list(file_info) if not _named_face(r)]
    info: dict[str, Any] = {}
    dims = (file_info or {}).get("AppliedToDimensions")
    if isinstance(dims, Mapping):
        info["AppliedToDimensions"] = dict(dims)  # pyright: ignore[reportUnknownArgumentType]
    elif stored_size is not None:
        info["AppliedToDimensions"] = {"W": stored_size[0], "H": stored_size[1], "Unit": "pixel"}
    info["RegionList"] = [*kept, *(region_entry(r) for r in regions)]
    return info


def _region_list(info: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    raw: Any = (info or {}).get("RegionList", [])
    items: list[Any] = raw if isinstance(raw, list) else [raw]  # pyright: ignore[reportUnknownVariableType]
    return [dict(r) for r in items if isinstance(r, Mapping)]  # pyright: ignore[reportUnknownArgumentType]


def _named_face(region: Mapping[str, Any]) -> bool:
    name = region.get("Name")
    named = isinstance(name, str | int | float) and str(name).strip() != ""
    return named and str(region.get("Type", "")).lower() == "face"


def file_regions(info: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The file's named face regions, as `regions` holds them."""
    found: list[dict[str, Any]] = []
    for region in _region_list(info):
        area = region.get("Area")
        if not _named_face(region) or not isinstance(area, Mapping):
            continue
        try:
            box = {k.lower(): round(float(area[k]), 6) for k in ("X", "Y", "W", "H")}  # pyright: ignore[reportUnknownArgumentType]
        except (KeyError, TypeError, ValueError):
            continue
        found.append({"name": str(region["Name"]).strip(), **box})
    return found


def _list_args(tag: str, items: Sequence[str]) -> list[str]:
    # The first assignment to a list tag replaces it, and the rest add to it.
    return [f"-{tag}={item}" for item in items] if items else [f"-{tag}="]


def read_fields(writer: MetadataWriter, path: Path) -> dict[Field, list[Any]]:
    """The file's current values of every field."""
    return read_state(writer, path)[0]


def read_state(
    writer: MetadataWriter, path: Path
) -> tuple[dict[Field, list[Any]], dict[str, Any] | None]:
    """The file's current values of every field, and its whole `RegionInfo`."""
    tags = writer.read(path, [*KEYWORD_TAGS, REVIEWED_TAG, PEOPLE_TAG, REGION_TAG, *CAPTION_TAGS])
    infos: list[Mapping[str, Any]] = [
        v  # pyright: ignore[reportUnknownVariableType]
        for v in values(tags, REGION_TAG)
        if isinstance(v, Mapping)
    ]
    info = dict(infos[0]) if infos else None
    people: list[str] = []
    for value in values(tags, PEOPLE_TAG):
        listed: list[Any] = value if isinstance(value, list) else [value]  # pyright: ignore[reportUnknownVariableType]
        people += [str(name).strip() for name in listed if str(name).strip()]
    fields: dict[Field, list[Any]] = {
        Field.TAGS: list(keywords(tags)),
        Field.REVIEWED: list(reviewed_kinds(tags)),
        Field.PEOPLE: list(dict.fromkeys(people)),
        Field.REGIONS: file_regions(info),
        Field.CAPTION: _caption(tags),
    }
    return fields, info


def _caption(tags: Mapping[str, Any]) -> list[str]:
    """The file's description, from the first of `CAPTION_TAGS` with one."""
    for tag in CAPTION_TAGS:
        for value in values(tags, tag):
            text = str(value).strip()
            if text:
                return [text]
    return []


def apply(
    sessions: sessionmaker[Session],
    job: Job,
    writer: MetadataWriter,
    photo_dir: Path,
    *,
    enabled: bool,
    now: dt.datetime,
    caption_writes: CaptionWrites = "overwrite",
) -> None:
    """Make, or with `enabled` off log as a dry run, every write queued for `job`'s
    item, in one exiftool call. Raises `MetadataError` if exiftool fails, after
    marking the writes `error`, so the job is retried and they're made then.
    `caption_writes` decides whether a caption may replace the file's description."""
    assert job.item_id is not None
    with sessions() as session:
        item = session.get(Item, job.item_id)
        if item is None:
            return  # deleted, and its writes with it
        relative, status = item.path, item.status
        stored_size = _stored_size(item)
        pending = _pending(session, job.item_id)
        asked = [(w.id, _fields(w.fields)) for w in pending]
    if not asked:
        return
    path = photo_dir / relative
    if status != ItemStatus.ACTIVE or not path.exists():
        # Nowhere to write. Queued again, its writes would be made: leave them for that.
        logger.warning("Item %d isn't in the library, so its metadata wasn't written", job.item_id)
        _finish(sessions, [i for i, _ in asked], {}, WriteStatus.ERROR, None)
        return

    current, region_info = read_state(writer, path)
    wants_caption = any(Field.CAPTION in fields for _, fields in asked)
    if wants_caption:
        with sessions() as session:
            captions_allowed = caption_allowed(
                session, job.item_id, current[Field.CAPTION], caption_writes
            )
        if not captions_allowed:
            logger.info(
                "Item %d keeps its description (CAPTION_WRITES=%s)", job.item_id, caption_writes
            )
            # Not written, so not in the log either: it would read as if it had been.
            _drop_caption(sessions, [i for i, fields in asked if Field.CAPTION in fields])
            asked = [(i, {k: v for k, v in f.items() if k != Field.CAPTION}) for i, f in asked]
    else:
        captions_allowed = False
    # Each write's before is the value the writes ahead of it leave, so the log reads
    # as a sequence even when they're made together.
    logs: dict[int, tuple[dict[str, Any], dict[str, Any]]] = {}
    final: dict[Field, list[Any]] = {}
    for write_id, fields in asked:
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}
        dropped = set(fields.get(Field.PEOPLE_DROPPED, []))
        for name, asked_value in fields.items():
            if name == Field.PEOPLE_DROPPED or (name == Field.CAPTION and not captions_allowed):
                continue
            value = asked_value
            if name == Field.PEOPLE:
                # The file's names, but those dropped, then the write's.
                kept = [n for n in current[name] if n not in dropped]
                value = list(dict.fromkeys([*kept, *asked_value]))
            if not _same(current[name], value):
                before[name], after[name] = current[name], value
            current[name] = value
            final[name] = value
        logs[write_id] = (before, after)
    changed = {name: value for name, value in final.items() if _changed(logs, name)}

    if not enabled:
        _finish(sessions, list(logs), logs, WriteStatus.DRY_RUN, now)
        logger.info("Dry run: item %d, %s", job.item_id, ", ".join(changed) or "no change")
        return
    if changed:
        try:
            info = (
                merged_region_info(region_info, changed[Field.REGIONS], stored_size)
                if Field.REGIONS in changed
                else None
            )
            writer.write(path, exiftool_args(container(relative), changed, info))
        except Exception:
            _finish(sessions, list(logs), logs, WriteStatus.ERROR, None)
            raise
    stat = os.stat(path)
    with sessions.begin() as session:
        item = session.get(Item, job.item_id)
        if item is not None and item.path == relative:
            # The mtime is kept, but the size changes: record both, so the next walk
            # doesn't take the file for changed and scan it again.
            item.file_size_bytes = stat.st_size
            item.file_mtime_ns = stat.st_mtime_ns
        _mark(session, logs, WriteStatus.APPLIED, now)
    logger.info("Wrote item %d's %s", job.item_id, ", ".join(changed) or "metadata (no change)")


def _drop_caption(sessions: sessionmaker[Session], write_ids: Sequence[int]) -> None:
    """Take the caption out of these writes, which `CAPTION_WRITES` doesn't let make."""
    with sessions.begin() as session:
        for write_id in write_ids:
            write = session.get(MetadataWrite, write_id)
            if write is not None:
                write.fields = {k: v for k, v in write.fields.items() if k != Field.CAPTION}


def _pending(session: Session, item_id: int) -> list[MetadataWrite]:
    return list(
        session.scalars(
            sa.select(MetadataWrite)
            .where(
                MetadataWrite.item_id == item_id,
                MetadataWrite.status.in_([WriteStatus.QUEUED, WriteStatus.ERROR]),
            )
            .order_by(MetadataWrite.id)
        )
    )


def _fields(raw: Mapping[str, Any]) -> dict[Field, list[Any]]:
    return {
        Field(name): list(value) if Field(name) == Field.REGIONS else [str(v) for v in value]
        for name, value in raw.items()
    }


def _same(a: Sequence[Any], b: Sequence[Any]) -> bool:
    # Order isn't meaningful, and exiftool may not keep it in every container.
    return sorted(map(repr, a)) == sorted(map(repr, b))


_SIDEWAYS = frozenset({5, 6, 7, 8})


def _stored_size(item: Item) -> tuple[int, int] | None:
    """A photo's width and height as stored, before its EXIF orientation."""
    if item.width is None or item.height is None:
        return None
    if item.orientation in _SIDEWAYS:
        return item.height, item.width
    return item.width, item.height


def _changed(logs: Mapping[int, tuple[dict[str, Any], dict[str, Any]]], name: Field) -> bool:
    return any(name in after for _, after in logs.values())


def _finish(
    sessions: sessionmaker[Session],
    write_ids: Sequence[int],
    logs: Mapping[int, tuple[dict[str, Any], dict[str, Any]]],
    status: WriteStatus,
    now: dt.datetime | None,
) -> None:
    with sessions.begin() as session:
        _mark(session, {i: logs.get(i, ({}, {})) for i in write_ids}, status, now)


def _mark(
    session: Session,
    logs: Mapping[int, tuple[dict[str, Any], dict[str, Any]]],
    status: WriteStatus,
    now: dt.datetime | None,
) -> None:
    for write_id, (before, after) in logs.items():
        write = session.get(MetadataWrite, write_id)
        if write is None:
            continue
        write.status = status
        write.before, write.after = before, after
        write.applied_at = now
