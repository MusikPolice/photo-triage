"""The labelling API (plan §6.9 step 3): cluster cards, people, the actions on them
with their actor (plan §10), and face crops."""

import dataclasses
import datetime as dt
import io
from pathlib import Path

import numpy as np
import pytest
import sqlalchemy as sa
from PIL import Image
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient
from test_embeddings import Pipeline

from photo_triage.api import faces as faces_api
from photo_triage.api.app import create_app
from photo_triage.api.deps import ANONYMOUS
from photo_triage.db.models import (
    Face,
    FaceAssignment,
    FaceCluster,
    FaceSource,
    Item,
    MediaType,
    Person,
)
from photo_triage.files import ExifTool
from photo_triage.pipeline import face_crops
from photo_triage.pipeline.embed import to_blob
from photo_triage.pipeline.face_clusters import cluster
from photo_triage.pipeline.regions import Box
from photo_triage.settings import Settings
from photo_triage.worker.queue import Stage
from photo_triage.worker.stages import item_stages

NOW = dt.datetime(2026, 12, 25, 12, tzinfo=dt.UTC)


@pytest.fixture
def client(migrated: Engine, settings: Settings) -> TestClient:
    settings.photo_dir.mkdir(exist_ok=True)
    return TestClient(create_app(settings))


def _vector(seed: int) -> bytes:
    v = np.random.default_rng(seed).normal(size=512)
    return to_blob((v / np.linalg.norm(v)).astype(np.float32))


def _alike(engine: Engine, face_ids: list[int], seed: int = 0) -> None:
    """Give the faces vectors around one centre, about 0.3 alike to each other: as
    alike as a person's photos over the years, more than `COHESION`."""
    rng = np.random.default_rng(seed)
    centre = rng.normal(size=512)
    centre /= np.linalg.norm(centre)
    with Session(engine) as session, session.begin():
        for face_id in face_ids:
            noise = rng.normal(size=512)
            v = centre + 1.5 * noise / np.linalg.norm(noise)
            session.execute(
                sa.update(Face)
                .where(Face.id == face_id)
                .values(embedding=to_blob((v / np.linalg.norm(v)).astype(np.float32)))
            )


def _card(engine: Engine, size: int, scores: list[float] | None = None) -> tuple[int, list[int]]:
    """A cluster of `size` faces, one photo each, scored `scores` (0.9 if not given)."""
    with Session(engine) as session, session.begin():
        made = FaceCluster(created_at=NOW)
        session.add(made)
        session.flush()
        start = session.scalar(sa.select(sa.func.count()).select_from(Item)) or 0
        ids: list[int] = []
        for n in range(size):
            item = Item(
                content_hash=f"{start + n:064x}",
                path=f"photos/{start + n}.jpg",
                media_type=MediaType.PHOTO,
                file_size_bytes=1,
                file_mtime_ns=0,
                first_seen_at=NOW,
                last_seen_at=NOW,
            )
            session.add(item)
            session.flush()
            face = Face(
                item_id=item.id,
                cluster_id=made.id,
                bbox_x=0.4,
                bbox_y=0.3,
                bbox_w=0.2,
                bbox_h=0.2,
                det_score=(scores or [0.9] * size)[n],
                embedding=_vector(start + n),
                source=FaceSource.DETECTED,
            )
            session.add(face)
            session.flush()
            ids.append(face.id)
        return made.id, ids


def _face(engine: Engine, face_id: int) -> Face:
    with Session(engine) as session:
        face = session.get(Face, face_id)
        assert face is not None
        return face


def test_cards_are_the_unnamed_clusters_largest_first(client: TestClient, migrated: Engine) -> None:
    small, _ = _card(migrated, 1)
    big, big_faces = _card(migrated, 5, scores=[0.6, 0.95, 0.7, 0.99, 0.8])
    middle, middle_faces = _card(migrated, 3)
    named, _ = _card(migrated, 4)
    with Session(migrated) as session, session.begin():
        person = Person(name="Tony", created_at=NOW, actor="test")
        session.add(person)
        session.flush()
        session.execute(
            sa.update(FaceCluster).where(FaceCluster.id == named).values(person_id=person.id)
        )
        session.execute(sa.update(Face).where(Face.cluster_id == named).values(person_id=person.id))
        # A face marked "not a face" doesn't count.
        session.execute(sa.update(Face).where(Face.id == middle_faces[0]).values(rejected_at=NOW))

    body = client.get("/api/faces/clusters", params={"faces": 3}).json()

    assert body["total"] == 3
    assert [(c["id"], c["size"]) for c in body["clusters"]] == [(big, 5), (middle, 2), (small, 1)]
    # Best detected first.
    assert body["clusters"][0]["face_ids"] == [big_faces[3], big_faces[1], big_faces[4]]
    assert body["clusters"][1]["face_ids"] == middle_faces[1:]

    page = client.get("/api/faces/clusters", params={"offset": 1, "limit": 1}).json()
    assert [c["id"] for c in page["clusters"]] == [middle] and page["total"] == 3
    rest = client.get(f"/api/faces/clusters/{big}/faces", params={"offset": 3}).json()
    assert rest == [big_faces[2], big_faces[0]]


def test_the_card_query_is_covered_by_an_index(migrated: Engine) -> None:
    sizes = faces_api._sizes()  # pyright: ignore[reportPrivateUsage]
    query = sa.select(sizes.c.id, sizes.c.size).order_by(sizes.c.size.desc())
    sql = str(query.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))
    with Session(migrated) as session:
        plan = " ".join(row[-1] for row in session.execute(sa.text(f"EXPLAIN QUERY PLAN {sql}")))
    assert "USING COVERING INDEX ix_faces_person_id_rejected_at_cluster_id_item_id" in plan, plan


def test_naming_a_card_gives_it_and_its_faces_the_person(
    client: TestClient, migrated: Engine
) -> None:
    card, faces = _card(migrated, 3)
    response = client.post(f"/api/faces/clusters/{card}/name", json={"name": "  Tony  "})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["name"], body["faces"]) == ("Tony", 3)

    with Session(migrated) as session:
        person = session.get(Person, body["person_id"])
        named = session.get(FaceCluster, card)
        assert person is not None and named is not None
        assert (person.name, person.actor, person.ignored) == ("Tony", ANONYMOUS, False)
        assert named.person_id == person.id
    for face_id in faces:
        face = _face(migrated, face_id)
        assert (face.person_id, face.assigned_by, face.actor) == (
            person.id,
            FaceAssignment.CLUSTER,
            ANONYMOUS,
        )
    assert client.get("/api/faces/clusters").json()["total"] == 0
    assert client.post(f"/api/faces/clusters/{card}/name", json={"name": "Sam"}).status_code == 409

    # Naming another card after the same person, in other case, joins them.
    other, _ = _card(migrated, 2)
    again = client.post(f"/api/faces/clusters/{other}/name", json={"name": "tony"}).json()
    assert again["person_id"] == person.id
    assert client.get("/api/people").json() == [
        {"id": person.id, "name": "Tony", "face_count": 5, "recognised": True}
    ]


def test_people_are_listed_by_name_for_autocomplete(client: TestClient, migrated: Engine) -> None:
    for name in ("sam", "Alex", "Sally", "100%"):
        card, _ = _card(migrated, 1)
        client.post(f"/api/faces/clusters/{card}/name", json={"name": name})
    assert [p["name"] for p in client.get("/api/people").json()] == ["100%", "Alex", "Sally", "sam"]
    assert [p["name"] for p in client.get("/api/people", params={"q": "SA"}).json()] == [
        "Sally",
        "sam",
    ]
    # The wildcard is a letter like any other.
    assert [p["name"] for p in client.get("/api/people", params={"q": "1%"}).json()] == []
    assert [p["name"] for p in client.get("/api/people", params={"q": "100%"}).json()] == ["100%"]


def test_merging_moves_the_faces_into_the_largest_card(
    client: TestClient, migrated: Engine
) -> None:
    small, small_faces = _card(migrated, 2)
    big, big_faces = _card(migrated, 4)
    _alike(migrated, small_faces + big_faces)
    response = client.post("/api/faces/clusters/merge", json={"cluster_ids": [small, big]})
    assert response.status_code == 200, response.text
    assert (response.json()["id"], response.json()["size"]) == (big, 6)

    with Session(migrated) as session:
        assert session.get(FaceCluster, small) is None
        merged = session.get(FaceCluster, big)
        assert merged is not None and merged.actor == ANONYMOUS
    assert {_face(migrated, f).cluster_id for f in small_faces + big_faces} == {big}

    # Clustering leaves the merge as it is, though its faces are too loosely alike
    # for it to have made it.
    cluster(sessionmaker(migrated), 3, NOW)
    assert {_face(migrated, f).cluster_id for f in small_faces + big_faces} == {big}
    assert client.post("/api/faces/clusters/merge", json={"cluster_ids": [big]}).status_code == 422


def test_splitting_moves_the_faces_into_a_new_card(client: TestClient, migrated: Engine) -> None:
    card, faces = _card(migrated, 5)
    _alike(migrated, faces[:2])
    response = client.post("/api/faces/split", json={"face_ids": faces[:2]})
    assert response.status_code == 200, response.text
    new = response.json()["id"]
    assert response.json()["size"] == 2

    with Session(migrated) as session:
        made = session.get(FaceCluster, new)
        source = session.get(FaceCluster, card)
        assert made is not None and source is not None
        # The card they came from goes back to clustering (#239).
        assert (made.actor, source.actor) == (ANONYMOUS, None)
    cluster(sessionmaker(migrated), 3, NOW)
    after = [_face(migrated, f).cluster_id for f in faces]
    assert after[:2] == [new, new]
    assert new not in after[2:]

    # Faces with a person can't be split out.
    client.post(f"/api/faces/clusters/{after[2]}/name", json={"name": "Tony"})
    assert client.post("/api/faces/split", json={"face_ids": faces[2:3]}).status_code == 409
    assert client.post("/api/faces/split", json={"face_ids": [9999]}).status_code == 404


def test_not_a_face_is_hidden_and_never_clustered(client: TestClient, migrated: Engine) -> None:
    card, faces = _card(migrated, 1)
    other, kept = _card(migrated, 2)
    response = client.post("/api/faces/reject", json={"face_ids": faces + kept[:1]})
    assert response.json() == {"faces": 2}

    rejected = _face(migrated, faces[0])
    assert rejected.rejected_at is not None
    assert (rejected.rejected_by, rejected.cluster_id, rejected.person_id) == (
        ANONYMOUS,
        None,
        None,
    )
    with Session(migrated) as session:
        assert session.get(FaceCluster, card) is None  # nothing left in it
    body = client.get("/api/faces/clusters").json()
    assert [(c["id"], c["size"]) for c in body["clusters"]] == [(other, 1)]

    cluster(sessionmaker(migrated), 3, NOW)
    assert _face(migrated, faces[0]).cluster_id is None
    assert _face(migrated, kept[0]).cluster_id is None


def test_ignoring_a_card_gives_its_faces_to_a_hidden_person(
    client: TestClient, migrated: Engine
) -> None:
    card, faces = _card(migrated, 3)
    response = client.post(f"/api/faces/clusters/{card}/ignore")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["name"], body["faces"]) == (None, 3)

    with Session(migrated) as session:
        person = session.get(Person, body["person_id"])
        assert person is not None
        assert (person.name, person.ignored, person.actor) == (None, True, ANONYMOUS)
    assert {_face(migrated, f).person_id for f in faces} == {person.id}
    assert client.get("/api/faces/clusters").json()["total"] == 0
    assert client.get("/api/people").json() == []
    # Another ignored stranger is another person.
    other, _ = _card(migrated, 1)
    assert client.post(f"/api/faces/clusters/{other}/ignore").json()["person_id"] != person.id


def test_unknown_cards_are_404(client: TestClient) -> None:
    assert client.post("/api/faces/clusters/99/name", json={"name": "Tony"}).status_code == 404
    assert client.post("/api/faces/clusters/99/ignore").status_code == 404
    assert client.get("/api/faces/clusters/99/faces").status_code == 404
    merge = client.post("/api/faces/clusters/merge", json={"cluster_ids": [98, 99]})
    assert merge.status_code == 404
    assert client.get("/api/faces/99/crop").status_code == 404


@pytest.fixture
def pipeline(migrated: Engine, settings: Settings, exiftool: ExifTool) -> Pipeline:
    settings.photo_dir.mkdir(exist_ok=True)
    return Pipeline(migrated, settings, exiftool)


def _first_face(engine: Engine, media_type: MediaType) -> Face:
    with Session(engine) as session:
        face = session.scalar(
            sa.select(Face)
            .join(Item, Item.id == Face.item_id)
            .where(Item.media_type == media_type, Face.source == FaceSource.DETECTED)
            .order_by(Face.id)
        )
        assert face is not None
        return face


@pytest.mark.parametrize("media_type", [MediaType.PHOTO, MediaType.VIDEO])
def test_a_crop_is_cut_once_and_then_served_from_the_cache(
    pipeline: Pipeline,
    library: Path,
    settings: Settings,
    media_type: MediaType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline.run()
    face = _first_face(pipeline.engine, media_type)
    client = TestClient(create_app(settings))

    first = client.get(f"/api/faces/{face.id}/crop")
    assert first.status_code == 200, first.text
    assert first.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(first.content)) as image:
        assert image.size == (face_crops.CROP_PX, face_crops.CROP_PX)

    def no_cutting(*_: object) -> bytes:
        raise AssertionError("cut again")

    monkeypatch.setattr(face_crops, "cut", no_cutting)
    second = client.get(f"/api/faces/{face.id}/crop")
    assert second.content == first.content
    unchanged = client.get(
        f"/api/faces/{face.id}/crop", headers={"If-None-Match": second.headers["etag"]}
    )
    assert unchanged.status_code == 304
    assert list((settings.derived_dir / face_crops.CROPS_FOLDER).iterdir()) == [
        face_crops.crop_path(
            settings.derived_dir,
            face.id,
            Box(face.bbox_x, face.bbox_y, face.bbox_w, face.bbox_h),
        )
    ]


def test_a_crop_is_the_face_with_a_margin(tmp_path: Path) -> None:
    # A white square face on black: the crop has it in the middle, a margin of a
    # quarter of its side around it.
    picture = Image.new("RGB", (400, 200))
    picture.paste((255, 255, 255), (100, 50, 180, 130))
    source = tmp_path / "face.png"
    picture.save(source)
    box = Box(100 / 400, 50 / 200, 80 / 400, 80 / 200)

    with Image.open(io.BytesIO(face_crops.cut(source, box))) as crop:
        grey = np.asarray(crop.convert("L"))
    white = np.argwhere(grey > 128)
    side = face_crops.CROP_PX
    # 80 px of face in a 120 px square: 1/6 of the side on each edge.
    assert abs(white.min(axis=0) - side / 6).max() <= 3
    assert abs(white.max(axis=0) - side * 5 / 6).max() <= 3


def test_a_crop_by_the_edge_stays_inside_the_picture() -> None:
    assert face_crops.square(Box(0.0, 0.0, 0.1, 0.2), 400, 200) == (0, 0, 60, 60)
    assert face_crops.square(Box(0.9, 0.8, 0.1, 0.2), 400, 200) == (340, 140, 400, 200)


def test_a_face_marked_not_a_face_isn_t_found_again(pipeline: Pipeline, library: Path) -> None:
    pipeline.run()
    face = _first_face(pipeline.engine, MediaType.PHOTO)
    client = TestClient(create_app(pipeline.settings))
    assert client.post("/api/faces/reject", json={"face_ids": [face.id]}).status_code == 200

    pipeline.later()
    stage = item_stages(pipeline.settings)[Stage.FACES]
    pipeline.configure(
        pipeline.settings, faces=dataclasses.replace(stage, code_version=stage.code_version + 1)
    )
    pipeline.worker.reconcile()
    pipeline.worker.drain()

    with Session(pipeline.engine) as session:
        kept = session.scalars(sa.select(Face).where(Face.item_id == face.item_id)).all()
    # The same face is found, overlaps the rejected one, and isn't stored again.
    assert [(f.id, f.rejected_at is not None) for f in kept] == [(face.id, True)]
