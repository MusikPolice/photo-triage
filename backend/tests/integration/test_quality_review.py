"""The quality review queue (plan §6.8 "Review UI", §10 leases): `POST
/api/quality/next` leases the worst flagged item to a reviewer, `POST
/api/quality/{id}/decide` keeps it (queuing the `quality` reviewed marker) or trashes
it, and `POST /api/quality/reviews/{id}/undo` takes the decision back."""

import datetime as dt
import shutil
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from photo_triage.api.quality import queue
from photo_triage.db.models import (
    Item,
    ItemStatus,
    Job,
    MediaType,
    MetadataWrite,
    Quality,
    Review,
    WriteStatus,
)
from photo_triage.files import ExifTool
from photo_triage.flagging import quality_rules
from photo_triage.pipeline import writeback
from photo_triage.settings import Settings

pytestmark = pytest.mark.anyio

SYNTHETIC = Path(__file__).parents[1] / "fixtures" / "synthetic"
AT = dt.datetime(2026, 11, 29, 12, tzinfo=dt.UTC)
ADA, BOB = "reviewer-ada-0001", "reviewer-bob-0002"

GOOD: dict[str, Any] = {
    "blur": 0.9,
    "exposure": 1.0,
    "dark_clipped_fraction": 0.0,
    "bright_clipped_fraction": 0.0,
    "mean_brightness": 0.45,
    "resolution": 0.95,
    "aesthetic": 0.7,
    "junk_label": "screenshot",
    "junk_score": 0.1,
}


class Clock:
    def __init__(self) -> None:
        self.now = AT

    def __call__(self) -> dt.datetime:
        return self.now


@pytest.fixture
def clock(app: FastAPI) -> Clock:
    clock = Clock()
    app.state.clock = clock
    return clock


class Library:
    def __init__(self, engine: Engine, settings: Settings) -> None:
        self.engine = engine
        self.settings = settings
        self.count = 0

    def add(
        self, signals: dict[str, Any] | None = None, *, damaged: bool = False, **quality: Any
    ) -> int:
        """An active item with a file, scored with `GOOD` changed by `quality`, or not
        scored if `signals` is None and nothing's changed."""
        self.count += 1
        relative = f"q/{self.count}.jpg"
        path = self.settings.photo_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(SYNTHETIC / "scenes/scene-01.jpg", path)
        with Session(self.engine) as session, session.begin():
            item = Item(
                content_hash=f"{self.count:064x}",
                path=relative,
                media_type=MediaType.PHOTO,
                file_size_bytes=path.stat().st_size,
                file_mtime_ns=path.stat().st_mtime_ns,
                first_seen_at=AT,
                last_seen_at=AT,
                damaged=damaged,
            )
            session.add(item)
            session.flush()
            if signals is not None or quality:
                session.add(Quality(item_id=item.id, **{**GOOD, **(signals or {}), **quality}))
            return item.id


@pytest.fixture
def lib(migrated: Engine, settings: Settings) -> Library:
    settings.trash_dir.mkdir(exist_ok=True)
    return Library(migrated, settings)


async def next_item(client: AsyncClient, reviewer: str = ADA) -> dict[str, Any]:
    response = await client.post("/api/quality/next", json={"reviewer": reviewer})
    assert response.status_code == 200, response.text
    return response.json()


async def decide(client: AsyncClient, item_id: int, action: str, reviewer: str = ADA) -> Any:
    return await client.post(
        f"/api/quality/{item_id}/decide", json={"reviewer": reviewer, "action": action}
    )


async def undo(client: AsyncClient, review_id: int) -> Any:
    return await client.post(f"/api/quality/reviews/{review_id}/undo")


def reviews(engine: Engine) -> list[tuple[int, str, str, str, bool]]:
    with Session(engine) as session:
        return [
            (r.item_id, r.kind.value, r.decision.value, r.actor, r.undone_at is not None)
            for r in session.scalars(sa.select(Review).order_by(Review.id))
        ]


def writes(engine: Engine) -> list[tuple[int, dict[str, Any], WriteStatus]]:
    with Session(engine) as session:
        return [
            (w.item_id, w.fields, w.status)
            for w in session.scalars(sa.select(MetadataWrite).order_by(MetadataWrite.id))
        ]


# --- The queue -----------------------------------------------------------------------


async def test_the_worst_flagged_item_comes_first_with_its_reasons(
    client: AsyncClient, lib: Library, clock: Clock
) -> None:
    lib.add()  # fine
    lib.add(blur=0.05, aesthetic=0.2)  # low signals, but a composite of 0.42: not flagged
    junk = lib.add(junk_score=0.99, junk_label="receipt")
    lib.add(blur=0.1, exposure=0.2, mean_brightness=0.9, resolution=0.2, aesthetic=0.3)

    found = await next_item(client)

    assert found["remaining"] == 2
    item = found["item"]
    assert item["id"] == junk  # 1 - 0.99 is worse than the other's composite, 0.21
    assert item["quality"]["flagged"] is True
    assert item["quality"]["reasons"] == ["likely receipt"]
    assert item["thumbnail_url"].startswith(f"/api/items/{junk}/thumbnail")
    assert item["view_url"] == f"/api/items/{junk}/view"
    assert found["lease_expires_at"] == "2026-11-29T12:10:00Z"


async def test_items_are_ordered_damaged_first_then_worst(
    client: AsyncClient, lib: Library, migrated: Engine, settings: Settings, clock: Clock
) -> None:
    lib.add()
    poor = lib.add(blur=0.1, exposure=0.2, mean_brightness=0.9, resolution=0.2, aesthetic=0.3)
    junk = lib.add(junk_score=0.75)
    worst = lib.add(blur=0.0, exposure=0.0, mean_brightness=0.9, resolution=0.0, aesthetic=0.0)
    damaged = lib.add(damaged=True)  # not scored yet

    with Session(migrated) as session:
        order = queue(session, quality_rules(settings))

    assert order == [damaged, worst, poor, junk]
    found = await next_item(client)
    assert found["item"]["id"] == damaged
    assert found["item"]["quality"]["reasons"] == ["damaged"]
    assert found["remaining"] == 4


async def test_a_second_reviewer_gets_a_different_item(
    client: AsyncClient, lib: Library, clock: Clock
) -> None:
    first = lib.add(junk_score=0.99)
    second = lib.add(junk_score=0.9)

    assert (await next_item(client, ADA))["item"]["id"] == first
    assert (await next_item(client, BOB))["item"]["id"] == second
    # Each keeps theirs.
    assert (await next_item(client, ADA))["item"]["id"] == first
    nobody = await next_item(client, "reviewer-cy-00003")
    assert (nobody["item"], nobody["remaining"]) == (None, 2)


async def test_an_expired_lease_frees_the_item(
    client: AsyncClient, lib: Library, clock: Clock
) -> None:
    only = lib.add(junk_score=0.99)
    await next_item(client, ADA)
    assert (await next_item(client, BOB))["item"] is None

    clock.now = AT + dt.timedelta(minutes=10)

    assert (await next_item(client, BOB))["item"]["id"] == only


async def test_leaving_the_page_releases_the_item(
    client: AsyncClient, lib: Library, clock: Clock
) -> None:
    only = lib.add(junk_score=0.99)
    await next_item(client, ADA)

    response = await client.post(f"/api/quality/{only}/release", json={"reviewer": BOB})
    assert response.status_code == 204
    assert (await next_item(client, BOB))["item"] is None  # not Bob's to release

    await client.post(f"/api/quality/{only}/release", json={"reviewer": ADA})
    assert (await next_item(client, BOB))["item"]["id"] == only


async def test_a_file_marked_reviewed_isn_t_queued(
    client: AsyncClient, lib: Library, migrated: Engine, clock: Clock
) -> None:
    marked = lib.add(junk_score=0.99)
    other = lib.add(junk_score=0.9)
    with Session(migrated) as session, session.begin():
        item = session.get(Item, marked)
        assert item is not None
        item.reviewed = ["quality"]

    found = await next_item(client)
    assert (found["item"]["id"], found["remaining"]) == (other, 1)


# --- Decisions -----------------------------------------------------------------------


async def test_keep_records_the_decision_queues_the_marker_and_leaves_the_queue(
    client: AsyncClient, lib: Library, migrated: Engine, clock: Clock
) -> None:
    kept = lib.add(junk_score=0.99)
    with Session(migrated) as session, session.begin():
        item = session.get(Item, kept)
        assert item is not None
        item.reviewed = ["duplicates"]
    await next_item(client)

    response = await decide(client, kept, "keep")

    assert response.status_code == 200, response.text
    assert response.json()["skipped"] == []
    assert reviews(migrated) == [(kept, "quality", "keep", "anonymous", False)]
    assert writes(migrated) == [(kept, {"reviewed": ["duplicates", "quality"]}, WriteStatus.QUEUED)]
    assert (await next_item(client))["item"] is None


async def test_delete_records_the_decision_and_trashes_the_item(
    client: AsyncClient, lib: Library, migrated: Engine, settings: Settings, clock: Clock
) -> None:
    deleted = lib.add(junk_score=0.99)

    response = await decide(client, deleted, "delete")

    assert response.status_code == 200, response.text
    assert reviews(migrated) == [(deleted, "quality", "delete", "anonymous", False)]
    with Session(migrated) as session:
        item = session.get(Item, deleted)
        assert item is not None and item.status == ItemStatus.TRASHED
    assert not (settings.photo_dir / f"q/{lib.count}.jpg").exists()
    assert writes(migrated) == []
    assert (await next_item(client))["item"] is None


async def test_another_reviewer_s_item_can_t_be_decided(
    client: AsyncClient, lib: Library, clock: Clock
) -> None:
    held = lib.add(junk_score=0.99)
    await next_item(client, ADA)
    assert (await decide(client, held, "keep", reviewer=BOB)).status_code == 409
    assert (await decide(client, held, "keep", reviewer=ADA)).status_code == 200


async def test_an_item_not_in_the_queue_can_t_be_decided(
    client: AsyncClient, lib: Library, clock: Clock
) -> None:
    fine = lib.add()
    assert (await decide(client, fine, "delete")).status_code == 404
    assert (await decide(client, 999, "keep")).status_code == 404


# --- Undo ----------------------------------------------------------------------------


async def test_undoing_a_keep_cancels_its_queued_marker_and_requeues_the_item(
    client: AsyncClient, lib: Library, migrated: Engine, clock: Clock
) -> None:
    kept = lib.add(junk_score=0.99)
    review_id = (await decide(client, kept, "keep")).json()["review_id"]

    response = await undo(client, review_id)

    assert response.status_code == 200, response.text
    assert response.json() == {"item_id": kept, "skipped": []}
    assert reviews(migrated) == [(kept, "quality", "keep", "anonymous", True)]
    assert writes(migrated) == []  # cancelled before it was made
    assert (await next_item(client))["item"]["id"] == kept


async def test_undoing_a_delete_restores_the_item(
    client: AsyncClient, lib: Library, migrated: Engine, settings: Settings, clock: Clock
) -> None:
    deleted = lib.add(junk_score=0.99)
    path = settings.photo_dir / f"q/{lib.count}.jpg"
    original = path.read_bytes()
    review_id = (await decide(client, deleted, "delete")).json()["review_id"]

    assert (await undo(client, review_id)).status_code == 200

    assert path.read_bytes() == original
    assert reviews(migrated) == [(deleted, "quality", "delete", "anonymous", True)]
    assert (await next_item(client))["item"]["id"] == deleted


async def test_only_the_last_decision_standing_can_be_undone(
    client: AsyncClient, lib: Library, clock: Clock
) -> None:
    item_id = lib.add(junk_score=0.99)
    first = (await decide(client, item_id, "keep")).json()["review_id"]
    assert (await undo(client, first)).status_code == 200
    assert (await undo(client, first)).status_code == 409  # undone already
    second = (await decide(client, item_id, "keep")).json()["review_id"]
    assert (await undo(client, first)).status_code == 409
    assert (await undo(client, second)).status_code == 200
    assert (await undo(client, 999)).status_code == 404


async def test_with_writes_on_an_undone_keep_leaves_no_marker_in_the_file(
    client: AsyncClient,
    lib: Library,
    migrated: Engine,
    settings: Settings,
    exiftool: ExifTool,
    clock: Clock,
) -> None:
    kept = lib.add(junk_score=0.99)
    path = settings.photo_dir / f"q/{lib.count}.jpg"
    sessions = sessionmaker(migrated)

    def make_writes() -> None:
        writeback.apply(
            sessions, Job(item_id=kept), exiftool, settings.photo_dir, enabled=True, now=AT
        )

    review_id = (await decide(client, kept, "keep")).json()["review_id"]
    make_writes()
    assert writeback.read_fields(exiftool, path)[writeback.Field.REVIEWED] == ["quality"]

    assert (await undo(client, review_id)).status_code == 200
    make_writes()

    assert writeback.read_fields(exiftool, path)[writeback.Field.REVIEWED] == []
    assert [w[2] for w in writes(migrated)] == [WriteStatus.APPLIED, WriteStatus.APPLIED]
    assert (await next_item(client))["item"]["id"] == kept


# --- The queries' plans --------------------------------------------------------------


def test_the_queue_s_queries_use_indexes(migrated: Engine) -> None:
    """The items and their signals are read whole, since whether each is flagged is
    worked out from them; the scan is of `items`, with the signals by primary key.
    The kept items come from a covering index."""
    with migrated.connect() as connection:

        def plan(sql: str) -> str:
            rows = connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}").all()
            return "\n".join(str(row[-1]) for row in rows)

        kept = plan(
            "SELECT item_id FROM reviews WHERE kind = 'quality' AND decision = 'keep' "
            "AND undone_at IS NULL"
        )
        assert "USING COVERING INDEX ix_reviews_kind_decision_undone_at_item_id" in kept
        signals = plan(
            "SELECT items.id, quality.blur FROM items LEFT OUTER JOIN quality "
            "ON quality.item_id = items.id WHERE items.status = 'active'"
        )
        assert "SEARCH quality USING INTEGER PRIMARY KEY" in signals or (
            "SEARCH quality USING PRIMARY KEY" in signals
        ), signals
        lease = plan("SELECT * FROM quality_leases WHERE expires_at > '2026-01-01'")
        assert "SCAN quality_leases" in lease  # a handful of rows: one per reviewer


# --- Tuning the weights and thresholds -----------------------------------------------

DEFAULTS = {
    "weights": {"blur": 0.35, "exposure": 0.2, "resolution": 0.15, "aesthetic": 0.3},
    "quality_threshold": 0.35,
    "junk_threshold": 0.6,
}
STRICT = {**DEFAULTS, "quality_threshold": 0.9}


async def test_the_settings_are_the_defaults_until_saved(
    client: AsyncClient, migrated: Engine
) -> None:
    response = await client.get("/api/quality/settings")

    assert response.status_code == 200
    assert response.json() == {
        "in_force": DEFAULTS,
        "defaults": DEFAULTS,
        "saved_by": None,
        "saved_at": None,
    }


async def test_saved_settings_are_in_force_with_the_actor_and_reset_goes_back(
    client: AsyncClient, migrated: Engine, clock: Clock
) -> None:
    saved = await client.put("/api/quality/settings", json=STRICT)

    assert saved.status_code == 200, saved.text
    assert saved.json() == {
        "in_force": STRICT,
        "defaults": DEFAULTS,
        "saved_by": "anonymous",
        "saved_at": "2026-11-29T12:00:00Z",
    }
    assert (await client.get("/api/quality/settings")).json()["in_force"] == STRICT

    reset = await client.delete("/api/quality/settings")

    assert reset.status_code == 200
    assert reset.json()["in_force"] == DEFAULTS
    assert reset.json()["saved_by"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"quality_threshold": 1.5},
        {"junk_threshold": -0.1},
        {"weights": {"blur": -1, "exposure": 0.2, "resolution": 0.15, "aesthetic": 0.3}},
        {"weights": {"blur": 0, "exposure": 0, "resolution": 0, "aesthetic": 1}},
        {"weights": {"blur": 0.35, "exposure": 0.2, "resolution": 0.15}},
    ],
)
async def test_invalid_settings_are_refused(
    client: AsyncClient, migrated: Engine, change: dict[str, Any]
) -> None:
    response = await client.put("/api/quality/settings", json={**DEFAULTS, **change})

    assert response.status_code == 422
    assert (await client.get("/api/quality/settings")).json()["saved_by"] is None


async def test_after_a_save_the_queue_and_the_item_api_flag_by_the_saved_values(
    client: AsyncClient, lib: Library, clock: Clock
) -> None:
    middling = lib.add(blur=0.5, aesthetic=0.4)  # a composite of 0.64
    assert (await next_item(client))["remaining"] == 0

    await client.put("/api/quality/settings", json=STRICT)

    found = await next_item(client)
    assert found["remaining"] == 1
    assert found["item"]["id"] == middling
    item = (await client.get(f"/api/items/{middling}")).json()
    assert item["quality"]["flagged"] is True
    assert item["quality"]["reasons"] == ["low aesthetic score"]

    await client.delete("/api/quality/settings")

    assert (await next_item(client))["remaining"] == 0
    assert (await client.get(f"/api/items/{middling}")).json()["quality"]["flagged"] is False


def preview_query(tuning: dict[str, Any]) -> dict[str, Any]:
    return {
        **tuning["weights"],
        "quality_threshold": tuning["quality_threshold"],
        "junk_threshold": tuning["junk_threshold"],
    }


async def test_the_preview_counts_what_candidate_values_would_flag_by_reason(
    client: AsyncClient, lib: Library, clock: Clock
) -> None:
    lib.add({})  # a composite of 0.87: flagged only by the strict values
    lib.add(blur=0.5, aesthetic=0.4)  # 0.64: the same
    lib.add(junk_score=0.99, junk_label="receipt")
    lib.add(junk_score=0.95, junk_label="receipt", blur=0.1)
    lib.add(junk_score=0.99, junk_label="screenshot")
    lib.add(damaged=True)  # not scored yet: kept, so it isn't counted
    await decide(client, (await next_item(client))["item"]["id"], "keep")

    default = await client.get("/api/quality/preview", params=preview_query(DEFAULTS))
    strict = await client.get("/api/quality/preview", params=preview_query(STRICT))

    assert default.status_code == 200, default.text
    assert default.json() == {
        "flagged": 3,
        "reasons": [
            {"reason": "likely receipt", "count": 2},
            {"reason": "likely screenshot", "count": 1},
            {"reason": "blurry", "count": 1},
        ],
    }
    assert strict.json()["flagged"] == 5
    assert {"reason": "low aesthetic score", "count": 1} in strict.json()["reasons"]
    # Nothing was saved.
    assert (await client.get("/api/quality/settings")).json()["saved_by"] is None


async def test_the_preview_refuses_invalid_values(client: AsyncClient, migrated: Engine) -> None:
    zero = {**DEFAULTS, "weights": {"blur": 0, "exposure": 0, "resolution": 0, "aesthetic": 1}}
    response = await client.get("/api/quality/preview", params=preview_query(zero))
    assert response.status_code == 422
    response = await client.get(
        "/api/quality/preview", params={**preview_query(DEFAULTS), "quality_threshold": 2}
    )
    assert response.status_code == 422
