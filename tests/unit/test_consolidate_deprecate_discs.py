"""#1009: ``consolidate --deprecate`` asks first, and deprecates the discs.

It is the step that cannot be undone (DEPRECATED has no way back in the
status graph, and ``disc reinstate`` leaves a volume deprecated by
consolidation DEPRECATED), so it names the volumes and their discs and
asks for 'yes', unless ``--yes``.  A refusal still comes before the
question.  Its discs in service become deprecated discs at every
location (CONTEXT.md), and the volume is a deprecated volume, not a lost
one (ADR 0003).
"""

from __future__ import annotations

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.locations import ensure_location
from lcsas.db.queries import get_lost_volume_ids
from lcsas.db.volume_copies import add_volume_copy
from tests.unit.test_cli_consolidate import (
    _replicate,
    _seed_db_with_volumes,
    _statuses,
)


@pytest.fixture
def archive(tmp_path):
    """Two VERIFIED source volumes, each with a disc at Home and at Bank,
    and a REPLICA volume holding all their packs, its discs at Home and
    at Bank read back."""
    db = tmp_path / "test.db"
    vol_ids = _seed_db_with_volumes(db, num_volumes=2, packs_per_volume=1)
    # Its discs read back at both places (#1178).
    _replicate(db, vol_ids, locations=("Home", "Bank"))
    conn = get_connection(str(db))
    try:
        ensure_location(conn, "Home")
        ensure_location(conn, "Bank")
        for vid in vol_ids:
            add_volume_copy(conn, vid, "Home", commit=False)
            add_volume_copy(conn, vid, "Bank", commit=False)
        conn.commit()
    finally:
        conn.close()
    return db, vol_ids


def _run(db, vol_ids, *flags):
    return main(["--catalog", str(db), "consolidate", *map(str, vol_ids),
                 "--media-type", "BD25", "--deprecate", *flags])


def _discs(db) -> dict[tuple[str, str], str]:
    conn = get_connection(str(db))
    try:
        return {(str(r[0]), str(r[1])): str(r[2]) for r in conn.execute(
            "SELECT v.label, vc.location, vc.status FROM volume_copies vc "
            "JOIN volumes v USING (volume_id)")}
    finally:
        conn.close()


def _answer(monkeypatch, reply: str | None) -> list[str]:
    asked: list[str] = []

    def fake_input(prompt: str) -> str:
        asked.append(prompt)
        if reply is None:
            raise EOFError
        return reply

    monkeypatch.setattr("builtins.input", fake_input)
    return asked


def test_deprecate_says_what_it_does_and_asks(archive, monkeypatch, caplog):
    db, vol_ids = archive
    asked = _answer(monkeypatch, "yes")
    caplog.clear()
    assert _run(db, vol_ids) == 0
    assert len(asked) == 1
    text = caplog.text
    assert ("This deprecates 2 source volume(s) (SRC_VOL_0, SRC_VOL_1): "
            "their packs are on the new volumes, so their discs are no "
            "longer needed.") in text
    assert ("Their 4 disc(s) in service become deprecated discs: SRC_VOL_0 "
            "at Bank, SRC_VOL_0 at Home, SRC_VOL_1 at Bank, SRC_VOL_1 at "
            "Home.") in text
    assert "It cannot be undone" in text
    assert "Marked 2 source volume(s) as DEPRECATED and 4 disc(s) as " \
           "deprecated." in text
    assert _statuses(db, vol_ids) == ["DEPRECATED", "DEPRECATED"]


def test_the_old_discs_are_deprecated_at_every_location(archive, monkeypatch):
    db, vol_ids = archive
    assert _run(db, vol_ids, "--yes") == 0
    discs = _discs(db)
    for label in ("SRC_VOL_0", "SRC_VOL_1"):
        assert discs[(label, "Home")] == "DEPRECATED"
        assert discs[(label, "Bank")] == "DEPRECATED"
    conn = get_connection(str(db))
    try:
        # A deprecated volume, not a lost one.
        assert not get_lost_volume_ids(conn) & set(vol_ids)
        notes = [str(r[0]) for r in conn.execute(
            "SELECT detail FROM volume_events WHERE volume_id = ? "
            "AND event_type = 'NOTE' ORDER BY event_id", (vol_ids[0],))]
    finally:
        conn.close()
    assert notes[-3:] == [
        "Status changed: VERIFIED → DEPRECATED",
        "disc at Bank recorded as deprecated (its volume was deprecated by "
        "consolidation)",
        "disc at Home recorded as deprecated (its volume was deprecated by "
        "consolidation)",
    ]


def test_volume_impact_shows_the_old_disc_deprecated(archive, caplog):
    db, vol_ids = archive
    assert _run(db, vol_ids, "--yes") == 0
    caplog.clear()
    assert main(["--catalog", str(db), "volume", "impact", "SRC_VOL_0"]) == 0
    assert "[ACTIVE]" not in caplog.text
    assert "[DEPRECATED]" in caplog.text


def test_no_answers_no(archive, monkeypatch, caplog):
    db, vol_ids = archive
    _answer(monkeypatch, "no")
    caplog.clear()
    assert _run(db, vol_ids) == 0
    assert "Consolidation canceled. Nothing was deprecated." in caplog.text
    assert _statuses(db, vol_ids) == ["VERIFIED", "VERIFIED"]
    assert set(_discs(db).values()) == {"ACTIVE"}


def test_no_terminal_needs_yes(archive, monkeypatch, caplog):
    db, vol_ids = archive
    _answer(monkeypatch, None)
    caplog.clear()
    assert _run(db, vol_ids) == 1
    assert "Nothing was deprecated." in caplog.text
    assert "pass --yes" in caplog.text
    assert _statuses(db, vol_ids) == ["VERIFIED", "VERIFIED"]
    assert set(_discs(db).values()) == {"ACTIVE"}


def test_a_refusal_comes_before_the_question(tmp_path, monkeypatch, caplog):
    """A pack on no other volume: refused with nothing asked, and no
    volume or disc changes."""
    db = tmp_path / "test.db"
    vol_ids = _seed_db_with_volumes(db, num_volumes=2, packs_per_volume=1)
    _replicate(db, vol_ids[:1])
    conn = get_connection(str(db))
    try:
        ensure_location(conn, "Home")
        add_volume_copy(conn, vol_ids[0], "Home")
    finally:
        conn.close()
    asked = _answer(monkeypatch, "yes")
    caplog.clear()
    assert _run(db, vol_ids) == 1
    assert asked == []
    assert "This deprecates" not in caplog.text
    assert "Nothing was deprecated." in caplog.text
    assert _statuses(db, vol_ids) == ["VERIFIED", "VERIFIED"]
    assert _discs(db) == {("SRC_VOL_0", "Home"): "ACTIVE",
                          ("REPLICA_VOL", "Home"): "ACTIVE"}


def test_a_volume_with_no_disc_in_service_says_so(tmp_path, monkeypatch, caplog):
    db = tmp_path / "test.db"
    vol_ids = _seed_db_with_volumes(db, num_volumes=1, packs_per_volume=1)
    _replicate(db, vol_ids)
    caplog.clear()
    assert _run(db, vol_ids, "--yes") == 0
    assert "No disc of them is in service." in caplog.text
    assert "Marked 1 source volume(s) as DEPRECATED." in caplog.text


def test_lifecycle_deprecates_only_discs_in_service(tmp_path):
    """consolidation_finished: ACTIVE discs become DEPRECATED; a disc
    already destroyed stays DESTROYED."""
    from lcsas.db.lifecycle import VolumeLifecycle

    db = tmp_path / "test.db"
    vol_ids = _seed_db_with_volumes(db, num_volumes=1, packs_per_volume=1)
    _replicate(db, vol_ids)
    conn = get_connection(str(db))
    try:
        ensure_location(conn, "Home")
        ensure_location(conn, "Bank")
        add_volume_copy(conn, vol_ids[0], "Home", commit=False)
        add_volume_copy(conn, vol_ids[0], "Bank", commit=False)
        conn.execute("UPDATE volume_copies SET status = 'DESTROYED' "
                     "WHERE location = 'Bank'")
        conn.commit()
        VolumeLifecycle(conn).consolidation_finished(vol_ids[0])
        conn.commit()
        got = dict(conn.execute(
            "SELECT location, status FROM volume_copies WHERE volume_id = ?",
            (vol_ids[0],)))
    finally:
        conn.close()
    assert got == {"Home": "DEPRECATED", "Bank": "DESTROYED"}
