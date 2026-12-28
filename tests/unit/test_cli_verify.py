"""Tests for the ``lcsas verify`` command (``lcsas.cli.commands.verify``)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.schema import create_all
from lcsas.db.volumes import create_volume
from lcsas.exceptions import EccImageError, ToolError


class TestCmdVerify:
    def test_verify_unknown_volume(self, tmp_path, capsys):
        db = tmp_path / "test.db"
        conn = get_connection(db)
        create_all(conn)
        conn.close()

        result = main(["--catalog", str(db), "verify", "NONEXIST"])
        assert result == 1
        err = capsys.readouterr().err
        assert "not found" in err.lower()

    def test_verify_disc_calls_runner(self, tmp_path, capsys):
        db = tmp_path / "test.db"
        conn = get_connection(db)
        create_all(conn)
        vol = create_volume(conn, "VOL_001", "u1", "BD25", 25e9, "Home",
                            "VERIFIED")
        from lcsas.db.locations import ensure_location
        from lcsas.db.volume_copies import add_volume_copy
        ensure_location(conn, "Home")
        add_volume_copy(conn, vol.volume_id, "Home")
        conn.close()

        with (
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
                  return_value=True) as mock_verify,
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.read_disc_volume_id",
                  return_value="VOL_001"),
        ):
            result = main(["--catalog", str(db), "verify", "VOL_001", "--disc"])

        assert result == 0
        mock_verify.assert_called_once()

    def test_verify_mark_verified(self, tmp_path, capsys):
        """--mark-verified records VERIFY_PASS event and promotes BURNED."""
        db = tmp_path / "test.db"
        conn = get_connection(db)
        create_all(conn)
        create_volume(conn, "VOL_MV", "u1", "BD25", 25e9, "Home", "BURNED")
        from lcsas.db.locations import create_location
        create_location(conn, "Home")  # #1080: never created by verify
        conn.close()

        # #673: the volume has no disc recorded, so --location is needed.
        # #1080: it has no staged ISO hash either, so --allow-unhashed.
        result = main(["--catalog", str(db), "verify", "VOL_MV",
                        "--mark-verified", "--detail", "Verified on remote machine",
                        "--location", "Home", "--allow-unhashed"])
        assert result == 0

        conn = get_connection(db)
        from lcsas.db.volumes import get_volume_by_label
        vol = get_volume_by_label(conn, "VOL_MV")
        assert vol.status == "VERIFIED"
        assert vol.closed_at is not None

        from lcsas.db.volume_events import get_events_for_volume
        events = get_events_for_volume(conn, vol.volume_id, "VERIFY_PASS")
        assert len(events) == 1
        assert "remote" in events[0].detail.lower()
        conn.close()

    def test_verify_mark_failed(self, tmp_path, capsys):
        """--mark-failed records VERIFY_FAIL event."""
        db = tmp_path / "test.db"
        conn = get_connection(db)
        create_all(conn)
        create_volume(conn, "VOL_MF", "u1", "BD25", 25e9, "Home", "VERIFIED")
        conn.close()

        result = main(["--catalog", str(db), "verify", "VOL_MF",
                        "--mark-failed", "--detail", "Sector errors at offset 0x400"])
        assert result == 0

        conn = get_connection(db)
        from lcsas.db.volumes import get_volume_by_label
        vol = get_volume_by_label(conn, "VOL_MF")
        from lcsas.db.volume_events import get_events_for_volume
        events = get_events_for_volume(conn, vol.volume_id, "VERIFY_FAIL")
        assert len(events) == 1
        assert "Sector errors" in events[0].detail
        conn.close()

    def test_verify_no_label_no_all_returns_error(self, tmp_path, capsys):
        """Omitting volume label without --all returns error."""
        db = tmp_path / "test.db"
        conn = get_connection(db)
        create_all(conn)
        conn.close()

        result = main(["--catalog", str(db), "verify"])
        assert result == 2

    def test_verify_all_skipped_returns_error(self, tmp_path, capsys):
        """When --all runs but all ISOs are cleaned, return 1 (not success)."""
        from lcsas.db.sessions import add_session_volume, create_session

        db = tmp_path / "test.db"
        conn = get_connection(db)
        create_all(conn)
        vol = create_volume(conn, "VOL_SKIP", "u1", "BD25", 25e9,
                            "Home", "VERIFIED")
        # Register session volume pointing to a nonexistent ISO
        create_session(conn, media_type="BD25", staging_dir="/tmp",
                       session_id="sess1")
        add_session_volume(conn, "sess1", vol.volume_id,
                           iso_path="/nonexistent/path.iso",
                           iso_sha256="")
        conn.close()

        result = main(["--catalog", str(db), "verify", "--all", "--iso"])
        assert result == 1
        err = capsys.readouterr().err
        assert "skipped" in err.lower() or "No volumes" in err

    def test_verify_all_location_filter_only_verifies_matching(
        self, tmp_path, capsys,
    ):
        """`verify --all --location <name>` only verifies volumes with a
        copy at the named location.

        Issue #40: ``_verify_all`` filters candidates by checking each
        volume's ``volume_copies`` rows for a matching ``location``. This
        test seeds two volumes — one with a copy at location ``A``, one
        with a copy at location ``B`` — then invokes ``verify --all
        --location A`` and asserts:

          * the ECC verifier is called for the ``A`` volume only,
          * a ``CONDITION_CHECK`` event (an ISO image check, no disc's
            verify result, #1183) lands on the ``A`` volume only, naming
            the ISO by its file name (#1202),
          * the ``B`` volume receives no event.
        """
        from lcsas.db.locations import ensure_location
        from lcsas.db.sessions import add_session_volume, create_session
        from lcsas.db.volume_copies import add_volume_copy
        from lcsas.db.volume_events import get_events_for_volume

        db = tmp_path / "test.db"
        conn = get_connection(db)
        create_all(conn)

        # Two ISO files that exist so _verify_all doesn't short-circuit.
        iso_a = tmp_path / "vol_a.iso"
        iso_b = tmp_path / "vol_b.iso"
        iso_a.write_bytes(b"\0" * 4096)
        iso_b.write_bytes(b"\0" * 4096)

        # FK from volume_copies.location → locations.name requires the
        # locations rows to exist first.
        ensure_location(conn, "A")
        ensure_location(conn, "B")

        vol_a = create_volume(conn, "VOL_A", "uuid-a", "BD25", 25e9,
                              "A", "BURNED")
        vol_b = create_volume(conn, "VOL_B", "uuid-b", "BD25", 25e9,
                              "B", "BURNED")
        # Volume copies pinning each volume to its location. The
        # `--location` filter consults volume_copies, not the volume's
        # own `location` field.
        add_volume_copy(conn, vol_a.volume_id, "A")
        add_volume_copy(conn, vol_b.volume_id, "B")

        create_session(conn, media_type="BD25", staging_dir="/tmp",
                       session_id="sess1")
        add_session_volume(conn, "sess1", vol_a.volume_id,
                           iso_path=str(iso_a), iso_sha256="")
        add_session_volume(conn, "sess1", vol_b.volume_id,
                           iso_path=str(iso_b), iso_sha256="")
        conn.close()

        # Track every ISO the verifier is invoked against.
        verified_paths: list[Path] = []

        def fake_verify_iso(self, iso_path, *args, **kwargs):
            verified_paths.append(Path(iso_path))
            return True

        with patch(
            "lcsas.ecc.dvdisaster.SubprocessDVDisasterRunner.verify_iso",
            fake_verify_iso,
        ):
            result = main(
                ["--catalog", str(db), "verify", "--all", "--iso", "--location", "A"],
            )

        assert result == 0
        # Only the A-located volume's ISO was verified.
        assert verified_paths == [iso_a]

        # And only the A volume got an event: a CONDITION_CHECK.
        conn = get_connection(db)
        a_events = get_events_for_volume(conn, vol_a.volume_id)
        b_events = get_events_for_volume(conn, vol_b.volume_id)
        conn.close()

        assert [(e.event_type, e.location, e.disc_id, e.detail)
                for e in a_events] == [
            ("CONDITION_CHECK", None, None,
             "ISO image check passed (batch, ECC): vol_a.iso; "
             "no disc was read")]
        assert str(tmp_path) not in a_events[0].detail
        assert b_events == []

    def test_verify_not_implemented(self, capsys):
        result = main(["verify", "SOME_LABEL"])
        assert result == 1


class _Ecc:
    """An ECC tool that answers *said* (an exception is raised)."""

    def __init__(self, said: bool | Exception) -> None:
        self.said = said
        self.asked = 0

    def verify_iso(self, iso_path: Path) -> bool:
        self.asked += 1
        if isinstance(self.said, Exception):
            raise self.said
        return self.said


_NO_ECC = EccImageError("V.iso has no error-correction data.")
_HUNG = ToolError("dvdisaster timed out after 3600s.")


@pytest.mark.parametrize("batch", [False, True], ids=["one", "all"])
@pytest.mark.parametrize(("recorded", "ecc", "rc", "check"), [
    # The recorded hash is the verdict, whatever the ECC tool would say:
    # dvdisaster passed an altered image that has no ECC data.
    ("good", _Ecc(False), 0, "passed ({}SHA-256)"),
    ("good", None, 0, "passed ({}SHA-256)"),
    ("wrong", _Ecc(True), 1, "FAILED ({}SHA-256)"),
    ("wrong", None, 1, "FAILED ({}SHA-256)"),
    # None on record: the ECC tool says.
    ("none", _Ecc(True), 0, "passed ({}ECC)"),
    ("none", _Ecc(False), 1, "FAILED ({}ECC)"),
    ("none", _Ecc(_NO_ECC), 1, "FAILED ({}ECC)"),
    # Nothing can tell: no result is recorded, and it is no pass.
    ("none", _Ecc(_HUNG), 1, None),
    ("none", None, 1, None),
])
def test_an_iso_check_is_the_same_for_one_volume_and_for_all(
    tmp_path, caplog, batch, recorded, ecc, rc, check,
):
    """#1216: both forms of ``verify --iso`` ran ``dvdisaster -t`` first
    and read the recorded SHA-256 only with no tool, each its own way."""
    from lcsas.db.sessions import add_session_volume, create_session
    from lcsas.db.volume_events import get_events_for_volume
    from lcsas.utils.hashing import sha256_file

    iso, older = tmp_path / "V.iso", tmp_path / "old" / "V.iso"
    iso.write_bytes(b"iso" * 1000)
    older.parent.mkdir()
    older.write_bytes(b"another image")
    sha = {"good": sha256_file(iso), "wrong": "9" * 64, "none": ""}[recorded]
    db = tmp_path / "test.db"
    conn = get_connection(db)
    try:
        create_all(conn)
        vol = create_volume(conn, "V", "u-v", "BD25", 25_000_000_000,
                            "Home", "BURNED")
        # Two sessions hold it: the newest one's ISO is checked, by the
        # day it was staged, not by the order of the rows.
        for sid, path, made in (("new", iso, "2026-06-01T00:00:00+00:00"),
                                ("old", older, "2026-01-01T00:00:00+00:00")):
            create_session(conn, media_type="BD25", staging_dir="/tmp",
                           session_id=sid)
            conn.execute("UPDATE burn_sessions SET created_at = ? "
                         "WHERE session_id = ?", (made, sid))
            add_session_volume(conn, sid, vol.volume_id, iso_path=str(path),
                               iso_sha256=sha)
        conn.commit()
    finally:
        conn.close()
    asked = ecc.asked if ecc is not None else 0
    argv = ["--all", "--iso"] if batch else ["V", "--iso"]
    with (caplog.at_level("INFO", logger="lcsas"),
          patch("lcsas.ecc.dvdisaster.select_ecc_runner", return_value=ecc)):
        assert main(["--catalog", str(db), "verify", *argv]) == rc
    conn = get_connection(db)
    try:
        events = [e.detail for e in get_events_for_volume(
            conn, vol.volume_id)]
    finally:
        conn.close()
    assert events == ([] if check is None else [
        f"ISO image check {check.format('batch, ' if batch else '')}: "
        f"V.iso; no disc was read"])
    if ecc is not None:
        assert ecc.asked - asked == (1 if recorded == "none" else 0)
    if recorded == "wrong":
        assert "The ISO image is damaged, or is not the one" in caplog.text
        assert "Staging the packs again makes a new image." in caplog.text
    if check is None:
        assert "No recorded ISO SHA-256 for V" in caplog.text


class TestVerifyAllShaFallback:
    """`verify --all --iso` with no ECC tool on the computer."""

    def _seed(self, db_path, *, iso_path, iso_sha256, label):
        """Helper: build a one-volume catalog where _verify_all will
        find ``iso_path`` and (optionally) a recorded ``iso_sha256``."""
        from lcsas.db.locations import ensure_location
        from lcsas.db.sessions import add_session_volume, create_session
        from lcsas.db.volume_copies import add_volume_copy

        conn = get_connection(db_path)
        try:
            create_all(conn)
            ensure_location(conn, "Home")
            vol = create_volume(
                conn, label, "u-" + label, "BD25", 25_000_000_000,
                "Home", "BURNED",
            )
            create_session(
                conn, media_type="BD25", staging_dir="/tmp",
                session_id="sess-" + label,
            )
            add_session_volume(
                conn, "sess-" + label, vol.volume_id,
                iso_path=str(iso_path), iso_sha256=iso_sha256,
            )
            add_volume_copy(
                conn, vol.volume_id, "Home", iso_sha256=iso_sha256,
            )
            return vol
        finally:
            conn.close()

    def test_verify_all_falls_back_when_dvdisaster_missing(
        self, tmp_path, capsys,
    ):
        """`verify --all` on a host without dvdisaster verifies each
        volume's ISO via SHA-256 instead.  No FileNotFoundError leak."""
        from lcsas.utils.hashing import sha256_file

        db = tmp_path / "test.db"
        iso = tmp_path / "v.iso"
        iso.write_bytes(b"some iso content for batch verify" * 100)
        sha = sha256_file(iso)
        self._seed(db, iso_path=iso, iso_sha256=sha, label="VOL_BATCH")

        with patch(
            "shutil.which",
            side_effect=lambda name: (
                None if name in ("dvdisaster", "lcsas-ecc")
                else "/usr/bin/" + name
            ),
        ):
            result = main(["--catalog", str(db), "verify", "--all", "--iso"])

        # SHA matched → exit 0 with PASS.
        assert result == 0
        out = capsys.readouterr().out
        assert "VOL_BATCH: PASS" in out

    def test_verify_all_skips_volumes_with_no_recorded_sha(
        self, tmp_path, capsys,
    ):
        """If dvdisaster is gone AND the catalog has no hash for a
        volume, that volume is skipped (not silently passed and not
        crashing the rest of the batch).
        """
        db = tmp_path / "test.db"
        iso = tmp_path / "v.iso"
        iso.write_bytes(b"x" * 4096)
        # Seed with empty hash — no SHA available for verification.
        self._seed(db, iso_path=iso, iso_sha256="", label="VOL_NOHASH")

        with patch(
            "shutil.which",
            side_effect=lambda name: (
                None if name in ("dvdisaster", "lcsas-ecc")
                else "/usr/bin/" + name
            ),
        ):
            result = main(["--catalog", str(db), "verify", "--all", "--iso"])

        # No verifications performed → "all skipped" exit path (rc=1
        # so operators notice).
        assert result == 1
        err = capsys.readouterr().err
        assert "skipped" in err.lower()
        assert "VOL_NOHASH: No recorded ISO SHA-256" in err


class TestCmdVerifyShaFallback:
    """`verify LABEL --iso` with dvdisaster not installed."""

    def _seed_volume_with_iso(self, db_path, *, iso_path, iso_sha256):
        """Helper: create a volume + session_volumes row pointing at
        iso_path so cmd_verify's ISO mode picks it up.  Also adds a
        volume_copies row carrying ``iso_sha256`` for the lookup
        path Phase 21.3 wires.
        """
        from lcsas.db.locations import ensure_location
        from lcsas.db.sessions import add_session_volume, create_session
        from lcsas.db.volume_copies import add_volume_copy

        conn = get_connection(db_path)
        try:
            create_all(conn)
            ensure_location(conn, "Home")
            vol = create_volume(
                conn, "VOL_SHA", "u-sha", "BD25", 25_000_000_000,
                "Home", "BURNED",
            )
            create_session(conn, media_type="BD25", staging_dir="/tmp",
                           session_id="sess-sha")
            add_session_volume(
                conn, "sess-sha", vol.volume_id,
                iso_path=str(iso_path), iso_sha256=iso_sha256,
            )
            add_volume_copy(
                conn, vol.volume_id, "Home", iso_sha256=iso_sha256,
            )
            return vol
        finally:
            conn.close()

    def test_dvdisaster_missing_uses_the_recorded_sha(self, tmp_path, capsys):
        """The recorded hash needs no dvdisaster."""
        from lcsas.utils.hashing import sha256_file

        db = tmp_path / "test.db"
        iso = tmp_path / "vol.iso"
        iso.write_bytes(b"some fake iso bytes for sha test" * 50)
        sha = sha256_file(iso)
        self._seed_volume_with_iso(db, iso_path=iso, iso_sha256=sha)

        # Make the dvdisaster runner pretend it's not installed.
        with patch(
            "lcsas.ecc.dvdisaster.SubprocessDVDisasterRunner.verify_iso",
            side_effect=FileNotFoundError("dvdisaster not installed"),
        ):
            result = main(["--catalog", str(db), "verify", "VOL_SHA", "--iso"])

        # SHA matched the catalog → verify passes overall.
        assert result == 0
        out = capsys.readouterr().out
        assert "SHA-256 verify: PASS" in out
        # #906: an ISO check verifies no disc, so BURNED stays BURNED,
        # and the owner is told how to verify it.
        from lcsas.db.volumes import get_volume_by_label

        conn = get_connection(db)
        try:
            assert get_volume_by_label(conn, "VOL_SHA").status == "BURNED"
        finally:
            conn.close()
        assert "stays BURNED" in out
        # #1005: the last line says no disc was read, and how to read one.
        assert out.rstrip().splitlines()[-1] == (
            "Checked the ISO image in the staging area. No disc was read. "
            "To read a disc back: lcsas verify VOL_SHA "
            "[--location NAME]"
        )

    def test_dvdisaster_missing_with_bad_sha_fails(self, tmp_path, capsys):
        """A hash that does not match: verify fails
        with rc=1, not silently passes."""
        db = tmp_path / "test.db"
        iso = tmp_path / "vol.iso"
        iso.write_bytes(b"good bytes" * 1000)
        # Seed a DIFFERENT hash so the SHA compare fails.
        self._seed_volume_with_iso(db, iso_path=iso, iso_sha256="9" * 64)

        with patch(
            "lcsas.ecc.dvdisaster.SubprocessDVDisasterRunner.verify_iso",
            side_effect=FileNotFoundError("dvdisaster not installed"),
        ):
            result = main(["--catalog", str(db), "verify", "VOL_SHA", "--iso"])

        assert result == 1
        got = capsys.readouterr()
        assert "verify: FAIL" in got.err
        assert "The ISO image is damaged" in got.err
        assert "FAIL" not in got.out
        # #1005: a FAIL is the ISO image's too, and the last line says so.
        assert got.out.rstrip().splitlines()[-1].startswith(
            "Checked the ISO image in the staging area. No disc was read."
        )

    def test_dvdisaster_missing_no_recorded_sha_returns_error(
        self, tmp_path, capsys,
    ):
        """When dvdisaster is gone AND the catalog has no hash for this
        volume, cmd_verify exits non-zero with an explanatory message
        (rather than silently passing or hanging)."""
        db = tmp_path / "test.db"
        iso = tmp_path / "vol.iso"
        iso.write_bytes(b"fake" * 100)
        # Seed WITHOUT any hash — both session_volumes and volume_copies
        # carry an empty string.
        self._seed_volume_with_iso(db, iso_path=iso, iso_sha256="")

        with patch(
            "lcsas.ecc.dvdisaster.SubprocessDVDisasterRunner.verify_iso",
            side_effect=FileNotFoundError("dvdisaster not installed"),
        ):
            result = main(["--catalog", str(db), "verify", "VOL_SHA", "--iso"])

        assert result == 1
        err = capsys.readouterr().err
        assert "No recorded ISO SHA-256 for VOL_SHA" in err
        # #1005: nothing could be checked, and no disc was read either.
        assert err.rstrip().splitlines()[-1] == (
            "No disc was read. To read a disc back: lcsas verify VOL_SHA "
            "[--location NAME]"
        )


class TestVerifyDiscIdentityAndEvidence:
    """FMA-03: ``lcsas verify <LABEL> --disc`` must prove the disc in
    the drive IS the requested volume (PVD Volume ID), source its hash
    evidence from session_volumes OR volume_copies, and downgrade
    loudly — never silently — on catalogs that predate the evidence."""

    def _make_burned_volume(
        self,
        db_path,
        label: str = "VOL_A",
        *,
        iso_sha256: str | None = None,
        iso_size_bytes: int | None = None,
        iso_path: str = "/gone/away.iso",
        disc_at: str | None = "Home",
    ) -> int:
        """Create a catalog with one BURNED volume, its disc recorded at
        *disc_at* (no hash: ``verify --disc`` needs a recorded disc or
        ``--location``, #906); optionally a session_volumes row carrying
        hash/size evidence."""
        from lcsas.db.connection import get_connection
        from lcsas.db.schema import create_all
        from lcsas.db.sessions import add_session_volume, create_session
        from lcsas.db.volumes import create_volume

        conn = get_connection(db_path)
        create_all(conn)
        vol = create_volume(conn, label, f"uuid-{label}", "TEST_TINY",
                            2_097_152, "Home", "BURNED")
        if disc_at is not None:
            from lcsas.db.locations import ensure_location
            from lcsas.db.volume_copies import add_volume_copy
            ensure_location(conn, disc_at)
            add_volume_copy(conn, vol.volume_id, disc_at, commit=False)
        if iso_sha256 is not None:
            session = create_session(conn, media_type="TEST_TINY",
                                     staging_dir="/tmp")
            add_session_volume(
                conn, session_id=session.session_id,
                volume_id=vol.volume_id, iso_path=iso_path,
                iso_sha256=iso_sha256, iso_size_bytes=iso_size_bytes,
            )
        conn.commit()
        conn.close()
        return vol.volume_id

    def test_verify_disc_rejects_wrong_volume(self, tmp_path, caplog):
        """Wrong disc in the drive: exit 1, BOTH labels named, and
        NOTHING recorded — it is operator error, not evidence about
        this volume."""
        from unittest.mock import patch

        from lcsas.db.connection import get_connection
        from lcsas.db.volumes import get_volume_by_label

        db = tmp_path / "test.db"
        vol_id = self._make_burned_volume(
            db, "VOL_A", iso_sha256="a" * 64, iso_size_bytes=100,
        )

        with (
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
                  "read_disc_volume_id", return_value="VOL_B"),
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
                  return_value=True) as mock_check,
        ):
            result = main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                           "--device", "/dev/null"])

        assert result == 1
        assert "VOL_B" in caplog.text and "VOL_A" in caplog.text
        assert "Wrong disc" in caplog.text
        # The identity gate fires before any other check runs.
        mock_check.assert_not_called()

        conn = get_connection(db)
        # Nothing recorded: no events, no promotion.
        events = conn.execute(
            "SELECT COUNT(*) FROM volume_events WHERE volume_id = ?",
            (vol_id,),
        ).fetchone()[0]
        assert events == 0
        assert get_volume_by_label(conn, "VOL_A").status == "BURNED"
        conn.close()

    def test_verify_disc_with_no_disc_recorded_needs_location(
        self, tmp_path, caplog,
    ):
        """#906: with no disc recorded and no --location, the check is
        refused before the drive is read, and nothing is recorded (as
        --mark-verified refuses, #673)."""
        from unittest.mock import patch

        from lcsas.db.connection import get_connection
        from lcsas.db.volumes import get_volume_by_label

        db = tmp_path / "test.db"
        vol_id = self._make_burned_volume(
            db, "VOL_A", iso_sha256="a" * 64, iso_size_bytes=100,
            disc_at=None,
        )

        with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
                   "read_disc_volume_id",
                   side_effect=AssertionError("the drive was read")) as m:
            result = main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                           "--device", "/dev/null"])

        assert result == 1
        m.assert_not_called()
        assert ("Volume VOL_A has no disc recorded.  Give --location"
                in caplog.text)
        conn = get_connection(db)
        events = conn.execute(
            "SELECT COUNT(*) FROM volume_events WHERE volume_id = ?",
            (vol_id,),
        ).fetchone()[0]
        assert events == 0
        assert get_volume_by_label(conn, "VOL_A").status == "BURNED"
        conn.close()

    def test_verify_disc_unreadable_volume_id_records_nothing(
        self, tmp_path, caplog,
    ):
        """No readable PVD (blank/absent disc): exit 1, nothing recorded."""
        from unittest.mock import patch

        from lcsas.db.connection import get_connection
        from lcsas.db.volumes import get_volume_by_label

        db = tmp_path / "test.db"
        vol_id = self._make_burned_volume(
            db, "VOL_A", iso_sha256="a" * 64, iso_size_bytes=100,
        )

        from lcsas.iso.xorriso import MediaStatus

        # #1084: no disc in the drive (an unreadable written disc is a
        # recorded failure, test_verify_disc_unreadable_disc_records_...).
        with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
                   "read_disc_volume_id", return_value=""), \
             patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.media_status",
                   return_value=MediaStatus.NO_MEDIA):
            result = main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                           "--device", "/dev/null"])

        assert result == 1
        assert "Could not read a Volume ID" in caplog.text

        conn = get_connection(db)
        events = conn.execute(
            "SELECT COUNT(*) FROM volume_events WHERE volume_id = ?",
            (vol_id,),
        ).fetchone()[0]
        assert events == 0
        assert get_volume_by_label(conn, "VOL_A").status == "BURNED"
        conn.close()

    def test_verify_disc_downgrade_warning_on_old_catalog(
        self, tmp_path, caplog,
    ):
        """Pre-v7 catalog row (hash recorded, size NULL, ISO gone):
        explicit downgrade warning, VERIFY_FAIL, no promotion — never
        a silent pass on -check_media alone."""
        from unittest.mock import patch

        from lcsas.db.connection import get_connection
        from lcsas.db.volume_events import get_events_for_volume
        from lcsas.db.volumes import get_volume_by_label

        db = tmp_path / "test.db"
        vol_id = self._make_burned_volume(
            db, "VOL_A", iso_sha256="a" * 64, iso_size_bytes=None,
        )

        with (
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
                  "read_disc_volume_id", return_value="VOL_A"),
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
                  return_value=True),
        ):
            result = main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                           "--device", "/dev/null"])

        assert result == 1
        assert "cannot device-verify" in caplog.text

        conn = get_connection(db)
        assert get_volume_by_label(conn, "VOL_A").status == "BURNED"
        assert get_events_for_volume(conn, vol_id, "VERIFY_FAIL")
        conn.close()

    @pytest.mark.parametrize("readable", [True, False])
    def test_the_verdict_of_a_disc_with_no_hash(
        self, tmp_path, capsys, readable,
    ):
        """#1221: a job that keeps only stderr sees the FAIL.  Of a disc
        with no hash on record it was the only line that said so."""
        db = tmp_path / "test.db"
        self._make_burned_volume(
            db, "VOL_A", iso_sha256=None, iso_size_bytes=None)
        with (
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
                  "read_disc_volume_id", return_value="VOL_A"),
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
                  return_value=readable),
        ):
            rc = main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                       "--device", "/dev/null"])
        got = capsys.readouterr()
        said = "Disc verify (check_media): "
        assert rc == (0 if readable else 1)
        assert (said + "PASS" in got.out) is readable
        assert (said + "FAIL" in got.err) is not readable
        assert said not in (got.err if readable else got.out)

    def test_verify_disc_no_hash_warns_readability_only(
        self, tmp_path, caplog,
    ):
        """Catalog rows that never carried a hash (pre-Phase-13):
        readability-only verification with an explicit warning."""
        from unittest.mock import patch

        from lcsas.db.connection import get_connection
        from lcsas.db.volumes import get_volume_by_label

        db = tmp_path / "test.db"
        self._make_burned_volume(db, "VOL_A", iso_sha256=None)

        with (
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
                  "read_disc_volume_id", return_value="VOL_A"),
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
                  return_value=True),
        ):
            result = main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                           "--device", "/dev/null"])

        assert result == 0
        assert "No recorded ISO SHA-256" in caplog.text

        conn = get_connection(db)
        assert get_volume_by_label(conn, "VOL_A").status == "VERIFIED"
        conn.close()

    def test_verify_disc_uses_copy_evidence_on_rebuilt_catalog(
        self, tmp_path,
    ):
        """A catalog rebuilt from disc copies has no session_volumes
        rows — the hash + size on volume_copies (schema v8) must still
        enable the full device compare."""
        import hashlib
        from unittest.mock import patch

        from lcsas.db.connection import get_connection
        from lcsas.db.volume_copies import add_volume_copy
        from lcsas.db.volumes import get_volume_by_label

        db = tmp_path / "test.db"
        vol_id = self._make_burned_volume(db, "VOL_A", iso_sha256=None,
                                          disc_at=None)

        # "Device" whose bytes ARE the recorded image.
        disc_bytes = b"image-bytes" * 64
        device = tmp_path / "fake_device"
        device.write_bytes(disc_bytes)

        conn = get_connection(db)
        from lcsas.db.locations import ensure_location
        ensure_location(conn, "Vault")
        add_volume_copy(
            conn, volume_id=vol_id, location="Vault",
            iso_sha256=hashlib.sha256(disc_bytes).hexdigest(),
            iso_size_bytes=len(disc_bytes),
        )
        conn.close()

        with (
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
                  "read_disc_volume_id", return_value="VOL_A"),
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
                  return_value=True),
        ):
            result = main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                           "--device", str(device)])

        assert result == 0
        conn = get_connection(db)
        assert get_volume_by_label(conn, "VOL_A").status == "VERIFIED"
        conn.close()

        # And a tampered device fails against the same copy evidence.
        device.write_bytes(b"x" + disc_bytes[1:])
        with (
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
                  "read_disc_volume_id", return_value="VOL_A"),
            patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
                  return_value=True),
        ):
            result = main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                           "--device", str(device)])
        assert result == 1


def _fma05_catalog(db_path, volumes):
    """Create a catalog of BURNED volumes, one ACTIVE copy each.

    *volumes* maps label -> (location, disc_bytes); each copy row
    carries the SHA-256 + size of *disc_bytes* as its evidence (the
    rebuilt-catalog shape: no session_volumes rows).  Returns
    label -> volume_id.
    """
    import hashlib

    from lcsas.db.connection import get_connection
    from lcsas.db.locations import ensure_location
    from lcsas.db.schema import create_all
    from lcsas.db.volume_copies import add_volume_copy
    from lcsas.db.volumes import create_volume

    conn = get_connection(db_path)
    create_all(conn)
    ids = {}
    for label, (location, disc_bytes) in volumes.items():
        vol = create_volume(conn, label, f"uuid-{label}", "TEST_TINY",
                            2_097_152, "Home", "BURNED")
        ensure_location(conn, location)
        add_volume_copy(
            conn, volume_id=vol.volume_id, location=location,
            iso_sha256=hashlib.sha256(disc_bytes).hexdigest(),
            iso_size_bytes=len(disc_bytes),
        )
        ids[label] = vol.volume_id
    conn.commit()
    conn.close()
    return ids


def test_verify_disc_stamps_last_verified_at(tmp_path):
    """FMA-05: a passing ``verify --disc`` stamps last_verified_at on
    the volume's single ACTIVE copy WITHOUT an explicit --location; a
    failing verify leaves the stamp NULL (and records VERIFY_FAIL)."""
    from unittest.mock import patch

    from lcsas.db.connection import get_connection
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.db.volume_events import get_events_for_volume

    disc_bytes = b"fma05-payload" * 64
    device = tmp_path / "fake_device"
    device.write_bytes(disc_bytes)

    db = tmp_path / "pass.db"
    ids = _fma05_catalog(db, {"VOL_A": ("Vault", disc_bytes)})

    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
              "read_disc_volume_id", return_value="VOL_A"),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
              return_value=True),
    ):
        assert main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                     "--device", str(device)]) == 0

    conn = get_connection(db)
    (copy,) = get_copies_for_volume(conn, ids["VOL_A"])
    assert copy.location == "Vault"
    assert copy.last_verified_at is not None, (
        "a passing disc verify must stamp the copy"
    )
    conn.close()

    # FAIL: same catalog shape, tampered device — stamp must stay NULL.
    db_fail = tmp_path / "fail.db"
    ids = _fma05_catalog(db_fail, {"VOL_A": ("Vault", disc_bytes)})
    device.write_bytes(b"X" + disc_bytes[1:])

    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
              "read_disc_volume_id", return_value="VOL_A"),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
              return_value=True),
    ):
        assert main(["--catalog", str(db_fail), "verify", "VOL_A", "--disc",
                     "--device", str(device)]) == 1

    conn = get_connection(db_fail)
    (copy,) = get_copies_for_volume(conn, ids["VOL_A"])
    assert copy.last_verified_at is None, (
        "a FAILED disc verify must never stamp the copy"
    )
    assert get_events_for_volume(conn, ids["VOL_A"], "VERIFY_FAIL")
    conn.close()


def test_verify_disc_ambiguous_copies_require_location(tmp_path, caplog):
    """FMA-05: with ACTIVE copies at several locations and no
    --location, verify --disc refuses up front (before any device
    read) — the stamp must never guess which disc was in the drive."""
    from unittest.mock import patch

    from lcsas.db.connection import get_connection
    from lcsas.db.locations import ensure_location
    from lcsas.db.volume_copies import add_volume_copy

    disc_bytes = b"fma05-payload" * 64
    device = tmp_path / "fake_device"
    device.write_bytes(disc_bytes)
    db = tmp_path / "test.db"
    ids = _fma05_catalog(db, {"VOL_A": ("Vault", disc_bytes)})

    conn = get_connection(db)
    ensure_location(conn, "Offsite")
    add_volume_copy(conn, volume_id=ids["VOL_A"], location="Offsite")
    conn.close()

    with patch(
        "lcsas.iso.xorriso.SubprocessXorrisoRunner.read_disc_volume_id",
        return_value="VOL_A",
    ) as mock_id:
        assert main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                     "--device", str(device)]) == 1
    assert "pass --location" in caplog.text
    mock_id.assert_not_called()


def test_verify_all_disc_iterates_copies(tmp_path, capsys):
    """FMA-05: ``verify --all --disc`` walks ACTIVE copies with one
    prompt per disc — PASS stamps the copy, FAIL records VERIFY_FAIL
    without stamping, 's' skips — and prints the result table."""
    from unittest.mock import patch

    from lcsas.db.connection import get_connection
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.db.volume_events import get_events_for_volume
    from lcsas.db.volumes import get_volume_by_label

    disc_bytes = b"fma05-batch" * 64
    device = tmp_path / "fake_device"
    device.write_bytes(disc_bytes)

    db = tmp_path / "test.db"
    ids = _fma05_catalog(db, {
        "VOL_A": ("Vault", disc_bytes),         # device matches → PASS
        "VOL_B": ("Vault", b"other-image"),     # hash mismatch → FAIL
        "VOL_C": ("Vault", disc_bytes),         # operator skips
    })

    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
              "read_disc_volume_id", side_effect=["VOL_A", "VOL_B"]),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
              return_value=True),
        patch("builtins.input", side_effect=["", "", "s"]),
    ):
        rc = main(["--catalog", str(db), "verify", "--all", "--disc",
                   "--device", str(device)])
    assert rc == 1, "one FAIL must make the batch exit non-zero"

    captured = capsys.readouterr()
    assert "Device hash verify: PASS" in captured.out
    assert "Device hash verify: FAIL" in captured.err
    assert "FAIL" not in captured.out.split("Batch disc verification")[0]
    assert "Batch disc verification results:" in captured.out
    assert "1 passed, 1 failed, 1 skipped" in captured.out

    conn = get_connection(db)
    (copy_a,) = get_copies_for_volume(conn, ids["VOL_A"])
    assert copy_a.last_verified_at is not None
    assert get_volume_by_label(conn, "VOL_A").status == "VERIFIED"

    (copy_b,) = get_copies_for_volume(conn, ids["VOL_B"])
    assert copy_b.last_verified_at is None
    assert get_volume_by_label(conn, "VOL_B").status == "BURNED"
    assert get_events_for_volume(conn, ids["VOL_B"], "VERIFY_FAIL")

    (copy_c,) = get_copies_for_volume(conn, ids["VOL_C"])
    assert copy_c.last_verified_at is None
    assert not get_events_for_volume(conn, ids["VOL_C"], "VERIFY_PASS")
    assert not get_events_for_volume(conn, ids["VOL_C"], "VERIFY_FAIL")
    conn.close()


def test_verify_all_disc_wrong_disc_records_nothing(tmp_path, capsys):
    """FMA-05 + FMA-03: in batch mode a wrong disc in the drive is
    operator error — counted SKIPPED, no event, no stamp."""
    from unittest.mock import patch

    from lcsas.db.connection import get_connection
    from lcsas.db.volume_copies import get_copies_for_volume

    disc_bytes = b"fma05-wrong" * 64
    device = tmp_path / "fake_device"
    device.write_bytes(disc_bytes)
    db = tmp_path / "test.db"
    ids = _fma05_catalog(db, {"VOL_A": ("Vault", disc_bytes)})

    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
              "read_disc_volume_id", return_value="VOL_OTHER"),
        patch("builtins.input", side_effect=[""]),
    ):
        rc = main(["--catalog", str(db), "verify", "--all", "--disc",
                   "--device", str(device)])
    assert rc == 1, "nothing verified → non-zero"

    captured = capsys.readouterr()
    assert "Wrong disc" in captured.out + captured.err

    conn = get_connection(db)
    (copy,) = get_copies_for_volume(conn, ids["VOL_A"])
    assert copy.last_verified_at is None
    n_events = conn.execute(
        "SELECT COUNT(*) FROM volume_events WHERE volume_id = ?",
        (ids["VOL_A"],),
    ).fetchone()[0]
    assert n_events == 0, "wrong disc is operator error — nothing recorded"
    conn.close()


def test_verify_disc_refuses_a_volume_whose_stage_did_not_finish(
    tmp_path, caplog,
):
    """#1080: `verify --disc --location` recorded the disc of a STAGING
    volume whose stage was killed before its ISO hash was recorded (#665)
    and made it VERIFIED on readability alone.  It is refused before the
    drive is read, unless --allow-incomplete-staging."""
    from lcsas.db.locations import ensure_location
    from lcsas.db.sessions import add_session_volume, create_session
    from lcsas.db.volumes import get_volume_by_label

    db = tmp_path / "test.db"
    conn = get_connection(db)
    create_all(conn)
    vol = create_volume(conn, "VOL_K", "uuid-k", "TEST_TINY", 2_097_152,
                        "Home", "STAGING")
    ensure_location(conn, "Home")
    session = create_session(conn, media_type="TEST_TINY", staging_dir="/tmp")
    add_session_volume(conn, session_id=session.session_id,
                       volume_id=vol.volume_id, iso_path="/gone/k.iso",
                       iso_sha256="", iso_size_bytes=None)
    conn.commit()
    conn.close()

    args = ["--catalog", str(db), "verify", "VOL_K", "--disc", "--location",
            "Home", "--device", "/dev/null"]
    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.read_disc_volume_id",
               side_effect=AssertionError("the drive was read")) as m:
        assert main(args) == 1
    m.assert_not_called()
    assert "did not finish" in caplog.text
    assert "--allow-incomplete-staging" in caplog.text
    conn = get_connection(db)
    assert get_volume_by_label(conn, "VOL_K").status == "STAGING"
    assert conn.execute("SELECT COUNT(*) FROM volume_copies").fetchone()[0] == 0
    conn.close()

    # With the flag the disc is read (here: no Volume ID, nothing recorded).
    from lcsas.iso.xorriso import MediaStatus

    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.read_disc_volume_id",
               return_value="") as m, \
         patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.media_status",
               return_value=MediaStatus.NO_MEDIA):
        assert main([*args, "--allow-incomplete-staging"]) == 1
    m.assert_called_once()


@pytest.mark.parametrize("disc", [False, True])
def test_verify_all_with_an_unknown_location_is_an_error(
    tmp_path, caplog, disc,
):
    """#1088: `verify --all [--disc] --location Ofsite` printed "No volumes
    to verify." / "No ACTIVE discs to verify." and exited 0, so a cron job
    with a mistyped location passed forever."""
    from lcsas.db.locations import ensure_location

    db = tmp_path / "test.db"
    conn = get_connection(db)
    create_all(conn)
    ensure_location(conn, "Offsite")
    ensure_location(conn, "Home")
    conn.close()

    with patch("builtins.input", side_effect=AssertionError("prompted")):
        rc = main(["--catalog", str(db), "verify", "--all",
                   *(["--disc"] if disc else []), "--location", "Ofsite"])
    assert rc == 1
    text = caplog.text
    assert "location 'Ofsite' is not registered" in text
    assert "did you mean: Offsite" in text
    assert "Registered locations: Home, Offsite." in text
    assert "to verify" not in text

    # A registered location with nothing there is still "nothing to do".
    caplog.clear()
    rc = main(["--catalog", str(db), "verify", "--all",
               *(["--disc"] if disc else []), "--location", "Offsite"])
    assert rc == 0
    assert "to verify." in caplog.text


def _batch_with_one_blank_id(tmp_path, media_status):
    """`verify --all --disc` over VOL_A (passes) and VOL_B (no Volume ID
    can be read; the drive reports *media_status*)."""
    from lcsas.iso.xorriso import MediaStatus

    disc_bytes = b"batch-1084" * 64
    device = tmp_path / "fake_device"
    device.write_bytes(disc_bytes)
    db = tmp_path / "test.db"
    ids = _fma05_catalog(db, {"VOL_A": ("Vault", disc_bytes),
                              "VOL_B": ("Vault", disc_bytes)})
    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
              "read_disc_volume_id", side_effect=["VOL_A", ""]),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.media_status",
              return_value=getattr(MediaStatus, media_status)),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
              return_value=True),
        patch("builtins.input", side_effect=["", ""]),
    ):
        rc = main(["--catalog", str(db), "verify", "--all", "--disc",
                   "--device", str(device)])
    return rc, db, ids


def _events(db, volume_id, kind):
    from lcsas.db.volume_events import get_events_for_volume

    conn = get_connection(db)
    try:
        return get_events_for_volume(conn, volume_id, kind)
    finally:
        conn.close()


@pytest.mark.parametrize("media_status", ["CLOSED", "APPENDABLE"])
def test_verify_all_disc_unreadable_disc_fails_the_batch(
    tmp_path, caplog, media_status,
):
    """#1084: a written disc whose Volume ID cannot be read (the rotted
    disc the yearly batch exists to find) was reported SKIPPED, and the
    batch exited 0 because another disc passed.  It is UNREADABLE now:
    counted, VERIFY_FAIL recorded, exit 1."""
    rc, db, ids = _batch_with_one_blank_id(tmp_path, media_status)
    assert rc == 1
    text = caplog.text
    assert "VOL_B" in text and "UNREADABLE" in text
    assert "1 passed, 0 failed, 0 skipped, 1 unreadable" in text
    (fail,) = _events(db, ids["VOL_B"], "VERIFY_FAIL")
    assert "Volume ID could not be read" in fail.detail
    assert _events(db, ids["VOL_A"], "VERIFY_PASS")


@pytest.mark.parametrize("media_status", ["NO_MEDIA", "BLANK", "UNKNOWN"])
def test_verify_all_disc_no_written_disc_records_nothing_but_fails(
    tmp_path, caplog, media_status,
):
    """#1084, FMA-03: with no written disc in the drive (Enter pressed too
    early, a blank) nothing is recorded, but the disc was not verified:
    NOT READ, exit 1."""
    rc, db, ids = _batch_with_one_blank_id(tmp_path, media_status)
    assert rc == 1
    assert "1 passed, 0 failed, 0 skipped, 1 not read" in caplog.text
    assert not _events(db, ids["VOL_B"], "VERIFY_FAIL")
    assert not _events(db, ids["VOL_B"], "VERIFY_PASS")


def test_verify_disc_unreadable_disc_records_a_failure(tmp_path, caplog):
    """#1084, single volume: the same unreadable disc is a recorded
    failure (a missing disc still records nothing, see
    test_verify_disc_unreadable_volume_id_records_nothing)."""
    from lcsas.iso.xorriso import MediaStatus

    db = tmp_path / "test.db"
    ids = _fma05_catalog(db, {"VOL_A": ("Vault", b"x" * 64)})
    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
              "read_disc_volume_id", return_value=""),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.media_status",
              return_value=MediaStatus.CLOSED),
    ):
        assert main(["--catalog", str(db), "verify", "VOL_A", "--disc",
                     "--device", "/dev/null"]) == 1
    assert "its Volume ID cannot be read" in caplog.text
    assert _events(db, ids["VOL_A"], "VERIFY_FAIL")


# -- #1009: plain verify reads the disc; --iso checks the ISO image ---------


def test_plain_verify_reads_the_disc(tmp_path, caplog):
    """#1009 (owner, 2026-11-29): ``lcsas verify LABEL`` reads the disc
    back, as ``--disc`` did; before rc15 it checked the ISO image."""
    disc_bytes = b"plain-1009" * 64
    device = tmp_path / "fake_device"
    device.write_bytes(disc_bytes)
    db = tmp_path / "test.db"
    ids = _fma05_catalog(db, {"VOL_A": ("Vault", disc_bytes)})
    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
              "read_disc_volume_id", return_value="VOL_A"),
        patch("lcsas.ecc.dvdisaster.select_ecc_runner",
              side_effect=AssertionError("an ISO was checked")),
    ):
        assert main(["--catalog", str(db), "verify", "VOL_A",
                     "--device", str(device)]) == 0
    assert "Device hash verify: PASS" in caplog.text
    assert "No disc was read" not in caplog.text
    (ev,) = _events(db, ids["VOL_A"], "VERIFY_PASS")
    assert ev.detail == "Disc verify"
    # #1183: the check names the disc read, and where it is kept.
    assert ev.location == "Vault" and ev.disc_id is not None


@pytest.mark.parametrize("media_status", ["NO_MEDIA", "BLANK", "UNKNOWN"])
def test_plain_verify_with_no_disc_names_the_iso_flag(
    tmp_path, caplog, media_status,
):
    """#1009: an existing wrapper that runs plain ``verify`` with no disc
    in the drive gets exit 1, nothing recorded, and a line naming
    ``--iso``."""
    from lcsas.iso.xorriso import MediaStatus

    db = tmp_path / "test.db"
    ids = _fma05_catalog(db, {"VOL_A": ("Vault", b"x" * 64)})
    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
              "read_disc_volume_id", return_value=""),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.media_status",
              return_value=getattr(MediaStatus, media_status)),
    ):
        assert main(["--catalog", str(db), "verify", "VOL_A",
                     "--device", "/dev/sr9"]) == 1
    assert caplog.records[-1].getMessage() == (
        "No disc was read.  Put the disc of VOL_A in /dev/sr9 and run it "
        "again, or check its ISO image instead: 'lcsas verify VOL_A --iso'."
    )
    assert not _events(db, ids["VOL_A"], "VERIFY_FAIL")
    assert not _events(db, ids["VOL_A"], "VERIFY_PASS")


def test_plain_verify_of_a_volume_with_no_disc_names_the_iso_flag(
    tmp_path, caplog,
):
    """A volume with no disc recorded (staged, not yet burned): the
    refusal names --location and the ISO check."""
    db = tmp_path / "test.db"
    conn = get_connection(db)
    create_all(conn)
    create_volume(conn, "VOL_S", "u-s", "TEST_TINY", 2_097_152, "Home",
                  "STAGING")
    conn.close()
    with patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
               "read_disc_volume_id",
               side_effect=AssertionError("the drive was read")):
        assert main(["--catalog", str(db), "verify", "VOL_S"]) == 1
    assert ("To check its ISO image instead: 'lcsas verify VOL_S --iso'."
            in caplog.text)


def test_bare_iso_checks_the_staged_iso_and_reads_no_disc(tmp_path, caplog):
    """``--iso`` with no PATH checks the ISO recorded at stage time."""
    import hashlib

    from lcsas.db.sessions import add_session_volume, create_session

    iso = tmp_path / "VOL_I.iso"
    iso.write_bytes(b"iso-1009" * 64)
    db = tmp_path / "test.db"
    conn = get_connection(db)
    create_all(conn)
    vol = create_volume(conn, "VOL_I", "u-i", "TEST_TINY", 2_097_152,
                        "Home", "BURNED")
    session = create_session(conn, media_type="TEST_TINY", staging_dir="/tmp")
    add_session_volume(conn, session_id=session.session_id,
                       volume_id=vol.volume_id, iso_path=str(iso),
                       iso_sha256=hashlib.sha256(iso.read_bytes()).hexdigest(),
                       iso_size_bytes=iso.stat().st_size)
    conn.commit()
    conn.close()
    with (
        patch("lcsas.ecc.dvdisaster.select_ecc_runner", return_value=None),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
              "read_disc_volume_id",
              side_effect=AssertionError("the drive was read")),
    ):
        assert main(["--catalog", str(db), "verify", "VOL_I", "--iso"]) == 0
    assert f"Verifying ISO: {iso}" in caplog.text
    assert caplog.records[-1].getMessage().startswith(
        "Checked the ISO image in the staging area. No disc was read.")


def test_iso_before_the_label_says_to_put_the_label_first(tmp_path, caplog):
    """``lcsas verify --iso LABEL``: argparse gives the label to --iso as
    its PATH; the message says which order works."""
    db = tmp_path / "test.db"
    conn = get_connection(db)
    create_all(conn)
    conn.close()
    assert main(["--catalog", str(db), "verify", "--iso", "VOL_X"]) == 2
    assert ("put the label first: 'lcsas verify VOL_X --iso'."
            in caplog.text)


def test_iso_and_disc_together_are_a_usage_error(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["--catalog", str(tmp_path / "c.db"), "verify", "V", "--iso",
              "--disc"])
    assert exc.value.code == 2


def test_plain_verify_all_without_a_terminal_names_the_iso_flag(
    tmp_path, caplog,
):
    """#1009: a cron job running plain ``verify --all`` (an ISO check
    before rc15) now meets the per-disc prompt with no terminal: nothing
    is read, exit 1, and the line names ``--all --iso``."""
    db = tmp_path / "test.db"
    _fma05_catalog(db, {"VOL_A": ("Vault", b"x" * 64)})
    with (
        patch("builtins.input", side_effect=EOFError),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner."
              "read_disc_volume_id",
              side_effect=AssertionError("the drive was read")),
    ):
        assert main(["--catalog", str(db), "verify", "--all"]) == 1
    assert ("To check the ISO images instead, which asks nothing: "
            "'lcsas verify --all --iso'." in caplog.text)


def test_all_with_an_iso_path_is_refused(tmp_path, caplog):
    """``--all --iso PATH``: one ISO file cannot be every volume's."""
    db = tmp_path / "test.db"
    _fma05_catalog(db, {"VOL_A": ("Vault", b"x" * 64)})
    assert main(["--catalog", str(db), "verify", "--all", "--iso",
                 str(tmp_path / "x.iso")]) == 2
    assert "with --all, give --iso alone" in caplog.text


@pytest.mark.parametrize("mark", ["--mark-verified", "--mark-failed"])
def test_verify_all_refuses_a_mark(tmp_path, capsys, mark):
    """#1222: ``verify --all`` read every disc and ignored the mark."""
    from unittest.mock import patch

    from lcsas.db.connection import get_connection
    from lcsas.db.volume_events import get_events_for_volume

    db = tmp_path / "test.db"
    ids = _fma05_catalog(db, {"VOL_A": ("Vault", b"image")})
    with patch("builtins.input", side_effect=AssertionError("asked")):
        rc = main(["--catalog", str(db), "verify", "--all", mark])
    assert rc == 2
    captured = capsys.readouterr()
    assert f"{mark} records a check of one volume's disc" in (
        captured.out + captured.err)
    conn = get_connection(db)
    assert not get_events_for_volume(conn, ids["VOL_A"], "VERIFY_PASS")
    assert not get_events_for_volume(conn, ids["VOL_A"], "VERIFY_FAIL")
    conn.close()
