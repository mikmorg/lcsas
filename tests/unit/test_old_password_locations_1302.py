"""#1302 (recovery-ops-11): after a password change, ``status`` names each
location where no disc was staged since.

Its warning ended once any one location had been staged: another location,
held back by its minimum fill, kept only discs that open with the old
password, and nothing said so.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from lcsas.db.connection import get_connection
from lcsas.db.password_state import old_password_locations
from lcsas.db.repos import (
    get_repo,
    register_repo,
    restore_key_record,
    set_encryption_key_id,
    set_repo_status,
)
from tests.unit.password_state_archive import (
    KEY_NOW,
    KEY_OLD,
    SPLIT_2_OF_3,
    Archive,
    Repo,
    archive,
    said,
)
from tests.unit.test_cli_key import (
    PASSWORD,
    _make_key_file,
    _share_card_files,
    _write_pw_file,
)
from tests.unit.unverified_stage import STAGE

LINE = ("WARNING: the discs at {at} may open only with the old password of "
        "'photos'")
BEFORE = "2020-01-01T00:00:00.000+00:00"


def _burned(a: Archive, *locations: str, created: str = BEFORE) -> None:
    """A verified volume with a pack of photos, made at *created*, with a
    disc at each of *locations*."""
    conn = get_connection(a.db)
    n = conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0] + 900
    vid = conn.execute(
        "INSERT INTO volumes (label, uuid, media_type, capacity_bytes, "
        "status, location, created_at) VALUES (?, ?, 'TEST_TINY', 1000, "
        "'VERIFIED', ?, ?)",
        (f"T_2020_{n:04d}", f"uuid-{n}", locations[0], created)).lastrowid
    (pack,) = conn.execute(
        "SELECT MIN(pack_id) FROM packs WHERE repo_id = ?",
        (a.repo_id("photos"),)).fetchone()
    conn.execute("INSERT INTO volume_packs VALUES (?, ?)", (vid, pack))
    for where in locations:
        conn.execute("INSERT OR IGNORE INTO locations (name) VALUES (?)",
                     (where,))
        conn.execute(
            "INSERT INTO volume_copies (volume_id, location, burn_date, "
            "last_verified_at) VALUES (?, ?, ?, ?)",
            (vid, where, created, created))
    conn.commit()
    conn.close()


def _status(
    a: Archive, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> tuple[list[str], list[dict[str, Any]]]:
    with said(caplog) as logged:
        assert a.run("status") == 0
    capsys.readouterr()
    assert a.run("status", "--json") == 0
    doc = json.loads(capsys.readouterr().out)
    return ([t for _lv, t in logged if "may open only with the old password of" in t],
            doc["old_password_only"])


def _changed_at(a: Archive) -> str | None:
    ((when,),) = a.sql("SELECT key_changed_at FROM repositories "
                       "WHERE name = 'photos'")
    return when


def test_each_location_is_named_until_it_has_a_newer_disc(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    a = archive(tmp_path, [Repo("photos", recorded_key=KEY_OLD, packs=2)])
    _burned(a, "Home", "Bank")
    # The change is not recorded yet: the older warning covers it.
    assert _status(a, caplog, capsys) == ([], [])
    assert a.stage() == 0
    changed = _changed_at(a)
    assert changed is not None
    lines, doc = _status(a, caplog, capsys)
    assert [line.startswith(LINE.format(at=at))
            for line, at in zip(lines, ("Bank", "Home"), strict=True)] == [
        True, True]
    assert "'lcsas stage --for-location Bank'" in lines[0]
    assert "A META disc made since the change opens" in lines[0]
    assert "Keep the old password card" in lines[0]
    assert doc == [{"repository": "photos", "location": at,
                    "changed_on": changed[:10]} for at in ("Bank", "Home")]

    # A volume made since, burned for Home: Bank still has none.
    _burned(a, "Home", created="2999-01-01T00:00:00.000+00:00")
    lines, doc = _status(a, caplog, capsys)
    assert [e["location"] for e in doc] == ["Bank"]
    assert len(lines) == 1 and lines[0].startswith(LINE.format(at="Bank"))
    _burned(a, "Bank", created="2999-01-01T00:00:00.000+00:00")
    assert _status(a, caplog, capsys) == ([], [])


def test_the_volume_of_the_stage_that_records_the_change_counts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Its key files are the new ones, so its disc opens with the new
    password: the change is dated before the volume, not after."""
    a = archive(tmp_path, [Repo("photos", recorded_key=KEY_OLD, packs=2)])
    assert a.stage() == 0
    ((made,),) = a.sql("SELECT created_at FROM volumes")
    changed = _changed_at(a)
    assert changed is not None and changed <= made
    a.sql("UPDATE volumes SET status = 'VERIFIED'")
    a.sql("INSERT INTO volume_copies (volume_id, location, burn_date) "
          "SELECT volume_id, 'Home', created_at FROM volumes")
    assert _status(a, caplog, capsys) == ([], [])


def test_a_stage_that_makes_no_volume_records_no_change(
    tmp_path: Path,
) -> None:
    a = archive(tmp_path, [Repo("photos", recorded_key=KEY_OLD)])
    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.create_iso",
               side_effect=RuntimeError("mastering failed (test)")):
        assert a.run(*STAGE) == 1
    assert a.sql("SELECT encryption_key_id, key_changed_at "
                 "FROM repositories") == [(KEY_OLD, None)]


def test_a_retired_repository_is_not_named(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    a = archive(tmp_path, [Repo("photos", recorded_key=KEY_NOW)])
    _burned(a, "Home")
    conn = get_connection(a.db)
    set_encryption_key_id(conn, a.repo_id("photos"), "f" * 64,
                          password_changed=True)
    set_encryption_key_id(conn, a.repo_id("photos"), KEY_NOW,
                          password_changed=True)
    conn.close()
    assert len(_status(a, caplog, capsys)[1]) == 1
    conn = get_connection(a.db)
    set_repo_status(conn, a.repo_id("photos"), "retired")
    conn.close()
    assert _status(a, caplog, capsys) == ([], [])


@pytest.mark.parametrize("record_existing", [False, True])
@pytest.mark.parametrize("old_key_there", [False, True])
def test_a_split_dates_a_change_only_when_the_old_key_file_is_gone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    old_key_there: bool, record_existing: bool,
) -> None:
    """'repo add' records the first key file by name, and a split the one
    its password opens.  With both in the mirror every burned disc carries
    both, so no password changed; with the old one gone, it did."""
    pw = _write_pw_file(tmp_path / "photos.pw")
    a = archive(tmp_path / "x", [Repo(
        "photos", table=f'password_file = "{pw}"\n{SPLIT_2_OF_3}',
        recorded_key=KEY_OLD)])
    keys = a.mirror("photos") / "keys"
    _make_key_file(keys, PASSWORD, KEY_NOW)
    if old_key_there:
        _make_key_file(keys, b"another password", KEY_OLD)
    _burned(a, "Home")
    cards = tmp_path / "cards"
    assert a.run("password", "split", "--repo", "photos",
                 "--output", str(cards)) == 0
    if record_existing:  # the same split, with the older key file recorded
        a.sql("UPDATE repositories SET encryption_key_id = ?, "
              "key_changed_at = NULL", (KEY_OLD,))
        first, second, _third = _share_card_files(cards, "photos")
        assert a.run("password", "split", "--repo", "photos",
                     "--record-existing", "--share-file", str(first),
                     "--share-file", str(second)) == 0
    assert a.sql("SELECT encryption_key_id FROM repositories") == [(KEY_NOW,)]
    assert (_changed_at(a) is None) is old_key_there
    lines, doc = _status(a, caplog, capsys)
    at = [] if old_key_there else ["Home"]
    assert [e["location"] for e in doc] == at
    assert len(lines) == len(at)


@pytest.mark.parametrize(("old", "new", "gone", "changed"), [
    ("", KEY_NOW, True, False),           # the first key file
    (KEY_NOW, KEY_NOW, True, False),      # the same one again
    (".DS_Store", KEY_NOW, True, False),  # a stray file, no key (#1220)
    (KEY_OLD, KEY_NOW, False, False),     # both are in the mirror
    (KEY_OLD, KEY_NOW, True, True),
])
def test_what_counts_as_a_change(
    memory_db: sqlite3.Connection, old: str, new: str, gone: bool,
    changed: bool,
) -> None:
    register_repo(memory_db, "r", "photos", "/m", old)
    before = get_repo(memory_db, "r")
    assert before.key_changed_at is None
    set_encryption_key_id(memory_db, "r", new, password_changed=gone)
    after = get_repo(memory_db, "r")
    assert after.encryption_key_id == new
    assert (after.key_changed_at is not None) is changed
    restore_key_record(memory_db, before)
    assert get_repo(memory_db, "r") == before


def _three_locations(
    conn: sqlite3.Connection, packs: int, dates: dict[str, list[str]],
) -> None:
    """A repository whose password changed on 2026-06-01, its *packs* packs
    each on one volume; *dates*: when the volumes of a location were made."""
    register_repo(conn, "r", "photos", "/m", KEY_NOW)
    conn.execute("UPDATE repositories SET key_changed_at = "
                 "'2026-06-01T00:00:00.000+00:00'")
    vids = []
    for where, made in dates.items():
        conn.execute("INSERT OR IGNORE INTO locations (name) VALUES (?)",
                     (where,))
        for date in made:
            vid = conn.execute(
                "INSERT INTO volumes (label, uuid, media_type, "
                "capacity_bytes, status, created_at) VALUES "
                "(?, ?, 'BD25', 1, 'VERIFIED', ?)",
                (f"V{len(vids)}", f"u{len(vids)}", date)).lastrowid
            conn.execute(
                "INSERT INTO volume_copies (volume_id, location, burn_date) "
                "VALUES (?, ?, '2026-01-02')", (vid, where))
            vids.append(vid)
    for n in range(packs):
        pack = conn.execute(
            "INSERT INTO packs (sha256, repo_id, size_bytes) "
            "VALUES (?, 'r', 1)", (f"{n:064x}",)).lastrowid
        conn.execute("INSERT INTO volume_packs (volume_id, pack_id) "
                     "VALUES (?, ?)", (vids[n % len(vids)], pack))


@pytest.mark.parametrize("newest", ["2026-01-01", "2026-07-01"])
def test_the_answer_does_not_cost_a_walk_for_each_pack(
    memory_db: sqlite3.Connection, newest: str,
) -> None:
    """A change stays on record for good, so every later ``status`` asks.
    Each pack once walked the discs of its location: with 60,000 packs that
    was 18 seconds.  Counted in SQLite's own steps, not in seconds."""
    _three_locations(memory_db, 2000, {
        where: ["2026-01-01"] * 19 + [newest]
        for where in ("Bank", "Home", "Loft")})
    thousands = []
    memory_db.set_progress_handler(lambda: thousands.append(1), 1000)
    found = old_password_locations(memory_db, {})
    memory_db.set_progress_handler(None, 0)
    assert [o.location for o in found] == (
        ["Bank", "Home", "Loft"] if newest < "2026-06" else [])
    assert len(thousands) < 100


def test_an_unreadable_date_is_no_newer_disc(
    memory_db: sqlite3.Connection,
) -> None:
    _three_locations(memory_db, 6, {
        "Bank": ["no date"], "Home": ["no date", "2026-01-01"],
        "Loft": ["no date", "2026-07-01"]})
    assert [o.location for o in old_password_locations(memory_db, {})] == [
        "Bank", "Home"]
    # Nor is anything known to be made since a change with no readable date.
    memory_db.execute("UPDATE repositories SET key_changed_at = 'no date'")
    assert [o.location for o in old_password_locations(memory_db, {})] == [
        "Bank", "Home", "Loft"]
