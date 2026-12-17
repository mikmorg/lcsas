"""#1178, #1179: ``consolidate --deprecate`` retires the old discs only
onto new discs that passed their check, at every location.

The step cannot be undone, and its question says the old discs are no
longer needed.  So a pack of a source volume must be on a disc of another
volume that was read back after its burn with no failure since
(``why_disc_not_passed``): not a ``burn-iso --no-verify`` receipt's disc
(#1178), not a disc whose last check failed, which ``lcsas status``
already says needs a re-burn (#1179), not a volume with no disc recorded.
And a location where a source has a disc must keep its packs on such a
disc there, unless ``--allow-fewer-locations`` (#1178).  Every refusal
comes before the question, in one line, and changes nothing.
"""

from __future__ import annotations

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.lifecycle import VolumeLifecycle, deprecation_shortfall
from lcsas.db.locations import ensure_location
from lcsas.db.packs import register_pack
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all
from lcsas.db.sessions import add_session_volume, create_session
from lcsas.db.volume_copies import (
    add_volume_copy,
    disc_has_passed,
    get_copies_for_volume,
    touch_last_verified,
    why_disc_not_passed,
)
from lcsas.db.volume_events import add_event
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import create_volume
from lcsas.exceptions import DeprecationRefusedError, LcsasError
from lcsas.utils.timestamps import utc_now
from tests.unit.test_consolidate_execute import _consolidate
from tests.unit.test_consolidate_execute import archive as archive  # noqa: F401 - fixture

#: When the discs in these catalogs were read back; a check that failed
#: is recorded after it.
_READ = "2026-12-01T00:00:00.000+00:00"
_FAILED = "2026-12-02T00:00:00.000+00:00"


def _archive(tmp_path, *, sources_at=("Home",), new_at=("Home",),
             new_read=True, new_status="VERIFIED"):
    """Two VERIFIED sources SRC_0 and SRC_1 (2 packs each, a disc read
    back at each of *sources_at*), and NEW_0 holding all four packs with
    a disc at each of *new_at* (read back when *new_read*).  Returns
    (db, source ids, NEW_0's id)."""
    db = tmp_path / "catalog.db"
    conn = get_connection(str(db))
    try:
        create_all(conn)
        register_repo(conn, "test", "test", "/tmp/test_mirror")
        for location in ("Home", "Offsite"):
            ensure_location(conn, location, commit=False)
        packs: list[int] = []
        sources: list[int] = []
        for v in range(2):
            vol = create_volume(
                conn, label=f"SRC_{v}", uuid=f"uuid-src-{v}",
                media_type="BD25", capacity_bytes=25_000_000_000,
                status="VERIFIED",
            )
            ids = [register_pack(conn, sha256=f"src{v}pack{p}".ljust(64, "0"),
                                 size_bytes=10_000, repo_id="test").pack_id
                   for p in range(2)]
            bulk_link_packs(conn, vol.volume_id, ids)
            packs += ids
            sources.append(vol.volume_id)
            for location in sources_at:
                add_volume_copy(conn, vol.volume_id, location,
                                last_verified_at=_READ, commit=False)
        new = create_volume(
            conn, label="NEW_0", uuid="uuid-new-0", media_type="BD25",
            capacity_bytes=25_000_000_000, status=new_status,
        )
        bulk_link_packs(conn, new.volume_id, packs)
        for location in new_at:
            add_volume_copy(conn, new.volume_id, location,
                            last_verified_at=_READ if new_read else None,
                            commit=False)
        conn.commit()
    finally:
        conn.close()
    return db, sources, new.volume_id


def _answer(monkeypatch, reply: str = "yes") -> list[str]:
    asked: list[str] = []

    def fake_input(prompt: str) -> str:
        asked.append(prompt)
        return reply

    monkeypatch.setattr("builtins.input", fake_input)
    return asked


def _deprecate(db, *flags: str) -> int:
    return main(["--catalog", str(db), "consolidate", "SRC_0", "SRC_1",
                 "--media-type", "BD25", "--deprecate", *flags])


def _error(caplog) -> str:
    assert "Unexpected error" not in caplog.text
    [line] = [r.getMessage() for r in caplog.records
              if r.levelname == "ERROR"]
    return line


def _state(db) -> tuple[list[str], set[str]]:
    """The sources' statuses, and the statuses of their discs."""
    conn = get_connection(str(db))
    try:
        volumes = [str(r[0]) for r in conn.execute(
            "SELECT status FROM volumes WHERE label LIKE 'SRC_%' "
            "ORDER BY label")]
        discs = {str(r[0]) for r in conn.execute(
            "SELECT vc.status FROM volume_copies vc JOIN volumes v "
            "USING (volume_id) WHERE v.label LIKE 'SRC_%'")}
    finally:
        conn.close()
    return volumes, discs


_UNCHANGED = (["VERIFIED", "VERIFIED"], {"ACTIVE"})


# -- the disc check ----------------------------------------------------------

def test_a_disc_from_a_no_verify_receipt_is_refused_before_the_question(
    tmp_path, monkeypatch, caplog,
):
    """#1178 (a): the new volume is BURNED from a 'burn-iso --no-verify'
    receipt; its disc was never read back."""
    db, _sources, new = _archive(tmp_path, new_at=(), new_status="STAGING")
    conn = get_connection(str(db))
    try:
        VolumeLifecycle(conn).unverified_receipt_imported(
            new, location="Home", burn_date=utc_now(), iso_sha256=None,
            iso_size_bytes=None)
        conn.commit()
    finally:
        conn.close()
    asked = _answer(monkeypatch)
    caplog.clear()

    assert _deprecate(db) == 1
    assert asked == []
    assert "This deprecates" not in caplog.text
    assert _error(caplog) == (
        "Cannot deprecate volume SRC_0: discs of other volumes that hold "
        "its packs have not passed a check since they were burned: "
        "NEW_0 at Home (never read back). 2 of its pack(s) are on no "
        "other disc that passed. Read each back first: 'lcsas verify "
        "NEW_0 --disc --location Home'. Nothing was deprecated.")
    assert _state(db) == _UNCHANGED


def test_once_the_disc_is_read_back_it_goes_through(tmp_path, monkeypatch):
    db, _sources, new = _archive(tmp_path, new_read=False)
    _answer(monkeypatch)
    assert _deprecate(db, "--yes") == 1
    conn = get_connection(str(db))
    try:
        # What a passing 'lcsas verify NEW_0 --disc' stamps.
        assert touch_last_verified(conn, new, "Home")
    finally:
        conn.close()
    assert _deprecate(db, "--yes") == 0
    assert _state(db) == (["DEPRECATED", "DEPRECATED"], {"DEPRECATED"})


def test_a_volume_with_no_disc_recorded_is_refused(tmp_path, monkeypatch,
                                                    caplog):
    """db-logic-1: a target with no disc row (a rebuilt catalog's newest
    volume) does not count either."""
    db, _sources, _new = _archive(tmp_path, new_at=())
    _answer(monkeypatch)
    caplog.clear()
    assert _deprecate(db, "--yes") == 1
    assert _error(caplog) == (
        "Cannot deprecate volume SRC_0: discs of other volumes that hold "
        "its packs have not passed a check since they were burned: "
        "NEW_0 (no disc of it is recorded). 2 of its pack(s) are on no "
        "other disc that passed. Read each back first: 'lcsas verify "
        "NEW_0 --disc --location NAME' (NAME: where that disc is kept; a "
        "passing check records it). Nothing was deprecated.")
    assert _state(db) == _UNCHANGED


@pytest.mark.parametrize("event_type, detail", [
    # What the yearly 'verify --all --disc --location Home' wrote before
    # schema v12 (it names the disc since).
    ("VERIFY_FAIL", "Batch disc verify"),
])
def test_a_disc_whose_last_check_failed_is_refused(
    tmp_path, monkeypatch, caplog, event_type, detail,
):
    """#1179: status says NEW_0 needs a re-burn at Home; --deprecate
    must not retire the old discs onto it."""
    from lcsas.cli.commands.status import _reburn_needs

    db, _sources, new = _archive(tmp_path)
    conn = get_connection(str(db))
    try:
        add_event(conn, new, event_type, location="Home", detail=detail,
                  event_date=_FAILED)
        assert [(n.label, n.location, n.has_disc, n.replacement_failed)
                for n in _reburn_needs(conn)] == [
                    ("NEW_0", "Home", True, False)]
    finally:
        conn.close()
    asked = _answer(monkeypatch)
    caplog.clear()

    assert _deprecate(db) == 1
    assert asked == []
    assert _error(caplog) == (
        "Cannot deprecate volume SRC_0: discs of other volumes that hold "
        "its packs have not passed a check since they were burned: "
        "NEW_0 at Home (its last check failed). 2 of its pack(s) are on "
        "no other disc that passed. Read each back first: 'lcsas verify "
        "NEW_0 --disc --location Home'. A disc that fails again is bad: "
        "record it with 'lcsas disc deprecate NEW_0 Home', then burn it "
        "again ('lcsas status' says how). Nothing was deprecated.")
    assert _state(db) == _UNCHANGED

    # The disc passes when checked again: the stamp is newer than the
    # failure.
    conn = get_connection(str(db))
    try:
        assert touch_last_verified(conn, new, "Home")
    finally:
        conn.close()
    assert _deprecate(db, "--yes") == 0


@pytest.mark.parametrize("kinds", [
    # A 'burn --reburn' at Home whose read-back failed: the read-back's
    # failure and the re-burn's, of the same date.
    ("VERIFY_FAIL", "VERIFY_FAIL_REBURN"),
    # A failing receipt imported for Home, where the disc is recorded.
    ("VERIFY_FAIL_REBURN",),
])
def test_a_failed_replacement_burn_does_not_count(
    tmp_path, monkeypatch, kinds,
):
    """#1207: a burn whose new disc failed at Home, while NEW_0's disc
    there stays in service, says nothing about that disc: it is not a
    failed burn of it (the new disc was never recorded), so --deprecate
    counts it as passed.  Before, this was refused as "its last check
    failed" while status said the disc there was unchanged."""
    db, _sources, new = _archive(tmp_path)
    conn = get_connection(str(db))
    try:
        for kind in kinds:
            add_event(conn, new, kind, location="Home",
                      detail="Post-burn read-back failed",
                      event_date=_FAILED)
        [disc] = get_copies_for_volume(conn, new)
        assert why_disc_not_passed(conn, disc) is None
    finally:
        conn.close()
    _answer(monkeypatch)
    assert _deprecate(db, "--yes") == 0


def test_a_failed_disc_check_with_no_location_counts(tmp_path):
    """Before schema v12 'lcsas verify NEW_0 --disc' and '--mark-failed'
    recorded no location: such a failure (it names no disc either)
    counts against every disc of the volume (#1183)."""
    db, _sources, new = _archive(tmp_path)
    conn = get_connection(str(db))
    try:
        add_event(conn, new, "VERIFY_FAIL", detail="Disc verify",
                  event_date=_FAILED)
        [disc] = get_copies_for_volume(conn, new)
        assert why_disc_not_passed(conn, disc) == "its last check failed"
    finally:
        conn.close()


@pytest.mark.parametrize("detail", [
    "ISO verify: /staging/NEW_0.iso",
    "Batch ISO verify: /staging/NEW_0.iso",
    "Batch SHA-256 verify: /staging/NEW_0.iso",
])
def test_an_iso_image_check_says_nothing_about_the_disc(tmp_path, detail):
    db, sources, new = _archive(tmp_path)
    conn = get_connection(str(db))
    try:
        add_event(conn, new, "VERIFY_FAIL", detail=detail,
                  event_date=_FAILED)
        [disc] = get_copies_for_volume(conn, new)
        assert disc_has_passed(conn, disc)
        assert deprecation_shortfall(conn, sources[0]).to_verify == []
    finally:
        conn.close()


def test_a_failure_at_another_location_does_not_count(tmp_path):
    db, sources, new = _archive(tmp_path)
    conn = get_connection(str(db))
    try:
        add_event(conn, new, "VERIFY_FAIL", location="Offsite",
                  detail="Batch disc verify", event_date=_FAILED)
        [disc] = get_copies_for_volume(conn, new)
        assert disc_has_passed(conn, disc)
    finally:
        conn.close()


def test_a_passing_receipt_counts_though_its_times_are_equal(tmp_path):
    """A receipt's disc is stamped with its burn date (burn-iso reads it
    back straight away): equal times are a pass."""
    db, _sources, new = _archive(tmp_path, new_at=(), new_status="STAGING")
    conn = get_connection(str(db))
    try:
        VolumeLifecycle(conn).passing_receipt_imported(
            new, first_disc=True, location="Home", burn_date=_READ,
            iso_sha256=None, iso_size_bytes=None, verified_at=_READ,
            detail="Offline burn receipt: r.json")
        conn.commit()
        [disc] = get_copies_for_volume(conn, new)
        assert disc.burn_date == disc.last_verified_at
        assert why_disc_not_passed(conn, disc) is None
    finally:
        conn.close()


def test_a_disc_recorded_by_its_check_counts(tmp_path):
    """'verify --disc --location' records the disc it read, stamped a
    moment before the burn date it records: still a pass."""
    db, _sources, new = _archive(tmp_path, new_at=())
    conn = get_connection(str(db))
    try:
        add_volume_copy(conn, new, "Home", last_verified_at=utc_now())
        [disc] = get_copies_for_volume(conn, new)
        assert disc_has_passed(conn, disc)
    finally:
        conn.close()


# -- locations ---------------------------------------------------------------

_FEWER = (
    "Cannot deprecate volume SRC_0: no other disc in service at the same "
    "location holds some of its packs (2 at Offsite), so retiring its "
    "disc(s) there would leave that location without them. ")
#: #1233: the flag's way back is named too.
_OR_FLAG = (
    "Or run it again with --allow-fewer-locations: 'lcsas stage "
    "--for-location Offsite' and a burn put them back afterwards; keep the "
    "old discs there until then. Nothing was deprecated.")


def test_a_location_left_without_the_packs_is_refused(
    tmp_path, monkeypatch, caplog,
):
    """#1178 (b): the sources have discs at Home and Offsite, the new
    volume only at Home."""
    db, _sources, _new = _archive(tmp_path, sources_at=("Home", "Offsite"))
    asked = _answer(monkeypatch)
    caplog.clear()

    assert _deprecate(db) == 1
    assert asked == []
    assert _error(caplog) == _FEWER + (
        "No ISO image of the volume(s) holding them is left in the staging "
        "area to burn a disc there from. " + _OR_FLAG)
    assert _state(db) == _UNCHANGED


def test_the_refusal_names_the_burn_while_the_iso_is_kept(
    tmp_path, monkeypatch, caplog,
):
    db, _sources, new = _archive(tmp_path, sources_at=("Home", "Offsite"))
    iso = tmp_path / "NEW_0.iso"
    iso.write_bytes(b"iso")
    # A finished stage leaves its session.json; the burn refuses a
    # staging folder without one (#862), and so does every hint over
    # its burn plan.
    (tmp_path / "session.json").write_text("{}\n")
    conn = get_connection(str(db))
    try:
        create_session(conn, "BD25", str(tmp_path), session_id="S-CONS",
                       commit=False)
        add_session_volume(conn, "S-CONS", new, str(iso))
    finally:
        conn.close()
    _answer(monkeypatch)
    caplog.clear()

    assert _deprecate(db, "--yes") == 1
    assert _error(caplog) == _FEWER + (
        "Burn the new volume(s) there first: 'lcsas burn --session S-CONS "
        "--location Offsite'. " + _OR_FLAG)


def test_the_refusal_gives_the_fix_of_a_burn_that_is_refused(
    tmp_path, monkeypatch, caplog,
):
    """O1 fork 1: the new volume's burn is refused (its stage was killed:
    no session.json), so its fix is given, not the burn, and the flag's
    line says what it skips."""
    db, _sources, new = _archive(tmp_path, sources_at=("Home", "Offsite"))
    iso = tmp_path / "NEW_0.iso"
    iso.write_bytes(b"iso")
    conn = get_connection(str(db))
    try:
        create_session(conn, "BD25", str(tmp_path), session_id="S-CONS",
                       commit=False)
        add_session_volume(conn, "S-CONS", new, str(iso))
    finally:
        conn.close()
    _answer(monkeypatch)
    caplog.clear()

    assert _deprecate(db, "--yes") == 1
    assert _error(caplog) == _FEWER + (
        "A burn of the new volume(s) there is refused. The stage of burn "
        "session S-CONS did not finish: its staging folder has no "
        "session.json. Its discs could name a snapshot whose packs are on "
        "no disc. Remove the session with 'lcsas session abort S-CONS', "
        "then run 'lcsas stage' again. Or, to deprecate it without that "
        "burn, run the same command again with --allow-fewer-locations: "
        "'lcsas stage --for-location Offsite' and a burn put them back "
        "afterwards; keep the old discs there until then. Nothing was "
        "deprecated.")


def test_allow_fewer_locations_says_so_and_records_it(
    tmp_path, monkeypatch, caplog,
):
    db, sources, _new = _archive(tmp_path, sources_at=("Home", "Offsite"))
    asked = _answer(monkeypatch)
    caplog.clear()

    assert _deprecate(db, "--allow-fewer-locations") == 0
    assert len(asked) == 1
    assert ("With --allow-fewer-locations: Offsite will no longer hold 4 "
            "of their packs on any disc in service; the new volumes hold "
            "them at other locations. 'lcsas stage --for-location Offsite' "
            "and a burn put them back afterwards; keep the old discs there "
            "until then.") in caplog.text
    assert _state(db) == (["DEPRECATED", "DEPRECATED"], {"DEPRECATED"})
    conn = get_connection(str(db))
    try:
        notes = [(int(r[0]), str(r[1]), str(r[2])) for r in conn.execute(
            "SELECT volume_id, location, detail FROM volume_events "
            "WHERE detail LIKE 'Deprecated with%' ORDER BY event_id")]
    finally:
        conn.close()
    assert notes == [
        (vid, "Offsite", "Deprecated with --allow-fewer-locations: no "
                         "other disc in service at Offsite holds 2 of its "
                         "pack(s); 'lcsas stage --for-location Offsite' "
                         "and a burn put them back")
        for vid in sources]


def test_a_new_disc_at_every_location_needs_no_flag(tmp_path, monkeypatch):
    db, _sources, _new = _archive(tmp_path, sources_at=("Home", "Offsite"),
                                  new_at=("Home", "Offsite"))
    _answer(monkeypatch)
    assert _deprecate(db, "--yes") == 0
    assert _state(db) == (["DEPRECATED", "DEPRECATED"], {"DEPRECATED"})


def test_the_new_disc_at_that_location_must_have_passed(tmp_path):
    """A new disc at Offsite that was never read back is to be verified,
    though the one at Home passed."""
    db, sources, new = _archive(tmp_path, sources_at=("Home", "Offsite"),
                                new_at=("Home",))
    conn = get_connection(str(db))
    try:
        add_volume_copy(conn, new, "Offsite")
        short = deprecation_shortfall(conn, sources[0])
    finally:
        conn.close()
    assert short.to_verify == [("NEW_0", "Offsite", "never read back",
                                None)]
    # Safe on the disc at Home: no pack is on no disc that passed.
    assert short.unsafe_packs == 0
    assert short.fewer_locations == {}


def test_a_disc_put_back_in_service_is_read_back_first(tmp_path,
                                                         monkeypatch,
                                                         caplog):
    """db-logic-1: a disc of the new volume destroyed and then reinstated
    keeps its old stamp, but nothing read it since."""
    from lcsas.db.volume_copies import destroy_copy, reinstate_copy

    db, _sources, new = _archive(tmp_path)
    conn = get_connection(str(db))
    try:
        destroy_copy(conn, new, "Home")
        reinstate_copy(conn, new, "Home")
        [disc] = get_copies_for_volume(conn, new)
        assert disc.last_verified_at is not None
    finally:
        conn.close()
    _answer(monkeypatch)
    caplog.clear()
    assert _deprecate(db, "--yes") == 1
    assert _error(caplog) == (
        "Cannot deprecate volume SRC_0: discs of other volumes that hold "
        "its packs have not passed a check since they were burned: "
        "NEW_0 at Home (put back in service since its last check). 2 of "
        "its pack(s) are on no other disc that passed. Read each back "
        "first: 'lcsas verify NEW_0 --disc --location Home'. Nothing was "
        "deprecated.")
    conn = get_connection(str(db))
    try:
        assert touch_last_verified(conn, new, "Home")
    finally:
        conn.close()
    assert _deprecate(db, "--yes") == 0


def test_the_refusal_is_an_lcsas_error(tmp_path):
    db, sources, _new = _archive(tmp_path, new_read=False)
    conn = get_connection(str(db))
    try:
        with pytest.raises(DeprecationRefusedError) as raised:
            VolumeLifecycle(conn).consolidation_finished(sources[0])
        conn.rollback()
    finally:
        conn.close()
    assert isinstance(raised.value, LcsasError)
    assert isinstance(raised.value, ValueError)


# -- review of #1233 ----------------------------------------------------------

def test_a_failed_disc_moved_elsewhere_still_failed(tmp_path, monkeypatch,
                                                    caplog):
    """'location move' keeps the disc row and its stamp: a failure at the
    place it came from is still its failure."""
    from lcsas.db.volume_copies import move_volume_copy

    db, _sources, new = _archive(tmp_path, sources_at=("Offsite",),
                                 new_at=("Home",))
    conn = get_connection(str(db))
    try:
        add_event(conn, new, "VERIFY_FAIL", location="Home",
                  detail="Batch disc verify", event_date=_FAILED)
        move_volume_copy(conn, new, "Home", "Offsite")
        conn.commit()
        [disc] = get_copies_for_volume(conn, new)
        assert disc.location == "Offsite"
        assert why_disc_not_passed(conn, disc) == "its last check failed"
    finally:
        conn.close()
    _answer(monkeypatch)
    caplog.clear()
    assert _deprecate(db, "--yes") == 1
    assert "NEW_0 at Offsite (its last check failed)" in _error(caplog)
    assert _state(db) == _UNCHANGED


def test_a_reinstated_disc_moved_elsewhere_is_still_unread(tmp_path):
    from lcsas.db.volume_copies import (
        deprecate_copy,
        move_volume_copy,
        reinstate_copy,
    )

    db, _sources, new = _archive(tmp_path, sources_at=("Offsite",),
                                 new_at=("Home",))
    conn = get_connection(str(db))
    try:
        deprecate_copy(conn, new, "Home")
        conn.commit()
        reinstate_copy(conn, new, "Home")
        move_volume_copy(conn, new, "Home", "Offsite")
        conn.commit()
        [disc] = get_copies_for_volume(conn, new)
        assert why_disc_not_passed(conn, disc) == (
            "put back in service since its last check")
    finally:
        conn.close()


def test_a_failure_after_the_disc_left_is_not_its_own(tmp_path):
    """A failure at the old place dated after the move is about another
    disc there, not this one."""
    from lcsas.db.volume_copies import move_volume_copy

    db, _sources, new = _archive(tmp_path, sources_at=("Offsite",),
                                 new_at=("Home",))
    conn = get_connection(str(db))
    try:
        move_volume_copy(conn, new, "Home", "Offsite")
        conn.commit()
        # Dated a second after the move: written straight after it, the
        # failure can share the move's millisecond, and a failure at the
        # move's own instant still counts as the disc's (the window ends
        # at the move, inclusive).
        (moved_at,) = conn.execute(
            "SELECT strftime('%Y-%m-%dT%H:%M:%f+00:00', event_date, '+1 second')"
            " FROM volume_events WHERE volume_id = ?"
            " AND event_type = 'LOCATION_MOVE'", (new,)).fetchone()
        add_event(conn, new, "VERIFY_FAIL", location="Home",
                  detail="Batch disc verify", event_date=moved_at)
        [disc] = get_copies_for_volume(conn, new)
        assert disc_has_passed(conn, disc)
    finally:
        conn.close()


def test_a_failing_receipt_is_dated_at_its_burn(tmp_path):
    """A failed burn, then a good re-burn; both receipts imported later:
    the failure is older than the good disc's check (#1233), as for a
    direct burn (#727)."""
    from lcsas.burn.receipt_import import _receipt_verified_at

    failed_burn = "2026-12-09T10:00:00.000+00:00"
    good_burn = "2026-12-10T10:00:00.000+00:00"
    db, sources, new = _archive(tmp_path, new_at=(), new_status="STAGING")
    conn = get_connection(str(db))
    try:
        lifecycle = VolumeLifecycle(conn)
        lifecycle.failing_receipt_imported(
            new, first_disc=True, location="Home",
            detail="Offline burn receipt: failed.json",
            burn_date=_receipt_verified_at(failed_burn))
        lifecycle.passing_receipt_imported(
            new, first_disc=True, location="Home", burn_date=good_burn,
            iso_sha256=None, iso_size_bytes=None,
            verified_at=_receipt_verified_at(good_burn),
            detail="Offline burn receipt: good.json")
        conn.commit()
        [date] = [str(r[0]) for r in conn.execute(
            "SELECT event_date FROM volume_events WHERE volume_id = ? "
            "AND event_type = 'VERIFY_FAIL'", (new,))]
        assert date == failed_burn
        [disc] = get_copies_for_volume(conn, new)
        assert disc_has_passed(conn, disc)
        assert deprecation_shortfall(conn, sources[0]).to_verify == []
    finally:
        conn.close()


def test_a_failed_disc_at_another_location_names_the_way_out(
    tmp_path, monkeypatch, caplog,
):
    """The packs are safe on the disc at Home, so no pack count is
    claimed; the failed disc at Offsite is read again, or recorded bad
    and burned again."""
    db, _sources, new = _archive(tmp_path, sources_at=("Home", "Offsite"),
                                 new_at=("Home", "Offsite"))
    conn = get_connection(str(db))
    try:
        add_event(conn, new, "VERIFY_FAIL", location="Offsite",
                  detail="Batch disc verify", event_date=_FAILED)
    finally:
        conn.close()
    _answer(monkeypatch)
    caplog.clear()
    assert _deprecate(db, "--yes", "--allow-fewer-locations") == 1
    assert _error(caplog) == (
        "Cannot deprecate volume SRC_0: discs of other volumes that hold "
        "its packs have not passed a check since they were burned: NEW_0 "
        "at Offsite (its last check failed). Read each back first: 'lcsas "
        "verify NEW_0 --disc --location Offsite'. A disc that fails again "
        "is bad: record it with 'lcsas disc deprecate NEW_0 Offsite', then "
        "burn it again ('lcsas status' says how). Nothing was deprecated.")
    # Recorded bad: Offsite no longer holds them, which the flag allows.
    assert main(["--catalog", str(db), "disc", "deprecate", "NEW_0",
                 "Offsite", "--yes"]) == 0
    assert _deprecate(db, "--yes", "--allow-fewer-locations") == 0


def test_two_discs_at_one_place_are_told_apart(tmp_path):
    db, sources, new = _archive(tmp_path)
    conn = get_connection(str(db))
    try:
        cur = conn.execute(
            "INSERT INTO volume_copies (volume_id, location, burn_date) "
            "VALUES (?, 'Home', ?)", (new, _FAILED))
        conn.commit()
        unread = int(cur.lastrowid or 0)
        short = deprecation_shortfall(conn, sources[0])
    finally:
        conn.close()
    # The other disc at Home passed: the packs are held there.
    assert short.to_verify == []
    conn = get_connection(str(db))
    try:
        conn.execute("UPDATE volume_copies SET last_verified_at = NULL "
                     "WHERE volume_id = ?", (new,))
        conn.commit()
        short = deprecation_shortfall(conn, sources[0])
    finally:
        conn.close()
    assert ("NEW_0", "Home", "never read back", unread) in short.to_verify
    from lcsas.db.lifecycle import _verify_first_text

    assert (f"'lcsas verify NEW_0 --disc --location Home --disc-number "
            f"{unread}'") in _verify_first_text("SRC_0", short)


def test_stage_for_location_puts_the_packs_back_after_the_flag(
    tmp_path, monkeypatch,
):
    """What the flag's messages promise: before the deprecation the
    CONSOLIDATING or VERIFIED sources still hold the packs at Offsite;
    after it, 'stage --for-location Offsite' takes them."""
    from lcsas.db.queries import get_unarchived_or_missing_at_location

    db, _sources, _new = _archive(tmp_path, sources_at=("Home", "Offsite"))
    conn = get_connection(str(db))
    try:
        assert get_unarchived_or_missing_at_location(conn, "Offsite") == []
    finally:
        conn.close()
    _answer(monkeypatch)
    assert _deprecate(db, "--yes", "--allow-fewer-locations") == 0
    conn = get_connection(str(db))
    try:
        assert len(get_unarchived_or_missing_at_location(
            conn, "Offsite")) == 4
    finally:
        conn.close()


# -- consolidate --execute names the other locations -------------------------

def test_execute_names_the_burn_for_the_sources_other_locations(
    archive, caplog,  # noqa: F811
):
    """When the sources also have discs at another location, the next
    steps after --execute say to burn the new volumes there too."""
    cfg, db = archive
    conn = get_connection(db)
    try:
        add_volume_copy(conn, 1, "Vault")    # OLD_0's second disc
    finally:
        conn.close()
    caplog.clear()
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text
    assert "The source volumes also have discs at Vault." in caplog.text
    assert "--location Vault)" in caplog.text
    assert "--allow-fewer-locations" in caplog.text


def test_execute_at_the_sources_only_location_says_nothing_more(
    archive, caplog,  # noqa: F811
):
    cfg, _db = archive
    caplog.clear()
    rc, _prompt = _consolidate(cfg)
    assert rc == 0, caplog.text
    assert "also have discs at" not in caplog.text
