"""#1318: aborting the unburned volume of a half-burned session.

A burn session of two volumes for one location: the first is burned and
its disc is in service there, the second was never burned.  The first
disc lists backups whose packs are on the second.  After ``session
abort`` (or ``catalog reconcile --fix``) deleted the second, a restore
from that location's discs ended "0 of 12 files were restored" for those
backups, by every tier, while ``location list`` said the location held
every burned pack.

So the deletion is refused unless ``--allow-incomplete-location`` is
given, the refusal says what is true and what to do, and ``stage
--clean`` no longer offers the abort for such a session.  The orchestrator
side (a real stage and burn) is in ``test_pack_list.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from tests.unit.test_cli_session import _write_session_config

SID = "sess-half-001"
BURNED, WAITING = "TEST_VOL_0001", "TEST_VOL_0002"


def _half_burned(tmp_path: Path, *, disc_at: str = "Home_Shelf",
                 iso: bool = True) -> tuple[str, str]:
    """A session of two volumes staged for Home_Shelf two days ago: the
    first VERIFIED with a disc at *disc_at*, the second never burned."""
    from lcsas.db.packs import register_pack
    from lcsas.db.repos import register_repo
    from lcsas.db.sessions import add_session_volume, create_session
    from lcsas.db.volume_copies import add_volume_copy
    from lcsas.db.volume_packs import bulk_link_packs
    from lcsas.db.volumes import create_volume

    cfg, db = _write_session_config(tmp_path)
    session_dir = tmp_path / "staging" / SID
    session_dir.mkdir(parents=True)
    (session_dir / "session.json").write_text("{}", encoding="utf-8")
    conn = get_connection(db)
    try:
        register_repo(conn, "r1", "R1", "/mnt/r1")
        create_session(conn, media_type="TEST_TINY",
                       staging_dir=str(session_dir), session_id=SID)
        conn.execute("INSERT OR IGNORE INTO locations (name) VALUES (?)",
                     (disc_at,))
        for n, (label, status) in enumerate(
                ((BURNED, "VERIFIED"), (WAITING, "STAGING"))):
            pack = register_pack(conn, sha256=f"{n + 1:064x}",
                                 size_bytes=100, repo_id="r1")
            vol = create_volume(conn, label=label, uuid=f"uuid-{label}",
                                media_type="TEST_TINY",
                                capacity_bytes=2_097_152, status=status)
            bulk_link_packs(conn, vol.volume_id, [pack.pack_id])
            iso_path = session_dir / f"{label}.iso"
            if iso:
                iso_path.write_bytes(b"\x00" * 64)
            add_session_volume(conn, SID, vol.volume_id, str(iso_path),
                               iso_sha256="c" * 64, iso_size_bytes=64)
            conn.execute(
                "UPDATE volumes SET created_at = datetime('now', "
                "'-48 hours') WHERE volume_id = ?", (vol.volume_id,))
            if status == "VERIFIED":
                add_volume_copy(conn, vol.volume_id, disc_at)
        conn.commit()
    finally:
        conn.close()
    return cfg, db


def _labels(db: str) -> list[str]:
    conn = get_connection(db)
    try:
        return sorted(str(r[0]) for r in conn.execute(
            "SELECT label FROM volumes"))
    finally:
        conn.close()


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    got = capsys.readouterr()
    return " ".join((got.out + got.err).split())


REFUSAL = (
    f"Not deleting {WAITING}: staged for Home_Shelf in burn session {SID} "
    f"together with {BURNED}, which has a disc in service there. The "
    f"discs of that session list the backups it staged and name {WAITING} "
    f"for some of their packs. Without {WAITING}, those backups cannot be "
    f"restored from the discs at Home_Shelf, by any restore tier, until a "
    f"new volume with those packs is burned for Home_Shelf. If the ISO of "
    f"{WAITING} is still there, burn it ('lcsas burn --session {SID}', or "
    f"'lcsas burn-iso' on the computer with the drive); if a disc of it "
    f"was burned on another computer, import its receipt ('lcsas catalog "
    f"import-receipts <receipt files>'). Only if it cannot be burned any "
    f"more: run the same command again with --allow-incomplete-location, "
    f"then at once 'lcsas stage --for-location Home_Shelf' and burn the "
    f"volume it stages: its disc completes Home_Shelf. (That stage takes "
    f"these packs only once {WAITING} is deleted.)"
)


@pytest.mark.parametrize("extra", [
    [SID], ["--volume", WAITING], ["--dry-run", SID],
    ["--dry-run", "--volume", WAITING],
])
def test_session_abort_is_refused_and_says_what_is_true(
        tmp_path, capsys, extra) -> None:
    cfg, db = _half_burned(tmp_path)
    capsys.readouterr()
    assert main(["--config", cfg, "session", "abort", "--yes", *extra]) == 1
    out = _out(capsys)
    assert f"{REFUSAL} Nothing was deleted." in out
    assert "Aborted" not in out and "Would delete" not in out
    assert _labels(db) == [BURNED, WAITING]
    assert (tmp_path / "staging" / SID / f"{WAITING}.iso").exists()


@pytest.mark.parametrize("extra", [[SID], ["--volume", WAITING]])
def test_session_abort_deletes_it_with_the_flag(
        tmp_path, capsys, extra) -> None:
    """The owner's word: the volume goes, and the warning says that every
    restore tier is affected and names the stage for the location."""
    cfg, db = _half_burned(tmp_path)
    capsys.readouterr()
    assert main(["--config", cfg, "session", "abort", "--yes",
                 "--allow-incomplete-location", *extra]) == 0
    out = _out(capsys)
    assert "Not deleting" not in out
    assert (
        f"Burned volume(s) of the same burn session: {BURNED}. Their discs "
        f"list the backups that session staged, and their pack lists "
        f"(LCSAS_PACKS.txt) name {WAITING}, which will then never exist (a "
        f"label is never used twice). Until a later stage is burned, the "
        f"backups that need a pack of {WAITING} cannot be restored from "
        f"those discs, by any restore tier: the restore lists them and "
        f"then cannot find their packs. Older backups are not affected. "
        f"Stage and burn again at once ('lcsas stage --for-location "
        f"Home_Shelf', then burn it): the newest disc then names where "
        f"those packs went."
    ) in out
    assert _labels(db) == [BURNED]


def test_the_question_is_not_asked_for_a_refused_abort(
        tmp_path, capsys, monkeypatch) -> None:
    cfg, db = _half_burned(tmp_path)

    def _never(_prompt: str = "") -> str:
        raise AssertionError("must not ask")

    monkeypatch.setattr("builtins.input", _never)
    capsys.readouterr()
    assert main(["--config", cfg, "session", "abort", SID]) == 1
    assert "Not deleting" in _out(capsys)
    assert _labels(db) == [BURNED, WAITING]


def test_a_disc_at_another_location_does_not_hold_the_volume(
        tmp_path, capsys) -> None:
    """The sibling's only disc is kept elsewhere: the location the volume
    was staged for has no disc that names it."""
    cfg, db = _half_burned(tmp_path, disc_at="Bank_Box")
    capsys.readouterr()
    assert main(["--config", cfg, "session", "abort", "--yes", SID]) == 0
    assert _labels(db) == [BURNED]


def test_stage_clean_does_not_offer_the_abort(tmp_path, capsys) -> None:
    """#1318 items 2 and 3: the refusal of 'stage --clean' named 're-burn
    or abort'.  It names the receipts (a server with no drive can follow
    no other step when the disc was burned elsewhere), and not the abort
    while a disc of the session is in service at that location."""
    cfg, db = _half_burned(tmp_path)
    capsys.readouterr()
    assert main(["--config", cfg, "stage", "--clean", "--session", SID]) == 1
    out = _out(capsys)
    assert out.endswith(
        f"Cleaning now would permanently strand their packs as falsely "
        f"'archived'. Re-burn the session ('lcsas burn --session {SID}'), "
        f"or, if its discs were burned on another computer, import their "
        f"receipts ('lcsas catalog import-receipts <receipt files>'). Do "
        f"not abort it: {BURNED} of this session has a disc at Home_Shelf, "
        f"and that disc lists backups whose packs are on the volumes not "
        f"burned yet."
    )
    assert "lcsas session abort" not in out
    assert _labels(db) == [BURNED, WAITING]


def test_stage_clean_names_the_receipts_before_the_abort(
        tmp_path, capsys) -> None:
    """No disc of the session at that location: the abort is still a way
    out, but only after the receipts."""
    cfg, _db = _half_burned(tmp_path, disc_at="Bank_Box")
    capsys.readouterr()
    assert main(["--config", cfg, "stage", "--clean", "--session", SID]) == 1
    assert _out(capsys).endswith(
        f"Re-burn the session ('lcsas burn --session {SID}'); or, if its "
        f"discs were burned on another computer, import their receipts "
        f"('lcsas catalog import-receipts <receipt files>'); or, only if "
        f"none of its discs was burned, abort it ('lcsas session abort "
        f"{SID}') to return the packs to the unarchived pool."
    )


def test_reconcile_keeps_the_ghost_without_the_flag(tmp_path, capsys) -> None:
    """The ISO is gone, so the volume is a ghost: 'reconcile' says why it
    is kept, with or without --fix, and exits 1; with the flag --fix
    deletes it."""
    _cfg, db = _half_burned(tmp_path, iso=False)
    capsys.readouterr()
    for argv in (["catalog", "reconcile"],
                 ["catalog", "reconcile", "--fix", "--yes"]):
        assert main(["--catalog", db, *argv]) == 1
        out = _out(capsys)
        assert REFUSAL in out
        assert "Deleting ghost volume" not in out
        assert "Run 'lcsas catalog reconcile --fix' to delete" not in out
        assert _labels(db) == [BURNED, WAITING]

    assert main(["--catalog", db, "catalog", "reconcile", "--fix", "--yes",
                 "--allow-incomplete-location"]) == 0
    out = _out(capsys)
    assert f"Deleting ghost volume {WAITING}" in out
    assert "by any restore tier" in out
    assert _labels(db) == [BURNED]


def _waiting_packs_on_a_later_disc(db: str, disc_at: str) -> None:
    """The unburned volume's packs, on a newer volume with a disc at
    *disc_at*: its first disc failed, and they were staged again."""
    from lcsas.db.volume_copies import add_volume_copy
    from lcsas.db.volume_packs import bulk_link_packs
    from lcsas.db.volumes import create_volume, get_volume_by_label

    conn = get_connection(db)
    try:
        old = get_volume_by_label(conn, WAITING)
        assert old is not None
        packs = [int(r[0]) for r in conn.execute(
            "SELECT pack_id FROM volume_packs WHERE volume_id = ?",
            (old.volume_id,))]
        assert packs
        new = create_volume(conn, label="TEST_VOL_0003", uuid="uuid-0003",
                            media_type="TEST_TINY", capacity_bytes=2_097_152,
                            status="VERIFIED")
        bulk_link_packs(conn, new.volume_id, packs)
        conn.execute("INSERT OR IGNORE INTO locations (name) VALUES (?)",
                     (disc_at,))
        add_volume_copy(conn, new.volume_id, disc_at)
        conn.commit()
    finally:
        conn.close()


def test_not_refused_once_the_packs_are_on_another_disc_there(
        tmp_path, capsys) -> None:
    """The refusal said the backups could not be restored from the discs
    at Home_Shelf, and asked for a disc nobody needs."""
    cfg, db = _half_burned(tmp_path)
    _waiting_packs_on_a_later_disc(db, "Home_Shelf")
    assert main(["--config", cfg, "session", "abort", "--yes", SID]) == 0
    assert "Not deleting" not in _out(capsys)
    assert _labels(db) == [BURNED, "TEST_VOL_0003"]


def test_still_refused_when_that_disc_is_at_another_location(
        tmp_path, capsys) -> None:
    cfg, db = _half_burned(tmp_path)
    _waiting_packs_on_a_later_disc(db, "Bank_Box")
    assert main(["--config", cfg, "session", "abort", "--yes", SID]) != 0
    assert REFUSAL in _out(capsys)
    assert _labels(db) == [BURNED, WAITING, "TEST_VOL_0003"]
