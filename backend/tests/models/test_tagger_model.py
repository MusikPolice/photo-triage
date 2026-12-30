"""The default Ollama model captions and tags a fixture photo (dev-environment §6,
model tier, #266): its reply parses into a description and some tags.

Needs Ollama answering at `OLLAMA_URL` (default here `http://localhost:11434`, as
`just dev` runs it). It pulls `OLLAMA_MODEL` (default `moondream`) if missing.
`just test-models`. Skips without Ollama.
"""

import os
from pathlib import Path

import pytest

from photo_triage.ml.tagger import OllamaTagger, TaggerUnavailableError
from photo_triage.pipeline.faces import open_upright
from photo_triage.settings import Settings

pytestmark = pytest.mark.models

FACES = Path(__file__).parents[1] / "fixtures" / "synthetic" / "faces"

TAGGER = OllamaTagger(
    os.environ.get("OLLAMA_URL", "http://localhost:11434"),
    Settings(photo_dir=Path("/nonexistent")).ollama_model,
)

try:
    TAGGER.has_model()
except TaggerUnavailableError as e:
    pytest.skip(f"{e}: start it with `just dev`", allow_module_level=True)


def test_the_default_model_captions_and_tags_a_photo() -> None:
    picture = open_upright(FACES / "wilmore-williams-2024.jpg").picture

    tagging = TAGGER.tag(picture, ["Butch Wilmore", "Suni Williams"])

    assert len(tagging.description.split()) >= 3
    assert tagging.tags
    assert all(tag == tag.lower() for tag in tagging.tags)
