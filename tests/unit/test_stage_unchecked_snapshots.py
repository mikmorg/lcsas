"""#994: the refusal for a repository whose snapshots stage cannot check.

The real stage is covered by tests/integration/test_stage_no_password_coverage.py
(real rustic); these pin the three ways the message names what to fix.
"""
from __future__ import annotations

from pathlib import Path

from lcsas.burn.orchestrator import UncheckedSnapshotsError, _unchecked_message
from lcsas.config.settings import RepositoryConfig
from lcsas.exceptions import StagingError


def test_the_error_is_a_staging_refusal() -> None:
    # main() reports a StagingError as one line and exit 1, never as
    # "Unexpected error".
    assert issubclass(UncheckedSnapshotsError, StagingError)


def test_no_password_file_names_the_config_table() -> None:
    cfg = RepositoryConfig(name="photos", mirror_path=Path("/m/photos"))
    msg = _unchecked_message("Photos", cfg, None)
    assert msg.startswith(
        "Repository 'Photos' has no password_file in [repos.photos], so "
        "stage cannot check which of its snapshots")
    assert "Set password_file in [repos.photos]" in msg
    assert "allow_unverified_repo_format = true in [defaults]" in msg
    assert "NOT recommended" in msg


def test_a_password_file_that_is_not_a_file(tmp_path: Path) -> None:
    gone = tmp_path / "photos.key"
    cfg = RepositoryConfig(name="photos", mirror_path=Path("/m/photos"),
                           password_file=gone)
    msg = _unchecked_message("photos", cfg, gone)
    assert f"password_file {gone} is not a file" in msg
    assert "Fix password_file in [repos.photos]" in msg


def test_no_config_table() -> None:
    msg = _unchecked_message("photos", None, None)
    assert "has no [repos.<name>] table in the config" in msg
    assert "Add a [repos.<name>] table for 'photos'" in msg
