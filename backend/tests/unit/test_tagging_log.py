"""`TaggingLog`, the tagging summary the worker logs when it goes idle (#268)."""

import logging

import pytest

from photo_triage.ml.tagger import Tagging, Timings
from photo_triage.pipeline.tagging import RELOAD_S, TaggingLog


def _tagging(load_s: float) -> Tagging:
    timings = Timings(
        total_s=load_s + 3, load_s=load_s, prompt_tokens=1, prompt_s=1, reply_tokens=1, reply_s=1
    )
    return Tagging("A photo.", ("photo",), timings)


def test_the_summary_counts_photos_reloads_and_failures(caplog: pytest.LogCaptureFixture) -> None:
    log = TaggingLog()
    log.tagged(50.0, _tagging(RELOAD_S + 100), now_s=1000.0)  # loaded the model first
    log.tagged(40.0, _tagging(0.1), now_s=1040.0)
    log.tagged(60.0, _tagging(0.1), now_s=1100.0)
    log.unavailable += 2
    log.failures += 1

    with caplog.at_level(logging.INFO):
        log.summarize(now_s=1100.0)
        log.summarize(now_s=1200.0)  # nothing since: no line

    (line,) = [r.getMessage() for r in caplog.records]
    # Three photos in the 150 s since the first started.
    assert line == (
        "Tagging summary: 3 photo(s), median 50.0 s a photo, 1.20 a minute, "
        "1 model reload(s), 2 time(s) Ollama wasn't answering, 1 failure(s)"
    )


def test_a_summary_with_nothing_tagged_says_so(caplog: pytest.LogCaptureFixture) -> None:
    log = TaggingLog()
    log.unavailable += 1
    with caplog.at_level(logging.INFO):
        log.summarize(now_s=10.0)
    assert "0 photo(s), none tagged, 0 model reload(s), 1 time(s)" in caplog.records[0].getMessage()
