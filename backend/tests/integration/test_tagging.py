"""The `llm_tag` stage over the tier-1 fixtures, with a fake tagger (plan §6.6): every
item tagged after its faces, with the people named in it, tags accumulating across
runs, and an Ollama that isn't answering making the stage wait rather than use up
its jobs' retries."""

import datetime as dt
from collections.abc import Sequence
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from photo_triage.api.activity import read_activity
from photo_triage.db.models import (
    Caption,
    Face,
    FaceAssignment,
    Item,
    Job,
    JobStatus,
    MetadataWrite,
    Person,
    StageWait,
    Tag,
    TagSource,
)
from photo_triage.ml import FakeClip
from photo_triage.ml.faces import FakeFaces, Picture
from photo_triage.ml.tagger import (
    FakeTagger,
    TaggerReplyError,
    TaggerUnavailableError,
    Tagging,
    Timings,
)
from photo_triage.pipeline.tagging import people_in
from photo_triage.settings import Settings
from photo_triage.worker import waits
from photo_triage.worker.__main__ import main
from photo_triage.worker.queue import Stage


class Recording(FakeTagger):
    """The fake, recording the people it was given, with tags of its own if set."""

    def __init__(self, tags: Sequence[str] = ()) -> None:
        super().__init__()
        self.people: list[list[str]] = []
        self._tags = tuple(tags)

    def tag(self, picture: Picture, people: Sequence[str] = ()) -> Tagging:
        self.people.append(list(people))
        tagging = super().tag(picture, people)
        if self._tags:
            tagging = Tagging(f"{tagging.description} Again.", self._tags)
        return Tagging(
            tagging.description,
            tagging.tags,
            Timings(
                total_s=2.0,
                load_s=0.1,
                prompt_tokens=300,
                prompt_s=1.5,
                reply_tokens=40,
                reply_s=0.4,
            ),
        )


class Unavailable(FakeTagger):
    def tag(self, picture: Picture, people: Sequence[str] = ()) -> Tagging:
        raise TaggerUnavailableError("Ollama at http://ollama:11434 can't be reached: refused")


class BadReply(FakeTagger):
    def tag(self, picture: Picture, people: Sequence[str] = ()) -> Tagging:
        raise TaggerReplyError("Ollama's reply has no description")


@pytest.fixture
def env(
    migrated: Engine, settings: Settings, library: Path, monkeypatch: pytest.MonkeyPatch
) -> Settings:
    for name in ("PHOTO_DIR", "TRASH_DIR", "DATA_DIR", "MODELS_DIR"):
        monkeypatch.setenv(name, str(getattr(settings, name.lower())))
    assert main(["scan"]) == 0
    return settings


def _run(tagger: FakeTagger) -> None:
    assert main(["--once"], clip=FakeClip(), faces=FakeFaces(), tagger=tagger) == 0


def _active(session: Session) -> set[int]:
    return set(session.scalars(sa.select(Item.id).where(Item.content_hash.is_not(None))))


def _jobs(session: Session, stage: Stage) -> dict[int, Job]:
    jobs = session.scalars(sa.select(Job).where(Job.stage == stage))
    return {job.item_id: job for job in jobs if job.item_id is not None}


def test_every_item_is_tagged_after_its_faces(env: Settings, migrated: Engine) -> None:
    _run(FakeTagger())

    with Session(migrated) as session:
        active = _active(session)
        tagged = _jobs(session, Stage.LLM_TAG)
        faces = _jobs(session, Stage.FACES)
        captions = {c.item_id: c for c in session.scalars(sa.select(Caption))}
        tags = session.scalars(sa.select(Tag).where(Tag.source == TagSource.LLM)).all()
    assert active and set(tagged) == active
    for item_id, job in tagged.items():
        assert job.status == JobStatus.DONE
        assert job.stage_version == "1+gemma3:4b"
        faces_finished_at = faces[item_id].finished_at
        assert job.started_at is not None and faces_finished_at is not None
        assert job.started_at >= faces_finished_at
    assert set(captions) == active
    assert all(c.model == "fake" and c.text.startswith("A mostly ") for c in captions.values())
    assert {t.item_id for t in tags if t.tag == "fake"} == active
    assert {t.model for t in tags} == {"fake"}


def test_the_people_named_reach_the_prompt_and_tags_accumulate(
    env: Settings, migrated: Engine
) -> None:
    _run(FakeTagger())
    with Session(migrated) as session, session.begin():
        face = session.scalars(sa.select(Face).order_by(Face.id).limit(1)).one()
        ada = Person(name="Ada", created_at=dt.datetime.now(dt.UTC), actor="test")
        session.add(ada)
        session.flush()
        face.person_id, face.assigned_by = ada.id, FaceAssignment.MANUAL
        item_id = face.item_id
        # The stage is due again for this item once its done job is gone.
        session.execute(sa.delete(Job).where(Job.stage == Stage.LLM_TAG, Job.item_id == item_id))

    again = Recording(tags=["beach", "sunset"])
    _run(again)

    assert again.people == [["Ada"]]
    with Session(migrated) as session:
        tags = set(
            session.scalars(
                sa.select(Tag.tag).where(Tag.item_id == item_id, Tag.source == TagSource.LLM)
            )
        )
        caption = session.get_one(Caption, (item_id, "fake")).text
        last = [w for w in _queued_writes(session, item_id) if "caption" in w][-1]
    # The person's name goes to the file in the same keyword list as the model's tags.
    assert {"Ada", "beach", "sunset"} <= set(last["tags"])
    # The first run's tags are kept, the second's added.
    assert {"fake", "beach", "sunset"} <= tags
    assert caption.endswith(" with Ada. Again.")


def test_each_photo_logs_its_timings(env: Settings, migrated: Engine) -> None:
    _run(Recording())
    lines = (env.data_dir / "logs" / "worker.log").read_text().splitlines()
    messages = [line.split(" ", 3)[3] for line in lines if line.count(" ") >= 3]
    tagged = [m for m in messages if m.startswith("Tagged item")]
    with Session(migrated) as session:
        assert len(tagged) == len(_active(session))
    assert "with fake on nuc in" in tagged[0]
    assert "(total 2.0 s, load 0.1 s, prompt 300 tokens in 1.5 s, reply 40 in 0.4 s)" in tagged[0]
    summary = [m for m in messages if m.startswith("Tagging summary")]
    assert len(summary) == 1
    assert f"{len(tagged)} photo(s), median " in summary[0]
    assert "0 model reload(s), 0 time(s) Ollama wasn't answering, 0 failure(s)" in summary[0]


def test_an_ollama_not_answering_makes_the_stage_wait(
    env: Settings, migrated: Engine, settings: Settings
) -> None:
    _run(Unavailable())

    with Session(migrated) as session:
        active = _active(session)
        tagged = _jobs(session, Stage.LLM_TAG)
        faces = _jobs(session, Stage.FACES)
        wait = session.get(StageWait, Stage.LLM_TAG)
        now = dt.datetime.now(dt.UTC)
        activity = read_activity(session, settings, now, now)
    # Every other stage ran; tagging tried once and waits, with no attempt used.
    assert all(job.status == JobStatus.DONE for job in faces.values())
    assert set(tagged) == active
    assert all(job.status == JobStatus.PENDING and job.attempts == 0 for job in tagged.values())
    assert wait is not None and "can't be reached" in wait.reason
    assert wait.until_at - wait.since_at == waits.FIRST_WAIT
    row = next(s for s in activity.stages if s.stage == Stage.LLM_TAG)
    assert row.waiting == wait.reason
    assert row.waiting_until_at is not None


def test_a_wait_ends_when_the_stage_runs_again(
    env: Settings, migrated: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(Unavailable())
    # Past the wait, with Ollama answering.
    later = dt.datetime.now(dt.UTC) + 2 * waits.FIRST_WAIT
    monkeypatch.setenv("FAKE_NOW", later.isoformat())
    _run(FakeTagger())

    with Session(migrated) as session:
        assert session.get(StageWait, Stage.LLM_TAG) is None
        tagged = _jobs(session, Stage.LLM_TAG)
    assert all(job.status == JobStatus.DONE for job in tagged.values())


def test_a_bad_reply_is_retried_like_any_failure(env: Settings, migrated: Engine) -> None:
    _run(BadReply())

    with Session(migrated) as session:
        tagged = _jobs(session, Stage.LLM_TAG)
        assert session.get(StageWait, Stage.LLM_TAG) is None
    assert tagged
    assert all(job.status == JobStatus.ERROR and job.attempts == 1 for job in tagged.values())
    assert all(job.retry_at is not None for job in tagged.values())


def test_waits_grow_with_the_outage(migrated: Engine) -> None:
    start = dt.datetime(2026, 12, 31, 12, tzinfo=dt.UTC)
    with Session(migrated) as session, session.begin():
        first = waits.wait(session, Stage.LLM_TAG, "down", start)
        assert first.until_at == start + waits.FIRST_WAIT
        later = start + dt.timedelta(minutes=4)
        assert waits.wait(session, Stage.LLM_TAG, "still down", later).until_at == later + (
            dt.timedelta(minutes=4)
        )
        much_later = start + dt.timedelta(hours=2)
        row = waits.wait(session, Stage.LLM_TAG, "still down", much_later)
        assert row.until_at == much_later + waits.MAX_WAIT
        assert set(waits.waiting(session, much_later)) == {Stage.LLM_TAG}
        assert waits.waiting(session, much_later + waits.MAX_WAIT) == {}
        assert waits.clear(session, Stage.LLM_TAG)
        assert not waits.clear(session, Stage.LLM_TAG)


def test_an_items_captions_are_read_by_key(migrated: Engine) -> None:
    sql = "SELECT text FROM captions WHERE item_id = 1 ORDER BY created_at DESC LIMIT 1"
    with migrated.connect() as conn:
        details = [row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}")]
    assert any("USING INDEX sqlite_autoindex_captions_1 (item_id=?)" in d for d in details), details


def _queued_writes(session: Session, item_id: int) -> list[dict[str, list[str]]]:
    writes = session.scalars(
        sa.select(MetadataWrite.fields).where(MetadataWrite.item_id == item_id)
    ).all()
    return [dict(w) for w in writes]


def test_tagging_queues_the_keywords_and_caption_for_the_file(
    env: Settings, migrated: Engine
) -> None:
    _run(FakeTagger())

    with Session(migrated) as session:
        # The fixture whose file has keywords.
        item_id = session.scalars(
            sa.select(Item.id).where(Item.path == "metadata/keywords.jpg")
        ).one()
        imported = set(
            session.scalars(
                sa.select(Tag.tag).where(Tag.item_id == item_id, Tag.source == TagSource.IMPORTED)
            )
        )
        people = people_in(session, item_id)
        caption = session.get_one(Caption, (item_id, "fake")).text
        written = [w for w in _queued_writes(session, item_id) if "caption" in w]
    assert imported == {"beach", "sunset", "café"}
    [fields] = written
    assert fields["caption"] == [caption]
    keywords = fields["tags"]
    # Flat: the file's keywords, the people and the model's, each once.
    assert len(keywords) == len(set(keywords))
    assert imported | set(people) | {"fake"} <= set(keywords)


def test_with_captions_off_only_the_keywords_are_queued(
    env: Settings, migrated: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAPTION_WRITES", "off")
    _run(FakeTagger())

    with Session(migrated) as session:
        writes = [w for item_id in _active(session) for w in _queued_writes(session, item_id)]
    assert any("fake" in w.get("tags", []) for w in writes)
    assert not any("caption" in w for w in writes)
