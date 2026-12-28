"""The `face_clusters` batch job (plan §6.9 step 2): the faces with no person grouped,
clusters with a person left as they are, ids kept where the faces are the same, and
the job queued once the `faces` stage has nothing left to do."""

import datetime as dt
from pathlib import Path

import numpy as np
import pytest
import sqlalchemy as sa
from numpy.typing import NDArray
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from test_embeddings import SUPPORTED, Pipeline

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
    Person,
)
from photo_triage.files import ExifTool
from photo_triage.pipeline.embed import to_blob
from photo_triage.pipeline.face_clusters import cluster
from photo_triage.settings import Settings
from photo_triage.worker import cluster_schedule
from photo_triage.worker.queue import PRIORITY, JobQueue, RetryPolicy, Stage

NOW = dt.datetime(2026, 12, 25, 12, tzinfo=dt.UTC)
DIM = 512


def _unit(x: NDArray[np.float64]) -> NDArray[np.float32]:
    return (x / np.linalg.norm(x, axis=1, keepdims=True)).astype(np.float32)


def _people(count: int, seed: int = 0) -> NDArray[np.float32]:
    return _unit(np.random.default_rng(seed).normal(size=(count, DIM)))


def _faces_of(centre: NDArray[np.float32], count: int, seed: int) -> NDArray[np.float32]:
    rng = np.random.default_rng(seed)
    return _unit(centre + rng.normal(scale=0.02, size=(count, DIM)))


def _add_faces(
    engine: Engine, vectors: NDArray[np.float32], person_id: int | None = None
) -> list[int]:
    """One photo per vector, each with that face. Returns the faces' ids."""
    ids: list[int] = []
    with Session(engine) as session, session.begin():
        start = session.scalar(sa.select(sa.func.count()).select_from(Item)) or 0
        for n, vector in enumerate(vectors, start=start):
            item = Item(
                content_hash=f"{n:064x}",
                path=f"photos/{n}.jpg",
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
                bbox_x=0.4,
                bbox_y=0.3,
                bbox_w=0.2,
                bbox_h=0.2,
                det_score=0.9,
                embedding=to_blob(vector),
                source=FaceSource.DETECTED,
                person_id=person_id,
                assigned_by=FaceAssignment.MANUAL if person_id else None,
            )
            session.add(face)
            session.flush()
            ids.append(face.id)
    return ids


def _clusters(engine: Engine) -> dict[int, list[int]]:
    """Each cluster's face ids, by cluster id."""
    found: dict[int, list[int]] = {}
    with Session(engine) as session:
        for cluster_id in session.scalars(sa.select(FaceCluster.id)):
            found[cluster_id] = []
        for face_id, cluster_id in session.execute(
            sa.select(Face.id, Face.cluster_id).order_by(Face.id)
        ):
            if cluster_id is not None:
                found[cluster_id].append(face_id)
    return found


def _groups(engine: Engine) -> list[list[int]]:
    return sorted(_clusters(engine).values())


def test_three_groups_become_three_clusters_and_an_outlier_one_of_its_own(
    migrated: Engine,
) -> None:
    centres = _people(4)
    a = _add_faces(migrated, _faces_of(centres[0], 6, 1))
    b = _add_faces(migrated, _faces_of(centres[1], 5, 2))
    c = _add_faces(migrated, _faces_of(centres[2], 7, 3))
    outlier = _add_faces(migrated, centres[3:])

    result = cluster(sessionmaker(migrated), 3, NOW)

    assert _groups(migrated) == sorted([a, b, c, outlier])
    assert (result.faces, result.clusters, result.singletons, result.changed) == (19, 4, 1, True)
    with Session(migrated) as session:
        made = session.scalars(sa.select(FaceCluster)).all()
        assigned = session.scalars(sa.select(Face.assigned_by).distinct()).all()
    assert {(c.person_id, c.created_at) for c in made} == {(None, NOW)}
    # Being in a cluster isn't having a person.
    assert assigned == [None]


def test_clustering_the_same_faces_again_changes_nothing(migrated: Engine) -> None:
    centres = _people(2)
    _add_faces(migrated, _faces_of(centres[0], 5, 1))
    _add_faces(migrated, _faces_of(centres[1], 5, 2))
    sessions = sessionmaker(migrated)
    cluster(sessions, 3, NOW)
    before = _clusters(migrated)

    again = cluster(sessions, 3, NOW + dt.timedelta(days=1))

    assert not again.changed
    assert _clusters(migrated) == before


def test_new_faces_join_a_cluster_which_keeps_its_id(migrated: Engine) -> None:
    centres = _people(3)
    a = _add_faces(migrated, _faces_of(centres[0], 5, 1))
    b = _add_faces(migrated, _faces_of(centres[1], 5, 2))
    sessions = sessionmaker(migrated)
    cluster(sessions, 3, NOW)
    ids = {tuple(faces): cluster_id for cluster_id, faces in _clusters(migrated).items()}

    more_a = _add_faces(migrated, _faces_of(centres[0], 2, 4))
    c = _add_faces(migrated, _faces_of(centres[2], 4, 5))
    assert cluster(sessions, 3, NOW).changed

    after = _clusters(migrated)
    assert after[ids[tuple(a)]] == a + more_a
    assert after[ids[tuple(b)]] == b
    assert c in after.values()


def test_faces_and_clusters_with_a_person_are_left_as_they_are(migrated: Engine) -> None:
    centres = _people(2)
    with Session(migrated) as session, session.begin():
        person = Person(name="Tony", created_at=NOW, actor="test")
        session.add(person)
        session.flush()
        named_cluster = FaceCluster(person_id=person.id, created_at=NOW)
        session.add(named_cluster)
        session.flush()
        person_id, named_cluster_id = person.id, named_cluster.id
    tonys = _add_faces(migrated, _faces_of(centres[0], 4, 1), person_id=person_id)
    with Session(migrated) as session, session.begin():
        session.execute(
            sa.update(Face).where(Face.id.in_(tonys)).values(cluster_id=named_cluster_id)
        )
    # Faces like Tony's with no person yet, and someone else's.
    like_tony = _add_faces(migrated, _faces_of(centres[0], 4, 2))
    others = _add_faces(migrated, _faces_of(centres[1], 4, 3))

    cluster(sessionmaker(migrated), 3, NOW)

    after = _clusters(migrated)
    assert after[named_cluster_id] == tonys
    with Session(migrated) as session:
        named = session.get(FaceCluster, named_cluster_id)
        assert named is not None and named.person_id == person_id
        kept = session.scalars(sa.select(Face).where(Face.id.in_(tonys))).all()
        assert {(f.person_id, f.assigned_by) for f in kept} == {(person_id, FaceAssignment.MANUAL)}
    # The unassigned are clustered among themselves; naming them is recognition's.
    assert sorted(v for k, v in after.items() if k != named_cluster_id) == sorted(
        [like_tony, others]
    )


def test_an_open_cluster_no_group_takes_over_is_deleted(migrated: Engine) -> None:
    centres = _people(2)
    a = _add_faces(migrated, _faces_of(centres[0], 4, 1))
    _add_faces(migrated, _faces_of(centres[1], 4, 2))
    sessions = sessionmaker(migrated)
    cluster(sessions, 3, NOW)
    [old] = [k for k, v in _clusters(migrated).items() if v == a]
    # Its photos are deleted, so its faces are gone.
    with Session(migrated) as session, session.begin():
        items = sa.select(Face.item_id).where(Face.id.in_(a))
        session.execute(sa.delete(Item).where(Item.id.in_(items)))

    assert cluster(sessions, 3, NOW).changed

    with Session(migrated) as session:
        assert session.get(FaceCluster, old) is None


def test_a_face_named_on_its_own_keeps_its_cluster(migrated: Engine) -> None:
    centres = _people(2)
    a = _add_faces(migrated, _faces_of(centres[0], 6, 1))
    _add_faces(migrated, _faces_of(centres[1], 5, 2))
    sessions = sessionmaker(migrated)
    cluster(sessions, 3, NOW)
    [old] = [k for k, v in _clusters(migrated).items() if v == a]
    with Session(migrated) as session, session.begin():
        person = Person(name="Sam", created_at=NOW, actor="test")
        session.add(person)
        session.flush()
        session.execute(
            sa.update(Face)
            .where(Face.id == a[0])
            .values(person_id=person.id, assigned_by=FaceAssignment.MANUAL)
        )

    cluster(sessions, 3, NOW)

    # The named face is where it was, and the others are clustered without it.
    after = _clusters(migrated)
    assert after[old] == [a[0]]
    assert a[1:] in after.values()


def test_no_faces_makes_no_clusters(migrated: Engine) -> None:
    result = cluster(sessionmaker(migrated), 3, NOW)
    assert (result.faces, result.clusters, result.changed) == (0, 0, False)


def _job(session: Session, stage: Stage, status: JobStatus, at: dt.datetime) -> None:
    session.add(
        Job(
            stage=stage,
            priority=PRIORITY[stage],
            status=status,
            attempts=0,
            enqueued_at=at,
            finished_at=at if status == JobStatus.DONE else None,
            output_changed_at=at if status == JobStatus.DONE else None,
        )
    )
    session.flush()


def test_clustering_is_due_once_faces_have_changed_and_none_are_left_to_find(
    migrated: Engine,
) -> None:
    queue = JobQueue(lambda: NOW, RetryPolicy(max_attempts=1))
    with Session(migrated) as session, session.begin():
        assert not cluster_schedule.due(session)  # no faces found yet
        _job(session, Stage.FACES, JobStatus.DONE, NOW)
        _job(session, Stage.FACES, JobStatus.PENDING, NOW)
        assert not cluster_schedule.due(session)  # faces still has work
        session.execute(sa.update(Job).values(status=JobStatus.DONE, finished_at=NOW))
        assert cluster_schedule.queue_if_due(session, queue)
        assert not cluster_schedule.queue_if_due(session, queue)  # already queued
        session.execute(
            sa.update(Job)
            .where(Job.stage == Stage.FACE_CLUSTERS)
            .values(
                status=JobStatus.DONE,
                finished_at=NOW + dt.timedelta(minutes=1),
                stage_version=cluster_schedule.VERSION,
            )
        )
        assert not cluster_schedule.due(session)  # clustered since
        # New clustering rules cluster again, though no faces changed (#239).
        session.execute(
            sa.update(Job).where(Job.stage == Stage.FACE_CLUSTERS).values(stage_version="1")
        )
        assert cluster_schedule.due(session)
        session.execute(
            sa.update(Job)
            .where(Job.stage == Stage.FACE_CLUSTERS)
            .values(stage_version=cluster_schedule.VERSION)
        )
        _job(session, Stage.FACES, JobStatus.DONE, NOW + dt.timedelta(minutes=2))
        assert cluster_schedule.due(session)


def test_a_parked_clustering_isn_t_queued_again(migrated: Engine) -> None:
    queue = JobQueue(lambda: NOW, RetryPolicy(max_attempts=1))
    with Session(migrated) as session, session.begin():
        _job(session, Stage.FACES, JobStatus.DONE, NOW)
        _job(session, Stage.FACE_CLUSTERS, JobStatus.PARKED, NOW)
        assert not cluster_schedule.queue_if_due(session, queue)


@pytest.fixture
def pipeline(migrated: Engine, settings: Settings, exiftool: ExifTool) -> Pipeline:
    settings.photo_dir.mkdir(exist_ok=True)
    return Pipeline(migrated, settings, exiftool)


def test_the_worker_clusters_once_the_faces_are_found(pipeline: Pipeline, library: Path) -> None:
    pipeline.run()

    with pipeline.sessions() as session:
        jobs = session.scalars(sa.select(Job).where(Job.stage == Stage.FACE_CLUSTERS)).all()
        faces_done = session.scalars(
            sa.select(Job.finished_at).where(Job.stage == Stage.FACES)
        ).all()
        unassigned = session.scalars(sa.select(Face).where(Face.person_id.is_(None))).all()
    # One clustering, after the last face was found.
    assert [j.status for j in jobs] == [JobStatus.DONE]
    assert len(faces_done) == SUPPORTED
    assert jobs[0].started_at is not None
    assert jobs[0].started_at >= max(t for t in faces_done if t is not None)
    # The fake's faces are unlike each other's, except in a video's frames that
    # look the same: each cluster is one photo's face or one video's.
    assert unassigned and all(f.cluster_id is not None for f in unassigned)
    items_in: dict[int | None, set[int]] = {}
    for face in unassigned:
        items_in.setdefault(face.cluster_id, set()).add(face.item_id)
    assert all(len(items) == 1 for items in items_in.values())
    assert len(items_in) >= len({f.item_id for f in unassigned})

    # Nothing changed, so a reconcile queues no clustering.
    pipeline.later()
    assert Stage.FACE_CLUSTERS not in pipeline.worker.reconcile()


def _crowd(count: int, seed: int) -> NDArray[np.float32]:
    """Strangers, each a mix of 3 of 200 traits: each about 0.4 alike to its nearest
    and unlike nearly every other, as the faces left once most people are named."""
    rng = np.random.default_rng(seed)
    traits = _unit(rng.normal(size=(200, DIM)))
    picks = [traits[rng.choice(200, 3, replace=False)].sum(axis=0) for _ in range(count)]
    return _unit(np.stack(picks).astype(np.float64))


def test_strangers_left_once_most_are_named_make_no_big_card(migrated: Engine) -> None:
    # #239: after naming, the faces left were one card of 1,869 strangers.
    with Session(migrated) as session, session.begin():
        person = Person(name="Tony", created_at=NOW, actor="test")
        session.add(person)
        session.flush()
        person_id = person.id
    _add_faces(migrated, _faces_of(_people(1)[0], 30, 1), person_id=person_id)
    strangers = _add_faces(migrated, _crowd(400, 2))

    cluster(sessionmaker(migrated), 3, NOW)

    held = set(strangers)
    assert max(len(set(faces) & held) for faces in _clusters(migrated).values()) < 30


def _confirm_no(engine: Engine, face_ids: list[int], person_id: int) -> None:
    with Session(engine) as session, session.begin():
        session.add_all(
            FaceConfirmation(
                face_id=face_id,
                person_id=person_id,
                answer=ConfirmAnswer.NO,
                actor="test",
                decided_at=NOW,
            )
            for face_id in face_ids
        )


def _undone(engine: Engine) -> dict[tuple[int, int], bool]:
    with Session(engine) as session:
        return {
            (c.face_id, c.person_id): c.undone_at is not None
            for c in session.scalars(sa.select(FaceConfirmation))
        }


def test_a_shaped_card_of_strangers_goes_back_with_its_card_noes_undone(
    migrated: Engine,
) -> None:
    with Session(migrated) as session, session.begin():
        people = [Person(name=n, created_at=NOW, actor="test") for n in ("Ralph", "Basil")]
        session.add_all(people)
        session.flush()
        ralph, basil = (p.id for p in people)
    centres = _people(2, seed=5)
    _add_faces(migrated, _faces_of(centres[0], 3, 6), person_id=ralph)
    _add_faces(migrated, _faces_of(centres[1], 3, 7), person_id=basil)
    loose = _add_faces(migrated, _crowd(40, 8))
    alike = _add_faces(migrated, _faces_of(_people(1, seed=9)[0], 4, 10))
    with Session(migrated) as session, session.begin():
        cards = [FaceCluster(created_at=NOW, actor="someone") for _ in range(2)]
        session.add_all(cards)
        session.flush()
        loose_card, alike_card = (c.id for c in cards)
        session.execute(sa.update(Face).where(Face.id.in_(loose)).values(cluster_id=loose_card))
        session.execute(sa.update(Face).where(Face.id.in_(alike)).values(cluster_id=alike_card))
    # "No" to the whole card for Ralph, and one face declined for Basil in the queue.
    _confirm_no(migrated, loose, ralph)
    _confirm_no(migrated, loose[:1], basil)
    _confirm_no(migrated, alike, ralph)

    result = cluster(sessionmaker(migrated), 3, NOW)

    assert result.changed
    with Session(migrated) as session:
        shaped = session.get(FaceCluster, alike_card)
        assert shaped is not None and shaped.actor == "someone"
    after = _clusters(migrated)
    assert after[alike_card] == alike  # a shaped card alike enough stays as it is
    assert max(len(set(faces) & set(loose)) for faces in after.values()) < 30
    undone = _undone(migrated)
    assert all(undone[(f, ralph)] for f in loose)
    assert not undone[(loose[0], basil)]
    assert not any(undone[(f, ralph)] for f in alike)
