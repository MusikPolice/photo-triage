"""photo-triage's tagging agent: tags photos for the NUC on another machine while
that machine is free (plan §6.6, #278).

Run it on a machine with Ollama, such as a Windows desktop with an NVIDIA GPU:

    uv run tools/tag_agent.py --server http://nuc:8000 --key KEY

The key comes from the NUC's Activity page ("Add a machine"). The first run saves
the server and key in the config file, so later runs need neither. Other commands:
`pause` and `resume` (stop and start tagging on this machine), `status` (what it
would do now). It uses only Python's standard library.

While the machine is free, it asks the NUC for a photo (`/api/agents/claim`), sends
the Ollama request it gets to this machine's Ollama, pulling the model first if
Ollama lacks it, and sends Ollama's answer back (`/api/agents/result`). About once a
minute it tells the NUC whether it's free and why not (`/api/agents/heartbeat`). It
makes only outgoing requests: the machine needs no open port, and Ollama listens
only on the machine itself.

The machine is busy, and the agent asks for nothing, when any of these holds:

- it's paused (`pause`);
- it's within the owner's hours (`hours` in the config, in `WORKER_QUIET_HOURS`'
  format, e.g. `Mon-Fri 17:00-23:00; Sat-Sun 08:00-23:00`, in local time);
- someone used the keyboard or mouse in the last `idle_minutes` (30), on Windows;
- another program is using the GPU: a process other than Ollama in `nvidia-smi`'s
  compute list, or the GPU busier than `gpu_busy_percent` (30%) between photos;
- Ollama isn't answering.

A 401 from the NUC means the key was revoked: the agent stops, saying so.
"""

import argparse
import csv
import ctypes
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VERSION = "1"

HEARTBEAT_S = 60.0
"""How often it tells the NUC whether it's free."""

IDLE_POLL_S = 30.0
"""How long it waits before asking again when the NUC has nothing, or it's busy."""

OLLAMA_TIMEOUT_S = 900.0
"""How long one caption may take: seconds on a GPU, a minute or so on a CPU."""

PULL_TIMEOUT_S = 3600.0

REQUEST_TIMEOUT_S = 30.0

DEFAULTS: dict[str, Any] = {
    "server": None,
    "key": None,
    "ollama_url": "http://127.0.0.1:11434",
    "idle_minutes": 30,
    "gpu_busy_percent": 30,
    "hours": "",
    "paused": False,
}


def default_config_path() -> Path:
    """%APPDATA%\\photo-triage\\tag-agent.json on Windows, else ~/.config/…."""
    base = os.environ.get("APPDATA") or os.path.join(Path.home(), ".config")
    return Path(base) / "photo-triage" / "tag-agent.json"


# --- The owner's hours: the same format and meaning as photo_triage.quiet_hours -----

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
MINUTES_PER_DAY = 24 * 60
MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY
_PERIOD = re.compile(
    r"(?P<first>[a-z]{3})(?:-(?P<last>[a-z]{3}))?\s+(?P<start>\d\d:\d\d)-(?P<end>\d\d:\d\d)",
    re.IGNORECASE,
)


class HoursError(ValueError):
    pass


@dataclass(frozen=True)
class Period:
    weekday: int
    start: int
    """Minutes from midnight."""
    end: int
    """On the next day if at or before `start`."""


def parse_hours(value: str) -> list[Period]:
    """Read the owner's hours, or raise `HoursError`. Empty means none. Periods are
    `WORKER_QUIET_HOURS`': a day or day range, then a time range; an end at or before
    the start is on the next day."""
    periods: list[Period] = []
    if not value.strip():
        return periods
    for part in (p.strip() for p in value.split(";")):
        if not part:
            continue
        match = _PERIOD.fullmatch(part)
        if match is None:
            raise HoursError(f'"{part}" isn\'t a day or day range and a time range')
        first = _day(match["first"], part)
        last = first if match["last"] is None else _day(match["last"], part)
        if last < first:
            raise HoursError(f'"{part}": a day range must run forwards from Mon to Sun')
        start, end = _minutes(match["start"], part), _minutes(match["end"], part)
        if start == end:
            raise HoursError(f'"{part}": the period starts and ends at the same time')
        periods += [Period(weekday, start, end) for weekday in range(first, last + 1)]
    if not periods:
        raise HoursError("no periods given")
    if _covers_whole_week(periods):
        raise HoursError("the periods cover the whole week, so it would never tag")
    return periods


def in_hours(periods: list[Period], now: dt.datetime) -> bool:
    """Whether `now`, a local time, is within one of the periods."""
    for offset in (0, -1):  # a period that started today, or yesterday and runs on
        day = now.date() + dt.timedelta(days=offset)
        for period in periods:
            if period.weekday != day.weekday():
                continue
            start = dt.datetime.combine(day, dt.time()) + dt.timedelta(
                minutes=period.start
            )
            end_day = day + dt.timedelta(days=1) if period.end <= period.start else day
            end = dt.datetime.combine(end_day, dt.time()) + dt.timedelta(
                minutes=period.end
            )
            if start <= now.replace(tzinfo=None) < end:
                return True
    return False


def _day(name: str, part: str) -> int:
    try:
        return DAYS.index(name.lower())
    except ValueError:
        raise HoursError(f'"{part}": "{name}" isn\'t a day (Mon, Tue, … Sun)') from None


def _minutes(text: str, part: str) -> int:
    hours, minutes = (int(n) for n in text.split(":"))
    if hours > 23 or minutes > 59:
        raise HoursError(f'"{part}": "{text}" isn\'t a time from 00:00 to 23:59')
    return hours * 60 + minutes


def _covers_whole_week(periods: list[Period]) -> bool:
    spans: list[tuple[int, int]] = []
    for period in periods:
        start = period.weekday * MINUTES_PER_DAY + period.start
        end = period.weekday * MINUTES_PER_DAY + period.end
        if period.end <= period.start:
            end += MINUTES_PER_DAY
        if end > MINUTES_PER_WEEK:
            spans += [(start, MINUTES_PER_WEEK), (0, end - MINUTES_PER_WEEK)]
        else:
            spans.append((start, end))
    covered_to = 0
    for start, end in sorted(spans):
        if start > covered_to:
            return False
        covered_to = max(covered_to, end)
    return covered_to >= MINUTES_PER_WEEK


# --- Readings from the machine, each replaceable in tests -----------------------------


def idle_seconds() -> float | None:
    """Seconds since the last keyboard or mouse input, on Windows; None elsewhere."""
    if sys.platform != "win32":
        return None

    class LastInputInfo(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LastInputInfo()
    info.cbSize = ctypes.sizeof(LastInputInfo)
    windll = getattr(ctypes, "windll")  # noqa: B009  (Windows only)
    if not windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    return (windll.kernel32.GetTickCount() - info.dwTime) / 1000.0


@dataclass(frozen=True)
class GpuReading:
    name: str | None
    utilization_percent: int | None
    other_programs: list[str]
    """Processes other than Ollama using the GPU for compute."""


def _run(*command: str) -> list[str]:
    return subprocess.run(
        command, capture_output=True, text=True, timeout=10, check=True
    ).stdout.splitlines()


def _names_by_pid() -> dict[str, str]:
    """Every process's name by pid, from Windows' `tasklist`; empty elsewhere."""
    try:
        rows = _run("tasklist", "/FO", "CSV", "/NH")
    except (OSError, subprocess.SubprocessError):
        return {}
    names: dict[str, str] = {}
    for row in csv.reader(rows):
        if len(row) >= 2:
            names[row[1]] = row[0]
    return names


def other_programs(
    apps: list[str], names_by_pid: Callable[[], dict[str, str]]
) -> list[str]:
    """The programs other than Ollama in `nvidia-smi`'s compute list (`pid, name` lines).

    Windows hides some processes' names ("[Insufficient Permissions]"): those are looked
    up by pid, and one that still has no name is left out, since GPU use still catches a
    game."""
    found: list[str] = []
    lookup: dict[str, str] | None = None
    for pid, _, raw in (line.partition(",") for line in apps if line.strip()):
        name = raw.strip().replace("\\", "/").rsplit("/", 1)[-1]  # a Windows path
        if not name or name.startswith("["):
            if lookup is None:
                lookup = names_by_pid()
            name = lookup.get(pid.strip(), "")
        if name and "llama" not in name.lower():
            found.append(name)
    return found


def read_gpu() -> GpuReading | None:
    """The NVIDIA GPU's name, use and other programs on it, from `nvidia-smi`; None
    without one."""
    try:
        gpu = _run(
            "nvidia-smi",
            "--query-gpu=name,utilization.gpu",
            "--format=csv,noheader,nounits",
        )
        apps = _run(
            "nvidia-smi",
            "--query-compute-apps=pid,process_name",
            "--format=csv,noheader",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    name, _, use = (gpu[0] if gpu else "").partition(",")
    return GpuReading(
        name=name.strip() or None,
        utilization_percent=int(use) if use.strip().isdigit() else None,
        other_programs=other_programs(apps, _names_by_pid),
    )


# --- Talking to the NUC and to Ollama -------------------------------------------------


class Revoked(Exception):
    """The NUC refused the key."""


class Unreachable(Exception):
    """The NUC or Ollama didn't answer."""


def _http(
    method: str,
    url: str,
    body: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = REQUEST_TIMEOUT_S,
) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return e.code, raw.decode(errors="replace")
    except (urllib.error.URLError, OSError) as e:
        raise Unreachable(f"{url}: {getattr(e, 'reason', e)}") from None


@dataclass
class Agent:
    """One machine's agent. The readings and the clock are fields, so tests can
    replace them."""

    config: dict[str, Any]
    save: Callable[[dict[str, Any]], None] = lambda _config: None
    idle: Callable[[], float | None] = idle_seconds
    gpu: Callable[[], GpuReading | None] = read_gpu
    now: Callable[[], dt.datetime] = dt.datetime.now
    log: Callable[[str], None] = lambda line: print(line, flush=True)
    _last_beat: float = field(default=0.0, repr=False)
    _last_state: tuple[bool, str | None] | None = field(default=None, repr=False)
    _have_model: set[str] = field(default_factory=set[str], repr=False)

    # The NUC.

    def _nuc(self, path: str, body: Any = None) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self.config['key']}"}
        status, answer = _http(
            "POST", f"{self.config['server'].rstrip('/')}{path}", body, headers
        )
        if status == 401:
            raise Revoked(
                "The NUC refused this machine's key: it was revoked, or is wrong."
            )
        return status, answer

    # Ollama.

    def _ollama(
        self, path: str, body: Any = None, timeout: float = REQUEST_TIMEOUT_S
    ) -> tuple[int, Any]:
        method = "GET" if body is None else "POST"
        return _http(
            method,
            f"{self.config['ollama_url'].rstrip('/')}{path}",
            body,
            timeout=timeout,
        )

    def _ensure_model(self, model: str) -> None:
        if model in self._have_model:
            return
        _, answer = self._ollama("/api/tags")
        names = {m.get("name") for m in (answer or {}).get("models", [])}
        if model not in names and f"{model}:latest" not in names:
            self.log(f"Ollama doesn't have {model}; pulling it (once)")
            status, reply = self._ollama(
                "/api/pull", {"model": model, "stream": False}, timeout=PULL_TIMEOUT_S
            )
            if status != 200:
                raise Unreachable(f"Ollama couldn't pull {model}: {reply}")
        self._have_model.add(model)

    # Whether it's free.

    def busy_reason(self) -> str | None:
        """Why the machine isn't free to tag now, or None if it is."""
        if self.config.get("paused"):
            return "Paused on this machine"
        if in_hours(parse_hours(self.config.get("hours") or ""), self.now()):
            return "Within its owner's hours"
        idle = self.idle()
        minutes = float(self.config.get("idle_minutes", 30))
        if idle is not None and idle < minutes * 60:
            return "Someone is using the PC"
        reading = self.gpu()
        if reading is not None:
            if reading.other_programs:
                return f"{reading.other_programs[0]} is using the GPU"
            limit = int(self.config.get("gpu_busy_percent", 30))
            if (
                reading.utilization_percent is not None
                and reading.utilization_percent > limit
            ):
                return (
                    f"Another program is using the GPU ({reading.utilization_percent}%)"
                )
        try:
            self._ollama("/api/tags")
        except Unreachable:
            return "Ollama isn't answering"
        return None

    def _heartbeat(self, reason: str | None, *, force: bool = False) -> None:
        state = (reason is None, reason)
        if (
            not force
            and state == self._last_state
            and time.monotonic() - self._last_beat < HEARTBEAT_S
        ):
            return
        reading = self.gpu()
        self._nuc(
            "/api/agents/heartbeat",
            {
                "free": reason is None,
                "reason": reason,
                "gpu": None if reading is None else reading.name,
                "version": VERSION,
            },
        )
        if state != self._last_state:
            self.log("Free: asking for photos" if reason is None else f"Busy: {reason}")
        self._last_beat, self._last_state = time.monotonic(), state

    # One turn of the loop.

    def step(self) -> str:
        """Do one thing: report busy, find nothing to do, or tag one photo. Returns
        which: `busy`, `idle` or `tagged`. Raises `Revoked` if the key is refused."""
        reason = self.busy_reason()
        self._heartbeat(reason)
        if reason is not None:
            return "busy"
        status, job = self._nuc("/api/agents/claim")
        if status == 204 or not job:
            return "idle"
        if status != 200:
            raise Unreachable(f"The NUC answered {status} to a claim: {job}")
        try:
            self._ensure_model(job["model"])
            started = time.monotonic()
            code, answer = self._ollama(
                "/api/generate", job["request"], timeout=OLLAMA_TIMEOUT_S
            )
            if code != 200:
                answer = {"error": f"Ollama answered {code}: {answer}"}
        except Unreachable as e:
            # The lease runs out and the job goes back to the queue; say why meanwhile.
            self._heartbeat(f"Ollama isn't answering: {e}", force=True)
            return "busy"
        self._nuc("/api/agents/result", {"job_id": job["job_id"], "answer": answer})
        self.log(f"Tagged item {job['item_id']} in {time.monotonic() - started:.1f} s")
        return "tagged"

    def run(self) -> None:
        """Tag until stopped (Ctrl-C) or the key is refused."""
        self.log(f"Tagging for {self.config['server']}. Ctrl-C stops.")
        while True:
            try:
                if self.step() != "tagged":
                    time.sleep(IDLE_POLL_S)
            except Unreachable as e:
                self.log(f"Can't reach what it needs, trying again shortly: {e}")
                time.sleep(IDLE_POLL_S)


# --- The command line -----------------------------------------------------------------


def load_config(path: Path) -> dict[str, Any]:
    config = dict(DEFAULTS)
    if path.is_file():
        config.update(json.loads(path.read_text(encoding="utf-8")))
    return config


def save_config(path: Path, config: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")


def url_problem(url: str) -> str | None:
    """Why `url` can't be the NUC's address, or None if it can."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or "\\" in url:
        return f"{url} isn't a web address: it should look like http://nuc:8000"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tag_agent.py", description=(__doc__ or "").split("\n\n")[0]
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=["run", "pause", "resume", "status"],
    )
    parser.add_argument("--server", help="the NUC's address, e.g. http://nuc:8000")
    parser.add_argument("--key", help="this machine's key, from the Activity page")
    parser.add_argument("--config", type=Path, default=default_config_path())
    args = parser.parse_args(argv)

    config = load_config(args.config)
    if args.server:
        if problem := url_problem(args.server):
            print(problem, file=sys.stderr)
            return 2
        config["server"] = args.server
    if args.key:
        config["key"] = args.key
    if args.command in ("pause", "resume"):
        config["paused"] = args.command == "pause"
        save_config(args.config, config)
        print("Paused: no tagging until resume." if config["paused"] else "Resumed.")
        return 0
    if not config["server"] or not config["key"]:
        print(
            "First run: give --server and --key (from the NUC's Activity page).",
            file=sys.stderr,
        )
        return 2
    try:
        parse_hours(config.get("hours") or "")
    except HoursError as e:
        print(f"The hours in {args.config} aren't right: {e}", file=sys.stderr)
        return 2
    save_config(args.config, config)
    agent = Agent(config, save=lambda c: save_config(args.config, c))
    if args.command == "status":
        print(f"Busy: {agent.busy_reason()}" if agent.busy_reason() else "Free to tag.")
        return 0
    try:
        agent.run()
    except Revoked as e:
        print(e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
