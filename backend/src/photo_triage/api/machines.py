"""Other machines that take tagging work from the NUC (plan §6.6, #277).

A person adds a machine on the Activity page, which makes a key, shown once and
stored only as a SHA-256 hash (`machines`). The machine's agent (#278) sends the key
as `Authorization: Bearer <key>` on the agent endpoints, under `/agents/`, and never
the identity header of `AUTH_MODE=forward_auth`: a proxy in front of the app lets
`/api/agents/` past its sign-in.

- `POST /agents/claim` leases the next `llm_tag` job to the machine for `LEASE` and
  returns it with the whole Ollama `/api/generate` request to send: model, prompt
  with the item's people, reply schema, options and the picture, built by the same
  code as the worker's own tagging (`photo_triage.ml.tagger.generate_request`), so
  agents don't change when the tagger does. It answers 204 while the worker or the
  stage is paused, or with nothing queued. Quiet hours don't apply: they keep the
  NUC's own work down, and feeding another machine costs it little.
- `POST /agents/result` takes Ollama's raw answer for a job the machine holds, and
  stores it as the stage does (`photo_triage.pipeline.tagging.store`), file write
  included. A bad answer counts as an attempt, so the job retries and then parks. A
  result for a lease that ran out is refused (409): the job is back in the queue.
- `POST /agents/heartbeat` says whether the machine is free and why not, which the
  Activity page shows.

A lease that runs out, because a machine went away, puts its job back in the queue
without using an attempt (`JobQueue.release_expired`, run before every claim here
and in the worker).
"""

import datetime as dt
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy.orm import Session

from photo_triage.api.deps import Actor, AppClock, DbSession, get_settings
from photo_triage.db.models import Item, Job, JobStatus, Machine
from photo_triage.ml.tagger import TaggerReplyError, generate_request, tagging_from_answer
from photo_triage.pipeline import tagging
from photo_triage.settings import Settings
from photo_triage.worker import controls
from photo_triage.worker.queue import JobQueue, Stage
from photo_triage.worker.stages import item_stages

logger = logging.getLogger(__name__)

router = APIRouter()

LEASE = dt.timedelta(minutes=10)
"""How long a machine holds a job. A GPU captions in seconds, and a CPU-only one in
about a minute; a job it hasn't answered in this long goes back to the queue."""

SEEN_RECENTLY = dt.timedelta(minutes=3)
"""A machine heard from within this long counts as connected. Agents send a
heartbeat about once a minute."""

PACE_WINDOW = dt.timedelta(hours=1)
"""The photos per minute shown for a machine are over its last hour."""

MAX_CLAIM_TRIES = 3
"""Jobs whose picture can't be read are failed and the next one tried, this many."""


# --- Keys and the agent's identity ---------------------------------------------------


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass(frozen=True)
class AgentIdentity:
    """The machine a request's key belongs to."""

    id: int
    name: str


def current_machine(
    session: DbSession, authorization: Annotated[str | None, Header()] = None
) -> AgentIdentity:
    """The machine whose key the request carries, or 401. Its read transaction is
    ended, so the endpoint can begin its own."""
    scheme, _, key = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not key.strip():
        raise HTTPException(401, "A machine's key is needed: Authorization: Bearer <key>")
    row = session.execute(
        sa.select(Machine.id, Machine.name).where(
            Machine.key_hash == hash_key(key.strip()), Machine.revoked_at.is_(None)
        )
    ).one_or_none()
    session.rollback()
    if row is None:
        raise HTTPException(401, "That key isn't a machine's, or it was revoked")
    return AgentIdentity(id=row.id, name=row.name)


AgentMachine = Annotated[AgentIdentity, Depends(current_machine)]


# --- Managing machines (people, on the Activity page) --------------------------------


class NewMachine(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class MachineAdded(BaseModel):
    id: int
    name: str
    key: str
    """Shown once: only its hash is kept."""
    command: str
    """What to run on the machine, with the key in it."""


MachineState = Literal["tagging", "free", "busy", "not seen"]


class MachineInfo(BaseModel):
    id: int
    name: str
    state: MachineState
    """`tagging` while it holds a job; `free` or `busy` as its last heartbeat said,
    if that was recent; else `not seen`."""
    busy_reason: str | None
    gpu: str | None
    agent_version: str | None
    last_seen_at: AwareDatetime | None
    photos_per_min: float
    """Over its last hour."""


class Machines(BaseModel):
    machines: list[MachineInfo]
    """Those not revoked, oldest first."""


@router.post("/machines")
def add_machine(
    body: NewMachine,
    request: Request,
    session: DbSession,
    actor: Actor,
    clock: AppClock,
) -> MachineAdded:
    """Add a machine, with a new key for its agent."""
    key = secrets.token_urlsafe(32)
    with session.begin():
        machine = Machine(
            name=body.name.strip(), key_hash=hash_key(key), created_at=clock(), actor=actor
        )
        session.add(machine)
        session.flush()
        machine_id = machine.id
    server = str(request.base_url).rstrip("/")
    logger.info("%s added machine %r (%d)", actor, body.name, machine_id)
    return MachineAdded(
        id=machine_id,
        name=body.name.strip(),
        key=key,
        command=f"uv run tools/tag_agent.py --server {server} --key {key}",
    )


@router.get("/machines")
def list_machines(session: DbSession, clock: AppClock) -> Machines:
    """The machines not revoked, with what each is doing and its pace."""
    now = clock()
    machines = session.scalars(
        sa.select(Machine).where(Machine.revoked_at.is_(None)).order_by(Machine.id)
    ).all()
    return Machines(machines=[_info(session, m, now) for m in machines])


@router.post("/machines/{machine_id}/revoke")
def revoke_machine(machine_id: int, session: DbSession, actor: Actor, clock: AppClock) -> Machines:
    """Revoke a machine's key: its agent gets 401 from then on. A job it holds goes
    back to the queue when its lease runs out."""
    with session.begin():
        machine = session.get(Machine, machine_id)
        if machine is None or machine.revoked_at is not None:
            raise HTTPException(404, "No such machine")
        machine.revoked_at = clock()
    logger.info("%s revoked machine %r (%d)", actor, machine.name, machine_id)
    return list_machines(session, clock)


def _info(session: Session, machine: Machine, now: dt.datetime) -> MachineInfo:
    holds = session.scalar(
        sa.select(sa.func.count())
        .select_from(Job)
        .where(Job.machine_id == machine.id, Job.status == JobStatus.RUNNING)
    )
    done = session.scalar(
        sa.select(sa.func.count())
        .select_from(Job)
        .where(
            Job.machine_id == machine.id,
            Job.finished_at >= now - PACE_WINDOW,
            Job.status == JobStatus.DONE,
        )
    )
    seen = machine.last_seen_at is not None and now - machine.last_seen_at <= SEEN_RECENTLY
    state: MachineState
    if holds:
        state = "tagging"
    elif not seen:
        state = "not seen"
    else:
        state = "free" if machine.free else "busy"
    return MachineInfo(
        id=machine.id,
        name=machine.name,
        state=state,
        busy_reason=machine.busy_reason if state == "busy" else None,
        gpu=machine.gpu,
        agent_version=machine.agent_version,
        last_seen_at=machine.last_seen_at,
        photos_per_min=round((done or 0) / (PACE_WINDOW.total_seconds() / 60), 2),
    )


# --- The agent's endpoints -----------------------------------------------------------


class Claimed(BaseModel):
    job_id: int
    item_id: int
    lease_expires_at: AwareDatetime
    model: str
    request: dict[str, Any]
    """The body to send to the machine's Ollama as `POST /api/generate`."""


class Result(BaseModel):
    job_id: int
    answer: dict[str, Any]
    """Ollama's answer to the request, as it came."""


class ResultStored(BaseModel):
    stored: bool
    """False for an answer with no usable caption and tags: the job retries."""
    error: str | None = None


class Heartbeat(BaseModel):
    free: bool
    reason: str | None = Field(default=None, max_length=500)
    """Why it isn't free: a game on the GPU, someone at the PC, its owner's hours."""
    gpu: str | None = Field(default=None, max_length=255)
    version: str | None = Field(default=None, max_length=32)


@router.post(
    "/agents/claim",
    response_model=Claimed,
    responses={204: {"description": "Nothing to do: paused, or nothing queued"}},
)
def claim(
    session: DbSession,
    machine: AgentMachine,
    clock: AppClock,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Claimed | Response:
    """Lease the next tagging job to the machine, with the Ollama request to send."""
    queue = JobQueue(clock)
    _seen(session, machine, clock())
    for _ in range(MAX_CLAIM_TRIES):
        with session.begin():
            queue.release_expired(session)
            paused = controls.paused_scopes(session)
            job = None
            if controls.GLOBAL not in paused and Stage.LLM_TAG not in paused:
                job = queue.claim(session, [Stage.LLM_TAG], machine_id=machine.id, lease=LEASE)
            # Read before the commit, which expires the job.
            held = None if job is None else (job.id, job.item_id, job.lease_expires_at)
        if held is None:
            _summarize(request, machine)
            return Response(status_code=204)
        job_id, item_id, lease_expires_at = held
        assert item_id is not None and lease_expires_at is not None
        try:
            body = _request_for(session, settings, item_id)
        except tagging.TaggingError as e:
            with session.begin():
                queue.fail(session, job_id, e, 0.0, version=_version(settings))
            logger.warning("Job %d's picture couldn't be read for %s: %s", job_id, machine.name, e)
            continue
        if body is None:  # the item is gone
            with session.begin():
                queue.complete(
                    session, job_id, 0.0, version=_version(settings), output_changed=False
                )
            continue
        return Claimed(
            job_id=job_id,
            item_id=item_id,
            lease_expires_at=lease_expires_at,
            model=settings.ollama_model,
            request=body,
        )
    return Response(status_code=204)


@router.post(
    "/agents/result",
    responses={409: {"description": "The machine doesn't hold that job, or its lease ran out"}},
)
def result(
    body: Result,
    session: DbSession,
    machine: AgentMachine,
    clock: AppClock,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ResultStored:
    """Store Ollama's answer for a job the machine holds."""
    now = clock()
    queue = JobQueue(clock)
    _seen(session, machine, now)
    with session.begin():
        job = session.get(Job, body.job_id)
        held = (
            job is not None
            and job.status == JobStatus.RUNNING
            and job.machine_id == machine.id
            and job.lease_expires_at is not None
            and job.lease_expires_at > now
        )
        if not held:
            raise HTTPException(409, "This machine doesn't hold that job, or its lease ran out")
        assert job is not None and job.item_id is not None and job.started_at is not None
        item_id, started_at = job.item_id, job.started_at
        people = tagging.people_in(session, item_id)
    seconds = (now - started_at).total_seconds()
    log = _log(request, machine)
    try:
        found = tagging_from_answer(body.answer, people)
    except TaggerReplyError as e:
        log.failures += 1
        with session.begin():
            queue.fail(session, body.job_id, e, seconds, version=_version(settings))
        logger.warning("%s's answer for item %d isn't usable: %s", machine.name, item_id, e)
        return ResultStored(stored=False, error=str(e))
    with session.begin():
        changed, added = (False, 0)
        if session.get(Item, item_id) is not None:
            changed, added = tagging.store(
                session,
                queue,
                item_id,
                settings.ollama_model,
                found,
                now,
                write_caption=settings.caption_writes != "off",
            )
        queue.complete(
            session, body.job_id, seconds, version=_version(settings), output_changed=changed
        )
    log.tagged(seconds, found, time.monotonic())
    tagging.log_tagged(item_id, settings.ollama_model, machine.name, seconds, found, added)
    return ResultStored(stored=True)


@router.post("/agents/heartbeat", status_code=204)
def heartbeat(
    body: Heartbeat, session: DbSession, machine: AgentMachine, clock: AppClock, request: Request
) -> Response:
    """Record whether the machine is free, and why not."""
    with session.begin():
        row = session.get_one(Machine, machine.id)
        was_free = row.free
        row.last_seen_at = clock()
        row.free = body.free
        row.busy_reason = None if body.free else body.reason
        row.gpu = body.gpu
        row.agent_version = body.version
    if was_free and not body.free:
        _summarize(request, machine)
    return Response(status_code=204)


def _seen(session: Session, machine: AgentIdentity, now: dt.datetime) -> None:
    with session.begin():
        session.get_one(Machine, machine.id).last_seen_at = now


def _version(settings: Settings) -> str:
    return item_stages(settings)[Stage.LLM_TAG].version


def _request_for(session: Session, settings: Settings, item_id: int) -> dict[str, Any] | None:
    """The Ollama request for the item, or None if it's gone."""
    with session.begin():
        item = session.get(Item, item_id)
        if item is None:
            return None
        source = tagging.source_of(session, item, settings.photo_dir, settings.derived_dir)
        people = tagging.people_in(session, item_id)
    return generate_request(settings.ollama_model, tagging.read_picture(source), people)


def _log(request: Request, machine: AgentIdentity) -> tagging.TaggingLog:
    """The machine's tally since its last summary, kept by the app."""
    logs: dict[int, tagging.TaggingLog] = request.app.state.__dict__.setdefault("machine_logs", {})
    return logs.setdefault(machine.id, tagging.TaggingLog())


def _summarize(request: Request, machine: AgentIdentity) -> None:
    """Log the machine's tagging summary, when it runs out of work or goes busy."""
    log = _log(request, machine)
    if log.seconds or log.failures:
        logger.info("Tagging summary for %s follows", machine.name)
        log.summarize(time.monotonic())
