"""Zero-shot junk detection with the real CLIP on the tier-1 fixtures (dev-environment
§6, model tier): the screenshot's likeliest prompt is the screenshot's, which counts as
an ordinary photo since #179, so it isn't flagged as junk.

Needs the export in `~/.cache/photo-triage/models/clip` (`scripts/bootstrap.sh`).
`just test-models`.
"""

from pathlib import Path

import pillow_heif
import pytest
from PIL import Image

from photo_triage.ml import OnnxClip
from photo_triage.pipeline.junk import PROMPTS, JunkDetector
from photo_triage.settings import DEFAULT_MODELS_DIR, Settings

pytestmark = pytest.mark.models
pillow_heif.register_heif_opener()  # pyright: ignore[reportUnknownMemberType]

SYNTHETIC = Path(__file__).parents[1] / "fixtures" / "synthetic"
MODEL = "ViT-B-32"
SCREENSHOT = "quality/screenshot.jpg"


def _open(name: str) -> Image.Image:
    with Image.open(SYNTHETIC / name) as image:
        image.load()
        return image.convert("RGB")


def test_the_screenshot_prompt_takes_the_screenshot_so_it_isn_t_flagged() -> None:
    clip = OnnxClip(DEFAULT_MODELS_DIR, MODEL, threads=4)
    detector = JunkDetector.embed(clip)
    [vector] = clip.embed_images([_open(SCREENSHOT)])

    likeliest = int(detector.probabilities(vector).argmax())
    assert PROMPTS[likeliest][1] == "a screenshot of a phone or computer screen"
    assert detector.detect(vector).score < Settings.model_construct().junk_threshold
