"""Tests for the 'lcsas scan' CLI command."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import build_parser, main
from lcsas.db.connection import get_connection, get_memory_connection
from lcsas.db.packs import bulk_mark_pruned, bulk_register, list_packs, mark_pruned, register_pack
from lcsas.db.queries import get_missing_packs
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.snapshots import list_snapshots
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume
from lcsas.exceptions import BinaryError
from lcsas.packs.delta import DeltaAnalyzer
from lcsas.rustic.types import SnapshotInfo
from tests.unit.pick_lists import packs_by_disc
from tests.unit.snapshot_rows import add_snapshot


def _make_mirror(tmp_path: Path, repo_name: str, pack_hashes: list[str]) -> Path:
    """Create a fake Rustic mirror with pack files in two-level layout."""
    mirror = tmp_path / "mirror" / repo_name
    data_dir = mirror / "data"
    for sha in pack_hashes:
        prefix_dir = data_dir / sha[:2]
        prefix_dir.mkdir(parents=True, exist_ok=True)
        pack_file = prefix_dir / sha
        pack_file.write_bytes(os.urandom(1024))
    # Create minimal repo structure
    (mirror / "config").write_text("{}")
    (mirror / "keys").mkdir(exist_ok=True)
    (mirror / "index").mkdir(exist_ok=True)
    (mirror / "snapshots").mkdir(exist_ok=True)
    return mirror


def _write_config(tmp_path: Path, db_path: Path, repos: dict[str, Path]) -> Path:
    """Write a minimal TOML config file."""
    config_path = tmp_path / "config.toml"
    repo_blocks = ""
    for name, mirror_path in repos.items():
        repo_blocks += f'\n[repos.{name}]\nmirror_path = "{mirror_path}"\npassword_file = ""\n'

    config_path.write_text(
        f'[paths]\nmirror_base = "{tmp_path / "mirror"}"\n'
        f'staging = "{tmp_path / "staging"}"\n'
        f'catalog = "{db_path}"\n'
        f"\n[defaults]\n"
        f'media_type = "TEST_TINY"\n'
        f'ecc_redundancy_pct = 0\n'
        f'location = "Home_Shelf"\n'
        f'optical_device = "/dev/null"\n'
        f'label_prefix = "TEST"\n'
        f"metadata_reserve_mb = 0\n"
        f"{repo_blocks}"
    )
    return config_path


class TestScanParser:
    def test_scan_parser_exists(self):
        """The scan subcommand is recognized by argparse."""
        parser = build_parser()
        args = parser.parse_args(["scan"])
        assert args.command == "scan"
        assert args.repo is None

    def test_scan_parser_with_repo_filter(self):
        """--repo accepts one or more repository names."""
        parser = build_parser()
        args = parser.parse_args(["scan", "--repo", "family", "personal"])
        assert args.repo == ["family", "personal"]

    def test_scan_parser_help(self, capsys):
        """Scan command appears in help output."""
        parser = build_parser()
        parser.print_help()
        out = capsys.readouterr().out
        assert "scan" in out.lower()


@pytest.mark.skipif(
    not shutil.which("rustic"), reason="rustic binary not installed"
)
class TestCmdScan:
    def test_scan_discovers_new_packs(self, tmp_path, capsys):
        """Scan finds packs on disk and registers them in the catalog."""
        db_path = tmp_path / "catalog.db"
        hashes = ["aa" * 32, "bb" * 32, "cc" * 32]
        mirror = _make_mirror(tmp_path, "family", hashes)
        config_path = _write_config(tmp_path, db_path, {"family": mirror})

        # Init DB + register repo
        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "family", "family", str(mirror), "")
        conn.close()

        result = main(["--config", str(config_path), "--catalog", str(db_path), "scan"])
        assert result == 0

        out = capsys.readouterr().out
        assert "family:" in out
        assert "Newly registered: 3" in out
        assert "Unarchived:" in out

        # Verify packs are actually in the DB
        conn = get_connection(db_path)
        create_all(conn)
        packs = list_packs(conn)
        conn.close()
        assert len(packs) == 3

    def test_scan_idempotent(self, tmp_path, capsys):
        """Running scan twice registers packs only once."""
        db_path = tmp_path / "catalog.db"
        hashes = ["dd" * 32, "ee" * 32]
        mirror = _make_mirror(tmp_path, "work", hashes)
        config_path = _write_config(tmp_path, db_path, {"work": mirror})

        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "work", "work", str(mirror), "")
        conn.close()

        # First scan
        main(["--config", str(config_path), "--catalog", str(db_path), "scan"])
        capsys.readouterr()

        # Second scan — should register 0 new
        result = main(["--config", str(config_path), "--catalog", str(db_path), "scan"])
        assert result == 0
        out = capsys.readouterr().out
        assert "Newly registered: 0" in out

    def test_scan_repo_filter(self, tmp_path, capsys):
        """--repo filters to specific repositories."""
        db_path = tmp_path / "catalog.db"
        mirror_a = _make_mirror(tmp_path, "alpha", ["a1" * 32])
        mirror_b = _make_mirror(tmp_path, "beta", ["b1" * 32])
        config_path = _write_config(
            tmp_path, db_path, {"alpha": mirror_a, "beta": mirror_b}
        )

        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "alpha", "alpha", str(mirror_a), "")
        register_repo(conn, "beta", "beta", str(mirror_b), "")
        conn.close()

        result = main([
            "--config", str(config_path), "--catalog", str(db_path),
            "scan", "--repo", "alpha",
        ])
        assert result == 0
        out = capsys.readouterr().out
        assert "alpha:" in out
        assert "beta:" not in out
        # #516: the footer counts the repos scanned, not those configured.
        assert "across 1 repository(ies)" in out

        # Only alpha's pack should be registered
        conn = get_connection(db_path)
        create_all(conn)
        packs = list_packs(conn)
        conn.close()
        assert len(packs) == 1

    def test_scan_footer_names_unregistered_repos(self, tmp_path, capsys):
        """#516: a configured but unregistered repo is skipped; the footer
        says so instead of counting it as scanned."""
        db_path = tmp_path / "catalog.db"
        mirror_a = _make_mirror(tmp_path, "alpha", ["a2" * 32])
        mirror_b = _make_mirror(tmp_path, "beta", ["b2" * 32])
        config_path = _write_config(
            tmp_path, db_path, {"alpha": mirror_a, "beta": mirror_b}
        )
        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "alpha", "alpha", str(mirror_a), "")
        conn.close()

        result = main(["--config", str(config_path), "--catalog", str(db_path),
                       "scan", "--no-snapshots"])
        # #1184: and the scan exits 1, naming the 'repo add' to run
        # (tests/unit/test_unregistered_table_1184.py).
        assert result == 1
        out = capsys.readouterr().out
        assert "across 1 repository(ies) (1 skipped, not registered: beta)" in out

    def test_scan_empty_mirror(self, tmp_path, capsys):
        """Scanning a mirror with no packs reports zero."""
        db_path = tmp_path / "catalog.db"
        mirror = tmp_path / "mirror" / "empty"
        mirror.mkdir(parents=True)
        (mirror / "data").mkdir()
        (mirror / "config").write_text("{}")
        (mirror / "keys").mkdir()
        (mirror / "index").mkdir()
        (mirror / "snapshots").mkdir()
        config_path = _write_config(tmp_path, db_path, {"empty": mirror})

        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "empty", "empty", str(mirror), "")
        conn.close()

        result = main(["--config", str(config_path), "--catalog", str(db_path), "scan"])
        assert result == 0
        out = capsys.readouterr().out
        assert "Packs on disk:  0" in out
        assert "Newly registered: 0" in out

    def test_scan_prints_total_summary(self, tmp_path, capsys):
        """Scan prints a total summary line across all repos."""
        db_path = tmp_path / "catalog.db"
        mirror = _make_mirror(tmp_path, "repo1", ["ff" * 32])
        config_path = _write_config(tmp_path, db_path, {"repo1": mirror})

        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "repo1", "repo1", str(mirror), "")
        conn.close()

        result = main(["--config", str(config_path), "--catalog", str(db_path), "scan"])
        assert result == 0
        out = capsys.readouterr().out
        assert "Total scanned:" in out
        assert "New packs registered: 1" in out
        assert "1 total" in out


class TestPruneSyncGuards:
    """BURN-09 guards — these scans pass --no-snapshots, so no rustic needed."""

    def test_partial_scan_does_not_mark_pruned(self, tmp_path, capsys, monkeypatch):
        """BURN-09: an unreadable data/XY subdir disables prune-sync.

        A transient permission/mount glitch yields a non-empty scan that
        is missing whole hash-prefix ranges — those packs must NOT be
        marked pruned.
        """
        db_path = tmp_path / "catalog.db"
        hashes = ["aa" * 32, "bb" * 32]
        mirror = _make_mirror(tmp_path, "family", hashes)
        config_path = _write_config(tmp_path, db_path, {"family": mirror})

        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "family", "family", str(mirror), "")
        conn.close()

        # First (complete) scan registers both packs.
        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots"]) == 0
        capsys.readouterr()

        # Second scan: the data/bb subdir raises PermissionError.
        import lcsas.packs.scanner as scanner_mod
        real_scandir = os.scandir

        def fake_scandir(path):
            if str(path).endswith(f"{os.sep}bb"):
                raise PermissionError("Permission denied")
            return real_scandir(path)

        monkeypatch.setattr(scanner_mod.os, "scandir", fake_scandir)
        # #1089 (owner 2026-12-08): an incomplete scan exits 75.
        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots"]) == 75
        monkeypatch.undo()

        got = capsys.readouterr()
        assert "INCOMPLETE" in got.err
        assert "prune-sync skipped" in got.err
        assert "The scan of family was incomplete" in got.err
        assert "Next: stage" not in got.out

        conn = get_connection(db_path)
        active = list_packs(conn, include_pruned=False)
        conn.close()
        assert len(active) == 2  # nothing was marked pruned

    def test_mass_prune_requires_confirmation(self, tmp_path, capsys):
        """BURN-09: pruning >max(10, 20% of active) needs --yes-prune."""
        db_path = tmp_path / "catalog.db"
        shas = [f"{i:064x}" for i in range(100)]
        # Mirror holds only 1 of the 100 known packs.
        mirror = _make_mirror(tmp_path, "family", [shas[0]])
        config_path = _write_config(tmp_path, db_path, {"family": mirror})

        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "family", "family", str(mirror), "")
        for sha in shas:
            register_pack(conn, sha256=sha, size_bytes=1024, repo_id="family")
        conn.close()

        # Without --yes-prune: refused, nothing pruned, and (#1089, owner
        # 2026-12-08) exit 75 with no "Next: stage" line.
        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots"]) == 75
        got = capsys.readouterr()
        assert "Refusing to mark 99/100" in got.err
        assert "--yes-prune" in got.err
        assert "were NOT recorded as pruned" in got.err
        assert "Next: stage" not in got.out

        conn = get_connection(db_path)
        assert len(list_packs(conn, include_pruned=False)) == 100
        conn.close()

        # With --yes-prune: the mass-prune is confirmed and applied.
        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots", "--yes-prune"]) == 0
        out = capsys.readouterr().out
        assert "Pruned packs:   99" in out

        conn = get_connection(db_path)
        active = list_packs(conn, include_pruned=False)
        conn.close()
        assert [p.sha256 for p in active] == [shas[0]]

    def test_unreadable_path_exits_75_under_no_prune_sync_too(
        self, tmp_path, capsys, monkeypatch,
    ):
        """#1089: the packs under an unreadable path are not registered,
        so the scan is incomplete whether or not prune sync runs."""
        db_path = tmp_path / "catalog.db"
        mirror = _make_mirror(tmp_path, "family", ["aa" * 32, "bb" * 32])
        config_path = _write_config(tmp_path, db_path, {"family": mirror})
        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "family", "family", str(mirror), "")
        conn.close()

        import lcsas.packs.scanner as scanner_mod
        real_scandir = os.scandir

        def fake_scandir(path):
            if str(path).endswith(f"{os.sep}bb"):
                raise PermissionError("Permission denied")
            return real_scandir(path)

        monkeypatch.setattr(scanner_mod.os, "scandir", fake_scandir)
        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots", "--no-prune-sync"]) == 75
        got = capsys.readouterr()
        assert "INCOMPLETE" in got.err
        assert "prune-sync skipped" not in got.err
        assert "Next: stage" not in got.out

    def test_unmounted_mirror_exits_75(self, tmp_path, capsys):
        """#1089: a mirror that shows no pack while the catalog knows
        packs of it is not mounted (or the path is wrong): exit 75."""
        db_path = tmp_path / "catalog.db"
        mirror = _make_mirror(tmp_path, "family", ["aa" * 32])
        config_path = _write_config(tmp_path, db_path, {"family": mirror})
        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "family", "family", str(mirror), "")
        conn.close()
        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots"]) == 0
        capsys.readouterr()

        shutil.rmtree(mirror / "data")  # what an unmounted share looks like
        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots"]) == 75
        got = capsys.readouterr()
        assert "The scan of family was incomplete" in got.err
        assert "Next: stage" not in got.out
        conn = get_connection(db_path)
        assert len(list_packs(conn, include_pruned=False)) == 1
        conn.close()

    def test_retired_set_with_its_mirror_gone_exits_0(self, tmp_path, capsys):
        """#1089: a retired set's mirror may be gone for good (stage
        exempts it too, #1051), so its scan must not exit 75 forever."""
        from lcsas.db.repos import set_repo_status

        db_path = tmp_path / "catalog.db"
        mirror = _make_mirror(tmp_path, "family", ["aa" * 32])
        config_path = _write_config(tmp_path, db_path, {"family": mirror})
        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "family", "family", str(mirror), "")
        conn.close()
        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots"]) == 0
        conn = get_connection(db_path)
        set_repo_status(conn, "family", "retired")
        conn.commit()
        conn.close()
        shutil.rmtree(mirror / "data")
        capsys.readouterr()
        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots"]) == 0
        assert "was incomplete" not in capsys.readouterr().err

    def test_damage_exit_1_wins_over_75(self, tmp_path, capsys, monkeypatch):
        """#1089: an exit-1 finding (here mirror damage, #947) is not
        hidden behind the "try again" 75."""
        db_path = tmp_path / "catalog.db"
        shas = [f"{i:064x}" for i in range(100)]
        mirror = _make_mirror(tmp_path, "family", [shas[0]])
        config_path = _write_config(tmp_path, db_path, {"family": mirror})
        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "family", "family", str(mirror), "")
        for sha in shas:
            register_pack(conn, sha256=sha, size_bytes=1024, repo_id="family")
        conn.close()

        # A refused mass prune plus mirror damage (an exit-1 finding,
        # #947) in one scan: one pack the index still lists.
        monkeypatch.setattr(
            "lcsas.packs.delta.DeltaAnalyzer.split_gone",
            staticmethod(lambda gone, live: (gone[:-1], gone[-1:])),
        )
        monkeypatch.setattr(
            "lcsas.packs.mirror_damage.damage_message",
            lambda repo, discs: f"Mirror of '{repo}' is damaged (test)",
        )
        monkeypatch.setattr(
            "lcsas.packs.mirror_damage.discs_holding", lambda conn, shas: {},
        )
        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots"]) == 1
        err = capsys.readouterr().err
        assert "Refusing to mark" in err
        assert "is damaged" in err

    def test_small_prune_still_automatic(self, tmp_path, capsys):
        """BURN-09: a small prune (≤ threshold) needs no confirmation."""
        db_path = tmp_path / "catalog.db"
        shas = [f"{i:064x}" for i in range(100)]
        # Mirror holds 98 of the 100 known packs (2 genuinely pruned).
        mirror = _make_mirror(tmp_path, "family", shas[:98])
        config_path = _write_config(tmp_path, db_path, {"family": mirror})

        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        register_repo(conn, "family", "family", str(mirror), "")
        for sha in shas:
            register_pack(conn, sha256=sha, size_bytes=1024, repo_id="family")
        conn.close()

        assert main(["--config", str(config_path), "--catalog", str(db_path),
                     "scan", "--no-snapshots"]) == 0
        got = capsys.readouterr()
        assert "Pruned packs:   2" in got.out
        assert "Refusing" not in got.err

        conn = get_connection(db_path)
        assert len(list_packs(conn, include_pruned=False)) == 98
        conn.close()


class TestPackUnprune:
    """BURN-09: 'lcsas pack unprune' — the recovery tool for mis-prunes."""

    def _db_with_pruned_packs(self, tmp_path, shas: list[str]):
        db_path = tmp_path / "catalog.db"
        main(["init", "--catalog", str(db_path)])
        conn = get_connection(db_path)
        create_all(conn)
        # #968: unprune checks the pack file is in the mirror.
        mirror = tmp_path / "mirror-family"
        register_repo(conn, "family", "family", str(mirror), "")
        for sha in shas:
            (mirror / "data" / sha[:2]).mkdir(parents=True, exist_ok=True)
            (mirror / "data" / sha[:2] / sha).write_bytes(b"pack")
            p = register_pack(conn, sha256=sha, size_bytes=1024, repo_id="family")
            mark_pruned(conn, p.pack_id)
        conn.close()
        return db_path

    def test_unprune_restores_pack(self, tmp_path, capsys):
        sha = "ab" * 32
        db_path = self._db_with_pruned_packs(tmp_path, [sha])

        rc = main(["--catalog", str(db_path), "pack", "unprune", sha[:12]])
        assert rc == 0
        out = capsys.readouterr().out
        assert "restored to the active pool" in out

        conn = get_connection(db_path)
        active = list_packs(conn, include_pruned=False)
        conn.close()
        assert [p.sha256 for p in active] == [sha]

    def test_unprune_ambiguous_prefix_refused(self, tmp_path, capsys):
        sha_a = "ab" + "11" * 31
        sha_b = "ab" + "22" * 31
        db_path = self._db_with_pruned_packs(tmp_path, [sha_a, sha_b])

        rc = main(["--catalog", str(db_path), "pack", "unprune", "ab"])
        assert rc == 1
        err = capsys.readouterr().err
        assert "ambiguous" in err

        conn = get_connection(db_path)
        active = list_packs(conn, include_pruned=False)
        conn.close()
        assert active == []  # both still pruned

    def test_unprune_no_match(self, tmp_path, capsys):
        db_path = self._db_with_pruned_packs(tmp_path, ["cd" * 32])

        rc = main(["--catalog", str(db_path), "pack", "unprune", "ff" * 32])
        assert rc == 1
        err = capsys.readouterr().err
        assert "No pack matches" in err


def _write_config_comp(tmp_path: Path, extra: str = "") -> Path:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    mirror = tmp_path / "mirror"
    mirror.mkdir(exist_ok=True)
    db = tmp_path / "catalog.db"
    cfg = tmp_path / "lcsas.toml"
    cfg.write_text(f"""
[paths]
mirror_base = "{mirror}"
staging = "{staging}"
catalog = "{db}"

[defaults]
media_type = "TEST_TINY"
metadata_reserve_mb = 0
{extra}
""")
    return cfg


class TestCmdScanFromConfig:
    def test_scan_registers_new_packs(self, tmp_path, capsys):
        """Scan with mock filesystem registers packs."""
        cfg = _write_config_comp(tmp_path)
        db = tmp_path / "catalog.db"

        # Pre-init DB + register a repo
        conn = get_connection(db)
        create_all(conn)
        register_repo(conn, "family", "family", str(tmp_path / "mirror"), "")
        conn.close()

        # Create fake pack files in mirror
        data_dir = tmp_path / "mirror" / "data"
        data_dir.mkdir(parents=True)
        fake_sha = "aa" * 32
        (data_dir / fake_sha).write_bytes(b"x" * 100)

        result = main(["--config", str(cfg), "scan", "--no-snapshots"])
        assert result == 0
        out = capsys.readouterr().out
        assert "Total scanned:" in out

    def test_scan_unknown_repo_warning(self, tmp_path, capsys):
        """Scanning an unknown repo name is an error, not a crash (#516: it
        used to exit 0 after scanning nothing)."""
        cfg = _write_config_comp(tmp_path)
        db = tmp_path / "catalog.db"
        conn = get_connection(db)
        create_all(conn)
        conn.close()

        result = main([
            "--config", str(cfg), "scan", "--repo", "nonexistent",
            "--no-snapshots",
        ])
        assert result == 1
        err = capsys.readouterr().err
        assert "not found in config" in err
        assert "Configured repositories:" in err


# ---------------------------------------------------------------------------
# Gap tests for ``lcsas scan`` and the pack-registration internals (issue #517).
#
# Pins behaviour that ``docs/workflows/backup-and-scan.md`` lists as untested:
#
# * ``--no-prune-sync`` really skips prune detection (the detector is never
#   consulted and the mass-prune guard never fires);
# * ``--no-snapshots`` really skips the snapshot block (no rustic version
#   check, no runner, existing ``snapshots`` rows untouched) -- with a control
#   run proving the patched seams are live;
# * the >900-item SQLite-variable batching in ``DeltaAnalyzer``,
#   ``bulk_register``, ``bulk_mark_pruned`` and the restore queries.  Modern
#   SQLite allows 32 766 variables, so an *unbatched* 1 000-placeholder query
#   would still succeed and a naive test would pass vacuously; the
#   ``sqlite_999_vars`` fixture lowers the connection limit to the classic 999
#   so removing the batching makes these tests fail loudly;
# * the ``bulk_register`` size-mismatch warning.
#
# No real rustic binary is needed: the snapshot seams are patched.
# ---------------------------------------------------------------------------


def _sha(i: int) -> str:
    return f"{i:064x}"


def _make_mirror_scan(tmp_path: Path, repo_name: str, pack_hashes: list[str],
                 pack_size: int = 64) -> Path:
    """Create a fake Rustic mirror with pack files in two-level layout."""
    mirror = tmp_path / "mirror" / repo_name
    data_dir = mirror / "data"
    for sha in pack_hashes:
        prefix_dir = data_dir / sha[:2]
        prefix_dir.mkdir(parents=True, exist_ok=True)
        (prefix_dir / sha).write_bytes(b"x" * pack_size)
    (mirror / "config").write_text("{}")
    for sub in ("keys", "index", "snapshots"):
        (mirror / sub).mkdir(exist_ok=True)
    return mirror


def _write_config_scan(tmp_path: Path, db_path: Path, repos: dict[str, Path],
                  password_files: dict[str, Path] | None = None) -> Path:
    config_path = tmp_path / "config.toml"
    repo_blocks = ""
    for name, mirror_path in repos.items():
        repo_blocks += f'\n[repos.{name}]\nmirror_path = "{mirror_path}"\n'
        if password_files and name in password_files:
            repo_blocks += f'password_file = "{password_files[name]}"\n'
    config_path.write_text(
        f'[paths]\nmirror_base = "{tmp_path / "mirror"}"\n'
        f'staging = "{tmp_path / "staging"}"\n'
        f'catalog = "{db_path}"\n'
        "\n[defaults]\n"
        'media_type = "TEST_TINY"\n'
        "ecc_redundancy_pct = 0\n"
        'location = "Home_Shelf"\n'
        'optical_device = "/dev/null"\n'
        'label_prefix = "TEST"\n'
        "metadata_reserve_mb = 0\n"
        f"{repo_blocks}"
    )
    return config_path


class _Env:
    """A configured catalog + mirror for one repo called ``family``."""

    def __init__(self, tmp_path: Path, on_disk: list[str],
                 known_in_db: list[str] | None = None, *, with_password: bool = False) -> None:
        self.db_path = tmp_path / "catalog.db"
        self.mirror = _make_mirror_scan(tmp_path, "family", on_disk)
        self.password_file: Path | None = None
        if with_password:
            self.password_file = tmp_path / "family.pw"
            self.password_file.write_text("hunter2\n")
        self.config = _write_config_scan(
            tmp_path, self.db_path, {"family": self.mirror},
            {"family": self.password_file} if self.password_file else None,
        )
        main(["init", "--catalog", str(self.db_path)])
        conn = get_connection(self.db_path)
        create_all(conn)
        register_repo(conn, "family", "family", str(self.mirror), "")
        for sha in known_in_db or []:
            register_pack(conn, sha256=sha, size_bytes=1024, repo_id="family")
        conn.close()

    def scan(self, *flags: str) -> int:
        return main(["--config", str(self.config), "--catalog", str(self.db_path),
                     "scan", *flags])

    def active_packs(self) -> list:
        conn = get_connection(self.db_path)
        try:
            return list_packs(conn, include_pruned=False)
        finally:
            conn.close()

    def snapshots(self) -> list:
        conn = get_connection(self.db_path)
        try:
            return list_snapshots(conn)
        finally:
            conn.close()


class TestNoPruneSync:
    """``--no-prune-sync`` skips the whole prune-reconciliation block."""

    def test_flag_keeps_packs_missing_from_mirror_active(self, tmp_path, capsys):
        shas = [_sha(i) for i in range(100)]
        env = _Env(tmp_path, on_disk=shas[:98], known_in_db=shas)  # 2 "pruned"

        assert env.scan("--no-snapshots", "--no-prune-sync") == 0

        got = capsys.readouterr()
        assert "Pruned packs" not in got.out
        assert "Refusing" not in got.err
        assert len(env.active_packs()) == 100  # nothing flipped to is_pruned

    def test_control_same_setup_without_flag_does_prune(self, tmp_path, capsys):
        """Proves the setup above would prune -- so the flag is what stopped it."""
        shas = [_sha(i) for i in range(100)]
        env = _Env(tmp_path, on_disk=shas[:98], known_in_db=shas)

        assert env.scan("--no-snapshots") == 0

        assert "Pruned packs:   2" in capsys.readouterr().out
        assert len(env.active_packs()) == 98

    def test_flag_means_detect_pruned_is_never_consulted(self, tmp_path):
        shas = [_sha(i) for i in range(20)]
        env = _Env(tmp_path, on_disk=shas[:19], known_in_db=shas)

        real = DeltaAnalyzer.detect_pruned
        with patch.object(DeltaAnalyzer, "detect_pruned", autospec=True,
                          side_effect=real) as spy:
            assert env.scan("--no-snapshots", "--no-prune-sync") == 0
            assert spy.call_count == 0

            assert env.scan("--no-snapshots") == 0  # control: not skipped
            assert spy.call_count == 1

    def test_flag_bypasses_the_mass_prune_guard_too(self, tmp_path, capsys):
        """With the block skipped there is no 'Refusing ...' warning either, and
        --yes-prune cannot resurrect it: the skip wins over the confirmation."""
        shas = [_sha(i) for i in range(100)]
        env = _Env(tmp_path, on_disk=shas[:1], known_in_db=shas)  # 99% "pruned"

        assert env.scan("--no-snapshots", "--no-prune-sync") == 0
        err = capsys.readouterr().err
        assert "Refusing" not in err
        assert len(env.active_packs()) == 100

        assert env.scan("--no-snapshots", "--no-prune-sync", "--yes-prune") == 0
        assert "Pruned packs" not in capsys.readouterr().out
        assert len(env.active_packs()) == 100

    def test_flag_still_registers_new_packs(self, tmp_path, capsys):
        known = [_sha(i) for i in range(5)]
        fresh = [_sha(100), _sha(101), _sha(102)]
        env = _Env(tmp_path, on_disk=fresh, known_in_db=known)  # known all "gone"

        assert env.scan("--no-snapshots", "--no-prune-sync") == 0

        assert "Newly registered: 3" in capsys.readouterr().out
        assert len(env.active_packs()) == len(known) + len(fresh)


_SEAMS = {
    "runner": "lcsas.rustic.wrapper.SubprocessRusticRunner",
    "version": "lcsas.utils.subprocess.check_binary_version",
}


class TestNoSnapshots:
    """``--no-snapshots`` skips rustic entirely.

    ``password_file`` is configured (and exists) in every test here: without
    one the snapshot loop would skip the repo anyway and "rustic not called"
    would be vacuous.  The control test proves the seams are live.
    """

    def test_control_without_flag_checks_version_and_lists_snapshots(self, tmp_path, capsys):
        env = _Env(tmp_path, on_disk=[_sha(1)], with_password=True)
        snap = SnapshotInfo(
            snapshot_id="a" * 8, timestamp="2026-01-02T03:04:05Z",
            hostname="nas", paths=["/data"], tags=["weekly"],
        )
        with patch(_SEAMS["runner"]) as runner_cls, patch(_SEAMS["version"]) as check:
            runner_cls.return_value.snapshots.return_value = [snap]
            assert env.scan() == 0

        check.assert_called_once()
        assert check.call_args.args[0] == "rustic"
        runner_cls.return_value.snapshots.assert_called_once_with(
            repo_path=env.mirror, password_file=env.password_file,
        )
        # cmd_scan persisted what the runner returned.
        rows = env.snapshots()
        assert [r.snapshot_id for r in rows] == ["a" * 8]
        assert rows[0].repo_id == "family"
        assert rows[0].hostname == "nas"
        assert json.loads(rows[0].paths) == ["/data"]
        assert json.loads(rows[0].tags) == ["weekly"]
        assert "Snapshots persisted: 1" in capsys.readouterr().out

    def test_flag_never_touches_rustic(self, tmp_path, capsys):
        env = _Env(tmp_path, on_disk=[_sha(1), _sha(2)], with_password=True)
        with patch(_SEAMS["runner"]) as runner_cls, patch(_SEAMS["version"]) as check:
            assert env.scan("--no-snapshots") == 0

        check.assert_not_called()
        runner_cls.assert_not_called()  # not even constructed
        out = capsys.readouterr().out
        assert "Snapshots persisted" not in out
        assert "Newly registered: 2" in out  # the pack scan itself still ran

    def test_flag_leaves_existing_snapshot_rows_untouched(self, tmp_path):
        env = _Env(tmp_path, on_disk=[_sha(1)], with_password=True)
        conn = get_connection(env.db_path)
        add_snapshot(conn, "old12345", "family", hostname="oldhost",
                        timestamp="2020-01-01T00:00:00Z", paths='["/old"]', tags="[]")
        conn.close()
        before = [(s.snapshot_id, s.hostname, s.timestamp, s.paths) for s in env.snapshots()]
        assert before  # sanity: something to preserve

        with patch(_SEAMS["runner"]) as runner_cls, patch(_SEAMS["version"]):
            # If the snapshot block ran it would rewrite 'old12345' (INSERT OR
            # REPLACE) and add 'new67890'; the flag must keep both from happening.
            runner_cls.return_value.snapshots.return_value = [
                SnapshotInfo("old12345", "2026-06-06T00:00:00Z", "NEWHOST", ["/new"], []),
                SnapshotInfo("new67890", "2026-06-07T00:00:00Z", "NEWHOST", ["/new"], []),
            ]
            assert env.scan("--no-snapshots") == 0

        after = [(s.snapshot_id, s.hostname, s.timestamp, s.paths) for s in env.snapshots()]
        assert after == before

    def test_flag_works_when_rustic_check_would_fail(self, tmp_path):
        """The docs promise ``scan --no-snapshots`` works with no rustic installed."""
        env = _Env(tmp_path, on_disk=[_sha(1)], with_password=True)
        with patch(_SEAMS["version"], side_effect=BinaryError("rustic not found")) as check:
            assert env.scan("--no-snapshots") == 0
        check.assert_not_called()

    def test_rustic_version_check_failure_aborts_scan_with_rc1(self, tmp_path, capsys):
        env = _Env(tmp_path, on_disk=[_sha(1)], with_password=True)
        with patch(_SEAMS["runner"]) as runner_cls,\
                patch(_SEAMS["version"], side_effect=BinaryError("rustic 0.8.0 is too old")):
            assert env.scan() == 1

        runner_cls.assert_not_called()
        assert "rustic 0.8.0 is too old" in capsys.readouterr().err
        assert env.snapshots() == []

    def test_repo_without_password_file_is_skipped_even_without_flag(self, tmp_path):
        """Why the other tests configure a password file: with none, the loop
        never calls the runner and the flag would be unobservable."""
        env = _Env(tmp_path, on_disk=[_sha(1)], with_password=False)
        with patch(_SEAMS["runner"]) as runner_cls, patch(_SEAMS["version"]):
            assert env.scan() == 0
        runner_cls.return_value.snapshots.assert_not_called()


@pytest.fixture
def sqlite_999_vars(monkeypatch):
    """Make every new sqlite3 connection enforce the classic 999-variable cap.

    Without this, SQLite >= 3.32 accepts 32 766 variables and the batching
    code is never *required* for correctness at test sizes.  The fixture
    proves the cap is live before yielding, so it can never go vacuous.
    """
    real_connect = sqlite3.connect

    def limited_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        return conn

    monkeypatch.setattr(sqlite3, "connect", limited_connect)

    probe = sqlite3.connect(":memory:")
    try:
        placeholders = ",".join("?" * 1000)
        with pytest.raises(sqlite3.OperationalError, match="too many SQL variables"):
            probe.execute(f"SELECT 1 WHERE 1 IN ({placeholders})", list(range(1000)))
    finally:
        probe.close()
    yield


@pytest.fixture
def db(sqlite_999_vars):
    conn = get_memory_connection()
    create_all(conn)
    register_repo(conn, "r1", "r1", "/mirror/r1")
    yield conn
    conn.close()


# Boundaries around _SQLITE_BATCH == 900, plus multi-batch sizes.
_SIZES = [899, 900, 901, 1800, 1801, 2500]


class TestBatchingBeyond900:
    @pytest.mark.parametrize("n", _SIZES)
    def test_delta_register_new_packs_registers_every_pack(self, db, n):
        scanned = {_sha(i): 100 + i for i in range(n)}
        new = DeltaAnalyzer(db, scanned, "r1").register_new_packs()

        assert [p.sha256 for p in new] == list(scanned)  # all of them, in order
        assert db.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == n
        # Sizes survived the round trip batch by batch.
        assert {p.sha256: p.size_bytes for p in new} == scanned

    @pytest.mark.parametrize("n", [901, 2500])
    def test_delta_second_pass_filters_existing_across_batches(self, db, n):
        scanned = {_sha(i): 100 for i in range(n)}
        assert len(DeltaAnalyzer(db, scanned, "r1").register_new_packs()) == n
        assert DeltaAnalyzer(db, scanned, "r1").register_new_packs() == []

    def test_delta_registers_only_the_unknown_ones_in_a_big_scan(self, db):
        n = 1801
        scanned = {_sha(i): 100 for i in range(n)}
        for i in range(0, n, 2):  # every other pack already known, spans all batches
            register_pack(db, sha256=_sha(i), size_bytes=100, repo_id="r1")

        new = DeltaAnalyzer(db, scanned, "r1").register_new_packs()

        assert [p.sha256 for p in new] == [_sha(i) for i in range(1, n, 2)]
        assert db.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == n

    @pytest.mark.parametrize("n", _SIZES)
    def test_bulk_register_returns_every_pack_in_input_order(self, db, n):
        packs = [(_sha(i), 10 + i, "r1") for i in range(n)]
        result = bulk_register(db, packs)
        assert [p.sha256 for p in result] == [t[0] for t in packs]
        assert [p.size_bytes for p in result] == [t[1] for t in packs]

    @pytest.mark.parametrize("n", _SIZES)
    def test_bulk_mark_pruned_updates_every_pack(self, db, n):
        packs = bulk_register(db, [(_sha(i), 10, "r1") for i in range(n)])

        updated = bulk_mark_pruned(db, [p.pack_id for p in packs])

        assert updated == n
        assert list_packs(db, repo_id="r1", include_pruned=False) == []
        assert len(list_packs(db, repo_id="r1", include_pruned=True)) == n

    def test_get_missing_packs_batches_its_lookups(self, db):
        n = 1801
        packs = bulk_register(db, [(_sha(i), 10, "r1") for i in range(n)])
        vol = create_volume(db, "VOL_1", "u1", "TEST_TINY", 1_000_000, "Home", "VERIFIED")
        # The first 1000 packs are on an active volume; the rest are catalogued
        # but unassigned.  Plus 5 shas the catalog has never heard of.
        bulk_link_packs(db, vol.volume_id, [p.pack_id for p in packs[:1000]])
        unknown = [_sha(10_000 + i) for i in range(5)]

        missing = get_missing_packs(db, [p.sha256 for p in packs] + unknown)

        assert sorted(missing) == sorted([p.sha256 for p in packs[1000:]] + unknown)

    def test_the_pick_list_batches_its_lookups(self, db):
        n = 1801
        packs = bulk_register(db, [(_sha(i), 10, "r1") for i in range(n)])
        v1 = create_volume(db, "VOL_1", "u1", "TEST_TINY", 1_000_000, "Home", "VERIFIED")
        v2 = create_volume(db, "VOL_2", "u2", "TEST_TINY", 1_000_000, "Home", "VERIFIED")
        bulk_link_packs(db, v1.volume_id, [p.pack_id for p in packs[:1200]])
        bulk_link_packs(db, v2.volume_id, [p.pack_id for p in packs[1200:]])

        pick = packs_by_disc(db, [p.sha256 for p in packs])

        assert set(pick) == {"VOL_1", "VOL_2"}
        assert len(pick["VOL_1"]) == 1200
        assert len(pick["VOL_2"]) == n - 1200
        assert {p.sha256 for v in pick.values() for p in v} == {p.sha256 for p in packs}

    def test_cli_scan_of_1000_packs_registers_then_prunes_them_all(
        self, tmp_path, capsys, sqlite_999_vars
    ):
        """End to end through ``lcsas scan`` on a connection capped at 999
        variables: registration (delta + bulk_register batches), then a
        confirmed mass-prune of 950 packs (bulk_mark_pruned across two batches)."""
        shas = [_sha(i) for i in range(1000)]
        env = _Env(tmp_path, on_disk=shas)

        assert env.scan("--no-snapshots") == 0
        out = capsys.readouterr().out
        assert "Newly registered: 1000" in out
        assert len(env.active_packs()) == 1000

        # 950 packs vanish from the mirror; 50 remain.
        for sha in shas[:950]:
            (env.mirror / "data" / sha[:2] / sha).unlink()
        assert env.scan("--no-snapshots", "--yes-prune") == 0
        out = capsys.readouterr().out
        assert "Pruned packs:   950" in out
        assert sorted(p.sha256 for p in env.active_packs()) == shas[950:]


def _mismatch_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and "size mismatch" in r.getMessage()]


class TestBulkRegisterSizeMismatch:
    def test_warns_and_keeps_the_original_size(self, memory_db, caplog):
        sha = "ab" * 32
        register_pack(memory_db, sha256=sha, size_bytes=1024, repo_id="_test")

        with caplog.at_level(logging.WARNING, logger="lcsas"):
            result = bulk_register(memory_db, [(sha, 2048, "_test")])

        hits = _mismatch_records(caplog)
        assert len(hits) == 1
        msg = hits[0].getMessage()
        assert sha[:16] in msg
        assert "catalog has 1024 bytes" in msg
        assert "found 2048 bytes" in msg
        # The catalog trusts the first-recorded size (documented, intentional).
        assert [p.size_bytes for p in result] == [1024]
        row = memory_db.execute("SELECT size_bytes FROM packs WHERE sha256 = ?",
                                (sha,)).fetchone()
        assert row["size_bytes"] == 1024

    def test_matching_size_is_silent(self, memory_db, caplog):
        sha = "cd" * 32
        register_pack(memory_db, sha256=sha, size_bytes=1024, repo_id="_test")

        with caplog.at_level(logging.WARNING, logger="lcsas"):
            bulk_register(memory_db, [(sha, 1024, "_test")])

        assert _mismatch_records(caplog) == []

    def test_brand_new_pack_is_silent(self, memory_db, caplog):
        with caplog.at_level(logging.WARNING, logger="lcsas"):
            bulk_register(memory_db, [("ef" * 32, 7, "_test")])
        assert _mismatch_records(caplog) == []

    def test_only_the_mismatching_pack_is_reported(self, memory_db, caplog):
        good, bad = "11" * 32, "22" * 32
        register_pack(memory_db, sha256=good, size_bytes=100, repo_id="_test")
        register_pack(memory_db, sha256=bad, size_bytes=200, repo_id="_test")

        with caplog.at_level(logging.WARNING, logger="lcsas"):
            bulk_register(memory_db, [(good, 100, "_test"), (bad, 999, "_test")])

        hits = _mismatch_records(caplog)
        assert len(hits) == 1
        assert bad[:16] in hits[0].getMessage()

    def test_mismatch_is_detected_in_a_later_batch(self, db, caplog):
        """A mismatching pack at index 950 sits in the second 900-batch."""
        register_pack(db, sha256=_sha(950), size_bytes=111, repo_id="r1")
        packs = [(_sha(i), 111 if i == 950 else 5, "r1") for i in range(1000)]
        packs[950] = (_sha(950), 222, "r1")  # disagrees with the stored 111

        with caplog.at_level(logging.WARNING, logger="lcsas"):
            result = bulk_register(db, packs)

        assert len(result) == 1000
        hits = _mismatch_records(caplog)
        assert len(hits) == 1
        assert _sha(950)[:16] in hits[0].getMessage()

    def test_rescan_after_mirror_pack_changed_size_warns(self, tmp_path, capsys):
        sha = _sha(7)
        env = _Env(tmp_path, on_disk=[sha])
        assert env.scan("--no-snapshots") == 0
        capsys.readouterr()

        # Same content-addressed name, different length: mirror corruption.
        (env.mirror / "data" / sha[:2] / sha).write_bytes(b"y" * 7)
        assert env.scan("--no-snapshots") == 0

        err = capsys.readouterr().err
        assert "size mismatch" in err
        assert sha[:16] in err
        assert err.count("size mismatch") == 1

    def test_rescan_with_unchanged_sizes_does_not_warn(self, tmp_path, capsys):
        env = _Env(tmp_path, on_disk=[_sha(7), _sha(8)])
        assert env.scan("--no-snapshots") == 0
        assert env.scan("--no-snapshots") == 0

        assert "size mismatch" not in capsys.readouterr().err


class TestForgottenSnapshots:
    """#824: a scan reconciles snapshot rows with rustic's listing.

    A snapshot removed by ``rustic forget`` loses its row unless a disc
    may still hold its file; then the row is kept and says so.
    """

    OLD = SnapshotInfo("old11111", "2026-01-02T03:04:05+02:00", "nas", ["/d"], [])
    KEPT = SnapshotInfo("kept2222", "2026-02-02T03:04:05Z", "nas", ["/d"], [])

    def _env(self, tmp_path: Path) -> _Env:
        env = _Env(tmp_path, on_disk=[_sha(1)], with_password=True)
        assert self._scan(env, [self.OLD, self.KEPT]) == 0
        return env

    @staticmethod
    def _scan(env: _Env, listing, *flags: str) -> int:
        with patch(_SEAMS["runner"]) as runner_cls, patch(_SEAMS["version"]):
            if isinstance(listing, Exception):
                runner_cls.return_value.snapshots.side_effect = listing
            else:
                runner_cls.return_value.snapshots.return_value = listing
            return env.scan(*flags)

    @staticmethod
    def _rows(env: _Env) -> dict[str, str]:
        conn = get_connection(env.db_path)
        try:
            return {
                r[0]: r[1] for r in conn.execute(
                    "SELECT snapshot_id, description FROM snapshots"
                )
            }
        finally:
            conn.close()

    @staticmethod
    def _add_volume(env: _Env, created_at: str, status: str = "VERIFIED") -> None:
        conn = get_connection(env.db_path)
        vol = create_volume(conn, "TEST_TINY_2026_0001", "uuid-v1", "TEST_TINY",
                            1_000_000, "Home_Shelf", status)
        conn.execute("UPDATE volumes SET created_at = ? WHERE volume_id = ?",
                     (created_at, vol.volume_id))
        conn.commit()
        conn.close()

    def test_forgotten_snapshot_on_no_disc_is_removed(self, tmp_path, capsys):
        env = self._env(tmp_path)
        assert set(self._rows(env)) == {"old11111", "kept2222"}

        assert self._scan(env, [self.KEPT]) == 0

        assert self._rows(env) == {"kept2222": ""}
        assert "removed 1 snapshot row(s) no longer in the mirror" in (
            capsys.readouterr().out
        )

    def test_a_mirror_put_back_from_an_older_copy_is_named(
        self, tmp_path, capsys,
    ):
        """#1218: at each scan, until a newer backup is there."""
        env = self._env(tmp_path)
        self._add_volume(env, "2036-03-01 00:00:00")
        conn = get_connection(env.db_path)
        (newest, other) = (r[0] for r in conn.execute(
            "SELECT snapshot_id FROM snapshots "
            "ORDER BY julianday(timestamp) DESC"))
        conn.close()
        assert (newest, other) == ("kept2222", "old11111")
        capsys.readouterr()  # the setup's scan
        for _ in range(2):
            assert self._scan(env, [self.OLD]) == 0
            got = capsys.readouterr()
            assert "(snapshot kept2222 of 2026-02-02)" in got.err
            assert "Was the mirror put back from an older copy?" in got.err
            assert "Next: stage" not in got.out  # a backup comes first
        # The same backup under a new ID (rustic tag), before and after
        # the old ID by name; then a newer backup.
        for sid, time in (("aaaa3333", self.KEPT.timestamp),
                          ("zzzz4444", self.KEPT.timestamp),
                          ("newer555", "2026-02-03T03:04:05Z")):
            again = SnapshotInfo(sid, time, "nas", ["/d"], [])
            assert self._scan(env, [self.OLD, again]) == 0
            got = capsys.readouterr()
            assert "put back" not in got.err
            assert "Next: stage" in got.out

    def test_a_retired_repository_asks_for_no_backup(self, tmp_path, capsys):
        env = self._env(tmp_path)
        self._add_volume(env, "2036-03-01 00:00:00")
        conn = get_connection(env.db_path)
        conn.execute("UPDATE repositories SET status = 'retired'")
        conn.commit()
        conn.close()
        capsys.readouterr()
        self._scan(env, [self.OLD])
        assert "put back" not in capsys.readouterr().err

    def test_forgotten_snapshot_a_disc_may_hold_is_kept_and_noted(
        self, tmp_path, capsys,
    ):
        env = self._env(tmp_path)
        # A volume staged after the snapshot was taken: its disc may hold
        # the snapshot file.
        self._add_volume(env, "2026-03-01 00:00:00")

        assert self._scan(env, [self.KEPT]) == 0

        rows = self._rows(env)
        assert set(rows) == {"old11111", "kept2222"}
        assert rows["old11111"].startswith("LCSAS: not in the mirror since ")
        assert "disc" in rows["old11111"]
        assert rows["kept2222"] == ""
        assert "their catalog rows now say so" in capsys.readouterr().out
        # Readers that hand snapshots to rustic leave the noted row out.
        conn = get_connection(env.db_path)
        assert [s.snapshot_id for s in list_snapshots(conn)] == ["kept2222"]
        assert {s.snapshot_id for s in list_snapshots(
            conn, include_forgotten=True)} == {"old11111", "kept2222"}
        conn.close()

        # A second scan keeps the note as it is.
        note = rows["old11111"]
        assert self._scan(env, [self.KEPT]) == 0
        assert self._rows(env)["old11111"] == note

    def test_snapshot_newer_than_every_disc_is_removed(self, tmp_path):
        env = self._env(tmp_path)
        # The only volume predates both snapshots (by instant: 01:04 UTC
        # on 2 January is after 00:00 UTC).
        self._add_volume(env, "2026-01-02 01:00:00")

        assert self._scan(env, []) == 0  # empty listing: left as is
        assert set(self._rows(env)) == {"old11111", "kept2222"}

        assert self._scan(env, [self.KEPT]) == 0
        assert self._rows(env) == {"kept2222": ""}

    def test_destroyed_volume_holds_nothing(self, tmp_path):
        env = self._env(tmp_path)
        self._add_volume(env, "2026-03-01 00:00:00", status="DESTROYED")

        assert self._scan(env, [self.KEPT]) == 0
        assert self._rows(env) == {"kept2222": ""}

    def test_unreadable_time_is_kept_when_a_disc_exists(self, tmp_path):
        env = _Env(tmp_path, on_disk=[_sha(1)], with_password=True)
        odd = SnapshotInfo("odd33333", "not a time", "nas", [], [])
        assert self._scan(env, [odd, self.KEPT]) == 0
        self._add_volume(env, "2026-03-01 00:00:00")

        assert self._scan(env, [self.KEPT]) == 0
        assert self._rows(env)["odd33333"].startswith("LCSAS: not in the mirror")

    def test_snapshot_that_comes_back_loses_the_note(self, tmp_path):
        env = self._env(tmp_path)
        self._add_volume(env, "2026-03-01 00:00:00")
        assert self._scan(env, [self.KEPT]) == 0
        assert self._rows(env)["old11111"] != ""

        assert self._scan(env, [self.OLD, self.KEPT]) == 0
        assert self._rows(env) == {"old11111": "", "kept2222": ""}

    def test_rows_untouched_when_listing_fails(self, tmp_path):
        env = self._env(tmp_path)
        # #968: a failed listing makes the scan exit non-zero.
        assert self._scan(env, RuntimeError("mirror unreadable")) == 1
        assert set(self._rows(env)) == {"old11111", "kept2222"}

    def test_rows_untouched_on_empty_listing(self, tmp_path, capsys):
        env = self._env(tmp_path)
        capsys.readouterr()
        assert self._scan(env, []) == 0
        assert set(self._rows(env)) == {"old11111", "kept2222"}
        assert "rustic listed no snapshots" in capsys.readouterr().err

    def test_rows_untouched_with_no_snapshots_flag(self, tmp_path):
        env = self._env(tmp_path)
        assert self._scan(env, [self.KEPT], "--no-snapshots") == 0
        assert set(self._rows(env)) == {"old11111", "kept2222"}

    def test_rows_untouched_without_password_file(self, tmp_path):
        env = self._env(tmp_path)
        env.config = _write_config_scan(
            tmp_path, env.db_path, {"family": env.mirror}, None,
        )
        assert self._scan(env, [self.KEPT]) == 0
        assert set(self._rows(env)) == {"old11111", "kept2222"}

    def test_rows_of_a_repo_outside_the_filter_are_untouched(self, tmp_path):
        """--repo work: the family listing is not taken, so family rows stay."""
        env = self._env(tmp_path)
        work_mirror = _make_mirror_scan(tmp_path, "work", [_sha(2)])
        work_pw = tmp_path / "work.pw"
        work_pw.write_text("pw\n")
        env.config = _write_config_scan(
            tmp_path, env.db_path,
            {"family": env.mirror, "work": work_mirror},
            {"family": env.password_file, "work": work_pw},
        )
        conn = get_connection(env.db_path)
        register_repo(conn, "work", "work", str(work_mirror), "")
        conn.close()

        # The runner lists only KEPT for any repository: had the family
        # listing been taken, old11111 would be removed (no volumes).
        assert self._scan(env, [self.KEPT], "--repo", "work") == 0
        assert {"old11111", "kept2222"} <= set(self._rows(env))
        conn = get_connection(env.db_path)
        owners = {r[0] for r in conn.execute(
            "SELECT repo_id FROM snapshots WHERE snapshot_id = 'old11111'")}
        conn.close()
        assert owners == {"family"}
