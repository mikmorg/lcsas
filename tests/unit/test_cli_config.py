"""Tests for the ``lcsas config`` command (``lcsas.cli.commands.config``)."""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.main import main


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

[survivability]
password_hints = "Test hint: sealed envelope"
[defaults]
media_type = "TEST_TINY"
metadata_reserve_mb = 0
{extra}
""")
    return cfg


class TestCmdConfigCheck:
    def test_valid_config(self, tmp_path, capsys):
        cfg = _write_config(tmp_path)
        result = main(["--config", str(cfg), "config", "check"])
        assert result == 0
        out = capsys.readouterr().out
        assert "valid" in out.lower()

    def test_missing_paths_errors(self, tmp_path, capsys):
        cfg = tmp_path / "bad.toml"
        cfg.write_text("""
[paths]
mirror_base = "/nonexistent/mirror"
staging = "/nonexistent/staging"
catalog = "/nonexistent/db/catalog.db"
""")
        result = main(["--config", str(cfg), "config", "check"])
        assert result == 1
        err = capsys.readouterr().err
        assert "does not exist" in err

    def test_config_required(self, capsys):
        result = main(["config", "check"])
        assert result == 1
        err = capsys.readouterr().err
        assert "required" in err.lower()

    # #515: a typo must not read as "valid".
    def test_section_typo_fails_the_check(self, tmp_path, capsys):
        cfg = _write_config(tmp_path, f"""
[repo.family]
mirror_path = "{tmp_path / 'mirror'}"
""")
        result = main(["--config", str(cfg), "config", "check"])
        assert result == 1
        got = capsys.readouterr()
        assert "Unknown config sections" in got.err
        assert "valid" not in (got.out + got.err).lower().replace("invalid", "")

    def test_repo_key_typo_fails_the_check(self, tmp_path, capsys):
        cfg = _write_config(tmp_path, f"""
[repos.family]
mirror_path = "{tmp_path / 'mirror'}"
passwrd_file = "/x"
""")
        assert main(["--config", str(cfg), "config", "check"]) == 1
        err = capsys.readouterr().err
        assert "Unknown [repos.family] keys" in err
        assert err.count("Unknown [repos.family] keys") == 1

    def test_missing_mirror_path_is_named(self, tmp_path, capsys):
        """It used to be a bare KeyError: "Unexpected error: 'mirror_path'"."""
        cfg = _write_config(tmp_path, """
[repos.family]
mirrorpath = "/x"
""")
        assert main(["--config", str(cfg), "config", "check"]) != 0
        err = capsys.readouterr().err
        assert "[repos.family] has no mirror_path" in err
        assert "Unexpected error" not in err

    def test_repo_that_is_not_a_table_is_named(self, tmp_path, capsys):
        cfg = _write_config(tmp_path, """
[repos]
family = "/x"
""")
        assert main(["--config", str(cfg), "config", "check"]) != 0
        assert "[repos.family] must be a table" in capsys.readouterr().err

    def test_no_repos_is_valid_but_noted(self, tmp_path, capsys):
        cfg = _write_config(tmp_path)
        assert main(["--config", str(cfg), "config", "check"]) == 0
        assert "No repositories configured yet" in capsys.readouterr().err

    @pytest.mark.parametrize("value", ["200", '"15"'])
    def test_ignored_ecc_redundancy_stops_nothing(self, tmp_path, capsys,
                                                  value):
        """#1228: not even a value of the wrong type."""
        cfg = _write_config(tmp_path, f"ecc_redundancy_pct = {value}")
        result = main(["--config", str(cfg), "config", "check"])
        assert result == 0
        assert "ecc_redundancy_pct" in capsys.readouterr().err
