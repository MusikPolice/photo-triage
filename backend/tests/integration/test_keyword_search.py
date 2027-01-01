"""Keyword search (plan §6.5 steps 2 and 4): the `item_text` index of each item's tags
and newest caption, kept current by triggers, and `GET /api/search` counting a
keyword hit as a match below CLIP's floor and ranking hits up by `KEYWORD_BOOST`."""

import datetime as dt

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from test_search import FLOOR, Encoder, search
from vectors import Library, unit

from photo_triage.api.search import KEYWORD_BOOST
from photo_triage.db.models import Caption, Face, FaceSource, Person, Tag, TagSource

pytestmark = pytest.mark.anyio

NOW = dt.datetime(2027, 1, 1, 12, tzinfo=dt.UTC)


def _tag(engine: Engine, item_id: int, *tags: str, source: TagSource = TagSource.LLM) -> None:
    with Session(engine) as session, session.begin():
        session.add_all(
            Tag(item_id=item_id, source=source, tag=t, model="m", created_at=NOW) for t in tags
        )


def _caption(
    engine: Engine, item_id: int, text: str, model: str = "m", at: dt.datetime = NOW
) -> None:
    with Session(engine) as session, session.begin():
        caption = session.get(Caption, (item_id, model))
        if caption is None:
            session.add(Caption(item_id=item_id, model=model, text=text, created_at=at))
        else:
            caption.text, caption.created_at = text, at


def _indexed(engine: Engine, item_id: int) -> tuple[str, str] | None:
    with engine.connect() as conn:
        row = conn.execute(
            sa.text("SELECT tags, caption FROM item_text WHERE rowid = :id"), {"id": item_id}
        ).one_or_none()
    return None if row is None else (row[0], row[1])


@pytest.fixture
def encoder(app: FastAPI) -> Encoder:
    encoder = Encoder(
        {
            "birthday": unit(1, 0),
            "birthday cake": unit(1, 0),
            "beach": unit(0, 1),
            "Ada": unit(1, 0),
            "Ada birthday": unit(1, 0),
        }
    )
    app.state.text_encoder = encoder
    return encoder


# --- The index ---------------------------------------------------------------------


def test_tags_and_captions_keep_the_index_current(lib: Library, migrated: Engine) -> None:
    item = lib.add(unit(1))
    assert _indexed(migrated, item) is None

    _tag(migrated, item, "beach", source=TagSource.IMPORTED)
    _tag(migrated, item, "sunset")
    _caption(migrated, item, "Kids build a sandcastle.")
    tags, caption = _indexed(migrated, item) or ("", "")
    assert set(tags.split()) == {"beach", "sunset"}
    assert caption == "Kids build a sandcastle."

    # A newer caption, from another model, is the one indexed; an older one isn't.
    _caption(migrated, item, "Two children at the shore.", model="other", at=NOW + dt.timedelta(1))
    _caption(migrated, item, "An old caption.", model="m", at=NOW - dt.timedelta(1))
    assert (_indexed(migrated, item) or ("", ""))[1] == "Two children at the shore."

    with Session(migrated) as session, session.begin():
        session.execute(sa.delete(Tag).where(Tag.item_id == item, Tag.tag == "beach"))
    assert (_indexed(migrated, item) or ("", ""))[0] == "sunset"

    with Session(migrated) as session, session.begin():
        session.execute(sa.delete(Tag).where(Tag.item_id == item))
        session.execute(sa.delete(Caption).where(Caption.item_id == item))
    assert _indexed(migrated, item) is None


@pytest.mark.usefixtures("fresh")
async def test_tags_added_through_the_api_are_indexed(
    client: AsyncClient, lib: Library, migrated: Engine
) -> None:
    item = lib.add(unit(1))
    response = await client.post(
        "/api/tags", json={"item_ids": [item], "tag": "grandma", "action": "add"}
    )
    assert response.status_code == 200, response.text
    assert "grandma" in (_indexed(migrated, item) or ("", ""))[0]

    response = await client.post(
        "/api/tags", json={"item_ids": [item], "tag": "grandma", "action": "remove"}
    )
    assert response.status_code == 200, response.text
    assert _indexed(migrated, item) is None


# --- Search ------------------------------------------------------------------------


@pytest.mark.usefixtures("fresh")
async def test_a_keyword_hit_matches_below_the_floor(
    client: AsyncClient, lib: Library, migrated: Engine, encoder: Encoder
) -> None:
    clip_match = lib.add(unit(1, 0.2))  # 0.98
    tagged = lib.add(unit(0.2, 1))  # 0.2, under the floor
    captioned = lib.add(unit(0, 1))  # 0
    lib.add(unit(0, 1))  # neither
    _tag(migrated, tagged, "birthday")
    _caption(migrated, captioned, "Grandma blows out her birthday candles.")

    found = await search(client, "birthday")

    ids = [m["id"] for m in found["matches"]]
    assert ids == [clip_match, tagged, captioned]
    scores = {m["id"]: m["score"] for m in found["matches"]}
    assert scores[tagged] == pytest.approx(0.196 + KEYWORD_BOOST, abs=0.01)
    assert scores[tagged] < FLOOR  # a match all the same


@pytest.mark.usefixtures("fresh")
async def test_keyword_hits_rank_above_an_equal_clip_score(
    client: AsyncClient, lib: Library, migrated: Engine, encoder: Encoder
) -> None:
    plain = lib.add(unit(1, 0.5))
    tagged = lib.add(unit(1, 0.5))  # the same CLIP score, added after
    half = lib.add(unit(1, 0.5))
    _tag(migrated, tagged, "birthday", "cake")
    _tag(migrated, half, "cake")

    found = await search(client, "birthday cake")

    # Both words, then one of two, then none.
    assert [m["id"] for m in found["matches"]] == [tagged, half, plain]
    scores = [m["score"] for m in found["matches"]]
    assert scores[0] - scores[2] == pytest.approx(KEYWORD_BOOST)
    assert scores[1] - scores[2] == pytest.approx(KEYWORD_BOOST / 2)


@pytest.mark.usefixtures("fresh")
async def test_keywords_are_stemmed_and_accent_blind(
    client: AsyncClient, lib: Library, migrated: Engine, encoder: Encoder
) -> None:
    item = lib.add(unit(0, 1))
    _tag(migrated, item, "birthdays")
    encoder.vectors["café birthday"] = unit(0, 0, 1)
    _tag(migrated, lib.add(unit(0, 1)), "cafe")

    assert item in [m["id"] for m in (await search(client, "birthday"))["matches"]]
    found = await search(client, "café birthday")
    assert len(found["matches"]) == 2


@pytest.mark.usefixtures("fresh")
async def test_a_person_named_still_filters_the_matches(
    client: AsyncClient, lib: Library, migrated: Engine, encoder: Encoder
) -> None:
    with Session(migrated) as session, session.begin():
        ada = Person(name="Ada", created_at=NOW, actor="test")
        session.add(ada)
        session.flush()
        ada_id = ada.id
    with_ada = [lib.add(unit(1, 0.5)) for _ in range(2)]
    without = lib.add(unit(1, 0.5))
    with Session(migrated) as session, session.begin():
        for item in with_ada:
            session.add(
                Face(
                    item_id=item,
                    person_id=ada_id,
                    bbox_x=0.4,
                    bbox_y=0.3,
                    bbox_w=0.2,
                    bbox_h=0.2,
                    source=FaceSource.DETECTED,
                )
            )
    _tag(migrated, with_ada[1], "birthday")
    _tag(migrated, without, "birthday")  # a keyword hit, but not Ada's

    found = await search(client, "Ada birthday")

    assert [p["name"] for p in found["people"]] == ["Ada"]
    # Only Ada's items, the one tagged first.
    assert [m["id"] for m in found["matches"]] == [with_ada[1], with_ada[0]]
