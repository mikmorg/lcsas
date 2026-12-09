"""Tests for `lcsas burn --location` strictness against unknown names (#19).

The burn CLI must reject typos in `--location` rather than silently
auto-creating a phantom location row in the catalog. Explicit
`--create-location` is the only way to mint a new location during burn.
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import create_location, list_locations
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all


def _write_config(tmp_path: Path) -> Path:
    """Write a minimal TOML config and return its path."""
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
""")
    return cfg


def _init_db(tmp_path: Path) -> Path:
    """Initialise the catalog DB and register a minimal repo, with one
    (empty) burn session for `--session latest` to name: the CLI resolves
    the session before it settles the location (#1090)."""
    from lcsas.db.sessions import create_session

    db = tmp_path / "catalog.db"
    conn = get_connection(db)
    create_all(conn)
    register_repo(conn, "fam", "fam", str(tmp_path / "mirror"), "")
    create_session(conn, media_type="TEST_TINY",
                   staging_dir=str(tmp_path / "staging" / "s1"),
                   session_id="s1")
    conn.close()
    return db


class TestBurnLocationStrict:
    """`lcsas burn --location <unknown>` must error without auto-creating."""

    def test_unknown_location_rejected_no_phantom_row(self, tmp_path, capsys):
        """Test A: typo in --location -> exit non-zero, no row inserted."""
        cfg = _write_config(tmp_path)
        db = _init_db(tmp_path)

        # Pre-create the "real" location so the fix has something to
        # suggest as a close match.
        conn = get_connection(db)
        create_location(conn, "home_safe", "Real location")
        conn.close()

        # User typos: "home-safe" instead of "home_safe"
        # Mock burn_session so we never get past location resolution
        # (a real burn would need an optical device).
        with patch(
            "lcsas.burn.orchestrator.BurnOrchestrator.burn_session"
        ) as mock_burn:
            result = main([
                "--config", str(cfg),
                "burn", "--session", "latest",
                "--location", "home-safe",
            ])

        assert result == 1, "burn must exit non-zero on unknown location"

        out = capsys.readouterr().out
        assert "home-safe" in out, "error message must mention the typo'd name"
        # Error should hint at the close match.
        assert "home_safe" in out, (
            "error message should suggest the close existing location"
        )

        # Critical: no phantom location row was inserted.
        conn = get_connection(db)
        try:
            names = {loc.name for loc in list_locations(conn)}
        finally:
            conn.close()
        assert "home-safe" not in names, (
            "phantom location was silently created on typo"
        )
        assert names == {"home_safe"}, (
            f"only the pre-existing location should remain, got {names}"
        )

        # And burn_session must NOT have been called — we rejected early.
        mock_burn.assert_not_called()

    def test_existing_location_still_works(self, tmp_path, capsys):
        """Test B: --location <existing> still passes through normally."""
        cfg = _write_config(tmp_path)
        db = _init_db(tmp_path)

        conn = get_connection(db)
        create_location(conn, "home_safe", "Real location")
        conn.close()

        # Mock burn_session so we don't need a real optical device,
        # and skip the device existence check by mocking os.path.exists
        # for the device path only.
        with (
            patch(
                "lcsas.burn.orchestrator.BurnOrchestrator.burn_session",
                return_value=[],
            ) as mock_burn,
            patch("os.path.exists", return_value=True),
        ):
            result = main([
                "--config", str(cfg),
                "burn", "--session", "latest",
                "--location", "home_safe",
            ])

        assert result == 0, "burn with an existing location must succeed"
        mock_burn.assert_called_once()
        # The location passed through to burn_session must be the
        # validated name verbatim.
        _, kwargs = mock_burn.call_args
        assert kwargs.get("location") == "home_safe"

    def test_create_location_flag_creates_and_uses_new_location(
        self, tmp_path, capsys,
    ):
        """Test C: --create-location explicitly mints the new location."""
        cfg = _write_config(tmp_path)
        db = _init_db(tmp_path)

        with (
            patch(
                "lcsas.burn.orchestrator.BurnOrchestrator.burn_session",
                return_value=[],
            ) as mock_burn,
            patch("os.path.exists", return_value=True),
        ):
            result = main([
                "--config", str(cfg),
                "burn", "--session", "latest",
                "--location", "new-place",
                "--create-location",
            ])

        assert result == 0, "burn with --create-location must succeed"
        mock_burn.assert_called_once()
        _, kwargs = mock_burn.call_args
        assert kwargs.get("location") == "new-place"

        # #1086: the burn itself registers the new location, once its own
        # checks have passed (TestCreateLocationOnlyWhenTheBurnStarts);
        # the CLI only checks the name, so with the burn mocked out no
        # row is written.
        conn = get_connection(db)
        try:
            names = {loc.name for loc in list_locations(conn)}
        finally:
            conn.close()
        assert "new-place" not in names


# ---------------------------------------------------------------------------
# #1086: --create-location takes only a name `location add` accepts, and
# the location is created by the burn, once its checks pass; never by a
# dry run or a burn that stops before its first disc.
# ---------------------------------------------------------------------------


class TestCreateLocationOnlyWhenTheBurnStarts:
    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        from tests.unit.test_burn_keeps_status import _setup

        env = _setup(tmp_path, monkeypatch, num_packs=1, pack_size=1000)
        yield env
        env["conn"].close()

    @staticmethod
    def _names(env) -> set[str]:
        return {loc.name for loc in list_locations(env["conn"])}

    @pytest.mark.parametrize("session", ["nosuch", "latest"])
    def test_a_slash_in_the_name_is_refused(self, env, caplog, session):
        before = self._names(env)
        rc = main(["--config", env["cfg"], "burn", "--session", session,
                   "--location", "Bank/Box", "--create-location",
                   "--dry-run", "--allow-other-location"])
        assert rc == 1
        if session == "latest":
            assert "unsafe characters" in caplog.text
        assert self._names(env) == before

    def test_a_dry_run_creates_nothing(self, env, caplog):
        before = self._names(env)
        caplog.set_level(logging.INFO)
        rc = main(["--config", env["cfg"], "burn", "--session", "latest",
                   "--location", "Vault", "--create-location", "--dry-run",
                   "--allow-other-location"])
        assert rc == 0, caplog.text
        assert "Vault is not registered yet" in caplog.text
        assert self._names(env) == before

    def test_an_unknown_session_creates_nothing(self, env):
        before = self._names(env)
        assert main(["--config", env["cfg"], "burn", "--session", "nosuch",
                     "--location", "Vault", "--create-location",
                     "--dry-run"]) == 1
        assert self._names(env) == before

    def test_a_burn_refused_before_its_first_disc_creates_nothing(self, env):
        from lcsas.exceptions import BurnError

        env["conn"].execute("UPDATE session_volumes SET iso_sha256 = ''")
        env["conn"].commit()
        with pytest.raises(BurnError, match="did not finish"):
            env["orch"].burn_session(env["session_id"], location="Vault",
                                     device="/dev/sr0")
        assert "Vault" not in self._names(env)

    def test_the_burn_creates_it(self, env):
        [receipt] = env["orch"].burn_session(
            env["session_id"], location="Vault", device="/dev/sr0",
        )
        assert receipt.verify_passed
        assert "Vault" in self._names(env)

    def test_receipt_names_of_an_older_slashed_location(self, env):
        """A location recorded before names were checked still burns: its
        receipt file names carry it with '-' for the '/'."""
        conn = env["conn"]
        conn.execute("INSERT INTO locations (name, description, created_at) "
                     "VALUES ('Old/Box', '', '2026-01-01T00:00:00Z')")
        conn.commit()
        [receipt] = env["orch"].burn_session(
            env["session_id"], location="Old/Box", device="/dev/sr0",
        )
        assert receipt.verify_passed
        receipts = Path(env["db"]).parent / "receipts"
        names = [p.name for p in receipts.iterdir()]
        assert len(names) == 1 and names[0].endswith(
            f"_{receipt.volume_label}_Old-Box.json"), names
