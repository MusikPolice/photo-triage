"""The database engine, the migrations and the Phase 1 schema (dev-environment §6)."""

import datetime as dt
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from photo_triage.db.engine import BUSY_TIMEOUT_MS, DB_FILENAME
from photo_triage.db.models import Item, Job, JobStats, MediaType

# plan §8
PHASE_1_COLUMNS = {
    "items": {
        "id",
        "content_hash",
        "damaged",
        "path",
        "media_type",
        "file_size_bytes",
        "file_mtime_ns",
        "width",
        "height",
        "duration_s",
        "orientation",
        "taken_at_local",
        "first_seen_at",
        "last_seen_at",
        "missing_since",
        "status",
        "reviewed",
    },
    "jobs": {
        "id",
        "actor",
        "item_id",
        "stage",
        "priority",
        "status",
        "attempts",
        "last_error",
        "enqueued_at",
        "retry_at",
        "started_at",
        "finished_at",
        "stage_version",
        "output_changed_at",
        "machine_id",
        "lease_expires_at",
    },
    "job_stats": {"hour_start_at", "stage", "processed", "errors", "busy_seconds"},
    "worker_controls": {"scope", "paused", "actor", "changed_at"},
    "worker_heartbeat": {"id", "started_at", "seen_at", "stopped_at"},
}

NOW = dt.datetime(2026, 10, 3, 12, tzinfo=dt.UTC)


def _tables(engine: Engine) -> set[str]:
    return set(sa.inspect(engine).get_table_names()) - {"alembic_version"}


def test_open_database_creates_the_file_in_the_data_dir(tmp_path: Path, engine: Engine) -> None:
    with engine.connect():
        pass
    assert (tmp_path / "data" / DB_FILENAME).is_file()


def test_every_connection_uses_wal_and_enforces_foreign_keys(engine: Engine) -> None:
    for _ in range(2):  # a second, fresh connection is configured too
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == BUSY_TIMEOUT_MS
        engine.dispose()


def test_every_migration_upgrades_downgrades_and_upgrades_again(
    engine: Engine, alembic_cfg: Config
) -> None:
    revisions = list(reversed(list(ScriptDirectory.from_config(alembic_cfg).walk_revisions())))
    assert revisions, "no migrations found"
    for rev in revisions:
        command.upgrade(alembic_cfg, rev.revision)
        command.downgrade(alembic_cfg, "-1")
        command.upgrade(alembic_cfg, rev.revision)

    command.downgrade(alembic_cfg, "base")
    assert _tables(engine) == set()
    command.upgrade(alembic_cfg, "head")
    assert _tables(engine) >= PHASE_1_COLUMNS.keys()


def test_migrations_have_a_single_head(alembic_cfg: Config) -> None:
    heads = ScriptDirectory.from_config(alembic_cfg).get_heads()
    assert len(heads) == 1, (
        f"migrations branch into heads {heads}: re-parent the newer migration onto the other "
        "(`down_revision`), or merge them with `alembic merge`"
    )


def test_models_and_migrations_agree(migrated: Engine, alembic_cfg: Config) -> None:
    command.check(alembic_cfg)  # raises if autogenerate would produce a migration


def test_phase_1_tables_have_the_plan_columns(migrated: Engine) -> None:
    inspector = sa.inspect(migrated)
    for table, columns in PHASE_1_COLUMNS.items():
        assert {c["name"] for c in inspector.get_columns(table)} == columns, table


def _item(content_hash: str | None = "a" * 64) -> Item:
    return Item(
        content_hash=content_hash,
        path="2024/01/a.jpg",
        media_type=MediaType.PHOTO,
        file_size_bytes=1,
        file_mtime_ns=0,
        first_seen_at=NOW,
        last_seen_at=NOW,
    )


def test_enums_are_stored_as_their_values_and_checked(migrated: Engine) -> None:
    with Session(migrated) as session:
        session.add(_item())
        session.commit()
    with migrated.connect() as conn:
        assert conn.exec_driver_sql("SELECT media_type, status FROM items").one() == (
            "photo",
            "active",
        )
        with pytest.raises(IntegrityError):
            conn.exec_driver_sql("UPDATE items SET status = 'deleted'")


def test_copies_and_unhashed_files_are_items_of_their_own(migrated: Engine) -> None:
    with Session(migrated) as session:
        session.add_all([_item(), _item(), _item(None), _item(None)])
        session.commit()
        assert session.scalar(sa.select(sa.func.count()).select_from(Item)) == 4


def test_jobs_need_an_existing_item_and_go_with_it(migrated: Engine) -> None:
    with Session(migrated) as session:
        session.add(Job(item_id=999, stage="scan", priority=1, enqueued_at=NOW))
        with pytest.raises(IntegrityError):
            session.commit()

    with Session(migrated) as session:
        item = _item()
        session.add(item)
        session.flush()
        session.add(Job(item_id=item.id, stage="scan", priority=1, enqueued_at=NOW))
        session.add(Job(item_id=None, stage="layout", priority=6, enqueued_at=NOW))
        session.commit()
        session.delete(item)
        session.commit()
        assert session.scalars(sa.select(Job.stage)).all() == ["layout"]


def test_timestamps_round_trip_as_aware_utc(migrated: Engine) -> None:
    eastern = dt.timezone(dt.timedelta(hours=-4))
    with Session(migrated) as session:
        session.add(Job(stage="scan", priority=1, enqueued_at=NOW.astimezone(eastern)))
        session.commit()
    with Session(migrated) as session:
        assert session.scalars(sa.select(Job.enqueued_at)).one() == NOW
        assert session.scalars(sa.select(Job.enqueued_at)).one().tzinfo == dt.UTC


def test_job_stats_keep_their_counts_between_daily_and_hourly_rows(
    engine: Engine, alembic_cfg: Config
) -> None:
    command.upgrade(alembic_cfg, "0002")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO job_stats VALUES ('2026-10-03', 'clip', 10, 1, 60.5), "
            "('2026-10-03', 'scan', 2, 0, 1.0)"
        )

    command.upgrade(alembic_cfg, "0003")
    with Session(engine) as session:
        rows = session.execute(
            sa.select(JobStats.hour_start_at, JobStats.stage, JobStats.processed).order_by(
                JobStats.stage
            )
        ).all()
        assert [tuple(r) for r in rows] == [
            (dt.datetime(2026, 10, 3, tzinfo=dt.UTC), "clip", 10),
            (dt.datetime(2026, 10, 3, tzinfo=dt.UTC), "scan", 2),
        ]
        session.add(
            JobStats(
                hour_start_at=dt.datetime(2026, 10, 3, 23, tzinfo=dt.UTC),
                stage="clip",
                processed=5,
                errors=2,
                busy_seconds=30.0,
            )
        )
        session.commit()

    command.downgrade(alembic_cfg, "0002")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT * FROM job_stats ORDER BY stage").all() == [
            ("2026-10-03", "clip", 15, 3, 90.5),
            ("2026-10-03", "scan", 2, 0, 1.0),
        ]


def test_queued_jobs_are_re_prioritised_with_metadata_reads_before_scans(
    engine: Engine, alembic_cfg: Config
) -> None:
    command.upgrade(alembic_cfg, "0022")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO jobs (stage, priority, status, attempts, enqueued_at) VALUES "
            "('scan', 1, 'pending', 0, '2026-10-03 12:00:00'), "
            "('metadata_read', 1, 'pending', 0, '2026-10-03 12:00:01'), "
            "('clip', 3, 'done', 1, '2026-10-03 12:00:02')"
        )

    command.upgrade(alembic_cfg, "0023")
    with Session(engine) as session:
        rows = session.execute(sa.select(Job.stage, Job.priority).order_by(Job.id)).all()
        assert [tuple(r) for r in rows] == [("scan", 3), ("metadata_read", 2), ("clip", 5)]

    command.downgrade(alembic_cfg, "0022")
    with Session(engine) as session:
        assert session.scalars(sa.select(Job.priority).order_by(Job.id)).all() == [1, 1, 3]
