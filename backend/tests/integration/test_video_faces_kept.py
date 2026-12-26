"""A video's named faces kept when its frames are sampled again (#216): detached with
the old frames, each takes the new frame's face most like it, keeping its person;
one no new face is like enough stays with no frame. Unnamed faces are found again,
and photos aren't touched."""

import shutil
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pytest
import sqlalchemy as sa
from numpy.typing import NDArray
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.testclient import TestClient
from test_embeddings import START, Pipeline

from photo_triage.api.app import create_app
from photo_triage.db.models import Face, FaceAssignment, Item, ItemFrame, Person
from photo_triage.files import ExifTool
from photo_triage.ml.faces import DetectedFace, FakeFaces, Picture, Vectors
from photo_triage.pipeline.thumbnails import Thumbnail, thumbnail_path
from photo_triage.settings import Settings

SYNTHETIC = Path(__file__).parents[1] / "fixtures" / "synthetic"
VIDEO = "video/clip.mp4"
PHOTO = "scenes/scene-01.jpg"


class Constant(FakeFaces):
    """The fake's faces, each with the same vector: one person on every frame."""

    def __init__(self, axis: int) -> None:
        super().__init__()
        self.axis = axis

    def embed(self, picture: Picture, faces: Sequence[DetectedFace]) -> Vectors:
        vectors = np.zeros((len(faces), self.dim), np.float32)
        vectors[:, self.axis] = 1.0
        return vectors


@pytest.fixture
def pipeline(migrated: Engine, settings: Settings, exiftool: ExifTool) -> Pipeline:
    for name in (VIDEO, PHOTO):
        path = settings.photo_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(SYNTHETIC / name, path)
    made = Pipeline(migrated, settings, exiftool)
    made.configure(settings, face_model=Constant(0))
    made.run()
    return made


def _item(engine: Engine, path: str) -> int:
    with Session(engine) as session:
        return session.scalars(sa.select(Item.id).where(Item.path == path)).one()


def _faces(engine: Engine, item_id: int) -> list[Face]:
    with Session(engine) as session:
        return list(
            session.scalars(sa.select(Face).where(Face.item_id == item_id).order_by(Face.id))
        )


def _frames(engine: Engine, item_id: int) -> set[int]:
    with Session(engine) as session:
        return set(session.scalars(sa.select(ItemFrame.id).where(ItemFrame.item_id == item_id)))


def _name_a_video_face(engine: Engine) -> int:
    video = _item(engine, VIDEO)
    with Session(engine) as session, session.begin():
        person = Person(name="Ada", created_at=START, actor="test")
        session.add(person)
        session.flush()
        face = session.scalars(sa.select(Face).where(Face.item_id == video)).first()
        assert face is not None and face.frame_id is not None
        face.person_id = person.id
        face.assigned_by = FaceAssignment.MANUAL
        face.actor = "ada"
        return face.id


def _sample_again(pipeline: Pipeline, model: FakeFaces) -> None:
    """Fewer frames per video, so every video's frames are sampled again."""
    pipeline.later()
    pipeline.configure(
        pipeline.settings.model_copy(update={"video_sample_frames": 3}), face_model=model
    )
    pipeline.worker.reconcile()
    pipeline.worker.drain()


def test_a_named_video_face_is_on_a_new_frame_after_sampling_again(
    pipeline: Pipeline,
) -> None:
    named = _name_a_video_face(pipeline.engine)
    video = _item(pipeline.engine, VIDEO)
    assert len(_frames(pipeline.engine, video)) == 5

    _sample_again(pipeline, Constant(0))

    # (SQLite reuses the old frames' ids, so the count tells them apart.)
    new_frames = _frames(pipeline.engine, video)
    assert len(new_frames) == 3
    faces = _faces(pipeline.engine, video)
    # Recognition gives the other faces Ada too, the fake's vectors being alike;
    # the face named by hand is the one kept.
    [kept] = [f for f in faces if f.assigned_by == FaceAssignment.MANUAL]
    # The same face, by id, with its person and how it got it, on a new frame.
    assert kept.id == named
    assert kept.frame_id in new_frames
    assert (kept.assigned_by, kept.actor) == (FaceAssignment.MANUAL, "ada")
    # One face a frame: the new face it took isn't stored twice, and the unnamed
    # ones were found again on the other new frames.
    assert sorted(f.frame_id for f in faces) == sorted(new_frames)  # pyright: ignore[reportArgumentType]


def test_a_named_video_face_nothing_matches_keeps_its_person_with_no_frame(
    pipeline: Pipeline, settings: Settings
) -> None:
    named = _name_a_video_face(pipeline.engine)
    video = _item(pipeline.engine, VIDEO)
    [before] = [f for f in _faces(pipeline.engine, video) if f.id == named]

    # A detector whose faces are all someone else's.
    _sample_again(pipeline, Constant(1))

    faces = _faces(pipeline.engine, video)
    [kept] = [f for f in faces if f.id == named]
    assert kept.frame_id is None
    assert (kept.person_id, kept.assigned_by, kept.embedding) == (
        before.person_id,
        FaceAssignment.MANUAL,
        before.embedding,
    )
    # Every new frame's face is stored as found.
    assert len([f for f in faces if f.frame_id is not None]) == 3

    # Its crop is the video's thumbnail, having no frame of its own.
    client = TestClient(create_app(settings))
    response = client.get(f"/api/faces/{named}/crop")
    assert response.status_code == 200, response.text
    thumbnail = thumbnail_path(settings.derived_dir, video, Thumbnail.LARGE)
    assert response.content == thumbnail.read_bytes()


def test_a_photo_s_faces_are_left_as_they_were(pipeline: Pipeline) -> None:
    photo = _item(pipeline.engine, PHOTO)
    before = [(f.id, f.embedding) for f in _faces(pipeline.engine, photo)]

    _sample_again(pipeline, Constant(0))

    assert [(f.id, f.embedding) for f in _faces(pipeline.engine, photo)] == before
    assert before


def test_reattaching_is_one_to_one_by_similarity() -> None:
    from photo_triage.pipeline.faces import REATTACH_SIMILARITY, reattach

    def unit(*weights: float) -> NDArray[np.float32]:
        v = np.zeros(8, np.float32)
        v[: len(weights)] = weights
        return v / np.linalg.norm(v)

    a, b = unit(1, 0), unit(0, 1)
    found = [unit(0.1, 1), unit(1, 0.05), unit(1, 0.2), unit(0, 0, 1)]
    # Each takes the face most like it; the third, less like a, is no one's.
    assert reattach([a, b], found) == {0: 1, 1: 0}
    # Two detached faces never take one found face: the more alike pair wins.
    assert reattach([unit(1, 0.3), a], [unit(1, 0)]) == {1: 0}
    # Below the similarity, nothing.
    assert float(a @ unit(1, 1.5)) < REATTACH_SIMILARITY < float(a @ unit(1, 1.2))
    assert reattach([a], [unit(1, 1.5)]) == {}
    assert reattach([a], [unit(1, 1.2)]) == {0: 0}
