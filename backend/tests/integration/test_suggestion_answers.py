"""Answering "Is this also NAME?" after naming a card (plan §6.9 step 3, #232): yes
names the suggested card, no is remembered for its faces, "some" names the faces
picked and declines the rest, and Undo takes each back."""

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.testclient import TestClient
from test_recognize import NOW, Faces, _run, like, unit

from photo_triage.api.app import create_app
from photo_triage.api.deps import ANONYMOUS
from photo_triage.db.models import (
    ConfirmAnswer,
    Face,
    FaceAssignment,
    FaceCluster,
    FaceConfirmation,
    Job,
    MetadataWrite,
)
from photo_triage.settings import Settings
from photo_triage.worker.queue import Stage


@pytest.fixture
def faces(migrated: Engine) -> Faces:
    return Faces(migrated)


@pytest.fixture
def client(migrated: Engine, settings: Settings) -> TestClient:
    settings.photo_dir.mkdir(exist_ok=True)
    return TestClient(create_app(settings))


class Setup:
    """Ada, with one face, and a card of three faces like hers."""

    def __init__(self, faces: Faces, engine: Engine) -> None:
        self.engine = engine
        self.ada = faces.person("Ada")
        a = unit(1)
        faces.add(a, self.ada)
        with Session(engine) as session, session.begin():
            card = FaceCluster(created_at=NOW)
            session.add(card)
            session.flush()
            self.card = card.id
        self.on_card = [faces.add(like(a, 0.6, 10 + n), cluster_id=self.card) for n in range(3)]

    def url(self, what: str) -> str:
        return f"/api/people/{self.ada}/suggestions/{self.card}/{what}"

    def people(self) -> dict[int, tuple[int | None, FaceAssignment | None]]:
        with Session(self.engine) as session:
            return {
                f.id: (f.person_id, f.assigned_by)
                for f in session.scalars(sa.select(Face).where(Face.id.in_(self.on_card)))
            }

    def noes(self) -> list[tuple[int, str, bool]]:
        with Session(self.engine) as session:
            return sorted(
                (c.face_id, c.actor, c.undone_at is not None)
                for c in session.scalars(
                    sa.select(FaceConfirmation).where(
                        FaceConfirmation.person_id == self.ada,
                        FaceConfirmation.answer == ConfirmAnswer.NO,
                    )
                )
            )

    def card_person(self) -> int | None:
        with Session(self.engine) as session:
            card = session.get(FaceCluster, self.card)
            assert card is not None
            return card.person_id

    def writes(self) -> int:
        with Session(self.engine) as session:
            return session.scalar(sa.select(sa.func.count()).select_from(MetadataWrite)) or 0

    def recognitions_queued(self) -> int:
        with Session(self.engine) as session:
            return (
                session.scalar(
                    sa.select(sa.func.count()).select_from(Job).where(Job.stage == Stage.RECOGNIZE)
                )
                or 0
            )


@pytest.fixture
def setup(faces: Faces, migrated: Engine) -> Setup:
    return Setup(faces, migrated)


def suggested(client: TestClient, setup: Setup) -> list[int]:
    return [s["card"]["id"] for s in client.get(f"/api/people/{setup.ada}/suggestions").json()]


def test_yes_names_the_card_and_undo_takes_it_back(client: TestClient, setup: Setup) -> None:
    assert suggested(client, setup) == [setup.card]

    done = client.post(setup.url("answer"), json={"answer": "yes"}).json()

    assert done == {"named": setup.on_card, "declined": []}
    assert set(setup.people().values()) == {(setup.ada, FaceAssignment.CLUSTER)}
    assert setup.card_person() == setup.ada
    assert setup.writes() == 3
    assert setup.recognitions_queued() == 1

    undone = client.post(setup.url("undo"), json=done).json()

    assert undone == {"named": setup.on_card, "declined": []}
    assert set(setup.people().values()) == {(None, None)}
    assert setup.card_person() is None
    assert suggested(client, setup) == [setup.card]


def test_no_is_remembered_for_the_card_s_faces(
    client: TestClient, setup: Setup, faces: Faces, migrated: Engine
) -> None:
    # Recognition gave one more face on the card to Ada since she was named.
    guessed = faces.add(like(unit(1), 0.6, 20), setup.ada, by=FaceAssignment.RECOGNITION)
    with Session(migrated) as session, session.begin():
        face = session.get(Face, guessed)
        assert face is not None
        face.cluster_id = setup.card

    done = client.post(setup.url("answer"), json={"answer": "no"}).json()

    assert done == {"named": [], "declined": [*setup.on_card, guessed]}
    assert setup.noes() == sorted((f, ANONYMOUS, False) for f in [*setup.on_card, guessed])
    assert faces.get(guessed).person_id is None  # no means not her, recognition's too
    assert setup.writes() == 1  # the guessed face's file loses her name
    assert suggested(client, setup) == []
    _run(migrated)
    for face_id in [*setup.on_card, guessed]:
        found = faces.get(face_id)
        assert (found.person_id, found.candidate_person_id) == (None, None)
    nothing = client.get("/api/faces/confirm/next", params={"reviewer": "reviewer-1"})
    assert nothing.status_code == 200, nothing.text
    assert nothing.json()["item"] is None

    client.post(setup.url("undo"), json=done)

    assert setup.noes() == sorted((f, ANONYMOUS, True) for f in [*setup.on_card, guessed])
    assert suggested(client, setup) == [setup.card]


def test_some_names_the_faces_picked_and_declines_the_rest(
    client: TestClient, setup: Setup
) -> None:
    picked, *rest = setup.on_card

    done = client.post(setup.url("answer"), json={"answer": "some", "face_ids": [picked]}).json()

    assert done == {"named": [picked], "declined": rest}
    assert setup.people() == {
        picked: (setup.ada, FaceAssignment.MANUAL),
        **dict.fromkeys(rest, (None, None)),
    }
    assert setup.card_person() is None  # the rest are still a card to name
    assert setup.noes() == sorted((f, ANONYMOUS, False) for f in rest)
    assert suggested(client, setup) == []

    client.post(setup.url("undo"), json=done)

    assert set(setup.people().values()) == {(None, None)}
    assert setup.noes() == sorted((f, ANONYMOUS, True) for f in rest)
    assert suggested(client, setup) == [setup.card]


def test_some_must_pick_faces_on_the_card(client: TestClient, setup: Setup, faces: Faces) -> None:
    elsewhere = faces.add(unit(2))
    for picked in ([], [elsewhere], [setup.on_card[0], elsewhere]):
        response = client.post(setup.url("answer"), json={"answer": "some", "face_ids": picked})
        assert response.status_code == 409, picked
    assert set(setup.people().values()) == {(None, None)}
    assert (
        client.post(
            f"/api/people/999/suggestions/{setup.card}/answer", json={"answer": "yes"}
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/people/{setup.ada}/suggestions/999/answer", json={"answer": "yes"}
        ).status_code
        == 404
    )
