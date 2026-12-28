"""#1092: cleaning staging never changes a mirror pack through a hardlink.

Staged packs are hardlinks to the mirror's files (one inode).
``safe_remove_tree`` made every staged file writable before removing the
tree (chmod u+rw), so cleaning a session turned the mirror's read-only
packs writable (0o444 -> 0o644).  Removing a file needs write permission
on its folder, not on the file, so a file with other links is now left
alone.  Reached from ``stage --clean``, ``session abort`` and a failed
stage.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from unittest.mock import patch

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.utils.fs import safe_remove_tree
from tests.unit.test_stage_cli_checks import _fake_create_iso, _setup
from tests.unit.unverified_stage import STAGE


def _mirror_packs(tmp_path: Path) -> list[Path]:
    data = tmp_path / "mirror" / "fam" / "data"
    return sorted(p for p in data.rglob("*") if p.is_file())


def _facts(p: Path) -> tuple[int, int, bytes]:
    st = p.stat()
    return stat.S_IMODE(st.st_mode), st.st_ino, p.read_bytes()


def test_safe_remove_tree_leaves_a_hardlinked_mirror_file_alone(
    tmp_path: Path,
) -> None:
    mirror_pack = tmp_path / "mirror" / "data" / "ab" / ("ab" * 32)
    mirror_pack.parent.mkdir(parents=True)
    mirror_pack.write_bytes(b"pack bytes")
    mirror_pack.chmod(0o444)
    before = _facts(mirror_pack)

    staged = tmp_path / "staging" / "vol" / "data" / "ab" / ("ab" * 32)
    staged.parent.mkdir(parents=True)
    os.link(mirror_pack, staged)
    (staged.parent / "own.txt").write_text("x")
    (staged.parent / "own.txt").chmod(0o444)
    staged.parent.chmod(0o555)  # a read-only folder still goes

    safe_remove_tree(tmp_path / "staging")

    assert not (tmp_path / "staging").exists()
    assert _facts(mirror_pack) == before
    assert before[0] == 0o444


def test_session_abort_keeps_the_mirror_packs_read_only(
    tmp_path: Path, caplog,
) -> None:
    cfg, _db = _setup(tmp_path)
    packs = _mirror_packs(tmp_path)
    assert len(packs) == 2
    for p in packs:
        p.chmod(0o444)
    before = [_facts(p) for p in packs]

    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
               _fake_create_iso):
        assert main(["--config", str(cfg), *STAGE]) == 0, caplog.text
    # The staged packs are the mirror's inodes (same file system).
    staged = [p for p in (tmp_path / "staging").rglob("*")
              if p.is_file() and p.name in {q.name for q in packs}]
    assert staged and all(p.stat().st_nlink > 1 for p in staged)

    # #1208: 'session abort', not 'stage --clean --force', deletes a
    # session that was never burned.
    conn = get_connection(tmp_path / "catalog.db")
    try:
        (sid,) = [str(r[0]) for r in conn.execute(
            "SELECT session_id FROM burn_sessions")]
    finally:
        conn.close()
    assert main(["--config", str(cfg), "session", "abort", "--yes",
                 sid]) == 0, caplog.text
    assert list((tmp_path / "staging").iterdir()) == []
    assert [_facts(p) for p in packs] == before
    for p, (_mode, _ino, data) in zip(packs, before, strict=True):
        assert hashlib.sha256(data).hexdigest() == p.name
