"""How long recognizing 10,000 faces against 20,000 labelled ones takes (#206, plan
§6.9 step 4).

Not in the default suite: `just bench` runs it. It writes `LABELLED` faces of
`PEOPLE` people, each about 0.5 alike to the rest of their person's (as ArcFace's
are), and `UNASSIGNED` more of the same people, and times `recognize.recognize`:
reading the embeddings, the blockwise similarities, the votes, and storing the
assignments and their writes. Target: under 30 seconds, on the worker's 4 threads.
"""

import time

import numpy as np
import pytest
import sqlalchemy as sa
from embedded import NOW
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from photo_triage.db.models import Face, FaceAssignment, FaceSource, Item, MediaType, Person
from photo_triage.pipeline import recognize
from photo_triage.pipeline.embed import to_blob
from photo_triage.worker.queue import JobQueue

pytestmark = pytest.mark.bench

LABELLED = 20_000
UNASSIGNED = 10_000
PEOPLE = 500
DIM = 512
TARGET_S = 30.0


def test_recognizing_10k_faces_against_20k_labelled(migrated: Engine) -> None:
    rng = np.random.default_rng(206)
    centres = rng.normal(size=(PEOPLE, DIM))
    centres /= np.linalg.norm(centres, axis=1, keepdims=True)
    total = LABELLED + UNASSIGNED
    who = rng.integers(0, PEOPLE, total)
    vectors = centres[who] + rng.normal(scale=1 / np.sqrt(DIM), size=(total, DIM))
    vectors = (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).astype(np.float32)
    with Session(migrated) as session, session.begin():
        session.execute(
            sa.insert(Person),
            [
                {"id": p + 1, "name": f"Person {p}", "created_at": NOW, "actor": "bench"}
                for p in range(PEOPLE)
            ],
        )
        session.execute(
            sa.insert(Item),
            [
                {
                    "id": i + 1,
                    "content_hash": f"{i:064x}",
                    "path": f"photos/{i}.jpg",
                    "media_type": MediaType.PHOTO,
                    "status": "active",
                    "file_size_bytes": 1,
                    "file_mtime_ns": 0,
                    "first_seen_at": NOW,
                    "last_seen_at": NOW,
                    "damaged": False,
                }
                for i in range(total)
            ],
        )
        session.execute(
            sa.insert(Face),
            [
                {
                    "item_id": i + 1,
                    "person_id": int(who[i]) + 1 if i < LABELLED else None,
                    "assigned_by": FaceAssignment.MANUAL if i < LABELLED else None,
                    "bbox_x": 0.4,
                    "bbox_y": 0.3,
                    "bbox_w": 0.2,
                    "bbox_h": 0.2,
                    "det_score": 0.9,
                    "embedding": to_blob(vectors[i]),
                    "source": FaceSource.DETECTED,
                }
                for i in range(total)
            ],
        )

    started = time.perf_counter()
    result = recognize.recognize(sessionmaker(migrated), JobQueue(lambda: NOW), 0.4, 0.3, NOW)
    elapsed_s = time.perf_counter() - started

    with Session(migrated) as session:
        given = dict(
            session.execute(
                sa.select(Face.item_id, Face.person_id).where(
                    Face.item_id > LABELLED, Face.person_id.is_not(None)
                )
            ).all()
        )
    right = sum(person == int(who[item - 1]) + 1 for item, person in given.items())
    print(f"\n{result} in {elapsed_s:.1f} s; {right} given the right person")
    assert result.faces == UNASSIGNED
    assert result.assigned >= UNASSIGNED * 0.95
    assert right == result.assigned
    assert elapsed_s < TARGET_S
