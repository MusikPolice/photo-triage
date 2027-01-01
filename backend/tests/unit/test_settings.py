"""Settings come from the environment and `.env`, and fail fast (plan §9)."""

import datetime as dt
import os
from collections.abc import Iterator
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from photo_triage import settings as settings_module
from photo_triage.settings import (
    TRASH_FOLDER,
    Settings,
    SettingsError,
    data_dir_error,
    load_settings,
    photo_dir_warning,
    trash_filesystem_warning,
)

# Every setting, by whether its value may be written to the logs. The API and the
# worker log every setting at startup (`Settings.summary`), and only `SecretStr`
# values are masked. A new setting fails `test_every_setting_is_public_or_secret`
# until it's added to one of these.
PUBLIC_SETTINGS = {
    "photo_dir",
    "trash_dir",
    "data_dir",
    "app_port",
    "log_level",
    "auth_mode",
    "worker_threads",
    "app_threads",
    "models_dir",
    "clip_model",
    "ollama_url",
    "ollama_model",
    "scan_schedule",
    "worker_quiet_hours",
    "tz",
    "thumbnail_size",
    "video_sample_frames",
    "quality_weights",
    "quality_threshold",
    "junk_threshold",
    "duplicate_similarity_threshold",
    "face_min_size",
    "face_detection_threshold",
    "face_cluster_min_size",
    "face_match_threshold",
    "face_match_borderline",
    "trash_retention_days",
    "exif_writes_enabled",
    "caption_writes",
    "worker_noop_stage",
    "worker_fake_clip",
    "fake_now",
}
SECRET_SETTINGS: set[str] = set()  # tokens, passwords, URLs that may embed either


def test_loads_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("APP_PORT", "9000")

    settings = load_settings()

    assert settings.photo_dir == Path("/photos")
    assert settings.trash_dir == Path("/trash")
    assert settings.app_port == 9000


def test_loads_from_dotenv_file(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "PHOTO_DIR=/photos\nTRASH_DIR=/trash\nDATA_DIR=/data\nOLLAMA_MODEL=moondream\n"
    )

    settings = load_settings()

    assert settings.photo_dir == Path("/photos")
    assert settings.data_dir == Path("/data")


def test_environment_overrides_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("PHOTO_DIR=/from-file\nTRASH_DIR=/trash\n")
    monkeypatch.setenv("PHOTO_DIR", "/from-env")

    assert load_settings().photo_dir == Path("/from-env")


def test_env_file_names_another_file_in_place_of_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text(
        "PHOTO_DIR=/photos\nTRASH_DIR=/trash\nFAKE_NOW=2026-10-03T21:59Z\n"
    )
    (tmp_path / "other.env").write_text("PHOTO_DIR=/other\nTRASH_DIR=/trash\n")
    monkeypatch.setenv("ENV_FILE", str(tmp_path / "other.env"))

    settings = load_settings()

    assert settings.photo_dir == Path("/other")
    assert settings.fake_now is None


def test_env_file_dev_null_reads_the_environment_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("PHOTO_DIR=/photos\nTRASH_DIR=/trash\n")
    monkeypatch.setenv("ENV_FILE", "/dev/null")

    with pytest.raises(SettingsError, match="PHOTO_DIR"):
        load_settings()


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")

    settings = load_settings()

    assert settings.data_dir == Path("./data")
    assert settings.app_port == 8000
    assert settings.auth_mode == "none"
    assert settings.log_level == "INFO"
    assert settings.worker_threads == 4
    assert settings.worker_quiet_hours is None
    assert settings.tz == ZoneInfo("UTC")
    assert settings.trash_retention_days == 30
    assert settings.video_sample_frames == 5
    assert settings.duplicate_similarity_threshold == 0.98
    assert settings.exif_writes_enabled is False
    assert settings.thumbnail_size == 400
    assert settings.models_dir == Path.home() / ".cache/photo-triage/models"
    assert settings.clip_model == "ViT-B-32"
    assert settings.worker_noop_stage is False
    assert settings.worker_fake_clip is False
    assert settings.fake_now is None


@pytest.mark.parametrize("value", ["debug", "Warning", "ERROR"])
def test_log_level_accepts_level_names_in_any_case(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("LOG_LEVEL", value)

    assert load_settings().log_level == value.upper()


@pytest.mark.parametrize("value", ["VERBOSE", "TRACE", "10", ""])
def test_unknown_log_level_is_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("LOG_LEVEL", value)

    with pytest.raises(SettingsError, match="LOG_LEVEL"):
        load_settings()


def test_summary_lists_every_setting(settings: Settings) -> None:
    summary = settings.summary()

    assert f"DATA_DIR={settings.data_dir}" in summary
    assert "LOG_LEVEL=INFO" in summary
    assert "QUALITY_WEIGHTS=blur=0.35,exposure=0.2,resolution=0.15,aesthetic=0.3" in summary
    for name in Settings.model_fields:
        assert f"{name.upper()}=" in summary


def test_missing_photo_dir_is_named_alone() -> None:
    with pytest.raises(SettingsError) as excinfo:
        load_settings()

    message = str(excinfo.value)
    assert "PHOTO_DIR: Field required" in message
    assert "TRASH_DIR" not in message
    assert ".env.example" in message


@pytest.mark.parametrize("value", [None, "", "  "])
def test_trash_dir_defaults_to_a_hidden_folder_in_the_library(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    if value is not None:
        monkeypatch.setenv("TRASH_DIR", value)

    settings = load_settings()

    assert settings.trash_dir == Path("/photos/.photo-triage-trash")
    assert TRASH_FOLDER == ".photo-triage-trash"
    assert "TRASH_DIR=/photos/.photo-triage-trash " in settings.summary()


@pytest.mark.parametrize("trash_dir", ["/photos", "/photos/", "/photos/sub/..", "photos"])
def test_trash_dir_cannot_be_the_library(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, trash_dir: str
) -> None:
    # The working directory is tmp_path, so the relative "photos" is the same folder.
    monkeypatch.setenv("PHOTO_DIR", str(tmp_path / "photos"))
    monkeypatch.setenv("TRASH_DIR", trash_dir.replace("/photos", str(tmp_path / "photos")))

    with pytest.raises(SettingsError, match=r"TRASH_DIR: .*same folder as PHOTO_DIR"):
        load_settings()


@pytest.mark.parametrize("trash_dir", ["/", "/mnt", "/mnt/"])
def test_trash_dir_cannot_contain_the_library(
    monkeypatch: pytest.MonkeyPatch, trash_dir: str
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/mnt/pictures")
    monkeypatch.setenv("TRASH_DIR", trash_dir)

    with pytest.raises(SettingsError, match=r"TRASH_DIR: .*contains PHOTO_DIR \(/mnt/pictures\)"):
        load_settings()


@pytest.mark.parametrize("trash_dir", ["/mnt/pictures/.trash", "/mnt/pictures/a/b", "/mnt/pics"])
def test_trash_dir_may_be_inside_the_library_or_beside_it(
    monkeypatch: pytest.MonkeyPatch, trash_dir: str
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/mnt/pictures")
    monkeypatch.setenv("TRASH_DIR", trash_dir)

    assert load_settings().trash_dir == Path(trash_dir)


def test_no_warning_when_the_trash_is_on_the_library_s_filesystem(tmp_path: Path) -> None:
    # Neither folder exists yet: each is judged by its nearest existing parent.
    settings = Settings(photo_dir=tmp_path / "photos", trash_dir=tmp_path / "a" / "trash")

    assert trash_filesystem_warning(settings) is None
    assert trash_filesystem_warning(Settings(photo_dir=tmp_path / "photos")) is None


def test_warning_when_the_trash_is_on_another_filesystem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "share").mkdir()
    real_device = settings_module._device  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(
        settings_module,
        "_device",
        lambda path: 99 if path.is_relative_to(tmp_path / "share") else real_device(path),
    )
    settings = Settings(photo_dir=tmp_path / "share", trash_dir=tmp_path / "trash")

    warning = trash_filesystem_warning(settings)

    assert warning is not None
    assert f"TRASH_DIR ({tmp_path / 'trash'}) is on a different filesystem" in warning
    assert "Unset TRASH_DIR" in warning


def test_unsupported_auth_mode_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("AUTH_MODE", "forward_auth")

    with pytest.raises(SettingsError, match="AUTH_MODE"):
        load_settings()


def test_settings_are_immutable(settings: Settings) -> None:
    with pytest.raises(ValueError, match="frozen"):
        settings.app_port = 1  # pyright: ignore[reportAttributeAccessIssue]


def test_every_setting_is_public_or_secret() -> None:
    fields = Settings.model_fields
    unclassified = fields.keys() - PUBLIC_SETTINGS - SECRET_SETTINGS
    assert not unclassified, (
        f"classify {sorted(unclassified)} in PUBLIC_SETTINGS or SECRET_SETTINGS in {__file__}: "
        "every setting is logged at startup, and only SecretStr values are masked"
    )
    for name in SECRET_SETTINGS:
        assert fields[name].annotation in (SecretStr, SecretStr | None), (
            f"{name} is secret, so it must be a SecretStr"
        )


@pytest.mark.parametrize("value", ["0", "-1", "four"])
def test_worker_threads_must_be_a_positive_number(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("WORKER_THREADS", value)

    with pytest.raises(SettingsError, match="WORKER_THREADS"):
        load_settings()


@pytest.mark.parametrize("value", ["0", "-2", "five"])
def test_video_sample_frames_must_be_at_least_one(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("VIDEO_SAMPLE_FRAMES", value)

    with pytest.raises(SettingsError, match="VIDEO_SAMPLE_FRAMES"):
        load_settings()


@pytest.mark.parametrize("value", ["63", "0", "big"])
def test_thumbnail_size_is_at_least_the_map_size(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("THUMBNAIL_SIZE", value)

    with pytest.raises(SettingsError, match="THUMBNAIL_SIZE"):
        load_settings()


def test_models_dir_may_start_at_the_home_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("MODELS_DIR", "~/models")

    assert load_settings().models_dir == Path.home() / "models"


def test_derived_files_have_a_folder_of_their_own_in_the_data_dir(tmp_path: Path) -> None:
    settings = Settings(photo_dir=tmp_path, data_dir=tmp_path / "data")

    assert settings.derived_dir == tmp_path / "data" / "derived"


def test_fake_now_needs_a_utc_offset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("FAKE_NOW", "2030-01-01T22:00:00Z")
    assert load_settings().fake_now == dt.datetime(2030, 1, 1, 22, tzinfo=dt.UTC)

    monkeypatch.setenv("FAKE_NOW", "2030-01-01T22:00:00")
    with pytest.raises(SettingsError, match="FAKE_NOW"):
        load_settings()


def test_quiet_hours_and_timezone_are_read_and_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("WORKER_QUIET_HOURS", "Mon-Fri 17:00-02:00; Sat-Sun 07:00-02:00")
    monkeypatch.setenv("TZ", "America/Toronto")

    settings = load_settings()

    assert settings.worker_quiet_hours is not None
    assert len(settings.worker_quiet_hours.periods) == 7
    assert settings.tz == ZoneInfo("America/Toronto")
    assert "WORKER_QUIET_HOURS=Mon-Fri 17:00-02:00; Sat-Sun 07:00-02:00 " in settings.summary()
    assert "TZ=America/Toronto " in settings.summary()


def test_empty_quiet_hours_means_always_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("WORKER_QUIET_HOURS", " ")

    assert load_settings().worker_quiet_hours is None


def test_malformed_quiet_hours_are_rejected_with_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("WORKER_QUIET_HOURS", "Mon-Fri 5pm-11pm")

    with pytest.raises(SettingsError, match=r'WORKER_QUIET_HOURS: .*"Mon-Fri 5pm-11pm" isn\'t'):
        load_settings()


def test_scan_schedule_defaults_to_two_every_night(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")

    settings = load_settings()

    assert str(settings.scan_schedule) == "0 2 * * *"
    assert "SCAN_SCHEDULE=0 2 * * * " in settings.summary()


def test_scan_schedule_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("SCAN_SCHEDULE", " 30  3 * * 1-5 ")

    assert str(load_settings().scan_schedule) == "30 3 * * 1-5"


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("0 2 * *", "needs five fields"),
        ("61 2 * * *", "Bad minute"),
        ("@daily", "needs five fields"),
        ("", "needs five fields"),
    ],
)
def test_malformed_scan_schedule_is_rejected_with_the_reason(
    monkeypatch: pytest.MonkeyPatch, value: str, reason: str
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("SCAN_SCHEDULE", value)

    with pytest.raises(SettingsError, match=rf"SCAN_SCHEDULE: .*{reason}"):
        load_settings()


def test_unknown_timezone_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("TRASH_DIR", "/trash")
    monkeypatch.setenv("TZ", "Eastern")

    with pytest.raises(SettingsError, match="TZ"):
        load_settings()


@pytest.fixture
def read_only(tmp_path: Path) -> Iterator[Path]:
    """A folder this process can read but not write."""
    if os.getuid() == 0:
        pytest.skip("root can write anywhere")
    folder = tmp_path / "read-only"
    folder.mkdir()
    folder.chmod(0o555)
    yield folder
    folder.chmod(0o755)


def test_writable_folders_raise_nothing(tmp_path: Path) -> None:
    # DATA_DIR needn't exist yet: its nearest existing parent is what's written.
    settings = Settings(photo_dir=tmp_path, data_dir=tmp_path / "not-yet" / "data")

    assert data_dir_error(settings) is None
    assert photo_dir_warning(settings) is None


def test_a_missing_library_is_not_called_unwritable(tmp_path: Path, read_only: Path) -> None:
    assert photo_dir_warning(Settings(photo_dir=read_only / "not-there")) is None


def test_an_unwritable_data_dir_says_whose_it_is_and_what_to_set(
    tmp_path: Path, read_only: Path
) -> None:
    error = data_dir_error(Settings(photo_dir=tmp_path, data_dir=read_only / "data"))

    assert error is not None
    assert error.startswith(f"DATA_DIR ({read_only / 'data'}) isn't writable by this process, ")
    assert f"UID {os.getuid()} (GID {os.getgid()})" in error
    assert f"{read_only} belongs to UID {os.getuid()}" in error
    assert "set APP_UID and APP_GID in .env" in error


def test_an_unwritable_library_is_a_warning_that_trashing_will_fail(read_only: Path) -> None:
    warning = photo_dir_warning(Settings(photo_dir=read_only))

    assert warning is not None
    assert warning.startswith(f"PHOTO_DIR ({read_only}) isn't writable")
    assert warning.endswith("Trashing a file will fail.")


def test_quality_weights_parse_with_signals_left_out_weighing_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("QUALITY_WEIGHTS", " Blur=1, exposure = 0.5 ")

    weights = load_settings().quality_weights

    assert weights == {"blur": 1.0, "exposure": 0.5, "resolution": 0.0, "aesthetic": 0.0}
    assert str(weights) == "blur=1,exposure=0.5,resolution=0,aesthetic=0"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("blur=0.5,sharpness=1", "'sharpness=1' isn't NAME=WEIGHT"),
        ("blur", "'blur' isn't NAME=WEIGHT"),
        ("blur=lots", "blur's weight 'lots' isn't a number"),
        ("blur=-1", "blur's weight must be 0 or more"),
        ("blur=nan", "blur's weight must be 0 or more"),
        ("aesthetic=1", "blur, exposure or resolution needs a weight above 0"),
    ],
)
def test_bad_quality_weights_stop_startup(
    monkeypatch: pytest.MonkeyPatch, value: str, message: str
) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv("QUALITY_WEIGHTS", value)
    with pytest.raises(SettingsError, match="QUALITY_WEIGHTS") as error:
        load_settings()
    assert message in str(error.value)


@pytest.mark.parametrize("name", ["QUALITY_THRESHOLD", "JUNK_THRESHOLD"])
def test_thresholds_are_between_0_and_1(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("PHOTO_DIR", "/photos")
    monkeypatch.setenv(name, "1.5")
    with pytest.raises(SettingsError, match=name):
        load_settings()
