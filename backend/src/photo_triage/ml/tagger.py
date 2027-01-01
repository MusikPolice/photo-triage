"""Captions and tags from a vision model (plan §5, §6.6), behind one interface:
`tag(picture, people)` gives a one-sentence `description` and a flat list of
lowercase `tags` for an upright picture, given the names of the people labelled in
it, which the model may use in the caption.

- `OllamaTagger` asks the Ollama server at `OLLAMA_URL` to run `OLLAMA_MODEL`. It
  pulls the model the first time it's needed, if the server doesn't have it.
- `FakeTagger` answers from the picture's pixels, without Ollama, for the default
  test suite and the end-to-end stack (dev-environment §6).

Failures are of two kinds, which the caller treats differently: `TaggerUnavailable`
when Ollama can't be reached or doesn't answer in time, so that every item would
fail alike and it's worth waiting, and `TaggerReplyError` when it answered but the
answer was unusable, which is about this item and worth a retry.

Ollama is called with the standard library's HTTP client, so the worker needs no
new dependency.
"""

import base64
import io
import json
import logging
import re
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray
from PIL import Image

log = logging.getLogger(__name__)

Picture = NDArray[np.uint8]
"""`[height, width, 3]`, RGB, upright."""

IMAGE_LONG_EDGE_PX = 768
"""The long edge of the JPEG sent to the model. The candidates (plan §5) see far
less than a photo has: moondream's encoder takes 378 px crops, Gemma 3 one 896 px
square, and Qwen2.5-VL spends one token per 28 px square, so 768 px is about 750
tokens to it. Larger costs Qwen time on CPU and the others nothing but the upload;
smaller starts to lose what a caption names, like text on a sign. The bake-off
(#267) can revisit it."""

JPEG_QUALITY = 85
"""Visually lossless for a model, at a fraction of the size of 95."""

MAX_TAGS = 20
"""Tags kept from one reply, in the model's order. Small models sometimes repeat
themselves until they run out of tokens; a photo needs nowhere near this many."""

MAX_TAG_CHARS = 40
"""A longer "tag" is a sentence the model put in the list, and is dropped."""

MAX_DESCRIPTION_CHARS = 300
"""A description is one sentence. The server stops the model's at this length (see
`REPLY_SCHEMA`), and a description cut off there is trimmed to its last whole
sentence, or else to a word, with an ellipsis."""

MAX_REPLY_TOKENS = 512
"""The most a reply may run to. One within the schema's bounds is about 300 tokens;
this stops a model that loops anyway from spending minutes on one photo."""

GENERATE_TIMEOUT_S = 600.0
"""How long one caption may take. On CPU one takes 15 to 60 s (plan §6.6), and the
first after a while longer, as Ollama loads the model into memory."""

REQUEST_TIMEOUT_S = 10.0
"""For the quick calls: listing the server's models."""

PULL_TIMEOUT_S = 3600.0
"""Pulling a model downloads 1 to 4 GB once."""

KEEP_ALIVE = "15m"
"""How long Ollama keeps the model loaded after a caption. Its default is 5 minutes,
and loading Gemma 3 4B takes about 3 (#267), so a pause between photos, a stage of
higher priority running a while, shouldn't unload it."""

REPLY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "description": {"type": "string", "maxLength": MAX_DESCRIPTION_CHARS},
        "tags": {
            "type": "array",
            "items": {"type": "string", "maxLength": MAX_TAG_CHARS},
            "maxItems": MAX_TAGS,
        },
    },
    "required": ["description", "tags"],
}
"""Ollama's structured output: the server constrains the model's reply to this.
The lengths matter: unbounded, moondream described the face fixture in a loop until
it ran out of tokens, 1,195 of them in 109 s, and the reply wasn't JSON (#266).
Bounded, the server closes the string and the list, and the reply took 10 s. The
reply is still checked, since a server or model may not keep to the schema."""


@dataclass(frozen=True)
class Timings:
    """Ollama's own account of a caption (its reply's `*_duration`, in ns, and
    `*_count` fields), for the log line per photo: a slow `load_s` is the model being
    loaded again, and a slow prompt or reply rate is the machine swapping."""

    total_s: float
    load_s: float
    prompt_tokens: int
    prompt_s: float
    reply_tokens: int
    reply_s: float

    @classmethod
    def from_answer(cls, answer: dict[str, Any]) -> "Timings | None":
        """From Ollama's `/api/generate` answer, or None if it doesn't say."""

        def number(key: str) -> float:
            value = answer.get(key, 0)
            return float(value) if isinstance(value, int | float) else 0.0

        if "total_duration" not in answer:
            return None
        return cls(
            total_s=number("total_duration") / 1e9,
            load_s=number("load_duration") / 1e9,
            prompt_tokens=int(number("prompt_eval_count")),
            prompt_s=number("prompt_eval_duration") / 1e9,
            reply_tokens=int(number("eval_count")),
            reply_s=number("eval_duration") / 1e9,
        )

    def describe(self) -> str:
        """`total 52.1 s, load 0.1 s, prompt 380 tokens in 41.0 s, reply 90 in 10.9 s`."""
        return (
            f"total {self.total_s:.1f} s, load {self.load_s:.1f} s, "
            f"prompt {self.prompt_tokens} tokens in {self.prompt_s:.1f} s, "
            f"reply {self.reply_tokens} in {self.reply_s:.1f} s"
        )


@dataclass(frozen=True)
class Tagging:
    description: str
    """One plain-language sentence."""
    tags: tuple[str, ...]
    """Lowercase, trimmed, without duplicates, at most `MAX_TAGS`."""
    timings: Timings | None = field(default=None, compare=False)
    """How long the model took, when it says (Ollama does; the fake doesn't). Not part
    of what makes two taggings equal."""


class TaggerError(Exception):
    """Tagging failed."""


class TaggerUnavailableError(TaggerError):
    """Ollama can't be reached, or didn't answer in time."""


class TaggerReplyError(TaggerError):
    """Ollama answered, but not with a usable caption and tags."""


class Tagger(Protocol):
    @property
    def model(self) -> str:
        """The model's name, e.g. `gemma3:4b`, which the stage's version records."""
        ...

    def tag(self, picture: Picture, people: Sequence[str] = ()) -> Tagging:
        """The caption and tags for `picture`, in which `people` are labelled."""
        ...


def prompt(people: Sequence[str] = ()) -> str:
    """What the model is asked, naming the people labelled in the picture, if any."""
    lines = [
        "Describe this photo for a family photo library.",
        "Reply with JSON only, with two fields:",
        '- "description": one plain-language sentence saying what the photo shows.',
        '- "tags": a list of short lowercase keywords for the setting, objects, '
        "activities, colours, weather and time of day, and people by role or "
        "appearance.",
    ]
    names = [name.strip() for name in people if name.strip()]
    if names:
        lines.append(
            f"The people in it are {_listed(names)}. Use their names in the description; "
            "don't add names as tags."
        )
    return "\n".join(lines)


def _listed(names: Sequence[str]) -> str:
    if len(names) == 1:
        return names[0]
    return f"{', '.join(names[:-1])} and {names[-1]}"


_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)


def parse_reply(text: str) -> Tagging:
    """The caption and tags in a model's reply. Raises `TaggerReplyError` if it
    isn't a JSON object with a description and a list of tags."""
    fenced = _FENCE.match(text)
    try:
        reply: object = json.loads(fenced.group(1) if fenced else text)
    except json.JSONDecodeError as e:
        raise TaggerReplyError(f"the reply isn't JSON ({e.msg}): {text[:200]!r}") from None
    if not isinstance(reply, dict):
        raise TaggerReplyError(f"the reply isn't a JSON object: {text[:200]!r}")
    fields: dict[str, object] = {str(k).lower(): v for k, v in reply.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    description = fields.get("description")
    if not isinstance(description, str) or not description.strip():
        raise TaggerReplyError(f"the reply has no description: {text[:200]!r}")
    raw_tags = fields.get("tags")
    if isinstance(raw_tags, str):
        # Some models give one comma-separated string.
        raw_tags = raw_tags.split(",")
    if not isinstance(raw_tags, list):
        raise TaggerReplyError(f"the reply has no list of tags: {text[:200]!r}")
    return Tagging(
        description=_sentence(description),
        tags=clean_tags(t for t in raw_tags if isinstance(t, str)),  # pyright: ignore[reportUnknownVariableType]
    )


def clean_tags(tags: Any) -> tuple[str, ...]:
    """`tags` lowercased and trimmed, with inner spaces collapsed and a leading `#`
    dropped, without empty, overlong or repeated ones, at most `MAX_TAGS`."""
    kept: dict[str, None] = {}
    for tag in tags:
        cleaned = " ".join(str(tag).lower().split()).lstrip("#").strip(" .,;:")
        if cleaned and len(cleaned) <= MAX_TAG_CHARS:
            kept.setdefault(cleaned)
        if len(kept) == MAX_TAGS:
            break
    return tuple(kept)


_SENTENCE_END = re.compile(r"[.!?][\"')]?(?=\s|$)")


def without_names(tagging: Tagging, people: Sequence[str]) -> Tagging:
    """`tagging` without tags that are a labelled person's name: the prompt asks for
    none, but Gemma 3 adds them anyway (#267), and the names reach the file as people
    already (plan §6.10)."""
    names = {" ".join(name.lower().split()) for name in people}
    return replace(tagging, tags=tuple(t for t in tagging.tags if t not in names))


def _sentence(text: str) -> str:
    """`text` with its spaces collapsed, at most `MAX_DESCRIPTION_CHARS`. Text the
    length limit cut off mid-sentence is trimmed to its last whole sentence."""
    text = " ".join(text.split())
    if len(text) > MAX_DESCRIPTION_CHARS:
        text = text[: MAX_DESCRIPTION_CHARS - 1]
    elif len(text) < MAX_DESCRIPTION_CHARS - 1 or _SENTENCE_END.search(text[-2:]):
        return text
    ends = list(_SENTENCE_END.finditer(text))
    if ends:
        return text[: ends[-1].end()]
    return f"{text.rsplit(' ', 1)[0]}…"


def encode(picture: Picture) -> bytes:
    """`picture` as a JPEG whose long edge is at most `IMAGE_LONG_EDGE_PX`."""
    image = Image.fromarray(picture, "RGB")
    image.thumbnail((IMAGE_LONG_EDGE_PX, IMAGE_LONG_EDGE_PX), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=JPEG_QUALITY)
    return out.getvalue()


def generate_request(model: str, picture: Picture, people: Sequence[str] = ()) -> dict[str, Any]:
    """The body of Ollama's `/api/generate` request for `picture`: the same for the
    NUC's own Ollama and for another machine's, which gets it from the NUC (#277)."""
    return {
        "model": model,
        "prompt": prompt(people),
        "images": [base64.b64encode(encode(picture)).decode("ascii")],
        "format": REPLY_SCHEMA,
        "stream": False,
        # The same photo should get the same caption each time.
        "options": {"temperature": 0, "num_predict": MAX_REPLY_TOKENS},
        # A thinking model (Qwen3-VL) otherwise spends every token reasoning and
        # answers nothing (#267).
        "think": False,
        "keep_alive": KEEP_ALIVE,
    }


def tagging_from_answer(answer: dict[str, Any], people: Sequence[str] = ()) -> Tagging:
    """The caption and tags in Ollama's `/api/generate` answer, with its timings.
    Raises `TaggerReplyError` if it has none usable."""
    response = answer.get("response")
    if not isinstance(response, str):
        raise TaggerReplyError(f"Ollama's answer has no response: {str(answer)[:200]}")
    return replace(
        without_names(parse_reply(response), people), timings=Timings.from_answer(answer)
    )


class OllamaTagger:
    """`model` on the Ollama server at `url`, e.g. `http://ollama:11434`. Before its
    first caption it checks the server has the model, and pulls it if not."""

    def __init__(
        self, url: str, model: str, generate_timeout_s: float = GENERATE_TIMEOUT_S
    ) -> None:
        self._url = url.rstrip("/")
        self._model = model
        self._generate_timeout_s = generate_timeout_s
        self._ready = False

    @property
    def model(self) -> str:
        return self._model

    def tag(self, picture: Picture, people: Sequence[str] = ()) -> Tagging:
        self.ensure_model()
        answer = self._call(
            "/api/generate",
            generate_request(self._model, picture, people),
            self._generate_timeout_s,
        )
        return tagging_from_answer(answer, people)

    def has_model(self) -> bool:
        """Whether the server has the model. Raises `TaggerUnavailableError`."""
        answer = self._call("/api/tags", None, REQUEST_TIMEOUT_S)
        models: object = answer.get("models")
        names: set[str] = set()
        for entry in models if isinstance(models, list) else []:  # pyright: ignore[reportUnknownVariableType]
            if isinstance(entry, dict):
                names.add(str(entry.get("name")))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        # `moondream` is `moondream:latest` to the server.
        wanted = self._model if ":" in self._model else f"{self._model}:latest"
        return wanted in names or self._model in names

    def ensure_model(self) -> None:
        """Pull the model if the server doesn't have it; once per tagger."""
        if self._ready:
            return
        if not self.has_model():
            log.info("Ollama doesn't have %s; pulling it (once, 1 to 4 GB)", self._model)
            started = time.monotonic()
            answer = self._call(
                "/api/pull", {"model": self._model, "stream": False}, PULL_TIMEOUT_S
            )
            if answer.get("status") != "success":
                raise TaggerError(f"Ollama couldn't pull {self._model}: {str(answer)[:200]}")
            log.info("Pulled %s in %.0f s", self._model, time.monotonic() - started)
        self._ready = True

    def _call(self, path: str, body: dict[str, Any] | None, timeout_s: float) -> dict[str, Any]:
        url = f"{self._url}{path}"
        request = urllib.request.Request(
            url,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="GET" if body is None else "POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                raw: bytes = response.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:200]
            raise TaggerReplyError(f"Ollama answered {e.code} to {path}: {detail}") from None
        except (urllib.error.URLError, OSError) as e:
            # Refused, unresolvable, or timed out (TimeoutError is an OSError).
            reason = e.reason if isinstance(e, urllib.error.URLError) else e
            if isinstance(reason, TimeoutError):
                reason = f"no answer within {timeout_s:g} s"
            raise TaggerUnavailableError(
                f"Ollama at {self._url} can't be reached: {reason}"
            ) from None
        try:
            answer: object = json.loads(raw)
        except json.JSONDecodeError:
            raise TaggerReplyError(f"Ollama's answer to {path} isn't JSON: {raw[:200]!r}") from None
        if not isinstance(answer, dict):
            raise TaggerReplyError(f"Ollama's answer to {path} isn't an object: {raw[:200]!r}")
        return answer  # pyright: ignore[reportUnknownVariableType]


FAKE_COLOURS = {
    "red": (200, 40, 40),
    "green": (40, 160, 60),
    "blue": (40, 80, 200),
    "yellow": (220, 200, 40),
    "white": (235, 235, 235),
    "black": (20, 20, 20),
    "grey": (128, 128, 128),
}
"""The fake's palette: it tags a picture with the nearest to its mean colour."""


class FakeTagger:
    """Tags every picture `fake` and the colour nearest its mean, and describes it by
    that colour and the people named, so the same picture always gets the same
    answer and differently coloured ones different answers (dev-environment §6)."""

    def __init__(self, model: str = "fake") -> None:
        self._model = model

    @property
    def model(self) -> str:
        return self._model

    def tag(self, picture: Picture, people: Sequence[str] = ()) -> Tagging:
        mean = picture.reshape(-1, 3).mean(axis=0)
        colour = min(
            FAKE_COLOURS,
            key=lambda name: float(np.sum((mean - np.array(FAKE_COLOURS[name])) ** 2)),
        )
        names = [name.strip() for name in people if name.strip()]
        who = f" with {_listed(names)}" if names else ""
        return Tagging(
            description=f"A mostly {colour} photo{who}.",
            tags=clean_tags(["fake", colour, *(["people"] if names else [])]),
        )
