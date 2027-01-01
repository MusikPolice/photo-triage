"""Configuration from environment variables and `.env` (plan §9).

Only the variables the code uses so far are read. The rest of plan §9 is listed
in `.env.example` and gets a field when its feature lands.
"""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from pydantic import (
    AwareDatetime,
    BeforeValidator,
    Field,
    PlainSerializer,
    PlainValidator,
    ValidationError,
    ValidationInfo,
    field_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from photo_triage import quiet_hours, schedule

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


def _upper(value: object) -> object:
    return value.upper() if isinstance(value, str) else value


def _quiet_hours(value: object) -> quiet_hours.QuietHours | None:
    if value is None or isinstance(value, quiet_hours.QuietHours):
        return value
    if not isinstance(value, str):
        raise ValueError("expected text")
    return quiet_hours.parse(value) if value.strip() else None


def _schedule(value: object) -> schedule.Schedule:
    if isinstance(value, schedule.Schedule):
        return value
    if not isinstance(value, str):
        raise ValueError("expected text")
    return schedule.parse(value)


QUALITY_SIGNALS = ("blur", "exposure", "resolution", "aesthetic")
"""The signals the composite quality score weighs (plan §6.8)."""


class QualityWeights(dict[str, float]):
    """Each signal's weight in the composite, from `blur=0.35,exposure=0.2,...`:
    every one of `QUALITY_SIGNALS`, those left out weighing 0. Shown as it's written."""

    def __str__(self) -> str:
        return ",".join(f"{name}={weight:g}" for name, weight in self.items())


def _quality_weights(value: object) -> QualityWeights:
    if isinstance(value, QualityWeights):
        return value
    if not isinstance(value, str):
        raise ValueError("expected text")
    weights: dict[str, float] = {}
    for part in value.split(","):
        if not part.strip():
            continue
        name, sep, number = part.partition("=")
        name = name.strip().lower()
        if not sep or name not in QUALITY_SIGNALS:
            raise ValueError(
                f"{part.strip()!r} isn't NAME=WEIGHT for one of {', '.join(QUALITY_SIGNALS)}"
            )
        try:
            weights[name] = float(number)
        except ValueError:
            raise ValueError(f"{name}'s weight {number.strip()!r} isn't a number") from None
    return check_weights(weights)


def check_weights(given: Mapping[str, float]) -> QualityWeights:
    """Weights by signal, checked: each one of `QUALITY_SIGNALS`, 0 or more, those
    left out 0, and at least one but aesthetic above 0. Raises ValueError."""
    weights: dict[str, float] = dict.fromkeys(QUALITY_SIGNALS, 0.0)
    for name, weight in given.items():
        if name not in weights:
            raise ValueError(f"{name!r} isn't one of {', '.join(QUALITY_SIGNALS)}")
        if not weight >= 0 or weight == float("inf"):
            raise ValueError(f"{name}'s weight must be 0 or more")
        weights[name] = float(weight)
    if not any(weights[name] > 0 for name in QUALITY_SIGNALS if name != "aesthetic"):
        # An item with no aesthetic score is scored on the rest, which must count.
        raise ValueError("blur, exposure or resolution needs a weight above 0")
    return QualityWeights(weights)


QualityWeightsSetting = Annotated[
    QualityWeights, NoDecode, PlainValidator(_quality_weights), PlainSerializer(str)
]


TRASH_FOLDER = ".photo-triage-trash"
"""The trash's name inside `PHOTO_DIR`, where it is by default (plan §6.8)."""


DEFAULT_MODELS_DIR = Path.home() / ".cache" / "photo-triage" / "models"
"""Where `scripts/bootstrap.sh` downloads and exports the models."""

DERIVED_FOLDER = "derived"
"""The folder in `DATA_DIR` that holds regenerable files."""


def _default_trash_dir(data: dict[str, Any]) -> Path:
    photo_dir = data.get("photo_dir")
    # Without a valid PHOTO_DIR, validation fails anyway and this is never used.
    return Path(photo_dir) / TRASH_FOLDER if photo_dir is not None else Path(TRASH_FOLDER)


ScheduleSetting = Annotated[
    schedule.Schedule, NoDecode, PlainValidator(_schedule), PlainSerializer(str)
]
QuietHoursSetting = Annotated[
    quiet_hours.QuietHours | None, PlainValidator(_quiet_hours), PlainSerializer(str)
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # .env also holds variables for features not built yet
        frozen=True,
    )

    photo_dir: Path
    """Photo library root."""

    trash_dir: Path = Field(default_factory=_default_trash_dir)
    """Where trashed files go. By default a hidden folder inside `photo_dir`, so that
    trashing is a rename on the same filesystem (plan §6.8)."""

    data_dir: Path = Path("./data")
    """SQLite database and derived files. `/data` in the container."""

    app_port: int = 8000
    """Port the web UI and API listen on."""

    log_level: Annotated[LogLevel, BeforeValidator(_upper)] = "INFO"
    """Lowest level logged, by every process. Case doesn't matter."""

    auth_mode: Literal["none"] = "none"
    """How `current_actor` identifies people. `forward_auth` arrives in Phase 8."""

    worker_threads: Annotated[int, Field(gt=0)] = 4
    """Threads for ONNX and BLAS inference in the worker."""

    app_threads: Annotated[int | None, Field(gt=0)] = None
    """Threads for BLAS and ONNX in the API, as for a face search or a text query.
    Unset, all that the container's CPU cap allows (`APP_CPUS` in Compose), or with
    no cap every core but one (`photo_triage.cpus.default_threads`, #249)."""

    models_dir: Path = Field(default_factory=lambda: DEFAULT_MODELS_DIR)
    """The model weights: CLIP's export, InsightFace's and the aesthetic predictor's.
    Where `scripts/bootstrap.sh` puts them by default; `/models` in the container."""

    ollama_url: str = "http://ollama:11434"
    """The Ollama server that tags photos (plan §6.6): Compose's `ollama` service by
    default. `just dev` sets `http://localhost:11434`, where it runs Ollama."""

    ollama_model: str = "gemma3:4b"
    """The Ollama vision model that captions and tags photos, pulled on first use.
    Chosen by a bake-off on the real library (#267): its answers were judged best for
    32 of 50 photos, against 15 for Qwen2.5-VL 3B and 2 for moondream, at 1.1 items a
    minute on 4 CPUs. A second round against Qwen3-VL 2B, which needs 1 GB less,
    kept Gemma: 31 to 18, and a third on a GPU against Qwen3-VL 8B, 35 to 14."""

    clip_model: str = "ViT-B-32"
    """The CLIP model, as exported to `models_dir/clip/<name>` (plan §6.3)."""

    scan_schedule: ScheduleSetting = schedule.Schedule("0 2 * * *")
    """When the worker queues a walk of the library, as a cron expression in `tz`
    (plan §6.1). Every night at 02:00 by default."""

    worker_quiet_hours: QuietHoursSetting = None
    """When the whole worker stays idle, in `tz` (see `photo_triage.quiet_hours`).
    Unset or empty means it always runs."""

    tz: ZoneInfo = quiet_hours.UTC_ZONE
    """The household's timezone, an IANA name such as `America/Toronto`, for quiet
    hours and for capture times taken from a file's mtime or a video's UTC
    `CreateDate`. Timestamps and logs stay UTC."""

    thumbnail_size: Annotated[int, Field(ge=64)] = 400
    """Long edge of each item's thumbnail, in pixels (plan §6.2). The map's are 64."""

    video_sample_frames: Annotated[int, Field(ge=1)] = 5
    """Frames sampled from each video, which the stages after it read (plan §6.1)."""

    quality_weights: QualityWeightsSetting = _quality_weights(
        "blur=0.35,exposure=0.2,resolution=0.15,aesthetic=0.3"
    )
    """Each signal's weight in the composite quality score (plan §6.8)."""

    quality_threshold: Annotated[float, Field(ge=0, le=1)] = 0.5
    """Composite quality score below which an item is flagged (plan §6.8). Calibrated
    on the real library (#179): in a review of its thumbnails, 91% of composites from
    0.35 to 0.5 were poor photos, and 10% of those from 0.5 to 0.65."""

    junk_threshold: Annotated[float, Field(ge=0, le=1)] = 0.6
    """Junk probability above which an item is flagged (plan §6.8). Calibrated on the
    real library (#179): in a review of its thumbnails, 0.6 flagged about 630 items,
    83% of them junk, and found 85% of the junk the review saw."""

    duplicate_similarity_threshold: Annotated[float, Field(gt=0, le=1)] = 0.98
    """CLIP cosine similarity at or above which two items are duplicates (plan §6.7).
    Calibrated on the real library (#157): from 0.97 up, pairs are mostly burst shots
    of one moment; below, mostly the same subject in different shots."""

    face_min_size: Annotated[int, Field(ge=1)] = 80
    """The shorter side of the smallest face kept, in the picture's pixels (plan
    §6.9). Calibrated on the real library (#211): 72% of faces of 60 to 80 px were too
    unclear to tell who it was, 42 to 49% from 80 to 120 px, 11% from 160 px up.
    Clarity improves gradually, so 80 trades clear faces against unclear ones; at 120,
    10% of the faces kept would go, with little gain in recognition."""

    face_detection_threshold: Annotated[float, Field(ge=0, le=1)] = 0.6
    """The detector score below which a face is dropped (plan §6.9). Calibrated on
    the real library (#211): 38% of faces scoring 0.5 to 0.6 weren't faces, 19% from
    0.6 to 0.7."""
    face_cluster_min_size: Annotated[int, Field(ge=2)] = 3
    """The fewest faces HDBSCAN makes a cluster of (plan §6.9 step 2); fewer are
    clusters of one each. Calibrated on the real library (#211): at 5 or more, one
    cluster took nine people's faces."""
    face_match_threshold: Annotated[float, Field(ge=0, le=1)] = 0.4
    """The cosine similarity to a labelled person's nearest faces at which an
    unassigned face is given that person by recognition (plan §6.9 step 4).
    Calibrated on the real library (#211), with 57 people named: 6 of 104 faces from
    0.4 to 0.5 went to the wrong person and none from 0.5 up, 16% from 0.35 to 0.4
    (leaving out a cat, which recognition can't match)."""
    face_match_borderline: Annotated[float, Field(ge=0, le=1)] = 0.3
    """The bottom of the borderline band: a face this alike to someone, but under
    `FACE_MATCH_THRESHOLD`, goes to the confirmation queue instead. At most the
    threshold. Calibrated on the real library (#211): from 0.3 the queue's guesses
    are right about 75% of the time, from 0.25 to 0.3 only 25 to 38%."""

    trash_retention_days: Annotated[int, Field(ge=1)] = 30
    """Days a trashed file stays in the trash before it's purged (plan §6.8)."""
    exif_writes_enabled: bool = False
    """Apply queued metadata writes to the files. Off, they're logged as a dry run
    and the files are left alone (plan §6.10)."""
    caption_writes: Literal["overwrite", "empty", "off"] = "overwrite"
    """What the model's caption does to a description already in a file (plan §6.6,
    §6.10): `overwrite` replaces it, the old one kept in the write log; `empty`
    writes only where there's none, a camera's placeholder, or one this app wrote;
    `off` keeps captions in the database. The household agreed to `overwrite`
    (#269): nobody had written captions on purpose."""

    # Development only (dev-reference §2), so not in plan §9 or `.env.example`.

    worker_noop_stage: bool = False
    """Enables the `noop` stage, for exercising the worker by hand."""

    worker_fake_clip: bool = False
    """Embeds with `FakeClip`, which needs no model weights, under `CLIP_MODEL`'s
    name, rates aesthetics with `FakeHead`, and finds faces with `FakeFaces`, for the
    end-to-end tests' stack (`just e2e`). The API's search uses it too."""

    fake_now: AwareDatetime | None = None
    """Starts the worker's clock at this time (with a UTC offset, e.g.
    `2026-10-03T21:59:00Z`), from where it advances in real time."""

    @field_validator("models_dir")
    @classmethod
    def _expand_home(cls, value: Path) -> Path:
        return value.expanduser()

    @field_validator("trash_dir", mode="before")
    @classmethod
    def _blank_trash_dir_is_unset(cls, value: object, info: ValidationInfo) -> object:
        if isinstance(value, str) and not value.strip():
            return _default_trash_dir(info.data)
        return value

    @field_validator("face_match_borderline")
    @classmethod
    def _borderline_under_the_threshold(cls, value: float, info: ValidationInfo) -> float:
        threshold = info.data.get("face_match_threshold")
        if threshold is not None and value > threshold:
            raise ValueError(f"is above FACE_MATCH_THRESHOLD ({threshold:g})")
        return value

    @field_validator("trash_dir")
    @classmethod
    def _trash_dir_holds_no_photos(cls, value: Path, info: ValidationInfo) -> Path:
        photo_dir = info.data.get("photo_dir")
        if photo_dir is None:
            return value
        trash, photos = value.resolve(), photo_dir.resolve()
        if trash == photos:
            raise ValueError("is the same folder as PHOTO_DIR; unset it to use the default")
        if photos.is_relative_to(trash):
            raise ValueError(
                f"contains PHOTO_DIR ({photo_dir}); "
                "the trash may be inside the library, not around it"
            )
        return value

    @property
    def derived_dir(self) -> Path:
        """Where regenerable files go (video frames and thumbnails), so a backup
        of `data_dir` can skip them (plan §4)."""
        return self.data_dir / DERIVED_FOLDER

    def summary(self) -> str:
        """Every setting as `NAME=value`, for the startup log line. Secrets must be
        `SecretStr` fields, which show as asterisks. `test_settings.py` makes each new
        setting say whether it's secret."""
        return " ".join(f"{name.upper()}={value}" for name, value in self.model_dump().items())


def trash_filesystem_warning(settings: Settings) -> str | None:
    """Why trashing would copy files, if it would: the trash is on a different
    filesystem from the library. Startup logs this and carries on, since a dev
    setup that never trashes may have it so. The trash move itself refuses to
    copy (plan §6.8)."""
    if _device(settings.trash_dir) == _device(settings.photo_dir):
        return None
    return (
        f"TRASH_DIR ({settings.trash_dir}) is on a different filesystem from PHOTO_DIR "
        f"({settings.photo_dir}), so trashing a file will fail. Unset TRASH_DIR to use "
        f"PHOTO_DIR/{TRASH_FOLDER}."
    )


def data_dir_error(settings: Settings) -> str | None:
    """Why this process can't write DATA_DIR, if it can't: every process writes its
    log and the database there, so startup stops with this, in place of a traceback
    from the first write."""
    return _unwritable(settings.data_dir, "DATA_DIR")


def photo_dir_warning(settings: Settings) -> str | None:
    """Why trashing would fail, if it would: this process can't write PHOTO_DIR.
    Startup logs this and carries on, since a dev setup may mount the library
    read-only (dev-environment §1). Nothing for a library that isn't there: that's
    not a question of who can write it."""
    if not settings.photo_dir.is_dir():
        return None
    problem = _unwritable(settings.photo_dir, "PHOTO_DIR")
    return None if problem is None else f"{problem} Trashing a file will fail."


def _unwritable(path: Path, name: str) -> str | None:
    """Why this process can't create files in `path` (or in its nearest existing
    parent, if it doesn't exist yet), naming whose it is and who's asking."""
    existing = path.resolve()
    while not existing.exists():
        existing = existing.parent
    if os.access(existing, os.W_OK | os.X_OK):
        return None
    owner = existing.stat()
    return (
        f"{name} ({path}) isn't writable by this process, UID {os.getuid()} "
        f"(GID {os.getgid()}). {existing} belongs to UID {owner.st_uid} "
        f"(GID {owner.st_gid}). In the Compose stack, set APP_UID and APP_GID in .env "
        "to the folder's owner (`ls -ln` shows the numbers)."
    )


def _device(path: Path) -> int:
    """The filesystem `path` is on, or would be created on: that of its nearest
    parent that exists."""
    path = path.resolve()
    while not path.exists():
        path = path.parent
    return path.stat().st_dev


class SettingsError(Exception):
    """The configuration is missing or invalid. The message lists every problem."""


ENV_FILE = "ENV_FILE"
"""Names the file read in place of `.env`. Development only (dev-reference §2):
the scratch stack sets it to `/dev/null` so the developer's `.env` can't reach it."""


def load_settings() -> Settings:
    """Read settings from the environment and `.env` (or the file `ENV_FILE`
    names), or explain what's wrong."""
    try:
        # Required fields come from the env; _env_file is a pydantic-settings init option.
        return Settings(  # pyright: ignore[reportCallIssue]
            _env_file=os.environ.get(ENV_FILE, ".env")  # pyright: ignore[reportCallIssue]
        )
    except ValidationError as e:
        problems = "\n".join(
            f"  {'.'.join(str(part) for part in err['loc']).upper()}: {err['msg']}"
            for err in e.errors()
        )
        raise SettingsError(
            f"Invalid configuration:\n{problems}\n"
            "Set these in the environment or in .env (see .env.example)."
        ) from None
