"""#1302: staging a repository that cannot be checked is chosen per run.

``allow_unverified_repo_format = true`` in lcsas.toml switched the check
off for every later stage, and nobody saw it again.  The owner now gives
``--allow-unverified-repo-format`` to the one ``stage`` or ``consolidate
--execute`` that needs it.  (test_renamed_names.py: the old key is
refused.)
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

from lcsas.cli.main import main
from tests.unit.test_consolidate_execute import _fake_create_iso
from tests.unit.test_consolidate_execute import archive as archive  # noqa: F401 - fixture
from tests.unit.test_stage_cli_checks import _counts, _setup
from tests.unit.unverified_stage import ALLOW


def test_stage_checks_unless_the_run_says_not_to(tmp_path, caplog):
    cfg, db = _setup(tmp_path)  # its table has no password_file
    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
              _fake_create_iso),
        caplog.at_level(logging.INFO, logger="lcsas"),
    ):
        assert main(["--config", str(cfg), "stage"]) == 1
        assert "password_file" in caplog.text
        assert _counts(db) == (0, 0)
        caplog.clear()
        assert main(["--config", str(cfg), "stage", ALLOW]) == 0, caplog.text
    assert "Staging anyway (--allow-unverified-repo-format)" in caplog.text
    assert _counts(db) == (1, 1)
    assert ALLOW not in cfg.read_text()


def test_consolidate_execute_checks_too(archive, caplog):  # noqa: F811
    cfg, db = archive
    argv = ["--config", cfg, "consolidate", "OLD_0", "OLD_1",
            "--media-type", "TEST_TINY", "--execute", "--yes"]
    with (
        patch("builtins.input", MagicMock(return_value="yes")),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
              _fake_create_iso),
        caplog.at_level(logging.INFO, logger="lcsas"),
    ):
        assert main(argv) == 1
        assert "password_file" in caplog.text
        assert _counts(db) == (2, 0)
        assert main([*argv, ALLOW]) == 0, caplog.text
    assert _counts(db)[0] > 2
