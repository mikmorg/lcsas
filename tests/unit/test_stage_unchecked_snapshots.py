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
    assert "add --allow-unverified-repo-format" in msg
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
    assert "add --allow-unverified-repo-format" in msg


# ---------------------------------------------------------------------------
# #1082: the snapshot check raises (a tree or index that cannot be read).
# It used to log a warning and copy every snapshot file; now the stage
# stops, as #994 does, unless --allow-unverified-repo-format is given.
# ---------------------------------------------------------------------------

def _raising_env(tmp_path, monkeypatch, *, allow: bool):
    from dataclasses import replace

    from tests.unit.test_stage_partial_snapshots import _env

    orch, conn, xorriso = _env(tmp_path, monkeypatch)
    orch._config = replace(orch._config, allow_unverified_repo_format=allow)

    def _boom(mirror, password_file, held):
        raise KeyError("tree 5f3a not in any index")

    monkeypatch.setattr("lcsas.burn.orchestrator.snapshot_coverage", _boom)
    return orch, conn, xorriso


def test_a_failing_snapshot_check_stops_the_stage(tmp_path, monkeypatch) -> None:
    import pytest

    orch, conn, xorriso = _raising_env(tmp_path, monkeypatch, allow=False)
    with pytest.raises(UncheckedSnapshotsError) as exc_info:
        orch.stage()
    msg = str(exc_info.value)
    assert msg.startswith("Repository 'Family': stage could not check")
    assert "(KeyError: 'tree 5f3a not in any index')" in msg
    assert "let it finish, then stage again" in msg
    assert "add --allow-unverified-repo-format" in msg
    # Refused before any side effect: no session, no volume, no folder.
    assert conn.execute("SELECT COUNT(*) FROM burn_sessions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] == 0
    staging = orch._config.staging_path
    assert not staging.exists() or not any(staging.iterdir())
    xorriso.create_iso.assert_not_called()


def test_allow_unverified_repo_format_stages_and_reports_it(
    tmp_path, monkeypatch,
) -> None:
    orch, _conn, _x = _raising_env(tmp_path, monkeypatch, allow=True)
    result = orch.stage()
    assert len(result.manifests) == 3
    assert result.snapshots_unchecked == {
        "Family": "snapshot check failed: KeyError: "
                  "'tree 5f3a not in any index'",
    }


def test_a_retired_repository_is_not_refused(tmp_path, monkeypatch) -> None:
    """As for #994: a retired repository is never staged again (#1020)."""
    orch, conn, _x = _raising_env(tmp_path, monkeypatch, allow=False)
    conn.execute("UPDATE repositories SET status = 'retired'")
    _needs, _left, unchecked, _gaps = orch._snapshot_coverage(set())
    assert list(unchecked) == ["Family"]
