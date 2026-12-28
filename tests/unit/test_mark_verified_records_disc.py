"""``lcsas verify <label> --mark-verified`` on a volume with no disc on
record (#673).

It used to set VERIFIED with no ``volume_copies`` row and no ``closed_at``,
so the catalog said "verified" while no disc was recorded anywhere.  Now it
needs ``--location`` there, and then records the disc, closes the volume and
writes VERIFY_PASS, as an imported receipt does.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import ensure_location
from lcsas.db.models import Volume, VolumeCopy, VolumeEvent
from lcsas.db.schema import create_all
from lcsas.db.sessions import add_session_volume, create_session
from lcsas.db.volume_copies import add_volume_copy, get_copies_for_volume
from lcsas.db.volume_events import get_events_for_volume
from lcsas.db.volumes import create_volume, get_volume_by_label

_HASH = "ab" * 32


def _catalog(db: Path, status: str, *, copy_at: str | None = None) -> None:
    conn = get_connection(db)
    try:
        create_all(conn)
        vol = create_volume(conn, "VOL_MV", "u1", "BD25", 25_000_000_000,
                            "Home", status)
        create_session(conn, media_type="BD25", staging_dir="/staging",
                       session_id="sess1")
        add_session_volume(conn, "sess1", vol.volume_id,
                           iso_path="/staging/sess1/VOL_MV.iso",
                           iso_sha256=_HASH, iso_size_bytes=4096)
        if copy_at is not None:
            ensure_location(conn, copy_at)
            add_volume_copy(conn, vol.volume_id, copy_at)
    finally:
        conn.close()


def _state(db: Path) -> tuple[Volume, list[VolumeCopy], list[VolumeEvent]]:
    conn = get_connection(db)
    try:
        vol = get_volume_by_label(conn, "VOL_MV")
        assert vol is not None
        copies = get_copies_for_volume(conn, vol.volume_id)
        passes = get_events_for_volume(conn, vol.volume_id, "VERIFY_PASS")
        return vol, copies, passes
    finally:
        conn.close()


@pytest.mark.parametrize("status", ["STAGING", "BURNED"])
def test_no_disc_and_no_location_is_refused(tmp_path, capsys, status):
    db = tmp_path / "c.db"
    _catalog(db, status)

    assert main(["--catalog", str(db), "verify", "VOL_MV", "--mark-verified"]) == 1

    assert "--location" in capsys.readouterr().err
    vol, copies, passes = _state(db)
    assert vol.status == status
    assert copies == [] and passes == []


@pytest.mark.parametrize("status", ["STAGING", "BURNED"])
def test_with_location_the_disc_is_recorded(tmp_path, status):
    db = tmp_path / "c.db"
    _catalog(db, status)
    # #1080: the location must be registered (a typo is not created), and
    # the volume was staged for Home: --allow-other-location confirms it.
    conn = get_connection(db)
    ensure_location(conn, "Offsite_Safe")
    conn.close()

    assert main(["--catalog", str(db), "verify", "VOL_MV", "--mark-verified",
                 "--location", "Offsite_Safe", "--allow-other-location",
                 "--detail", "remote burn, receipt lost"]) == 0

    vol, copies, passes = _state(db)
    assert vol.status == "VERIFIED"
    assert vol.closed_at is not None
    (copy,) = copies
    assert copy.location == "Offsite_Safe"
    assert copy.status == "ACTIVE"
    # The staged ISO's hash travels to the disc row, so a later
    # `verify --disc` / SHA-256 fallback has something to compare with.
    assert copy.iso_sha256 == _HASH
    assert copy.iso_size_bytes == 4096
    # Nothing read this disc: it is not stamped as freshly verified.
    assert copy.last_verified_at is None
    (passed,) = passes
    assert passed.location == "Offsite_Safe"
    assert passed.detail == "remote burn, receipt lost"
    conn = get_connection(db)
    try:
        (loc,) = conn.execute(
            "SELECT name FROM locations WHERE name = 'Offsite_Safe'").fetchall()
    finally:
        conn.close()
    assert loc["name"] == "Offsite_Safe"


def test_burned_volume_with_a_disc_needs_no_location(tmp_path):
    """The old path is unchanged when a disc is already on record."""
    db = tmp_path / "c.db"
    _catalog(db, "BURNED", copy_at="Home")

    assert main(["--catalog", str(db), "verify", "VOL_MV", "--mark-verified"]) == 0

    vol, copies, passes = _state(db)
    assert vol.status == "VERIFIED"
    assert [c.location for c in copies] == ["Home"]
    assert len(passes) == 1


def test_location_without_a_disc_there_is_refused(tmp_path, capsys):
    """--mark-verified records a disc only for a volume with none; a disc at
    another location comes in through its receipt."""
    db = tmp_path / "c.db"
    _catalog(db, "BURNED", copy_at="Home")

    assert main(["--catalog", str(db), "verify", "VOL_MV", "--mark-verified",
                 "--location", "Offsite_Safe"]) == 1

    assert "not at Offsite_Safe" in capsys.readouterr().err
    vol, copies, passes = _state(db)
    assert vol.status == "BURNED"
    assert [c.location for c in copies] == ["Home"]
    assert passes == []


# ---------------------------------------------------------------------------
# #1080: the checks 'catalog import-receipts' makes before a first disc
# ---------------------------------------------------------------------------


def _bare_catalog(db: Path, status: str = "STAGING") -> None:
    """The issue's repro: a volume with no session, no ISO and no hash,
    staged for Home; the locations Home and Offsite_Safe are registered."""
    conn = get_connection(db)
    try:
        create_all(conn)
        create_volume(conn, "VOL_MV", "u1", "BD25", 25_000_000_000,
                      "Home", status)
        ensure_location(conn, "Home")
        ensure_location(conn, "Offsite_Safe")
    finally:
        conn.close()


def _locations(db: Path) -> list[str]:
    conn = get_connection(db)
    try:
        return [r[0] for r in conn.execute(
            "SELECT name FROM locations ORDER BY name")]
    finally:
        conn.close()


def _assert_unchanged(db: Path, status: str = "STAGING") -> None:
    vol, copies, passes = _state(db)
    assert vol.status == status
    assert copies == [] and passes == []


def test_a_mistyped_location_is_refused_not_created(tmp_path, capsys):
    db = tmp_path / "c.db"
    _bare_catalog(db)
    assert main(["--catalog", str(db), "verify", "VOL_MV", "--mark-verified",
                 "--location", "Ofsite_Safe", "--allow-unhashed",
                 "--allow-other-location"]) == 1
    err = capsys.readouterr().err
    assert "--location: location 'Ofsite_Safe' is not registered" in err
    assert "Offsite_Safe" in err  # the close match
    assert _locations(db) == ["Home", "Offsite_Safe"]
    _assert_unchanged(db)


def test_no_staged_iso_hash_needs_allow_unhashed(tmp_path, capsys):
    db = tmp_path / "c.db"
    _bare_catalog(db)
    args = ["--catalog", str(db), "verify", "VOL_MV", "--mark-verified",
            "--location", "Home"]
    assert main(args) == 1
    err = capsys.readouterr().err
    assert "No ISO hash was recorded" in err and "--allow-unhashed" in err
    _assert_unchanged(db)

    assert main([*args, "--allow-unhashed"]) == 0
    vol, (copy,), _ = _state(db)
    assert vol.status == "VERIFIED" and copy.location == "Home"


@pytest.mark.parametrize("status", ["STAGING", "BURNED"])
def test_another_location_than_staged_for_needs_the_flag(
    tmp_path, capsys, status,
):
    db = tmp_path / "c.db"
    _catalog(db, status)
    conn = get_connection(db)
    ensure_location(conn, "Offsite_Safe")
    conn.close()
    args = ["--catalog", str(db), "verify", "VOL_MV", "--mark-verified",
            "--location", "Offsite_Safe"]
    assert main(args) == 1
    err = capsys.readouterr().err
    assert "was staged for location Home, not Offsite_Safe" in err
    assert "--allow-other-location" in err
    _assert_unchanged(db, status)


def test_an_unfinished_stage_needs_allow_incomplete_staging(tmp_path, capsys):
    db = tmp_path / "c.db"
    _catalog(db, "STAGING")
    conn = get_connection(db)
    ensure_location(conn, "Home")
    # The stage was killed before it recorded the ISO's hash (#665).
    conn.execute("UPDATE session_volumes SET iso_sha256 = ''")
    conn.commit()
    conn.close()
    args = ["--catalog", str(db), "verify", "VOL_MV", "--mark-verified",
            "--location", "Home", "--allow-unhashed"]
    assert main(args) == 1
    err = capsys.readouterr().err
    assert "did not finish" in err and "--allow-incomplete-staging" in err
    _assert_unchanged(db)
    assert main([*args, "--allow-incomplete-staging"]) == 0
    assert _state(db)[0].status == "VERIFIED"
