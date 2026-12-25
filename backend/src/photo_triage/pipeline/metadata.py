"""The `metadata_read` stage: what the scanner records from inside each file (plan §6.1).

- **Dimensions**, in pixels as displayed: a photo's after its EXIF orientation, a
  video's after its rotation. Pillow and pillow-heif read photos (libheif applies a
  HEIC's own rotation, `irot`), ffprobe videos.
- A photo's EXIF **orientation**, so a turn that leaves the dimensions as they were
  (180°, or a mirror) still counts as a change, and redraws the thumbnails.
- **Duration** of a video, from ffprobe.
- **`taken_at_local`**, the capture time on the camera's clock, with no timezone.
  Photos: `DateTimeOriginal`, then `CreateDate`, each from EXIF and then XMP,
  then EXIF's `DateTime` (exiftool's `ModifyDate`).
  Videos: `Keys:CreationDate`, which phones write in local time with an offset,
  then `QuickTime:CreateDate`, which the QuickTime format stores in UTC, converted
  to `TZ`.
  A file with no date tag takes the dates elodie filed it by (`undated_taken_at`):
  its `YYYY-MM-DD_HH-MM-SS-` filename prefix, as written (elodie's UTC, kept so it
  stays in elodie's month), then its `YYYY/Month/` folder, and last its mtime in
  `TZ`. The folder wins over a prefix from another month, since moving a file
  between month folders is how a date gets corrected.
- **Keywords** in `IPTC:Keywords`, `XMP-dc:Subject` and `QuickTime:Keywords`, kept
  as `tags` with `source=imported`, once each. Each read replaces the item's
  imported tags with what the file has now.
- **People and face regions**: the names in `XMP-iptcExt:PersonInImage` and the
  named MWG face regions (`photo_triage.pipeline.regions`). Each name becomes a
  person if there isn't one, and each region an imported face with that person
  and no embedding, which the `faces` stage gives it from the detected face it
  matches. Each read replaces the item's imported faces if the regions changed,
  and leaves them, embeddings and all, if not.

It's an item stage of its own, after `scan`, so its version can change without the
files being hashed again. Every scan queues it, since a scan runs only when the walk
saw a new or changed file, and a change to the metadata alone leaves the hash, which
the stages after the scan read, as it was. Reading is all it does to the files.
"""

import datetime as dt
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any
from zoneinfo import ZoneInfo

import pillow_heif
import sqlalchemy as sa
from PIL import Image
from sqlalchemy.orm import Session, sessionmaker

from photo_triage.db.models import (
    Face,
    FaceAssignment,
    FaceSource,
    Item,
    Job,
    MediaType,
    Person,
    Tag,
    TagSource,
)
from photo_triage.files import MetadataError, MetadataReader
from photo_triage.pipeline import regions as face_regions
from photo_triage.pipeline import video

logger = logging.getLogger(__name__)

pillow_heif.register_heif_opener()  # pyright: ignore[reportUnknownMemberType]

QUICKTIME_KEYWORDS = "QuickTime:Keywords"
KEYWORD_TAGS = ("IPTC:Keywords", "XMP-dc:Subject", QUICKTIME_KEYWORDS)
REVIEWED_TAG = "XMP-phototriage:Reviewed"
"""The review kinds a file has been through, comma-separated (plan §6.10)."""
PHOTO_DATE_TAGS = (
    "EXIF:DateTimeOriginal",
    "XMP:DateTimeOriginal",
    "EXIF:CreateDate",
    "XMP:CreateDate",
    "EXIF:ModifyDate",
)
"""In order of preference. `EXIF:ModifyDate` is EXIF's `DateTime` (tag 0x0132); XMP's
`ModifyDate` is when a program last saved the file, so it isn't used."""
VIDEO_LOCAL_DATE_TAG = "Keys:CreationDate"
VIDEO_UTC_DATE_TAG = "QuickTime:CreateDate"
IMPORT_ACTOR = "import"
"""The actor recorded for a person first named in a file's metadata."""

_ORIENTATION = 0x0112
_SIDEWAYS = frozenset({5, 6, 7, 8})
"""EXIF orientations that turn the image a quarter, so width and height swap."""
_EXIF_DATE_FORMAT = "%Y:%m:%d %H:%M:%S"

_ELODIE_PREFIX = re.compile(r"(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})-")
"""The time elodie puts at the start of every name it files, in UTC."""
_YEAR_FOLDER = re.compile(r"\d{4}")
MONTH_FOLDERS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
"""elodie's month folder names, in English whatever the locale."""


@dataclass(frozen=True)
class FileMetadata:
    width: int
    height: int
    duration_s: float | None
    orientation: int | None
    taken_at_local: dt.datetime
    keywords: tuple[str, ...]
    reviewed: tuple[str, ...] = ()
    regions: tuple[face_regions.Region, ...] = ()
    """Named faces, in the upright picture."""
    people: tuple[str, ...] = ()
    """Everyone named, in `PersonInImage` or a region."""


def read(
    path: Path, kind: MediaType, reader: MetadataReader, zone: ZoneInfo, mtime_ns: int
) -> FileMetadata:
    """What `path` says about itself. `mtime_ns` is its mtime, for a file with no
    capture time. Raises `MetadataError` if it can't be read."""
    date_tags = (
        PHOTO_DATE_TAGS if kind == MediaType.PHOTO else (VIDEO_LOCAL_DATE_TAG, VIDEO_UTC_DATE_TAG)
    )
    face_tags = (face_regions.REGION_TAG, face_regions.PEOPLE_TAG)
    tags = reader.read(path, [*date_tags, *KEYWORD_TAGS, REVIEWED_TAG, *face_tags])
    if kind == MediaType.PHOTO:
        width, height, orientation = _photo_size(path)
        duration_s = None
    else:
        try:
            found = video.probe(path)
        except video.ProbeError as e:
            raise MetadataError(str(e)) from e
        width, height, duration_s = found.width, found.height, found.duration_s
        orientation = None
    named = face_regions.named_regions(values(tags, face_regions.REGION_TAG), orientation)
    return FileMetadata(
        width=width,
        height=height,
        duration_s=duration_s,
        orientation=orientation,
        taken_at_local=taken_at_local(tags, kind, zone, mtime_ns, path),
        keywords=keywords(tags),
        reviewed=reviewed_kinds(tags),
        regions=named,
        people=face_regions.people(values(tags, face_regions.PEOPLE_TAG), named),
    )


def reviewed_kinds(tags: Mapping[str, Any]) -> tuple[str, ...]:
    """The review kinds in exiftool's `tags`, from `REVIEWED_TAG`, each once."""
    kinds = [
        part.strip()
        for value in values(tags, REVIEWED_TAG)
        for part in str(value).split(",")
        if part.strip()
    ]
    return tuple(dict.fromkeys(kinds))


def taken_at_local(
    tags: Mapping[str, Any], kind: MediaType, zone: ZoneInfo, mtime_ns: int, path: PurePath
) -> dt.datetime:
    """The capture time, from exiftool's `tags` as `MetadataReader.read` returns
    them, by the fallbacks in the module docstring. Whole seconds, no timezone."""
    if kind == MediaType.PHOTO:
        for name in PHOTO_DATE_TAGS:
            if (when := _first_date(tags, name)) is not None:
                return when
    else:
        if (when := _first_date(tags, VIDEO_LOCAL_DATE_TAG)) is not None:
            return when
        if (when := _first_date(tags, VIDEO_UTC_DATE_TAG)) is not None:
            return when.replace(tzinfo=dt.UTC).astimezone(zone).replace(tzinfo=None)
    return undated_taken_at(path, zone, mtime_ns)


def undated_taken_at(path: PurePath, zone: ZoneInfo, mtime_ns: int) -> dt.datetime:
    """The capture time of a file with no date tag: its elodie filename prefix, or
    the 1st of its elodie month folder's month if the prefix is missing or in
    another month, or else its mtime in `zone`."""
    prefix = elodie_prefix(path.name)
    month = month_folder(path)
    if month is not None and (prefix is None or (prefix.year, prefix.month) != month):
        return dt.datetime(*month, 1)
    if prefix is not None:
        return prefix
    return dt.datetime.fromtimestamp(mtime_ns // 10**9, zone).replace(tzinfo=None)


def elodie_prefix(name: str) -> dt.datetime | None:
    """The time in an elodie `YYYY-MM-DD_HH-MM-SS-` prefix, as written, or None if
    `name` doesn't start with a valid one."""
    if (found := _ELODIE_PREFIX.match(name)) is None:
        return None
    try:
        year, month, day, hour, minute, second = (int(part) for part in found.groups())
        return dt.datetime(year, month, day, hour, minute, second)
    except ValueError:  # 0000-00-00, 2019-02-30, 25 o'clock...
        return None


def month_folder(path: PurePath) -> tuple[int, int] | None:
    """(year, month) if `path` is in an elodie `YYYY/Month/` folder, else None."""
    if len(path.parts) < 3:
        return None
    month, year = path.parent.name, path.parent.parent.name
    if month not in MONTH_FOLDERS or not _YEAR_FOLDER.fullmatch(year) or int(year) < 1:
        return None
    return int(year), MONTH_FOLDERS.index(month) + 1


def keywords(tags: Mapping[str, Any]) -> tuple[str, ...]:
    """Every keyword in the `KEYWORD_TAGS`, in order, once each. Blank ones are
    dropped and whitespace around them trimmed.

    QuickTime's keywords are one string, which the write-back joins with ", " (plan
    §6.10). `XMP-dc:Subject` holds the same tags as a list, so a file that has it is
    read from that, and QuickTime's string is read, split on commas, only without."""
    found: dict[str, None] = {}
    for spec in KEYWORD_TAGS:
        if spec == QUICKTIME_KEYWORDS and values(tags, "XMP-dc:Subject"):
            continue
        for value in values(tags, spec):
            items: list[Any] = value if isinstance(value, list) else [value]  # pyright: ignore[reportUnknownVariableType]
            for keyword in items:
                # exiftool gives a keyword that looks like a number as one.
                parts = str(keyword).split(",") if spec == QUICKTIME_KEYWORDS else [str(keyword)]
                for part in parts:
                    if text := part.strip():
                        found[text] = None
    return tuple(found)


def record(
    sessions: sessionmaker[Session],
    job: Job,
    reader: MetadataReader,
    photo_dir: Path,
    zone: ZoneInfo,
    now: dt.datetime,
) -> bool:
    """Read the metadata of `job`'s item and record it, replacing its imported tags
    and faces. Returns whether anything recorded changed. Raises `MetadataError` if the file
    can't be read, so the job is retried and then parked."""
    assert job.item_id is not None
    with sessions() as session:
        item = session.get(Item, job.item_id)
        if item is None:
            return False  # deleted since the job was queued
        relative, kind = item.path, item.media_type
    path = photo_dir / relative
    try:
        mtime_ns = path.stat().st_mtime_ns
    except FileNotFoundError:
        # The next walk deals with it as with any missing file.
        logger.info("Item %d is gone from %s before its metadata was read", job.item_id, relative)
        return False
    found = read(path, kind, reader, zone, mtime_ns)

    with sessions.begin() as session:
        item = session.get(Item, job.item_id)
        if item is None or item.path != relative:
            return False  # changed meanwhile; a later scan reads it again
        fields = {
            "width": found.width,
            "height": found.height,
            "duration_s": found.duration_s,
            "orientation": found.orientation,
            "taken_at_local": found.taken_at_local,
            "reviewed": list(found.reviewed),
        }
        changed = any(getattr(item, name) != value for name, value in fields.items())
        for name, value in fields.items():
            setattr(item, name, value)
        changed = _replace_imported_tags(session, item.id, found.keywords, now) or changed
        return _replace_imported_faces(session, item.id, found, now) or changed


def _replace_imported_tags(
    session: Session, item_id: int, keywords: Sequence[str], now: dt.datetime
) -> bool:
    """Make the item's imported tags `keywords`. Tags it still has keep their
    `created_at`. Returns whether any were added or removed."""
    imported = (Tag.item_id == item_id, Tag.source == TagSource.IMPORTED)
    have = set(session.scalars(sa.select(Tag.tag).where(*imported)))
    want = set(keywords)
    if gone := have - want:
        session.execute(sa.delete(Tag).where(*imported, Tag.tag.in_(gone)))
    session.add_all(
        Tag(item_id=item_id, source=TagSource.IMPORTED, tag=keyword, created_at=now)
        for keyword in keywords
        if keyword not in have
    )
    return have != want


def _replace_imported_faces(
    session: Session, item_id: int, found: FileMetadata, now: dt.datetime
) -> bool:
    """Make the people `found` names, and the item's imported faces its regions. If
    the regions are the faces it has, they're left as they are. Returns whether
    anything was added or removed."""
    ids, added = _people(session, found.people, now)
    faces = session.scalars(
        sa.select(Face)
        .where(Face.item_id == item_id, Face.source == FaceSource.IMPORTED)
        .order_by(Face.id)
    ).all()
    have = [(f.person_id, f.bbox_x, f.bbox_y, f.bbox_w, f.bbox_h) for f in faces]
    want = [(ids[r.name], r.box.x, r.box.y, r.box.w, r.box.h) for r in found.regions]
    if sorted(have, key=repr) == sorted(want, key=repr):
        return added
    for face in faces:
        session.delete(face)
    session.add_all(
        Face(
            item_id=item_id,
            person_id=ids[region.name],
            bbox_x=region.box.x,
            bbox_y=region.box.y,
            bbox_w=region.box.w,
            bbox_h=region.box.h,
            source=FaceSource.IMPORTED,
            assigned_by=FaceAssignment.MANUAL,
        )
        for region in found.regions
    )
    return True


def _people(
    session: Session, names: Sequence[str], now: dt.datetime
) -> tuple[dict[str, int], bool]:
    """The person id of each of `names`, made if new, and whether any was made."""
    query = sa.select(Person.name, Person.id).where(Person.name.in_(names))
    ids: dict[str, int] = {}
    for name, person_id in session.execute(query):
        if name is not None:  # in `names`, so never
            ids[name] = person_id
    new = [
        Person(name=name, created_at=now, actor=IMPORT_ACTOR) for name in names if name not in ids
    ]
    if new:
        session.add_all(new)
        session.flush()
        for person in new:
            assert person.name is not None
            ids[person.name] = person.id
    return ids, bool(new)


def values(tags: Mapping[str, Any], spec: str) -> list[Any]:
    """The values of the tag `spec` names (`Name`, or `Group:Name` in either group
    family), in the order exiftool gave them. A `-G0:1` key is `Family0:Family1:Name`,
    or `Family0:Name` when the two families agree."""
    group, _, name = spec.rpartition(":")
    found: list[Any] = []
    for key, value in tags.items():
        *groups, tag_name = key.split(":")
        if tag_name == name and (not group or group in groups):
            found.append(value)
    return found


def _first_date(tags: Mapping[str, Any], spec: str) -> dt.datetime | None:
    """The first valid date in the tag `spec` names. An offset or fractional seconds
    after the time are dropped, so it's the wall-clock time as written."""
    for value in values(tags, spec):
        try:
            return dt.datetime.strptime(str(value)[:19], _EXIF_DATE_FORMAT)
        except ValueError:
            continue  # blank, or a placeholder such as 0000:00:00 00:00:00
    return None


def _photo_size(path: Path) -> tuple[int, int, int | None]:
    """Width and height as displayed, and the EXIF orientation if it's a valid one.
    Opening reads only the headers."""
    try:
        with Image.open(path) as image:
            width, height = image.size
            orientation = image.getexif().get(_ORIENTATION)
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        raise MetadataError(f"can't read the size of {path.name}: {e}") from e
    if orientation not in range(1, 9):
        orientation = None
    if orientation in _SIDEWAYS:
        return height, width, orientation
    return width, height, orientation
