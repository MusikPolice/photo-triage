"""Cards of background faces hidden from the People page (#238, plan §6.9 step 3):
a card is shown only if its largest face is big enough in its picture for how many
faces it holds. Hidden cards are counted and shown on request, and their faces are
recognised like any others."""

import datetime as dt

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.testclient import TestClient
from test_recognize import Faces, _run, like, unit

from photo_triage.api import faces as faces_api
from photo_triage.api.app import create_app
from photo_triage.db.models import Face, FaceCluster, Item
from photo_triage.pipeline.background_faces import needed_share
from photo_triage.settings import Settings

NOW = dt.datetime(2026, 12, 28, 12, tzinfo=dt.UTC)


@pytest.fixture
def faces(migrated: Engine) -> Faces:
    return Faces(migrated)


@pytest.fixture
def client(migrated: Engine, settings: Settings) -> TestClient:
    settings.photo_dir.mkdir(exist_ok=True)
    return TestClient(create_app(settings))


def _card(faces: Faces, engine: Engine, shares: list[float]) -> int:
    """A card of faces, each in a 4000 by 3000 photo, its shorter side `share` of the
    photo's 3000."""
    with Session(engine) as session, session.begin():
        card = FaceCluster(created_at=NOW)
        session.add(card)
        session.flush()
        card_id = card.id
    for n, share in enumerate(shares):
        face_id = faces.add(like(unit(1), 0.5, 100 + faces.n + n), cluster_id=card_id)
        with Session(engine) as session, session.begin():
            face = session.get(Face, face_id)
            assert face is not None
            face.bbox_w, face.bbox_h = share * 3000 / 4000, share
            session.execute(
                sa.update(Item).where(Item.id == face.item_id).values(width=4000, height=3000)
            )
    return card_id


def test_the_share_needed_falls_as_a_card_holds_more_faces() -> None:
    assert [needed_share(n) for n in (1, 2, 3, 4, 5, 50)] == [0.10, 0.07, 0.05, 0.05, 0.0, 0.0]


def test_cards_of_background_faces_are_hidden_and_counted(
    faces: Faces, migrated: Engine, client: TestClient
) -> None:
    big_single = _card(faces, migrated, [0.12])
    small_single = _card(faces, migrated, [0.06])
    pair = _card(faces, migrated, [0.04, 0.08])  # its largest is enough for two
    small_trio = _card(faces, migrated, [0.03, 0.04, 0.04])
    crowd = _card(faces, migrated, [0.02] * 5)  # often seen: shown, however small

    page = client.get("/api/faces/clusters").json()

    assert sorted(c["id"] for c in page["clusters"]) == sorted([big_single, pair, crowd])
    assert (page["total"], page["hidden"]) == (3, 2)
    everything = client.get("/api/faces/clusters", params={"background": "true"}).json()
    assert sorted(c["id"] for c in everything["clusters"]) == sorted(
        [big_single, small_single, pair, small_trio, crowd]
    )
    assert (everything["total"], everything["hidden"]) == (5, 0)


def test_a_card_whose_picture_size_isn_t_known_is_shown(
    faces: Faces, migrated: Engine, client: TestClient
) -> None:
    with Session(migrated) as session, session.begin():
        card = FaceCluster(created_at=NOW)
        session.add(card)
        session.flush()
        card_id = card.id
    faces.add(unit(2), cluster_id=card_id)  # its item has no width or height

    assert [c["id"] for c in client.get("/api/faces/clusters").json()["clusters"]] == [card_id]


def test_a_hidden_face_is_still_recognised(
    faces: Faces, migrated: Engine, client: TestClient
) -> None:
    ada = faces.person("Ada")
    a = unit(1)
    faces.add(a, ada)
    hidden = _card(faces, migrated, [0.03])  # its face is 0.5 alike to Ada's
    with Session(migrated) as session:
        [face_id] = session.scalars(sa.select(Face.id).where(Face.cluster_id == hidden)).all()
    assert client.get("/api/faces/clusters").json()["hidden"] == 1

    _run(migrated)

    with Session(migrated) as session:
        face = session.get(Face, face_id)
        assert face is not None and face.person_id == ada


def test_the_cards_query_is_covered_by_an_index(migrated: Engine) -> None:
    sizes = faces_api._sizes()  # pyright: ignore[reportPrivateUsage]
    query = sa.select(sizes.c.id).where(faces_api._in_view(sizes))  # pyright: ignore[reportPrivateUsage]
    compiled = str(query.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))
    with Session(migrated) as session:
        plan = " ".join(
            str(r[-1]) for r in session.execute(sa.text(f"EXPLAIN QUERY PLAN {compiled}"))
        )
    # The faces to label by the index, each face's item by its key: no scan of a table.
    assert "SEARCH faces USING INDEX ix_faces_person_id_rejected_at_cluster_id_item_id" in plan
    assert "SEARCH items USING INTEGER PRIMARY KEY" in plan, plan
    assert "SCAN faces" not in plan and "SCAN items" not in plan, plan
