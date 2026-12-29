"""How many CPUs this process may use, inside a container or out (plan §6.11).

A container's CPU cap (Compose `cpus:`) doesn't change what `os.cpu_count()` says:
that's still every core of the host. Libraries that start a thread per core (the
BLAS behind NumPy) then run more threads than the cap allows, and the kernel keeps
pausing them: a search that takes 0.6 s on one thread took 2-4 s on six under a
one-CPU cap (#249). The cap is in the cgroup's `cpu.max` instead."""

import math
import os
from pathlib import Path

from threadpoolctl import threadpool_limits  # pyright: ignore[reportMissingTypeStubs]

CPU_MAX = Path("/sys/fs/cgroup/cpu.max")
"""cgroup v2's CPU cap: "QUOTA PERIOD" in microseconds, or "max PERIOD" for none."""


def cpu_cap(cpu_max: Path = CPU_MAX) -> int | None:
    """The CPUs the cgroup's cap allows, rounded up, or None with no cap (or no
    cgroup v2, as outside Linux)."""
    try:
        quota, period = cpu_max.read_text().split()[:2]
    except (OSError, ValueError):
        return None
    if quota == "max":
        return None
    try:
        return max(1, math.ceil(int(quota) / int(period)))
    except (ValueError, ZeroDivisionError):
        return None


def cores() -> int:
    """The cores this process may run on."""
    return os.process_cpu_count() or 1


def default_threads(cpu_max: Path = CPU_MAX) -> int:
    """Threads to use when not set: all the cap allows, or with no cap every core
    but one, left for the server's other services (plan §6.11)."""
    cap = cpu_cap(cpu_max)
    if cap is not None:
        return min(cap, cores())
    return max(1, cores() - 1)


def limit_blas(threads: int) -> None:
    """Run the BLAS behind NumPy on `threads` threads from now on, in this process,
    though it's already loaded (the worker sets them before, by environment)."""
    threadpool_limits(limits=threads, user_api="blas")
