"""HDBSCAN over face embeddings (plan §6.9 step 2): groups become clusters, and each
noise point a cluster of its own."""

import numpy as np
import pytest
from numpy.typing import NDArray

from photo_triage.pipeline.face_clusters import COHESION, cohesion, labels, neighbour_graph

DIM = 512


def _unit(x: NDArray[np.float64]) -> NDArray[np.float32]:
    return (x / np.linalg.norm(x, axis=1, keepdims=True)).astype(np.float32)


def groups(sizes: list[int], spread: float = 0.02, seed: int = 0) -> NDArray[np.float32]:
    """Faces around a random centre each, `sizes` of them, in order."""
    rng = np.random.default_rng(seed)
    centres = _unit(rng.normal(size=(len(sizes), DIM)))
    return _unit(
        np.concatenate(
            [
                c + rng.normal(scale=spread, size=(n, DIM))
                for c, n in zip(centres, sizes, strict=True)
            ]
        )
    )


def _partition(found: NDArray[np.int64]) -> list[list[int]]:
    """The indices in each cluster, clusters in order of their first index."""
    by_label: dict[int, list[int]] = {}
    for index, label in enumerate(found.tolist()):
        by_label.setdefault(label, []).append(index)
    return sorted(by_label.values())


def test_three_groups_and_an_outlier() -> None:
    rng = np.random.default_rng(1)
    vectors = np.concatenate([groups([6, 5, 7]), _unit(rng.normal(size=(1, DIM)))])
    assert _partition(labels(vectors, 3)) == [
        list(range(0, 6)),
        list(range(6, 11)),
        list(range(11, 18)),
        [18],
    ]


def test_labels_are_numbered_from_0_with_each_noise_point_its_own() -> None:
    rng = np.random.default_rng(2)
    vectors = np.concatenate([groups([5, 5]), _unit(rng.normal(size=(3, DIM)))])
    found = labels(vectors, 3)
    assert sorted(set(found.tolist())) == list(range(5))
    assert len(set(found[10:].tolist())) == 3


def test_fewer_faces_than_the_smallest_cluster_are_each_their_own() -> None:
    assert labels(groups([2]), 3).tolist() == [0, 1]
    assert labels(groups([1]), 3).tolist() == [0]
    assert labels(np.empty((0, DIM), np.float32), 3).tolist() == []


def test_the_smallest_cluster_is_the_setting() -> None:
    vectors = groups([2, 2, 2, 6], seed=3)
    # At 3, the pairs are too small to be clusters.
    assert _partition(labels(vectors, 3)) == [[0], [1], [2], [3], [4], [5], list(range(6, 12))]
    # At 2 they can be, though never with each other.
    at_2 = _partition(labels(vectors, 2))
    assert list(range(6, 12)) in at_2
    assert [0, 1] in at_2 and [4, 5] in at_2


def test_unlike_faces_are_never_in_one_cluster() -> None:
    # Strangers are all about equally far apart: HDBSCAN alone can call that a
    # sparse cluster, or put one in a group it isn't like.
    rng = np.random.default_rng(50)
    strangers = _unit(rng.normal(size=(12, DIM)))
    vectors = np.concatenate([groups([6, 6], seed=5), strangers])
    found = _partition(labels(vectors, 3))
    assert list(range(0, 6)) in found and list(range(6, 12)) in found
    assert all(len(c) == 1 for c in found if c[0] >= 12)


def test_the_graph_links_each_face_to_its_nearest_both_ways() -> None:
    vectors = groups([4, 4], seed=4)
    graph = neighbour_graph(vectors, 2)
    dense = graph.distances.toarray()
    assert np.allclose(dense, dense.T)
    assert np.all(np.diag(dense) == 0)
    # Each face's two nearest are in its own group; the groups are joined once,
    # at the largest distance there is.
    for row in range(8):
        near = np.flatnonzero((dense[row] > 0) & (dense[row] < 2))
        assert len(near) >= 2
        assert all((n < 4) == (row < 4) for n in near)
    assert np.count_nonzero(dense == 2.0) == 2
    # Distances are Euclidean, sqrt(2 - 2 cos).
    i, j = np.argwhere((dense > 0) & (dense < 2))[0]
    assert np.isclose(dense[i, j], np.sqrt(2 - 2 * vectors[i] @ vectors[j]), atol=1e-5)
    # Linked where they're alike, which a group's faces are and the groups aren't.
    links = graph.links.toarray()
    assert np.array_equal(links > 0, (dense > 0) & (dense < 2))


def test_neighbours_too_unlike_are_as_far_apart_as_can_be() -> None:
    rng = np.random.default_rng(6)
    dense = neighbour_graph(_unit(rng.normal(size=(6, DIM))), 3).distances.toarray()
    assert set(np.unique(dense).tolist()) == {0.0, 2.0}


def test_the_same_face_twice_is_still_linked() -> None:
    vectors = np.concatenate([groups([5, 4]), groups([5, 4])[:1]])
    found = labels(vectors, 3)
    assert found[0] == found[9]


def _crowd(count: int, seed: int) -> NDArray[np.float32]:
    """Strangers, each a mix of 3 of 200 traits: a face shares a trait with a few
    others, so it's about 0.4 alike to its nearest and unlike nearly every other,
    with no dense groups. On the real library's leftover faces (#239) HDBSCAN's
    default selection took such a crowd for one cluster: here, 236 of 400."""
    rng = np.random.default_rng(seed)
    traits = _unit(rng.normal(size=(200, DIM)))
    picks = [traits[rng.choice(200, 3, replace=False)].sum(axis=0) for _ in range(count)]
    return _unit(np.stack(picks).astype(np.float64))


def test_cohesion_is_the_mean_similarity_between_pairs() -> None:
    vectors = groups([4, 3], spread=0.05, seed=7)
    sims = vectors @ vectors.T
    pairs = sims[np.triu_indices(len(vectors), 1)]
    assert cohesion(vectors) == pytest.approx(float(pairs.mean()), abs=1e-5)
    assert cohesion(vectors[:1]) == 1.0


def test_a_crowd_of_strangers_is_never_one_big_cluster() -> None:
    crowd = _crowd(400, seed=1)
    assert cohesion(crowd) < COHESION
    vectors = np.concatenate([groups([6], seed=9), crowd])
    found = _partition(labels(vectors, 3))
    assert list(range(6)) in found
    assert max(len(c) for c in found if c[0] >= 6) < 30
    assert all(cohesion(vectors[c]) >= COHESION for c in found)
