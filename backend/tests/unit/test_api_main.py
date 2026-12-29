"""`python -m photo_triage.api`, which `just api` runs."""

import logging
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI

from photo_triage import cpus
from photo_triage import settings as settings_module
from photo_triage.api import __main__ as api_main
from photo_triage.api.__main__ import SHUTDOWN_TIMEOUT_S, main, serve
from photo_triage.api.app import FRONTEND_DIR


@pytest.fixture(autouse=True)
def schema_at_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """No database here: tests/integration/test_migrate.py checks it with a real one."""
    monkeypatch.setattr(api_main, "check_schema", lambda _data_dir: None)


@pytest.fixture
def uvicorn_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append({"app": app, **kwargs}))
    return calls


@pytest.fixture
def required_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")


@pytest.mark.usefixtures("required_env")
def test_runs_uvicorn_on_app_port(
    monkeypatch: pytest.MonkeyPatch, uvicorn_calls: list[dict[str, Any]]
) -> None:
    monkeypatch.setenv("APP_PORT", "8123")

    assert main(["--reload"]) == 0

    [call] = uvicorn_calls
    assert call["app"] == "photo_triage.api.__main__:serve"
    assert call["factory"] is True
    assert call["port"] == 8123
    assert call["reload"] is True
    assert call["log_config"] is None  # uvicorn keeps our logging configuration
    assert call["timeout_graceful_shutdown"] == SHUTDOWN_TIMEOUT_S


@pytest.mark.usefixtures("required_env")
@pytest.mark.parametrize(("log_level", "access_log"), [("INFO", False), ("DEBUG", True)])
def test_access_log_is_on_only_at_debug(
    monkeypatch: pytest.MonkeyPatch,
    uvicorn_calls: list[dict[str, Any]],
    log_level: str,
    access_log: bool,
) -> None:
    monkeypatch.setenv("LOG_LEVEL", log_level)

    main([])

    assert uvicorn_calls[0]["access_log"] is access_log


@pytest.mark.usefixtures("required_env")
@pytest.mark.parametrize(("log_level", "access_logged"), [("INFO", False), ("DEBUG", True)])
def test_access_lines_reach_the_log_only_at_debug(
    monkeypatch: pytest.MonkeyPatch, log_level: str, access_logged: bool
) -> None:
    # Load the app the way uvicorn does: it applies `access_log` when it builds
    # its config, and only then calls the factory, which configures logging again.
    def load_like_uvicorn(app: str, **kwargs: Any) -> None:
        uvicorn.Config(app, **kwargs).load()

    monkeypatch.setattr(uvicorn, "run", load_like_uvicorn)
    monkeypatch.setenv("LOG_LEVEL", log_level)
    main([])

    logging.getLogger("uvicorn.access").info('"GET /api/health HTTP/1.1" 200')

    for handler in logging.getLogger().handlers:
        handler.flush()
    text = Path("data/logs/api.log").read_text()
    assert ("INFO uvicorn.access" in text) is access_logged


@pytest.mark.usefixtures("required_env", "uvicorn_calls")
def test_configures_logging_before_starting(capsys: pytest.CaptureFixture[str]) -> None:
    main([])

    logging.getLogger("uvicorn.error").warning("from uvicorn")

    assert Path("data/logs/api.log").exists()
    assert capsys.readouterr().err.endswith("WARNING uvicorn.error from uvicorn\n")


@pytest.mark.usefixtures("required_env", "uvicorn_calls")
def test_reload_watcher_logs_only_to_stderr() -> None:
    # The child process that serves writes api.log (see serve).
    main(["--reload"])

    assert not Path("data/logs").exists()


@pytest.mark.usefixtures("required_env")
def test_serve_logs_to_the_file_and_says_what_it_runs_with() -> None:
    app = serve()

    assert app.title == "photo-triage"
    for handler in logging.getLogger().handlers:
        handler.flush()
    text = Path("data/logs/api.log").read_text()
    assert "INFO photo_triage.api API starting: PHOTO_DIR=/photos " in text


@pytest.fixture(autouse=True)
def blas_limits(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """`serve` limits this process's BLAS threads; the tests record it instead."""
    limits: list[int] = []
    monkeypatch.setattr(cpus, "limit_blas", limits.append)
    return limits


@pytest.mark.usefixtures("required_env")
def test_serve_runs_blas_on_app_threads(
    monkeypatch: pytest.MonkeyPatch, blas_limits: list[int]
) -> None:
    monkeypatch.setenv("APP_THREADS", "3")
    serve()
    monkeypatch.delenv("APP_THREADS")
    monkeypatch.setattr(cpus, "default_threads", lambda: 5)
    serve()
    assert blas_limits == [3, 5]


@pytest.mark.usefixtures("required_env")
def test_serve_warns_when_the_trash_is_on_another_filesystem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings_module, "_device", lambda path: hash(path.parts[1]))

    serve()

    for handler in logging.getLogger().handlers:
        handler.flush()
    text = Path("data/logs/api.log").read_text()
    assert "WARNING photo_triage.api TRASH_DIR (/trash) is on a different filesystem" in text


@pytest.mark.usefixtures("required_env")
def test_serve_does_not_warn_when_the_trash_shares_the_filesystem() -> None:
    serve()

    for handler in logging.getLogger().handlers:
        handler.flush()
    assert "WARNING" not in Path("data/logs/api.log").read_text()


def test_the_frontend_is_the_repo_s_vite_build() -> None:
    repo_root = Path(__file__).parents[3]
    assert repo_root / "frontend" / "dist" == FRONTEND_DIR


@pytest.mark.usefixtures("required_env")
def test_serve_serves_the_frontend_when_it_is_built(tmp_path: Path) -> None:
    built = serve(tmp_path)
    missing = serve(tmp_path / "missing")

    def names(app: FastAPI) -> list[str | None]:
        return [getattr(route, "name", None) for route in app.routes]

    assert names(built)[-1] == "frontend"
    assert "frontend" not in names(missing)
    for handler in logging.getLogger().handlers:
        handler.flush()
    text = Path("data/logs/api.log").read_text()
    assert f"Serving the frontend from {tmp_path}\n" in text
    assert f"No frontend at {tmp_path / 'missing'}, so serving the API only\n" in text


def test_bad_configuration_exits_before_starting(
    uvicorn_calls: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([]) == 2
    assert uvicorn_calls == []
    assert "PHOTO_DIR: Field required" in capsys.readouterr().err
