"""Owner 2026-12-01 (#1032): two commands with no way back ask first.

* ``lcsas copy destroy --lost`` shows what it records and asks for
  "yes"; a disc recorded as lost cannot be recorded as found later.
  Without a terminal it refuses unless ``--yes`` is given.
* ``lcsas repo remove --force`` gains ``--yes``: ``--force --yes`` deletes
  without asking (for scripts); without a terminal and without ``--yes``
  it refuses, as before, and names ``--yes``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from tests.unit.test_lost_volumes import _cli_catalog


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    got = capsys.readouterr()
    return got.out + got.err


def _disc_status(db: Path, label: str, location: str) -> str:
    conn = get_connection(str(db))
    try:
        return str(conn.execute(
            "SELECT vc.status FROM volume_copies vc JOIN volumes v "
            "USING (volume_id) WHERE v.label = ? AND vc.location = ?",
            (label, location),
        ).fetchone()[0])
    finally:
        conn.close()


def _no_terminal(_prompt: str = "") -> str:
    raise EOFError


def _never_asked(_prompt: str = "") -> str:
    raise AssertionError("--yes must not ask")


# -- copy destroy --lost ----------------------------------------------------

def _lost(db: Path, *extra: str) -> int:
    return main(["--catalog", str(db), "copy", "destroy", "--lost",
                 "LOST_ME", "Home_Shelf", *extra])


def test_lost_on_a_terminal_yes_records_it(tmp_path, capsys, monkeypatch):
    db = tmp_path / "c.db"
    _cli_catalog(db)
    asked: list[str] = []
    monkeypatch.setattr("builtins.input",
                        lambda p="": asked.append(p) or "yes")
    assert _lost(db) == 0
    out = _out(capsys)
    assert asked == ["Type 'yes' to record it as lost, or anything else to "
                     "cancel: "]
    assert ("This records the disc of LOST_ME at Home_Shelf as lost (disc "
            "status DESTROYED).") in out
    assert "It is the last disc of LOST_ME in service" in out
    assert ("There is no way back: a disc recorded as lost cannot be "
            "recorded as found later, even if it turns up.") in out
    assert "Recorded the disc of LOST_ME at Home_Shelf as lost" in out
    assert _disc_status(db, "LOST_ME", "Home_Shelf") == "DESTROYED"


def test_lost_on_a_terminal_no_records_nothing(tmp_path, capsys, monkeypatch):
    db = tmp_path / "c.db"
    _cli_catalog(db, discs=("Home_Shelf", "Offsite_Safe"))
    monkeypatch.setattr("builtins.input", lambda p="": "no")
    assert _lost(db) == 0
    out = _out(capsys)
    assert "Canceled: nothing was recorded." in out
    assert "It is the last disc" not in out      # Offsite_Safe still has one
    assert "Recorded the disc" not in out
    assert _disc_status(db, "LOST_ME", "Home_Shelf") == "ACTIVE"


def test_lost_without_a_terminal_needs_yes(tmp_path, capsys, monkeypatch):
    db = tmp_path / "c.db"
    _cli_catalog(db)
    monkeypatch.setattr("builtins.input", _no_terminal)
    assert _lost(db) == 1
    out = _out(capsys)
    assert "Nothing was recorded." in out and "add --yes" in out
    assert "Unexpected error" not in out
    assert _disc_status(db, "LOST_ME", "Home_Shelf") == "ACTIVE"

    monkeypatch.setattr("builtins.input", _never_asked)
    assert _lost(db, "--yes") == 0
    assert "Recorded the disc of LOST_ME at Home_Shelf as lost" in _out(capsys)
    assert _disc_status(db, "LOST_ME", "Home_Shelf") == "DESTROYED"


def test_no_disc_there_is_said_before_anything_is_asked(
    tmp_path, capsys, monkeypatch,
):
    db = tmp_path / "c.db"
    _cli_catalog(db)
    monkeypatch.setattr("builtins.input", _never_asked)
    assert main(["--catalog", str(db), "copy", "destroy", "--lost",
                 "LOST_ME", "Offsite_Safe"]) == 1
    assert "No disc of" in _out(capsys)


def test_plain_destroy_and_deprecate_do_not_ask(tmp_path, capsys, monkeypatch):
    """While another disc of the volume stays in service.  The last disc
    in service asks first (#1096), so that one passes --yes."""
    db = tmp_path / "c.db"
    _cli_catalog(db, discs=("Home_Shelf", "Offsite_Safe"))
    monkeypatch.setattr("builtins.input", _never_asked)
    assert main(["--catalog", str(db), "copy", "deprecate", "LOST_ME",
                 "Offsite_Safe"]) == 0
    assert main(["--catalog", str(db), "copy", "destroy", "--yes", "LOST_ME",
                 "Home_Shelf"]) == 0


# -- repo remove --force --yes ----------------------------------------------

def _staged_repo(tmp_path: Path) -> Path:
    """A repository with one pack on a staged (never burned) volume."""
    from lcsas.db.packs import register_pack
    from lcsas.db.repos import list_repos
    from lcsas.db.volume_packs import bulk_link_packs
    from lcsas.db.volumes import create_volume

    db = tmp_path / "c.db"
    assert main(["init", "--catalog-path", str(db)]) == 0
    assert main(["--catalog", str(db), "repo", "add", "--force", "family",
                 str(tmp_path / "mirror")]) == 0
    conn = get_connection(str(db))
    try:
        repo_id = list_repos(conn)[0].repo_id
        vol = create_volume(conn, label="STAGED_0001", uuid="u-1",
                            media_type="TEST_TINY", capacity_bytes=2_097_152,
                            status="STAGING")
        pack = register_pack(conn, sha256="ab" * 32, size_bytes=10,
                             repo_id=repo_id)
        bulk_link_packs(conn, vol.volume_id, [pack.pack_id])
    finally:
        conn.close()
    return db


def _repos(db: Path) -> list[str]:
    conn = get_connection(str(db))
    try:
        return [str(r[0]) for r in conn.execute("SELECT name FROM repositories")]
    finally:
        conn.close()


def _remove(db: Path, *extra: str) -> int:
    return main(["--catalog", str(db), "repo", "remove", "family", "--force",
                 *extra])


def test_remove_on_a_terminal_yes_and_no(tmp_path, capsys, monkeypatch):
    db = _staged_repo(tmp_path)
    monkeypatch.setattr("builtins.input", lambda p="": "no")
    assert _remove(db) == 0
    assert "Removal canceled." in _out(capsys)
    assert _repos(db) == ["family"]

    monkeypatch.setattr("builtins.input", lambda p="": "yes")
    assert _remove(db) == 0
    assert "Deleted repository 'family'" in _out(capsys)
    assert _repos(db) == []


def test_remove_without_a_terminal_names_yes(tmp_path, capsys, monkeypatch):
    db = _staged_repo(tmp_path)
    monkeypatch.setattr("builtins.input", _no_terminal)
    assert _remove(db) == 1
    out = _out(capsys)
    assert "No terminal available for confirmation" in out
    assert "add --yes to confirm without one" in out
    assert "Nothing was deleted." in out
    assert _repos(db) == ["family"]

    monkeypatch.setattr("builtins.input", _never_asked)
    assert _remove(db, "--yes") == 0
    out = _out(capsys)
    assert "This deletes from the catalog: repository 'family'" in out
    assert "Deleted repository 'family'" in out
    assert _repos(db) == []


def test_yes_without_force_still_needs_force(tmp_path, capsys, monkeypatch):
    db = _staged_repo(tmp_path)
    monkeypatch.setattr("builtins.input", _never_asked)
    assert main(["--catalog", str(db), "repo", "remove", "family",
                 "--yes"]) == 1
    assert "Use --force" in _out(capsys)
    assert _repos(db) == ["family"]
