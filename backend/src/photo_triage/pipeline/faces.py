"""The `faces` stage: each face in an item, in `faces` (plan §6.9 step 1).

A photo is read from the original, turned by its EXIF orientation, and a video from
its sampled frames, each face keeping its frame. A JPEG is decoded at a fraction of
its size, but at least `DECODE_LEAST_PX` on each side, twice what the detector sees.
The face model finds the faces, and those under `FACE_MIN_SIZE` on their shorter
side, in the original's pixels, or scoring under `FACE_DETECTION_THRESHOLD`, are
dropped. Each face kept is embedded, and stored with its box as a share of the
upright picture's width and height.

A run replaces the item's detected faces that have no person. Imported faces,
faces with a person, and faces someone said aren't faces stay, and a new face that
overlaps one of them (`SAME_FACE_IOU`) is taken to be it and not stored again, so a
rejected face isn't found again.

Each imported face (a named region in the file, `photo_triage.pipeline.regions`)
takes the embedding and score of the detected face in the photo it overlaps most
(`regions.matches`), and keeps its own box, the one the file has. One with no face
under it has no embedding, so it's shown and written back but not recognised from.
A video's regions belong to no frame, so they're matched to none.

A video's faces with a person that lost their frame, when the frames were sampled
again (`photo_triage.pipeline.frames`), are given back to the new frames: each
takes the frame, box, score and embedding of the new face most like it
(`reattach`), keeping its person, and that face isn't stored again. One that no new
face is like enough stays as it is, with no frame.

A run that finds the same faces as the last reports the output unchanged, and
leaves their rows alone.

Reading is all it does to the file.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pillow_heif
import sqlalchemy as sa
from numpy.typing import NDArray
from PIL import Image, ImageOps
from sqlalchemy.orm import Session, sessionmaker

from photo_triage.db.models import Face, FaceSource, Item, ItemFrame, Job, MediaType
from photo_triage.ml.faces import DetectedFace, FaceModel, Picture
from photo_triage.pipeline.embed import from_blob, to_blob
from photo_triage.pipeline.frames import frame_path
from photo_triage.pipeline.pictures import decode
from photo_triage.pipeline.regions import SAME_FACE_IOU, Box, matches

logger = logging.getLogger(__name__)

pillow_heif.register_heif_opener()  # pyright: ignore[reportUnknownMemberType]

DECODE_LEAST_PX = 1280


REATTACH_SIMILARITY = 0.6
"""The least cosine similarity at which a new face is taken for a named face that
lost its frame. The same face on nearby frames is far above it; different people
are near 0. Calibrated on the real library later in Phase 6."""


class FacesError(Exception):
    """The pictures to look for faces in can't be read."""


@dataclass(frozen=True)
class Upright:
    """A picture turned upright, and how many of the original's pixels each of its
    pixels stands for (more than 1 when decoded small)."""

    picture: Picture
    scale: float


@dataclass(frozen=True)
class Found:
    """A face to store."""

    frame_id: int | None
    box: Box
    score: float
    embedding: bytes


def kept(
    faces: Sequence[DetectedFace], scale: float, min_size_px: int, threshold: float
) -> list[DetectedFace]:
    """Those of `faces` at least `min_size_px` on their shorter side in the
    original's pixels (`scale` of them to each of the picture's) and scoring at
    least `threshold`."""
    return [
        face
        for face in faces
        if min(face.width, face.height) * scale >= min_size_px and face.score >= threshold
    ]


def normalised(face: DetectedFace, width_px: int, height_px: int) -> Box:
    """`face`'s box as a share of a `width_px` by `height_px` picture, within it."""
    left = min(max(face.left / width_px, 0.0), 1.0)
    top = min(max(face.top / height_px, 0.0), 1.0)
    right = min(max(face.right / width_px, 0.0), 1.0)
    bottom = min(max(face.bottom / height_px, 0.0), 1.0)
    return Box(left, top, right - left, bottom - top)


def detect(
    sessions: sessionmaker[Session],
    job: Job,
    model: FaceModel,
    photo_dir: Path,
    derived_dir: Path,
    min_size_px: int,
    threshold: float,
) -> bool:
    """Find the faces in `job`'s item with `model` and store them. Returns whether
    its detected faces changed. Raises `FacesError` if a picture can't be read, so
    the job is retried and then parked."""
    assert job.item_id is not None
    item_id = job.item_id
    with sessions() as session:
        item = session.get(Item, item_id)
        if item is None:
            return False  # deleted since the job was queued
        sources = _sources(session, item, photo_dir, derived_dir)
    if not all(path.is_file() for _, path in sources):
        # The next walk deals with a missing file; a video's frames come back with it.
        logger.info("Item %d's pictures are gone before its faces are found", item_id)
        return False

    found: list[Found] = []
    for frame_id, path in sources:
        upright = open_upright(path)
        faces = kept(model.detect(upright.picture), upright.scale, min_size_px, threshold)
        if not faces:
            continue
        height_px, width_px = upright.picture.shape[:2]
        vectors = model.embed(upright.picture, faces)
        found.extend(
            Found(frame_id, normalised(face, width_px, height_px), face.score, to_blob(vector))
            for face, vector in zip(faces, vectors, strict=True)
        )

    with sessions.begin() as session:
        if session.get(Item, item_id) is None:
            return False
        return _store(session, item_id, found)


def reattach(
    detached: Sequence[NDArray[np.float32]], found: Sequence[NDArray[np.float32]]
) -> dict[int, int]:
    """Which of `found` each of `detached` is, by index: the one most like it, by at
    least `REATTACH_SIMILARITY`. Each found face is one detached face's at most, the
    most alike pairs first."""
    pairs = sorted(
        (
            (-float(d @ f), i, k)
            for i, d in enumerate(detached)
            for k, f in enumerate(found)
            if float(d @ f) >= REATTACH_SIMILARITY
        ),
    )
    taken: dict[int, int] = {}
    used: set[int] = set()
    for _, i, k in pairs:
        if i not in taken and k not in used:
            taken[i] = k
            used.add(k)
    return taken


def _store(session: Session, item_id: int, found: list[Found]) -> bool:
    """Give the item's imported faces the embeddings of those of `found` they match,
    and replace its detected faces with no person by the rest that aren't already a
    face it keeps. Returns whether any of them changed."""
    faces = session.scalars(sa.select(Face).where(Face.item_id == item_id).order_by(Face.id)).all()
    imported = [f for f in faces if f.source == FaceSource.IMPORTED]
    replaced = [
        f
        for f in faces
        if f.source == FaceSource.DETECTED and f.person_id is None and f.rejected_at is None
    ]
    staying = [f for f in faces if f not in replaced]

    slots: list[Found | None] = list(found)
    seeded = _reattach(faces, slots)
    found = [f for f in slots if f is not None]
    in_photo = [f for f in found if f.frame_id is None]
    matched = matches([_box(f) for f in imported], [f.box for f in in_photo])
    for r, face in enumerate(imported):
        match = in_photo[matched[r]] if r in matched else None
        score, embedding = (match.score, match.embedding) if match else (None, None)
        if (face.det_score, face.embedding) != (score, embedding):
            face.det_score, face.embedding = score, embedding
            seeded = True

    new = [
        f
        for f in found
        if not any(
            s.frame_id == f.frame_id and _box(s).iou(f.box) >= SAME_FACE_IOU for s in staying
        )
    ]
    if [_found(f) for f in replaced] == new:
        return seeded
    for face in replaced:
        session.delete(face)
    session.add_all(
        Face(
            item_id=item_id,
            frame_id=f.frame_id,
            bbox_x=f.box.x,
            bbox_y=f.box.y,
            bbox_w=f.box.w,
            bbox_h=f.box.h,
            det_score=f.score,
            embedding=f.embedding,
            source=FaceSource.DETECTED,
        )
        for f in new
    )
    return True


def _reattach(faces: Sequence[Face], found: list[Found | None]) -> bool:
    """Give each named face with no frame, in a video, the new face most like it,
    and take that face out of `found` (setting it None). Returns whether any was."""
    detached = [
        f
        for f in faces
        if f.frame_id is None and f.person_id is not None and f.embedding is not None
    ]
    on_frames = [k for k, f in enumerate(found) if f is not None and f.frame_id is not None]
    if not detached or not on_frames:
        return False
    vectors = [from_blob(f.embedding) for f in detached if f.embedding is not None]
    candidates = [found[k] for k in on_frames]
    pairs = reattach(vectors, [from_blob(c.embedding) for c in candidates if c is not None])
    for i, k in pairs.items():
        face, new = detached[i], candidates[k]
        assert new is not None
        face.frame_id = new.frame_id
        face.bbox_x, face.bbox_y, face.bbox_w, face.bbox_h = (
            new.box.x,
            new.box.y,
            new.box.w,
            new.box.h,
        )
        face.det_score, face.embedding = new.score, new.embedding
        found[on_frames[k]] = None
    return bool(pairs)


def _box(face: Face) -> Box:
    return Box(face.bbox_x, face.bbox_y, face.bbox_w, face.bbox_h)


def _found(face: Face) -> Found:
    assert face.det_score is not None and face.embedding is not None
    return Found(face.frame_id, _box(face), face.det_score, face.embedding)


def _sources(
    session: Session, item: Item, photo_dir: Path, derived_dir: Path
) -> list[tuple[int | None, Path]]:
    """The photo, or each of the video's frames in order, with its id."""
    if item.media_type == MediaType.PHOTO:
        return [(None, photo_dir / item.path)]
    frames = session.execute(
        sa.select(ItemFrame.id, ItemFrame.frame_index)
        .where(ItemFrame.item_id == item.id)
        .order_by(ItemFrame.frame_index)
    ).all()
    if not frames:
        raise FacesError(f"item {item.id} is a video with no frames sampled")
    return [(frame_id, frame_path(derived_dir, item.id, index)) for frame_id, index in frames]


def _upright(image: Image.Image) -> Upright:
    full_width = image.width
    image.draft("RGB", (DECODE_LEAST_PX, DECODE_LEAST_PX))  # JPEG only; others in full
    scale = full_width / image.width
    picture = np.asarray(ImageOps.exif_transpose(image).convert("RGB"), dtype=np.uint8)
    return Upright(picture, scale)


def open_upright(path: Path) -> Upright:
    """The picture, upright. A video's frames are upright already."""
    try:
        upright, _ = decode(path, _upright)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as e:
        raise FacesError(f"can't read {path.name}: {e}") from e
    return upright
