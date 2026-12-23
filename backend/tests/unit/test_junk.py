"""Zero-shot junk detection's arithmetic, with made-up and fake embeddings (plan §6.8)."""

import numpy as np
import pytest

from photo_triage.ml import FakeClip
from photo_triage.pipeline import junk
from photo_triage.pipeline.junk import ORDINARY, PROMPTS, JunkDetector, prompts_digest
from photo_triage.settings import Settings
from photo_triage.worker.queue import Stage
from photo_triage.worker.stages import item_stages


def test_the_prompts_name_the_plan_s_six_kinds_and_ordinary_photos() -> None:
    labels = [label for label, _ in PROMPTS]
    assert labels[0] == ORDINARY
    assert labels.count(ORDINARY) > 1  # the decoys
    assert len(PROMPTS) == len(set(PROMPTS))
    assert set(labels) == set(
        [
            ORDINARY,
            "screenshot",
            "receipt",
            "document",
            "whiteboard",
            "accidental shot",
            "blank frame",
        ]
    )


def test_changing_the_prompts_changes_the_quality_stage_s_version(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = item_stages(settings)[Stage.QUALITY].version
    monkeypatch.setattr(junk, "PROMPTS", (*PROMPTS[:-1], ("blank frame", "an empty photo")))
    assert prompts_digest() != prompts_digest(PROMPTS)
    assert item_stages(settings)[Stage.QUALITY].version != before


def test_the_score_is_the_softmax_probability_of_the_likeliest_junk_kind() -> None:
    labels = [ORDINARY, "screenshot", "receipt"]
    vectors = np.eye(3, dtype=np.float32)
    detector = JunkDetector(labels, vectors, logit_scale=10.0)
    vector = np.array([0.6, 0.0, 0.8], dtype=np.float32)

    found = detector.detect(vector)

    logits = 10.0 * np.array([0.6, 0.0, 0.8])
    expected = np.exp(logits) / np.exp(logits).sum()
    assert found.label == "receipt"
    assert found.score == pytest.approx(expected[2])


def test_an_ordinary_photo_still_gets_its_likeliest_junk_kind_with_a_low_score() -> None:
    detector = JunkDetector([ORDINARY, "screenshot", "receipt"], np.eye(3, dtype=np.float32))
    found = detector.detect(np.array([1.0, 0.1, 0.0], dtype=np.float32))
    assert found.label == "screenshot"
    assert found.score < 0.01
    assert detector.probabilities(np.array([1.0, 0.1, 0.0], dtype=np.float32)).sum() == (
        pytest.approx(1.0)
    )


def test_with_the_fake_embedder_the_scores_are_deterministic() -> None:
    vectors = FakeClip("ViT-B-32").embed_texts([f"picture {n}" for n in range(20)])
    first = [JunkDetector.embed(FakeClip("ViT-B-32")).detect(v) for v in vectors]
    again = [JunkDetector.embed(FakeClip("ViT-B-32")).detect(v) for v in vectors]
    assert first == again
    assert {f.label for f in first} <= {label for label, _ in PROMPTS} - {ORDINARY}


def test_the_prompts_need_an_ordinary_photo() -> None:
    with pytest.raises(ValueError, match="ordinary"):
        JunkDetector(["screenshot", "receipt"], np.eye(2, dtype=np.float32))


def test_a_picture_like_a_decoy_scores_low_for_junk() -> None:
    # A decoy is an ordinary photo: a picture nearest it gets a junk label, but a
    # low score, as one nearest "a photo" does.
    labels = [ORDINARY, ORDINARY, "receipt"]
    vectors = np.eye(3, dtype=np.float32)
    detector = JunkDetector(labels, vectors)
    found = detector.detect(np.array([0.0, 1.0, 0.2], dtype=np.float32))
    assert found.label == "receipt"
    assert found.score < 0.01
