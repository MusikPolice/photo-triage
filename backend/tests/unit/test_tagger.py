"""The tagger's prompt, reply parsing, picture encoding and fake
(`photo_triage.ml.tagger`, plan §6.6, #266)."""

import contextlib
import io
import json

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from PIL import Image

from photo_triage.ml.tagger import (
    IMAGE_LONG_EDGE_PX,
    MAX_DESCRIPTION_CHARS,
    MAX_TAG_CHARS,
    MAX_TAGS,
    REPLY_SCHEMA,
    FakeTagger,
    TaggerReplyError,
    Tagging,
    Timings,
    clean_tags,
    encode,
    parse_reply,
    prompt,
)


def test_the_prompt_asks_for_json_with_a_description_and_tags() -> None:
    text = prompt()

    assert "JSON" in text
    assert '"description"' in text
    assert '"tags"' in text
    assert "people in it" not in text


@pytest.mark.parametrize(
    ("people", "named"),
    [
        (["Tony"], "The people in it are Tony."),
        (["Tony", "Ann"], "The people in it are Tony and Ann."),
        (["Tony", "Ann", "Bo"], "The people in it are Tony, Ann and Bo."),
        (["Tony", " ", ""], "The people in it are Tony."),
    ],
)
def test_the_prompt_names_the_labelled_people(people: list[str], named: str) -> None:
    assert named in prompt(people)


def test_blank_names_leave_the_people_out() -> None:
    assert prompt(["", "  "]) == prompt()


def test_a_reply_gives_its_description_and_tags() -> None:
    reply = json.dumps({"description": "A dog on a beach.", "tags": ["Dog", " beach ", "dog"]})

    assert parse_reply(reply) == Tagging("A dog on a beach.", ("dog", "beach"))


def test_a_reply_in_a_code_fence_is_read() -> None:
    reply = '```json\n{"description": "Snow.", "tags": ["snow"]}\n```'

    assert parse_reply(reply) == Tagging("Snow.", ("snow",))


def test_tags_given_as_one_string_are_split_on_commas() -> None:
    reply = json.dumps({"description": "Cake.", "tags": "cake, candles,Birthday"})

    assert parse_reply(reply).tags == ("cake", "candles", "birthday")


def test_field_names_are_read_in_any_case_and_other_fields_ignored() -> None:
    reply = json.dumps({"Description": "Cake.", "TAGS": ["cake"], "mood": "happy"})

    assert parse_reply(reply) == Tagging("Cake.", ("cake",))


def test_tags_that_are_not_text_are_dropped() -> None:
    reply = json.dumps({"description": "Cake.", "tags": ["cake", 3, None, ["x"]]})

    assert parse_reply(reply).tags == ("cake",)


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "A dog on a beach.",
        '{"description": "cut short',
        "[]",
        '"just text"',
        json.dumps({"tags": ["dog"]}),
        json.dumps({"description": "", "tags": ["dog"]}),
        json.dumps({"description": 4, "tags": ["dog"]}),
        json.dumps({"description": "A dog."}),
        json.dumps({"description": "A dog.", "tags": {"dog": 1}}),
    ],
)
def test_an_unusable_reply_is_a_reply_error(reply: str) -> None:
    with pytest.raises(TaggerReplyError):
        parse_reply(reply)


def test_a_long_description_is_cut_at_a_word() -> None:
    words = "word " * 200
    description = parse_reply(json.dumps({"description": words, "tags": []})).description

    assert len(description) <= MAX_DESCRIPTION_CHARS
    assert description.endswith("word…")


CUT_OFF = (
    "Two people are lying on a space shuttle, with one person smiling and the other "
    "person looking at the camera. The space shuttle has a white door and a blue and "
    "white sticker on it. The people are wearing blue and black clothing. The sky is "
    "visible in the background. The time of day is daytime. The wx"
)
"""moondream's description of the face fixture, stopped at the schema's 300
characters (#266)."""


def test_a_description_cut_off_at_the_limit_keeps_its_whole_sentences() -> None:
    assert len(CUT_OFF) == MAX_DESCRIPTION_CHARS

    description = parse_reply(json.dumps({"description": CUT_OFF, "tags": []})).description

    assert description == CUT_OFF.removesuffix(" The wx")


def test_a_short_description_is_kept_as_it_is() -> None:
    reply = json.dumps({"description": "  A dog   on a beach ", "tags": []})

    assert parse_reply(reply).description == "A dog on a beach"


def test_the_schema_bounds_what_the_server_lets_the_model_write() -> None:
    properties = REPLY_SCHEMA["properties"]

    assert properties["description"]["maxLength"] == MAX_DESCRIPTION_CHARS
    assert properties["tags"]["maxItems"] == MAX_TAGS
    assert properties["tags"]["items"]["maxLength"] == MAX_TAG_CHARS


def test_tags_are_cleaned_deduplicated_and_capped() -> None:
    tags = ["  Sunny   Day ", "#beach", "sunny day", "", "x" * (MAX_TAG_CHARS + 1), "sand."]
    tags += [f"tag {n}" for n in range(MAX_TAGS * 2)]

    cleaned = clean_tags(tags)

    assert cleaned[:3] == ("sunny day", "beach", "sand")
    assert len(cleaned) == MAX_TAGS


@given(st.text())
def test_any_text_parses_or_is_a_reply_error(text: str) -> None:
    with contextlib.suppress(TaggerReplyError):
        parse_reply(text)


@given(
    st.dictionaries(
        st.sampled_from(["description", "tags", "other"]),
        st.one_of(st.text(), st.lists(st.one_of(st.text(), st.integers())), st.none()),
    )
)
def test_any_json_object_parses_or_is_a_reply_error(reply: dict[str, object]) -> None:
    try:
        tagging = parse_reply(json.dumps(reply))
    except TaggerReplyError:
        return
    assert tagging.description.strip()
    assert len(tagging.description) <= MAX_DESCRIPTION_CHARS


@given(st.lists(st.text()))
def test_cleaned_tags_are_lowercase_trimmed_unique_and_few(tags: list[str]) -> None:
    cleaned = clean_tags(tags)

    assert len(cleaned) <= MAX_TAGS
    assert len(set(cleaned)) == len(cleaned)
    for tag in cleaned:
        assert tag
        assert tag == tag.lower()
        assert tag == " ".join(tag.split())
        assert len(tag) <= MAX_TAG_CHARS


def _decoded(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


@pytest.mark.parametrize(("width", "height"), [(4032, 3024), (3024, 4032), (2000, 2000)])
def test_a_large_picture_is_sent_as_a_jpeg_scaled_to_the_long_edge(width: int, height: int) -> None:
    picture = np.zeros((height, width, 3), np.uint8)

    image = _decoded(encode(picture))

    assert image.format == "JPEG"
    assert max(image.size) == IMAGE_LONG_EDGE_PX
    assert image.size[0] / image.size[1] == pytest.approx(width / height, rel=0.01)


def test_a_small_picture_is_sent_at_its_own_size() -> None:
    image = _decoded(encode(np.zeros((240, 320, 3), np.uint8)))

    assert image.size == (320, 240)


def _filled(rgb: tuple[int, int, int]) -> np.ndarray:
    return np.full((48, 64, 3), rgb, np.uint8)


def test_the_fake_tags_a_picture_by_its_colour_and_people() -> None:
    fake = FakeTagger()

    assert fake.tag(_filled((210, 30, 30))) == Tagging("A mostly red photo.", ("fake", "red"))
    assert fake.tag(_filled((30, 70, 210)), ["Tony", "Ann"]) == Tagging(
        "A mostly blue photo with Tony and Ann.", ("fake", "blue", "people")
    )


def test_the_fake_gives_the_same_picture_the_same_answer() -> None:
    picture = np.random.default_rng(1).integers(0, 255, (48, 64, 3), np.uint8)

    assert FakeTagger().tag(picture) == FakeTagger().tag(picture.copy())


def test_timings_come_from_ollamas_answer_or_not_at_all() -> None:
    answer = {
        "total_duration": 3_000_000_000,
        "load_duration": 9_000_000_000,
        "prompt_eval_count": 300,
        "prompt_eval_duration": 2_000_000_000,
        "eval_count": 40,
        "eval_duration": 500_000_000,
    }
    timings = Timings.from_answer(answer)
    assert timings == Timings(
        total_s=3.0, load_s=9.0, prompt_tokens=300, prompt_s=2.0, reply_tokens=40, reply_s=0.5
    )
    assert timings is not None
    assert timings.describe() == (
        "total 3.0 s, load 9.0 s, prompt 300 tokens in 2.0 s, reply 40 in 0.5 s"
    )
    assert Timings.from_answer({"response": "{}"}) is None
