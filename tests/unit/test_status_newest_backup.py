"""``lcsas status`` says when each repository was last backed up.

LCSAS runs no backup, so an owner's backup job that stopped looked like a
month with nothing new.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.models import Snapshot
from lcsas.db.repos import register_repo, set_repo_status
from lcsas.db.snapshots import (
    bulk_upsert_snapshots,
    newest_backups,
    sync_forgotten_snapshots,
)
from tests.unit.test_status_estate_card_reminder import _archive


def _ago(days: float, zone: str = "+00:00") -> str:
    when = datetime.now(UTC) - timedelta(days=days)
    return when.strftime("%Y-%m-%dT%H:%M:%S.123456789") + zone


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    cfg = _archive(tmp_path, repos=("alpha", "beta", "gamma"))
    conn = get_connection(tmp_path / "catalog.db")
    for name in ("alpha", "beta", "gamma"):
        register_repo(conn, f"id-{name}", name, f"/mirror/{name}")
    bulk_upsert_snapshots(conn, [
        Snapshot(snapshot_id=sid, repo_id=f"id-{repo}", hostname="h",
                 timestamp=when, paths="[]", tags="[]", description="")
        for sid, repo, when in (
            ("a" * 64, "alpha", _ago(9.5)), ("b" * 64, "alpha", _ago(1.5)),
            ("c" * 64, "gamma", _ago(0.1)))
    ])
    set_repo_status(conn, "id-gamma", "retired")
    conn.close()
    return cfg


def test_the_text_names_each_active_repository(
    cfg: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()
    assert main(["--config", str(cfg), "status"]) == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines()
             if ln.startswith("Newest backup")]
    assert lines == [f"Newest backup at the last scan: alpha "
                     f"{_ago(1.5)[:10]} (1 day ago), beta none recorded"]


def test_the_json_gives_the_age(
    cfg: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()
    assert main(["--config", str(cfg), "status", "--json"]) == 0
    found = json.loads(capsys.readouterr().out)["newest_backups"]
    assert [(b["repository"], b["age_days"]) for b in found] == [
        ("alpha", 1), ("beta", None)]
    assert found[0]["taken_at"].startswith(_ago(1.5)[:10])
    assert found[1]["taken_at"] is None


def test_a_forgotten_snapshot_is_not_the_newest(cfg: Path, tmp_path: Path) -> None:
    conn = get_connection(tmp_path / "catalog.db")
    sync_forgotten_snapshots(conn, "id-alpha", {"a" * 64})
    assert newest_backups(conn)[0].age_days() == 9
    conn.close()
