"""Tests for the volume_events CRUD module (Phase 12 / D1)."""

from __future__ import annotations

import pytest

from lcsas.db.volume_events import (
    VALID_EVENT_TYPES,
    add_event,
    get_event,
    get_events_for_volume,
    get_latest_event,
)
from lcsas.db.volumes import create_volume
from lcsas.utils.labels import generate_uuid


class TestAddEvent:
    def test_basic(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_1", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        ev = add_event(memory_db, vol.volume_id, "VERIFY_PASS", detail="ok")
        assert ev.event_id >= 1
        assert ev.volume_id == vol.volume_id
        assert ev.event_type == "VERIFY_PASS"
        assert ev.detail == "ok"
        assert ev.location is None

    def test_with_location(self, memory_db):
        from lcsas.db.locations import ensure_location
        ensure_location(memory_db, "Home_Shelf")
        vol = create_volume(
            memory_db, label="EV_LOC", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        ev = add_event(memory_db, vol.volume_id, "LOCATION_MOVE",
                       location="Home_Shelf", detail="Moved to shelf")
        assert ev.location == "Home_Shelf"
        assert ev.event_type == "LOCATION_MOVE"

    def test_invalid_type_raises(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_BAD", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        with pytest.raises(ValueError, match="Invalid event_type"):
            add_event(memory_db, vol.volume_id, "BOGUS")

    def test_all_valid_types(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_TYPES", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        for et in sorted(VALID_EVENT_TYPES):
            ev = add_event(memory_db, vol.volume_id, et)
            assert ev.event_type == et

    def test_custom_event_date(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_DATE", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        ev = add_event(memory_db, vol.volume_id, "NOTE",
                       event_date="2025-01-01T00:00:00+00:00")
        assert ev.event_date == "2025-01-01T00:00:00+00:00"


class TestGetEvent:
    def test_existing(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_GET", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        created = add_event(memory_db, vol.volume_id, "NOTE", detail="test")
        fetched = get_event(memory_db, created.event_id)
        assert fetched == created

    def test_not_found_raises(self, memory_db):
        with pytest.raises(ValueError, match="not found"):
            get_event(memory_db, 999)


class TestGetEventsForVolume:
    def test_returns_multiple_ordered(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_MULTI", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        add_event(memory_db, vol.volume_id, "VERIFY_PASS",
                  event_date="2025-01-01T00:00:00")
        add_event(memory_db, vol.volume_id, "ECC_REPAIR",
                  event_date="2025-06-01T00:00:00")
        add_event(memory_db, vol.volume_id, "VERIFY_PASS",
                  event_date="2025-12-01T00:00:00")

        events = get_events_for_volume(memory_db, vol.volume_id)
        assert len(events) == 3
        # Newest first
        assert events[0].event_date >= events[1].event_date
        assert events[1].event_date >= events[2].event_date

    def test_filter_by_type(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_FILT", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        add_event(memory_db, vol.volume_id, "VERIFY_PASS")
        add_event(memory_db, vol.volume_id, "ECC_REPAIR")
        add_event(memory_db, vol.volume_id, "VERIFY_PASS")

        only_verify = get_events_for_volume(memory_db, vol.volume_id,
                                            event_type="VERIFY_PASS")
        assert len(only_verify) == 2
        assert all(e.event_type == "VERIFY_PASS" for e in only_verify)

    def test_empty_volume(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_EMPTY", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        assert get_events_for_volume(memory_db, vol.volume_id) == []


class TestGetLatestEvent:
    def test_returns_newest(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_LATEST", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        add_event(memory_db, vol.volume_id, "NOTE",
                  detail="old", event_date="2025-01-01T00:00:00")
        add_event(memory_db, vol.volume_id, "NOTE",
                  detail="new", event_date="2025-12-01T00:00:00")

        latest = get_latest_event(memory_db, vol.volume_id)
        assert latest is not None
        assert latest.detail == "new"

    def test_filtered_by_type(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_LTYPE", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        add_event(memory_db, vol.volume_id, "VERIFY_PASS",
                  event_date="2025-01-01T00:00:00")
        add_event(memory_db, vol.volume_id, "ECC_REPAIR",
                  event_date="2025-12-01T00:00:00")

        latest = get_latest_event(memory_db, vol.volume_id,
                                  event_type="VERIFY_PASS")
        assert latest is not None
        assert latest.event_type == "VERIFY_PASS"

    def test_none_when_empty(self, memory_db):
        vol = create_volume(
            memory_db, label="EV_NONE", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        assert get_latest_event(memory_db, vol.volume_id) is None


class TestEventDiscs:
    def test_with_disc(self, memory_db):
        """#1183: an event names the disc it is about; one written before
        its disc was recorded is given it afterwards."""
        from lcsas.db.locations import ensure_location
        from lcsas.db.volume_copies import add_volume_copy
        from lcsas.db.volume_events import name_the_disc

        ensure_location(memory_db, "Home_Shelf")
        vol = create_volume(
            memory_db, label="EV_DISC", uuid=generate_uuid(),
            media_type="BD25", capacity_bytes=25_000_000_000,
        )
        check = add_event(memory_db, vol.volume_id, "VERIFY_PASS",
                          location="Home_Shelf", detail="Post-burn")
        assert check.disc_id is None
        disc = add_volume_copy(memory_db, vol.volume_id, "Home_Shelf")
        name_the_disc(memory_db, check.event_id, disc.id)
        assert get_event(memory_db, check.event_id).disc_id == disc.id
        move = add_event(memory_db, vol.volume_id, "LOCATION_MOVE",
                         location="Home_Shelf", detail="moved",
                         disc_id=disc.id)
        assert get_event(memory_db, move.event_id).disc_id == disc.id

    def test_iso_checks(self):
        """#1183, #1202: what an ISO image check records, and the ISO
        checks written before schema v12."""
        from lcsas.db.volume_events import (
            is_legacy_iso_check,
            iso_check_detail,
        )

        assert iso_check_detail(False, "SHA-256", "V.iso") == (
            "ISO image check FAILED (SHA-256): V.iso; no disc was read")
        assert is_legacy_iso_check(None, "ISO verify: /st/V.iso")
        assert is_legacy_iso_check(None, "Batch SHA-256 verify: /st/V.iso")
        assert not is_legacy_iso_check("Home", "ISO verify: /st/V.iso")
        assert not is_legacy_iso_check(None, "Disc verify")
