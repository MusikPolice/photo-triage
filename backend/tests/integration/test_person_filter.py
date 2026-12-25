"""People on the map (plan §6.4 "Filters", §6.5 step 1): the items a set of people
are all in, a search whose words name someone filtered to them, and an item's
people in the lightbox."""

import datetime as dt

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from test_search import Encoder, search
from vectors import Library, unit

from photo_triage.api.faces import people_in_query
from photo_triage.db.models import Face, FaceSource, Item, ItemStatus, Person

pytestmark = pytest.mark.anyio

NOW = dt.datetime(2026, 12, 25, tzinfo=dt.UTC)


def _person(engine: Engine, name: str | None, *, ignored: bool = False) -> int:
    with Session(engine) as session, session.begin():
        person = Person(name=name, ignored=ignored, created_at=NOW, actor="test")
        session.add(person)
        session.flush()
        return person.id


def _face(engine: Engine, item_id: int, person_id: int, *, rejected: bool = False) -> None:
    with Session(engine) as session, session.begin():
        session.add(
            Face(
                item_id=item_id,
                person_id=person_id,
                bbox_x=0.4,
                bbox_y=0.3,
                bbox_w=0.2,
                bbox_h=0.2,
                source=FaceSource.DETECTED,
                rejected_at=NOW if rejected else None,
            )
        )


async def _items(client: AsyncClient, *person_ids: int) -> list[int]:
    response = await client.get("/api/people/items", params={"ids": list(person_ids)})
    assert response.status_code == 200, response.text
    return response.json()["item_ids"]


@pytest.mark.usefixtures("fresh")
async def test_the_items_every_chosen_person_is_in(
    client: AsyncClient, lib: Library, migrated: Engine
) -> None:
    alex, sam = _person(migrated, "Alex"), _person(migrated, "Sam")
    both, alex_only, sam_only, rejected, trashed = (lib.add(unit(1)) for _ in range(5))
    for item in (both, alex_only, trashed):
        _face(migrated, item, alex)
    for item in (both, sam_only):
        _face(migrated, item, sam)
    _face(migrated, rejected, alex, rejected=True)
    with Session(migrated) as session, session.begin():
        session.execute(sa.update(Item).where(Item.id == trashed).values(status=ItemStatus.TRASHED))
    # A second face of Alex in one photo counts once.
    _face(migrated, alex_only, alex)

    assert await _items(client, alex) == [both, alex_only]
    assert await _items(client, alex, sam) == [both]
    assert await _items(client, sam, alex, sam) == [both]


def test_the_person_items_query_is_covered_by_an_index(migrated: Engine) -> None:
    # `items_with_people`'s scan of faces; it joins items by primary key.
    statement = (
        sa.select(Face.item_id)
        .where(Face.person_id.in_([1, 2]), Face.rejected_at.is_(None))
        .group_by(Face.item_id)
    )
    sql = str(statement.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))
    with Session(migrated) as session:
        plan = " ".join(r[-1] for r in session.execute(sa.text(f"EXPLAIN QUERY PLAN {sql}")))
    assert "COVERING INDEX ix_faces_person_id_rejected_at_cluster_id_item_id" in plan, plan


def test_names_are_found_in_a_query(migrated: Engine) -> None:
    alex = _person(migrated, "Alex")
    ada = _person(migrated, "Ada Lovelace")
    _person(migrated, "Adam Smith")
    _person(migrated, "Sam Rivera")
    _person(migrated, "Sam Jones")
    _person(migrated, None, ignored=True)
    with Session(migrated) as session:

        def found(query: str) -> tuple[list[int], str]:
            people, rest = people_in_query(session, query)
            return [p.id for p in people], rest

        assert found("alex beach") == ([alex], "beach")
        assert found("ÁLEX at the beach") == ([alex], "at the beach")
        assert found("ada lovelace and alex") == ([ada, alex], "and")
        # A first name alone names the one person it starts the name of...
        assert found("ada") == ([ada], "")
        # ...but not when two people's names start with it.
        assert found("sam at sea") == ([], "sam at sea")
        assert found("a sunny day") == ([], "a sunny day")
        assert found("alexander") == ([], "alexander")


@pytest.mark.usefixtures("fresh")
async def test_a_search_naming_someone_filters_to_them_and_ranks_by_the_rest(
    client: AsyncClient, lib: Library, migrated: Engine, app: FastAPI
) -> None:
    encoder = Encoder({"beach": unit(1, 0), "alex beach": unit(0, 1)})
    app.state.text_encoder = encoder
    alex = _person(migrated, "Alex")
    beachy = lib.add(unit(1, 0.1))
    indoors = lib.add(unit(0, 1))  # far from "beach", but Alex is in it
    not_alex = lib.add(unit(1, 0))  # the best beach, without Alex
    for item in (indoors, beachy):
        _face(migrated, item, alex)

    found = await search(client, "Alex beach")

    assert found["people"] == [{"id": alex, "name": "Alex"}]
    assert found["text"] == "beach"
    assert encoder.texts == ["beach"]
    # Every item of Alex's, ranked by "beach"; the beach without Alex isn't one.
    assert [m["id"] for m in found["matches"]] == [beachy, indoors]
    assert not_alex not in [m["id"] for m in found["matches"]]


@pytest.mark.usefixtures("fresh")
async def test_a_search_of_a_name_alone_needs_no_model(
    client: AsyncClient, lib: Library, migrated: Engine, app: FastAPI
) -> None:
    app.state.text_encoder = Encoder({})  # would fail on any text
    alex = _person(migrated, "Alex")
    items = [lib.add(unit(1)) for _ in range(3)]
    for item in items[:2]:
        _face(migrated, item, alex)

    found = await search(client, "alex")

    assert [m["id"] for m in found["matches"]] == items[:2]
    assert (found["people"], found["text"]) == ([{"id": alex, "name": "Alex"}], "")


@pytest.mark.usefixtures("fresh")
async def test_a_word_naming_nobody_is_searched_as_before(
    client: AsyncClient, lib: Library, migrated: Engine, app: FastAPI
) -> None:
    app.state.text_encoder = Encoder({"sunset": unit(1, 0)}, floor=0.5)
    _person(migrated, "Alex")
    match = lib.add(unit(1, 0))
    lib.add(unit(0, 1))

    found = await search(client, "sunset")

    assert [m["id"] for m in found["matches"]] == [match]
    assert (found["people"], found["text"]) == ([], "sunset")


async def test_the_lightbox_lists_an_item_s_people(
    client: AsyncClient, lib: Library, migrated: Engine
) -> None:
    item = lib.add(unit(1))
    zoe, bo = _person(migrated, "zoe"), _person(migrated, "Bo")
    stranger = _person(migrated, None, ignored=True)
    for person in (zoe, bo, stranger, zoe):
        _face(migrated, item, person)
    gone = _person(migrated, "Gone")
    _face(migrated, item, gone, rejected=True)

    body = (await client.get(f"/api/items/{item}")).json()

    assert body["people"] == [{"id": bo, "name": "Bo"}, {"id": zoe, "name": "zoe"}]
