"""The tagging agent against a fake NUC and a fake Ollama over HTTP (#278): it claims,
passes the request to Ollama, pulling a missing model first, sends the answer back,
reports busy instead of claiming, and stops on a revoked key."""

import importlib.util
import json
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

AGENT_PATH = Path(__file__).parents[3] / "tools" / "tag_agent.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("tag_agent", AGENT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["tag_agent"] = module
    spec.loader.exec_module(module)
    return module


agent = _load()

Reply = tuple[int, Any]


class Fake:
    """An HTTP server answering each path with `routes[path](body)`, recording requests."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, Any, dict[str, str]]] = []
        self.routes: dict[str, Callable[[Any], Reply]] = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                fake.requests.append((self.path, body, dict(self.headers)))
                status, answer = fake.routes.get(self.path, lambda _b: (404, {}))(body)
                data = b"" if answer is None else json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _answer

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def paths(self) -> list[str]:
        return [path for path, _, _ in self.requests]


@pytest.fixture
def nuc() -> Iterator[Fake]:
    fake = Fake()
    yield fake
    fake.server.shutdown()


@pytest.fixture
def ollama() -> Iterator[Fake]:
    fake = Fake()
    fake.models = ["gemma3:4b"]  # type: ignore[attr-defined]
    fake.routes["/api/tags"] = lambda _b: (
        200,
        {"models": [{"name": n} for n in fake.models]},  # type: ignore[attr-defined]
    )
    fake.routes["/api/pull"] = lambda b: (
        fake.models.append(b["model"]) or 200,  # type: ignore[attr-defined]
        {"status": "success"},
    )
    fake.routes["/api/generate"] = lambda b: (200, {"response": "{}", "echo": b["prompt"]})
    yield fake
    fake.server.shutdown()


JOB = {
    "job_id": 7,
    "item_id": 3,
    "lease_expires_at": "2027-01-01T12:10:00Z",
    "model": "gemma3:4b",
    "request": {"model": "gemma3:4b", "prompt": "Describe this photo.", "images": ["..."]},
}


def _agent(nuc: Fake, ollama: Fake, **readings: Any) -> Any:
    lines: list[str] = []
    made = agent.Agent(
        {**agent.DEFAULTS, "server": nuc.url, "key": "secret", "ollama_url": ollama.url},
        idle=lambda: readings.get("idle", 3600.0),
        gpu=lambda: readings.get("gpu"),
        log=lines.append,
        sleep=lambda _s: None,
    )
    made.lines = lines
    return made


def _serve_job(nuc: Fake, job: dict[str, Any] = JOB) -> None:
    nuc.routes["/api/agents/heartbeat"] = lambda _b: (204, None)
    nuc.routes["/api/agents/claim"] = lambda _b: (200, job)
    nuc.routes["/api/agents/result"] = lambda _b: (200, {"stored": True})


def test_it_claims_passes_the_request_to_ollama_and_sends_the_answer(
    nuc: Fake, ollama: Fake
) -> None:
    _serve_job(nuc)
    made = _agent(nuc, ollama)

    assert made.step() == "tagged"

    assert nuc.paths() == ["/api/agents/heartbeat", "/api/agents/claim", "/api/agents/result"]
    heartbeat = nuc.requests[0][1]
    assert heartbeat["free"] is True and heartbeat["version"] == agent.VERSION
    assert all(h.get("Authorization") == "Bearer secret" for _, _, h in nuc.requests)
    [generate] = [body for path, body, _ in ollama.requests if path == "/api/generate"]
    assert generate == JOB["request"]  # as the NUC built it
    result = nuc.requests[2][1]
    assert result == {"job_id": 7, "answer": {"response": "{}", "echo": "Describe this photo."}}


def test_nothing_to_do_means_it_waits(nuc: Fake, ollama: Fake) -> None:
    _serve_job(nuc)
    nuc.routes["/api/agents/claim"] = lambda _b: (204, None)
    assert _agent(nuc, ollama).step() == "idle"
    assert "/api/generate" not in ollama.paths()


def test_a_missing_model_is_pulled_before_the_first_request(nuc: Fake, ollama: Fake) -> None:
    _serve_job(nuc, {**JOB, "model": "qwen3-vl:8b-instruct"})
    made = _agent(nuc, ollama)

    assert made.step() == "tagged"
    assert made.step() == "tagged"

    paths = ollama.paths()
    assert paths.count("/api/pull") == 1
    assert paths.index("/api/pull") < paths.index("/api/generate")


def test_a_busy_machine_reports_why_and_claims_nothing(nuc: Fake, ollama: Fake) -> None:
    _serve_job(nuc)
    made = _agent(nuc, ollama, idle=30.0)

    assert made.step() == "busy"

    assert nuc.paths() == ["/api/agents/heartbeat"]
    assert nuc.requests[0][1]["free"] is False
    assert nuc.requests[0][1]["reason"] == "Someone is using the PC"
    assert made.lines == ["Busy: Someone is using the PC"]


def test_an_ollama_that_isnt_answering_is_reported_busy(nuc: Fake) -> None:
    _serve_job(nuc)
    dead = Fake()
    dead.server.shutdown()
    dead.server.server_close()
    made = _agent(nuc, dead)

    assert made.step() == "busy"
    assert nuc.requests[0][1]["reason"] == "Ollama isn't answering"
    assert "/api/agents/claim" not in nuc.paths()


def test_a_revoked_key_stops_it_with_a_message(
    nuc: Fake, ollama: Fake, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    nuc.routes["/api/agents/heartbeat"] = lambda _b: (401, {"detail": "revoked"})
    config = tmp_path / "agent.json"

    code = agent.main(["--server", nuc.url, "--key", "old", "--config", str(config)])

    assert code == 1
    assert "revoked" in capsys.readouterr().err
    saved = json.loads(config.read_text())
    assert (saved["server"], saved["key"]) == (nuc.url, "old")


def test_pause_and_resume_are_saved(tmp_path: Path) -> None:
    config = tmp_path / "agent.json"
    assert agent.main(["pause", "--config", str(config)]) == 0
    assert json.loads(config.read_text())["paused"] is True
    assert agent.main(["resume", "--config", str(config)]) == 0
    assert json.loads(config.read_text())["paused"] is False


@pytest.mark.parametrize(
    "server", ["http:\\\\127.0.0.1:8000", "127.0.0.1:8000", "nuc", "ftp://nuc:8000"]
)
def test_a_mistyped_server_is_refused_and_not_saved(
    server: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "agent.json"

    code = agent.main(["--server", server, "--key", "k", "--config", str(config)])

    assert code == 2
    assert "should look like http://nuc:8000" in capsys.readouterr().err
    assert not config.exists()
