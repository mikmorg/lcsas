"""#1097: ``lcsas disc reinstate`` undoes a disc's fate.

A disc found again, or a mistyped ``disc deprecate``/``disc destroy``,
had no way back.  ``reinstate_copy`` puts the disc back in service; a
lost volume comes back through the lifecycle event a disc recorded again
sends (ADR 0003 §6), as BURNED: nothing read the disc.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.db.connection import get_connection
from lcsas.db.lifecycle import VolumeLifecycle
from lcsas.db.locations import ensure_location
from lcsas.db.queries import get_lost_volume_ids
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import (
    add_volume_copy,
    deprecate_copy,
    destroy_copy,
    get_copy_at_location,
    get_disc_retired_at,
    reinstate_copy,
)
from lcsas.db.volumes import create_volume, get_volume_by_id


@pytest.fixture
def conn(tmp_path: Path):
    """V1: VERIFIED, verified discs at Home and Bank."""
    c = get_connection(tmp_path / "catalog.db")
    create_all(c)
    for loc in ("Home", "Bank"):
        ensure_location(c, loc)
    vol = create_volume(c, "V1", "u1", "BD25", 25_000_000_000, "Home",
                        "VERIFIED")
    for loc in ("Home", "Bank"):
        add_volume_copy(c, vol.volume_id, loc,
                        last_verified_at="2026-11-01T00:00:00+00:00")
    yield c
    c.close()


def _notes(c, vid: int) -> list[str]:
    return [str(r[0]) for r in c.execute(
        "SELECT detail FROM volume_events WHERE volume_id = ? "
        "AND event_type = 'NOTE' ORDER BY event_id", (vid,))]


def test_a_deprecated_disc_with_another_in_service_comes_back(conn):
    deprecate_copy(conn, 1, "Home")
    was, revived = reinstate_copy(conn, 1, "Home")
    assert (was, revived) == ("deprecated", False)
    disc = get_copy_at_location(conn, 1, "Home")
    assert disc is not None and disc.status == "ACTIVE"
    assert disc.last_verified_at is not None  # kept: not a lost disc
    assert get_volume_by_id(conn, 1).status == "VERIFIED"
    assert _notes(conn, 1)[-1] == (
        "disc at Home put back in service (it was deprecated)")


def test_a_lost_volume_comes_back_burned_not_verified(conn):
    destroy_copy(conn, 1, "Home", lost=True)
    destroy_copy(conn, 1, "Bank", lost=True)
    assert 1 in get_lost_volume_ids(conn)

    was, revived = reinstate_copy(conn, 1, "Bank")
    assert (was, revived) == ("lost", True)
    assert 1 not in get_lost_volume_ids(conn)
    assert get_volume_by_id(conn, 1).status == "BURNED"
    disc = get_copy_at_location(conn, 1, "Bank")
    assert disc is not None and disc.status == "ACTIVE"
    # It was out of the owner's hands: read it back before relying on it.
    assert disc.last_verified_at is None
    # The other lost disc stays lost.
    other = get_copy_at_location(conn, 1, "Home")
    assert other is not None and other.status == "DESTROYED"


def test_a_destroyed_last_disc_comes_back_and_keeps_its_stamp(conn):
    destroy_copy(conn, 1, "Home")
    deprecate_copy(conn, 1, "Bank")
    was, revived = reinstate_copy(conn, 1, "Home")
    assert (was, revived) == ("destroyed", True)
    assert get_volume_by_id(conn, 1).status == "BURNED"
    disc = get_copy_at_location(conn, 1, "Home")
    assert disc is not None and disc.last_verified_at is not None


def test_a_volume_deprecated_by_consolidation_stays_deprecated(conn):
    # Another in-service volume holds V1's packs (it has none), so the
    # consolidation's deprecation is allowed.
    VolumeLifecycle(conn).consolidation_finished(1)
    conn.commit()
    # #1009: the consolidation deprecated its discs in service too.
    disc = get_copy_at_location(conn, 1, "Home")
    assert disc is not None and disc.status == "DEPRECATED"
    was, revived = reinstate_copy(conn, 1, "Home")
    assert (was, revived) == ("deprecated", False)
    assert get_volume_by_id(conn, 1).status == "DEPRECATED"
    assert 1 not in get_lost_volume_ids(conn)


def test_the_note_is_not_read_as_a_fate(conn):
    """get_disc_retired_at (the #666 receipt guard) reads the fate notes;
    the reinstate note must not count as one."""
    destroy_copy(conn, 1, "Home")
    retired = get_disc_retired_at(conn, 1, "Home")
    reinstate_copy(conn, 1, "Home")
    assert get_disc_retired_at(conn, 1, "Home") == retired


def test_reinstate_then_deprecate_again(conn):
    deprecate_copy(conn, 1, "Home")
    reinstate_copy(conn, 1, "Home")
    deprecate_copy(conn, 1, "Home")
    disc = get_copy_at_location(conn, 1, "Home")
    assert disc is not None and disc.status == "DEPRECATED"


@pytest.mark.parametrize("location, words", [
    ("Home", "already in service"),
    ("Nowhere", "No disc of V1 recorded at 'Nowhere'"),
])
def test_refused_for_a_disc_in_service_or_not_recorded(conn, location, words):
    before = conn.execute("SELECT COUNT(*) FROM volume_events").fetchone()[0]
    with pytest.raises(ValueError, match=words):
        reinstate_copy(conn, 1, location)
    assert conn.execute(
        "SELECT COUNT(*) FROM volume_events").fetchone()[0] == before


# ---------------------------------------------------------------------
# lcsas disc reinstate
# ---------------------------------------------------------------------


def _cli(db: Path, *argv: str, answer: str | None = "yes") -> int:
    from unittest.mock import patch

    from lcsas.cli.main import main

    def ask(_prompt: str) -> str:
        if answer is None:
            raise EOFError
        return answer

    with patch("builtins.input", ask):
        return main(["--catalog", str(db), "disc", "reinstate", *argv])


@pytest.fixture
def lost_db(tmp_path: Path) -> Path:
    """V1 is a lost volume: its only disc, at Home, recorded lost."""
    db = tmp_path / "catalog.db"
    c = get_connection(db)
    create_all(c)
    ensure_location(c, "Home")
    vol = create_volume(c, "V1", "u1", "BD25", 25_000_000_000, "Home",
                        "VERIFIED")
    add_volume_copy(c, vol.volume_id, "Home",
                    last_verified_at="2026-11-01T00:00:00+00:00")
    destroy_copy(c, vol.volume_id, "Home", lost=True)
    c.close()
    return db


def _state(db: Path) -> tuple[str, str]:
    c = get_connection(db)
    try:
        disc = get_copy_at_location(c, 1, "Home")
        assert disc is not None
        return get_volume_by_id(c, 1).status, disc.status
    finally:
        c.close()


def test_cli_asks_then_puts_a_lost_disc_back(lost_db: Path, caplog):
    assert _cli(lost_db, "V1", "Home") == 0
    text = caplog.text
    assert "it is recorded as lost" in text
    assert "V1 is then no longer a lost volume" in text
    assert "A lost disc was out of your hands" in text
    assert "as in service again (it was lost)" in text
    assert "V1 was a lost volume; with its disc at Home it is in service" in text
    assert "lcsas verify V1 --disc --location Home" in text
    assert _state(lost_db) == ("BURNED", "ACTIVE")


@pytest.mark.parametrize("answer, rc", [("no", 0), (None, 1)])
def test_cli_cancel_or_no_terminal_records_nothing(lost_db: Path, caplog,
                                                   answer, rc):
    assert _cli(lost_db, "V1", "Home", answer=answer) == rc
    assert _state(lost_db) == ("DEPRECATED", "DESTROYED")
    if answer is None:
        assert "add --yes" in caplog.text


def test_cli_yes_does_not_ask(lost_db: Path):
    def no_input(_prompt: str) -> str:
        raise AssertionError("asked")

    from unittest.mock import patch

    from lcsas.cli.main import main
    with patch("builtins.input", no_input):
        assert main(["--catalog", str(lost_db), "disc", "reinstate", "V1",
                     "Home", "--yes"]) == 0
    assert _state(lost_db) == ("BURNED", "ACTIVE")


def test_cli_refuses_a_disc_in_service(lost_db: Path, caplog):
    assert _cli(lost_db, "V1", "Home", "--yes") == 0
    caplog.clear()
    assert _cli(lost_db, "V1", "Home", "--yes") == 1
    assert "already in service. Nothing was recorded." in caplog.text


def test_cli_unknown_volume(lost_db: Path, caplog):
    assert _cli(lost_db, "NOPE", "Home") == 1
    assert "Volume 'NOPE' not found" in caplog.text
