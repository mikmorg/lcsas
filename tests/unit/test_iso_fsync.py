"""#1098 item 3: the finished ISO is on the disk before its hash is recorded.

session.json was fsynced; the ISO was not.  After a power cut a session
could look ready to burn with an ISO whose bytes never reached the disk,
and only the post-burn read-back caught it, after a disc was wasted.
Now ``_master_volume`` flushes the working ISO and its folder, then
hashes it, records the hash, renames it and flushes the folder again.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn import iso_checks
from lcsas.burn import orchestrator as orch_mod
from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator, unfinished_iso_path
from lcsas.db.connection import get_memory_connection
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from tests.unit.test_session_pipeline import _make_config, _seed_packs


def test_fsync_helpers_flush_real_files(tmp_path, monkeypatch):
    flushed: list[int] = []
    real = os.fsync
    monkeypatch.setattr(iso_checks.os, "fsync",
                        lambda fd: (flushed.append(fd), real(fd))[1])
    f = tmp_path / "a.iso"
    f.write_bytes(b"x")
    iso_checks.fsync_file(f)
    iso_checks.fsync_dir(tmp_path)
    assert len(flushed) == 2


@pytest.fixture
def orch(tmp_path):
    config = _make_config(tmp_path, num_repos=1)
    conn = get_memory_connection()
    create_all(conn)
    for name in config.repositories:
        register_repo(conn, name, name.title(),
                      str(config.repositories[name].mirror_path))
    _seed_packs(conn, config, num_packs=2, pack_size=50)
    xorriso = MagicMock()

    def _create_iso(source_dir, output_iso, volume_label, **kwargs):
        Path(output_iso).write_bytes(b"\x00" * 2048)
        return Path(output_iso)

    xorriso.create_iso.side_effect = _create_iso
    yield BurnOrchestrator(config, conn, xorriso, MagicMock(),
                           prompt=NullOperatorPrompt())
    conn.close()


def test_iso_is_flushed_before_its_hash_is_taken_and_recorded(
    orch, monkeypatch,
):
    steps: list[tuple[str, str]] = []

    def _record(name, real):
        def _wrapped(*args, **kwargs):
            first = args[0] if args else kwargs.get("iso_path", "")
            steps.append((name, str(first)))
            return real(*args, **kwargs)
        return _wrapped

    for name in ("fsync_file", "fsync_dir", "hash_image_and_extents"):
        monkeypatch.setattr(orch_mod, name,
                            _record(name, getattr(orch_mod, name)))
    real_record = orch_mod.update_session_volume_iso
    monkeypatch.setattr(
        orch_mod, "update_session_volume_iso",
        lambda *a, **kw: (steps.append(("record", kw["iso_path"])),
                          real_record(*a, **kw))[1],
    )
    real_replace = os.replace

    def _replace(src, dst, *a, **kw):
        if str(src).endswith(".unfinished"):
            steps.append(("rename", str(src)))
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(orch_mod.os, "replace", _replace)

    [manifest] = orch.stage().manifests
    iso = manifest.iso_path
    work = unfinished_iso_path(iso)
    folder = str(iso.parent)
    mastered = [s for s in steps if s[0] != "record" or s[1] == str(iso)]
    # The record of the volume's row before mastering (an empty hash) is
    # not part of this; from the first flush on, the order is fixed.
    start = mastered.index(("fsync_file", str(work)))
    assert mastered[start:] == [
        ("fsync_file", str(work)),
        ("fsync_dir", folder),
        ("hash_image_and_extents", str(work)),
        ("record", str(iso)),
        ("rename", str(work)),
        ("fsync_dir", folder),
    ]
