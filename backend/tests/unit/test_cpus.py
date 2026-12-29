"""The API's thread count: the container's CPU cap, or every core but one (#249)."""

from pathlib import Path

import numpy as np
import pytest

from photo_triage import cpus
from photo_triage.api.faces import SUGGESTION_QUANTILE, _card_quantiles


def _cpu_max(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "cpu.max"
    path.write_text(text)
    return path


@pytest.mark.parametrize(
    ("text", "cap"),
    [
        ("100000 100000\n", 1),
        ("150000 100000\n", 2),
        ("400000 100000\n", 4),
        ("max 100000\n", None),
    ],
)
def test_the_cap_is_the_cgroup_s_quota_rounded_up(
    tmp_path: Path, text: str, cap: int | None
) -> None:
    assert cpus.cpu_cap(_cpu_max(tmp_path, text)) == cap


def test_no_cgroup_file_is_no_cap(tmp_path: Path) -> None:
    assert cpus.cpu_cap(tmp_path / "missing") is None
    assert cpus.cpu_cap(_cpu_max(tmp_path, "nonsense")) is None


def test_under_a_cap_the_threads_are_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cpus, "cores", lambda: 8)
    assert cpus.default_threads(_cpu_max(tmp_path, "200000 100000")) == 2


def test_with_no_cap_one_core_is_left_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cpus, "cores", lambda: 8)
    assert cpus.default_threads(_cpu_max(tmp_path, "max 100000")) == 7
    monkeypatch.setattr(cpus, "cores", lambda: 1)
    assert cpus.default_threads(_cpu_max(tmp_path, "max 100000")) == 1


def test_a_cap_above_the_cores_is_the_cores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cpus, "cores", lambda: 2)
    assert cpus.default_threads(_cpu_max(tmp_path, "800000 100000")) == 2


def test_card_quantiles_are_numpy_s_higher_quantile_per_card() -> None:
    rng = np.random.default_rng(7)
    sizes = [1, 2, 3, 4, 5, 9, 13, 40]
    cards = np.repeat(np.arange(len(sizes), dtype=np.int64) * 10, sizes)
    sims = rng.random(len(cards)).astype(np.float32)
    got = list(_card_quantiles(cards, sims))
    assert [(c, first, count) for c, _, first, count in got] == [
        (i * 10, int(np.sum(sizes[:i])), n) for i, n in enumerate(sizes)
    ]
    for cluster_id, sim, first, count in got:
        want = np.quantile(sims[first : first + count], SUGGESTION_QUANTILE, method="higher")
        assert sim == pytest.approx(float(want)), cluster_id
