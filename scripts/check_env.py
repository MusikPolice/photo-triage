#!/usr/bin/env python3
"""App-level checks for `just doctor`, after `scripts/bootstrap.sh --check`
(dev-environment §2): `.env` and the settings it gives, and whether Ollama
answers at `OLLAMA_URL` with `OLLAMA_MODEL`.

Run from the repo root in the backend's environment:
  uv run --no-sync --project backend python scripts/check_env.py

Prints each check as the bootstrap does and exits 1 if any failed. The tool and
version checks stay in the bootstrap script.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from photo_triage.db.migrate import SchemaError, check_schema
from photo_triage.ml.tagger import OllamaTagger, TaggerError
from photo_triage.settings import ENV_FILE, SettingsError, load_settings

UTC_NAMES = frozenset({"UTC", "Etc/UTC", "Etc/Universal", "Universal", "Etc/Zulu", "Zulu"})
"""What `TZ` is when it's unset or left as UTC: no household's timezone."""

REAL_LIBRARY = Path("/mnt/pictures")
"""The real photo library, mounted read-only in dev (dev-environment §1)."""


@dataclass(frozen=True)
class Result:
    level: Literal["ok", "warn", "fail"]
    message: str


def run_checks(real_library: Path = REAL_LIBRARY) -> list[Result]:
    results: list[Result] = []
    env_file = Path(os.environ.get(ENV_FILE, ".env"))
    if env_file.exists():
        results.append(Result("ok", f"{env_file} found"))
    else:
        results.append(
            Result("fail", f"No {env_file}. Copy .env.example to .env and edit it (README).")
        )

    try:
        settings = load_settings()
    except SettingsError as e:
        results.append(Result("fail", str(e)))
        return results
    results.append(Result("ok", f"settings are valid: {settings.summary()}"))

    if settings.tz.key in UTC_NAMES:
        results.append(
            Result(
                "warn",
                f"TZ is {settings.tz.key}, the default. Set it to the household's timezone "
                "(e.g. TZ=America/Toronto),\nor Android videos' capture times and quiet "
                "hours are taken as UTC (plan §9).",
            )
        )
    else:
        results.append(Result("ok", f"TZ is {settings.tz.key}"))

    photo_dir = settings.photo_dir.resolve()
    if photo_dir.is_relative_to(real_library):
        if os.access(photo_dir, os.W_OK):
            results.append(
                Result(
                    "fail",
                    f"PHOTO_DIR ({photo_dir}) is in the real library, and it's WRITABLE. "
                    f"Remount {real_library} read-only before running anything "
                    "(dev-environment §1).",
                )
            )
        else:
            results.append(Result("ok", f"PHOTO_DIR ({photo_dir}) is read-only"))

    try:
        check_schema(settings.data_dir)
    except SchemaError as e:
        results.append(Result("warn", str(e)))
    else:
        results.append(Result("ok", "the database is at the head revision"))
    return results


def ollama_check(tagger: OllamaTagger) -> Result:
    """Whether Ollama answers and has the model. Warnings only: nothing but the
    tagging stage needs it, and it pulls a missing model itself."""
    try:
        has_model = tagger.has_model()
    except TaggerError as e:
        return Result(
            "warn",
            f"{e}.\nTagging waits until it answers. `just dev` starts it; "
            "`just dev --no-ollama` doesn't.",
        )
    if not has_model:
        return Result(
            "warn",
            f"Ollama answers, but hasn't got {tagger.model} yet. The worker pulls it "
            "before tagging (1 to 4 GB).",
        )
    return Result("ok", f"Ollama answers, with {tagger.model}")


def main() -> int:
    color = sys.stdout.isatty()
    bold, reset = ("\033[1m", "\033[0m") if color else ("", "")
    marks = {"ok": ("✓", "\033[32m"), "warn": ("!", "\033[33m"), "fail": ("✗", "\033[31m")}

    print(f"\n{bold}==> .env, settings and Ollama{reset}")
    results = run_checks()
    try:
        settings = load_settings()
    except SettingsError:
        pass  # run_checks reported it
    else:
        results.append(ollama_check(OllamaTagger(settings.ollama_url, settings.ollama_model)))
    for result in results:
        mark, start = marks[result.level]
        first, *rest = result.message.splitlines()
        text = "\n".join([f"  {mark} {first}", *(f"    {line}" for line in rest)])
        print(f"{start if color else ''}{text}{reset}")
    failed = any(r.level == "fail" for r in results)
    print(f"\n  {'.env check failed.' if failed else '.env OK.'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
