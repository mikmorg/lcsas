"""A catalog rebuild reads every disc in one run, into a new catalog, of
one archive (#1181, #1182).

#1181: a rebuild into an output that already held records kept those
records beside the discs' (disc records by uuid, the rest by natural
key), and one freshness baseline for the whole file outranked every disc
once the owner had recorded anything.  Discs read in two runs then gave
another catalog than the same discs read in one: a lost volume kept
VERIFIED with its disc in service, one disc recorded twice.  Such an
output is now refused, untouched, and the way on is the one-shot
rebuild: move the file aside, read every disc in one command.

#1182: the catalog has no archive identity, so a disc of another archive
merged without a word.  Discs that share no repository and no volume
are now refused, whichever of them is the freshest.
"""

from __future__ import annotations

import itertools
import os
import sqlite3
from pathlib import Path

import pytest

from lcsas.db import schema
from lcsas.db.connection import get_connection
from lcsas.db.rebuild import RebuildRefusedError, rebuild_catalog
from tests.unit.test_db_rebuild import (
    FRESH_MTIME,
    STALE_MTIME,
    _build_disc,
    _dump_catalog,
    _keep_mtime_write,
    _label,
    _status,
    _write_volume_info,
    merged,
)

#: The one-drive steps every refusal hint and the label line give, with
#: the output still to fill in (#1181 review).
ONE_DRIVE = (
    "put the disc with the highest number in the drive, run 'lcsas "
    "catalog rebuild <its folder> --output {output}', and for each disc it "
    "lists as having no record of where it is kept or whether it was "
    "burned, put that disc in the drive and run 'lcsas --catalog {output} "
    "verify <label> --disc --location <where it is kept>'. With a drive "
    "for each disc, "
    "name every disc in that one command instead; or copy catalog.db and "
    "volume_info.json of each disc into a folder of its own and name those "
    "folders."
)


def _disc_of(base: Path, name: str, repos: list[str],
             volumes: list[tuple[str, str]]) -> Path:
    """A disc catalog listing *repos* (repo ids) and *volumes* (label,
    uuid), all VERIFIED."""
    disc = base / name
    disc.mkdir()
    conn = get_connection(disc / "catalog.db")
    schema.create_all(conn)
    for repo_id in repos:
        conn.execute(
            "INSERT INTO repositories (repo_id, name, mirror_path) "
            "VALUES (?, ?, '/mnt/mirror')", (repo_id, f"{repo_id}-set"),
        )
    for label, uuid_ in volumes:
        conn.execute(
            "INSERT INTO volumes (label, uuid, media_type, capacity_bytes, "
            "status, created_at) VALUES (?, ?, 'BD25', 25000000000, "
            "'VERIFIED', '2026-01-01 00:00:00')", (label, uuid_),
        )
    conn.commit()
    conn.close()
    return disc


def _files(folder: Path) -> dict[str, bytes]:
    """Every file in *folder* but catalog locks, with its bytes."""
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir())
            if p.is_file() and p.suffix != ".lock"}


# -- #1181: an output that holds records --------------------------------


def test_an_output_with_records_is_refused_and_left_as_it_was(
    tmp_path: Path,
) -> None:
    older = _disc_of(tmp_path, "older", ["r1"], [(_label(1), "u1")])
    newer = _disc_of(tmp_path, "newer", ["r1"],
                     [(_label(1), "u1"), (_label(2), "u2")])
    folder = tmp_path / "home"
    folder.mkdir()
    output = folder / "catalog.db"
    assert rebuild_catalog([older], output).ok
    before = _files(folder)

    with pytest.raises(RebuildRefusedError) as refused:
        rebuild_catalog([newer], output)

    # Not merged, not migrated, no copy made beside it (#1235).
    assert _files(folder) == before
    assert str(refused.value) == (
        f"The catalog at {output} already holds 1 volume(s) and 1 backup "
        f"set(s). A rebuild makes a new catalog from discs alone. It does "
        f"not read discs into a catalog that holds records: those records "
        f"would stay beside what the discs say, so discs read in two runs "
        f"would give another catalog than the same discs read in one. "
        f"Nothing was rebuilt."
    )
    receipts = folder / "receipts"
    assert refused.value.recovery_hint == (
        f"If this is the catalog you use, it needs no rebuild: record a "
        f"disc you found with 'lcsas --catalog {output} verify <label> "
        f"--disc --location <where it is kept>'. To rebuild it, move "
        f"catalog.db, catalog.db-wal and catalog.db-shm (those that are "
        f"there) out of {folder} into another folder and keep them. Then "
        f"{ONE_DRIVE} Whatever the old catalog recorded after that disc was "
        f"staged must then be recorded again: burns recorded from receipts "
        f"('lcsas --catalog {output} catalog import-receipts "
        f"--allow-unhashed {receipts}{os.sep}*.json'), discs destroyed, "
        f"lost or moved (the "
        f"rebuild's last lines give those commands), locations added and "
        f"backup sets retired."
    ).replace("{output}", str(output))


def test_an_output_holding_only_the_init_location_is_used(
    tmp_path: Path,
) -> None:
    """'lcsas init' with a config registers its default location: that
    catalog holds no record a disc brings, so the rebuild writes it."""
    disc = _disc_of(tmp_path, "disc", ["r1"], [(_label(1), "u1")])
    output = tmp_path / "catalog.db"
    conn = get_connection(output)
    schema.ensure_schema(conn)
    conn.execute("INSERT INTO locations (name) VALUES ('Home')")
    conn.commit()
    conn.close()

    result = rebuild_catalog([disc], output)

    assert result.ok, result.errors
    assert result.volumes_merged == 1


def test_a_wal_left_beside_a_missing_output_is_refused(
    tmp_path: Path,
) -> None:
    """A catalog moved away without its -wal: SQLite would apply that
    file to the new catalog."""
    disc = _disc_of(tmp_path, "disc", ["r1"], [(_label(1), "u1")])
    output = tmp_path / "catalog.db"
    Path(f"{output}-wal").write_bytes(b"left behind")

    with pytest.raises(RebuildRefusedError) as refused:
        rebuild_catalog([disc], output)

    assert not output.exists()
    assert str(refused.value) == (
        f"There is no catalog at {output}, but catalog.db-wal is beside "
        f"it, left by a catalog that was moved or deleted: SQLite would "
        f"apply it to the new catalog. Nothing was rebuilt."
    )
    assert refused.value.recovery_hint.startswith(
        f"Move catalog.db-wal, catalog.db-shm and catalog.db-journal (those "
        f"that are there) out of {tmp_path}"
    )


def _lost_then_newer(base: Path) -> tuple[Path, Path]:
    """Disc 2 and the newer disc 3 of one archive (#1181 (b)).

    Disc 2 is volume 2's own disc: volume 1 is VERIFIED with a disc at
    Home, volume 2 STAGING.  Disc 3, staged later, records volume 1's
    disc as lost (volume DEPRECATED) and volume 2's disc burned at Home.
    """
    disc2 = _build_disc(base, "disc2", STALE_MTIME, [
        (_label(1), "uuid-1", "VERIFIED", "2026-01-01 00:00:00"),
        (_label(2), "uuid-2", "STAGING", "2026-02-01 00:00:00"),
    ])
    disc3 = _build_disc(base, "disc3", FRESH_MTIME, [
        (_label(1), "uuid-1", "DEPRECATED", "2026-01-01 00:00:00"),
        (_label(2), "uuid-2", "VERIFIED", "2026-02-01 00:00:00"),
        (_label(3), "uuid-3", "STAGING", "2026-04-01 00:00:00"),
    ])
    for disc, lost in ((disc2, False), (disc3, True)):
        rows = [
            ("INSERT INTO locations (name) VALUES ('Home')", ()),
            ("INSERT INTO volume_copies (volume_id, location, status, "
             "burn_date, uuid, lost) SELECT volume_id, 'Home', ?, "
             "'2026-01-02T00:00:00+00:00', 'disc-1', ? FROM volumes "
             "WHERE uuid = 'uuid-1'",
             ("DESTROYED" if lost else "ACTIVE", int(lost))),
        ]
        if lost:
            rows.append((
                "INSERT INTO volume_copies (volume_id, location, status, "
                "burn_date, uuid) SELECT volume_id, 'Home', 'ACTIVE', "
                "'2026-02-02T00:00:00+00:00', 'disc-2' FROM volumes "
                "WHERE uuid = 'uuid-2'", ()))
        _keep_mtime_write(disc / "catalog.db", rows)
    _write_volume_info(disc2, _label(2), "uuid-2")
    _write_volume_info(disc3, _label(3), "uuid-3")
    return disc2, disc3


def _discs_in_service(db: Path, uuid_: str) -> list[str]:
    conn = get_connection(db)
    try:
        return [str(r[0]) for r in conn.execute(
            "SELECT c.location FROM volume_copies c JOIN volumes v "
            "USING (volume_id) WHERE v.uuid = ? AND c.status = 'ACTIVE' "
            "ORDER BY 1", (uuid_,))]
    finally:
        conn.close()


def test_the_stepwise_way_gives_the_one_shot_catalog(tmp_path: Path) -> None:
    """The owner rebuilds from disc 2, records volume 2's disc as the
    rebuild says, then finds disc 3.  The second rebuild into that
    catalog is refused; the way the refusal and the label line give
    (the catalog moved aside, every disc in one command) gives the
    catalog a one-shot rebuild of both discs gives, in any order.  The
    old merge into the first catalog kept volume 1 VERIFIED with its
    lost disc in service and recorded volume 2's one disc twice."""
    disc2, disc3 = _lost_then_newer(tmp_path)
    folder = tmp_path / "home"
    folder.mkdir()
    output = folder / "catalog.db"
    first = rebuild_catalog([disc2], output)
    assert first.needs_verify == [_label(2)]
    # 'lcsas verify <label 2> --disc --location Home', as the rebuild
    # says: a new disc record and VERIFIED.
    conn = sqlite3.connect(output)
    conn.execute(
        "INSERT INTO volume_copies (volume_id, location, status, burn_date, "
        "last_verified_at, uuid) SELECT volume_id, 'Home', 'ACTIVE', "
        "'2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00', "
        "'recorded-by-verify' FROM volumes WHERE uuid = 'uuid-2'")
    conn.execute("UPDATE volumes SET status = 'VERIFIED' "
                 "WHERE uuid = 'uuid-2'")
    conn.commit()
    conn.close()

    with pytest.raises(RebuildRefusedError):
        rebuild_catalog([disc3], output)

    aside = tmp_path / "aside"
    aside.mkdir()
    for side in (output, Path(f"{output}-wal"), Path(f"{output}-shm")):
        if side.exists():
            side.rename(aside / side.name)
    stepwise = rebuild_catalog([disc2, disc3], output)

    one_shot, one_shot_db = merged(tmp_path, disc3, disc2)
    assert _dump_catalog(output) == _dump_catalog(one_shot_db)
    assert stepwise.ok and one_shot.ok
    assert _status(output, "uuid-1") == "DEPRECATED"
    assert _discs_in_service(output, "uuid-1") == []
    assert _status(output, "uuid-2") == "VERIFIED"
    assert _discs_in_service(output, "uuid-2") == ["Home"]


# -- #1182: discs of another archive ------------------------------------


def test_a_disc_of_another_archive_is_refused_in_every_order(
    tmp_path: Path,
) -> None:
    """Archive A's two discs and one of archive B, numbered 41.  B's disc
    is the freshest here: refusing only discs that share nothing with
    the freshest would have refused A's discs and rebuilt B's."""
    a1 = _disc_of(tmp_path, "a1", ["photos"], [(_label(1), "a-1")])
    a2 = _disc_of(tmp_path, "a2", ["photos"],
                  [(_label(1), "a-1"), (_label(2), "a-2")])
    b = _disc_of(tmp_path, "b", ["taxes"], [(_label(41), "b-41")])
    for disc, mtime in ((a1, STALE_MTIME), (a2, STALE_MTIME),
                        (b, FRESH_MTIME)):
        os.utime(disc / "catalog.db", (mtime, mtime))
    _write_volume_info(b, _label(41), "b-41")
    want = (
        "These discs are of 2 different archives: no backup set and no "
        "volume is listed by discs of two of them. "
        f"Archive 1: disc at {a1}, disc at {a2} (backup sets: photos-set). "
        f"Archive 2: disc {_label(41)} ({b}) (backup sets: taxes-set). "
        "A catalog is of one archive, so nothing was rebuilt."
    )
    for n, order in enumerate(itertools.permutations([a1, a2, b])):
        output = tmp_path / f"out-{n}.db"
        with pytest.raises(RebuildRefusedError) as refused:
            rebuild_catalog(list(order), output)
        assert str(refused.value) == want
        assert refused.value.recovery_hint == (
            "Rebuild again with only the discs of the archive this catalog "
            "is for: the backup sets named show which archive each disc "
            "is of. Keep a disc of another archive with that archive."
        )
        assert not output.exists()


def test_a_foreign_disc_with_a_colliding_label_names_the_archive(
    tmp_path: Path,
) -> None:
    """Its labels collide too: the message names the cause, another
    archive, not the label."""
    ours = _disc_of(tmp_path, "ours", ["photos"], [(_label(1), "a-1")])
    theirs = _disc_of(tmp_path, "theirs", ["taxes"], [(_label(1), "b-1")])
    with pytest.raises(RebuildRefusedError, match="2 different archives"):
        rebuild_catalog([ours, theirs], tmp_path / "out.db")


def test_discs_joined_through_another_disc_are_one_archive(
    tmp_path: Path,
) -> None:
    """The oldest disc lists only a repository later removed and its
    volume; the newest lists only the other repository and later
    volumes.  The middle disc shares the volume with one and the
    repository with the other, so all three are one archive."""
    oldest = _disc_of(tmp_path, "oldest", ["gone"], [(_label(1), "u1")])
    middle = _disc_of(tmp_path, "middle", ["kept"],
                      [(_label(1), "u1"), (_label(2), "u2")])
    newest = _disc_of(tmp_path, "newest", ["kept"], [(_label(3), "u3")])

    result, output = merged(tmp_path, oldest, middle, newest)

    assert result.ok, result.errors
    assert result.volumes_merged == 3
    assert _status(output, "u1") == "VERIFIED"


# -- #1181 review: one drive, duplicates, copies, a partial run ---------


def _newest_session(base: Path) -> tuple[Path, Path]:
    """Two discs of one burn session (the reviewer's exp1/exp2): disc
    'a' is volume 2's, staged first; disc 'b' is volume 3's, staged
    after it, so its catalog lists volume 2 as STAGING too."""
    def disc(name: str, own: int) -> Path:
        d = _disc_of(base, name, ["r1"], [(_label(1), "u1")])
        rows = [(f"INSERT INTO volumes (label, uuid, media_type, "
                 f"capacity_bytes, status, created_at) VALUES ('{_label(n)}', "
                 f"'u{n}', 'BD25', 25000000000, 'STAGING', "
                 f"'2026-0{n}-01 00:00:00')", ()) for n in range(2, own + 1)]
        _keep_mtime_write(d / "catalog.db", rows)
        _write_volume_info(d, _label(own), f"u{own}")
        return d
    return disc("a", 2), disc("b", 3)


def _said(capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    """What the command said on stdout and on stderr, its lines joined."""
    got = capsys.readouterr()
    return " ".join(got.out.split()), " ".join(got.err.split())


def test_the_one_drive_way_lists_every_disc_to_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """With one drive, the rebuild reads the disc with the highest
    number alone.  Its catalog lists the older disc of its burn session,
    so that volume comes back of unknown burn state, and the command
    prints the verify line for it as for the disc read.  The label line
    names the discs read by label and gives the one-drive steps, never
    the drive's folder as if the old disc were still in it.  A second
    rebuild into that catalog (master's stepwise way, exp2) is refused."""
    from lcsas.cli.main import main

    a, b = _newest_session(tmp_path)
    output = tmp_path / "home" / "catalog.db"
    output.parent.mkdir()

    assert main(["catalog", "rebuild", str(b), "--output", str(output)]) == 0

    out, err = _said(capsys)
    for label in (_label(2), _label(3)):
        assert (f"lcsas --catalog {output} verify {label} --disc "
                f"--location <where it is kept>") in err
    assert (
        f"Labels continue after number 0003 ({_label(3)}), the highest "
        f"number any disc read here knows (discs read: {_label(3)}). If you "
        f"hold a disc with a higher number, at any location, rebuild again "
        f"from it before staging: move catalog.db, catalog.db-wal and catalog.db-shm "
        f"(those that are there) out of {output.parent}, then "
        f"{ONE_DRIVE.format(output=output)}"
    ) in out
    with pytest.raises(RebuildRefusedError):
        rebuild_catalog([a], output)


def test_one_folder_named_twice_is_refused(tmp_path: Path) -> None:
    """exp1 [b, b]: with one drive, the drive's folder named twice read
    one disc, and the other disc's volume came back of unknown burn
    state."""
    _a, b = _newest_session(tmp_path)
    output = tmp_path / "out.db"
    with pytest.raises(RebuildRefusedError) as refused:
        rebuild_catalog([b, b], output)
    assert str(refused.value) == (
        f"One disc is named more than once: {b} is named 2 times (a "
        f"drive's folder named twice reads only the disc that is in the "
        f"drive when the rebuild runs, so with one drive the other discs "
        f"are not read). Nothing was rebuilt."
    )
    assert refused.value.recovery_hint == (
        f"Name each disc once. With one drive, "
        f"{ONE_DRIVE.format(output=output)}"
    )
    assert not output.exists()


def test_one_disc_in_two_folders_is_refused(tmp_path: Path) -> None:
    import shutil

    a, _b = _newest_session(tmp_path)
    copy = tmp_path / "copy-of-a"
    shutil.copytree(a, copy)
    with pytest.raises(RebuildRefusedError) as refused:
        rebuild_catalog([a, copy], tmp_path / "out.db")
    assert str(refused.value) == (
        f"One disc is named more than once: disc {_label(2)} is in {a} and "
        f"{copy} (copies of one disc carry one catalog: name one of them). "
        f"Nothing was rebuilt."
    )


def test_a_copy_of_a_disc_needs_its_volume_info(tmp_path: Path) -> None:
    """exp5: a copy of the older disc's catalog.db alone does not show
    which disc it is, so its volume stays of unknown burn state; with
    volume_info.json beside it, the copy reads as the disc."""
    import shutil

    a, b = _newest_session(tmp_path)
    bare = tmp_path / "bare-a"
    bare.mkdir()
    shutil.copy(a / "catalog.db", bare / "catalog.db")
    whole = tmp_path / "whole-a"
    whole.mkdir()
    for name in ("catalog.db", "volume_info.json"):
        shutil.copy(a / name, whole / name)

    bare_result = rebuild_catalog([bare, b], tmp_path / "bare.db")
    whole_result = rebuild_catalog([whole, b], tmp_path / "whole.db")

    assert bare_result.needs_verify == [_label(3)]
    assert bare_result.burn_unknown == [_label(2)]
    assert whole_result.needs_verify == [_label(2), _label(3)]
    assert whole_result.burn_unknown == []


def test_a_catalog_started_again_is_named_as_that(tmp_path: Path) -> None:
    """exp5: 'lcsas init' after the catalog was lost, the backup set
    added again (a new id), a disc burned (label numbers start again).
    Two archives with a backup set of one name look the same, so the
    message names both cases."""
    old = _disc_of(tmp_path, "old", ["r1"], [(_label(1), "u1")])
    again = _disc_of(tmp_path, "again", ["r1-new"], [(_label(1), "n1")])
    for disc in (old, again):
        _keep_mtime_write(disc / "catalog.db", [
            ("UPDATE repositories SET name = 'photos'", ())])
    _write_volume_info(again, _label(1), "n1")
    with pytest.raises(RebuildRefusedError) as refused:
        rebuild_catalog([old, again], tmp_path / "out.db")
    assert str(refused.value) == (
        "These discs are of 2 catalogs whose backup sets have the same "
        f"names (photos) but not the same ids, and the label(s) {_label(1)} "
        "name a different volume in each: either one archive whose catalog "
        "was started again (with 'lcsas init' after the catalog was lost), "
        "or archives that each have a backup set of that name. "
        f"Catalog 1: disc {_label(1)} ({again}) (backup sets: photos). "
        f"Catalog 2: disc at {old} (backup sets: photos). One catalog "
        "cannot hold them all, so nothing was rebuilt."
    )
    assert refused.value.recovery_hint == (
        "Rebuild from the discs of one of those catalogs only, and keep "
        "every disc of each: each restores on its own. The discs burned "
        "since the catalog was started again carry the newer one. LCSAS "
        "cannot join the two; the README ('The master catalog is lost') "
        "says why a catalog is never started again with 'lcsas init' once "
        "an archive has discs. If they are of different archives "
        "instead, rebuild with only the discs of the archive this catalog "
        "is for."
    )


def test_a_partial_rebuild_says_to_move_its_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """exp1: one good disc and one damaged: the good one is merged, the
    command exits 1 and says the output must be moved before a re-run,
    which it then refuses."""
    from lcsas.cli.main import main

    _a, b = _newest_session(tmp_path)
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "catalog.db").write_bytes(b"garbage" * 100)
    output = tmp_path / "home" / "catalog.db"
    output.parent.mkdir()

    assert main(["catalog", "rebuild", str(b), str(bad),
                 "--output", str(output)]) == 1

    assert (
        f"The catalog at {output} holds only what the other discs gave. To "
        f"rebuild with a disc named above, move catalog.db, catalog.db-wal "
        f"and catalog.db-shm (those that are there) out of {output.parent} "
        f"(a partial rebuild: you may delete them instead), then run the "
        f"rebuild again with every disc."
    ) in _said(capsys)[1]
    with pytest.raises(RebuildRefusedError):
        rebuild_catalog([b], output)
