"""Tests for db/sessions.py — burn session management."""

from __future__ import annotations

import pytest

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
from lcsas.db.volumes import create_volume
from lcsas.utils.labels import generate_uuid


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
        update_session_status(conn, "s1", "COMPLETE")
        s = get_session(conn, "s1")
        assert s.status == "COMPLETE"

    def test_list_sessions(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        create_session(conn, "TEST_TINY", "/tmp/s2", session_id="s2")

        all_sessions = list_sessions(conn)
        assert len(all_sessions) == 2

    def test_list_sessions_filtered(self, conn):
        create_session(conn, "TEST_TINY", "/tmp/s1", session_id="s1")
        create_session(conn, "TEST_TINY", "/tmp/s2", session_id="s2")
        update_session_status(conn, "s2", "COMPLETE")

        staged = list_sessions(conn, status_filter="STAGED")
        assert len(staged) == 1
        assert staged[0].session_id == "s1"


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
    from lcsas.cli.commands.catalog import _receipt_session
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
    assert _receipt_session(conn, vol.volume_id, old.replace(":", "-")) == old
    assert _receipt_session(conn, vol.volume_id, old) == old
    assert _receipt_session(conn, vol.volume_id, "") == new
    conn.close()
