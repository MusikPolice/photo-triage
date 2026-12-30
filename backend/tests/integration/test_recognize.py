"""Recognition (plan §6.9 step 4): unassigned faces given the person they look like,
borderline ones marked for confirmation, labelled faces never changed, and the job
queued after detection and after the labels change."""

import datetime as dt
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import numpy as np
import pytest
import sqlalchemy as sa
from numpy.typing import NDArray
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient
from test_embeddings import Pipeline

from photo_triage.api.app import create_app
from photo_triage.db.models import (
    ConfirmAnswer,
    Face,
    FaceAssignment,
    FaceCluster,
    FaceConfirmation,
    FaceSource,
    Item,
    Job,
    JobStatus,
    MediaType,
    MetadataWrite,
    Person,
)
from photo_triage.files import ExifTool
from photo_triage.pipeline import recognize as recognize_module
from photo_triage.pipeline.embed import to_blob
from photo_triage.pipeline.recognize import best_matches, recognize
from photo_triage.settings import Settings
from photo_triage.worker.queue import JobQueue, Stage

NOW = dt.datetime(2026, 12, 26, 12, tzinfo=dt.UTC)
DIM = 512
THRESHOLD, BORDERLINE = 0.4, 0.3


def unit(*weights: float) -> NDArray[np.float32]:
    v = np.zeros(DIM, np.float32)
    v[: len(weights)] = weights
    return v / np.linalg.norm(v)


def like(base: NDArray[np.float32], similarity: float, axis: int) -> NDArray[np.float32]:
    """A unit vector `similarity` alike to the unit `base`, off along `axis`."""
    other = np.zeros(DIM, np.float32)
    other[axis] = 1.0
    other -= (other @ base) * base
    other /= np.linalg.norm(other)
    return (similarity * base + np.sqrt(1 - similarity**2) * other).astype(np.float32)


class Faces:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.n = 0

    def person(self, name: str | None, *, ignored: bool = False) -> int:
        with Session(self.engine) as session, session.begin():
            person = Person(name=name, ignored=ignored, created_at=NOW, actor="test")
            session.add(person)
            session.flush()
            return person.id

    def add(
        self,
        vector: NDArray[np.float32],
        person_id: int | None = None,
        *,
        by: FaceAssignment | None = None,
        source: FaceSource = FaceSource.DETECTED,
        cluster_id: int | None = None,
    ) -> int:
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
            )
            session.add(item)
            session.flush()
            face = Face(
                item_id=item.id,
                person_id=person_id,
                assigned_by=by or (FaceAssignment.MANUAL if person_id else None),
                bbox_x=0.4,
                bbox_y=0.3,
                bbox_w=0.2,
                bbox_h=0.2,
                det_score=0.9,
                embedding=to_blob(vector),
                source=source,
                cluster_id=cluster_id,
            )
            session.add(face)
            session.flush()
            return face.id

    def get(self, face_id: int) -> Face:
        with Session(self.engine) as session:
            face = session.get(Face, face_id)
            assert face is not None
            return face


@pytest.fixture
def faces(migrated: Engine) -> Faces:
    return Faces(migrated)


def _run(engine: Engine) -> None:
    recognize(sessionmaker(engine), JobQueue(lambda: NOW), THRESHOLD, BORDERLINE, NOW)


def test_near_faces_are_assigned_borderline_ones_marked_and_far_ones_left(
    faces: Faces, migrated: Engine
) -> None:
    ada = faces.person("Ada")
    a = unit(1)
    for n in range(3):
        faces.add(like(a, 0.9, 10 + n), ada)
    near = faces.add(like(a, 0.8, 20))
    borderline = faces.add(like(a, 0.35, 21))
    far = faces.add(like(a, 0.05, 22))

    _run(migrated)

    assigned = faces.get(near)
    assert (assigned.person_id, assigned.assigned_by, assigned.actor) == (
        ada,
        FaceAssignment.RECOGNITION,
        None,
    )
    marked = faces.get(borderline)
    assert marked.person_id is None
    assert marked.candidate_person_id == ada
    assert marked.candidate_similarity is not None
    assert BORDERLINE <= marked.candidate_similarity < THRESHOLD
    untouched = faces.get(far)
    assert (untouched.person_id, untouched.candidate_person_id) == (None, None)
    # The assigned face's file gets a write of its people.
    with Session(migrated) as session:
        writes = session.scalars(sa.select(MetadataWrite)).all()
    assert [(w.item_id, w.fields["people"]) for w in writes] == [(assigned.item_id, ["Ada"])]


def test_the_most_votes_win(faces: Faces, migrated: Engine) -> None:
    # Bo's one face is nearest, but Ada's three near ones outvote it.
    ada, bo = faces.person("Ada"), faces.person("Bo")
    face = like(unit(1), 0.7, 30)
    for n in range(3):
        faces.add(like(face, 0.75, 40 + n), ada)
    faces.add(like(face, 0.85, 50), bo)
    probe = faces.add(face)

    _run(migrated)

    assert faces.get(probe).person_id == ada


def test_labelled_faces_are_never_changed(faces: Faces, migrated: Engine) -> None:
    ada, bo = faces.person("Ada"), faces.person("Bo")
    a = unit(1)
    for n in range(3):
        faces.add(like(a, 0.95, 10 + n), ada)
    # Faces just like Ada's, but given Bo by hand and from a file, and by an earlier
    # recognition.
    by_hand = faces.add(like(a, 0.95, 20), bo, by=FaceAssignment.MANUAL)
    imported = faces.add(like(a, 0.95, 21), bo, source=FaceSource.IMPORTED)
    recognised = faces.add(like(a, 0.95, 22), bo, by=FaceAssignment.RECOGNITION)
    before = {f: faces.get(f).person_id for f in (by_hand, imported, recognised)}

    _run(migrated)

    assert {f: faces.get(f).person_id for f in before} == before == dict.fromkeys(before, bo)


def test_an_ignored_stranger_s_new_faces_stay_hidden(faces: Faces, migrated: Engine) -> None:
    stranger = faces.person(None, ignored=True)
    s = unit(0, 0, 1)
    faces.add(like(s, 0.9, 10), stranger)
    again = faces.add(like(s, 0.85, 11))

    _run(migrated)

    assert faces.get(again).person_id == stranger
    with Session(migrated) as session:
        # No name to write.
        writes = session.scalars(sa.select(MetadataWrite)).all()
    assert [w.fields["people"] for w in writes] == [[]]


def test_candidates_are_worked_out_again_each_run(faces: Faces, migrated: Engine) -> None:
    ada = faces.person("Ada")
    a = unit(1)
    faces.add(like(a, 0.9, 10), ada)
    borderline = faces.add(like(a, 0.35, 20))
    _run(migrated)
    assert faces.get(borderline).candidate_person_id == ada

    # Ada's face goes, so there's no one to be like.
    with Session(migrated) as session, session.begin():
        session.execute(sa.update(Face).where(Face.person_id == ada).values(rejected_at=NOW))
    _run(migrated)

    assert faces.get(borderline).candidate_person_id is None


def test_votes_among_the_nearest() -> None:
    labelled = np.stack([unit(1), unit(1, 0.1), unit(0, 1)])
    people = np.array([7, 7, 8], np.int64)
    [match, other] = best_matches(np.stack([unit(1, 0.05), unit(0, 1, 0.01)]), labelled, people, 2)
    assert match is not None and match.person_id == 7 and match.similarity > 0.99
    assert other is not None and other.person_id == 8
    assert best_matches(np.stack([unit(1)]), np.empty((0, DIM), np.float32), people[:0]) == [None]


def test_a_label_change_queues_recognition(
    faces: Faces, migrated: Engine, settings: Settings
) -> None:
    settings.photo_dir.mkdir(exist_ok=True)
    with Session(migrated) as session, session.begin():
        card = FaceCluster(created_at=NOW)
        session.add(card)
        session.flush()
        card_id = card.id
    faces.add(unit(1), cluster_id=card_id)
    client = TestClient(create_app(settings))

    client.post(f"/api/faces/clusters/{card_id}/name", json={"name": "Ada"})
    client.post(f"/api/faces/clusters/{card_id}/name", json={"name": "Ada"})  # 409

    with Session(migrated) as session:
        open_jobs = session.scalars(sa.select(Job.status).where(Job.stage == Stage.RECOGNIZE)).all()
    assert open_jobs == [JobStatus.PENDING]  # one, however many changes


def test_suggestions_are_the_cards_nearest_the_person(
    faces: Faces, migrated: Engine, settings: Settings
) -> None:
    settings.photo_dir.mkdir(exist_ok=True)
    ada = faces.person("Ada")
    a = unit(1)
    faces.add(a, ada)
    cards = []
    with Session(migrated) as session, session.begin():
        for _ in range(3):
            card = FaceCluster(created_at=NOW)
            session.add(card)
            session.flush()
            cards.append(card.id)
    near, nearer, far = cards
    first = like(a, 0.5, 10)
    faces.add(first, cluster_id=near)
    faces.add(like(first, 0.5, 11), cluster_id=near)  # a card's faces are alike
    faces.add(like(a, 0.7, 12), cluster_id=nearer)
    faces.add(like(a, 0.1, 13), cluster_id=far)
    client = TestClient(create_app(settings))

    found = client.get(f"/api/people/{ada}/suggestions").json()

    assert [(s["card"]["id"], s["card"]["size"]) for s in found] == [(nearer, 1), (near, 2)]
    assert found[0]["similarity"] == pytest.approx(0.7, abs=1e-3)
    assert client.get("/api/people/999/suggestions").status_code == 404


def test_a_card_with_one_face_like_the_person_isn_t_suggested(
    faces: Faces, migrated: Engine, settings: Settings
) -> None:
    # #239: a card of strangers was offered for nearly everyone named, by its one
    # face most like them.
    settings.photo_dir.mkdir(exist_ok=True)
    ada = faces.person("Ada")
    a = unit(1)
    faces.add(a, ada)
    with Session(migrated) as session, session.begin():
        made = [FaceCluster(created_at=NOW) for _ in range(2)]
        session.add_all(made)
        session.flush()
        mixed, partly = (c.id for c in made)
    # One face like her among strangers unlike her and each other.
    faces.add(like(a, 0.6, 10), cluster_id=mixed)
    for axis in range(20, 28):
        faces.add(unit(*([0.0] * axis + [1.0])), cluster_id=mixed)
    # A card partly her, a quarter or more of its faces, is still asked about.
    her = like(a, 0.6, 30)
    faces.add(her, cluster_id=partly)
    faces.add(like(her, 0.9, 31), cluster_id=partly)
    for seed in range(32, 38):
        faces.add(like(her, 0.4, seed), cluster_id=partly)
    client = TestClient(create_app(settings))

    found = client.get(f"/api/people/{ada}/suggestions").json()

    assert [s["card"]["id"] for s in found] == [partly]


def test_the_worker_recognizes_before_it_clusters(
    migrated: Engine, settings: Settings, exiftool: ExifTool, library: Path
) -> None:
    pipeline = Pipeline(migrated, settings, exiftool)
    pipeline.run()

    with Session(migrated) as session:
        jobs = {
            stage: session.scalars(sa.select(Job).where(Job.stage == stage)).all()
            for stage in (Stage.RECOGNIZE, Stage.FACE_CLUSTERS, Stage.FACES)
        }
    [recognition] = jobs[Stage.RECOGNIZE]
    [clustering] = jobs[Stage.FACE_CLUSTERS]
    assert recognition.status == clustering.status == JobStatus.DONE
    last_face = max(j.finished_at for j in jobs[Stage.FACES] if j.finished_at is not None)
    assert recognition.started_at is not None and clustering.started_at is not None
    assert last_face <= recognition.started_at <= clustering.started_at


def test_faces_recognition_labelled_itself_don_t_vote(faces: Faces, migrated: Engine) -> None:
    # Ada's one face, by hand; a face recognition gave Ada, which looks like the
    # probe, but Ada's own face doesn't.
    ada = faces.person("Ada")
    a = unit(1)
    faces.add(a, ada, by=FaceAssignment.MANUAL)
    guessed = like(a, 0.3, 10)
    faces.add(guessed, ada, by=FaceAssignment.RECOGNITION)
    probe = faces.add(like(guessed, 0.95, 11))
    assert float(a @ like(guessed, 0.95, 11)) < BORDERLINE

    _run(migrated)

    # Only Ada's own face votes, and the probe isn't like it.
    found = faces.get(probe)
    assert (found.person_id, found.candidate_person_id) == (None, None)


class _Between:
    """Sessions that run `then` before the write transaction number `nth`, from
    another connection, as the API would between recognition's batches (#257)."""

    def __init__(self, engine: Engine, nth: int, then: Callable[[], None]) -> None:
        self._sessions = sessionmaker(engine)
        self._nth, self._then, self._begun = nth, then, 0

    def __call__(self) -> Session:
        return self._sessions()

    def begin(self) -> AbstractContextManager[Session]:
        self._begun += 1
        if self._begun == self._nth:
            self._then()
        return self._sessions.begin()


def _batched(faces: Faces) -> tuple[int, int, list[int], list[int]]:
    """Ada with three faces, and five faces like her on items of their own, then five
    borderline ones. Returns Ada, Bo, the near faces and the borderline ones."""
    ada, bo = faces.person("Ada"), faces.person("Bo")
    a = unit(1)
    for n in range(3):
        faces.add(like(a, 0.95, 10 + n), ada)
    near = [faces.add(like(a, 0.8, 20 + n)) for n in range(5)]
    borderline = [faces.add(like(a, 0.35, 30 + n)) for n in range(5)]
    return ada, bo, near, borderline


def test_results_are_written_in_batches_as_in_one(
    faces: Faces, migrated: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recognize_module, "WRITE_BATCH_ITEMS", 2)
    monkeypatch.setattr(recognize_module, "WRITE_BATCH_FACES", 2)
    ada, _, near, borderline = _batched(faces)
    sessions = _Between(migrated, 0, lambda: None)

    done = recognize(sessions, JobQueue(lambda: NOW), THRESHOLD, BORDERLINE, NOW)  # pyright: ignore[reportArgumentType]

    assert (done.assigned, done.candidates) == (5, 5)
    assert sessions._begun == 3 + 3  # pyright: ignore[reportPrivateUsage]
    assert {faces.get(f).person_id for f in near} == {ada}
    assert {faces.get(f).candidate_person_id for f in borderline} == {ada}
    with Session(migrated) as session:
        written = session.scalars(sa.select(MetadataWrite.item_id)).all()
    assert sorted(written) == sorted(faces.get(f).item_id for f in near)


def test_a_face_labelled_between_batches_is_left_as_labelled(
    faces: Faces, migrated: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recognize_module, "WRITE_BATCH_ITEMS", 2)
    monkeypatch.setattr(recognize_module, "WRITE_BATCH_FACES", 2)
    ada, bo, near, borderline = _batched(faces)
    named, rejected, confirmed = near[-1], near[-2], borderline[-1]

    def label() -> None:
        # Another connection writes while recognition is between batches: the
        # database isn't locked, and what it writes stays.
        with Session(migrated) as session, session.begin():
            session.execute(
                sa.update(Face)
                .where(Face.id.in_([named, confirmed]))
                .values(person_id=bo, assigned_by=FaceAssignment.MANUAL, actor="someone")
            )
            session.execute(sa.update(Face).where(Face.id == rejected).values(rejected_at=NOW))

    sessions = _Between(migrated, 2, label)
    done = recognize(sessions, JobQueue(lambda: NOW), THRESHOLD, BORDERLINE, NOW)  # pyright: ignore[reportArgumentType]

    assert done.assigned == 3
    assert {faces.get(f).person_id for f in near[:3]} == {ada}
    kept = faces.get(named)
    assert (kept.person_id, kept.assigned_by, kept.actor) == (bo, FaceAssignment.MANUAL, "someone")
    assert faces.get(rejected).person_id is None
    assert faces.get(confirmed).candidate_person_id is None
    with Session(migrated) as session:
        written = set(session.scalars(sa.select(MetadataWrite.item_id)))
    assert written == {faces.get(f).item_id for f in near[:3]}


def test_a_no_answered_between_batches_is_kept(
    faces: Faces, migrated: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recognize_module, "WRITE_BATCH_ITEMS", 2)
    monkeypatch.setattr(recognize_module, "WRITE_BATCH_FACES", 2)
    ada, _, near, borderline = _batched(faces)
    declined, unmarked = near[-1], borderline[-1]

    def answer_no() -> None:
        # Answered no while recognition works: it read the answers before this (#261).
        with Session(migrated) as session, session.begin():
            session.add_all(
                FaceConfirmation(
                    face_id=face_id,
                    person_id=ada,
                    answer=ConfirmAnswer.NO,
                    actor="someone",
                    decided_at=NOW,
                )
                for face_id in (declined, unmarked)
            )

    sessions = _Between(migrated, 2, answer_no)
    done = recognize(sessions, JobQueue(lambda: NOW), THRESHOLD, BORDERLINE, NOW)  # pyright: ignore[reportArgumentType]

    assert done.assigned == 4
    assert {faces.get(f).person_id for f in near[:-1]} == {ada}
    assert faces.get(declined).person_id is None
    assert faces.get(unmarked).candidate_person_id is None
    assert {faces.get(f).candidate_person_id for f in borderline[:-1]} == {ada}
