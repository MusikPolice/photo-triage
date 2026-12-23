"""`scripts/quality_report.py`: score distributions and flagged counts over a
database, for calibrating the thresholds (#179)."""

import datetime as dt
import importlib.util
import sys
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from photo_triage.db.engine import DB_FILENAME
from photo_triage.db.models import Decision, Item, MediaType, Quality, Review, ReviewKind

_SCRIPT = Path(__file__).parents[3] / "scripts" / "quality_report.py"
_spec = importlib.util.spec_from_file_location("quality_report", _SCRIPT)
assert _spec and _spec.loader
quality_report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quality_report)

AT = dt.datetime(2026, 12, 22, tzinfo=dt.UTC)


def _add(engine: Engine, n: int, path: str, **signals: object) -> int:
    with sessionmaker(engine).begin() as session:
        item = Item(
            content_hash=f"{n:064x}",
            path=path,
            media_type=MediaType.PHOTO,
            file_size_bytes=1,
            file_mtime_ns=0,
            first_seen_at=AT,
            last_seen_at=AT,
        )
        session.add(item)
        session.flush()
        values: dict[str, object] = {
            "blur": 0.9,
            "exposure": 1.0,
            "resolution": 0.95,
            "dark_clipped_fraction": 0.0,
            "bright_clipped_fraction": 0.0,
            "mean_brightness": 0.45,
            "aesthetic": 0.7,
            "junk_label": "screenshot",
            "junk_score": 0.1,
        }
        session.add(Quality(item_id=item.id, **{**values, **signals}))
        return item.id


def test_prints_distributions_and_flagged_counts_and_no_paths(
    migrated: Engine,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add(migrated, 1, "family/private-name-1.jpg")
    _add(migrated, 2, "family/private-name-2.jpg", blur=0.05, aesthetic=0.2)
    _add(migrated, 3, "family/private-name-3.jpg", junk_score=0.95, junk_label="receipt")
    db = tmp_path / "data" / DB_FILENAME
    monkeypatch.setattr(sys, "argv", ["quality_report.py", str(db)])

    quality_report.main()

    out = capsys.readouterr().out
    assert "3 active items scored or damaged" in out
    assert "composite" in out and "p50" in out
    assert "receipt" in out
    # The defaults flag the receipt only: the blurry one's composite is 0.42.
    assert "At the defaults (quality 0.35, junk 0.7): 1 flagged, by reason:" in out
    assert "likely receipt" in out
    assert "private-name" not in out and "family/" not in out


def test_refuses_a_database_with_no_scores(migrated: Engine, tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="No scored items"):
        quality_report.read(tmp_path / "data" / DB_FILENAME)


def test_top_tallies_kept_items_as_false_positives_by_reason(
    migrated: Engine,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receipt = _add(migrated, 1, "a/1.jpg", junk_score=0.99, junk_label="receipt")
    screenshot = _add(migrated, 2, "a/2.jpg", junk_score=0.95, junk_label="screenshot")
    _add(migrated, 3, "a/3.jpg", junk_score=0.9, junk_label="receipt", blur=0.1)
    _add(migrated, 4, "a/4.jpg")  # not flagged
    with sessionmaker(migrated).begin() as session:
        session.add(
            Review(
                item_id=screenshot,
                kind=ReviewKind.QUALITY,
                decision=Decision.KEEP,
                actor="anonymous",
                decided_at=AT,
            )
        )
    db = tmp_path / "data" / DB_FILENAME
    monkeypatch.setattr(sys, "argv", ["quality_report.py", str(db), "--top", "2"])

    quality_report.main()

    out = capsys.readouterr().out
    # The 2 worst: the receipt at 0.99, then the screenshot at 0.95 (kept).
    assert "Verdicts on the 2 worst flagged" in out
    assert "rightly flagged 1, false positives 1 (50% right)" in out
    assert "likely receipt                  1      0     100%" in out
    assert "likely screenshot               0      1       0%" in out
    assert f"  1. http://localhost:8010/?item={receipt} \n" in out
    assert f"  2. http://localhost:8010/?item={screenshot} kept" in out
    assert "a/1.jpg" not in out


def test_keep_records_a_keep_through_the_dry_run_s_api(
    migrated: Engine,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worst = _add(migrated, 1, "a/1.jpg", junk_score=0.99, junk_label="receipt")
    _add(migrated, 2, "a/2.jpg", junk_score=0.95, junk_label="screenshot")
    kept: list[int] = []
    monkeypatch.setattr(quality_report, "keep", kept.append)
    db = tmp_path / "data" / DB_FILENAME
    monkeypatch.setattr(sys, "argv", ["quality_report.py", str(db), "--top", "2", "--keep", "1"])

    quality_report.main()

    assert kept == [worst]
    monkeypatch.setattr(sys, "argv", ["quality_report.py", str(db), "--top", "2", "--keep", "3"])
    with pytest.raises(SystemExit, match="No item 3 in the top 2"):
        quality_report.main()
