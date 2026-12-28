"""Tests for the 'lcsas restore from-disc' CLI command.

Since #948 the command is a front for the Python reader (tier 3):
these tests check what it hands the reader and how it reads the
disc catalog (read-only).  The restore itself, from real discs, is
in tests/integration/test_owner_restore_commands.py.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.cli.main import build_parser, cmd_restore_from_disc
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_disc_args(**kwargs) -> argparse.Namespace:
    """Build a Namespace mimicking parsed 'restore from-disc' args."""
    defaults = {
        "command": "restore",
        "restore_command": "from-disc",
        "disc": Path("/mnt/disc1"),
        "restore_folder": Path("/tmp/restored"),
        "password_file": Path("/home/user/secret.key"),
        "repo": None,
        "snapshot": "latest",
        "volume_dir": None,
        "catalog": None,
        "cache_dir": None,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


def _write_catalog(path: Path, repo_name: str = "family") -> None:
    """Write a minimal catalog.db to *path* with one repository."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    create_all(conn)
    register_repo(conn, repo_name, repo_name, f"/mnt/mirror/{repo_name}", "")
    conn.commit()
    conn.close()


def _write_disc_metadata(meta_dir: Path) -> None:
    """Create the index/snapshots/keys subtree of a repository on a disc.

    Contents are irrelevant when the Python reader is faked; a snapshot
    file must exist (the command refuses a disc with none).
    """
    for sub in ("index", "snapshots", "keys"):
        (meta_dir / sub).mkdir(parents=True, exist_ok=True)
        (meta_dir / sub / ".keep").write_bytes(b"")
    (meta_dir / "config").write_bytes(b"repo-config")


def _password(tmp_path: Path) -> Path:
    pw = tmp_path / "secret.key"
    pw.write_text("password\n")
    return pw


def _disc(tmp_path: Path, repo_name: str = "family") -> Path:
    """A disc tree: catalog.db, data/, metadata/<repo>/ with a snapshot."""
    disc = tmp_path / "disc"
    (disc / "data").mkdir(parents=True)
    _write_catalog(disc / "catalog.db", repo_name=repo_name)
    _write_disc_metadata(disc / "metadata" / repo_name)
    return disc


def _run_reader(
    args: argparse.Namespace,
    *,
    tty: bool = False,
    side_effect: BaseException | None = None,
    failures: int = 0,
    walk_started: bool = False,
) -> tuple[int, MagicMock, MagicMock]:
    """Run the command with the Python reader replaced.

    Returns (exit code, the reader class mock, the reader instance).
    The reader itself is tested against real repositories and real
    discs in tests/integration/test_owner_restore_commands.py.
    """
    restorer = MagicMock()
    restorer.failures = failures
    restorer.walk_started = walk_started
    restorer.restore.side_effect = side_effect
    with (
        patch("lcsas.restore.restic_fallback.PurePythonRestorer",
              return_value=restorer) as reader_cls,
        patch("sys.stdin") as stdin,
    ):
        stdin.isatty.return_value = tty
        rc = cmd_restore_from_disc(args)
    return rc, reader_cls, restorer


# ---------------------------------------------------------------------------
# Parser tests
# ---------------------------------------------------------------------------


class TestFromDiscParser:
    def test_from_disc_subcommand_registered(self):
        """Parser accepts 'restore from-disc' without error."""
        parser = build_parser()
        args = parser.parse_args([
            "restore", "from-disc",
            "/mnt/disc1", "/tmp/out",
            "--password-file", "/home/user/secret.key",
        ])
        assert args.command == "restore"
        assert args.restore_command == "from-disc"
        assert args.disc == Path("/mnt/disc1")
        assert args.restore_folder == Path("/tmp/out")
        assert args.password_file == Path("/home/user/secret.key")

    def test_from_disc_snapshot_default(self):
        """--snapshot defaults to 'latest'."""
        parser = build_parser()
        args = parser.parse_args([
            "restore", "from-disc",
            "/mnt/disc1", "/tmp/out",
            "--password-file", "/home/user/secret.key",
        ])
        assert args.snapshot == "latest"

    def test_from_disc_all_optional_flags(self):
        """All optional flags are accepted."""
        parser = build_parser()
        args = parser.parse_args([
            "restore", "from-disc",
            "/mnt/disc1", "/tmp/out",
            "--password-file", "/home/user/secret.key",
            "--repo", "family",
            "--snapshot", "abc123def",
            "--volume-dir", "/media/vols",
            "--cache-dir", "/tmp/cache",
        ])
        assert args.repo == "family"
        assert args.snapshot == "abc123def"
        assert args.volume_dir == Path("/media/vols")
        assert args.cache_dir == Path("/tmp/cache")
        # #1210: from-disc has no --skip-verify (it did nothing).
        assert not hasattr(args, "skip_verify")


# ---------------------------------------------------------------------------
# Validation / early-exit tests
# ---------------------------------------------------------------------------


class TestFromDiscValidation:
    def test_disc_path_not_dir_returns_1(self, tmp_path):
        """Non-directory disc path returns exit code 1."""
        f = tmp_path / "notadir"
        f.write_text("x")
        args = _make_disc_args(disc=f)
        result = cmd_restore_from_disc(args)
        assert result == 1

    def test_no_catalog_db_returns_1(self, tmp_path):
        """Missing catalog.db returns exit code 1."""
        disc = tmp_path / "disc"
        disc.mkdir()
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
        result = cmd_restore_from_disc(args)
        assert result == 1

    def test_no_repositories_returns_1(self, tmp_path):
        """A catalog with no repositories returns exit code 1."""
        disc = tmp_path / "disc"
        disc.mkdir()
        catalog = disc / "catalog.db"
        # Create schema but don't insert any repos
        conn = sqlite3.connect(str(catalog))
        create_all(conn)
        conn.commit()
        conn.close()
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
        result = cmd_restore_from_disc(args)
        assert result == 1

    def test_multiple_repos_without_flag_returns_1(self, tmp_path):
        """Multiple repos without --repo returns exit code 1."""
        disc = tmp_path / "disc"
        disc.mkdir()
        catalog = disc / "catalog.db"
        conn = sqlite3.connect(str(catalog))
        conn.row_factory = sqlite3.Row
        create_all(conn)
        register_repo(conn, "family", "family", "/mnt/mirror/family", "")
        register_repo(conn, "work", "work", "/mnt/mirror/work", "")
        conn.commit()
        conn.close()
        args = _make_disc_args(disc=disc, repo=None,
                               password_file=_password(tmp_path))
        result = cmd_restore_from_disc(args)
        assert result == 1

    def test_unknown_repo_name_returns_1(self, tmp_path):
        """--repo with a name not in the catalog returns exit code 1."""
        disc = tmp_path / "disc"
        disc.mkdir()
        catalog = disc / "catalog.db"
        _write_catalog(catalog, repo_name="family")
        args = _make_disc_args(disc=disc, repo="nonexistent",
                               password_file=_password(tmp_path))
        result = cmd_restore_from_disc(args)
        assert result == 1

    def test_missing_metadata_dir_returns_1(self, tmp_path):
        """Missing metadata/<repo_name>/ on disc returns exit code 1."""
        disc = tmp_path / "disc"
        disc.mkdir()
        catalog = disc / "catalog.db"
        _write_catalog(catalog, repo_name="family")
        # No metadata/ directory created
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
        result = cmd_restore_from_disc(args)
        assert result == 1

    def test_metadata_found_by_repo_id_not_name(self, tmp_path):
        """#743: discs hold metadata/<repo_id>/; a UUID id must be found."""
        disc = tmp_path / "disc"
        disc.mkdir()
        repo_id = "3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f"
        conn = sqlite3.connect(str(disc / "catalog.db"))
        conn.row_factory = sqlite3.Row
        create_all(conn)
        register_repo(conn, repo_id, "family", "/mnt/mirror/family", "")
        conn.commit()
        conn.close()
        meta = disc / "metadata" / repo_id
        _write_disc_metadata(meta)

        args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 0
        assert reader_cls.call_args.kwargs["repo_path"] == meta

    def test_no_snapshot_on_the_disc_returns_1(self, tmp_path, caplog):
        """A disc that carries no snapshot of the set says so in words."""
        disc = _disc(tmp_path)
        for f in (disc / "metadata" / "family" / "snapshots").iterdir():
            f.unlink()
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 1
        reader_cls.assert_not_called()
        assert "carries no snapshot" in caplog.text

    def test_volume_dir_not_a_directory_returns_1(self, tmp_path):
        disc = _disc(tmp_path)
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path),
                               volume_dir=tmp_path / "absent")
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 1
        reader_cls.assert_not_called()


# ---------------------------------------------------------------------------
# The disc catalog is read-only (#948)
# ---------------------------------------------------------------------------


class TestFromDiscReadOnlyCatalog:
    def test_read_only_disc_is_not_written(self, tmp_path):
        """An extracted disc has 0444 files: the catalog is read where it
        is, nothing is written beside it (no -wal/-shm, no copy)."""
        disc = _disc(tmp_path)
        before = sorted(p.name for p in disc.iterdir())
        (disc / "catalog.db").chmod(0o444)
        disc.chmod(0o555)
        try:
            args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
            rc, _, _ = _run_reader(args)
            after = sorted(p.name for p in disc.iterdir())
        finally:
            disc.chmod(0o755)
        assert rc == 0
        assert after == before

    def test_newer_catalog_schema_is_refused_in_words(self, tmp_path, caplog):
        from lcsas.db.schema import CURRENT_SCHEMA_VERSION

        disc = _disc(tmp_path)
        conn = sqlite3.connect(str(disc / "catalog.db"))
        conn.execute("INSERT INTO schema_version (version) VALUES (?)",
                     (CURRENT_SCHEMA_VERSION + 1,))
        conn.commit()
        conn.close()
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 1
        reader_cls.assert_not_called()
        assert f"schema v{CURRENT_SCHEMA_VERSION + 1}" in caplog.text
        assert "newer LCSAS" in caplog.text

    def test_damaged_catalog_is_refused_in_words(self, tmp_path, caplog):
        disc = _disc(tmp_path)
        (disc / "catalog.db").write_bytes(b"not a database" * 100)
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 1
        reader_cls.assert_not_called()
        assert "another disc" in caplog.text
        assert "password" not in caplog.text.lower()


# ---------------------------------------------------------------------------
# The job goes to the Python reader's own disc loop (#948)
# ---------------------------------------------------------------------------


class TestFromDiscHandsTheReader:
    def test_no_rustic_is_used(self, tmp_path):
        """from-disc plans nothing with rustic: the tree packs of a
        multi-disc archive are on discs not read yet."""
        disc = _disc(tmp_path)
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
        with (
            patch("lcsas.rustic.wrapper.SubprocessRusticRunner") as runner_cls,
            patch("lcsas.utils.subprocess.check_binary_version") as check,
        ):
            rc, _, _ = _run_reader(args)
        assert rc == 0
        runner_cls.assert_not_called()
        check.assert_not_called()

    def test_disc_alone_is_the_search_path(self, tmp_path):
        disc = _disc(tmp_path)
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
        _, reader_cls, restorer = _run_reader(args, tty=False)
        kw = reader_cls.call_args.kwargs
        assert kw["pack_search_paths"] == [disc]
        assert kw["catalog_path"] == disc / "catalog.db"
        assert kw["interactive"] is False  # nobody at the terminal
        assert kw["pack_cache_dir"] is None
        assert restorer.restore.call_args.kwargs["snapshot_id"] is None

    def test_volume_dir_is_searched_too_without_prompts(self, tmp_path):
        disc = _disc(tmp_path)
        vols = tmp_path / "vols"
        vols.mkdir()
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path),
                               volume_dir=vols)
        _, reader_cls, _ = _run_reader(args, tty=True)
        kw = reader_cls.call_args.kwargs
        assert kw["pack_search_paths"] == [disc, vols]
        assert kw["interactive"] is False

    def test_at_the_terminal_the_reader_asks_for_discs(self, tmp_path):
        disc = _disc(tmp_path)
        args = _make_disc_args(disc=disc, password_file=_password(tmp_path))
        _, reader_cls, _ = _run_reader(args, tty=True)
        assert reader_cls.call_args.kwargs["interactive"] is True

    def test_custom_catalog_and_cache_and_snapshot(self, tmp_path):
        """--catalog names the discs, --cache-dir is the reader's pack
        cache, --snapshot is passed on."""
        disc = _disc(tmp_path)
        custom = tmp_path / "custom_catalog.db"
        _write_catalog(custom, repo_name="family")
        (disc / "catalog.db").unlink()
        cache = tmp_path / "cache"
        args = _make_disc_args(
            disc=disc, password_file=_password(tmp_path), catalog=custom,
            cache_dir=cache, snapshot="abc123",
        )
        rc, reader_cls, restorer = _run_reader(args)
        assert rc == 0
        kw = reader_cls.call_args.kwargs
        assert kw["catalog_path"] == custom
        assert kw["pack_cache_dir"] == cache
        assert restorer.restore.call_args.kwargs["snapshot_id"] == "abc123"

    def test_single_repo_auto_selected(self, tmp_path):
        """Single repo in catalog is auto-selected without --repo flag."""
        disc = _disc(tmp_path)
        args = _make_disc_args(disc=disc, repo=None,
                               password_file=_password(tmp_path))
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 0
        assert reader_cls.call_args.kwargs["repo_path"] == (
            disc / "metadata" / "family")

    def test_prompt_answers_reach_the_reader(self, tmp_path):
        """The prompt callable answers the reader's disc prompt; the end
        of input is an empty line, which stops the reader."""
        from lcsas.restore.orchestrator import restore_from_disc

        disc = _disc(tmp_path)
        answers = iter(["", "q"])

        def prompt(_text: str) -> str:
            try:
                return next(answers)
            except StopIteration:
                raise EOFError from None

        with (
            patch("lcsas.restore.restic_fallback.PurePythonRestorer")
            as reader_cls,
        ):
            reader_cls.return_value.failures = 0
            restore_from_disc(
                disc, tmp_path / "out", _password(tmp_path),
                prompt=prompt, stdin_is_tty=lambda: True,
            )
        read_line = reader_cls.call_args.kwargs["prompt_in"]
        assert [read_line(), read_line(), read_line()] == ["\n", "q\n", ""]


# ---------------------------------------------------------------------------
# Exit codes: those of the bundled python_reader.py
# ---------------------------------------------------------------------------


class TestFromDiscPythonReader:
    """'restore from-disc' runs the Python reader.  Its exit codes match
    the bundled python_reader.py (#658, #740, #805, #875): 75 when the
    reader typed q (or input ended) at the disc prompt, 77 when a key
    file rejected the password, 4 when some items were not restored, 1
    for a restore that could not start."""

    @staticmethod
    def _run(tmp_path, restore_side_effect, failures=0):
        disc = _disc(tmp_path)
        args = _make_disc_args(
            disc=disc, restore_folder=tmp_path / "out",
            cache_dir=tmp_path / "cache", password_file=_password(tmp_path),
        )
        rc, _, _ = _run_reader(args, side_effect=restore_side_effect,
                               failures=failures)
        return rc

    def test_quit_at_disc_prompt_exits_75(self, tmp_path, caplog):
        from lcsas.restore.restic_fallback import (
            EXIT_READER_QUIT,
            RestoreAbortedError,
        )

        rc = self._run(tmp_path, RestoreAbortedError(
            "Stopped at the disc prompt.  Files restored so far are kept.",
            exit_code=EXIT_READER_QUIT,
        ))
        assert rc == 75
        assert "Stopped at the disc prompt" in caplog.text
        # #1008: the owner's command carries on when run again.
        assert "To carry on, run the same command again" in caplog.text

    def test_full_disk_exits_1(self, tmp_path, caplog):
        from lcsas.restore.restic_fallback import RestoreAbortedError

        rc = self._run(tmp_path, RestoreAbortedError("disk full",
                                                     exit_code=1))
        assert rc == 1
        assert "Python reader restore stopped: disk full" in caplog.text

    def test_setup_failure_exits_1(self, tmp_path, caplog):
        rc = self._run(tmp_path, ValueError("no such thing"))
        assert rc == 1
        assert ("Python reader restore failed: ValueError: no such thing"
                in caplog.text)
        assert "wrong password" not in caplog.text
        assert "stopped" not in caplog.text

    def test_an_unknown_snapshot_is_said_plainly(self, tmp_path, caplog):
        """#1219: no "ValueError:" in front of it."""
        from lcsas.restore.restic_fallback import SnapshotNotFoundError

        rc = self._run(tmp_path, SnapshotNotFoundError(
            "snapshot not found: abc"))
        assert rc == 1
        assert ("Python reader restore failed: snapshot not found: abc"
                in caplog.text)

    def test_error_after_the_walk_began_says_the_restore_stopped(
        self, tmp_path, caplog,
    ):
        """#1064: not "failed" (as if nothing was restored), but where
        it stopped and the kind of error."""
        disc = _disc(tmp_path)
        args = _make_disc_args(
            disc=disc, restore_folder=tmp_path / "out",
            cache_dir=tmp_path / "cache", password_file=_password(tmp_path),
        )
        rc, _, _ = _run_reader(args, side_effect=MemoryError("no room"),
                               walk_started=True)
        assert rc == 1
        assert ("Python reader: the restore stopped: MemoryError: no room"
                in caplog.text)
        assert "restore failed" not in caplog.text

    def test_rejected_password_exits_77(self, tmp_path, caplog):
        from lcsas.restore.restic_fallback import NoKeyUnlockedError

        rc = self._run(tmp_path, NoKeyUnlockedError(
            "no key file accepted the password", [tmp_path / "k"], [],
        ))
        assert rc == 77
        assert "wrong password" in caplog.text

    def test_some_items_not_restored_exits_4(self, tmp_path, caplog):
        rc = self._run(tmp_path, None, failures=2)
        assert rc == 4
        assert "RESTORE_FAILURES.txt" in caplog.text


# ---------------------------------------------------------------------------
# A newer disc under --volume-dir (#1006)
# ---------------------------------------------------------------------------


def _labelled(folder: Path, label: str) -> Path:
    """Give the disc tree at *folder* a ``volume_info.json`` label."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "volume_info.json").write_text(f'{{"label": "{label}"}}')
    return folder


def _snapshots(disc: Path, *names: str, repo: str = "family") -> Path:
    """Make *names* the snapshot list of *repo* on the disc tree *disc*."""
    snaps = disc / "metadata" / repo / "snapshots"
    _write_disc_metadata(disc / "metadata" / repo)
    for old in snaps.iterdir():
        old.unlink()
    for name in names:
        (snaps / name).write_bytes(b"")
    return snaps


class TestFromDiscNewerDisc:
    """The snapshot list comes from the disc given.  With no
    ``--snapshot``, the command stops when a later disc under
    ``--volume-dir`` knows a snapshot of the repository that the disc
    given does not."""

    OLD = "LCSAS_BD25_2026_0001"
    NEW = "LCSAS_BD25_2026_0003"

    def _args(self, tmp_path, **kwargs) -> argparse.Namespace:
        """The disc given: label OLD, snapshots ``aaa`` and ``bbb``."""
        disc = _labelled(_disc(tmp_path), self.OLD)
        _snapshots(disc, "aaa", "bbb")
        return _make_disc_args(
            disc=disc, password_file=_password(tmp_path),
            restore_folder=tmp_path / "restored",
            volume_dir=tmp_path / "vols", **kwargs,
        )

    def _later(self, args, *names: str, repo: str = "family") -> Path:
        """A disc labelled NEW under --volume-dir with those snapshots
        of *repo*; returns its snapshots folder."""
        later = _labelled(args.volume_dir / "any-folder-name", self.NEW)
        return _snapshots(later, *names, repo=repo)

    def test_label_key_is_year_then_number(self):
        from lcsas.cli.commands.restore import _label_key

        # The example in restore.sh's label_key.
        assert _label_key("LCSAS_CD700_2026_0002") > _label_key(
            "LCSAS_CD700_2025_0019")
        # The media type in the label does not count.
        assert _label_key("LCSAS_BD25_2026_0010") > _label_key(
            "LCSAS_MD100_2026_0009")
        # A label of another shape counts as the oldest.
        for odd in ("", "backup", "LCSAS_BD25_2026_000x", "2026_0001"):
            assert _label_key(odd) == (0, 0), odd

    def test_later_disc_with_a_new_snapshot_is_refused(self, tmp_path, caplog):
        args = self._args(tmp_path)
        self._later(args, "aaa", "bbb", "ccc")
        # A disc older than the one given changes nothing.
        _labelled(args.volume_dir / "older", "LCSAS_BD25_2025_0009")
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 2
        reader_cls.assert_not_called()
        assert (
            f"{self.NEW} under --volume-dir is a newer disc than {self.OLD} "
            f"and knows a backup that {self.OLD} does not. The newest disc "
            "knows the latest backup: pass it as the disc. To restore an "
            "older backup on purpose, name it with --snapshot."
        ) in caplog.text
        assert not args.restore_folder.exists()

    def test_later_disc_with_one_new_and_one_forgotten_is_refused(
        self, tmp_path,
    ):
        args = self._args(tmp_path)
        self._later(args, "bbb", "ccc")
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 2
        reader_cls.assert_not_called()

    def test_volume_dir_that_is_itself_the_later_disc(self, tmp_path):
        args = self._args(tmp_path)
        _labelled(args.volume_dir, self.NEW)
        _snapshots(args.volume_dir, "aaa", "bbb", "ccc")
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 2
        reader_cls.assert_not_called()

    def test_same_snapshot_lists_are_accepted(self, tmp_path, caplog):
        """Two discs of one burn session: either may be given."""
        args = self._args(tmp_path)
        self._later(args, "aaa", "bbb")
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 0
        reader_cls.assert_called_once()
        assert "newer disc than" not in caplog.text

    def test_later_disc_with_fewer_snapshots_only_is_accepted(self, tmp_path):
        """A snapshot forgotten since: the later disc knows nothing new."""
        args = self._args(tmp_path)
        self._later(args, "aaa")
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 0
        reader_cls.assert_called_once()

    def test_later_disc_without_a_snapshots_folder_is_not_counted(
        self, tmp_path,
    ):
        args = self._args(tmp_path)
        self._later(args).rmdir()
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 0
        reader_cls.assert_called_once()

    def test_later_disc_with_an_unreadable_snapshots_folder_is_not_counted(
        self, tmp_path,
    ):
        if os.geteuid() == 0:
            pytest.skip("root reads any folder")
        args = self._args(tmp_path)
        snaps = self._later(args, "aaa", "bbb", "ccc")
        snaps.chmod(0)
        try:
            rc, reader_cls, _ = _run_reader(args)
        finally:
            snaps.chmod(0o755)
        assert rc == 0
        reader_cls.assert_called_once()

    def test_no_snapshots_folder_on_the_disc_given_skips_the_check(
        self, tmp_path, caplog,
    ):
        """``restore_from_disc`` refuses that disc in its own words."""
        args = self._args(tmp_path)
        self._later(args, "aaa", "bbb", "ccc")
        _snapshots(args.disc).rmdir()
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 1
        reader_cls.assert_not_called()
        assert "carries no snapshot of repository 'family'" in caplog.text
        assert "newer disc than" not in caplog.text

    def test_unreadable_snapshots_folder_on_the_disc_given_skips_the_check(
        self, tmp_path,
    ):
        if os.geteuid() == 0:
            pytest.skip("root reads any folder")
        from lcsas.cli.commands.restore import _newer_disc_under

        args = self._args(tmp_path)
        self._later(args, "aaa", "bbb", "ccc")
        assert _newer_disc_under(
            args.disc, args.volume_dir, None, None,
        ) == (self.NEW, self.OLD)
        snaps = args.disc / "metadata" / "family" / "snapshots"
        snaps.chmod(0)
        try:
            found = _newer_disc_under(args.disc, args.volume_dir, None, None)
        finally:
            snaps.chmod(0o755)
        assert found is None

    def test_snapshot_named_is_restored_as_before(self, tmp_path):
        args = self._args(tmp_path, snapshot="abc123")
        self._later(args, "aaa", "bbb", "ccc")
        rc, _, restorer = _run_reader(args)
        assert rc == 0
        assert restorer.restore.call_args.kwargs["snapshot_id"] == "abc123"

    def test_later_disc_without_the_repository_is_not_counted(self, tmp_path):
        """A set retired before the later disc: this disc is its last."""
        args = self._args(tmp_path)
        self._later(args, "ccc", repo="another-set")
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 0
        reader_cls.assert_called_once()

    def test_a_meta_disc_under_volume_dir_is_not_counted(self, tmp_path):
        """The META disc carries the repository's metadata too, but its
        ``volume_info.json`` has no label (``"type": "meta"``): it is
        never the newer disc, and nobody is told to pass it."""
        args = self._args(tmp_path)
        meta = args.volume_dir / "LCSAS_META"
        _snapshots(meta, "aaa", "bbb", "ccc")
        (meta / "volume_info.json").write_text(
            '{"type": "meta", "created_at": "2027-01-01T00:00:00+00:00"}')
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 0
        reader_cls.assert_called_once()

    def test_same_and_older_labels_are_not_newer(self, tmp_path):
        """Only a LATER label is looked at, whatever its snapshot list."""
        args = self._args(tmp_path)
        for label in (self.OLD, "LCSAS_BD25_2025_0007"):
            other = _labelled(args.volume_dir / label, label)
            _snapshots(other, "aaa", "bbb", "ccc")
        rc, _, _ = _run_reader(args)
        assert rc == 0

    def test_a_disc_without_a_label_is_restored_as_before(self, tmp_path):
        """No ``volume_info.json`` on the disc given: nothing to compare."""
        args = self._args(tmp_path)
        (args.disc / "volume_info.json").unlink()
        self._later(args, "aaa", "bbb", "ccc")
        rc, _, _ = _run_reader(args)
        assert rc == 0

    def test_an_unreadable_catalog_is_reported_as_before(self, tmp_path, caplog):
        args = self._args(tmp_path)
        self._later(args, "aaa", "bbb", "ccc")
        (args.disc / "catalog.db").write_bytes(b"not a database" * 100)
        rc, reader_cls, _ = _run_reader(args)
        assert rc == 1
        reader_cls.assert_not_called()
        assert "another disc" in caplog.text
        assert "newer disc than" not in caplog.text


def test_python_reader_latest_refused_logs_the_hint(tmp_path, caplog):
    """#1064: the refusal of "latest" is logged as the reader words it."""
    from lcsas.restore.restic_fallback import SnapshotChoiceError

    disc = _disc(tmp_path)
    args = _make_disc_args(
        disc=disc, restore_folder=tmp_path / "out",
        cache_dir=tmp_path / "cache", password_file=_password(tmp_path),
    )
    rc, _, _ = _run_reader(args, side_effect=SnapshotChoiceError(
        'ERROR: not restoring "latest" without a choice.  Run again with '
        "--snapshot 1234abcd to restore that snapshot, or use another copy "
        "of the disc."))
    assert rc == 1
    assert "--snapshot 1234abcd" in caplog.text
    assert "restore failed" not in caplog.text
