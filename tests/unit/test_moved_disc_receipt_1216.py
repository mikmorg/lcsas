"""The receipt of a yearly check names where the disc is now (#1216).

``burn-iso <receipt> --verify-only`` takes the location from the receipt
of the disc's burn.  For a disc moved since, the import found no disc in
service there and recorded a pass as a new disc that does not exist, and
a failure against no disc.  It is refused now, with the check that
records it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import ensure_location, rename_location
from lcsas.db.models import VolumeCopy
from lcsas.db.volume_copies import get_copies_for_volume
from lcsas.db.volumes import get_volume_by_label
from tests.unit.test_receipt_import_provenance import (  # noqa: F401
    _receipt,
    env,
)

CHECKED = "2026-10-01T12:00:00+00:00"


def _import(cfg: Path, receipt: Path, *args: str) -> int:
    return main(["--config", str(cfg), "catalog", "import-receipts", *args,
                 str(receipt)])


def _discs(db: Path) -> list[VolumeCopy]:
    conn = get_connection(db)
    try:
        vol = get_volume_by_label(conn, "VOL_A")
        assert vol is not None
        return get_copies_for_volume(conn, vol.volume_id, active_only=False)
    finally:
        conn.close()


def _failures(db: Path) -> int:
    conn = get_connection(db)
    try:
        return int(conn.execute(
            "SELECT COUNT(*) FROM volume_events "
            "WHERE event_type LIKE 'VERIFY_FAIL%'").fetchone()[0])
    finally:
        conn.close()


@pytest.fixture
def moved(env, tmp_path: Path, capsys):  # noqa: F811
    """VOL_A, burned for Offsite, its disc moved to Bank."""
    cfg, db = env
    conn = get_connection(db)
    try:
        ensure_location(conn, "Bank")
        conn.commit()
    finally:
        conn.close()
    assert _import(cfg, _receipt(tmp_path, "VOL_A")) == 0
    assert main(["--config", str(cfg), "location", "move", "VOL_A",
                 "--from", "Offsite", "--to", "Bank"]) == 0
    capsys.readouterr()
    return cfg, db


@pytest.mark.parametrize("passed", [True, False])
def test_a_check_at_the_old_place_is_refused(
        moved, tmp_path: Path, capsys, passed):
    cfg, db = moved
    before = _discs(db)
    old = _receipt(tmp_path, "VOL_A", burn_date=CHECKED, verify_only=True,
                   verify_passed=passed)
    assert _import(cfg, old) == 1
    said = " ".join(capsys.readouterr().out.split())
    assert "its disc was moved from there to Bank" in said
    assert ("--verify-only --location Bank --allow-other-location "
            "--emit-receipt <folder>") in said
    assert _discs(db) == before
    assert _failures(db) == 0

    # The check the message names is recorded on the disc itself.
    again = _receipt(tmp_path, "VOL_A", burn_date=CHECKED, verify_only=True,
                     verify_passed=passed, location="Bank")
    assert _import(cfg, again) == 0
    [disc] = _discs(db)
    assert (disc.id, disc.location) == (before[0].id, "Bank")
    assert (disc.last_verified_at == CHECKED) is passed
    assert _failures(db) == (0 if passed else 1)


def test_another_disc_kept_there_can_be_recorded(moved, tmp_path: Path):
    cfg, db = moved
    receipt = _receipt(tmp_path, "VOL_A", burn_date=CHECKED,
                       verify_only=True)
    assert _import(cfg, receipt, "--allow-other-location") == 0
    assert [d.location for d in _discs(db)] == ["Bank", "Offsite"]


def test_a_lost_receipt_of_a_second_disc_still_imports(
        env, tmp_path: Path):  # noqa: F811
    """No disc was moved from Bank: a check there is of a disc whose burn
    receipt was lost (#673)."""
    cfg, db = env
    conn = get_connection(db)
    try:
        ensure_location(conn, "Bank")
        conn.commit()
    finally:
        conn.close()
    assert _import(cfg, _receipt(tmp_path, "VOL_A")) == 0
    assert _import(cfg, _receipt(
        tmp_path, "VOL_A", burn_date=CHECKED, verify_only=True,
        location="Bank")) == 0
    assert [d.location for d in _discs(db)] == ["Offsite", "Bank"]


def test_a_renamed_place_is_named(env, tmp_path: Path, capsys):  # noqa: F811
    """'location add' of the old name would lead to a disc that does not
    exist."""
    cfg, db = env
    assert _import(cfg, _receipt(tmp_path, "VOL_A")) == 0
    conn = get_connection(db)
    try:
        rename_location(conn, "Offsite", "Vault")
    finally:
        conn.close()
    capsys.readouterr()
    assert _import(cfg, _receipt(
        tmp_path, "VOL_A", burn_date=CHECKED, verify_only=True)) == 1
    said = " ".join(capsys.readouterr().out.split())
    assert "The disc of 'VOL_A' in service is recorded at Vault" in said
    assert "--location Vault --allow-other-location" in said
    assert "location add" not in said
