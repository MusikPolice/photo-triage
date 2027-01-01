import asyncio
import contextlib
import signal
import threading
from collections.abc import AsyncGenerator, Generator
from pathlib import Path
from types import FrameType

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.types import Scope

from photo_triage.api import (
    activity,
    atlases,
    confirm,
    duplicates,
    events,
    faces,
    health,
    items,
    machines,
    map_points,
    metadata_writes,
    model_tags,
    quality,
    search,
    tags,
    trash,
)
from photo_triage.api.errors import LogUnhandledErrors
from photo_triage.api.feed import POLL_S, Feed
from photo_triage.api.similarity import Similarity
from photo_triage.api.text_encoder import TextEncoder
from photo_triage.db.engine import open_database
from photo_triage.settings import Settings, load_settings
from photo_triage.worker.clock import Clock, running_from, utc_now

FRONTEND_DIR = Path(__file__).parents[4] / "frontend" / "dist"
"""The built frontend (`vite build`). The image keeps the repo's layout, so this is
`/app/frontend/dist` there."""


def create_app(
    settings: Settings | None = None,
    *,
    clock: Clock | None = None,
    real_clock: Clock = utc_now,
    poll_s: float = POLL_S,
    frontend_dir: Path | None = None,
) -> FastAPI:
    """Build the API. Settings come from the environment unless given. `clock` is
    the app's time, set by `FAKE_NOW` unless given. `real_clock` judges the worker's
    heartbeat. `poll_s` is how often open event streams look for changes. With
    `frontend_dir`, the bundle in it is served at `/`, behind the API's routes, and
    its `index.html` answers for the app's own pages (`/activity`)."""
    settings = settings if settings is not None else load_settings()
    if clock is None:
        clock = utc_now if settings.fake_now is None else running_from(settings.fake_now)
    engine = open_database(settings.data_dir)

    reader = activity.ActivityReader(engine, settings, clock, real_clock)
    feed = Feed(reader, poll_s)
    similarity = Similarity(engine, settings.clip_model)
    text_encoder = TextEncoder(settings)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        polling = asyncio.create_task(feed.run())
        warming = asyncio.create_task(asyncio.to_thread(similarity.warm))
        try:
            with _closing_on_exit_signals(feed):
                yield
        finally:
            polling.cancel()
            warming.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await polling
            reader.close()
            engine.dispose()

    app = FastAPI(
        title="photo-triage",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.clock = clock
    app.state.real_clock = real_clock
    app.state.feed = feed
    app.state.similarity = similarity
    app.state.text_encoder = text_encoder
    app.add_middleware(LogUnhandledErrors)
    app.include_router(health.router, prefix="/api")
    app.include_router(activity.router, prefix="/api")
    app.include_router(events.router, prefix="/api")
    app.include_router(items.router, prefix="/api")
    app.include_router(search.router, prefix="/api")
    app.include_router(map_points.router, prefix="/api")
    app.include_router(atlases.router, prefix="/api")
    app.include_router(trash.router, prefix="/api")
    app.include_router(tags.router, prefix="/api")
    app.include_router(machines.router, prefix="/api")
    app.include_router(model_tags.router, prefix="/api")
    app.include_router(metadata_writes.router, prefix="/api")
    app.include_router(duplicates.router, prefix="/api")
    app.include_router(confirm.router, prefix="/api")
    app.include_router(faces.router, prefix="/api")
    app.include_router(quality.router, prefix="/api")
    # Last, since it matches every path.
    if frontend_dir is not None:
        app.mount("/", SinglePageApp(directory=frontend_dir, html=True), name="frontend")
    return app


class SinglePageApp(StaticFiles):
    """The built frontend's files, and `index.html` for any other page, such as
    `/activity`, so the frontend's router shows it. A missing file (a name with a
    dot, like `/assets/old.js`) and anything under `/api` still get a 404."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            return await super().get_response(path, scope)
        except HTTPException as e:
            if e.status_code != 404 or not _is_page(path):
                raise
            return await super().get_response("index.html", scope)


def _is_page(path: str) -> bool:
    """Whether `path` (relative to `/`) could be one of the frontend's pages."""
    first, _, _ = path.partition("/")
    return first != "api" and "." not in path.rsplit("/", 1)[-1]


@contextlib.contextmanager
def _closing_on_exit_signals(feed: Feed[activity.Activity]) -> Generator[None]:
    """Close the event streams when the server is told to stop, then pass the signal
    on to the server's own handler.

    Uvicorn waits for open requests to finish before it stops or reloads, and an
    event stream never finishes by itself. Browsers reconnect once the server is
    back. Signals can only be handled in the main thread, which is where uvicorn
    runs the app, except in tests.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def close_then_pass_on(signum: int, frame: FrameType | None) -> None:
        feed.close()
        handler = previous[signal.Signals(signum)]
        if callable(handler):
            handler(signum, frame)

    for sig in previous:
        signal.signal(sig, close_then_pass_on)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
