"""The tagging agent's own logic (tools/tag_agent.py, #278): when the machine is busy,
and that the owner's hours mean what `WORKER_QUIET_HOURS` means."""

import ast
import datetime as dt
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from photo_triage import quiet_hours

AGENT_PATH = Path(__file__).parents[3] / "tools" / "tag_agent.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tag_agent", AGENT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["tag_agent"] = module
    spec.loader.exec_module(module)
    return module


agent = _load()

UTC = ZoneInfo("UTC")
NOON = dt.datetime(2027, 1, 6, 12, 0)  # a Wednesday


def _agent(
    *,
    config: dict[str, Any] | None = None,
    idle: float | None = 3600.0,
    gpu: Any = None,
    now: dt.datetime = NOON,
) -> Any:
    made = agent.Agent(
        {**agent.DEFAULTS, "server": "http://nuc", "key": "k", **(config or {})},
        idle=lambda: idle,
        gpu=lambda: gpu,
        now=lambda: now,
    )
    made._ollama = lambda path, body=None, timeout=0: (200, {"models": []})
    return made


def test_a_free_machine_has_no_reason() -> None:
    assert _agent().busy_reason() is None


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"config": {"paused": True}}, "Paused on this machine"),
        ({"config": {"hours": "Wed 09:00-17:00"}}, "Within its owner's hours"),
        ({"idle": 60.0}, "Someone is using the PC"),
        (
            {"gpu": agent.GpuReading("RTX 5060", 5, ["Cyberpunk2077.exe"])},
            "Cyberpunk2077.exe is using the GPU",
        ),
        (
            {"gpu": agent.GpuReading("RTX 5060", 85, [])},
            "Another program is using the GPU (85%)",
        ),
    ],
)
def test_each_cause_makes_it_busy(kwargs: dict[str, Any], reason: str) -> None:
    assert _agent(**kwargs).busy_reason() == reason


def test_the_idle_time_and_gpu_limit_are_configurable() -> None:
    assert _agent(idle=11 * 60, config={"idle_minutes": 10}).busy_reason() is None
    quiet_gpu = agent.GpuReading("RTX 5060", 40, [])
    assert _agent(gpu=quiet_gpu, config={"gpu_busy_percent": 50}).busy_reason() is None


def test_without_windows_or_a_gpu_only_hours_and_pause_apply() -> None:
    assert _agent(idle=None, gpu=None).busy_reason() is None


def test_an_ollama_that_doesnt_answer_makes_it_busy() -> None:
    made = _agent()

    def down(path: str, body: Any = None, timeout: float = 0) -> Any:
        raise agent.Unreachable("refused")

    made._ollama = down
    assert made.busy_reason() == "Ollama isn't answering"


# --- The owner's hours, as photo_triage.quiet_hours reads them --------------------------

SPECS = [
    "Mon-Fri 17:00-23:00",
    "Mon-Thu 17:00-23:00; Fri 17:00-00:00; Sat 07:00-00:00; Sun 07:00-23:00",
    "Sat-Sun 22:00-06:30",
    "Sun 23:00-01:00; Wed 00:00-00:01",
    "mon 08:00-09:00;tue 08:00-09:00",
]


@pytest.mark.parametrize("spec", SPECS)
@given(minute=st.integers(0, 14 * 24 * 60 - 1))
def test_the_hours_match_quiet_hours(spec: str, minute: int) -> None:
    local = dt.datetime(2027, 1, 4) + dt.timedelta(minutes=minute)  # from a Monday
    expected = quiet_hours.parse(spec).is_quiet(local.replace(tzinfo=UTC), UTC)
    assert agent.in_hours(agent.parse_hours(spec), local) == expected


@pytest.mark.parametrize(
    "spec",
    [
        "Fri-Mon 08:00-09:00",
        "Mon 08:00-08:00",
        "Mon 25:00-26:00",
        "Funday 08:00-09:00",
        "Mon-Sun 00:00-00:00",
        "Mon-Sun 00:00-23:59; Mon-Sun 23:59-00:00",
        "lunch",
    ],
)
def test_the_hours_refuse_what_quiet_hours_refuses(spec: str) -> None:
    with pytest.raises(quiet_hours.QuietHoursError):
        quiet_hours.parse(spec)
    with pytest.raises(agent.HoursError):
        agent.parse_hours(spec)


def test_no_hours_means_never() -> None:
    assert agent.parse_hours("") == []
    assert not agent.in_hours([], NOON)


# --- It runs with Python alone ---------------------------------------------------------


def test_it_imports_only_the_standard_library() -> None:
    tree = ast.parse(AGENT_PATH.read_text())
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".")[0])
    assert modules and modules <= sys.stdlib_module_names, modules - sys.stdlib_module_names


# --- Reading nvidia-smi's compute list -------------------------------------------------


def test_ollama_is_not_another_program() -> None:
    apps = [
        r"1204, C:\Users\me\AppData\Local\Programs\Ollama\ollama.exe",
        r"1300, C:\Users\me\AppData\Local\Programs\Ollama\lib\ollama\llama-server.exe",
        r"5120, C:\Games\Cyberpunk 2077\bin\x64\Cyberpunk2077.exe",
    ]
    assert agent.other_programs(apps, dict) == ["Cyberpunk2077.exe"]


def test_a_hidden_name_is_looked_up_by_pid() -> None:
    apps = ["1204, [Insufficient Permissions]", "5120, [Insufficient Permissions]"]
    names = {"1204": "ollama.exe", "5120": "Cyberpunk2077.exe"}
    assert agent.other_programs(apps, lambda: names) == ["Cyberpunk2077.exe"]


def test_a_name_that_cant_be_found_doesnt_block() -> None:
    looked_up: list[int] = []

    def names() -> dict[str, str]:
        looked_up.append(1)
        return {}

    apps = ["1204, [Insufficient Permissions]", "1300, [Insufficient Permissions]"]
    assert agent.other_programs(apps, names) == []
    assert looked_up == [1]  # one tasklist call, however many hidden names
