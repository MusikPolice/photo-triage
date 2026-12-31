"""`OllamaTagger` against a fake Ollama HTTP server (plan §6.6, #266): what it sends,
how it reads the answer, and the errors it gives when Ollama is away or answers
badly. The real model is in `tests/models/test_tagger_model.py`."""

import base64
import io
import json
import logging
import socket
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import numpy as np
import pytest
from PIL import Image

from photo_triage.ml.tagger import (
    IMAGE_LONG_EDGE_PX,
    KEEP_ALIVE,
    OllamaTagger,
    TaggerError,
    TaggerReplyError,
    TaggerUnavailableError,
    Tagging,
    Timings,
)

Reply = tuple[int, object]
"""An HTTP status and the JSON body (or `bytes`, sent as they are)."""


@dataclass
class FakeOllama:
    """Answers `/api/tags`, `/api/pull` and `/api/generate` as Ollama does, and
    records each request."""

    models: list[str] = field(default_factory=lambda: ["moondream:latest"])
    response: str = json.dumps({"description": "A red square.", "tags": ["Red", "square"]})
    generate: Callable[[dict[str, Any]], Reply] | None = None
    requests: list[tuple[str, dict[str, Any] | None]] = field(default_factory=list)
    delay: threading.Event | None = None

    def answer(self, path: str, body: dict[str, Any] | None) -> Reply:
        self.requests.append((path, body))
        if path == "/api/tags":
            return 200, {"models": [{"name": name} for name in self.models]}
        if path == "/api/pull":
            assert body is not None
            self.models.append(f"{body['model']}:latest")
            return 200, {"status": "success"}
        if path == "/api/generate":
            assert body is not None
            if self.delay is not None:
                self.delay.wait(5)
            if self.generate is not None:
                return self.generate(body)
            if f"{body['model']}:latest" not in self.models:
                return 404, {"error": f"model '{body['model']}' not found"}
            return 200, {
                "model": body["model"],
                "response": self.response,
                "done": True,
                # As Ollama reports them, in ns.
                "total_duration": 52_100_000_000,
                "load_duration": 100_000_000,
                "prompt_eval_count": 380,
                "prompt_eval_duration": 41_000_000_000,
                "eval_count": 90,
                "eval_duration": 10_900_000_000,
            }
        return 404, {"error": "not found"}

    def paths(self) -> list[str]:
        return [path for path, _ in self.requests]


@pytest.fixture
def ollama() -> Iterator[tuple[FakeOllama, str]]:
    fake = FakeOllama()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._reply(None)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", 0))
            self._reply(json.loads(self.rfile.read(length)))

        def _reply(self, body: dict[str, Any] | None) -> None:
            status, payload = fake.answer(self.path, body)
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield fake, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        if fake.delay is not None:
            fake.delay.set()
        server.shutdown()
        server.server_close()


PICTURE = np.full((1500, 2000, 3), (200, 30, 30), np.uint8)


def test_a_picture_is_captioned_and_tagged(ollama: tuple[FakeOllama, str]) -> None:
    fake, url = ollama

    tagging = OllamaTagger(url, "moondream").tag(PICTURE, ["Tony"])

    assert (tagging.description, tagging.tags) == ("A red square.", ("red", "square"))
    assert tagging.timings == Timings(
        total_s=52.1, load_s=0.1, prompt_tokens=380, prompt_s=41.0, reply_tokens=90, reply_s=10.9
    )
    path, body = fake.requests[-1]
    assert path == "/api/generate"
    assert body is not None
    assert body["model"] == "moondream"
    assert body["stream"] is False
    assert body["think"] is False
    # So the model stays loaded between photos (#268).
    assert body["keep_alive"] == KEEP_ALIVE
    assert body["format"]["required"] == ["description", "tags"]
    assert "Tony" in body["prompt"]
    (image,) = body["images"]
    sent = Image.open(io.BytesIO(base64.b64decode(image)))
    assert sent.format == "JPEG"
    assert sent.size == (IMAGE_LONG_EDGE_PX, IMAGE_LONG_EDGE_PX * 3 // 4)


def test_tags_that_are_a_labelled_persons_name_are_dropped(
    ollama: tuple[FakeOllama, str],
) -> None:
    fake, url = ollama
    fake.response = json.dumps(
        {"description": "Suni Williams smiling.", "tags": ["Suni  Williams", "smiling", "suni"]}
    )

    tagging = OllamaTagger(url, "moondream").tag(PICTURE, ["Suni Williams"])

    assert tagging == Tagging("Suni Williams smiling.", ("smiling", "suni"))


def test_the_model_is_checked_once_not_before_every_picture(
    ollama: tuple[FakeOllama, str],
) -> None:
    fake, url = ollama
    tagger = OllamaTagger(url, "moondream")

    tagger.tag(PICTURE)
    tagger.tag(PICTURE)

    assert fake.paths() == ["/api/tags", "/api/generate", "/api/generate"]


def test_a_missing_model_is_pulled_once_and_logged(
    ollama: tuple[FakeOllama, str], caplog: pytest.LogCaptureFixture
) -> None:
    fake, url = ollama
    fake.models = []
    tagger = OllamaTagger(url, "qwen2.5vl:3b")

    with caplog.at_level(logging.INFO, logger="photo_triage.ml.tagger"):
        tagger.ensure_model()
        tagger.ensure_model()

    assert fake.paths() == ["/api/tags", "/api/pull"]
    assert fake.requests[1][1] == {"model": "qwen2.5vl:3b", "stream": False}
    messages = [r.getMessage() for r in caplog.records]
    assert any("pulling it" in m and "qwen2.5vl:3b" in m for m in messages)
    assert any(m.startswith("Pulled qwen2.5vl:3b in ") for m in messages)


def test_a_model_named_with_its_tag_is_found(ollama: tuple[FakeOllama, str]) -> None:
    fake, url = ollama
    fake.models = ["gemma3:4b"]

    assert OllamaTagger(url, "gemma3:4b").has_model()
    assert not OllamaTagger(url, "gemma3").has_model()


def test_a_failed_pull_is_an_error(ollama: tuple[FakeOllama, str]) -> None:
    fake, url = ollama
    fake.models = []
    original = fake.answer

    def failing(path: str, body: dict[str, Any] | None) -> Reply:
        if path == "/api/pull":
            fake.requests.append((path, body))
            return 200, {"status": "error: no such model"}
        return original(path, body)

    fake.answer = failing  # type: ignore[method-assign]

    with pytest.raises(TaggerError, match="couldn't pull nonesuch"):
        OllamaTagger(url, "nonesuch").tag(PICTURE)


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_an_unreachable_ollama_is_unavailable_not_a_bad_reply() -> None:
    tagger = OllamaTagger(f"http://127.0.0.1:{_closed_port()}", "moondream")

    with pytest.raises(TaggerUnavailableError, match="can't be reached"):
        tagger.tag(PICTURE)


def test_an_unknown_host_is_unavailable() -> None:
    tagger = OllamaTagger("http://ollama.invalid:11434", "moondream")

    with pytest.raises(TaggerUnavailableError):
        tagger.has_model()


def test_an_ollama_that_does_not_answer_in_time_is_unavailable(
    ollama: tuple[FakeOllama, str],
) -> None:
    fake, url = ollama
    fake.delay = threading.Event()
    tagger = OllamaTagger(url, "moondream", generate_timeout_s=0.2)

    with pytest.raises(TaggerUnavailableError, match=r"no answer within 0.2 s"):
        tagger.tag(PICTURE)


@pytest.mark.parametrize(
    "reply",
    [
        (200, {"model": "moondream", "response": "A red square, I think."}),
        (200, {"model": "moondream", "response": json.dumps({"tags": ["red"]})}),
        (200, {"model": "moondream"}),
        (200, b"<html>not json</html>"),
        (200, ["a", "list"]),
        (500, {"error": "model runner has unexpectedly stopped"}),
    ],
)
def test_a_bad_answer_is_a_reply_error_the_caller_can_retry(
    ollama: tuple[FakeOllama, str], reply: Reply
) -> None:
    fake, url = ollama
    fake.generate = lambda _body: reply

    with pytest.raises(TaggerReplyError) as raised:
        OllamaTagger(url, "moondream").tag(PICTURE)

    assert not isinstance(raised.value, TaggerUnavailableError)
