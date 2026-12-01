"""Tests for the 'lcsas restore plan' and 'lcsas restore exec' CLI commands."""

from __future__ import annotations

import argparse
import hashlib
import shutil
import signal
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.cli.main import build_parser, cmd_restore_exec, cmd_restore_plan
from lcsas.db.connection import get_memory_connection
from lcsas.db.locations import ensure_location
from lcsas.db.models import Pack
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume
from lcsas.restore.executor import IngestionResult, RestoreError, RestoreExecutor
from lcsas.rustic.types import RestorePlan
from lcsas.rustic.wrapper import SubprocessRusticRunner
from lcsas.utils.labels import generate_uuid

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _packs(plan: RestorePlan):  # type: ignore[no-untyped-def]
    """``packs_for_snapshot`` (#948) answering *plan*.

    The walk itself is tested against real rustic repositories in
    ``tests/integration/test_owner_restore_commands.py``; these tests are
    about what the commands do with the packs.
    """
    return patch(
        "lcsas.packs.snapshot_coverage.packs_for_snapshot", return_value=plan,
    )



def _setup_db_with_packs(
    conn: sqlite3.Connection,
    repo_name: str,
    pack_hashes: list[str],
    volume_label: str = "VOL_001",
    pack_size: int = 1024,
) -> list[Pack]:
    """Register packs in the DB and assign them to a volume."""
    register_repo(conn, repo_name, repo_name, f"/mnt/mirror/{repo_name}", "")
    packs = []
    for sha in pack_hashes:
        p = register_pack(conn, sha, pack_size, repo_name)
        packs.append(p)

    vol = create_volume(
        conn, volume_label, generate_uuid(), "TEST_TINY",
        1_000_000, "Home_Shelf", "VERIFIED",
    )
    bulk_link_packs(conn, vol.volume_id, [p.pack_id for p in packs])
    return packs


def _setup_db_multi_copy(
    conn: sqlite3.Connection,
    repo_name: str,
    layout: dict[str, list[str]],
    pack_size: int = 1024,
) -> None:
    """Register packs, linking each to every volume in *layout* that lists it.

    ``layout`` maps ``{volume_label: [sha256, ...]}``.  A pack appearing in
    two volumes gets one volume as primary and the other as an alternate in
    the V2 pick list.
    """
    register_repo(conn, repo_name, repo_name, f"/mnt/mirror/{repo_name}", "")
    pack_ids: dict[str, int] = {}
    for hashes in layout.values():
        for sha in hashes:
            if sha not in pack_ids:
                pack_ids[sha] = register_pack(conn, sha, pack_size, repo_name).pack_id
    for label, hashes in layout.items():
        vol = create_volume(
            conn, label, generate_uuid(), "TEST_TINY",
            1_000_000, "Home_Shelf", "VERIFIED",
        )
        bulk_link_packs(conn, vol.volume_id, [pack_ids[s] for s in hashes])


def _make_args(**kwargs):
    """Build a namespace mimicking parsed CLI args."""
    defaults = {
        "config": Path("config.toml"),  # non-None; load_config is mocked in tests
        "db": None,
        "command": "restore",
        "repo": "family",
        "snapshot_id": "abc123",
        "skip_verify": True,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


# ---------------------------------------------------------------------------
# Parser tests
# ---------------------------------------------------------------------------


class TestRestoreParser:
    def test_restore_plan_parser(self):
        parser = build_parser()
        args = parser.parse_args(["restore", "plan", "snap123", "--repo", "family"])
        assert args.command == "restore"
        assert args.restore_command == "plan"
        assert args.snapshot_id == "snap123"
        assert args.repo == "family"

    def test_restore_exec_parser(self):
        parser = build_parser()
        args = parser.parse_args([
            "restore", "exec", "snap123", "/tmp/out",
            "--repo", "family",
            "--password-file", "/root/keys/family.key",
        ])
        assert args.command == "restore"
        assert args.restore_command == "exec"
        assert args.snapshot_id == "snap123"
        assert args.restore_folder == Path("/tmp/out")
        assert args.repo == "family"
        assert args.password_file == Path("/root/keys/family.key")

    def test_restore_exec_with_volume_dir(self):
        parser = build_parser()
        args = parser.parse_args([
            "restore", "exec", "snap123", "/tmp/out",
            "--repo", "family",
            "--password-file", "/root/keys/family.key",
            "--volume-dir", "/media/discs",
        ])
        assert args.volume_dir == Path("/media/discs")

    def test_restore_exec_with_cache_dir(self):
        parser = build_parser()
        args = parser.parse_args([
            "restore", "exec", "snap123", "/tmp/out",
            "--repo", "family",
            "--password-file", "/root/keys/family.key",
            "--cache-dir", "/tmp/cache",
        ])
        assert args.cache_dir == Path("/tmp/cache")


# ---------------------------------------------------------------------------
# cmd_restore_plan tests
# ---------------------------------------------------------------------------


class TestCmdRestorePlan:
    def test_plan_displays_pick_list(self, tmp_path, caplog):
        """restore plan logs volumes and pack counts."""
        import logging
        conn = get_memory_connection()
        create_all(conn)
        hashes = ["aa" * 32, "bb" * 32, "cc" * 32]
        _setup_db_with_packs(conn, "family", hashes, "ARCHIVE_001")

        mock_plan = RestorePlan(
            snapshot_id="snap1",
            required_pack_hashes=hashes,
            total_size_bytes=3072,
            file_count=10,
        )

        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.repositories = {
            "family": MagicMock(
                mirror_path=Path("/mnt/mirror/family"),
                password_file=Path("/root/keys/family.key"),
            ),
        }

        mock_runner = MagicMock(spec=SubprocessRusticRunner)

        args = _make_args(restore_command="plan", snapshot_id="snap1")

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.db.schema.create_all"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner", return_value=mock_runner),
            _packs(mock_plan),
            caplog.at_level(logging.INFO),
        ):
            result = cmd_restore_plan(args)

        assert result == 0
        all_msgs = " ".join(r.message for r in caplog.records)
        assert "ARCHIVE_001" in all_msgs
        assert "3 packs" in all_msgs
        assert "family" in all_msgs

    def test_plan_output_shows_alternates(self, tmp_path, caplog):
        """RST-07: `restore plan` shows an 'also on:' column for multi-copy
        packs and omits it when packs have only a single source.
        """
        import logging

        # --- Multi-copy: pack on VOL_A + VOL_B → 'also on:' VOL_B ---------
        conn = get_memory_connection()
        create_all(conn)
        dup = "aa" * 32
        _setup_db_multi_copy(conn, "family", {"VOL_A": [dup], "VOL_B": [dup]})

        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.repositories = {
            "family": MagicMock(
                mirror_path=Path("/mnt/mirror/family"),
                password_file=Path("/root/keys/family.key"),
            ),
        }
        mock_runner = MagicMock(spec=SubprocessRusticRunner)
        mock_plan = RestorePlan(
            snapshot_id="snap1", required_pack_hashes=[dup],
        )
        args = _make_args(restore_command="plan", snapshot_id="snap1")
        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.db.schema.create_all"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner",
                  return_value=mock_runner),
            _packs(mock_plan),
            caplog.at_level(logging.INFO),
        ):
            result = cmd_restore_plan(args)
        assert result == 0
        msgs = " ".join(r.message for r in caplog.records)
        assert "also on:" in msgs
        assert "VOL_B" in msgs

        caplog.clear()

        # --- Single-copy: no alternates → no 'also on:' ------------------
        conn2 = get_memory_connection()
        create_all(conn2)
        solo = "bb" * 32
        _setup_db_with_packs(conn2, "family", [solo], "VOL_SOLO")
        mock_plan = RestorePlan(
            snapshot_id="snap2", required_pack_hashes=[solo],
        )
        args2 = _make_args(restore_command="plan", snapshot_id="snap2")
        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn2),
            patch("lcsas.db.schema.create_all"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner",
                  return_value=mock_runner),
            _packs(mock_plan),
            caplog.at_level(logging.INFO),
        ):
            result2 = cmd_restore_plan(args2)
        assert result2 == 0
        msgs2 = " ".join(r.message for r in caplog.records)
        assert "VOL_SOLO" in msgs2
        assert "also on:" not in msgs2

    def test_plan_unknown_repo(self, caplog):
        """restore plan with unknown repo logs error."""
        import logging
        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.repositories = {"family": MagicMock()}

        conn = get_memory_connection()
        create_all(conn)

        args = _make_args(restore_command="plan", repo="nonexistent")

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.db.schema.create_all"),
            caplog.at_level(logging.ERROR),
        ):
            result = cmd_restore_plan(args)

        assert result == 1
        all_msgs = " ".join(r.message for r in caplog.records)
        assert "nonexistent" in all_msgs
        # #1009: the pack is not in the (empty) mirror either.
        assert "on no disc in service and not in the mirror" in all_msgs

    def test_plan_shows_missing_packs(self, caplog):
        """restore plan errors and returns 1 when packs are not found in any volume."""
        import logging
        conn = get_memory_connection()
        create_all(conn)
        # Register only 1 pack but require 2
        register_repo(conn, "family", "family", "/mnt/mirror/family", "")
        p = register_pack(conn, "aa" * 32, 1024, "family")
        vol = create_volume(
            conn, "VOL_001", generate_uuid(), "TEST_TINY",
            1_000_000, "Home_Shelf", "VERIFIED",
        )
        bulk_link_packs(conn, vol.volume_id, [p.pack_id])

        mock_plan = RestorePlan(
            snapshot_id="snap1",
            required_pack_hashes=["aa" * 32, "ff" * 32],  # ff not in DB
        )

        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.repositories = {
            "family": MagicMock(
                mirror_path=Path("/mnt/mirror/family"),
                password_file=Path("/root/keys/family.key"),
            ),
        }

        mock_runner = MagicMock(spec=SubprocessRusticRunner)

        args = _make_args(restore_command="plan", snapshot_id="snap1")

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.db.schema.create_all"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner", return_value=mock_runner),
            _packs(mock_plan),
            caplog.at_level(logging.ERROR),
        ):
            result = cmd_restore_plan(args)

        # Missing packs must block restore — return 1, not 0
        assert result == 1
        all_msgs = " ".join(r.message for r in caplog.records)
        assert "not found" in all_msgs
        assert any(r.levelno >= logging.ERROR for r in caplog.records)

    def test_plan_no_packs_needed(self, caplog):
        """restore plan with no required packs logs summary."""
        import logging
        conn = get_memory_connection()
        create_all(conn)
        register_repo(conn, "family", "family", "/mnt/mirror/family", "")

        mock_plan = RestorePlan(
            snapshot_id="snap1",
            required_pack_hashes=[],
        )

        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.repositories = {
            "family": MagicMock(
                mirror_path=Path("/mnt/mirror/family"),
                password_file=Path("/root/keys/family.key"),
            ),
        }

        mock_runner = MagicMock(spec=SubprocessRusticRunner)

        args = _make_args(restore_command="plan", snapshot_id="snap1")

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.db.schema.create_all"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner", return_value=mock_runner),
            _packs(mock_plan),
            caplog.at_level(logging.INFO),
        ):
            result = cmd_restore_plan(args)

        assert result == 0
        all_msgs = " ".join(r.message for r in caplog.records)
        assert "Required packs: 0" in all_msgs


# ---------------------------------------------------------------------------
# cmd_restore_exec tests
# ---------------------------------------------------------------------------


class TestCmdRestoreExec:
    def test_exec_unknown_repo(self, caplog):
        """restore exec with unknown repo logs error."""
        import logging
        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.repositories = {}

        conn = get_memory_connection()
        create_all(conn)

        args = _make_args(
            restore_command="exec",
            repo="missing",
            restore_folder=Path("/tmp/out"),
            password_file=Path("/tmp/key"),
            cache_dir=None,
            volume_dir=None,
        )

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.db.schema.create_all"),
            caplog.at_level(logging.ERROR),
        ):
            result = cmd_restore_exec(args)

        assert result == 1
        all_msgs = " ".join(r.message for r in caplog.records)
        assert "not found" in all_msgs

    @pytest.mark.skipif(
        not shutil.which("rustic"), reason="rustic binary not installed"
    )
    def test_exec_fails_on_missing_packs(self, tmp_path, caplog):
        """restore exec aborts if packs are missing from catalog."""
        import logging
        conn = get_memory_connection()
        create_all(conn)
        register_repo(conn, "family", "family", "/mnt/mirror/family", "")

        mock_plan = RestorePlan(
            snapshot_id="snap1",
            required_pack_hashes=["xx" * 32],  # not in any volume
        )

        key_file = tmp_path / "key"
        key_file.write_bytes(b"secret")

        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.repositories = {
            "family": MagicMock(
                mirror_path=Path("/mnt/mirror/family"),
                password_file=key_file,
            ),
        }

        mock_runner = MagicMock(spec=SubprocessRusticRunner)

        args = _make_args(
            restore_command="exec",
            repo="family",
            restore_folder=Path("/tmp/out"),
            password_file=key_file,
            cache_dir=None,
            volume_dir=None,
        )

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.db.schema.create_all"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner", return_value=mock_runner),
            _packs(mock_plan),
            caplog.at_level(logging.ERROR),
        ):
            result = cmd_restore_exec(args)

        assert result == 1
        all_msgs = " ".join(r.message for r in caplog.records)
        assert "not found in any volume" in all_msgs

    @pytest.mark.skipif(
        not shutil.which("rustic"), reason="rustic binary not installed"
    )
    def test_exec_volume_dir_ingests_packs(self, tmp_path, caplog):
        """restore exec with --volume-dir ingests packs and calls restore."""
        import logging
        conn = get_memory_connection()
        create_all(conn)
        hashes = ["aa" * 32, "bb" * 32]
        _setup_db_with_packs(conn, "family", hashes, "VOL_001")

        # Create fake volume directory with pack files
        vol_dir = tmp_path / "volumes" / "VOL_001" / "data"
        vol_dir.mkdir(parents=True)
        for sha in hashes:
            (vol_dir / sha).write_bytes(b"fake_pack_data")

        # Create mirror metadata
        mirror_path = tmp_path / "mirror"
        for sub in ["index", "snapshots", "keys"]:
            (mirror_path / sub).mkdir(parents=True)
        (mirror_path / "config").write_text("{}")

        mock_plan = RestorePlan(
            snapshot_id="snap1",
            required_pack_hashes=hashes,
        )

        key_file = tmp_path / "key"
        key_file.write_bytes(b"secret")

        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.repositories = {
            "family": MagicMock(
                mirror_path=mirror_path,
                password_file=key_file,
            ),
        }

        mock_runner = MagicMock(spec=SubprocessRusticRunner)

        cache_dir = tmp_path / "cache"
        target_dir = tmp_path / "restored"

        args = _make_args(
            restore_command="exec",
            repo="family",
            snapshot_id="snap1",
            restore_folder=target_dir,
            password_file=key_file,
            cache_dir=cache_dir,
            volume_dir=tmp_path / "volumes",
        )

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.db.schema.create_all"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner", return_value=mock_runner),
            _packs(mock_plan),
            caplog.at_level(logging.INFO),
        ):
            result = cmd_restore_exec(args)

        assert result == 0
        all_msgs = " ".join(r.message for r in caplog.records)
        assert "ingested 2 packs" in all_msgs
        assert "Restore complete" in all_msgs

        # Verify rustic restore was called
        mock_runner.restore.assert_called_once()
        call_kwargs = mock_runner.restore.call_args
        assert call_kwargs[1]["snapshot_id"] == "snap1" or call_kwargs[0][0] == "snap1"

    @pytest.mark.skipif(
        not shutil.which("rustic"), reason="rustic binary not installed"
    )
    def test_skip_primary_volume_triggers_alternate_prompt(self, tmp_path, caplog):
        """RST-07: answering 'skip' to the primary disc routes its packs into
        the alternates retry, which prompts for the alternate disc and lets
        the restore complete (exit 0) from the redundant copy.
        """
        import logging
        conn = get_memory_connection()
        create_all(conn)
        pack = "aa" * 32
        # Pack lives on both VOL_A (primary) and VOL_B (alternate).
        _setup_db_multi_copy(conn, "family", {"VOL_A": [pack], "VOL_B": [pack]})

        # VOL_B's mounted tree carries the pack (two-level layout).
        volb = tmp_path / "volb" / "data" / pack[:2]
        volb.mkdir(parents=True)
        (volb / pack).write_bytes(b"pack-data")

        mirror_path = tmp_path / "mirror"
        for sub in ("index", "snapshots", "keys"):
            (mirror_path / sub).mkdir(parents=True)
        (mirror_path / "config").write_text("{}")

        key_file = tmp_path / "key"
        key_file.write_bytes(b"secret")
        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.repositories = {
            "family": MagicMock(mirror_path=mirror_path, password_file=key_file),
        }
        mock_runner = MagicMock(spec=SubprocessRusticRunner)
        mock_plan = RestorePlan(
            snapshot_id="snap1", required_pack_hashes=[pack],
        )

        args = _make_args(
            restore_command="exec", repo="family", snapshot_id="snap1",
            restore_folder=tmp_path / "restored", password_file=key_file,
            cache_dir=tmp_path / "cache", volume_dir=None, iso_dir=None,
        )

        prompts: list[str] = []

        def fake_input(prompt: str = "") -> str:
            prompts.append(prompt)
            # 'skip' the primary VOL_A; then mount VOL_B at the retry prompt.
            return "skip" if "VOL_A" in prompt else str(tmp_path / "volb")

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.db.schema.create_all"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner",
                  return_value=mock_runner),
            _packs(mock_plan),
            patch("builtins.input", side_effect=fake_input),
            patch("sys.stdin") as mock_stdin,
            caplog.at_level(logging.INFO),
        ):
            mock_stdin.isatty.return_value = True
            result = cmd_restore_exec(args)

        assert result == 0
        mock_runner.restore.assert_called_once()
        # The alternates retry prompt for VOL_B must have fired.
        assert any("VOL_B" in p for p in prompts)

    @pytest.mark.skipif(
        not shutil.which("rustic"), reason="rustic binary not installed"
    )
    def test_final_missing_error_names_volume_labels(self, tmp_path, caplog):
        """RST-07: skipping every disc (including the alternate prompt) fails
        with an error naming the primary disc *and* the redundant
        alternate; the bare SHA-256 is never the only identifier.
        """
        import logging
        conn = get_memory_connection()
        create_all(conn)
        pack = "aa" * 32
        _setup_db_multi_copy(conn, "family", {"VOL_A": [pack], "VOL_B": [pack]})

        mirror_path = tmp_path / "mirror"
        for sub in ("index", "snapshots", "keys"):
            (mirror_path / sub).mkdir(parents=True)
        (mirror_path / "config").write_text("{}")

        key_file = tmp_path / "key"
        key_file.write_bytes(b"secret")
        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.repositories = {
            "family": MagicMock(mirror_path=mirror_path, password_file=key_file),
        }
        mock_runner = MagicMock(spec=SubprocessRusticRunner)
        mock_plan = RestorePlan(
            snapshot_id="snap1", required_pack_hashes=[pack],
        )

        args = _make_args(
            restore_command="exec", repo="family", snapshot_id="snap1",
            restore_folder=tmp_path / "restored", password_file=key_file,
            cache_dir=tmp_path / "cache", volume_dir=None, iso_dir=None,
        )

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.db.schema.create_all"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner",
                  return_value=mock_runner),
            _packs(mock_plan),
            patch("builtins.input", return_value="skip"),
            patch("sys.stdin") as mock_stdin,
            caplog.at_level(logging.INFO),
        ):
            mock_stdin.isatty.return_value = True
            # #1009: said as one error, exit 1, not "Unexpected error".
            assert cmd_restore_exec(args) == 1

        msg = "\n".join(r.getMessage() for r in caplog.records)
        assert "VOL_A" in msg
        assert "VOL_B" in msg
        assert pack not in msg
        assert "Nothing was restored." in msg
        assert "Unexpected error" not in msg
        mock_runner.restore.assert_not_called()

    def test_exec_dispatches_via_main(self):
        """restore exec is routed through dispatch()."""
        parser = build_parser()
        args = parser.parse_args([
            "restore", "exec", "snap1", "/out",
            "--repo", "fam",
            "--password-file", "/key",
        ])
        # Verify dispatch routing exists (command parsed correctly)
        assert args.command == "restore"
        assert args.restore_command == "exec"

    def test_plan_dispatches_via_main(self):
        """restore plan is routed through dispatch()."""
        parser = build_parser()
        args = parser.parse_args(["restore", "plan", "snap1", "--repo", "fam"])
        assert args.command == "restore"
        assert args.restore_command == "plan"


# ---------------------------------------------------------------------------
# Disk-space preflight tests [FMA-09]
# ---------------------------------------------------------------------------


class TestRestoreExecSpacePreflight:
    """FMA-09: restore exec must check free space BEFORE any disc work."""

    @staticmethod
    def _usage(free: int):
        from collections import namedtuple
        return namedtuple("usage", "total used free")(10**13, 0, free)

    def _fixture(self, tmp_path, pack_size: int = 5_000_000_000):
        """DB + config + runner mocks; packs sum to 2 × pack_size."""
        conn = get_memory_connection()
        create_all(conn)
        hashes = ["aa" * 32, "bb" * 32]
        _setup_db_with_packs(conn, "family", hashes, "VOL_001",
                             pack_size=pack_size)

        vol_dir = tmp_path / "volumes" / "VOL_001" / "data"
        vol_dir.mkdir(parents=True)
        for sha in hashes:
            (vol_dir / sha).write_bytes(b"fake_pack_data")

        mirror_path = tmp_path / "mirror"
        for sub in ["index", "snapshots", "keys"]:
            (mirror_path / sub).mkdir(parents=True)
        (mirror_path / "config").write_text("{}")

        key_file = tmp_path / "key"
        key_file.write_bytes(b"secret")

        mock_config = MagicMock()
        mock_config.db_path = Path(":memory:")
        mock_config.staging_path = tmp_path / "staging"
        mock_config.repositories = {
            "family": MagicMock(mirror_path=mirror_path,
                                password_file=key_file),
        }

        mock_runner = MagicMock(spec=SubprocessRusticRunner)
        self._plan = RestorePlan(
            snapshot_id="snap1", required_pack_hashes=hashes,
        )
        return conn, mock_config, mock_runner, key_file

    def _args(self, tmp_path, key_file, cache_dir=None):
        return _make_args(
            restore_command="exec",
            repo="family",
            snapshot_id="snap1",
            restore_folder=tmp_path / "restored",
            password_file=key_file,
            cache_dir=cache_dir if cache_dir is not None else tmp_path / "cache",
            volume_dir=tmp_path / "volumes",
        )

    def test_restore_exec_refuses_insufficient_target_space(
        self, tmp_path, caplog,
    ):
        """Non-interactive shortfall refuses with sizes, before any
        executor call; interactive 'y' proceeds."""
        import logging
        conn, mock_config, mock_runner, key_file = self._fixture(tmp_path)
        args = self._args(tmp_path, key_file)

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.utils.subprocess.check_binary_version"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner",
                  return_value=mock_runner),
            _packs(self._plan),
            patch("shutil.disk_usage", return_value=self._usage(10)),
            patch("lcsas.restore.executor.RestoreExecutor") as mock_exec_cls,
            patch("sys.stdin") as mock_stdin,
            caplog.at_level(logging.ERROR),
        ):
            mock_stdin.isatty.return_value = False
            result = cmd_restore_exec(args)

        assert result == 1
        all_msgs = " ".join(r.message for r in caplog.records)
        # The message must name required vs available sizes.
        assert "10.0 GB" in all_msgs        # required: 2 × 5 GB
        assert "0.0 GB free" in all_msgs    # available: 10 bytes
        assert str(tmp_path / "restored") in all_msgs
        # Refusal must come before ANY executor work (no disc prompt,
        # no cache preparation).
        mock_exec_cls.assert_not_called()

    def test_restore_exec_interactive_confirm_proceeds(
        self, tmp_path, caplog, monkeypatch,
    ):
        """A TTY-attached operator answering 'y' continues the restore."""
        import logging
        conn, mock_config, mock_runner, key_file = self._fixture(tmp_path)
        args = self._args(tmp_path, key_file)
        monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.utils.subprocess.check_binary_version"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner",
                  return_value=mock_runner),
            _packs(self._plan),
            patch("shutil.disk_usage", return_value=self._usage(10)),
            patch("sys.stdin") as mock_stdin,
            caplog.at_level(logging.INFO),
        ):
            mock_stdin.isatty.return_value = True
            result = cmd_restore_exec(args)

        assert result == 0
        all_msgs = " ".join(r.message for r in caplog.records)
        assert "Restore complete" in all_msgs
        mock_runner.restore.assert_called_once()

    def test_restore_exec_interactive_decline_refuses(
        self, tmp_path, caplog, monkeypatch,
    ):
        """A TTY-attached operator answering nothing (default N) aborts."""
        import logging
        conn, mock_config, mock_runner, key_file = self._fixture(tmp_path)
        args = self._args(tmp_path, key_file)
        monkeypatch.setattr("builtins.input", lambda _prompt="": "")

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.utils.subprocess.check_binary_version"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner",
                  return_value=mock_runner),
            _packs(self._plan),
            patch("shutil.disk_usage", return_value=self._usage(10)),
            patch("lcsas.restore.executor.RestoreExecutor") as mock_exec_cls,
            patch("sys.stdin") as mock_stdin,
            caplog.at_level(logging.ERROR),
        ):
            mock_stdin.isatty.return_value = True
            result = cmd_restore_exec(args)

        assert result == 1
        mock_exec_cls.assert_not_called()

    def test_restore_exec_checks_cache_filesystem(self, tmp_path, caplog):
        """A pack cache on a different (too-small) filesystem is also
        checked — packs accumulate there before rustic restore runs."""
        import logging
        conn, mock_config, mock_runner, key_file = self._fixture(tmp_path)
        cache_dir = tmp_path / "cachefs"
        cache_dir.mkdir()
        (tmp_path / "restored").mkdir()
        args = self._args(tmp_path, key_file, cache_dir=cache_dir)

        def fake_disk_usage(path):
            if "cachefs" in str(path):
                return self._usage(10)          # cache fs: too small
            return self._usage(10**13)          # target fs: plenty

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.utils.subprocess.check_binary_version"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner",
                  return_value=mock_runner),
            _packs(self._plan),
            patch("shutil.disk_usage", side_effect=fake_disk_usage),
            # Mock the two paths onto distinct filesystems.
            patch("lcsas.restore.orchestrator.fs_dev",
                  side_effect=lambda p: 2 if "cachefs" in str(p) else 1),
            patch("lcsas.restore.executor.RestoreExecutor") as mock_exec_cls,
            patch("sys.stdin") as mock_stdin,
            caplog.at_level(logging.ERROR),
        ):
            mock_stdin.isatty.return_value = False
            result = cmd_restore_exec(args)

        assert result == 1
        all_msgs = " ".join(r.message for r in caplog.records)
        assert "cachefs" in all_msgs
        mock_exec_cls.assert_not_called()

    def test_restore_exec_no_shortfall_skips_prompt(self, tmp_path, caplog):
        """Plenty of space → no prompt, restore runs to completion."""
        import logging
        conn, mock_config, mock_runner, key_file = self._fixture(
            tmp_path, pack_size=1024,
        )
        args = self._args(tmp_path, key_file)

        with (
            patch("lcsas.config.settings.load_config", return_value=mock_config),
            patch("lcsas.db.connection.get_connection", return_value=conn),
            patch("lcsas.utils.subprocess.check_binary_version"),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner",
                  return_value=mock_runner),
            _packs(self._plan),
            patch("sys.stdin") as mock_stdin,
            caplog.at_level(logging.INFO),
        ):
            mock_stdin.isatty.return_value = False
            result = cmd_restore_exec(args)

        assert result == 0
        all_msgs = " ".join(r.message for r in caplog.records)
        assert "only" not in all_msgs
        assert "Restore complete" in all_msgs


# ---------------------------------------------------------------------------
# _retry_from_alternates_batch helper tests
# ---------------------------------------------------------------------------


class TestReportMissingByLabel:
    """RST-07: completeness-failure reporter groups by disc, demotes hashes."""

    def test_groups_by_disc_with_alternates_and_deprecated(self, caplog):
        import logging

        from lcsas.db.models import Pack
        from lcsas.restore.orchestrator import report_missing_by_label
        from lcsas.restore.planner import PackSource, PickListV2

        sha_a = "aa" * 32
        sha_b = "bb" * 32
        pack_a = Pack(
            pack_id=1, sha256=sha_a, size_bytes=1, repo_id="r",
            is_pruned=False, created_at="2026-06-13",
        )
        pack_b = Pack(
            pack_id=2, sha256=sha_b, size_bytes=1, repo_id="r",
            is_pruned=False, created_at="2026-06-13",
        )
        pick = PickListV2(
            volumes={
                "VOL_A": [
                    PackSource(pack_a, "VOL_A", 1, alternates=["VOL_B"]),
                    PackSource(pack_b, "VOL_A", 1, alternates=[]),
                ],
            },
            missing_packs=[],
            deprecated_disc_labels={"OLD_DISC": [sha_b]},
        )

        with caplog.at_level(logging.DEBUG, logger="lcsas"):
            report_missing_by_label(pick, [sha_a, sha_b])

        errors = " ".join(
            r.message for r in caplog.records if r.levelno >= logging.ERROR
        )
        assert "VOL_A" in errors
        assert "VOL_B" in errors            # alternate named
        assert "OLD_DISC" in errors         # deprecated source named
        # Raw hashes only at DEBUG level.
        assert sha_a not in errors
        debug = " ".join(
            r.message for r in caplog.records if r.levelno == logging.DEBUG
        )
        assert sha_a in debug


class TestRetryFromAlternatesBatch:
    """Unit tests for the _retry_from_alternates_batch helper."""

    def test_missing_dir_emits_warning(self, tmp_path, caplog):
        """When an alternate volume directory does not exist, a warning is logged."""
        import logging

        from lcsas.restore.orchestrator import retry_from_alternates_batch

        vol_dir = tmp_path / "volumes"
        vol_dir.mkdir()
        # Note: vol_dir / "ALT_VOL" does NOT exist

        mock_executor = MagicMock()
        # When falling back to vol_dir, ingest returns (0 ingested, all failed)
        mock_executor.ingest_volume.return_value = IngestionResult(0, ["deadbeef" * 8])
        alternates_map = {"deadbeef" * 8: ["ALT_VOL"]}
        failed_packs = ["deadbeef" * 8]

        with caplog.at_level(logging.WARNING, logger="lcsas"):
            result = retry_from_alternates_batch(
                mock_executor,
                tmp_path / "cache",
                vol_dir,
                failed_packs,
                alternates_map,
            )

        # The pack should remain unrecovered
        assert "deadbeef" * 8 in result
        # A warning should have been emitted about the missing directory
        assert any("ALT_VOL" in r.message for r in caplog.records)

    def test_no_warning_when_dir_exists(self, tmp_path, caplog):
        """No missing-dir warning when the alternate volume directory exists."""
        import logging

        from lcsas.restore.orchestrator import retry_from_alternates_batch

        vol_dir = tmp_path / "volumes"
        alt_dir = vol_dir / "ALT_VOL"
        alt_dir.mkdir(parents=True)

        mock_executor = MagicMock()
        mock_executor.ingest_volume.return_value = IngestionResult(0, ["deadbeef" * 8])
        alternates_map = {"deadbeef" * 8: ["ALT_VOL"]}
        failed_packs = ["deadbeef" * 8]

        with caplog.at_level(logging.WARNING, logger="lcsas"):
            retry_from_alternates_batch(
                mock_executor,
                tmp_path / "cache",
                vol_dir,
                failed_packs,
                alternates_map,
            )

        missing_warnings = [
            r for r in caplog.records
            if "not found" in r.message.lower() and "ALT_VOL" in r.message
        ]
        assert not missing_warnings

    def test_iso_sha_passed_when_sibling_present(self, tmp_path):
        """Phase 21.7: when iso_shas is supplied AND a sibling .iso
        exists, the retry call passes both iso_path and
        expected_sha256 to ingest_volume."""
        from lcsas.restore.orchestrator import retry_from_alternates_batch

        vol_dir = tmp_path / "volumes"
        alt_dir = vol_dir / "ALT_VOL"
        alt_dir.mkdir(parents=True)
        sibling_iso = vol_dir / "ALT_VOL.iso"
        sibling_iso.write_bytes(b"fake iso bytes")

        mock_executor = MagicMock()
        mock_executor.ingest_volume.return_value = IngestionResult(1, [])
        alternates_map = {"deadbeef" * 8: ["ALT_VOL"]}
        iso_shas = {"ALT_VOL": "a" * 64}

        retry_from_alternates_batch(
            mock_executor,
            tmp_path / "cache",
            vol_dir,
            ["deadbeef" * 8],
            alternates_map,
            iso_shas=iso_shas,
        )

        mock_executor.ingest_volume.assert_called_once()
        kwargs = mock_executor.ingest_volume.call_args.kwargs
        assert kwargs.get("iso_path") == sibling_iso
        assert kwargs.get("expected_sha256") == "a" * 64

    def test_iso_sha_omitted_when_no_sibling(self, tmp_path):
        """No sibling .iso → iso_path is None even if iso_shas has the
        hash.  Avoids feeding a None iso_path with a non-None SHA to
        the executor (which the verify branch would reject)."""
        from lcsas.restore.orchestrator import retry_from_alternates_batch

        vol_dir = tmp_path / "volumes"
        alt_dir = vol_dir / "ALT_VOL"
        alt_dir.mkdir(parents=True)
        # No sibling ALT_VOL.iso file.

        mock_executor = MagicMock()
        mock_executor.ingest_volume.return_value = IngestionResult(1, [])
        alternates_map = {"deadbeef" * 8: ["ALT_VOL"]}
        iso_shas = {"ALT_VOL": "a" * 64}

        retry_from_alternates_batch(
            mock_executor,
            tmp_path / "cache",
            vol_dir,
            ["deadbeef" * 8],
            alternates_map,
            iso_shas=iso_shas,
        )

        kwargs = mock_executor.ingest_volume.call_args.kwargs
        assert kwargs.get("iso_path") is None
        # The SHA is still passed; the executor's guard means it's a
        # no-op without iso_path, but threading it costs nothing.
        assert kwargs.get("expected_sha256") == "a" * 64

    def test_default_iso_shas_omitted(self, tmp_path):
        """Backward-compat: iso_shas defaults to None and the call still
        works exactly as before Phase 21.7 — no iso_path, no SHA."""
        from lcsas.restore.orchestrator import retry_from_alternates_batch

        vol_dir = tmp_path / "volumes"
        alt_dir = vol_dir / "ALT_VOL"
        alt_dir.mkdir(parents=True)

        mock_executor = MagicMock()
        mock_executor.ingest_volume.return_value = IngestionResult(0, [])
        alternates_map = {"deadbeef" * 8: ["ALT_VOL"]}

        retry_from_alternates_batch(
            mock_executor,
            tmp_path / "cache",
            vol_dir,
            ["deadbeef" * 8],
            alternates_map,
            # iso_shas omitted on purpose
        )

        kwargs = mock_executor.ingest_volume.call_args.kwargs
        assert kwargs.get("iso_path") is None
        assert kwargs.get("expected_sha256") is None


# ---------------------------------------------------------------------------
# _retry_from_alternates_interactive helper tests (Phase 21.9)
# ---------------------------------------------------------------------------


class TestRetryFromAlternatesInteractive:
    """Phase 21.9: interactive alt-retry should also pass iso_path +
    expected_sha256 to ingest_volume when --iso-dir is supplied."""

    def test_iso_passed_when_iso_dir_and_sibling_present(
        self, tmp_path, monkeypatch,
    ):
        """Operator types a mount path; iso_dir holds a sibling .iso;
        both iso_path and expected_sha256 land on ingest_volume."""
        from lcsas.restore.orchestrator import retry_from_alternates_interactive

        # Synthesize a real mount path the user "types in".
        mount_path = tmp_path / "mounted_alt"
        mount_path.mkdir()

        # Sibling ISO + matching catalog SHA.
        iso_dir = tmp_path / "isos"
        iso_dir.mkdir()
        sibling_iso = iso_dir / "ALT_VOL.iso"
        sibling_iso.write_bytes(b"alt iso bytes")

        monkeypatch.setattr("builtins.input", lambda _prompt="": str(mount_path))

        mock_executor = MagicMock()
        mock_executor.ingest_volume.return_value = IngestionResult(1, [])
        alternates_map = {"deadbeef" * 8: ["ALT_VOL"]}
        iso_shas = {"ALT_VOL": "b" * 64}

        retry_from_alternates_interactive(
            mock_executor,
            tmp_path / "cache",
            ["deadbeef" * 8],
            alternates_map,
            iso_dir=iso_dir,
            iso_shas=iso_shas,
        )

        kwargs = mock_executor.ingest_volume.call_args.kwargs
        assert kwargs.get("iso_path") == sibling_iso
        assert kwargs.get("expected_sha256") == "b" * 64

    def test_iso_none_without_iso_dir(self, tmp_path, monkeypatch):
        """No --iso-dir → iso_path is None even though iso_shas has a
        hash (matches Phase 21.6 invariant: SHA without iso_path is
        a no-op in the executor's verify guard)."""
        from lcsas.restore.orchestrator import retry_from_alternates_interactive

        mount_path = tmp_path / "mounted_alt"
        mount_path.mkdir()
        monkeypatch.setattr("builtins.input", lambda _prompt="": str(mount_path))

        mock_executor = MagicMock()
        mock_executor.ingest_volume.return_value = IngestionResult(1, [])

        retry_from_alternates_interactive(
            mock_executor,
            tmp_path / "cache",
            ["deadbeef" * 8],
            {"deadbeef" * 8: ["ALT_VOL"]},
            # iso_dir omitted
            iso_shas={"ALT_VOL": "b" * 64},
        )

        kwargs = mock_executor.ingest_volume.call_args.kwargs
        assert kwargs.get("iso_path") is None
        assert kwargs.get("expected_sha256") == "b" * 64

    def test_skip_response_doesnt_ingest(self, tmp_path, monkeypatch):
        """User typing 'skip' bypasses ingest_volume entirely."""
        from lcsas.restore.orchestrator import retry_from_alternates_interactive

        monkeypatch.setattr("builtins.input", lambda _prompt="": "skip")
        mock_executor = MagicMock()

        remaining = retry_from_alternates_interactive(
            mock_executor,
            tmp_path / "cache",
            ["deadbeef" * 8],
            {"deadbeef" * 8: ["ALT_VOL"]},
        )

        mock_executor.ingest_volume.assert_not_called()
        # Skipped → pack stays in the unrecovered set.
        assert "deadbeef" * 8 in remaining

    def test_backward_compat_default_kwargs(self, tmp_path, monkeypatch):
        """Phase 21.9 added two kwargs with None defaults — direct
        callers that don't know about them must continue to work
        with no iso_path / no expected_sha256."""
        from lcsas.restore.orchestrator import retry_from_alternates_interactive

        mount_path = tmp_path / "mounted_alt"
        mount_path.mkdir()
        monkeypatch.setattr("builtins.input", lambda _prompt="": str(mount_path))

        mock_executor = MagicMock()
        mock_executor.ingest_volume.return_value = IngestionResult(0, [])

        retry_from_alternates_interactive(
            mock_executor,
            tmp_path / "cache",
            ["deadbeef" * 8],
            {"deadbeef" * 8: ["ALT_VOL"]},
            # neither iso_dir nor iso_shas supplied
        )

        kwargs = mock_executor.ingest_volume.call_args.kwargs
        assert kwargs.get("iso_path") is None
        assert kwargs.get("expected_sha256") is None


class TestFindSiblingIso:
    """Phase 21.6 — locate ``<label>.iso`` near a ``--volume-dir`` tree."""

    def test_iso_next_to_extracted_dir(self, tmp_path):
        """Common layout: extracted/ + sibling .iso file."""
        from lcsas.restore.orchestrator import find_sibling_iso

        (tmp_path / "VOL_X").mkdir()
        (tmp_path / "VOL_X.iso").write_bytes(b"")
        assert find_sibling_iso(tmp_path, "VOL_X") == tmp_path / "VOL_X.iso"

    def test_iso_inside_extracted_dir(self, tmp_path):
        """Alternate layout: ISO sits inside the per-label tree."""
        from lcsas.restore.orchestrator import find_sibling_iso

        nested = tmp_path / "VOL_Y"
        nested.mkdir()
        (nested / "VOL_Y.iso").write_bytes(b"")
        assert find_sibling_iso(tmp_path, "VOL_Y") == nested / "VOL_Y.iso"

    def test_no_iso_returns_none(self, tmp_path):
        """Neither layout present → None, no exception."""
        from lcsas.restore.orchestrator import find_sibling_iso

        (tmp_path / "VOL_Z").mkdir()
        # No VOL_Z.iso anywhere.
        assert find_sibling_iso(tmp_path, "VOL_Z") is None

    def test_prefers_top_level_over_nested(self, tmp_path):
        """When both layouts coexist, the top-level sibling wins (it's
        the more common arrangement on operators' machines, and the
        function probes in that order)."""
        from lcsas.restore.orchestrator import find_sibling_iso

        nested = tmp_path / "VOL_BOTH"
        nested.mkdir()
        top = tmp_path / "VOL_BOTH.iso"
        top.write_bytes(b"top")
        (nested / "VOL_BOTH.iso").write_bytes(b"nested")
        assert find_sibling_iso(tmp_path, "VOL_BOTH") == top


# ---------------------------------------------------------------------------
# Gap tests for ``lcsas restore exec`` (issue #517).
#
# Pins the two ``restore exec`` Gaps bullets in
# ``docs/workflows/restore-host-linux.md``:
#
# * "No test verifies the ``ShutdownManager`` cleans the temp cache on SIGINT
#   mid-ingest" -- (a) a ``KeyboardInterrupt`` raised mid-fetch removes the
#   auto-created temp cache (and only that: an explicit ``--cache-dir`` is the
#   operator's and survives, which is what makes a re-run resumable), and a real
#   SIGINT / SIGTERM delivered mid-ingest runs the registered cleanup *before*
#   the signal is re-raised -- for SIGTERM that is the only thing that removes the
#   cache, because the re-raised default action kills the process without ever
#   reaching the ``finally:``;
# * "No CLI-level test covers the ``select_ecc_runner()`` wiring inside
#   ``restore exec``" -- (b) the runner ``select_ecc_runner()`` returns is the one
#   the executor uses to verify (and, on failure, repair) the volume's ISO, and
#   its verdict decides whether the restore proceeds.
#
# Everything runs against fakes (no rustic, xorriso, dvdisaster or optical
# device), the same way ``test_cli_restore.py`` drives ``cmd_restore_exec``.
# ---------------------------------------------------------------------------


_LABEL = "VOL_001"


_PACK = "aa" * 32


_SELECT_ECC = "lcsas.ecc.dvdisaster.select_ecc_runner"


class _Env:
    """A catalog with one pack on one VERIFIED volume, plus fake collaborators."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.staging = tmp / "staging"
        self.staging.mkdir()
        self.volumes = tmp / "volumes"
        pack_dir = self.volumes / _LABEL / "data" / _PACK[:2]
        pack_dir.mkdir(parents=True)
        (pack_dir / _PACK).write_bytes(b"pack-bytes")
        self.iso = self.volumes / f"{_LABEL}.iso"  # sibling the CLI looks for

        mirror = tmp / "mirror"
        for sub in ("index", "snapshots", "keys"):
            (mirror / sub).mkdir(parents=True)
        (mirror / "config").write_text("{}")
        self.key = tmp / "key"
        self.key.write_bytes(b"secret")

        self.select = MagicMock()
        self.conn = get_memory_connection()
        create_all(self.conn)
        register_repo(self.conn, "family", "family", str(mirror), "")
        pack = register_pack(self.conn, _PACK, 1024, "family")
        self.volume = create_volume(
            self.conn, _LABEL, generate_uuid(), "TEST_TINY", 1_000_000,
            "Home_Shelf", "VERIFIED",
        )
        bulk_link_packs(self.conn, self.volume.volume_id, [pack.pack_id])

        self.runner = MagicMock(spec=SubprocessRusticRunner)
        self.plan = RestorePlan(
            snapshot_id="snap1", required_pack_hashes=[_PACK],
        )
        self.config = MagicMock()
        self.config.db_path = Path(":memory:")
        self.config.staging_path = self.staging
        self.config.repositories = {
            "family": MagicMock(mirror_path=mirror, password_file=self.key),
        }

    def args(self, **overrides) -> argparse.Namespace:
        ns = {
            "config": Path("config.toml"), "db": None, "command": "restore",
            "restore_command": "exec", "repo": "family", "snapshot_id": "snap1",
            "restore_folder": self.tmp / "restored", "password_file": self.key,
            "cache_dir": None, "volume_dir": self.volumes, "iso_dir": None,
            "skip_verify": True,
        }
        ns.update(overrides)
        return argparse.Namespace(**ns)

    def run(self, args: argparse.Namespace, ecc: object | None = None) -> int:
        """Run ``cmd_restore_exec``; ``select_ecc_runner()`` yields ``ecc``.

        ``self.select`` is the mock standing in for ``select_ecc_runner`` so a
        test can assert it was consulted.  The default (``None``) is the
        "no ECC tool on this host" answer, which keeps the signal tests from
        probing for real dvdisaster / lcsas-ecc binaries.
        """
        self.select = MagicMock(return_value=ecc)
        with (
            patch("lcsas.config.settings.load_config", return_value=self.config),
            patch("lcsas.db.connection.get_connection", return_value=self.conn),
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner",
                  return_value=self.runner),
            _packs(self.plan),
            patch("lcsas.utils.subprocess.check_binary_version"),
            patch(_SELECT_ECC, self.select),
        ):
            return cmd_restore_exec(args)

    def temp_caches(self) -> list[Path]:
        return sorted(self.staging.glob("lcsas-restore-*"))


@pytest.fixture
def env(tmp_path) -> _Env:
    return _Env(tmp_path)


@pytest.fixture
def signals_restored() -> Iterator[None]:
    """Put SIGINT/SIGTERM handlers back no matter what a test did to them."""
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


class TestInterruptCleanup:
    def test_keyboard_interrupt_mid_ingest_removes_the_temp_cache(
        self, env, signals_restored,
    ):
        seen: dict[str, Path] = {}
        handlers_before = {
            s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)
        }

        def interrupted(self, cache_dir, *_a, **_kw):
            seen["cache"] = cache_dir
            assert cache_dir.is_dir()
            assert env.temp_caches() == [cache_dir]
            raise KeyboardInterrupt

        with (
            patch.object(RestoreExecutor, "ingest_volume", interrupted),
            pytest.raises(KeyboardInterrupt) as excinfo,
        ):
            env.run(env.args())

        # ``excinfo`` still references the traceback, hence cmd_restore_exec's
        # frame and its TemporaryDirectory: if the cache is gone now, the
        # ``finally:`` removed it explicitly -- TemporaryDirectory's own
        # garbage-collection finaliser cannot have done it for us.
        assert excinfo.traceback
        assert seen["cache"].parent == env.staging
        assert not seen["cache"].exists()
        assert env.temp_caches() == []
        env.runner.restore.assert_not_called()
        # The signal handlers ShutdownManager installed were taken back out.
        assert {
            s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)
        } == handlers_before

    def test_keyboard_interrupt_keeps_an_explicit_cache_dir(
        self, env, signals_restored,
    ):
        """``--cache-dir`` is the operator's: whatever was ingested stays, so a
        re-run resumes instead of re-reading every disc."""
        cache = env.tmp / "my-cache"
        survivor = cache / "data" / _PACK[:2] / _PACK
        survivor.parent.mkdir(parents=True)
        survivor.write_bytes(b"already ingested")

        def interrupted(self, cache_dir, *_a, **_kw):
            assert cache_dir == cache
            raise KeyboardInterrupt

        with (
            patch.object(RestoreExecutor, "ingest_volume", interrupted),
            pytest.raises(KeyboardInterrupt),
        ):
            env.run(env.args(cache_dir=cache))

        assert survivor.read_bytes() == b"already ingested"
        assert (cache / "index").is_dir()  # prepare_cache's metadata is kept too
        assert env.temp_caches() == []  # and no temp cache was created beside it

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=lambda s: s.name)
    def test_signal_mid_ingest_runs_the_cleanup_before_re_raising(
        self, env, signals_restored, sig,
    ):
        """What a real Ctrl-C / ``kill`` does mid-ingest.

        ``ShutdownManager._handler`` runs the registered cleanups, restores the
        previous handler, then re-raises the signal.  The previous handler is
        stood in for by ``previous`` below, which records whether the temp
        cache was already gone *at the moment of re-raise* -- i.e. before any
        ``finally:`` could have removed it.  Under a real SIGTERM the previous
        handler is SIG_DFL, which terminates the process; the ``finally:`` never
        runs, so this registered cleanup is the only thing that removes the
        cache.
        """
        class _Delivered(BaseException):
            pass

        state: dict[str, object] = {}

        def previous(signum, _frame):
            state["signum"] = signum
            state["cache_gone_at_reraise"] = not state["cache"].exists()
            raise _Delivered

        signal.signal(sig, previous)

        def signalled(self, cache_dir, *_a, **_kw):
            state["cache"] = cache_dir
            assert cache_dir.is_dir()
            # restore exec took over the signal for the duration of the run
            assert signal.getsignal(sig) not in (previous, signal.SIG_DFL)
            signal.raise_signal(sig)
            raise AssertionError("the signal handler did not interrupt ingest")

        with (
            patch.object(RestoreExecutor, "ingest_volume", signalled),
            pytest.raises(_Delivered),
        ):
            env.run(env.args())

        assert state["signum"] == sig
        assert state["cache_gone_at_reraise"] is True
        assert env.temp_caches() == []
        assert signal.getsignal(sig) is previous  # uninstalled again
        env.runner.restore.assert_not_called()

    def test_completed_restore_removes_the_temp_cache_too(self, env):
        """Control: the happy path also leaves no temp cache behind (so the
        interrupt tests above are not passing on a cache that was never made)."""
        created: list[Path] = []
        real_ingest = RestoreExecutor.ingest_volume

        def spy(self, cache_dir, *a, **kw):
            created.append(cache_dir)
            return real_ingest(self, cache_dir, *a, **kw)

        with patch.object(RestoreExecutor, "ingest_volume", spy):
            rc = env.run(env.args())

        assert rc == 0
        assert len(created) == 1 and created[0].parent == env.staging
        assert not created[0].exists()
        env.runner.restore.assert_called_once()


class _FakeEcc:
    """An ECCRunner whose verdicts the test dictates and whose calls it records."""

    def __init__(self, *, verify: bool = True, repair: bool = True) -> None:
        self._verify, self._repair = verify, repair
        self.verified: list[Path] = []
        self.repaired: list[Path] = []

    def verify_iso(self, iso_path: Path) -> bool:
        self.verified.append(iso_path)
        return self._verify

    def repair_iso(self, iso_path: Path) -> bool:
        self.repaired.append(iso_path)
        return self._repair


class TestSelectEccRunnerWiring:
    @pytest.fixture(autouse=True)
    def _iso_beside_the_volume(self, env: _Env) -> None:
        env.iso.write_bytes(b"pretend this is an RS03-augmented ISO")

    def test_the_selected_runner_verifies_the_volumes_iso(self, env):
        ecc = _FakeEcc()

        rc = env.run(env.args(), ecc=ecc)

        assert rc == 0
        env.select.assert_called_once_with()
        assert ecc.verified == [env.iso]
        assert ecc.repaired == []  # verify passed: no repair attempted
        env.runner.restore.assert_called_once()

    def test_a_failed_verify_is_repaired_by_the_same_runner_and_restore_goes_on(
        self, env,
    ):
        ecc = _FakeEcc(verify=False, repair=True)

        rc = env.run(env.args(), ecc=ecc)

        assert rc == 0
        assert ecc.verified == [env.iso]
        assert ecc.repaired == [env.iso]
        env.runner.restore.assert_called_once()

    def test_when_verify_and_repair_both_fail_the_restore_is_refused(self, env):
        ecc = _FakeEcc(verify=False, repair=False)

        with pytest.raises(RestoreError, match="ECC verification and repair both failed"):
            env.run(env.args(), ecc=ecc)

        assert ecc.repaired == [env.iso]
        env.runner.restore.assert_not_called()
        assert env.temp_caches() == []  # and the refused run cleaned up after itself

    def test_no_runner_available_falls_back_to_the_recorded_iso_sha256(self, env):
        """``select_ecc_runner()`` -> ``None``: no ECC call is possible, but the
        catalog-recorded ISO hash still guards the volume (detect-only)."""
        ensure_location(env.conn, "Home_Shelf")
        good = hashlib.sha256(env.iso.read_bytes()).hexdigest()
        add_volume_copy(
            env.conn, env.volume.volume_id, "Home_Shelf", iso_sha256=good,
        )

        rc = env.run(env.args(), ecc=None)

        env.select.assert_called_once_with()
        assert rc == 0
        env.runner.restore.assert_called_once()

    def test_no_runner_and_a_wrong_recorded_hash_refuses_the_restore(self, env):
        ensure_location(env.conn, "Home_Shelf")
        add_volume_copy(
            env.conn, env.volume.volume_id, "Home_Shelf", iso_sha256="0" * 64,
        )

        with pytest.raises(RestoreError, match="ISO SHA-256 mismatch"):
            env.run(env.args(), ecc=None)

        env.runner.restore.assert_not_called()

    def test_no_sibling_iso_means_no_ecc_call_even_with_a_runner(self, env):
        """Documented limit: packs read from a bare directory get per-pack
        SHA-256 only; ECC needs a reachable ``<label>.iso``."""
        env.iso.unlink()
        ecc = _FakeEcc(verify=False, repair=False)  # would refuse if it were asked

        rc = env.run(env.args(), ecc=ecc)

        assert rc == 0
        assert ecc.verified == [] and ecc.repaired == []
