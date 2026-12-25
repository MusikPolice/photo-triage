"""Named face regions in the files, imported as labelled faces (plan §6.9 step 1):
read by the metadata read, matched by the `faces` stage to the detected face under
each, and made again from the files when the database is lost (plan §4)."""

import dataclasses
import shutil
import subprocess
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from test_embeddings import START, Pipeline

from photo_triage.db.engine import DB_FILENAME
from photo_triage.db.models import Face, FaceAssignment, FaceSource, Item, Person
from photo_triage.files import ExifTool
from photo_triage.ml.faces import FakeFaces
from photo_triage.pipeline.embed import to_blob
from photo_triage.pipeline.faces import normalised, open_upright
from photo_triage.pipeline.metadata import IMPORT_ACTOR
from photo_triage.pipeline.regions import Box, upright
from photo_triage.settings import Settings
from photo_triage.worker.queue import Stage
from photo_triage.worker.stages import item_stages

SYNTHETIC = Path(__file__).parents[1] / "fixtures" / "synthetic"
WHITSON = "faces/whitson-2007.jpg"
UNDO_TURN = {1: 1, 6: 8}
"""The orientation that turns a picture back, as stored."""

Snapshot = dict[str, list[tuple[str | None, FaceSource, Box, bool]]]


@pytest.fixture
def pipeline(migrated: Engine, settings: Settings, exiftool: ExifTool) -> Pipeline:
    settings.photo_dir.mkdir(exist_ok=True)
    return Pipeline(migrated, settings, exiftool)


def _copy(settings: Settings, name: str) -> Path:
    path = settings.photo_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(SYNTHETIC / name, path)
    return path


def _exiftool(path: Path, *args: str) -> None:
    subprocess.run(["exiftool", "-q", "-overwrite_original", *args, str(path)], check=True)


def _write_regions(path: Path, regions: list[tuple[str, Box]], orientation: int = 1) -> None:
    """Name `regions`, boxes in the upright picture, in `path`'s metadata as an MWG
    region list would have them: centred, in the picture as stored."""
    areas = []
    for name, box in regions:
        stored = upright(box, UNDO_TURN[orientation])
        x, y = stored.x + stored.w / 2, stored.y + stored.h / 2
        areas.append(
            f"{{Area={{X={x},Y={y},W={stored.w},H={stored.h},Unit=normalized}},"
            f"Name={name},Type=Face}}"
        )
    _exiftool(
        path,
        f"-XMP-mwg-rs:RegionInfo={{RegionList=[{','.join(areas)}]}}",
        *(f"-XMP-iptcExt:PersonInImage={name}" for name, _ in regions),
    )


def _the_fakes_face(path: Path) -> tuple[Box, bytes]:
    """Where `FakeFaces` finds the face in `path`, and its embedding."""
    picture = open_upright(path).picture
    model = FakeFaces()
    [face] = model.detect(picture)
    [vector] = model.embed(picture, [face])
    return normalised(face, picture.shape[1], picture.shape[0]), to_blob(vector)


def _grown(box: Box, by: float) -> Box:
    """`box`, `by` of its size bigger each way: a region drawn by hand."""
    return Box(box.x - box.w * by / 2, box.y - box.h * by / 2, box.w * (1 + by), box.h * (1 + by))


def _close(a: Box, b: Box) -> bool:
    pairs = zip((a.x, a.y, a.w, a.h), (b.x, b.y, b.w, b.h), strict=True)
    return all(abs(p - q) < 1e-6 for p, q in pairs)


def _faces(pipeline: Pipeline, path: str) -> list[Face]:
    item_id = pipeline.items()[path].id
    with pipeline.sessions() as session:
        return list(
            session.scalars(sa.select(Face).where(Face.item_id == item_id).order_by(Face.id))
        )


def _snapshot(engine: Engine) -> Snapshot:
    """Each item's faces, by path: the person's name, the source, the box and
    whether it has an embedding, in a stable order."""
    found: Snapshot = {}
    with Session(engine) as session:
        rows = session.execute(
            sa.select(Item.path, Person.name, Face)
            .join(Face, Face.item_id == Item.id)
            .outerjoin(Person, Person.id == Face.person_id)
        )
        for path, name, face in rows:
            box = Box(face.bbox_x, face.bbox_y, face.bbox_w, face.bbox_h)
            found.setdefault(path, []).append((name, face.source, box, face.embedding is not None))
    return {path: sorted(faces, key=repr) for path, faces in found.items()}


def test_the_fixtures_region_and_name_are_read(pipeline: Pipeline, settings: Settings) -> None:
    _copy(settings, "metadata/face-region.jpg")
    # The metadata read alone, with no faces found yet.
    pipeline.configure(settings, without=Stage.FACES)
    pipeline.run()

    with pipeline.sessions() as session:
        [person] = session.scalars(sa.select(Person)).all()
    assert (person.name, person.actor, person.created_at) == ("Alex Example", IMPORT_ACTOR, START)
    [face] = _faces(pipeline, "metadata/face-region.jpg")
    assert face.person_id == person.id
    assert (face.source, face.assigned_by, face.actor) == (
        FaceSource.IMPORTED,
        FaceAssignment.MANUAL,
        None,
    )
    assert (face.frame_id, face.det_score, face.embedding) == (None, None, None)
    # The area's centre is at (0.6, 0.425).
    assert _close(
        Box(face.bbox_x, face.bbox_y, face.bbox_w, face.bbox_h), Box(0.5, 0.25, 0.2, 0.35)
    )


@pytest.mark.parametrize("orientation", [1, 6])
def test_a_region_over_a_face_labels_it_and_one_over_none_has_no_embedding(
    pipeline: Pipeline, settings: Settings, orientation: int
) -> None:
    path = _copy(settings, WHITSON)
    if orientation != 1:
        _exiftool(path, f"-Orientation#={orientation}")
    face_box, embedding = _the_fakes_face(path)
    region = _grown(face_box, 0.1)
    nowhere = Box(0.02, 0.02, 0.1, 0.1)
    _write_regions(path, [("Peggy Whitson", region), ("Somebody Else", nowhere)], orientation)

    pipeline.run()

    labelled, unseen = _faces(pipeline, WHITSON)
    with pipeline.sessions() as session:
        people = {i: n for i, n in session.execute(sa.select(Person.id, Person.name))}
    # The face found under the region is the region's: it's stored once, with the
    # region's box and the face's embedding.
    assert people[labelled.person_id] == "Peggy Whitson"  # pyright: ignore[reportArgumentType]
    assert (labelled.source, labelled.assigned_by) == (FaceSource.IMPORTED, FaceAssignment.MANUAL)
    assert _close(Box(labelled.bbox_x, labelled.bbox_y, labelled.bbox_w, labelled.bbox_h), region)
    assert (labelled.embedding, labelled.det_score) == (embedding, 0.9)
    # The other is kept, to show and write back, but isn't recognised from.
    assert people[unseen.person_id] == "Somebody Else"  # pyright: ignore[reportArgumentType]
    assert _close(Box(unseen.bbox_x, unseen.bbox_y, unseen.bbox_w, unseen.bbox_h), nowhere)
    assert (unseen.source, unseen.embedding, unseen.det_score) == (FaceSource.IMPORTED, None, None)


def test_a_region_moved_off_the_face_loses_its_embedding(
    pipeline: Pipeline, settings: Settings
) -> None:
    path = _copy(settings, WHITSON)
    face_box, _ = _the_fakes_face(path)
    _write_regions(path, [("Peggy Whitson", face_box)])
    pipeline.run()
    [face] = _faces(pipeline, WHITSON)
    assert face.embedding is not None

    _write_regions(path, [("Peggy Whitson", Box(0.02, 0.02, 0.1, 0.1))])
    pipeline.later()
    pipeline.run()

    imported, detected = _faces(pipeline, WHITSON)
    assert (imported.source, imported.embedding) == (FaceSource.IMPORTED, None)
    # The face is no one's now, so it's stored as found.
    assert (detected.source, detected.person_id) == (FaceSource.DETECTED, None)
    assert _close(Box(detected.bbox_x, detected.bbox_y, detected.bbox_w, detected.bbox_h), face_box)


def test_reading_the_same_regions_again_leaves_the_faces_as_they_were(
    pipeline: Pipeline, settings: Settings
) -> None:
    path = _copy(settings, WHITSON)
    face_box, _ = _the_fakes_face(path)
    _write_regions(path, [("Peggy Whitson", face_box), ("Somebody Else", Box(0, 0, 0.1, 0.1))])
    _copy(settings, "metadata/face-region.jpg")
    pipeline.run()
    columns = sa.inspect(Face).columns

    def rows() -> list[tuple[object, ...]]:
        with pipeline.sessions() as session:
            faces = session.scalars(sa.select(Face).order_by(Face.id))
            return [tuple(getattr(f, c.key) for c in columns) for f in faces]

    before = rows()
    pipeline.later()
    stage = item_stages(pipeline.settings)[Stage.METADATA_READ]
    pipeline.configure(
        pipeline.settings,
        metadata_read=dataclasses.replace(stage, code_version=stage.code_version + 1),
    )
    pipeline.worker.reconcile()
    pipeline.worker.drain()

    assert rows() == before
    jobs = pipeline.jobs(Stage.METADATA_READ)
    assert {job.output_changed_at for job in jobs.values()} == {START}


def test_rebuilding_the_database_makes_the_same_people_and_labels(
    migrated: Engine, alembic_cfg: Config, settings: Settings, exiftool: ExifTool
) -> None:
    settings.photo_dir.mkdir()
    path = _copy(settings, WHITSON)
    face_box, _ = _the_fakes_face(path)
    _write_regions(path, [("Peggy Whitson", face_box), ("Somebody Else", Box(0, 0, 0.1, 0.1))])
    _copy(settings, "metadata/face-region.jpg")
    _copy(settings, "faces/williams-2004.jpg")  # no regions
    Pipeline(migrated, settings, exiftool).run()
    before = _snapshot(migrated)
    with Session(migrated) as session:
        people = set(session.scalars(sa.select(Person.name)))
    assert people == {"Peggy Whitson", "Somebody Else", "Alex Example"}
    assert [(n, s, e) for n, s, _, e in before[WHITSON]] == [
        ("Peggy Whitson", FaceSource.IMPORTED, True),
        ("Somebody Else", FaceSource.IMPORTED, False),
    ]

    # Lose the database, and build it again from the library.
    migrated.dispose()
    for leftover in settings.data_dir.glob(f"{DB_FILENAME}*"):
        leftover.unlink()
    command.upgrade(alembic_cfg, "head")
    Pipeline(migrated, settings, exiftool).run()

    assert _snapshot(migrated) == before
    with Session(migrated) as session:
        assert set(session.scalars(sa.select(Person.name))) == people
