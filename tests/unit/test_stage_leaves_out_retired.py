"""#1020: a stage never burns a retired repository again.

``BurnOrchestrator._leave_out_retired`` runs in ``stage()`` straight after
the packs are gathered, before the dry-run return.  With no retired
repository it changes nothing.  A retired repository's packs on a disc in
service are left out; its packs on no disc in service are refused while
its mirror can still burn them, and left out with a WARNING once it is
gone.  The whole stage path, with real rustic, is in
tests/integration/test_retired_set_on_later_discs.py.
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.config.media import MediaType
from lcsas.config.settings import LCSASConfig
from lcsas.db.locations import create_location
from lcsas.db.models import Pack
from lcsas.db.packs import register_pack
from lcsas.db.queries import get_unarchived_or_missing_at_location
from lcsas.db.repos import REPO_STATUS_RETIRED, register_repo, set_repo_status
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume
from lcsas.exceptions import StagingError
from lcsas.utils.labels import generate_uuid

L1 = "LCSAS_BD25_2026_0001"


@pytest.fixture
def setup(conn: sqlite3.Connection, tmp_path: Path,
          ) -> tuple[BurnOrchestrator, Path]:
    alpha = tmp_path / "alpha"
    (alpha / "data").mkdir(parents=True)
    register_repo(conn, "a-id", "alpha", str(alpha))
    register_repo(conn, "b-id", "beta", str(tmp_path / "beta"))
    for loc in ("Home_Shelf", "Offsite_B"):
        create_location(conn, loc)
    ids = [register_pack(conn, name, 100, repo).pack_id
           for name, repo in (("a1", "a-id"), ("b1", "b-id"))]
    vol = create_volume(conn, L1, generate_uuid(), "BD25", 25_000_000_000,
                        status="VERIFIED")
    bulk_link_packs(conn, vol.volume_id, ids)
    add_volume_copy(conn, vol.volume_id, "Home_Shelf")
    register_pack(conn, "a2", 100, "a-id")  # on no disc
    register_pack(conn, "b2", 100, "b-id")
    staging = tmp_path / "st"
    staging.mkdir()
    config = LCSASConfig(
        mirror_base_path=tmp_path, staging_path=staging,
        db_path=tmp_path / "catalog.db",
        default_media_type=MediaType.TEST_TINY, label_prefix="LCSAS",
    )
    return BurnOrchestrator(config, conn, MagicMock(), MagicMock()), alpha


def _names(packs: list[Pack]) -> list[str]:
    return sorted(p.sha256 for p in packs)


def test_no_retired_repository_changes_nothing(
    conn: sqlite3.Connection, setup: tuple[BurnOrchestrator, Path],
) -> None:
    orch, _ = setup
    packs = get_unarchived_or_missing_at_location(conn, "Offsite_B")
    assert orch._leave_out_retired(packs, "Offsite_B", None) == (packs, [])


def test_held_packs_are_left_out(
    conn: sqlite3.Connection, setup: tuple[BurnOrchestrator, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    orch, _ = setup
    set_repo_status(conn, "a-id", REPO_STATUS_RETIRED)
    held = [p for p in get_unarchived_or_missing_at_location(conn, "Offsite_B")
            if p.sha256 != "a2"]
    with caplog.at_level(logging.INFO):
        left, out = orch._leave_out_retired(held, "Offsite_B", None)
    assert _names(left) == ["b1", "b2"] and out == ["alpha"]
    assert ("Not staging 1 pack(s) of retired repository 'alpha' for "
            "Offsite_B: a stage never burns a retired repository again. Its "
            f"packs stay on the discs up to {L1} at Home_Shelf.") in caplog.text


def test_unheld_packs_refuse_while_the_mirror_is_there(
    conn: sqlite3.Connection, setup: tuple[BurnOrchestrator, Path],
) -> None:
    orch, alpha = setup
    set_repo_status(conn, "a-id", REPO_STATUS_RETIRED)
    packs = get_unarchived_or_missing_at_location(conn, "Offsite_B")
    with pytest.raises(StagingError) as err:
        orch._leave_out_retired(packs, "Offsite_B", None)
    assert str(err.value).startswith(
        "Repository 'alpha' is retired, and 1 of its pack(s) are on no disc "
        "in service. A stage never burns a retired repository, so they are "
        f"not staged. Its mirror is still at {alpha}.")
    assert str(err.value).endswith(
        "To stage your other repositories now, run: lcsas stage "
        "--for-location Offsite_B --repo beta")


def test_unheld_packs_are_left_out_once_the_mirror_is_gone(
    conn: sqlite3.Connection, setup: tuple[BurnOrchestrator, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    orch, alpha = setup
    (alpha / "data").rmdir()
    set_repo_status(conn, "a-id", REPO_STATUS_RETIRED)
    packs = get_unarchived_or_missing_at_location(conn, "Offsite_B")
    with caplog.at_level(logging.INFO):
        left, out = orch._leave_out_retired(packs, "Offsite_B", None)
    assert _names(left) == ["b1", "b2"] and out == ["alpha"]
    assert ("WARNING: 1 pack(s) of retired repository 'alpha' are on no disc "
            "in service, and its mirror is gone") in caplog.text
    assert "Its mirror is gone, so no new disc of it can be made." in caplog.text


def test_repo_naming_a_retired_repository_is_refused(
    conn: sqlite3.Connection, setup: tuple[BurnOrchestrator, Path],
) -> None:
    orch, _ = setup
    set_repo_status(conn, "a-id", REPO_STATUS_RETIRED)
    with pytest.raises(StagingError, match="Repository 'alpha' is retired: a "
                       "stage never burns a retired repository again. Its "
                       "mirror is still at"):
        orch._leave_out_retired([], None, ["a-id"])
