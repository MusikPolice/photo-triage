"""Dry run is inert (dev-environment §7), for the quality review's Keep: with
`EXIF_WRITES_ENABLED` off, keeping a flagged item queues its reviewed marker, which
the worker logs as a dry run, and no file outside `DATA_DIR` changes (#174)."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.testclient import TestClient
from test_no_escape import differences, outside, snapshot

from photo_triage.api.app import create_app
from photo_triage.db.models import MetadataWrite, WriteStatus
from photo_triage.ml import FakeClip
from photo_triage.ml.faces import FakeFaces
from photo_triage.settings import Settings
from photo_triage.worker.__main__ import main


def test_a_keep_with_writes_off_changes_no_file(
    migrated: Engine,
    settings: Settings,
    library: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    settings.trash_dir.mkdir()
    for name in ("PHOTO_DIR", "TRASH_DIR", "DATA_DIR", "MODELS_DIR"):
        monkeypatch.setenv(name, str(getattr(settings, name.lower())))
    clip = FakeClip()
    assert main(["scan"]) == 0
    assert main(["--once"], clip=clip, faces=FakeFaces()) == 0
    before = snapshot(tmp_path)

    with TestClient(create_app(settings)) as client:
        reviewer = {"reviewer": "reviewer-safety"}
        found = client.post("/api/quality/next", json=reviewer).json()
        assert found["item"] is not None, "the poor fixtures should be flagged"
        response = client.post(
            f"/api/quality/{found['item']['id']}/decide", json={**reviewer, "action": "keep"}
        )
        assert response.status_code == 200, response.text
    assert main(["--once"], clip=clip, faces=FakeFaces()) == 0

    with Session(migrated) as session:
        statuses = list(session.scalars(sa.select(MetadataWrite.status)))
    assert statuses == [WriteStatus.DRY_RUN]
    data = settings.data_dir.relative_to(tmp_path)
    assert outside(differences(before, snapshot(tmp_path)), data) == set()
