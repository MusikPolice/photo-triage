"""Writing people and face regions to the files (plan §6.9, §6.10), with writes on,
on temp copies of the fixtures: names, keywords and regions written when a face is
named, taken out when it's cleared, other tools' regions and keywords kept, one
write per file, and the labels back from the files after the database is lost."""

import datetime as dt
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.testclient import TestClient
from test_embeddings import Pipeline

from photo_triage.api.app import create_app
from photo_triage.db.engine import DB_FILENAME
from photo_triage.db.models import (
    Face,
    FaceCluster,
    FaceSource,
    Item,
    Job,
    JobStatus,
    MediaType,
    MetadataWrite,
    Person,
    WriteStatus,
)
from photo_triage.files import ExifTool
from photo_triage.pipeline import people_writes
from photo_triage.pipeline.metadata import values
from photo_triage.pipeline.regions import PEOPLE_TAG, REGION_TAG, Box, named_regions
from photo_triage.settings import Settings
from photo_triage.worker.queue import JobQueue, Stage

SYNTHETIC = Path(__file__).parents[1] / "fixtures" / "synthetic"
FILES = ("scenes/scene-01.jpg", "heic/scene.heic", "video/clip.mp4", "orientation/rotated-90.jpg")
NOW = dt.datetime(2026, 12, 25, 12, tzinfo=dt.UTC)


def _copy(settings: Settings, *names: str) -> None:
    for name in names:
        path = settings.photo_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(SYNTHETIC / name, path)


@pytest.fixture
def writing(settings: Settings) -> Settings:
    settings.photo_dir.mkdir(exist_ok=True)
    return settings.model_copy(update={"exif_writes_enabled": True})


def _read(exiftool: ExifTool, path: Path) -> dict[str, Any]:
    return exiftool.read(
        path, [PEOPLE_TAG, REGION_TAG, "XMP-dc:Subject", "IPTC:Keywords", "Orientation"]
    )


def _people(tags: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for value in values(tags, PEOPLE_TAG):
        found += value if isinstance(value, list) else [value]
    return found


def _subject(tags: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for value in values(tags, "XMP-dc:Subject"):
        found += value if isinstance(value, list) else [value]
    return found


def _region_list(tags: dict[str, Any]) -> list[dict[str, Any]]:
    infos = values(tags, REGION_TAG)
    if not infos:
        return []
    listed = infos[0].get("RegionList", [])
    return listed if isinstance(listed, list) else [listed]


def _cluster_of(engine: Engine, path: str) -> int:
    with Session(engine) as session:
        cluster_id = session.scalar(
            sa.select(Face.cluster_id)
            .join(Item, Item.id == Face.item_id)
            .where(Item.path == path, Face.source == FaceSource.DETECTED)
        )
        assert cluster_id is not None
        return cluster_id


def _face_box(engine: Engine, path: str) -> Box:
    with Session(engine) as session:
        face = session.scalars(
            sa.select(Face)
            .join(Item, Item.id == Face.item_id)
            .where(Item.path == path, Face.person_id.is_not(None))
        ).first()
        assert face is not None
        return Box(face.bbox_x, face.bbox_y, face.bbox_w, face.bbox_h)


def _close(a: Box, b: Box, within: float) -> bool:
    pairs = zip((a.x, a.y, a.w, a.h), (b.x, b.y, b.w, b.h), strict=True)
    return all(abs(p - q) <= within for p, q in pairs)


def test_naming_writes_names_keywords_and_regions_and_clearing_takes_them_out(
    migrated: Engine, writing: Settings, exiftool: ExifTool
) -> None:
    _copy(writing, *FILES)
    pipeline = Pipeline(migrated, writing, exiftool)
    pipeline.run()
    client = TestClient(create_app(writing))
    for n, path in enumerate(FILES):
        response = client.post(
            f"/api/faces/clusters/{_cluster_of(migrated, path)}/name", json={"name": f"Ada {n}"}
        )
        assert response.status_code == 200, response.text
    pipeline.worker.drain()

    for n, path in enumerate(FILES):
        tags = _read(exiftool, writing.photo_dir / path)
        assert _people(tags) == [f"Ada {n}"], path
        assert f"Ada {n}" in _subject(tags), path
        if path.endswith(".mp4"):
            assert _region_list(tags) == [], path  # a video's faces are on frames
            continue
        # The region read back, turned upright, is the face's box within 0.5%.
        orientation = tags.get("EXIF:IFD0:Orientation")
        assert (orientation == 6) == path.startswith("orientation/"), path
        [region] = named_regions(values(tags, REGION_TAG), orientation)
        assert region.name == f"Ada {n}"
        assert _close(region.box, _face_box(migrated, path), 0.005), path
    with Session(migrated) as session:
        statuses = set(session.scalars(sa.select(MetadataWrite.status)))
    assert statuses == {WriteStatus.APPLIED}

    # "Not a face" on the photo's face clears its name, keyword and region.
    with Session(migrated) as session:
        face_id = session.scalar(
            sa.select(Face.id)
            .join(Item, Item.id == Face.item_id)
            .where(Item.path == FILES[0], Face.person_id.is_not(None))
        )
    assert client.post("/api/faces/reject", json={"face_ids": [face_id]}).status_code == 200
    pipeline.worker.drain()
    tags = _read(exiftool, writing.photo_dir / FILES[0])
    assert _people(tags) == []
    assert "Ada 0" not in _subject(tags)
    assert _region_list(tags) == []


def test_renaming_rewrites_the_name(
    migrated: Engine, writing: Settings, exiftool: ExifTool
) -> None:
    _copy(writing, FILES[0])
    pipeline = Pipeline(migrated, writing, exiftool)
    pipeline.run()
    client = TestClient(create_app(writing))
    client.post(f"/api/faces/clusters/{_cluster_of(migrated, FILES[0])}/name", json={"name": "Ada"})
    pipeline.worker.drain()

    # A rename (the People page's, later) queues the write with the old name dropped.
    with Session(migrated) as session, session.begin():
        person = session.scalars(sa.select(Person).where(Person.name == "Ada")).one()
        person.name = "Ada Lovelace"
        item_id = session.scalars(sa.select(Item.id).where(Item.path == FILES[0])).one()
        people_writes.queue_people_writes(
            session,
            JobQueue(lambda: NOW),
            [item_id],
            dropped={item_id: ["Ada"]},
            actor="t",
            now=NOW,
        )
    pipeline.worker.drain()

    tags = _read(exiftool, writing.photo_dir / FILES[0])
    assert _people(tags) == ["Ada Lovelace"]
    assert "Ada" not in _subject(tags) and "Ada Lovelace" in _subject(tags)
    assert [r["Name"] for r in _region_list(tags)] == ["Ada Lovelace"]


def test_other_tools_regions_names_and_keywords_survive(
    migrated: Engine, writing: Settings, exiftool: ExifTool
) -> None:
    _copy(writing, FILES[0])
    path = writing.photo_dir / FILES[0]
    # A camera's unnamed face and focus regions, a name another tool listed, and a
    # keyword, already in the file.
    subprocess.run(
        [
            "exiftool",
            "-q",
            "-overwrite_original",
            "-XMP-mwg-rs:RegionInfo={AppliedToDimensions={W=640,H=480,Unit=pixel},RegionList=["
            "{Area={X=0.1,Y=0.1,W=0.05,H=0.05,Unit=normalized},Type=Face},"
            "{Area={X=0.9,Y=0.9,W=0.1,H=0.1,Unit=normalized},Type=Focus}]}",
            "-XMP-iptcExt:PersonInImage=Someone Else",
            "-XMP-dc:Subject=beach",
            str(path),
        ],
        check=True,
    )
    pipeline = Pipeline(migrated, writing, exiftool)
    pipeline.run()
    client = TestClient(create_app(writing))
    client.post(f"/api/faces/clusters/{_cluster_of(migrated, FILES[0])}/name", json={"name": "Ada"})
    pipeline.worker.drain()

    tags = _read(exiftool, path)
    assert sorted(_people(tags)) == ["Ada", "Someone Else"]
    assert {"beach", "Ada"} <= set(_subject(tags))
    regions = _region_list(tags)
    assert [(r.get("Type"), r.get("Name")) for r in regions] == [
        ("Face", None),
        ("Focus", None),
        ("Face", "Ada"),
    ]
    assert regions[0]["Area"] == {"X": 0.1, "Y": 0.1, "W": 0.05, "H": 0.05, "Unit": "normalized"}
    assert values(tags, REGION_TAG)[0]["AppliedToDimensions"] == {
        "W": 640,
        "H": 480,
        "Unit": "pixel",
    }


def test_naming_50_faces_across_30_files_queues_30_writes(
    migrated: Engine, writing: Settings
) -> None:
    with Session(migrated) as session, session.begin():
        cluster = FaceCluster(created_at=NOW)
        session.add(cluster)
        session.flush()
        for n in range(30):
            item = Item(
                content_hash=f"{n:064x}",
                path=f"photos/{n}.jpg",
                media_type=MediaType.PHOTO,
                file_size_bytes=1,
                file_mtime_ns=0,
                first_seen_at=NOW,
                last_seen_at=NOW,
                width=640,
                height=480,
            )
            session.add(item)
            session.flush()
            for k in range(2 if n < 20 else 1):  # 20 files with two faces, 10 with one
                session.add(
                    Face(
                        item_id=item.id,
                        cluster_id=cluster.id,
                        bbox_x=0.1 + 0.5 * k,
                        bbox_y=0.2,
                        bbox_w=0.2,
                        bbox_h=0.3,
                        source=FaceSource.DETECTED,
                    )
                )
        cluster_id = cluster.id
    client = TestClient(create_app(writing))

    body = client.post(f"/api/faces/clusters/{cluster_id}/name", json={"name": "Ada"}).json()

    assert body["faces"] == 50
    with Session(migrated) as session:
        writes = session.scalars(sa.select(MetadataWrite)).all()
        jobs = session.scalars(
            sa.select(Job).where(Job.stage == Stage.METADATA_WRITE, Job.status == JobStatus.PENDING)
        ).all()
    assert len(writes) == 30 and len({w.item_id for w in writes}) == 30
    assert len(jobs) == 30
    two = next(w for w in writes if w.item_id == 1)
    assert two.fields["people"] == ["Ada"] and len(two.fields["regions"]) == 2


def test_rebuilding_the_database_after_writes_restores_people_and_labels(
    migrated: Engine, alembic_cfg: Config, writing: Settings, exiftool: ExifTool
) -> None:
    _copy(writing, FILES[0], FILES[3])
    pipeline = Pipeline(migrated, writing, exiftool)
    pipeline.run()
    client = TestClient(create_app(writing))
    for n, path in enumerate((FILES[0], FILES[3])):
        client.post(
            f"/api/faces/clusters/{_cluster_of(migrated, path)}/name", json={"name": f"P{n}"}
        )
    pipeline.worker.drain()

    def labels(engine: Engine) -> set[tuple[str, str | None, bool]]:
        with Session(engine) as session:
            rows = session.execute(
                sa.select(Item.path, Person.name, Face.embedding)
                .join(Face, Face.item_id == Item.id)
                .join(Person, Person.id == Face.person_id)
            ).all()
        return {(path, name, embedding is not None) for path, name, embedding in rows}

    before = labels(migrated)
    assert before == {(FILES[0], "P0", True), (FILES[3], "P1", True)}

    migrated.dispose()
    for leftover in writing.data_dir.glob(f"{DB_FILENAME}*"):
        leftover.unlink()
    command.upgrade(alembic_cfg, "head")
    Pipeline(migrated, writing, exiftool).run()

    # Each name comes back on the face found under its region, embedding and all.
    assert labels(migrated) == before
