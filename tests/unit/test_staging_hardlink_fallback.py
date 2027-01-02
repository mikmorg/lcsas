"""#1091: hardlink staging across bind mounts, protected_hardlinks, and
an error that says what to do.

- link(2) returns EXDEV across two mounts of one file system (bind
  mounts, Docker volumes) although both report the same ``st_dev``.
  The space check compared ``st_dev`` and left every pack byte out of
  the budget.  It now test-links one real pack of each mirror into the
  staging area.
- With ``fs.protected_hardlinks=1`` linking a pack owned by another user
  fails with EPERM; that, and EMLINK (too many links), now copy the
  pack instead of failing.
- A pack that cannot be linked or copied (no space, no permission) was
  reported as "N pack(s) not found in mirror".  It is now its own
  error, naming the cause and what to do.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.models import Pack
from lcsas.exceptions import StagingError
from lcsas.staging.builder import (
    MissingPacksError,
    PackStagingFailedError,
    StagingBuilder,
)
from lcsas.utils.fs import hardlink_or_copy
from tests.unit.test_stage_cli_checks import _fake_create_iso, _setup
from tests.unit.unverified_stage import STAGE

_real_link = os.link


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EPERM, errno.EMLINK])
def test_link_refusals_fall_back_to_a_copy(tmp_path: Path, code: int) -> None:
    src = tmp_path / "src"
    src.write_bytes(b"pack")
    dst = tmp_path / "out" / "dst"
    with patch("lcsas.utils.fs.os.link",
               side_effect=OSError(code, os.strerror(code))):
        assert hardlink_or_copy(src, dst) == code
    assert dst.read_bytes() == b"pack"
    assert dst.stat().st_ino != src.stat().st_ino


def test_a_link_is_no_copy(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.write_bytes(b"pack")
    assert hardlink_or_copy(src, tmp_path / "dst") is None


@pytest.mark.parametrize(("code", "why"), [
    (errno.EXDEV, "not on one file system"),
    (errno.EPERM, "belong to another user"),
    (errno.EMLINK, "the link was refused"),
])
def test_a_copy_is_said_once_for_a_stage(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, code: int, why: str,
) -> None:
    """A mirror the backup job writes as root was copied in full, volume
    after volume, without a word."""
    pack, data = _one_pack(tmp_path)
    said: set[int] = set()
    with caplog.at_level(logging.WARNING, logger="lcsas"), \
         patch("lcsas.utils.fs.os.link",
               side_effect=OSError(code, os.strerror(code))):
        for volume in ("one", "two"):
            builder = StagingBuilder(tmp_path / volume, copies_said=said)
            builder.initialize()
            assert builder.stage_packs([pack], data) == 1
    lines = [r.getMessage() for r in caplog.records
             if "Packs are copied from the mirror" in r.getMessage()]
    assert len(lines) == 1 and why in lines[0]


def test_linked_packs_say_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    pack, data = _one_pack(tmp_path)
    builder = StagingBuilder(tmp_path / "staging")
    builder.initialize()
    with caplog.at_level(logging.WARNING, logger="lcsas"):
        builder.stage_packs([pack], data)
    assert caplog.text == ""


# ---------------------------------------------------------------------
# The space check test-links a real pack (#965 counted on st_dev)
# ---------------------------------------------------------------------

def _orch(tmp_path: Path):
    from lcsas.burn.orchestrator import BurnOrchestrator
    from lcsas.config.settings import load_config
    from lcsas.db.connection import get_connection
    from lcsas.db.queries import get_unarchived_packs

    cfg, db = _setup(tmp_path)
    config = load_config(cfg)
    conn = get_connection(db)
    orch = BurnOrchestrator(config, conn, None, None)  # type: ignore[arg-type]
    plans = [(get_unarchived_packs(conn), 128)]
    return orch, plans


def test_same_file_system_links_and_counts_no_pack_bytes(tmp_path) -> None:
    orch, plans = _orch(tmp_path)
    assert orch._packs_copied(plans) is False
    # The test link is gone; nothing new in the staging area.
    assert list((tmp_path / "staging").iterdir()) == []


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EPERM, errno.EMLINK])
def test_a_refused_test_link_counts_the_packs(tmp_path, code) -> None:
    """A bind mount (EXDEV with one st_dev), protected_hardlinks
    (EPERM): staging will copy, so the packs need their full size."""
    orch, plans = _orch(tmp_path)
    with patch("lcsas.burn.orchestrator.os.link",
               side_effect=OSError(code, os.strerror(code))):
        assert orch._packs_copied(plans) is True
    assert list((tmp_path / "staging").iterdir()) == []


def test_a_plan_with_no_pack_file_counts_the_packs(tmp_path) -> None:
    orch, plans = _orch(tmp_path)
    for p in (tmp_path / "mirror" / "fam" / "data").rglob("*"):
        if p.is_file():
            p.unlink()
    assert orch._packs_copied(plans) is True


def test_dry_run_does_not_create_the_staging_area(tmp_path) -> None:
    """The check runs in a dry run too: with no staging folder yet it
    test-links in the nearest folder above, and leaves nothing."""
    orch, plans = _orch(tmp_path)
    (tmp_path / "staging").rmdir()
    before = sorted(p.name for p in tmp_path.iterdir())
    assert orch._packs_copied(plans) is False
    assert sorted(p.name for p in tmp_path.iterdir()) == before


# ---------------------------------------------------------------------
# A pack that cannot be linked or copied is not "not found"
# ---------------------------------------------------------------------

def _one_pack(tmp_path: Path) -> tuple[Pack, Path]:
    content = b"q" * 64
    sha = hashlib.sha256(content).hexdigest()
    data = tmp_path / "mirror" / "data"
    (data / sha[:2]).mkdir(parents=True)
    (data / sha[:2] / sha).write_bytes(content)
    return (Pack(pack_id=1, sha256=sha, size_bytes=64, repo_id="r",
                 is_pruned=False, created_at="2026-01-01"), data)


def test_no_space_is_reported_with_what_to_do(tmp_path) -> None:
    pack, data = _one_pack(tmp_path)
    builder = StagingBuilder(tmp_path / "staging")
    builder.initialize()
    with patch("lcsas.utils.fs.os.link",
               side_effect=OSError(errno.EXDEV, "Invalid cross-device link")), \
         patch("lcsas.utils.fs.shutil.copy2",
               side_effect=OSError(errno.ENOSPC, "No space left on device")), \
         pytest.raises(PackStagingFailedError) as exc_info:
        builder.stage_packs([pack], data)
    err = exc_info.value
    assert isinstance(err, MissingPacksError)  # old handlers still catch it
    assert isinstance(err, StagingError)
    msg = str(err)
    assert "not found in mirror" not in msg
    assert "1 pack(s) could not be put into the staging area" in msg
    assert "No space left on device" in msg
    assert "on one file system" in msg
    assert "--max-volumes" in msg


def test_permission_is_reported_with_what_to_do(tmp_path) -> None:
    pack, data = _one_pack(tmp_path)
    builder = StagingBuilder(tmp_path / "staging")
    builder.initialize()
    with patch("lcsas.utils.fs.os.link",
               side_effect=OSError(errno.EPERM, "Operation not permitted")), \
         patch("lcsas.utils.fs.shutil.copy2",
               side_effect=OSError(errno.EACCES, "Permission denied")), \
         pytest.raises(PackStagingFailedError) as exc_info:
        builder.stage_packs([pack], data)
    msg = str(exc_info.value)
    assert "Permission denied" in msg
    assert "read the mirror's pack files and write the staging area" in msg


def test_the_cli_reports_it_as_a_refusal(tmp_path, caplog) -> None:
    cfg, _db = _setup(tmp_path)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="lcsas"), \
         patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
               _fake_create_iso), \
         patch("lcsas.utils.fs.os.link",
               side_effect=OSError(errno.EXDEV, "Invalid cross-device link")), \
         patch("lcsas.utils.fs.shutil.copy2",
               side_effect=OSError(errno.ENOSPC, "No space left on device")):
        rc = main(["--config", str(cfg), *STAGE])
    assert rc == 1
    assert "could not be put into the staging area" in caplog.text
    assert "Unexpected error" not in caplog.text
    assert "not found in mirror" not in caplog.text
