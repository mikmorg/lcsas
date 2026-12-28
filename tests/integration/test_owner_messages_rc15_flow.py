"""#1009 (rc15): the owner's commands on a scratch install.

- A repository registered with ``repo add`` and no ``[repos.<name>]``
  table: ``scan``, ``config check`` and ``stage`` each say what is
  missing and the table to add, and ``stage`` refuses it without
  "Unexpected error".
- ``status`` names a disc recorded as lost, and what its location lacks.
- After ``catalog rebuild`` from the discs, the newest burn session is
  COMPLETE, not STAGED.

Real rustic, real xorriso, every owner command through ``main()``.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from lcsas.db.connection import get_connection
from lcsas.db.sessions import list_sessions
from tests.integration.scratch_install import ScratchInstall

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
]


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    got = capsys.readouterr()
    return got.out + got.err


def test_a_repository_with_no_table_is_named_at_every_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inst = ScratchInstall(tmp_path / "x", repos=("alpha",))
    inst.backup("alpha", "f1.bin")
    inst.add_repos()
    # 'music': a real repository, registered, with no table.
    music = inst.root / "repos" / "music"
    key = inst.root / "keys" / "music.key"
    key.write_text("scratch-password-music\n")
    (inst.root / "data" / "music").mkdir()
    (inst.root / "data" / "music" / "x.bin").write_bytes(b"m" * 5000)
    env = {**os.environ, "HOME": str(inst.root / "tmp"),
           "TMPDIR": str(inst.root / "tmp")}
    for argv in (["init"], ["backup", str(inst.root / "data" / "music")]):
        subprocess.run(["rustic", "-r", str(music), "--password-file",
                        str(key), *argv], check=True, capture_output=True,
                       env=env)
    assert inst.lcsas("repo", "add", "music", str(music)) == 0
    out = _out(capsys)
    assert "lcsas.toml has no [repos.<name>] table for 'music'" in out

    assert inst.lcsas("scan") == 0
    out = _out(capsys)
    assert "so repository 'music' was not scanned" in out
    assert "[repos.music]" in out
    assert "Next: stage" not in out

    assert inst.lcsas("config", "check") == 1
    out = _out(capsys)
    assert "Configuration is valid." not in out
    assert ("repository 'music' is registered in the catalog, but lcsas.toml "
            "has no [repos.<name>] table for 'music'") in out

    assert inst.lcsas("stage") == 1
    out = _out(capsys)
    assert "Unexpected error" not in out
    assert "lcsas.toml has no [repos.<name>] table for 'music'" in out
    assert f'mirror_path = "{music}"' in out
    assert "Nothing was staged." in out
    assert inst.sessions() == []


def test_status_names_a_lost_disc(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inst = ScratchInstall(tmp_path / "x", repos=("alpha",),
                          locations=("Home_Shelf", "Offsite"))
    inst.backup("alpha", "f1.bin")
    inst.add_repos()
    assert inst.lcsas("stage") == 0
    (session,) = inst.sessions()
    inst.mark_burned(session)
    inst.mark_burned(session, "Offsite")
    (label,) = inst.labels()
    assert inst.lcsas("disc", "destroy", "--lost", "--yes", label,
                      "Offsite") == 0
    capsys.readouterr()
    assert inst.lcsas("status") == 0
    out = _out(capsys)
    assert (f"WARNING: 1 disc(s) recorded as lost (whereabouts unknown): "
            f"{label} at Offsite.") in out
    assert "run 'lcsas stage --for-location Offsite'" in out


def test_rebuild_completes_the_newest_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inst = ScratchInstall(tmp_path / "x", repos=("alpha",))
    inst.backup("alpha", "f1.bin")
    inst.add_repos()
    assert inst.lcsas("stage") == 0
    inst.mark_burned(inst.sessions()[-1])
    inst.backup("alpha", "f2.bin")
    assert inst.lcsas("stage") == 0
    inst.mark_burned(inst.sessions()[-1])
    rebuilt = inst.root / "rebuilt.db"
    assert inst.lcsas("catalog", "rebuild", "--output", str(rebuilt),
                      *map(str, inst.disc_trees().values())) == 0
    conn = get_connection(rebuilt)
    try:
        statuses = {s.session_id: s.status for s in list_sessions(conn)}
    finally:
        conn.close()
    assert statuses == {sid: "COMPLETE" for sid in inst.sessions()}
