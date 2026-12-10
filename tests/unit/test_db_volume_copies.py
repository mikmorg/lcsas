"""Tests for db/volume_copies.py — volume copy tracking."""

from __future__ import annotations

import json

import pytest

from lcsas.db.connection import get_memory_connection
from lcsas.db.locations import create_location
from lcsas.db.schema import create_all
from lcsas.db.volume_copies import (
    add_volume_copy,
    deprecate_copy,
    destroy_copy,
    get_copies_for_volume,
    get_iso_sha256_for_label,
    move_volume_copy,
)
from lcsas.db.volume_events import get_events_for_volume
from lcsas.db.volumes import create_volume, get_volume_by_id
from lcsas.utils.labels import generate_uuid
from tests.unit.volume_status import update_status


@pytest.fixture
def conn():
    c = get_memory_connection()
    create_all(c)
    create_location(c, "Home_Shelf")
    create_location(c, "Offsite_Safe")
    create_location(c, "Bank_Vault")
    yield c
    c.close()


@pytest.fixture
def volume(conn):
    return create_volume(
        conn, label="TEST_001", uuid=generate_uuid(),
        media_type="TEST_TINY", capacity_bytes=1_000_000,
    )


class TestVolumeCopyCRUD:
    def test_add_and_get(self, conn, volume):
        copy = add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        assert copy.volume_id == volume.volume_id
        assert copy.location == "Home_Shelf"
        assert copy.status == "ACTIVE"

    def test_multiple_copies_same_volume(self, conn, volume):
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        add_volume_copy(conn, volume.volume_id, "Offsite_Safe")

        copies = get_copies_for_volume(conn, volume.volume_id)
        assert len(copies) == 2
        locations = {c.location for c in copies}
        assert locations == {"Home_Shelf", "Offsite_Safe"}

    def test_duplicate_location_upserts(self, conn, volume):
        """Re-burning at the same location replaces the disc in service
        there instead of raising.  Since schema v11 (#969) the new disc
        is a new row and the one it replaces is kept, deprecated."""
        first = add_volume_copy(conn, volume.volume_id, "Home_Shelf",
                                notes="first burn")
        copy2 = add_volume_copy(conn, volume.volume_id, "Home_Shelf",
                                notes="re-burn")
        copies = get_copies_for_volume(conn, volume.volume_id)
        assert len(copies) == 1
        assert copies[0].notes == "re-burn"
        assert copy2.id != first.id
        everything = get_copies_for_volume(conn, volume.volume_id,
                                           active_only=False)
        assert [(c.id, c.status) for c in everything] == [
            (first.id, "DEPRECATED"), (copy2.id, "ACTIVE")]
        assert copy2.volume_id == volume.volume_id
        assert copy2.location == "Home_Shelf"
        assert copy2.notes == "re-burn"
        assert copy2.status == "ACTIVE"

    def test_upsert_never_nulls_existing_iso_sha256(self, conn, volume):
        """FMA-04: an upsert without a hash must not blank the recorded
        one — that hash is the portable verify fallback's only evidence.
        An upsert WITH a hash still replaces (new disc, new image)."""
        add_volume_copy(
            conn, volume.volume_id, "Home_Shelf",
            iso_sha256="a" * 64, iso_size_bytes=1000,
        )

        # Re-burn recorded without evidence (legacy caller): preserved.
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        copies = get_copies_for_volume(conn, volume.volume_id)
        assert len(copies) == 1
        assert copies[0].iso_sha256 == "a" * 64
        assert copies[0].iso_size_bytes == 1000

        # Re-burn recorded with fresh evidence: replaced.
        add_volume_copy(
            conn, volume.volume_id, "Home_Shelf",
            iso_sha256="b" * 64, iso_size_bytes=2000,
        )
        copies = get_copies_for_volume(conn, volume.volume_id)
        assert copies[0].iso_sha256 == "b" * 64
        assert copies[0].iso_size_bytes == 2000

    def test_upsert_blank_media_serial_preserves_existing(self, conn, volume):
        """FMA-04 companion: media_serial defaults to '' (not None).
        Since schema v11 (#969) a re-burn is a new disc with its own
        media batch: the replaced disc keeps its batch, and the new one
        has none unless given (a batch is the blank disc's lot, not the
        volume's)."""
        first = add_volume_copy(
            conn, volume.volume_id, "Home_Shelf", media_serial="SER123",
        )
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        copies = get_copies_for_volume(conn, volume.volume_id)
        assert copies[0].media_serial == ""
        old = [c for c in get_copies_for_volume(conn, volume.volume_id,
                                                active_only=False)
               if c.id == first.id]
        assert old[0].media_serial == "SER123"

        add_volume_copy(
            conn, volume.volume_id, "Home_Shelf", media_serial="SER456",
        )
        copies = get_copies_for_volume(conn, volume.volume_id)
        assert copies[0].media_serial == "SER456"

    def test_move_volume_copy(self, conn, volume):
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        move_volume_copy(conn, volume.volume_id, "Home_Shelf", "Offsite_Safe")

        copies = get_copies_for_volume(conn, volume.volume_id)
        assert len(copies) == 1
        assert copies[0].location == "Offsite_Safe"
        assert "Moved from Home_Shelf" in copies[0].notes

    def test_move_nonexistent_raises(self, conn, volume):
        with pytest.raises(ValueError, match="No in-service disc"):
            move_volume_copy(conn, volume.volume_id, "Home_Shelf", "Offsite_Safe")

    def test_move_emits_location_move_event(self, conn, volume):
        """move_volume_copy must emit exactly one LOCATION_MOVE event row
        capturing the from and to locations (audit trail — issue #16)."""
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")

        move_volume_copy(conn, volume.volume_id, "Home_Shelf", "Offsite_Safe")

        move_events = get_events_for_volume(
            conn, volume.volume_id, event_type="LOCATION_MOVE"
        )
        assert len(move_events) == 1
        ev = move_events[0]
        assert ev.volume_id == volume.volume_id
        assert ev.event_type == "LOCATION_MOVE"
        # The new location is recorded on the dedicated column …
        assert ev.location == "Offsite_Safe"
        # … and the original location is captured in detail (JSON payload).
        payload = json.loads(ev.detail)
        assert payload["from_location"] == "Home_Shelf"
        assert payload["to_location"] == "Offsite_Safe"
        # Timestamp must be populated.
        assert ev.event_date

    def test_deprecate_copy(self, conn, volume):
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        deprecate_copy(conn, volume.volume_id, "Home_Shelf")

        active = get_copies_for_volume(conn, volume.volume_id, active_only=True)
        assert len(active) == 0

        all_copies = get_copies_for_volume(conn, volume.volume_id, active_only=False)
        assert len(all_copies) == 1
        assert all_copies[0].status == "DEPRECATED"

    def test_destroy_copy(self, conn, volume):
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        destroy_copy(conn, volume.volume_id, "Home_Shelf")

        all_copies = get_copies_for_volume(conn, volume.volume_id, active_only=False)
        assert all_copies[0].status == "DESTROYED"


# ────────────────────────────────────────────────────────────────────
#  Last-copy auto-demotion — BURN-10
# ────────────────────────────────────────────────────────────────────


class TestLastCopyAutoDemotion:
    """Losing a volume's last ACTIVE copy demotes the volume itself."""

    def test_destroy_last_copy_demotes_volume(self, conn, volume):
        """Last copy destroyed → volume DEPRECATED + NOTE audit event."""
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        demoted = destroy_copy(conn, volume.volume_id, "Home_Shelf")
        assert demoted is True

        vol = get_volume_by_id(conn, volume.volume_id)
        assert vol.status == "DEPRECATED"

        events = get_events_for_volume(conn, volume.volume_id, event_type="NOTE")
        assert any(
            "auto-deprecated" in e.detail and "Home_Shelf" in e.detail
            for e in events
        )

    def test_destroy_with_remaining_active_copy_no_demotion(self, conn, volume):
        """A second ACTIVE copy elsewhere keeps the volume alive."""
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        add_volume_copy(conn, volume.volume_id, "Offsite_Safe")
        demoted = destroy_copy(conn, volume.volume_id, "Home_Shelf")
        assert demoted is False

        vol = get_volume_by_id(conn, volume.volume_id)
        assert vol.status != "DEPRECATED"
        events = get_events_for_volume(conn, volume.volume_id, event_type="NOTE")
        assert not any("auto-deprecated" in e.detail for e in events)

    def test_deprecate_last_copy_demotes_volume(self, conn, volume):
        """deprecate_copy triggers the same demotion as destroy_copy."""
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        demoted = deprecate_copy(conn, volume.volume_id, "Home_Shelf")
        assert demoted is True
        assert get_volume_by_id(conn, volume.volume_id).status == "DEPRECATED"

    def test_destroy_never_resurrects_destroyed_volume(self, conn, volume):
        """An already-DESTROYED volume must not come back as DEPRECATED."""
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        update_status(conn, volume.volume_id, "DESTROYED", force=True)
        demoted = destroy_copy(conn, volume.volume_id, "Home_Shelf")
        assert demoted is False
        assert get_volume_by_id(conn, volume.volume_id).status == "DESTROYED"

    def test_destroy_unknown_location_raises(self, conn, volume):
        """No copy row at the location → loud failure, not a silent no-op."""
        with pytest.raises(ValueError, match="No disc"):
            destroy_copy(conn, volume.volume_id, "Home_Shelf")

    def test_deprecate_unknown_location_raises(self, conn, volume):
        with pytest.raises(ValueError, match="No in-service disc"):
            deprecate_copy(conn, volume.volume_id, "Home_Shelf")


# ────────────────────────────────────────────────────────────────────
#  get_iso_sha256_for_label — Phase 21.3
# ────────────────────────────────────────────────────────────────────


class TestGetIsoSha256ForLabel:
    """Tests for the per-label SHA lookup used by the portable verifier."""

    def test_returns_hash_from_volume_copy(self, conn, volume):
        """volume_copies row carries the burn-time hash → return it."""
        add_volume_copy(
            conn, volume.volume_id, "Home_Shelf",
            iso_sha256="a" * 64,
        )
        assert get_iso_sha256_for_label(conn, "TEST_001") == "a" * 64

    def test_returns_none_for_unknown_label(self, conn):
        """Unknown label → None (caller decides what to do)."""
        assert get_iso_sha256_for_label(conn, "NOPE") is None

    def test_returns_none_when_no_copy_has_hash(self, conn, volume):
        """volume_copies row exists but iso_sha256 is NULL → None.

        Models pre-Phase-13 catalogs where the column existed but
        wasn't populated at burn time.
        """
        add_volume_copy(conn, volume.volume_id, "Home_Shelf", iso_sha256=None)
        assert get_iso_sha256_for_label(conn, "TEST_001") is None

    def test_first_non_null_wins_across_copies(self, conn, volume):
        """Multiple copies — first row with a non-null hash wins."""
        add_volume_copy(conn, volume.volume_id, "Home_Shelf", iso_sha256=None)
        add_volume_copy(
            conn, volume.volume_id, "Offsite_Safe",
            iso_sha256="b" * 64,
        )
        assert get_iso_sha256_for_label(conn, "TEST_001") == "b" * 64

    def test_falls_back_to_session_volumes(self, conn, volume):
        """No volume_copy row at all → fall back to session_volumes
        (which gets the hash at ISO mastering time, before any disc
        is actually burned to a location)."""
        from lcsas.db.sessions import add_session_volume, create_session

        sess = create_session(conn, "TEST_TINY", "/tmp/staging-21-3")
        add_session_volume(
            conn,
            session_id=sess.session_id,
            volume_id=volume.volume_id,
            iso_path="/tmp/staging-21-3/TEST_001.iso",
            iso_sha256="c" * 64,
        )
        assert get_iso_sha256_for_label(conn, "TEST_001") == "c" * 64

    def test_prefers_volume_copies_over_session_volumes(self, conn, volume):
        """When both sources carry a hash, volume_copies wins (it's
        per-location and rewritten at every re-burn)."""
        from lcsas.db.sessions import add_session_volume, create_session

        sess = create_session(conn, "TEST_TINY", "/tmp/staging-21-3b")
        add_session_volume(
            conn,
            session_id=sess.session_id,
            volume_id=volume.volume_id,
            iso_path="/tmp/staging-21-3b/TEST_001.iso",
            iso_sha256="c" * 64,
        )
        add_volume_copy(
            conn, volume.volume_id, "Home_Shelf",
            iso_sha256="d" * 64,
        )
        # volume_copies hash 'd' wins, not session_volumes 'c'.
        assert get_iso_sha256_for_label(conn, "TEST_001") == "d" * 64


class TestCopyIsoSizeBytes:
    """FMA-03: the post-ECC byte length rides on the copy row so device
    verification still has a length on rebuilt / receipt-imported
    catalogs."""

    def test_round_trip(self, conn, volume):
        add_volume_copy(
            conn, volume.volume_id, "Home_Shelf",
            iso_sha256="a" * 64, iso_size_bytes=123_456,
        )
        copies = get_copies_for_volume(conn, volume.volume_id)
        assert copies[0].iso_size_bytes == 123_456

    def test_defaults_to_none(self, conn, volume):
        add_volume_copy(conn, volume.volume_id, "Home_Shelf")
        copies = get_copies_for_volume(conn, volume.volume_id)
        assert copies[0].iso_size_bytes is None

    def test_reburn_upsert_replaces_size(self, conn, volume):
        """A re-burn describes a NEW disc: the size must track the new
        image, exactly like the hash."""
        add_volume_copy(
            conn, volume.volume_id, "Home_Shelf",
            iso_sha256="a" * 64, iso_size_bytes=1000,
        )
        add_volume_copy(
            conn, volume.volume_id, "Home_Shelf",
            iso_sha256="b" * 64, iso_size_bytes=2000,
        )
        copies = get_copies_for_volume(conn, volume.volume_id)
        assert len(copies) == 1
        assert copies[0].iso_sha256 == "b" * 64
        assert copies[0].iso_size_bytes == 2000
