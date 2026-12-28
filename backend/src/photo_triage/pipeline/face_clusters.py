"""The `face_clusters` batch job: grouping the faces that have no person (plan §6.9
step 2).

The faces with an embedding and no person are clustered with scikit-learn's HDBSCAN.
Their embeddings are unit vectors, so Euclidean distance orders them as cosine
distance does. Each noise point becomes a cluster of one.

HDBSCAN over every pair is quadratic in 512 dimensions, where its trees don't help:
minutes for 10,000 faces. So it's given each face's `NEIGHBOURS` nearest faces
instead, as a sparse distance graph, found exactly a block of rows at a time (as
`photo_triage.pipeline.duplicates` finds similar pairs). The tree built over that
graph is HDBSCAN's for any pair of faces closer than a face's farthest neighbour,
which is where clusters form. Parts of the graph with no edge between them are
joined at the largest distance two unit vectors can be apart, so they're separate
clusters.

HDBSCAN never makes all the faces one cluster, so if every unassigned face is one
person's, they're clusters of one. With more than one person's faces left, as in any
real library, that doesn't arise.

HDBSCAN picks its clusters by "leaf" selection, the finest it finds, not the
default "excess of mass" (#239). Once most of a library's people are named, the
faces left to cluster are mostly strangers, with no dense groups among them, and
excess of mass took the whole loose mass for one stable cluster: on the real
library, 1,869 faces of different people, chained through faces a little alike.
Leaf selection put none of the labelled faces with anyone else's there. A cluster
whose faces aren't alike enough (`COHESION`) is broken up all the same, as a
safety net.

Clusters with a person keep their faces, and so do the faces with a person. So does
a cluster someone has merged, or made by splitting faces out (it has an `actor`):
clustering doesn't undo them, unless it isn't alike enough (`COHESION`). Then it's
handed back to clustering, and any noes answered for a person about its faces as a
card ("Is this also NAME?") are undone: the question was a bad one. Faces marked
"not a face" aren't clustered. Each new cluster keeps the id of the old one it
shares the most faces with, so a clustering that finds the same groups changes
nothing. Old clusters with no person
that no group takes over are deleted. One holding a face with a person, named on
its own, is left to that face, which isn't touched, and isn't given to a group.
"""

import datetime as dt
import logging
from collections import Counter
from dataclasses import dataclass, replace
from typing import Any, cast

import numpy as np
import scipy.sparse as sp  # pyright: ignore[reportMissingTypeStubs]
import sqlalchemy as sa
from numpy.typing import NDArray
from scipy.sparse.csgraph import (  # pyright: ignore[reportMissingTypeStubs]
    connected_components,  # pyright: ignore[reportUnknownVariableType]
)
from sklearn.cluster import HDBSCAN  # pyright: ignore[reportMissingTypeStubs]
from sqlalchemy.orm import Session, sessionmaker

from photo_triage.db.models import ConfirmAnswer, Face, FaceCluster, FaceConfirmation
from photo_triage.pipeline.embed import from_blob

logger = logging.getLogger(__name__)

_components = cast(Any, connected_components)
"""SciPy's, typed: SciPy has no types."""

NEIGHBOURS = 15
"""Nearest faces each face is linked to in the graph HDBSCAN is given."""
LINK_SIMILARITY = 0.25
"""The least cosine similarity at which two faces are linked. Unrelated faces are
all about equally far apart (ArcFace puts different people near 0; the fixtures'
are 0.13 at most), which HDBSCAN can take for a sparse cluster of its own, so they
aren't linked at all. A person's frontal faces are 0.4 and up. Checked on the real
library with `leaf` selection (#239): no cluster mixed people at 0.25, 0.3 or 0.35,
and 0.25 grouped the most faces (500 clusters of 3 or more, against 475 at 0.35)."""
COHESION = 0.15
"""The least mean cosine similarity between a cluster's faces. Below it, the faces
are strangers chained together, and the cluster is broken up. On the real library
(#239), every person labelled by hand had a median of 0.17 or more between their
own faces (95% of them 0.27 or more), and the card of strangers 0.03."""
BLOCK_ROWS = 256
"""Rows of the similarity matrix computed at once: 50 MB against 50,000 faces."""
_APART = 2.0
"""The largest distance between two unit vectors."""


@dataclass(frozen=True)
class Clustering:
    faces: int
    """Unassigned faces clustered."""
    clusters: int
    """Clusters with no person, after clustering."""
    singletons: int
    changed: bool


@dataclass(frozen=True)
class Graph:
    """Each face's nearest others, as sparse symmetric SciPy CSR matrices (SciPy has
    no types, hence `Any`)."""

    distances: Any
    """The Euclidean distance to each, or `_APART` if they're less than
    `LINK_SIMILARITY` alike. Parts with no edge between them are joined at `_APART`."""
    links: Any
    """1 between faces at least `LINK_SIMILARITY` alike."""


def neighbour_graph(vectors: NDArray[np.float32], neighbours: int) -> Graph:
    """The unit `vectors`' `neighbours` nearest others each, both ways."""
    count = len(vectors)
    k = min(neighbours, count - 1)
    rows: list[NDArray[np.int64]] = []
    cols: list[NDArray[np.int64]] = []
    near: list[NDArray[np.float64]] = []
    for start in range(0, count, BLOCK_ROWS):
        sims = vectors[start : start + BLOCK_ROWS] @ vectors.T
        own = np.arange(start, start + len(sims))
        sims[np.arange(len(sims)), own] = -np.inf  # not its own neighbour
        nearest = np.argpartition(-sims, k - 1, axis=1)[:, :k]
        rows.append(np.repeat(own, k))
        cols.append(nearest.ravel().astype(np.int64))
        near.append(np.take_along_axis(sims, nearest, axis=1).astype(np.float64).ravel())
    at = (np.concatenate(rows), np.concatenate(cols))
    sims = np.concatenate(near)
    linked = sims >= LINK_SIMILARITY
    # |a - b|² = 2 - 2 a·b for unit vectors. A distance of 0, a face twice, would
    # read as no edge in a sparse matrix, so it's kept just above.
    dists = np.where(linked, np.maximum(np.sqrt(np.maximum(2 - 2 * sims, 0)), 1e-9), _APART)
    one_way: Any = sp.csr_matrix((dists, at), shape=(count, count))
    distances: Any = one_way.maximum(one_way.T).tocsr()
    found: Any = _components(distances, directed=False)
    parts = int(found[0])
    if parts > 1:
        part_of = np.asarray(found[1], dtype=np.int64)
        firsts = np.unique(part_of, return_index=True)[1]
        ends = (firsts[:-1], firsts[1:])
        bridge: Any = sp.csr_matrix((np.full(parts - 1, _APART), ends), shape=(count, count))
        distances = (distances + bridge + bridge.T).tocsr()
    one_way_links: Any = sp.csr_matrix(
        (np.ones(int(linked.sum())), (at[0][linked], at[1][linked])), shape=(count, count)
    )
    links: Any = one_way_links.maximum(one_way_links.T).tocsr()
    return Graph(distances, links)


def cohesion(vectors: NDArray[np.float32]) -> float:
    """The mean cosine similarity between each pair of the unit `vectors`, from their
    sum, without comparing every pair: 1 for fewer than two."""
    count = len(vectors)
    if count < 2:
        return 1.0
    total = vectors.astype(np.float64).sum(axis=0)
    return float((total @ total - count) / (count * (count - 1)))


def labels(vectors: NDArray[np.float32], min_cluster_size: int) -> NDArray[np.int64]:
    """A cluster number for each of the unit `vectors`, from 0. Each noise point has
    one of its own.

    HDBSCAN's clusters are then split into the parts their links hold together, and
    parts under `min_cluster_size` are noise: faces only `_APART` from the rest tie
    with every merge at that distance, and HDBSCAN can put them in a cluster they
    aren't like. So are parts not alike enough (`COHESION`)."""
    count = len(vectors)
    if count < max(min_cluster_size, 2):
        return np.arange(count, dtype=np.int64)
    graph = neighbour_graph(vectors, max(NEIGHBOURS, min_cluster_size))
    model: Any = HDBSCAN(
        min_cluster_size=min_cluster_size,
        min_samples=min(min_cluster_size, count - 1),
        metric="precomputed",
        cluster_selection_method="leaf",
        # The stubs type it as the old "warn" default's str.
        copy=True,  # pyright: ignore[reportArgumentType]
    )
    found = np.asarray(model.fit_predict(graph.distances), dtype=np.int64)

    result = np.full(count, -1, dtype=np.int64)
    label = 0
    for hdbscan_label in np.unique(found[found >= 0]).tolist():
        members = np.flatnonzero(found == hdbscan_label)
        within: Any = graph.links[members][:, members]
        split: Any = _components(within, directed=False)
        part_of = np.asarray(split[1], dtype=np.int64)
        for part in range(int(split[0])):
            faces = members[part_of == part]
            if len(faces) >= min_cluster_size and cohesion(vectors[faces]) >= COHESION:
                result[faces] = label
                label += 1
    noise = result < 0
    result[noise] = label + np.arange(int(noise.sum()))
    return result


def cluster(sessions: sessionmaker[Session], min_cluster_size: int, now: dt.datetime) -> Clustering:
    """Cluster the faces with no person, keeping cluster ids where the faces are the
    same. Returns what it did."""
    with sessions.begin() as session:
        released = _release_loose(session, now)
    with sessions() as session:
        shaped = sa.select(FaceCluster.id).where(FaceCluster.actor.is_not(None))
        rows = session.execute(
            sa.select(Face.id, Face.cluster_id, Face.embedding)
            .where(
                Face.person_id.is_(None),
                Face.embedding.is_not(None),
                Face.rejected_at.is_(None),
                sa.or_(Face.cluster_id.is_(None), Face.cluster_id.not_in(shaped)),
            )
            .order_by(Face.id)
        ).all()
    ids = [row.id for row in rows]
    was = {row.id: row.cluster_id for row in rows}
    vectors = (
        np.stack([from_blob(row.embedding) for row in rows]).astype(np.float32)
        if rows
        else np.empty((0, 0), np.float32)
    )
    found = labels(vectors, min_cluster_size) if rows else np.empty(0, np.int64)
    groups: dict[int, list[int]] = {}
    for face_id, label in zip(ids, found.tolist(), strict=True):
        groups.setdefault(label, []).append(face_id)

    with sessions.begin() as session:
        clustering = _store(session, list(groups.values()), was, now)
    if released:
        clustering = replace(clustering, changed=True)
    return clustering


def _release_loose(session: Session, now: dt.datetime) -> int:
    """Hand back to clustering each shaped cluster with no person whose faces still
    to label aren't alike enough, and undo the noes answered about it as a card: a
    person's noes on more than one of its faces. Returns how many it released."""
    rows = session.execute(
        sa.select(Face.cluster_id, Face.embedding)
        .join(FaceCluster, FaceCluster.id == Face.cluster_id)
        .where(
            FaceCluster.actor.is_not(None),
            FaceCluster.person_id.is_(None),
            Face.person_id.is_(None),
            Face.rejected_at.is_(None),
            Face.embedding.is_not(None),
        )
    ).all()
    by_cluster: dict[int, list[NDArray[np.float32]]] = {}
    for cluster_id, blob in rows:
        if cluster_id is not None and blob is not None:
            by_cluster.setdefault(cluster_id, []).append(from_blob(blob))
    loose = [
        cluster_id
        for cluster_id, found in by_cluster.items()
        if cohesion(np.stack(found).astype(np.float32)) < COHESION
    ]
    for cluster_id in loose:
        faces = sa.select(Face.id).where(Face.cluster_id == cluster_id)
        noes = (
            FaceConfirmation.face_id.in_(faces),
            FaceConfirmation.answer == ConfirmAnswer.NO,
            FaceConfirmation.undone_at.is_(None),
        )
        carded = list(
            session.scalars(
                sa.select(FaceConfirmation.person_id)
                .where(*noes)
                .group_by(FaceConfirmation.person_id)
                .having(sa.func.count() > 1)
            )
        )
        undoing = list(
            session.scalars(
                sa.select(FaceConfirmation).where(*noes, FaceConfirmation.person_id.in_(carded))
            )
        )
        for answer in undoing:
            answer.undone_at = now
        session.execute(
            sa.update(FaceCluster).where(FaceCluster.id == cluster_id).values(actor=None)
        )
        logger.info(
            "Card %d's %d faces aren't alike enough: handed back to clustering, with %d noes"
            " about it undone",
            cluster_id,
            len(by_cluster[cluster_id]),
            len(undoing),
        )
    return len(loose)


def _store(
    session: Session, groups: list[list[int]], was: dict[int, int | None], now: dt.datetime
) -> Clustering:
    """Put each of `groups` of face ids in a cluster: the open cluster it shares the
    most faces with, if no bigger share took it, or a new one. Open clusters have no
    person, no face with one, and no one has shaped them. Those left over are
    deleted. `was` is each face's cluster before."""
    query = sa.select(FaceCluster.id).where(
        FaceCluster.person_id.is_(None), FaceCluster.actor.is_(None)
    )
    holding = set(
        session.scalars(
            sa.select(Face.cluster_id)
            .join(FaceCluster, FaceCluster.id == Face.cluster_id)
            .where(FaceCluster.person_id.is_(None), Face.person_id.is_not(None))
            .distinct()
        )
    )
    open_ids = set(session.scalars(query)) - holding
    shares = sorted(
        (
            (-count, min(group), index, cluster_id)
            for index, group in enumerate(groups)
            for cluster_id, count in Counter(
                was[face] for face in group if was[face] in open_ids
            ).items()
        ),
    )
    taken: dict[int, int] = {}  # group index -> cluster id
    used: set[int] = set()
    for _, _, index, cluster_id in shares:
        if index not in taken and cluster_id not in used:
            taken[index] = cluster_id  # pyright: ignore[reportArgumentType]
            used.add(cluster_id)  # pyright: ignore[reportArgumentType]
    new = [index for index in range(len(groups)) if index not in taken]
    made = [FaceCluster(created_at=now) for _ in new]
    session.add_all(made)
    session.flush()
    taken.update((index, made_cluster.id) for index, made_cluster in zip(new, made, strict=True))

    moves = [
        {"id": face, "cluster_id": taken[index]}
        for index, group in enumerate(groups)
        for face in group
        if was[face] != taken[index]
    ]
    if moves:
        session.execute(sa.update(Face), moves)
    gone = open_ids - used
    if gone:
        session.execute(sa.delete(FaceCluster).where(FaceCluster.id.in_(gone)))
    clustering = Clustering(
        faces=sum(len(group) for group in groups),
        clusters=len(groups),
        singletons=sum(len(group) == 1 for group in groups),
        changed=bool(moves or gone or made),
    )
    logger.info(
        "Clustered %d unassigned faces into %d clusters, %d of one face",
        clustering.faces,
        clustering.clusters,
        clustering.singletons,
    )
    return clustering
