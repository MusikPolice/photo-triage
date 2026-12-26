"""People on the map, part two (plan §6.4): colouring by person, and assigning a
person to the lasso's items."""

import datetime as dt

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.testclient import TestClient

from photo_triage.api.app import create_app
from photo_triage.api.deps import ANONYMOUS
from photo_triage.db.models import (
    Face,
    FaceAssignment,
    FaceSource,
    Item,
    Job,
    MediaType,
    MetadataWrite,
    Person,
)
from photo_triage.settings import Settings
from photo_triage.worker.queue import Stage

NOW = dt.datetime(2026, 12, 26, tzinfo=dt.UTC)


class Library:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.n = 0

    def person(self, name: str | None = None, *, ignored: bool = False) -> int:
        with Session(self.engine) as session, session.begin():
            person = Person(name=name, ignored=ignored, created_at=NOW, actor="test")
            session.add(person)
            session.flush()
            return person.id

    def item(self, *people: int | None) -> int:
        """A photo with a face for each of `people` (None: an unassigned face)."""
        self.n += 1
        with Session(self.engine) as session, session.begin():
            item = Item(
                content_hash=f"{self.n:064x}",
                path=f"photos/{self.n}.jpg",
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
            for n, person in enumerate(people):
                session.add(
                    Face(
                        item_id=item.id,
                        person_id=person,
                        assigned_by=FaceAssignment.MANUAL if person else None,
                        bbox_x=0.1 + 0.3 * n,
                        bbox_y=0.2,
                        bbox_w=0.2,
                        bbox_h=0.2,
                        source=FaceSource.DETECTED,
                    )
                )
            return item.id


@pytest.fixture
def lib(migrated: Engine) -> Library:
    return Library(migrated)


@pytest.fixture
def client(migrated: Engine, settings: Settings) -> TestClient:
    settings.photo_dir.mkdir(exist_ok=True)
    return TestClient(create_app(settings))


def test_the_map_is_coloured_by_the_people_in_the_most_items(
    lib: Library, client: TestClient
) -> None:
    ada, bo, cy, di = (lib.person(n) for n in ("Ada", "Bo", "Cy", "Di"))
    stranger = lib.person(ignored=True)
    ada_only = [lib.item(ada) for _ in range(3)]
    more_bo = lib.item(ada, bo, bo)  # two faces of Bo, one of Ada: Bo's
    even = lib.item(ada, bo)  # one each: Ada's, who's in more items
    cy_item = lib.item(cy)
    di_item = lib.item(di)  # Di is in as many items as Cy, but came after
    lib.item(stranger, stranger, stranger, stranger)

    body = client.get("/api/people/colouring").json()

    assert [(p["name"], p["face_count"]) for p in body["people"]] == [
        ("Ada", 5),
        ("Bo", 2),
        ("Cy", 1),
    ]
    coloured = dict(zip(body["item_ids"], body["person_ids"], strict=True))
    assert coloured == {
        **dict.fromkeys(ada_only, ada),
        more_bo: bo,
        even: ada,
        cy_item: cy,
    }
    assert di_item not in coloured


def test_the_lasso_assigns_a_person_to_items_with_one_face_to_name(
    lib: Library, client: TestClient, migrated: Engine
) -> None:
    ada = lib.person("Ada")
    bo = lib.person("Bo")
    one = lib.item(None)
    one_and_named = lib.item(bo, None)  # Bo's face doesn't count: one to name
    none = lib.item(bo)
    two = lib.item(None, None)

    response = client.post(
        "/api/faces/assign", json={"item_ids": [one, one_and_named, none, two], "person_id": ada}
    )

    body = response.json()
    assert body["assigned"] == [one, one_and_named]
    assert body["skipped"] == [
        {"id": none, "reason": "no face to name"},
        {"id": two, "reason": "2 faces to name, not one"},
    ]
    with Session(migrated) as session:
        given = session.execute(
            sa.select(Face.item_id, Face.assigned_by, Face.actor).where(Face.person_id == ada)
        ).all()
        writes = {w.item_id for w in session.scalars(sa.select(MetadataWrite))}
        recognize = session.scalar(
            sa.select(sa.func.count()).select_from(Job).where(Job.stage == Stage.RECOGNIZE)
        )
    assert sorted(given) == sorted(
        [(one, FaceAssignment.MANUAL, ANONYMOUS), (one_and_named, FaceAssignment.MANUAL, ANONYMOUS)]
    )
    assert writes == {one, one_and_named}
    assert recognize == 1
    unknown = client.post("/api/faces/assign", json={"item_ids": [one], "person_id": 999})
    assert unknown.status_code == 404
