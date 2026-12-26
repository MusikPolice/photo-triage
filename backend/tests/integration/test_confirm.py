"""The confirmation queue (plan §6.9 step 4, §10): borderline faces asked one at a
time, leased to a reviewer, answered yes or no with the actor, and undone."""

import datetime as dt

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient
from test_recognize import Faces, like, unit

from photo_triage.api import confirm
from photo_triage.api.app import create_app
from photo_triage.api.deps import ANONYMOUS
from photo_triage.db.models import (
    ConfirmAnswer,
    FaceAssignment,
    FaceConfirmation,
    Job,
    JobStatus,
    MetadataWrite,
)
from photo_triage.pipeline.recognize import recognize
from photo_triage.settings import Settings
from photo_triage.worker.queue import JobQueue, Stage

NOW = dt.datetime(2026, 12, 26, 12, tzinfo=dt.UTC)
ME, YOU = "reviewer-me-0001", "reviewer-you-0002"


@pytest.fixture
def faces(migrated: Engine) -> Faces:
    return Faces(migrated)


@pytest.fixture
def client(migrated: Engine, settings: Settings) -> TestClient:
    settings.photo_dir.mkdir(exist_ok=True)
    return TestClient(create_app(settings))


def _borderline(faces: Faces, engine: Engine, similarities: list[float]) -> tuple[int, list[int]]:
    """Ada, with two faces of her own, and faces as alike to her as `similarities`,
    marked by recognition as hers to confirm."""
    ada = faces.person("Ada")
    a = unit(1)
    faces.add(a, ada)
    faces.add(like(a, 0.95, 5), ada)
    probes = [faces.add(like(a, s, 10 + n)) for n, s in enumerate(similarities)]
    recognize(sessionmaker(engine), JobQueue(lambda: NOW), 0.4, 0.3, NOW)
    for probe in probes:
        assert faces.get(probe).candidate_person_id == ada
    return ada, probes


def _next(client: TestClient, reviewer: str) -> dict:
    response = client.get("/api/faces/confirm/next", params={"reviewer": reviewer})
    assert response.status_code == 200, response.text
    return response.json()


def _answer(client: TestClient, face_id: int, answer: str, reviewer: str = ME) -> int:
    response = client.post(
        f"/api/faces/confirm/{face_id}/answer", json={"reviewer": reviewer, "answer": answer}
    )
    assert response.status_code == 200, response.text
    return response.json()["confirmation_id"]


def test_the_closest_face_comes_first_and_another_reviewer_gets_another(
    faces: Faces, migrated: Engine, client: TestClient
) -> None:
    ada, (closer, further) = _borderline(faces, migrated, [0.38, 0.33])

    assert client.get("/api/faces/confirm/count").json() == {"count": 2}
    mine = _next(client, ME)
    assert mine["item"]["face_id"] == closer
    assert mine["item"]["person"] == {"id": ada, "name": "Ada"}
    assert mine["item"]["similarity"] == pytest.approx(0.38, abs=1e-3)
    assert len(mine["item"]["person_face_ids"]) == 2
    assert mine["remaining"] == 2
    # Held: the same reviewer gets it again, and someone else gets the other.
    assert _next(client, ME)["item"]["face_id"] == closer
    assert _next(client, YOU)["item"]["face_id"] == further
    # Nobody else is left for a third.
    assert _next(client, "reviewer-third-03")["item"] is None
    # Another reviewer can't answer it.
    response = client.post(
        f"/api/faces/confirm/{closer}/answer", json={"reviewer": YOU, "answer": "yes"}
    )
    assert response.status_code == 409


def test_yes_gives_the_face_the_person_and_writes_the_file(
    faces: Faces, migrated: Engine, client: TestClient
) -> None:
    ada, [probe] = _borderline(faces, migrated, [0.35])
    _next(client, ME)

    _answer(client, probe, "yes")

    face = faces.get(probe)
    assert (face.person_id, face.assigned_by, face.actor) == (ada, FaceAssignment.MANUAL, ANONYMOUS)
    assert face.candidate_person_id is None
    with Session(migrated) as session:
        [confirmation] = session.scalars(sa.select(FaceConfirmation)).all()
        assert (confirmation.answer, confirmation.actor) == (ConfirmAnswer.YES, ANONYMOUS)
        writes = session.scalars(sa.select(MetadataWrite)).all()
        recognizing = session.scalars(
            sa.select(Job.status).where(Job.stage == Stage.RECOGNIZE)
        ).all()
    assert [w.fields["people"] for w in writes] == [["Ada"]]
    assert recognizing == [JobStatus.PENDING]
    assert _next(client, ME)["item"] is None


def test_no_isn_t_asked_again_for_that_person(
    faces: Faces, migrated: Engine, client: TestClient
) -> None:
    ada, [probe] = _borderline(faces, migrated, [0.35])
    _next(client, ME)

    _answer(client, probe, "no")

    face = faces.get(probe)
    assert (face.person_id, face.candidate_person_id) == (None, None)
    assert _next(client, ME)["item"] is None
    # Recognition doesn't mark it as Ada's again, nor give it her.
    recognize(sessionmaker(migrated), JobQueue(lambda: NOW), 0.4, 0.3, NOW)
    face = faces.get(probe)
    assert (face.person_id, face.candidate_person_id) == (None, None)
    with Session(migrated) as session:
        [confirmation] = session.scalars(sa.select(FaceConfirmation)).all()
    assert (confirmation.answer, confirmation.actor, confirmation.person_id) == (
        ConfirmAnswer.NO,
        ANONYMOUS,
        ada,
    )


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_undo_returns_the_face_to_the_queue(
    faces: Faces, migrated: Engine, client: TestClient, answer: str
) -> None:
    ada, [probe] = _borderline(faces, migrated, [0.35])
    _next(client, ME)
    confirmation_id = _answer(client, probe, answer)

    response = client.post(f"/api/faces/confirm/answers/{confirmation_id}/undo")

    assert response.json() == {"face_id": probe}
    face = faces.get(probe)
    assert (face.person_id, face.candidate_person_id) == (None, ada)
    assert face.candidate_similarity == pytest.approx(0.35, abs=1e-3)
    assert _next(client, ME)["item"]["face_id"] == probe
    again = client.post(f"/api/faces/confirm/answers/{confirmation_id}/undo")
    assert again.status_code == 409
    if answer == "yes":
        with Session(migrated) as session:
            writes = session.scalars(sa.select(MetadataWrite).order_by(MetadataWrite.id)).all()
        assert writes[-1].fields["people_dropped"] == ["Ada"]


def test_a_face_not_waiting_is_404(faces: Faces, migrated: Engine, client: TestClient) -> None:
    face = faces.add(unit(1))
    response = client.post(
        f"/api/faces/confirm/{face}/answer", json={"reviewer": ME, "answer": "yes"}
    )
    assert response.status_code == 404
    assert client.post("/api/faces/confirm/answers/99/undo").status_code == 404


def test_released_faces_go_to_the_next_reviewer(
    faces: Faces, migrated: Engine, client: TestClient
) -> None:
    _, [probe] = _borderline(faces, migrated, [0.35])
    _next(client, ME)
    assert _next(client, YOU)["item"] is None

    client.post(f"/api/faces/confirm/{probe}/release", json={"reviewer": ME})

    assert _next(client, YOU)["item"]["face_id"] == probe


def test_the_queue_s_query_is_covered_by_an_index(migrated: Engine) -> None:
    sql = str(
        confirm._waiting().compile(  # pyright: ignore[reportPrivateUsage]
            dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    with Session(migrated) as session:
        plan = " ".join(r[-1] for r in session.execute(sa.text(f"EXPLAIN QUERY PLAN {sql}")))
    assert (
        "COVERING INDEX ix_faces_person_id_rejected_at_candidate_similarity_candidate_person_id"
        in plan
    ), plan
    assert "TEMP B-TREE" not in plan, plan
