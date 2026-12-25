"""The `faces` stage over the tier-1 fixtures, with the fake face model (plan §6.9
step 1): every item looked at once, after CLIP, a video on each of its frames, and
looked at again only when it's due, keeping the faces it doesn't own."""

import dataclasses
import datetime as dt
from pathlib import Path

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from test_embeddings import START, SUPPORTED, Pipeline

from photo_triage.api.app import create_app
from photo_triage.db.models import (
    Face,
    FaceAssignment,
    FaceSource,
    Item,
    ItemFrame,
    Job,
    JobStatus,
    MediaType,
    Person,
)
from photo_triage.files import ExifTool
from photo_triage.ml import FakeClip
from photo_triage.ml.faces import DetectedFace, FakeFaces, Picture
from photo_triage.settings import Settings
from photo_triage.worker.__main__ import main
from photo_triage.worker.queue import Stage
from photo_triage.worker.stages import item_stages


@pytest.fixture
def pipeline(migrated: Engine, settings: Settings, exiftool: ExifTool) -> Pipeline:
    settings.photo_dir.mkdir(exist_ok=True)
    return Pipeline(migrated, settings, exiftool)


def _faces(engine: Engine) -> dict[int, list[Face]]:
    """Each item's faces, by item id, in the order they were stored."""
    found: dict[int, list[Face]] = {}
    with Session(engine) as session:
        for face in session.scalars(sa.select(Face).order_by(Face.id)):
            found.setdefault(face.item_id, []).append(face)
    return found


def _fields(face: Face) -> tuple[object, ...]:
    return tuple(getattr(face, c.key) for c in sa.inspect(Face).columns)


class Shifted(FakeFaces):
    """The fake's faces, a little to the right: a different detector's boxes."""

    def detect(self, picture: Picture) -> list[DetectedFace]:
        return [
            dataclasses.replace(f, left=f.left + f.width / 10, right=f.right + f.width / 10)
            for f in super().detect(picture)
        ]


def test_worker_once_finds_faces_in_every_supported_item(
    migrated: Engine, settings: Settings, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("PHOTO_DIR", "TRASH_DIR", "DATA_DIR", "MODELS_DIR"):
        monkeypatch.setenv(name, str(getattr(settings, name.lower())))

    assert main(["scan"]) == 0
    assert main(["--once"], clip=FakeClip(), faces=FakeFaces()) == 0

    with Session(migrated) as session:
        active = set(session.scalars(sa.select(Item.id).where(Item.content_hash.is_not(None))))
        done = set(
            session.scalars(
                sa.select(Job.item_id).where(Job.stage == Stage.FACES, Job.status == JobStatus.DONE)
            )
        )
        frames = {frame.id: frame.item_id for frame in session.scalars(sa.select(ItemFrame))}
        videos = set(session.scalars(sa.select(Item.id).where(Item.media_type == MediaType.VIDEO)))
        named = session.scalars(
            sa.select(Item.id).where(Item.path == "metadata/face-region.jpg")
        ).one()
    assert len(active) == SUPPORTED
    assert done == active
    faces = _faces(migrated)
    # One fixture names a face in its metadata, away from where the fake finds one.
    imported = [f for f in faces[named] if f.source == FaceSource.IMPORTED]
    assert len(imported) == 1 and imported[0].embedding is None
    faces[named] = [f for f in faces[named] if f not in imported]
    # The fake finds one face in each photo and in each of a video's frames.
    assert set(faces) == active
    for item_id, found in faces.items():
        for face in found:
            assert face.source == FaceSource.DETECTED
            assert face.det_score is not None and face.embedding is not None
            assert len(face.embedding) == 512 * 4
            assert (face.person_id, face.assigned_by) == (None, None)
            assert face.cluster_id is not None  # clustered once all were found
            assert 0 <= face.bbox_x <= 1 and 0 < face.bbox_w <= 1
        if item_id in videos:
            assert sorted(f.frame_id for f in found) == sorted(  # pyright: ignore[reportArgumentType]
                frame for frame, owner in frames.items() if owner == item_id
            )
        else:
            assert [f.frame_id for f in found] == [None]
    assert videos


def test_each_item_is_looked_at_after_its_clip_job(pipeline: Pipeline, library: Path) -> None:
    pipeline.run()
    clip, faces = pipeline.jobs(Stage.CLIP), pipeline.jobs(Stage.FACES)
    assert set(faces) == set(clip)
    for item_id, job in faces.items():
        clipped_at = clip[item_id].finished_at
        assert job.started_at is not None and clipped_at is not None
        assert job.started_at >= clipped_at


def test_faces_under_the_minimum_size_are_dropped(
    pipeline: Pipeline, settings: Settings, library: Path
) -> None:
    # The fake's faces are 30% of the short side, at most a few hundred pixels.
    pipeline.configure(settings.model_copy(update={"face_min_size": 2000}))
    pipeline.run()
    assert len(pipeline.jobs(Stage.FACES)) == SUPPORTED
    # Only the face a fixture names in its metadata, which isn't detected.
    faces = [f for fs in _faces(pipeline.engine).values() for f in fs]
    assert [f.source for f in faces] == [FaceSource.IMPORTED]


def test_looking_again_at_the_same_pictures_changes_nothing(
    pipeline: Pipeline, library: Path
) -> None:
    pipeline.run()
    before = {i: [_fields(f) for f in fs] for i, fs in _faces(pipeline.engine).items()}
    pipeline.later()
    stage = item_stages(pipeline.settings)[Stage.FACES]
    bumped = dataclasses.replace(stage, code_version=stage.code_version + 1)

    pipeline.configure(pipeline.settings, faces=bumped)
    assert pipeline.worker.reconcile() == {
        **dict.fromkeys(pipeline.stages, 0),
        Stage.FACES: SUPPORTED,
    }
    pipeline.worker.drain()

    jobs = pipeline.jobs(Stage.FACES)
    assert {j.stage_version for j in jobs.values()} == {bumped.version}
    assert {j.output_changed_at for j in jobs.values()} == {START}
    # The same rows, ids and all.
    assert {i: [_fields(f) for f in fs] for i, fs in _faces(pipeline.engine).items()} == before


def test_looking_again_replaces_detected_faces_but_keeps_imported_and_named_ones(
    pipeline: Pipeline, library: Path
) -> None:
    pipeline.run()
    items = pipeline.items()
    named_item = items["scenes/scene-01.jpg"].id
    imported_item = items["scenes/scene-02.jpg"].id
    with pipeline.sessions.begin() as session:
        person = Person(name="Tony", created_at=START, actor="test")
        session.add(person)
        session.flush()
        [named] = session.scalars(sa.select(Face).where(Face.item_id == named_item)).all()
        named.person_id = person.id
        named.assigned_by = FaceAssignment.MANUAL
        named.actor = "test"
        session.flush()
        named_id = named.id
        # A region read from the file, elsewhere in the picture.
        session.add(
            Face(
                item_id=imported_item,
                bbox_x=0.0,
                bbox_y=0.7,
                bbox_w=0.1,
                bbox_h=0.1,
                source=FaceSource.IMPORTED,
            )
        )
    kept = {
        f.id: _fields(f)
        for fs in _faces(pipeline.engine).values()
        for f in fs
        if f.person_id is not None or f.source == FaceSource.IMPORTED
    }
    old = {f.id for fs in _faces(pipeline.engine).values() for f in fs} - kept.keys()

    # Bumping the version makes every item due; the new detector moves every box.
    pipeline.later()
    stage = item_stages(pipeline.settings)[Stage.FACES]
    pipeline.configure(
        pipeline.settings,
        faces=dataclasses.replace(stage, code_version=stage.code_version + 1),
        face_model=Shifted(),
    )
    pipeline.worker.reconcile()
    pipeline.worker.drain()

    after = _faces(pipeline.engine)
    by_id = {f.id: f for fs in after.values() for f in fs}
    # The named and imported faces are as they were.
    assert {i: _fields(by_id[i]) for i in kept} == kept
    # The named face is found again, a little to the right: it's the same face, so
    # it isn't stored twice.
    assert [f.id for f in after[named_item]] == [named_id]
    # The imported region doesn't overlap the face found, so both are there.
    assert [f.source for f in after[imported_item]] == [FaceSource.IMPORTED, FaceSource.DETECTED]
    # Every other detected face is replaced.
    assert old.isdisjoint(by_id)
    assert len(by_id) == SUPPORTED + 1 + sum(  # one per photo, the import, video frames
        len(fs) - 1 for i, fs in after.items() if i not in (named_item, imported_item)
    )
    # The named face's item has nothing new: its detected faces haven't changed.
    changed = {i: j.output_changed_at for i, j in pipeline.jobs(Stage.FACES).items()}
    assert changed.pop(named_item) == START
    assert set(changed.values()) == {START + dt.timedelta(days=1)}


def test_without_the_models_each_job_fails_saying_where_they_should_be(
    pipeline: Pipeline, settings: Settings, library: Path
) -> None:
    pipeline.configure(settings, face_model=None)
    pipeline.run()

    parked = pipeline.jobs(Stage.FACES, JobStatus.PARKED)
    assert len(parked) == SUPPORTED
    for job in parked.values():
        assert job.last_error is not None
        assert f"No InsightFace det_10g.onnx or w600k_r50.onnx in {settings.models_dir}" in (
            job.last_error
        )


def test_the_version_names_the_models_and_settings(settings: Settings) -> None:
    assert item_stages(settings)[Stage.FACES].version == "1+buffalo_l, 40px, score 0.5"
    fake = settings.model_copy(
        update={"worker_fake_clip": True, "face_min_size": 60, "face_detection_threshold": 0.65}
    )
    assert item_stages(fake)[Stage.FACES].version == "1+fake, 60px, score 0.65"


@pytest.mark.anyio
async def test_the_activity_page_counts_the_faces_stage(
    pipeline: Pipeline, settings: Settings, library: Path
) -> None:
    pipeline.run()
    transport = ASGITransport(app=create_app(settings))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        body = (await client.get("/api/activity")).json()

    [faces] = [row for row in body["stages"] if row["stage"] == "faces"]
    assert faces["kind"] == "item"
    assert (faces["done"], faces["total"], faces["errored"]) == (SUPPORTED, SUPPORTED, 0)
