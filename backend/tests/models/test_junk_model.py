"""Zero-shot junk detection with the real CLIP on the tier-1 fixtures (dev-environment
§6, model tier): the screenshot is labelled a screenshot, and scores above every scene.

The scenes are flat drawings, which CLIP reads as screens too: they score 0.4 to 0.7
as screenshots. So this checks the order, not `JUNK_THRESHOLD`, which #179 calibrates
on the real library. Needs the export in `~/.cache/photo-triage/models/clip`
(`scripts/bootstrap.sh`). `just test-models`.
"""

from pathlib import Path

import pillow_heif
import pytest
from PIL import Image

from photo_triage.ml import OnnxClip
from photo_triage.pipeline.junk import JunkDetector
from photo_triage.settings import DEFAULT_MODELS_DIR

pytestmark = pytest.mark.models
pillow_heif.register_heif_opener()  # pyright: ignore[reportUnknownMemberType]

SYNTHETIC = Path(__file__).parents[1] / "fixtures" / "synthetic"
MODEL = "ViT-B-32"
SCENES = [f"scenes/scene-0{n}.jpg" for n in range(1, 7)]
SCREENSHOT = "quality/screenshot.jpg"


def _open(name: str) -> Image.Image:
    with Image.open(SYNTHETIC / name) as image:
        image.load()
        return image.convert("RGB")


def test_the_screenshot_is_labelled_a_screenshot_and_scores_above_every_scene() -> None:
    clip = OnnxClip(DEFAULT_MODELS_DIR, MODEL, threads=4)
    detector = JunkDetector.embed(clip)
    names = [SCREENSHOT, *SCENES]
    found = dict(
        zip(
            names,
            (detector.detect(v) for v in clip.embed_images([_open(n) for n in names])),
            strict=True,
        )
    )

    screenshot = found[SCREENSHOT]
    assert screenshot.label == "screenshot"
    assert screenshot.score > max(found[s].score for s in SCENES), found
