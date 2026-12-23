"""Zero-shot junk detection (plan §6.8): an item's CLIP embedding against a text
prompt for each kind of junk and one for an ordinary photo.

The probabilities are the softmax of the cosine similarities times `LOGIT_SCALE`,
CLIP's own scale for turning similarities into logits, over every prompt in
`PROMPTS`, the ordinary photos' included. There are several ordinary photos, decoys
for the ordinary pictures CLIP otherwise takes for junk. The junk label is the junk kind with the
highest probability, and the junk score is that probability. So a picture nearer
the ordinary photo's prompt than any junk kind's still gets a label, but a low
score.

The prompts are embedded once per worker, with CLIP's text encoder. Their digest
is part of the `quality` stage's fingerprint, so changing them scores the library
again.
"""

import hashlib
import json
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from photo_triage.ml import ClipEmbedder

ORDINARY = "ordinary"
"""The label of the ordinary photo's prompt: never a junk label."""

PROMPTS: tuple[tuple[str, str], ...] = (
    (ORDINARY, "a photo"),
    # Decoys: ordinary photos that look like junk to CLIP when "a photo" is their
    # only alternative. On the real library, without them, bright and washed-out
    # photos scored as receipts and whiteboards; with them, junk above 0.7 fell from
    # 1,277 items to 621, and every item scoring above 0.95 as a receipt, whiteboard,
    # document or screenshot stayed above 0.7 (#179).
    (ORDINARY, "a photo of a bright sky"),
    (ORDINARY, "an overexposed photo"),
    (ORDINARY, "a black and white photo"),
    (ORDINARY, "a photo of snow"),
    (ORDINARY, "a photo of a white wall"),
    (ORDINARY, "a photo of people"),
    (ORDINARY, "a landscape photo"),
    (ORDINARY, "a photo of a room"),
    # Ordinary too: kinds of junk that flagged almost only ordinary photos. In a
    # review of the real library's thumbnails scoring above 0.6, 3 of 73 taken for
    # screenshots really were one, 2 of 106 for whiteboards and none of 236 for
    # receipts (#179). Their prompts stay, so the pictures they draw don't go to
    # the kinds that are flagged instead.
    (ORDINARY, "a screenshot of a phone or computer screen"),
    (ORDINARY, "a photo of a receipt"),
    ("document", "a photo of a document"),
    (ORDINARY, "a photo of a whiteboard"),
    ("accidental shot", "an accidental photo taken in a pocket"),
    ("blank frame", "a blank, featureless photo"),
)
"""Each kind's label, as shown to the user, and its prompt: plan §6.8's three kinds of
junk, and ordinary photos, which share the `ORDINARY` label."""

LOGIT_SCALE = 100.0
"""CLIP's learned temperature for ViT-B/32 (`logit_scale.exp()`)."""


def prompts_digest(prompts: tuple[tuple[str, str], ...] | None = None) -> str:
    """A short digest of the prompts, `PROMPTS` by default, for the stage's
    fingerprint."""
    chosen = PROMPTS if prompts is None else prompts
    return hashlib.sha256(json.dumps(chosen).encode()).hexdigest()[:12]


@dataclass(frozen=True)
class Junk:
    label: str
    score: float


class JunkDetector:
    """The prompts, embedded."""

    def __init__(
        self, labels: list[str], vectors: NDArray[np.float32], logit_scale: float = LOGIT_SCALE
    ) -> None:
        if ORDINARY not in labels or len(labels) < 2:
            raise ValueError("the prompts need an ordinary photo and a kind of junk")
        self.labels = labels
        self.vectors = vectors.astype(np.float32)
        self.logit_scale = logit_scale

    @classmethod
    def embed(
        cls, embedder: ClipEmbedder, prompts: tuple[tuple[str, str], ...] | None = None
    ) -> "JunkDetector":
        """`prompts`, `PROMPTS` by default, embedded with `embedder`."""
        chosen = PROMPTS if prompts is None else prompts
        labels = [label for label, _ in chosen]
        return cls(labels, embedder.embed_texts([text for _, text in chosen]))

    def probabilities(self, vector: NDArray[np.float32]) -> NDArray[np.float64]:
        """The softmax over every prompt, in order."""
        logits = self.logit_scale * (self.vectors.astype(np.float64) @ vector.astype(np.float64))
        exp = np.exp(logits - logits.max())
        return exp / exp.sum()

    def detect(self, vector: NDArray[np.float32]) -> Junk:
        """The most likely kind of junk, and its probability."""
        probabilities = self.probabilities(vector)
        best = max(
            (i for i, label in enumerate(self.labels) if label != ORDINARY),
            key=lambda i: probabilities[i],
        )
        return Junk(self.labels[best], float(probabilities[best]))
