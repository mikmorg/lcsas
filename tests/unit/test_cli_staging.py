"""Tests for the ``lcsas staging`` command (``lcsas.cli.commands.staging``)."""

from __future__ import annotations

from pathlib import Path

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.schema import create_all


def _write_config(tmp_path: Path, extra: str = "") -> Path:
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


class TestCmdStagingClean:
    def test_staging_clean_no_orphans(self, tmp_path, capsys):
        cfg = _write_config(tmp_path)
        db = tmp_path / "catalog.db"
        conn = get_connection(db)
        create_all(conn)
        conn.close()

        result = main(["--config", str(cfg), "staging", "clean", "--force"])
        assert result == 0
        out = capsys.readouterr().out
        assert "No orphaned" in out

    def test_staging_clean_detects_orphan(self, tmp_path, capsys):
        cfg = _write_config(tmp_path)
        db = tmp_path / "catalog.db"
        conn = get_connection(db)
        create_all(conn)
        conn.close()

        # Create an orphan directory in staging (must match session-id pattern)
        orphan = tmp_path / "staging" / "2025-01-01T00-00-00.000000+00-00-deadbeef"
        orphan.mkdir(parents=True)

        result = main(["--config", str(cfg), "staging", "clean", "--force"])
        assert result == 0
        out = capsys.readouterr().out
        assert "Removed 1" in out
        assert not orphan.exists()

    def test_staging_clean_requires_config(self, capsys):
        result = main(["staging", "clean"])
        assert result == 1
        out = capsys.readouterr().out
        assert "required" in out.lower()

    def test_staging_clean_rechecks_after_prompt(
        self, tmp_path, capsys, monkeypatch
    ):
        """FUP-02: a session committed during the confirm prompt is spared.

        Two orphan dirs are flagged; while the (mocked) input() blocks, a new
        burn_sessions row is committed pointing at one of them.  The re-check
        under the held lock must remove only the still-orphaned dir.
        """
        from lcsas.db.sessions import create_session

        cfg = _write_config(tmp_path)
        db = tmp_path / "catalog.db"
        conn = get_connection(db)
        create_all(conn)
        conn.close()

        staging = tmp_path / "staging"
        keep = staging / "2025-01-01T00-00-00.000000+00-00-aaaaaaaa"
        gone = staging / "2025-01-02T00-00-00.000000+00-00-bbbbbbbb"
        keep.mkdir(parents=True)
        gone.mkdir(parents=True)

        def _confirm(_prompt):
            # Simulate a concurrent `lcsas stage` committing a session for
            # `keep` while the operator stares at the prompt.
            c = get_connection(db)
            create_session(
                c, media_type="TEST_TINY", staging_dir=str(keep),
                session_id="2025-01-01T00:00:00.000000+00:00-aaaaaaaa",
            )
            c.close()
            return "y"

        monkeypatch.setattr("builtins.input", _confirm)

        result = main(["--config", str(cfg), "staging", "clean"])
        assert result == 0
        assert keep.exists(), "in-flight session dir was wrongly deleted"
        assert not gone.exists(), "stale orphan was not removed"
        out = capsys.readouterr().out
        assert "Removed 1" in out

    def test_staging_clean_without_terminal_removes_nothing(
        self, tmp_path, capsys, monkeypatch
    ):
        """#826: EOF at the prompt (input redirected) refuses, exit 1."""
        cfg = _write_config(tmp_path)
        db = tmp_path / "catalog.db"
        conn = get_connection(db)
        create_all(conn)
        conn.close()
        orphan = tmp_path / "staging" / "2025-01-01T00-00-00.000000+00-00-deadbeef"
        orphan.mkdir(parents=True)

        def _eof(_prompt):
            raise EOFError

        monkeypatch.setattr("builtins.input", _eof)

        result = main(["--config", str(cfg), "staging", "clean"])
        assert result == 1
        assert orphan.exists()
        out = capsys.readouterr().out
        assert "No terminal available" in out
        assert "Unexpected error" not in out

    def test_staging_clean_reports_but_keeps_unmanaged(self, tmp_path, capsys):
        cfg = _write_config(tmp_path)
        conn = get_connection(tmp_path / "catalog.db")
        create_all(conn)
        conn.close()
        staging = tmp_path / "staging"
        stray = staging / "LCSAS-TINY-0001.iso"
        stray.write_bytes(b"x" * 10)
        orphan = staging / "2025-01-01T00-00-00.000000+00-00-deadbeef"
        orphan.mkdir()

        rc = main(["--config", str(cfg), "staging", "clean", "--force"])
        assert rc == 0
        captured = capsys.readouterr()
        text = captured.out + captured.err
        assert stray.exists(), "an unattributed file must never be deleted"
        assert not orphan.exists()
        assert "NOT removed" in text
        assert str(stray) in text
        assert "Removed 1" in text

    def test_staging_clean_keeps_a_session_of_another_catalog(
        self, tmp_path, capsys,
    ):
        """#1227: finished ISO images of a session this catalog does not
        know (another archive's, or staged after the backup the catalog
        came from) were removed as an orphan, with --force unasked."""
        cfg = _write_config(tmp_path)
        conn = get_connection(tmp_path / "catalog.db")
        create_all(conn)
        conn.close()
        staging = tmp_path / "staging"
        waiting = staging / "2025-01-01T00-00-00.000000+00-00-aaaaaaaa"
        waiting.mkdir()
        (waiting / "session.json").write_text("{}")
        for n in (1, 2):
            (waiting / f"OTHER_BD25_2025_000{n}.iso").write_bytes(b"x" * 10)
        no_iso = staging / "2025-01-02T00-00-00.000000+00-00-bbbbbbbb"
        no_iso.mkdir()
        (no_iso / "session.json").write_text("{}")
        orphan = staging / "2025-01-03T00-00-00.000000+00-00-cccccccc"
        orphan.mkdir()

        assert main(["--config", str(cfg), "staging", "clean", "--force"]) == 0

        captured = capsys.readouterr()
        text = captured.out + captured.err
        assert len(list(waiting.glob("*.iso"))) == 2
        assert no_iso.is_dir()
        assert not orphan.exists()
        assert "Removed 1" in text
        assert ("2 finished ISO images of a burn session this catalog does "
                "not know") in text
        assert "    a burn session this catalog does not know" in text
        assert "0 finished" not in text
