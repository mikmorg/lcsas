"""#1217: a backup that lands in a retired repository.

No stage takes its packs (#1020), so the packs are on no disc for good.
``status`` said "Nothing waits to be staged or burned" and ``scan`` said
nothing.  Both now say how many packs of which retired repository are on
no disc, and how to burn them.  ``status`` reads that from the catalog: a
retired mirror may sit on a mount that hangs (#427).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.packs import list_packs
from lcsas.db.queries import retired_packs_on_no_disc
from lcsas.db.repos import set_repo_status
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume
from tests.unit.test_collections import _setup
from tests.unit.unverified_stage import with_password_files

_SAID = (
    "WARNING: 1 pack(s) of the retired repository 'work' are on no disc in "
    "service, and no stage takes them: a stage never burns a retired "
    "repository. If its mirror is still there, you can burn them: put its "
    "[repos.<name>] table back in lcsas.toml if you took it out, run 'lcsas "
    "repo activate work', stage and burn, then run 'lcsas repo retire work' "
    "again."
)


def _archive(tmp_path: Path, burned: tuple[str, ...] = ("fam",),
             status: str = "VERIFIED") -> tuple[Path, Path]:
    """'work' is retired; the packs of *burned* are on one volume."""
    cfg, db = _setup(tmp_path, locations=("Home_Shelf",))
    conn = get_connection(db)
    vol = create_volume(conn, "T_1", "u1", "TEST_TINY", 2_097_152,
                        "Home_Shelf", status)
    bulk_link_packs(conn, vol.volume_id, [
        p.pack_id for p in list_packs(conn) if p.repo_id in burned])
    if status == "VERIFIED":
        add_volume_copy(conn, vol.volume_id, "Home_Shelf",
                        burn_date="2026-12-01T10:00:00.000+00:00")
    set_repo_status(conn, "work", "retired")
    conn.commit()
    conn.close()
    return cfg, db


def _run(cfg: Path, capsys: pytest.CaptureFixture[str],
         *argv: str) -> tuple[str, str]:
    """What it said on stdout and on stderr."""
    capsys.readouterr()
    assert main(["--config", str(cfg), *argv]) == 0
    got = capsys.readouterr()
    return got.out, got.err


def test_status_warns_and_does_not_say_nothing_waits(
        tmp_path, capsys) -> None:
    cfg, _db = _archive(tmp_path)
    out, err = _run(cfg, capsys, "status")
    assert _SAID in err
    assert "Nothing waits to be staged or burned" not in out
    assert "stage them with" not in out + err  # no stage takes them
    doc = json.loads(_run(cfg, capsys, "status", "--json")[0])
    assert doc["packs_to_stage"] == 0
    assert doc["retired_packs_on_no_disc"] == [
        {"repository": "work", "packs": 1, "bytes": 64}]


def test_a_retired_set_that_is_on_discs_says_nothing(
        tmp_path, capsys) -> None:
    cfg, _db = _archive(tmp_path, burned=("fam", "work"))
    out, err = _run(cfg, capsys, "status")
    assert "of the retired repository" not in err
    assert "Nothing waits to be staged or burned" in out


@pytest.mark.parametrize(("status", "found"), [
    ("STAGING", 0), ("BURNED", 0), ("DEPRECATED", 1)])
def test_which_volumes_hold_a_pack(tmp_path, status, found) -> None:
    """One staged to be burned, or in service, does; one out of service
    does not.  Neither does a pruned pack count."""
    _cfg, db = _archive(tmp_path, burned=("fam", "work"), status=status)
    conn = get_connection(db)
    try:
        assert len(retired_packs_on_no_disc(conn)) == found
        conn.execute("UPDATE packs SET is_pruned = 1")
        assert retired_packs_on_no_disc(conn) == []
    finally:
        conn.close()


def test_status_never_looks_at_the_retired_mirror(
        tmp_path, capsys, monkeypatch) -> None:
    """Its table is gone from the config, as 'repo retire' says, and its
    mirror hangs: no stat(), no resolve()."""
    import os

    cfg, _db = _archive(tmp_path)
    text = cfg.read_text()
    cfg.write_text(text[:text.index("[repos.work]")])
    mirror = str(tmp_path / "mirror" / "work")
    real = os.stat

    def stat(path, *args, **kwargs):
        assert not str(path).startswith(mirror), "looked at a retired mirror"
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    assert _SAID in _run(cfg, capsys, "status")[1]


def test_scan_says_it_too(tmp_path, capsys) -> None:
    cfg, _db = _archive(tmp_path)
    with_password_files(cfg, tmp_path)
    assert _SAID in _run(cfg, capsys, "scan", "--no-snapshots")[1]
    # A scan of another repository does not speak of this one.
    assert "of the retired repository" not in _run(
        cfg, capsys, "scan", "--no-snapshots", "--repo", "fam")[1]
