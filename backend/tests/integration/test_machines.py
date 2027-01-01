"""Other machines taking tagging work from the NUC (plan §6.6, #277): keys, leases,
results stored as the stage stores them, pauses, and the Machines list."""

import datetime as dt
import logging
import shutil
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from photo_triage.api.machines import LEASE, hash_key
from photo_triage.db.models import (
    Caption,
    Item,
    Job,
    JobStatus,
    Machine,
    MediaType,
    MetadataWrite,
    Tag,
    TagSource,
)
from photo_triage.settings import Settings
from photo_triage.worker import controls
from photo_triage.worker.queue import PRIORITY, JobQueue, Stage

pytestmark = pytest.mark.anyio

SYNTHETIC = Path(__file__).parents[1] / "fixtures" / "synthetic"
START = dt.datetime(2027, 1, 1, 12, tzinfo=dt.UTC)

ANSWER = {
    "model": "gemma3:4b",
    "response": '{"description": "A red square on a table.", "tags": ["red", "square"]}',
    "done": True,
    "total_duration": 3_000_000_000,
    "load_duration": 100_000_000,
    "prompt_eval_count": 300,
    "prompt_eval_duration": 2_000_000_000,
    "eval_count": 40,
    "eval_duration": 500_000_000,
}


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> dt.datetime:
        return self.now


@pytest.fixture
def clock(app: FastAPI) -> Clock:
    clock = Clock()
    app.state.clock = clock
    return clock


def _photo(engine: Engine, settings: Settings, name: str = "scene.jpg") -> int:
    settings.photo_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(SYNTHETIC / "scenes" / "scene-01.jpg", settings.photo_dir / name)
    with Session(engine) as session, session.begin():
        item = Item(
            content_hash=name.ljust(64, "0")[:64],
            path=name,
            media_type=MediaType.PHOTO,
            file_size_bytes=1,
            file_mtime_ns=0,
            first_seen_at=START,
            last_seen_at=START,
        )
        session.add(item)
        session.flush()
        session.add(
            Job(
                item_id=item.id,
                stage=Stage.LLM_TAG,
                priority=PRIORITY[Stage.LLM_TAG],
                status=JobStatus.PENDING,
                attempts=0,
                enqueued_at=START,
            )
        )
        return item.id


async def _add(client: AsyncClient, name: str = "Desktop") -> dict[str, Any]:
    response = await client.post("/api/machines", json={"name": name})
    assert response.status_code == 200, response.text
    return response.json()


def _auth(machine: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {machine['key']}"}


def _job(engine: Engine, item_id: int) -> Job:
    with Session(engine) as session:
        job = session.scalars(
            sa.select(Job).where(Job.item_id == item_id, Job.stage == Stage.LLM_TAG)
        ).one()
        session.expunge(job)
        return job


# --- Keys ----------------------------------------------------------------------------


@pytest.mark.usefixtures("fresh")
async def test_a_key_is_shown_once_and_stored_only_as_a_hash(
    client: AsyncClient, migrated: Engine
) -> None:
    added = await _add(client)

    assert len(added["key"]) >= 40
    assert added["key"] in added["command"]
    with Session(migrated) as session:
        machine = session.get_one(Machine, added["id"])
        assert machine.key_hash == hash_key(added["key"])
        assert added["key"] not in machine.key_hash
    listed = (await client.get("/api/machines")).json()["machines"]
    assert [m["name"] for m in listed] == ["Desktop"]
    assert "key" not in listed[0]


@pytest.mark.usefixtures("fresh")
async def test_no_wrong_or_revoked_key_gets_in(client: AsyncClient) -> None:
    added = await _add(client)
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": added["key"]}):
        response = await client.post("/api/agents/claim", headers=headers)
        assert response.status_code == 401, headers

    assert (await client.post(f"/api/machines/{added['id']}/revoke")).status_code == 200
    response = await client.post("/api/agents/claim", headers=_auth(added))
    assert response.status_code == 401
    assert (await client.get("/api/machines")).json()["machines"] == []


# --- Claiming and results ---------------------------------------------------------------


@pytest.mark.usefixtures("fresh")
async def test_a_claim_gives_the_job_and_its_ollama_request(
    client: AsyncClient, migrated: Engine, settings: Settings, clock: Clock
) -> None:
    item_id = _photo(migrated, settings)
    added = await _add(client)

    response = await client.post("/api/agents/claim", headers=_auth(added))

    assert response.status_code == 200, response.text
    claimed = response.json()
    assert claimed["item_id"] == item_id
    assert claimed["model"] == settings.ollama_model
    request = claimed["request"]
    assert request["model"] == settings.ollama_model
    assert request["format"]["required"] == ["description", "tags"]
    assert request["keep_alive"] and request["think"] is False
    assert len(request["images"]) == 1
    job = _job(migrated, item_id)
    assert job.status == JobStatus.RUNNING
    assert job.machine_id == added["id"]
    assert job.lease_expires_at == START + LEASE
    # Nothing else is queued.
    assert (await client.post("/api/agents/claim", headers=_auth(added))).status_code == 204


@pytest.mark.usefixtures("fresh")
async def test_two_machines_and_the_worker_never_get_the_same_job(
    client: AsyncClient, migrated: Engine, settings: Settings, clock: Clock
) -> None:
    items = [_photo(migrated, settings, f"p{n}.jpg") for n in range(3)]
    one, two = await _add(client, "One"), await _add(client, "Two")

    first = (await client.post("/api/agents/claim", headers=_auth(one))).json()["job_id"]
    second = (await client.post("/api/agents/claim", headers=_auth(two))).json()["job_id"]
    with Session(migrated) as session, session.begin():
        worker = JobQueue(clock).claim(session, [Stage.LLM_TAG])
        assert worker is not None
        third = worker.id

    assert len({first, second, third}) == 3
    assert {_job(migrated, i).id for i in items} == {first, second, third}


@pytest.mark.usefixtures("fresh")
async def test_a_result_is_stored_as_the_stage_stores_one(
    client: AsyncClient,
    migrated: Engine,
    settings: Settings,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="photo_triage")
    item_id = _photo(migrated, settings)
    added = await _add(client)
    claimed = (await client.post("/api/agents/claim", headers=_auth(added))).json()
    clock.now = START + dt.timedelta(seconds=4)

    response = await client.post(
        "/api/agents/result",
        headers=_auth(added),
        json={"job_id": claimed["job_id"], "answer": ANSWER},
    )

    assert response.json() == {"stored": True, "error": None}
    # The photo's log line names the machine, with Ollama's timings.
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Tagged item")]
    assert f"with {settings.ollama_model} on Desktop in 4.0 s" in line
    assert "prompt 300 tokens in 2.0 s" in line
    with Session(migrated) as session:
        caption = session.get_one(Caption, (item_id, settings.ollama_model))
        assert caption.text == "A red square on a table."
        tags = set(
            session.scalars(
                sa.select(Tag.tag).where(Tag.item_id == item_id, Tag.source == TagSource.LLM)
            )
        )
        assert tags == {"red", "square"}
        write = session.scalars(
            sa.select(MetadataWrite).where(MetadataWrite.item_id == item_id)
        ).one()
        assert write.fields["caption"] == ["A red square on a table."]
    job = _job(migrated, item_id)
    assert job.status == JobStatus.DONE
    assert job.stage_version == f"1+{settings.ollama_model}"
    assert job.machine_id == added["id"] and job.lease_expires_at is None
    machines = (await client.get("/api/machines")).json()["machines"]
    assert machines[0]["photos_per_min"] > 0


@pytest.mark.usefixtures("fresh")
async def test_a_bad_answer_retries_then_parks(
    client: AsyncClient, migrated: Engine, settings: Settings, clock: Clock
) -> None:
    item_id = _photo(migrated, settings)
    added = await _add(client)
    for attempt in range(1, JobQueue(clock).max_attempts + 1):
        clock.now += dt.timedelta(days=1)  # past any backoff
        claimed = (await client.post("/api/agents/claim", headers=_auth(added))).json()
        response = await client.post(
            "/api/agents/result",
            headers=_auth(added),
            json={"job_id": claimed["job_id"], "answer": {"response": "not json"}},
        )
        assert response.json()["stored"] is False
        assert _job(migrated, item_id).attempts == attempt
    assert _job(migrated, item_id).status == JobStatus.PARKED


@pytest.mark.usefixtures("fresh")
async def test_an_expired_lease_comes_back_without_an_attempt_and_refuses_a_late_result(
    client: AsyncClient, migrated: Engine, settings: Settings, clock: Clock
) -> None:
    item_id = _photo(migrated, settings)
    gone, other = await _add(client, "Gone"), await _add(client, "Other")
    claimed = (await client.post("/api/agents/claim", headers=_auth(gone))).json()

    clock.now = START + LEASE + dt.timedelta(seconds=1)
    again = (await client.post("/api/agents/claim", headers=_auth(other))).json()

    assert again["job_id"] == claimed["job_id"]
    job = _job(migrated, item_id)
    assert job.attempts == 0 and job.machine_id == other["id"]
    late = await client.post(
        "/api/agents/result",
        headers=_auth(gone),
        json={"job_id": claimed["job_id"], "answer": ANSWER},
    )
    assert late.status_code == 409


@pytest.mark.usefixtures("fresh")
async def test_the_worker_releases_lapsed_leases_and_leaves_held_ones(
    client: AsyncClient, migrated: Engine, settings: Settings, clock: Clock
) -> None:
    held, lapsed = _photo(migrated, settings, "a.jpg"), _photo(migrated, settings, "b.jpg")
    added = await _add(client)
    await client.post("/api/agents/claim", headers=_auth(added))
    clock.now = START + dt.timedelta(minutes=5)
    await client.post("/api/agents/claim", headers=_auth(added))
    queue = JobQueue(clock)

    # At startup the worker doesn't count another machine's job as interrupted.
    with Session(migrated) as session, session.begin():
        assert queue.recover(session) == []
    clock.now = START + LEASE + dt.timedelta(seconds=1)
    with Session(migrated) as session, session.begin():
        assert queue.release_expired(session) == 1
    first = _job(migrated, held)
    assert first.status == JobStatus.PENDING and first.attempts == 0
    assert _job(migrated, lapsed).status == JobStatus.RUNNING


@pytest.mark.usefixtures("fresh")
async def test_nothing_is_handed_out_while_paused_but_quiet_hours_dont_matter(
    client: AsyncClient, migrated: Engine, settings: Settings, clock: Clock, app: FastAPI
) -> None:
    _photo(migrated, settings)
    added = await _add(client)
    for scope in (controls.GLOBAL, Stage.LLM_TAG):
        with Session(migrated) as session, session.begin():
            controls.pause(session, scope, "test", START)
        assert (await client.post("/api/agents/claim", headers=_auth(added))).status_code == 204
        with Session(migrated) as session, session.begin():
            controls.resume(session, scope, "test", START)
    # Quiet all day, every day: other machines still get work.
    from photo_triage.quiet_hours import parse

    app.state.settings = settings.model_copy(
        update={"worker_quiet_hours": parse("Mon-Sun 00:00-23:59")}
    )
    assert (await client.post("/api/agents/claim", headers=_auth(added))).status_code == 200


@pytest.mark.usefixtures("fresh")
async def test_a_heartbeat_sets_the_state_the_list_shows(
    client: AsyncClient, settings: Settings, migrated: Engine, clock: Clock
) -> None:
    added = await _add(client)
    listed = (await client.get("/api/machines")).json()["machines"][0]
    assert listed["state"] == "not seen"

    response = await client.post(
        "/api/agents/heartbeat",
        headers=_auth(added),
        json={
            "free": False,
            "reason": "A game is using the GPU",
            "gpu": "RTX 5060",
            "version": "1",
        },
    )
    assert response.status_code == 204
    listed = (await client.get("/api/machines")).json()["machines"][0]
    assert (listed["state"], listed["busy_reason"], listed["gpu"]) == (
        "busy",
        "A game is using the GPU",
        "RTX 5060",
    )

    await client.post("/api/agents/heartbeat", headers=_auth(added), json={"free": True})
    assert (await client.get("/api/machines")).json()["machines"][0]["state"] == "free"
    clock.now = START + dt.timedelta(hours=1)
    assert (await client.get("/api/machines")).json()["machines"][0]["state"] == "not seen"
    _photo(migrated, settings)
    await client.post("/api/agents/claim", headers=_auth(added))
    assert (await client.get("/api/machines")).json()["machines"][0]["state"] == "tagging"


def test_leases_and_a_machines_pace_read_indexes(migrated: Engine) -> None:
    queries = {
        "SELECT id FROM jobs WHERE lease_expires_at <= '2027-01-01' AND status = 'running'": (
            "ix_jobs_lease_expires_at"
        ),
        "SELECT count(*) FROM jobs WHERE machine_id = 1 AND finished_at >= '2027-01-01'": (
            "ix_jobs_machine_id_finished_at"
        ),
    }
    with migrated.connect() as conn:
        for sql, index in queries.items():
            details = [row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}")]
            assert any(index in d for d in details), details
