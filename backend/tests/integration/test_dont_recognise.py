"""'Don't recognise' on a person (#234): for a pet, whose faces the human face model
can't tell from junk. Recognition gives nobody's face to them, their faces don't
vote, the queue and suggestions leave them out, and their named faces keep them."""

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.testclient import TestClient
from test_recognize import NOW, Faces, _run, like, unit

from photo_triage.api.app import create_app
from photo_triage.db.models import FaceAssignment, FaceCluster, MetadataWrite, Person
from photo_triage.settings import Settings


@pytest.fixture
def faces(migrated: Engine) -> Faces:
    return Faces(migrated)


def _client(settings: Settings) -> TestClient:
    settings.photo_dir.mkdir(exist_ok=True)
    return TestClient(create_app(settings))


def test_a_person_not_recognised_gets_no_faces_and_theirs_don_t_vote(
    faces: Faces, migrated: Engine, settings: Settings
) -> None:
    basil = faces.person("Basil")
    b = unit(1)
    named = [faces.add(like(b, 0.9, 10 + n), basil) for n in range(3)]
    guessed = faces.add(like(b, 0.85, 20), basil, by=FaceAssignment.RECOGNITION)
    near = faces.add(like(b, 0.8, 21))
    borderline = faces.add(like(b, 0.35, 22))
    _run(migrated)
    assert faces.get(near).person_id == basil
    assert faces.get(borderline).candidate_person_id == basil
    client = _client(settings)

    response = client.post(f"/api/people/{basil}/recognition", json={"recognise": False})

    assert response.status_code == 200, response.text
    assert response.json()["recognised"] is False
    with Session(migrated) as session:
        person = session.get(Person, basil)
        assert person is not None and person.recognition_off_at is not None
        assert person.recognition_off_by == "anonymous"
        dropped = session.scalars(sa.select(MetadataWrite)).all()
    # Named by hand: kept, in the files too. Recognition's guesses: taken back,
    # and the name dropped from their files.
    assert {faces.get(f).person_id for f in named} == {basil}
    for f in (guessed, near):
        face = faces.get(f)
        assert (face.person_id, face.assigned_by) == (None, None)
    dropping = {w.item_id for w in dropped if w.fields.get("people_dropped") == ["Basil"]}
    assert dropping == {faces.get(guessed).item_id, faces.get(near).item_id}
    # The queue stops asking straight away.
    assert faces.get(borderline).candidate_person_id is None
    assert client.get(f"/api/people/{basil}").json()["recognised"] is False

    _run(migrated)

    for f in (guessed, near, borderline):
        face = faces.get(f)
        assert (face.person_id, face.candidate_person_id) == (None, None)


def test_old_candidates_for_them_are_cleared_by_the_next_run(
    faces: Faces, migrated: Engine
) -> None:
    basil = faces.person("Basil")
    b = unit(1)
    faces.add(like(b, 0.9, 10), basil)
    borderline = faces.add(like(b, 0.35, 11))
    _run(migrated)
    assert faces.get(borderline).candidate_person_id == basil
    with Session(migrated) as session, session.begin():
        session.execute(sa.update(Person).values(recognition_off_at=NOW, recognition_off_by="x"))

    _run(migrated)

    assert faces.get(borderline).candidate_person_id is None


def test_their_faces_don_t_vote_for_them_against_someone_else(
    faces: Faces, migrated: Engine, settings: Settings
) -> None:
    basil, ada = faces.person("Basil"), faces.person("Ada")
    b = unit(1)
    for n in range(4):
        faces.add(like(b, 0.95, 10 + n), basil)
    faces.add(like(b, 0.5, 20), ada)
    face = faces.add(like(b, 0.9, 21))
    _client(settings).post(f"/api/people/{basil}/recognition", json={"recognise": False})

    _run(migrated)

    # With Basil's faces out of the vote, Ada's is its nearest.
    assert faces.get(face).person_id == ada


def test_nobody_is_suggested_for_them(faces: Faces, migrated: Engine, settings: Settings) -> None:
    basil = faces.person("Basil")
    b = unit(1)
    faces.add(b, basil)
    with Session(migrated) as session, session.begin():
        card = FaceCluster(created_at=NOW)
        session.add(card)
        session.flush()
        card_id = card.id
    faces.add(like(b, 0.8, 10), cluster_id=card_id)
    client = _client(settings)
    assert len(client.get(f"/api/people/{basil}/suggestions").json()) == 1

    client.post(f"/api/people/{basil}/recognition", json={"recognise": False})

    assert client.get(f"/api/people/{basil}/suggestions").json() == []


def test_turned_back_on_they_are_recognised_as_before(
    faces: Faces, migrated: Engine, settings: Settings
) -> None:
    basil = faces.person("Basil")
    b = unit(1)
    faces.add(like(b, 0.9, 10), basil)
    near = faces.add(like(b, 0.8, 11))
    client = _client(settings)
    client.post(f"/api/people/{basil}/recognition", json={"recognise": False})
    _run(migrated)
    assert faces.get(near).person_id is None

    response = client.post(f"/api/people/{basil}/recognition", json={"recognise": True})
    _run(migrated)

    assert response.json()["recognised"] is True
    with Session(migrated) as session:
        person = session.get(Person, basil)
        assert person is not None
        assert (person.recognition_off_at, person.recognition_off_by) == (None, None)
    assert faces.get(near).person_id == basil
    assert client.post("/api/people/999/recognition", json={"recognise": True}).status_code == 404
