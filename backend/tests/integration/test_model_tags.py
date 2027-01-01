"""The tags the model added, listed and removed in bulk (plan §6.6, #273)."""

import datetime as dt

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from vectors import Library, unit

from photo_triage.db.models import MetadataWrite, Tag, TagRemoval, TagSource

pytestmark = pytest.mark.anyio

NOW = dt.datetime(2027, 1, 1, 12, tzinfo=dt.UTC)


def _tag(engine: Engine, item_id: int, tag: str, source: TagSource = TagSource.LLM) -> None:
    with Session(engine) as session, session.begin():
        session.add(
            Tag(
                item_id=item_id,
                source=source,
                tag=tag,
                model="gemma3:4b" if source == TagSource.LLM else None,
                created_at=NOW,
            )
        )


def _tags(engine: Engine, item_id: int) -> set[tuple[str, TagSource]]:
    with Session(engine) as session:
        rows = session.execute(sa.select(Tag.tag, Tag.source).where(Tag.item_id == item_id))
        return {(tag, source) for tag, source in rows}


def _written(engine: Engine) -> dict[int, list[list[str]]]:
    with Session(engine) as session:
        writes = session.scalars(sa.select(MetadataWrite).order_by(MetadataWrite.id))
        found: dict[int, list[list[str]]] = {}
        for write in writes:
            found.setdefault(write.item_id, []).append(list(write.fields["tags"]))
        return found


@pytest.mark.usefixtures("fresh")
async def test_the_models_tags_are_listed_most_used_first(
    client: AsyncClient, lib: Library, migrated: Engine
) -> None:
    a, b, c = (lib.add(unit(1)) for _ in range(3))
    for item in (a, b, c):
        _tag(migrated, item, "beach")
    for item in (a, b):
        _tag(migrated, item, "sunset")
    _tag(migrated, a, "Boat")
    _tag(migrated, c, "bench", TagSource.IMPORTED)  # not the model's

    listed = (await client.get("/api/model-tags")).json()["tags"]
    assert listed == [
        {"tag": "beach", "items": 3},
        {"tag": "sunset", "items": 2},
        {"tag": "Boat", "items": 1},
    ]
    found = (await client.get("/api/model-tags", params={"q": "B"})).json()["tags"]
    assert [t["tag"] for t in found] == ["beach", "Boat"]


@pytest.mark.usefixtures("fresh")
async def test_removing_a_tag_keeps_it_where_the_file_or_a_person_has_it(
    client: AsyncClient, lib: Library, migrated: Engine
) -> None:
    model_only, in_file, by_person = (lib.add(unit(1)) for _ in range(3))
    for item in (model_only, in_file, by_person):
        _tag(migrated, item, "beach")
        _tag(migrated, item, "dog")
    _tag(migrated, in_file, "beach", TagSource.IMPORTED)
    _tag(migrated, by_person, "beach", TagSource.USER)

    response = await client.post("/api/model-tags/remove", json={"tag": "beach"})

    assert response.status_code == 200, response.text
    assert response.json()["removed"] == 1
    assert response.json()["kept"] == 2
    assert _tags(migrated, model_only) == {("dog", TagSource.LLM)}
    assert ("beach", TagSource.IMPORTED) in _tags(migrated, in_file)
    assert ("beach", TagSource.USER) in _tags(migrated, by_person)
    # Only the item the tag left is written, without it.
    assert _written(migrated) == {model_only: [["dog"]]}
    assert (await client.get("/api/model-tags")).json()["tags"] == [{"tag": "dog", "items": 3}]


@pytest.mark.usefixtures("fresh")
async def test_undo_puts_the_rows_back_and_writes_again(
    client: AsyncClient, lib: Library, migrated: Engine
) -> None:
    a, b = lib.add(unit(1)), lib.add(unit(1))
    for item in (a, b):
        _tag(migrated, item, "beach")
    _tag(migrated, b, "beach", TagSource.IMPORTED)
    removal = (await client.post("/api/model-tags/remove", json={"tag": "beach"})).json()

    response = await client.post(f"/api/model-tags/removals/{removal['removal_id']}/undo")

    assert response.status_code == 200, response.text
    assert response.json() == {"restored": 1}
    assert _tags(migrated, a) == {("beach", TagSource.LLM)}
    assert _tags(migrated, b) == {("beach", TagSource.LLM), ("beach", TagSource.IMPORTED)}
    with Session(migrated) as session:
        restored = session.scalars(sa.select(Tag).where(Tag.item_id == a)).one()
        assert (restored.model, restored.created_at) == ("gemma3:4b", NOW)
        assert session.get_one(TagRemoval, removal["removal_id"]).undone_at is not None
    # Written without it, then with it again.
    assert _written(migrated) == {a: [[], ["beach"]]}

    again = await client.post(f"/api/model-tags/removals/{removal['removal_id']}/undo")
    assert again.status_code == 409


@pytest.mark.usefixtures("fresh")
async def test_removing_a_tag_the_model_never_gave_is_not_found(client: AsyncClient) -> None:
    response = await client.post("/api/model-tags/remove", json={"tag": "nothing"})
    assert response.status_code == 404


def test_listing_and_removing_read_the_source_and_tag_index(migrated: Engine) -> None:
    queries = [
        "SELECT tag, count(*) FROM tags WHERE source = 'LLM' GROUP BY tag",
        "SELECT item_id FROM tags WHERE source = 'LLM' AND tag = 'beach'",
    ]
    with migrated.connect() as conn:
        for sql in queries:
            details = [row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}")]
            assert any("ix_tags_source_tag" in d for d in details), details
