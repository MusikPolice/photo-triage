"""InsightFace on the face fixtures (dev-environment §6, model tier): the `faces`
stage finds the faces each photo has, drops the background face under
`FACE_MIN_SIZE`, and a person's faces are nearer each other than anyone else's, so
clustering puts each person's in one cluster.

Needs the bootstrap's `buffalo_l` pack in `~/.cache/photo-triage/models`. `just
test-models`. Skips without it.
"""

from pathlib import Path

import numpy as np
import pytest
from numpy.typing import NDArray

from photo_triage.ml.faces import DETECTOR_FILE, InsightFaces, pack_dir
from photo_triage.pipeline.face_clusters import labels
from photo_triage.pipeline.faces import kept, open_upright
from photo_triage.pipeline.recognize import best_matches
from photo_triage.settings import DEFAULT_MODELS_DIR, Settings

pytestmark = pytest.mark.models

FACES = Path(__file__).parents[1] / "fixtures" / "synthetic" / "faces"
PEOPLE = ("williams", "whitson", "wilmore")
PROFILE = "wilmore-2009-profile"
"""Too far turned for ArcFace to match it to the others (0.14 to 0.22): a face to
find, not to recognise."""
EXPECTED_FACES = {"wilmore-williams-2024": 2, "background-face": 1}
"""Faces kept where there isn't one: the group photo's two, and the background
photo's one at 66 px, its 31 px face dropped."""

if not (pack_dir(DEFAULT_MODELS_DIR) / DETECTOR_FILE).is_file():
    pytest.skip(
        f"No InsightFace pack in {pack_dir(DEFAULT_MODELS_DIR)}: run scripts/bootstrap.sh",
        allow_module_level=True,
    )

DEFAULTS = Settings(photo_dir=Path("/nonexistent"))


@pytest.fixture(scope="module")
def model() -> InsightFaces:
    return InsightFaces(DEFAULT_MODELS_DIR, threads=4, score_floor=0.3)


@pytest.fixture(scope="module")
def found(model: InsightFaces) -> dict[str, NDArray[np.float32]]:
    """Each photo's kept faces' vectors, at the default size and threshold."""
    vectors: dict[str, NDArray[np.float32]] = {}
    for path in sorted(FACES.glob("*.jpg")):
        upright = open_upright(path)
        faces = kept(
            model.detect(upright.picture),
            upright.scale,
            DEFAULTS.face_min_size,
            DEFAULTS.face_detection_threshold,
        )
        vectors[path.stem] = model.embed(upright.picture, faces)
    return vectors


def test_each_photo_has_the_faces_it_should(found: dict[str, NDArray[np.float32]]) -> None:
    assert len(found) == 14
    assert {name: len(v) for name, v in found.items()} == {
        name: EXPECTED_FACES.get(name, 1) for name in found
    }


def test_the_background_face_is_found_and_dropped_for_its_size(model: InsightFaces) -> None:
    upright = open_upright(FACES / "background-face.jpg")
    faces = model.detect(upright.picture)
    sizes = sorted(min(f.width, f.height) for f in faces)
    assert len(faces) == 2
    assert sizes[0] < DEFAULTS.face_min_size <= sizes[1]


def test_a_persons_faces_are_nearer_each_other_than_anyone_elses(
    found: dict[str, NDArray[np.float32]],
) -> None:
    solo = {
        name: v[0]
        for name, v in found.items()
        if name.split("-")[0] in PEOPLE and name not in (PROFILE, "wilmore-williams-2024")
    }
    for name, vector in solo.items():
        person = name.split("-")[0]
        same = [
            vector @ v for other, v in solo.items() if other != name and other.startswith(person)
        ]
        others = [vector @ v for other, v in solo.items() if not other.startswith(person)]
        assert len(same) == (2 if person == "wilmore" else 3), name  # less the profile
        assert min(same) > max(others), name
        assert min(same) > 0.4 and max(others) < 0.2, name


def test_the_pair_matches_each_of_them(found: dict[str, NDArray[np.float32]]) -> None:
    pair = found["wilmore-williams-2024"]
    for person in ("williams", "wilmore"):
        mine = found[f"{person}-2012" if person == "williams" else "wilmore-2014"][0]
        assert max(float(face @ mine) for face in pair) > 0.4, person


def test_vectors_have_length_one(found: dict[str, NDArray[np.float32]]) -> None:
    for name, vectors in found.items():
        assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-5), name


def test_each_persons_faces_land_in_one_cluster(found: dict[str, NDArray[np.float32]]) -> None:
    names = [(name, i) for name, v in found.items() for i in range(len(v))]
    vectors = np.concatenate(list(found.values())).astype(np.float32)
    clusters = labels(vectors, DEFAULTS.face_cluster_min_size)
    by_cluster: dict[int, set[str]] = {}
    for (name, i), cluster_id in zip(names, clusters.tolist(), strict=True):
        # The pair's left face is Wilmore's, the right Williams's.
        person = ("wilmore", "williams")[i] if name == "wilmore-williams-2024" else name
        by_cluster.setdefault(cluster_id, set()).add(person.split("-")[0])
    clusters_of = {
        person: [c for c, people in by_cluster.items() if person in people] for person in PEOPLE
    }
    # The profile is turned far enough that it may stand alone, but it's never with
    # anyone else.
    profile = clusters[names.index((PROFILE, 0))]
    assert by_cluster[profile] == {"wilmore"}
    for person, ids in clusters_of.items():
        mine = [
            c
            for c in ids
            if not (person == "wilmore" and c == profile and np.sum(clusters == c) == 1)
        ]
        assert len(mine) == 1, person
        assert by_cluster[mine[0]] == {person}, person
    assert by_cluster[clusters[names.index(("background-face", 0))]] == {"background"}


def test_with_one_photo_of_each_person_labelled_their_others_are_recognised(
    found: dict[str, NDArray[np.float32]],
) -> None:
    labels = {"williams": "williams-2004", "whitson": "whitson-2001", "wilmore": "wilmore-2014"}
    people = {name: n for n, name in enumerate(PEOPLE)}
    labelled = np.stack([found[stem][0] for stem in labels.values()]).astype(np.float32)
    ids = np.array([people[p] for p in labels], np.int64)
    rest = [
        (stem, i)
        for stem, vectors in found.items()
        for i in range(len(vectors))
        if stem not in labels.values() and stem != PROFILE
    ]
    matches = best_matches(
        np.stack([found[stem][i] for stem, i in rest]).astype(np.float32), labelled, ids
    )
    for (stem, i), match in zip(rest, matches, strict=True):
        assert match is not None, stem
        person = (
            ("wilmore", "williams")[i] if stem == "wilmore-williams-2024" else stem.split("-")[0]
        )
        if person in people:
            assert match.person_id == people[person], stem
            assert match.similarity >= DEFAULTS.face_match_threshold, (stem, match.similarity)
        else:  # the background stranger is nobody's
            assert match.similarity < DEFAULTS.face_match_borderline, (stem, match.similarity)
