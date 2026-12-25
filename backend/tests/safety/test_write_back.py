"""Metadata write-back's safety tests (dev-environment §7), over every tier-1 item,
through the worker's own `main`:

- **Dry run is inert:** with `EXIF_WRITES_ENABLED` off, writes queued for every
  item are logged as a dry run, and every file's bytes and mtime, and every
  folder's, are as they were.
- **Pixel preservation:** with it on, every file's content hash (its decoded pixels,
  or a video's media streams) and exact mtime are unchanged by the writes.

Every write sets tags, the reviewed marker and people, and a photo's also a named
face region (#208). Labelling faces through the API with writes off changes no file
either.
"""

from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.testclient import TestClient
from test_no_escape import differences, outside, snapshot

from photo_triage.api.app import create_app
from photo_triage.db.models import Face, Item, MediaType, MetadataWrite, WriteStatus
from photo_triage.ml import FakeClip
from photo_triage.ml.faces import FakeFaces
from photo_triage.pipeline import identity, writeback
from photo_triage.pipeline.writeback import Field
from photo_triage.settings import Settings
from photo_triage.worker.__main__ import main
from photo_triage.worker.clock import utc_now
from photo_triage.worker.queue import JobQueue

TAGS = ["dog", "crème", "Ada Lovelace"]
PEOPLE = ["Ada Lovelace", "O'Brien, Jr. {x}"]
REGIONS = [
    {"name": "Ada Lovelace", "x": 0.5, "y": 0.4, "w": 0.2, "h": 0.3},
    {"name": "O'Brien, Jr. {x}", "x": 0.2, "y": 0.3, "w": 0.1, "h": 0.15},
]


@pytest.fixture
def processed(
    migrated: Engine, settings: Settings, library: Path, monkeypatch: pytest.MonkeyPatch
) -> list[Item]:
    """The library processed by the worker, then a write queued for every item."""
    settings.trash_dir.mkdir()
    for name in ("PHOTO_DIR", "TRASH_DIR", "DATA_DIR", "MODELS_DIR"):
        monkeypatch.setenv(name, str(getattr(settings, name.lower())))
    assert main(["scan"]) == 0
    assert main(["--once"], clip=FakeClip(), faces=FakeFaces()) == 0
    queue = JobQueue()
    with Session(migrated, expire_on_commit=False) as session, session.begin():
        items = list(session.scalars(sa.select(Item)))
        for item in items:
            fields: dict[Field, list[object]] = {
                Field.TAGS: list(TAGS),
                Field.REVIEWED: ["duplicates"],
                Field.PEOPLE: list(PEOPLE),
            }
            if item.media_type == MediaType.PHOTO:
                fields[Field.REGIONS] = list(REGIONS)
            writeback.queue_write(session, queue, item.id, fields, actor="safety", now=utc_now())
    assert len(items) == 44  # every tier-1 file but the PNG and faces/SOURCES.md
    return items


def _statuses(engine: Engine) -> list[WriteStatus]:
    with Session(engine) as session:
        return list(session.scalars(sa.select(MetadataWrite.status)))


def test_a_dry_run_changes_no_file(
    processed: list[Item], settings: Settings, migrated: Engine, tmp_path: Path
) -> None:
    before = snapshot(tmp_path)

    assert main(["--once"], clip=FakeClip(), faces=FakeFaces()) == 0

    after = snapshot(tmp_path)
    data = settings.data_dir.relative_to(tmp_path)
    assert outside(differences(before, after), data) == set()
    assert _statuses(migrated) == [WriteStatus.DRY_RUN] * len(processed)


def test_writes_keep_every_file_s_pixels_and_mtime(
    processed: list[Item],
    settings: Settings,
    migrated: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EXIF_WRITES_ENABLED", "true")
    before = {
        item.id: (identity.hash_content(settings.photo_dir / item.path, item.media_type), item)
        for item in processed
        if item.content_hash is not None  # not the truncated JPEG, which can't be hashed
    }
    mtimes = {i.id: (settings.photo_dir / i.path).stat().st_mtime_ns for i in processed}

    assert main(["--once"], clip=FakeClip(), faces=FakeFaces()) == 0

    statuses = _statuses(migrated)
    assert statuses.count(WriteStatus.APPLIED) >= len(before)
    for content, item in before.values():
        path = settings.photo_dir / item.path
        assert identity.hash_content(path, item.media_type) == content, item.path
        assert content[0] == item.content_hash
    for item in processed:
        assert (settings.photo_dir / item.path).stat().st_mtime_ns == mtimes[item.id], item.path


def test_labelling_faces_with_writes_off_changes_no_file(
    migrated: Engine,
    settings: Settings,
    library: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.trash_dir.mkdir()
    for name in ("PHOTO_DIR", "TRASH_DIR", "DATA_DIR", "MODELS_DIR"):
        monkeypatch.setenv(name, str(getattr(settings, name.lower())))
    assert main(["scan"]) == 0
    assert main(["--once"], clip=FakeClip(), faces=FakeFaces()) == 0
    before = snapshot(tmp_path)

    # Name every card, and mark one named face "not a face".
    client = TestClient(create_app(settings))
    cards = client.get("/api/faces/clusters", params={"limit": 200}).json()["clusters"]
    assert len(cards) > 10
    for n, card in enumerate(cards):
        response = client.post(f"/api/faces/clusters/{card['id']}/name", json={"name": f"P{n}"})
        assert response.status_code == 200, response.text
    with Session(migrated) as session:
        named = session.scalars(sa.select(Face.id).where(Face.person_id.is_not(None))).first()
    assert client.post("/api/faces/reject", json={"face_ids": [named]}).status_code == 200
    assert main(["--once"], clip=FakeClip(), faces=FakeFaces()) == 0

    after = snapshot(tmp_path)
    data = settings.data_dir.relative_to(tmp_path)
    assert outside(differences(before, after), data) == set()
    statuses = set(_statuses(migrated))
    assert statuses == {WriteStatus.DRY_RUN}
