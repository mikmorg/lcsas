"""Tests for db/sessions.py — burn session management."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import lcsas
from lcsas.db.locations import ensure_location
from lcsas.db.schema import migrate
from lcsas.db.sessions import (
    add_session_volume,
    create_session,
    get_latest_session,
    get_session,
    get_session_volumes,
    list_sessions,
    resolve_session_id,
    update_session_status,
    update_session_volume_iso,
)
from lcsas.db.volume_events import add_event
from lcsas.db.volumes import create_volume
from lcsas.utils.labels import generate_uuid
from tests.unit.older_catalog import as_older


class TestSessionCRUD:
    def test_create_and_get(self, conn):
        s = create_session(conn, "MDISC100", "/mnt/staging/s1",
                           session_id="2026-02-14T19:30:00")
        assert s.session_id == "2026-02-14T19:30:00"
        assert s.media_type == "MDISC100"
        assert s.status == "STAGED"
        assert s.staging_dir == "/mnt/staging/s1"

        fetched = get_session(conn, "2026-02-14T19:30:00")
        assert fetched.session_id == s.session_id

    def test_auto_session_id(self, conn):
        s = create_session(conn, "TEST_TINY", "/tmp/staging")
        assert len(s.session_id) > 0

    def test_get_latest(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="2026-01-01T00:00:00")
        create_session(conn, "TEST_TINY", "/tmp/s2", session_id="2026-02-01T00:00:00")
        # Manually set different created_at timestamps to ensure deterministic order
        conn.execute(
            "UPDATE burn_sessions SET created_at = ? WHERE session_id = ?",
            ("2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
        conn.execute(
            "UPDATE burn_sessions SET created_at = ? WHERE session_id = ?",
            ("2026-02-01T00:00:00", "2026-02-01T00:00:00"),
        )
        conn.commit()

        latest = get_latest_session(conn)
        assert latest.session_id == "2026-02-01T00:00:00"

    def test_get_latest_no_sessions_raises(self, conn):
        with pytest.raises(ValueError, match="No sessions"):
            get_latest_session(conn)

    def test_resolve_latest(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        resolved = resolve_session_id(conn, "latest")
        assert resolved == "s1"

    def test_resolve_explicit(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="explicit_id")
        resolved = resolve_session_id(conn, "explicit_id")
        assert resolved == "explicit_id"

    def test_resolve_nonexistent_raises(self, conn):
        with pytest.raises(ValueError):
            resolve_session_id(conn, "nonexistent")

    def test_resolve_the_staging_folder_form(self, conn):
        """#1009: the staging folder is the ID with each ':' as '-'; that
        form names the session too, and resolves to the stored ID."""
        from lcsas.utils.labels import generate_session_id

        sid = generate_session_id()
        assert ":" in sid
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id=sid)
        assert resolve_session_id(conn, sid.replace(":", "-")) == sid
        assert resolve_session_id(conn, sid) == sid

    def test_resolve_a_folder_form_matching_two_sessions_refuses(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/a", session_id="2026-01-01T10:00")
        create_session(conn, "TEST_TINY", "/tmp/b", session_id="2026-01-01T10-00")
        # The exact ID wins; the dash form matches both, so it is refused.
        assert resolve_session_id(conn, "2026-01-01T10-00") == "2026-01-01T10-00"
        create_session(conn, "TEST_TINY", "/tmp/c", session_id="2026-01-01T11:00:00")
        create_session(conn, "TEST_TINY", "/tmp/d", session_id="2026-01-01T11-00:00")
        with pytest.raises(ValueError, match="matches several burn sessions"):
            resolve_session_id(conn, "2026-01-01T11-00-00")

    def test_update_status(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        update_session_status(conn, "s1", "CLEANED")
        s = get_session(conn, "s1")
        assert s.status == "CLEANED"

    @pytest.mark.parametrize("status", ["PARTIAL", "COMPLETE"])
    def test_a_derived_status_is_never_stored(self, conn, status):
        """#1216: fails if a caller may store it again."""
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        with pytest.raises(ValueError, match="is not stored"):
            update_session_status(conn, "s1", status)

    def test_list_sessions(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        create_session(conn, "TEST_TINY", "/tmp/s2", session_id="s2")

        all_sessions = list_sessions(conn)
        assert len(all_sessions) == 2

    def test_list_sessions_filtered(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        create_session(conn, "TEST_TINY", "/tmp/s2", session_id="s2")
        update_session_status(conn, "s2", "CLEANED")

        staged = list_sessions(conn, status_filter="STAGED")
        assert len(staged) == 1
        assert staged[0].session_id == "s1"


class TestSessionProgress:
    """#1216, #1334: how far a session is comes from its volumes, each
    time it is read.  It was stored at the end of a burn, an import and a
    rebuild, each with its own rule, and went stale."""

    @pytest.mark.parametrize("stored", ["STAGED", "PARTIAL", "COMPLETE"])
    @pytest.mark.parametrize("volumes, shown", [
        ([], "STAGED"),
        (["STAGING"], "STAGED"),
        (["BURNING"], "STAGED"),
        (["STAGING", "BURNING"], "STAGED"),
        (["STAGING failed"], "PARTIAL"),
        (["STAGING iso check failed"], "STAGED"),
        (["VERIFIED", "STAGING"], "PARTIAL"),
        (["BURNED", "BURNING"], "PARTIAL"),
        (["BURNED"], "COMPLETE"),
        (["VERIFIED", "BURNED"], "COMPLETE"),
        (["VERIFIED failed"], "COMPLETE"),
        (["CONSOLIDATING", "DEPRECATED"], "COMPLETE"),
    ])
    def test_the_status_of_each_state(self, conn, stored, volumes, shown):
        """A PARTIAL or COMPLETE an older LCSAS stored counts for
        nothing, before the catalog is upgraded and after (schema v13
        stores neither)."""
        ensure_location(conn, "Home")
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        create_session(conn, "TEST_TINY", "/tmp/s2", session_id="other")
        for i, text in enumerate(volumes):
            status, _, what = text.partition(" ")
            vol = create_volume(conn, f"V{i}", generate_uuid(), "TEST_TINY",
                                1_000_000, status=status)
            add_session_volume(conn, "s1", vol.volume_id, f"/tmp/V{i}.iso")
            if what == "failed":
                add_event(conn, vol.volume_id, "VERIFY_FAIL", location="Home")
            elif what:
                add_event(conn, vol.volume_id, "VERIFY_FAIL",
                          detail="ISO verify: /tmp/x.iso")
        as_older(conn, 12)
        conn.execute("UPDATE burn_sessions SET status = ? "
                     "WHERE session_id = 's1'", (stored,))
        conn.commit()
        for _ in ("as it is", "upgraded"):
            assert get_session(conn, "s1").status == shown
            assert {s.session_id: s.status for s in list_sessions(conn)} == {
                "s1": shown, "other": "STAGED"}
            assert [s.session_id for s in list_sessions(conn, shown)
                    if s.session_id == "s1"] == ["s1"]
            for other in {"STAGED", "PARTIAL", "COMPLETE",
                          "CLEANED"} - {shown}:
                assert "s1" not in [s.session_id
                                    for s in list_sessions(conn, other)]
            migrate(conn)
        assert {r[0] for r in conn.execute(
            "SELECT status FROM burn_sessions")} == {"STAGED"}

    def test_cleaned_stays_cleaned(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        vol = create_volume(conn, "V", generate_uuid(), "TEST_TINY",
                            1_000_000, status="VERIFIED")
        add_session_volume(conn, "s1", vol.volume_id, "/tmp/V.iso")
        update_session_status(conn, "s1", "CLEANED")
        assert get_session(conn, "s1").status == "CLEANED"
        assert [s.session_id for s in list_sessions(conn, "CLEANED")] == ["s1"]

    def test_only_sessions_py_writes_the_status(self):
        """Fails if another module updates the column by itself again."""
        src = Path(lcsas.__file__).parent
        writers = sorted(
            p.relative_to(src).as_posix() for p in src.rglob("*.py")
            if re.search(r"UPDATE\s+burn_sessions\s+SET\s+status",
                         p.read_text(encoding="utf-8")))
        # The v13 upgrade turns the old statuses into STAGED, once.
        assert writers == ["db/migrate_v13.py", "db/sessions.py"]


class TestSessionVolumes:
    def test_add_and_get(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        vol = create_volume(conn, "VOL_001", generate_uuid(),
                            "TEST_TINY", 1_000_000)
        sv = add_session_volume(conn, "s1", vol.volume_id,
                                "/tmp/s1/VOL_001.iso", "abc123")
        assert sv.session_id == "s1"
        assert sv.volume_id == vol.volume_id
        assert sv.iso_sha256 == "abc123"

    def test_get_session_volumes(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        v1 = create_volume(conn, "V1", generate_uuid(), "TEST_TINY", 1_000_000)
        v2 = create_volume(conn, "V2", generate_uuid(), "TEST_TINY", 1_000_000)
        add_session_volume(conn, "s1", v1.volume_id, "/tmp/V1.iso")
        add_session_volume(conn, "s1", v2.volume_id, "/tmp/V2.iso")

        vols = get_session_volumes(conn, "s1")
        assert len(vols) == 2

    def test_update_session_volume_iso(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        vol = create_volume(conn, "V1", generate_uuid(), "TEST_TINY", 1_000_000)
        add_session_volume(conn, "s1", vol.volume_id, "/tmp/V1.iso")

        update_session_volume_iso(
            conn, "s1", vol.volume_id, "/tmp/V1.iso", "deadbeef", 4096,
        )
        vols = get_session_volumes(conn, "s1")
        assert vols[0].iso_sha256 == "deadbeef"
        assert vols[0].iso_size_bytes == 4096



def test_a_receipt_naming_the_folder_form_joins_its_session(tmp_path):
    """#1009: ``burn-iso --session`` records what the owner typed, which
    may be the staging folder's dash form; the import joins it to the
    session with the stored (colon) ID, not merely the newest one."""
    from lcsas.burn.receipt_import import receipt_session
    from lcsas.db.connection import get_connection
    from lcsas.db.schema import create_all
    from lcsas.db.sessions import add_session_volume, create_session
    from lcsas.db.volumes import create_volume

    conn = get_connection(tmp_path / "c.db")
    create_all(conn)
    vol = create_volume(conn, "V1", "u1", "TEST_TINY", 2_097_152, "Home",
                        "STAGING")
    old = "2026-01-01T10:00:00.000001+00:00-aaaa0001"
    new = "2026-02-01T10:00:00.000001+00:00-bbbb0002"
    for sid, created in ((old, "2026-01-01"), (new, "2026-02-01")):
        create_session(conn, "TEST_TINY", "/tmp", session_id=sid)
        conn.execute("UPDATE burn_sessions SET created_at = ? "
                     "WHERE session_id = ?", (created, sid))
        add_session_volume(conn, sid, vol.volume_id, iso_path="/x.iso",
                           iso_sha256="")
    conn.commit()
    assert receipt_session(conn, vol.volume_id, old.replace(":", "-")) == old
    assert receipt_session(conn, vol.volume_id, old) == old
    assert receipt_session(conn, vol.volume_id, "") == new
    conn.close()
