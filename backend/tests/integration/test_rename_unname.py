"""Fixing names (#219): renaming a person, merging into someone with that name, and
un-naming a person or some of their faces, back to the cards to name, with the files
written to match."""

import datetime as dt
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient
from test_embeddings import Pipeline

from photo_triage.api.app import create_app
from photo_triage.api.deps import ANONYMOUS
from photo_triage.db.models import (
    Face,
    FaceAssignment,
    FaceCluster,
    FaceSource,
    Item,
    MediaType,
    MetadataWrite,
    Person,
)
from photo_triage.files import ExifTool
from photo_triage.pipeline.embed import to_blob
from photo_triage.pipeline.face_clusters import cluster
from photo_triage.pipeline.metadata import values
from photo_triage.pipeline.regions import PEOPLE_TAG, REGION_TAG
from photo_triage.settings import Settings

NOW = dt.datetime(2026, 12, 26, tzinfo=dt.UTC)
SYNTHETIC = Path(__file__).parents[1] / "fixtures" / "synthetic"


@pytest.fixture
def client(migrated: Engine, settings: Settings) -> TestClient:
    settings.photo_dir.mkdir(exist_ok=True)
    return TestClient(create_app(settings))


def _named(engine: Engine, name: str, faces: int, start: int = 0) -> tuple[int, list[int]]:
    """A person with `faces` faces, one photo each, in a cluster named after them. Their
    vectors are around one centre, about 0.3 alike to each other, as a person's
    photos over the years are: alike enough to stay a card (`COHESION`), too loosely
    for clustering to have made one."""
    rng = np.random.default_rng(start)
    centre = rng.normal(size=512)
    centre /= np.linalg.norm(centre)
    with Session(engine) as session, session.begin():
        person = Person(name=name, created_at=NOW, actor="test")
        session.add(person)
        session.flush()
        named = FaceCluster(person_id=person.id, created_at=NOW)
        session.add(named)
        session.flush()
        ids: list[int] = []
        for n in range(start, start + faces):
            item = Item(
                content_hash=f"{n:064x}",
                path=f"photos/{n}.jpg",
                media_type=MediaType.PHOTO,
                file_size_bytes=1,
                file_mtime_ns=0,
                first_seen_at=NOW,
                last_seen_at=NOW,
            )
            session.add(item)
            session.flush()
            noise = rng.normal(size=512)
            v = centre + 1.5 * noise / np.linalg.norm(noise)
            face = Face(
                item_id=item.id,
                cluster_id=named.id,
                person_id=person.id,
                assigned_by=FaceAssignment.CLUSTER,
                actor="test",
                bbox_x=0.4,
                bbox_y=0.3,
                bbox_w=0.2,
                bbox_h=0.2,
                det_score=0.9,
                embedding=to_blob((v / np.linalg.norm(v)).astype(np.float32)),
                source=FaceSource.DETECTED,
            )
            session.add(face)
            session.flush()
            ids.append(face.id)
        return person.id, ids


def _people(engine: Engine) -> dict[str, int]:
    with Session(engine) as session:
        rows = session.execute(sa.select(Person.name, Person.id).where(Person.name.is_not(None)))
        return {name: person_id for name, person_id in rows if name is not None}


def _face(engine: Engine, face_id: int) -> Face:
    with Session(engine) as session:
        face = session.get(Face, face_id)
        assert face is not None
        return face


def _writes(engine: Engine) -> list[MetadataWrite]:
    with Session(engine) as session:
        return list(session.scalars(sa.select(MetadataWrite).order_by(MetadataWrite.id)))


def test_a_person_and_their_faces(client: TestClient, migrated: Engine) -> None:
    ada, faces = _named(migrated, "Ada", 3)
    assert client.get(f"/api/people/{ada}").json() == {
        "id": ada,
        "name": "Ada",
        "face_count": 3,
        "recognised": True,
    }
    assert sorted(client.get(f"/api/people/{ada}/faces").json()) == faces
    assert client.get("/api/people/999").status_code == 404


def test_renaming_changes_the_name_and_drops_the_old_one_from_the_files(
    client: TestClient, migrated: Engine
) -> None:
    ada, _ = _named(migrated, "Ada", 3)

    response = client.post(f"/api/people/{ada}/rename", json={"name": "Ada Lovelace"})

    assert response.json() == {"person_id": ada, "name": "Ada Lovelace", "merged": False}
    assert _people(migrated) == {"Ada Lovelace": ada}
    writes = _writes(migrated)
    assert len(writes) == 3 and len({w.item_id for w in writes}) == 3
    for write in writes:
        assert write.fields["people"] == ["Ada Lovelace"]
        assert write.fields["people_dropped"] == ["Ada"]
        assert write.actor == ANONYMOUS
    # Only the case changing is a rename too, but drops nothing.
    client.post(f"/api/people/{ada}/rename", json={"name": "ada lovelace"})
    assert _people(migrated) == {"ada lovelace": ada}


def test_renaming_to_someone_else_s_name_merges_them(client: TestClient, migrated: Engine) -> None:
    typo, typo_faces = _named(migrated, "Adaa", 2)
    ada, ada_faces = _named(migrated, "Ada", 3, start=10)

    response = client.post(f"/api/people/{typo}/rename", json={"name": "ada"})

    assert response.json() == {"person_id": ada, "name": "Ada", "merged": True}
    assert _people(migrated) == {"Ada": ada}
    assert {_face(migrated, f).person_id for f in typo_faces + ada_faces} == {ada}
    with Session(migrated) as session:
        clusters = set(session.scalars(sa.select(FaceCluster.person_id)))
    assert clusters == {ada}
    writes = _writes(migrated)
    assert {w.item_id for w in writes} == {_face(migrated, f).item_id for f in typo_faces}
    assert all(w.fields["people_dropped"] == ["Adaa"] for w in writes)


def test_un_naming_a_person_puts_their_faces_back_as_one_card(
    client: TestClient, migrated: Engine
) -> None:
    ada, faces = _named(migrated, "Ada", 4)

    response = client.post(f"/api/people/{ada}/unname")

    body = response.json()
    assert (body["faces"], body["person_left"]) == (4, False)
    assert _people(migrated) == {}  # no faces left, so the person is gone
    for face_id in faces:
        face = _face(migrated, face_id)
        assert (face.person_id, face.assigned_by, face.actor) == (None, None, None)
        assert face.cluster_id == body["cluster_id"]
    with Session(migrated) as session:
        card = session.get(FaceCluster, body["cluster_id"])
        assert card is not None and (card.person_id, card.actor) == (None, ANONYMOUS)
        assert session.scalar(sa.select(sa.func.count()).select_from(FaceCluster)) == 1
    cards = client.get("/api/faces/clusters").json()["clusters"]
    assert [(c["id"], c["size"]) for c in cards] == [(body["cluster_id"], 4)]
    # Clustering keeps them together as shaped.
    cluster(sessionmaker(migrated), 3, NOW)
    assert {_face(migrated, f).cluster_id for f in faces} == {body["cluster_id"]}
    assert all(w.fields["people_dropped"] == ["Ada"] for w in _writes(migrated))


def test_un_naming_some_faces_keeps_the_rest_named(client: TestClient, migrated: Engine) -> None:
    ada, faces = _named(migrated, "Ada", 4)

    body = client.post("/api/faces/unname", json={"face_ids": faces[:2]}).json()

    assert (body["faces"], body["person_left"]) == (2, True)
    assert [_face(migrated, f).person_id for f in faces] == [None, None, ada, ada]
    assert client.get(f"/api/people/{ada}").json()["face_count"] == 2
    assert {w.item_id for w in _writes(migrated)} == {_face(migrated, f).item_id for f in faces[:2]}
    # A face with no person can't be un-named.
    assert client.post("/api/faces/unname", json={"face_ids": faces[:1]}).status_code == 409


def _read(exiftool: ExifTool, path: Path) -> dict[str, Any]:
    return exiftool.read(path, [PEOPLE_TAG, REGION_TAG, "XMP-dc:Subject"])


def test_with_writes_on_the_file_follows_a_rename_and_an_un_naming(
    migrated: Engine, settings: Settings, exiftool: ExifTool
) -> None:
    name = "scenes/scene-01.jpg"
    (settings.photo_dir / "scenes").mkdir(parents=True)
    shutil.copy(SYNTHETIC / name, settings.photo_dir / name)
    writing = settings.model_copy(update={"exif_writes_enabled": True})
    pipeline = Pipeline(migrated, writing, exiftool)
    pipeline.run()
    client = TestClient(create_app(writing))
    [card] = client.get("/api/faces/clusters").json()["clusters"]
    ada = client.post(f"/api/faces/clusters/{card['id']}/name", json={"name": "Ada"}).json()
    pipeline.worker.drain()

    client.post(f"/api/people/{ada['person_id']}/rename", json={"name": "Ada Lovelace"})
    pipeline.worker.drain()
    tags = _read(exiftool, settings.photo_dir / name)
    assert values(tags, PEOPLE_TAG) == [["Ada Lovelace"]]
    assert "Ada" not in values(tags, "XMP-dc:Subject")[0]
    assert "Ada Lovelace" in values(tags, "XMP-dc:Subject")[0]
    [region] = values(tags, REGION_TAG)[0]["RegionList"]
    assert region["Name"] == "Ada Lovelace"

    client.post(f"/api/people/{ada['person_id']}/unname")
    pipeline.worker.drain()
    tags = _read(exiftool, settings.photo_dir / name)
    assert values(tags, PEOPLE_TAG) == []
    assert values(tags, REGION_TAG) == []
