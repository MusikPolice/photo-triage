"""How long clustering 50,000 unassigned faces takes (#203, plan §6.9 step 2).

Not in the default suite: `just bench` runs it. It writes `FACES` faces, one per
photo: `PEOPLE` people's, each face about 0.5 alike to the others of its person
(as ArcFace's are), and `STRANGERS` faces of no one else. It times
`face_clusters.cluster`: reading the embeddings, the neighbour graph, HDBSCAN and
storing the clusters. Target: under 2 minutes, on the worker's 4 threads.
"""

import time

import numpy as np
import pytest
import sqlalchemy as sa
from embedded import NOW
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from photo_triage.db.models import Face, FaceSource, Item, MediaType
from photo_triage.pipeline import face_clusters
from photo_triage.pipeline.embed import to_blob

pytestmark = pytest.mark.bench

FACES = 50_000
PEOPLE = 2_000
STRANGERS = 10_000
DIM = 512
TARGET_S = 120.0


def test_clustering_50k_faces(migrated: Engine) -> None:
    rng = np.random.default_rng(203)
    centres = rng.normal(size=(PEOPLE, DIM))
    centres /= np.linalg.norm(centres, axis=1, keepdims=True)
    who = rng.integers(0, PEOPLE, FACES)
    vectors = centres[who] + rng.normal(scale=1 / np.sqrt(DIM), size=(FACES, DIM))
    vectors[-STRANGERS:] = rng.normal(size=(STRANGERS, DIM))
    vectors = (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).astype(np.float32)
    with Session(migrated) as session, session.begin():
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
                for i in range(FACES)
            ],
        )
        session.execute(
            sa.insert(Face),
            [
                {
                    "item_id": i + 1,
                    "bbox_x": 0.4,
                    "bbox_y": 0.3,
                    "bbox_w": 0.2,
                    "bbox_h": 0.2,
                    "det_score": 0.9,
                    "embedding": to_blob(vectors[i]),
                    "source": FaceSource.DETECTED,
                }
                for i in range(FACES)
            ],
        )

    started = time.perf_counter()
    result = face_clusters.cluster(sessionmaker(migrated), 3, NOW)
    elapsed_s = time.perf_counter() - started

    print(f"\n{result} in {elapsed_s:.1f} s")
    assert result.faces == FACES
    # Each person a cluster, give or take a few split (`leaf` selection splits a
    # few more since #239), and each stranger one of its own, but for the odd one
    # that by chance is 0.25 alike to someone's face.
    assert PEOPLE * 0.95 <= result.clusters - result.singletons <= PEOPLE * 1.1
    assert result.singletons >= STRANGERS * 0.99
    assert elapsed_s < TARGET_S
