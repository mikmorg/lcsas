r"""restore.bat and a data disc of a location that is behind, under wine (#1317).

The counterpart of ``test_restore_sh_left_off_1317.py``, which says what
a disc leaves out of its list of backups and why (the discs kept at its
location did not hold the newer backups in full when it was made).  Here
restore.bat runs under wine against a real backup set with two backups
(``test_restore_bat_journey_wine.py``'s fixtures, and one more snapshot
of the same files, older):

- the disc that leaves out a newer backup is named when its copy is
  taken, with what to do, and again in the closing lines; under the list
  of --list-snapshots; not for a backup named with --snapshot;
- the tools folder's copy carries the note: a run again with no data
  disc, and a restore that carries on, say it too;
- the run again the note asks for works: the other location's disc,
  lower-numbered, replaces the copy, and the newest backup is restored;
- S at the question for the newest data disc uses the META disc's
  copies in a run again too, or says that the META disc is out; so do
  five empty answers there;
- when the question for another data disc switches discs, the copy of
  ANOTHER set read from the disc given up is read again from the new
  disc, when that disc lists every backup of the copy and one more.

Wine's cmd is not real cmd (see test_restore_bat_wine_smoke.py); the
real-Windows runs are the windows-e2e job in CI.  Wine runs the copy to
the tools folder but not the relaunch line, so a run from the tools
folder is started as that line starts it (LCSAS_RELOCATED).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest

from tests.recovery_hardening.test_restore_bat_journey_wine import (  # noqa: F401
    LABEL_A,
    LABEL_B,
    RECOVERY,
    RESTORE_BAT,
    WIN_BIN,
    _Archive,
    _assert_clean,
    _assert_restored,
    _build_set,
    _catalog,
    _docs,
    _files,
    _make_read_only,
    _make_writable,
    _map_drive,
    _photos,
    _Run,
    _Set,
    _tools_folder,
    _Wine,
    _write_disc,
    _write_meta,
    fresh,
    wine,
)

_WINE_OK = shutil.which("wine") is not None
_BINS_OK = all((WIN_BIN / p).is_file()
               for p in ("lcsas-ecc.exe", "lcsas-shares.exe", "lcsas-restore.exe"))

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (_WINE_OK and RESTORE_BAT.is_file() and _BINS_OK),
        reason=(
            f"restore.bat left-off wine test requires wine "
            f"(present={_WINE_OK}), {RESTORE_BAT} and the Windows programs "
            f"in {WIN_BIN}"
        ),
    ),
]

NEWEST = "2026-01-15 10:30"
STEPS = (
    " To restore the newest backup: quit (Q then ENTER at the next question),\r\n"
    " take this disc out and run the restore again from the META disc.  When\r\n"
    " it asks for the newest data disc, put in the highest-numbered disc kept\r\n"
    " at the other location.  With no such disc, go on with this one.\r\n")
CLOSING_STEPS = (
    " To restore the newest backup, run the restore again from the META\r\n"
    " disc, into a new, empty folder: when it asks for the newest data\r\n"
    " disc, put in the highest-numbered disc kept at the other location.\r\n")
LIST_STEPS = (
    " To list them, put in the highest-numbered disc kept at the other\r\n"
    " location and list the snapshots again.\r\n")
NEXT_STEP = (
    " Run the restore again with another data disc in: the highest-numbered\r\n"
    " one kept at another location or, failing that, a lower-numbered one.\r\n"
    " With no other data disc: run it again from the META disc with no data\r\n"
    " disc in, and type S then ENTER when it asks for the newest data disc.\r\n"
    " The restore then uses the copies on the META disc.\r\n")
ASK = "ENTER or Q: "


def _note(label: str, s: _Set) -> str:
    return (f" The data disc labelled {label} leaves out\r\n"
            f" 1 newer backup of '{s.name_cmd}', of {NEWEST}.\r\n"
            " The discs kept at another location, or a later disc, may hold it.\r\n")


def _retaken(first: str, now: str, s: _Set) -> str:
    return (f" The list of backups of '{s.name_cmd}' read from the disc labelled\r\n"
            f" {first} left out newer backups.  The disc labelled\r\n"
            f" {now} lists more, and its list is used.\r\n")


def _prefix(request: pytest.FixtureRequest) -> _Wine:
    """The module's wine prefix, with every drive letter empty (the
    journey module's ``fresh``; asked for by name, as test_journeys.py
    does, so that no argument has a fixture's name)."""
    got: _Wine = request.getfixturevalue("fresh")
    return got


def _add_older_backup(s: _Set) -> str:
    """One more backup of the set, older than the one ``_build_set``
    made: a second snapshot of the same files, written under the set's
    own key.  Returns its file name; the set's folder then lists two."""
    from lcsas.restore.restic_fallback import _decrypt_authenticated, try_keys

    sys.path.insert(0, str(RECOVERY / "tests"))
    import test_e2e  # sibling fixture builder

    key = try_keys(s.repo / "keys", s.password.encode())
    (newest,) = (s.repo / "snapshots").iterdir()
    doc = json.loads(_decrypt_authenticated(
        key.encrypt, key.mac_k, key.mac_r, newest.read_bytes()))
    doc["time"] = "2025-06-01T08:00:00.000000000Z"
    older = test_e2e.aead_encrypt(key.encrypt, key.mac_k, key.mac_r,
                                  json.dumps(doc).encode())
    name = hashlib.sha256(older).hexdigest()
    (s.repo / "snapshots" / name).write_bytes(older)
    return name


def _listed(set_dir: Path) -> list[str]:
    return sorted(p.name for p in (set_dir / "snapshots").iterdir())


def _tools(prefix: _Wine, archive: _Archive, name: str) -> Path:
    """``_tools_folder`` for a META disc that is read-only already.  The
    copy to the tools folder keeps the modes of what it copies, and a
    tools folder that cannot be written to is no tools folder: the
    merge of a data disc's copy fails in it ("could not read ... on
    that disc").  So the META disc is made read-only after the copy, as
    the journey module's tests do."""
    _make_writable(archive.meta)
    try:
        return _tools_folder(prefix, archive, name)
    finally:
        _make_read_only(archive.meta)


class _TwoLocations:
    """The documents set, two backups, on the discs of two locations.

    LABEL_B, the highest-numbered disc, is of the location that is
    behind: it lists the older backup only, and its marker says that it
    leaves out one newer backup.  LABEL_A, of the other location, lists
    both.  Each holds every pack (a location's discs are a whole copy).
    The META disc was made after the first backup: it lists the older
    one.  ``packs_on``: the disc the catalog says holds the packs, the
    one the test restores from."""

    def __init__(self, tmp_path: Path, packs_on: str = LABEL_A) -> None:
        from lcsas.staging.repo_marker import RepoMarker, write_repo_marker

        self.docs = docs = _docs()
        _build_set(tmp_path, docs)
        (self.newer,) = _listed(docs.repo)
        self.older = _add_older_backup(docs)
        self.meta = tmp_path / "meta"
        _write_meta(self.meta, [docs])
        (self.meta / "metadata" / docs.repo_id / "snapshots" / self.newer).unlink()
        catalog = (_catalog(tmp_path / "cat.db", [docs], None)
                   if packs_on == LABEL_A
                   else _catalog(tmp_path / "cat.db", [], [docs]))
        self.other = tmp_path / "disc_a"
        self.behind = tmp_path / "disc_b"
        _write_disc(self.other, LABEL_A, [docs], [docs], catalog)
        _write_disc(self.behind, LABEL_B, [docs], [docs], catalog)
        behind_set = self.behind / "metadata" / docs.repo_id
        (behind_set / "snapshots" / self.newer).unlink()
        write_repo_marker(behind_set, RepoMarker(
            repo_id=docs.repo_id, name=docs.name,
            left_off=1, left_off_newest=NEWEST))
        assert _listed(behind_set) == [self.older]
        assert _listed(self.other / "metadata" / docs.repo_id) == sorted(
            [self.older, self.newer])
        self.empty = tmp_path / "no-disc"
        self.empty.mkdir()
        _make_read_only(self.meta)

    def env(self, **extra: str) -> dict[str, str]:
        return {"LCSAS_BACKUP_SET": self.docs.repo_id,
                "LCSAS_PASSWORD": self.docs.password, **extra}

    def tools(self, prefix: _Wine, name: str) -> Path:
        """The tools folder as the copy from the META disc lays it out."""
        return _tools(prefix, _Archive(
            self.meta, {LABEL_A: self.other, LABEL_B: self.behind},
            [self.docs]), name)

    def done(self) -> None:
        _make_writable(self.meta)


def test_the_disc_is_named_when_it_is_taken_and_in_the_closing_lines(
        request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """From the META disc with the highest-numbered data disc in: what
    it leaves out is said before the folder and the password, with the
    steps, and again under "Restore complete", with the step for a run
    again.  The restore of the backup it does list goes on."""
    prefix = _prefix(request)
    discs = _TwoLocations(tmp_path, packs_on=LABEL_B)
    docs = discs.docs
    try:
        _map_drive(prefix.prefix, "g", discs.meta)
        _map_drive(prefix.prefix, "d", discs.behind)
        run = _Run(prefix, "G:\\restore.bat", discs.env(
            LCSAS_NO_RELOCATE="1", LCSAS_TOOLS_DIR="C:\\lcsas tools 1317a",
            LCSAS_NEWEST_DISC_PROMPT="0"))
        try:
            seen = run.answer("Restore to which folder?", "C:\\docs-1317a")
            run.expect("Restore complete")
        finally:
            rc = run.finish()
        out = run.text
        print(out)  # the screen, for a reviewer (pytest -s)
        _assert_clean(out)
        assert rc == 0, f"rc={rc}\n{out}"
        note = _note(LABEL_B, docs)
        assert note + STEPS + "\r\n" in seen, seen
        closing = out[out.index("Restore complete"):]
        assert note + CLOSING_STEPS + "=" * 60 in closing, closing
        assert out.count(note) == 2, out
        assert out.count(STEPS) == 1, out
        _assert_restored(prefix.drive_c / "docs-1317a", docs, out)
    finally:
        discs.done()


def test_nothing_is_said_for_a_disc_that_leaves_nothing_out(
        request: pytest.FixtureRequest, tmp_path: Path) -> None:
    prefix = _prefix(request)
    discs = _TwoLocations(tmp_path)
    try:
        _map_drive(prefix.prefix, "g", discs.meta)
        _map_drive(prefix.prefix, "d", discs.other)
        run = _Run(prefix, "G:\\restore.bat", discs.env(
            LCSAS_NO_RELOCATE="1", LCSAS_TOOLS_DIR="C:\\lcsas tools 1317b",
            LCSAS_NEWEST_DISC_PROMPT="0"))
        try:
            run.answer("Restore to which folder?", "q")
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        _assert_clean(out)
        assert rc == 65, f"rc={rc}\n{out}"
        assert "leaves out" not in out, out
        assert "To restore the newest backup" not in out, out
    finally:
        discs.done()


def test_the_list_says_it_and_a_named_snapshot_does_not(
        request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """--list-snapshots lists this disc's backups: what the list leaves
    out is said under it, with how to list the rest.  A backup named
    with --snapshot is the reader's choice: nothing is said."""
    prefix = _prefix(request)
    discs = _TwoLocations(tmp_path, packs_on=LABEL_B)
    docs = discs.docs
    try:
        _map_drive(prefix.prefix, "g", discs.meta)
        _map_drive(prefix.prefix, "d", discs.behind)
        env = discs.env(LCSAS_NO_RELOCATE="1", LCSAS_NEWEST_DISC_PROMPT="0",
                        LCSAS_TOOLS_DIR="C:\\lcsas tools 1317c")
        run = _Run(prefix, ["G:\\restore.bat", "--list-snapshots"], env)
        try:
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        print(out)
        _assert_clean(out)
        assert rc == 0, f"rc={rc}\n{out}"
        listed = out[out.index(f"The snapshots of {docs.name_cmd}"):]
        assert discs.older[:8] in listed, listed
        assert discs.newer[:8] not in listed, listed
        assert "\r\n" + _note(LABEL_B, docs) + LIST_STEPS in listed, listed
        assert out.count("leaves out") == 1, out
        assert "To restore the newest backup" not in out, out

        run = _Run(prefix, ["G:\\restore.bat", "--snapshot", discs.older[:8]], env)
        try:
            run.answer("Restore to which folder?", "q")
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        _assert_clean(out)
        assert rc == 65, f"rc={rc}\n{out}"
        assert "leaves out" not in out, out
    finally:
        discs.done()


def test_the_run_again_with_the_other_locations_disc_restores_the_newest(
        request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """The journey of an heir who holds both locations' discs, by the
    screen alone, from the tools folder (one drive, D:).

    1. The highest-numbered disc goes in at the first question.  It is
       named: it leaves out one newer backup.  The steps say to quit at
       the next question: Q at the folder question, nothing restored.
       The tools folder keeps the copy read from that disc.
    2. A run again with no disc in the drive, S at the question: the
       META disc is out, so the copy read from the disc is used, and it
       still says what it leaves out (the tools folder's copy carries
       the marker).  Q again.
    3. The run again the steps ask for: the other location's disc, a
       LOWER number, goes in.  It lists every backup the copy lists and
       one more, so the copy is read again from it, which is said; no
       note; the newest backup is restored."""
    prefix = _prefix(request)
    discs = _TwoLocations(tmp_path, packs_on=LABEL_A)
    docs = discs.docs
    try:
        tools = discs.tools(prefix, "lcsas-1317j")
        copy = tools / "metadata" / docs.repo_id
        tag = tools / "metadata" / f"{docs.repo_id}.from.txt"
        script = "C:\\lcsas-1317j\\recovery\\scripts\\restore.bat"
        env = discs.env(LCSAS_RELOCATED="D:\\", LCSAS_ANOTHER_SET="0")
        note = _note(LABEL_B, docs)

        # --- 1. the highest-numbered disc --------------------------------
        _map_drive(prefix.prefix, "d", discs.meta)
        run = _Run(prefix, script, env)
        try:
            run.expect("Newest data disc: ")
            _map_drive(prefix.prefix, "d", discs.behind)
            run.send("")
            seen = run.answer("Restore to which folder?", "q")
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        print(out)
        _assert_clean(out)
        assert rc == 65, f"rc={rc}\n{out}"
        assert f"newest data disc: {LABEL_B} in drive D:" in seen, seen
        assert note + STEPS + "\r\n" in seen, seen
        assert "Stopped; nothing was restored." in out, out
        assert tag.read_text().strip() == LABEL_B
        assert _listed(copy) == [discs.older]
        assert "left_off=1" in (copy / "LCSAS_BACKUP_SET.txt").read_text()

        # --- 2. no disc in, S: the copy still says it --------------------
        _map_drive(prefix.prefix, "d", discs.empty)
        run = _Run(prefix, script, env)
        try:
            run.answer("Newest data disc: ", "s")
            seen = run.answer("Restore to which folder?", "q")
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        _assert_clean(out)
        assert rc == 65, f"rc={rc}\n{out}"
        assert (" Using the copies on the META disc.\r\n"
                " The META disc is not in the drive, so the copies read from the\r\n"
                f" data disc labelled {LABEL_B} are used.\r\n") in seen, seen
        assert note + STEPS in seen, seen
        assert tag.read_text().strip() == LABEL_B
        assert _listed(copy) == [discs.older]

        # --- 3. the other location's disc --------------------------------
        _map_drive(prefix.prefix, "d", discs.meta)
        run = _Run(prefix, script, env)
        try:
            run.expect("Newest data disc: ")
            _map_drive(prefix.prefix, "d", discs.other)
            run.send("")
            seen = run.answer("Restore to which folder?", "C:\\docs-1317j")
            run.expect("Restore complete")
        finally:
            rc = run.finish()
        out = run.text
        print(out)
        _assert_clean(out)
        assert rc == 0, f"rc={rc}\n{out}"
        assert "\r\n" + _retaken(LABEL_B, LABEL_A, docs) in seen, seen
        assert "keeping the backup sets read from" not in out, out
        assert "leaves out" not in out, out
        assert "OLDER" not in out, out
        assert tag.read_text().strip() == LABEL_A
        assert _listed(copy) == sorted([discs.older, discs.newer])
        assert "left_off" not in (copy / "LCSAS_BACKUP_SET.txt").read_text()
        _assert_restored(prefix.drive_c / "docs-1317j", docs, out)
    finally:
        discs.done()


@pytest.mark.parametrize("case", ["no-more", "as-far-behind"])
def test_a_lower_disc_that_is_not_ahead_changes_nothing(
        request: pytest.FixtureRequest, tmp_path: Path, case: str) -> None:
    """A lower-numbered disc that lists no more than the copy does (the
    same location's earlier disc) leaves the copy as it was read from
    the higher one, as before rc17.  So does one that lists more but
    says itself that it leaves out as many backups as the copy's disc
    did: it is not the disc the reader was sent for (review V4)."""
    from lcsas.staging.repo_marker import RepoMarker, write_repo_marker

    prefix = _prefix(request)
    discs = _TwoLocations(tmp_path)
    docs = discs.docs
    try:
        other_set = discs.other / "metadata" / docs.repo_id
        if case == "no-more":
            # The other disc lists what the behind disc lists, no more.
            (other_set / "snapshots" / discs.newer).unlink()
        else:
            write_repo_marker(other_set, RepoMarker(
                repo_id=docs.repo_id, name=docs.name,
                left_off=1, left_off_newest=NEWEST))
        tools = discs.tools(prefix, f"lcsas-1317k-{case}")
        copy = tools / "metadata" / docs.repo_id
        shutil.rmtree(copy)
        shutil.copytree(discs.behind / "metadata" / docs.repo_id, copy)
        tag = tools / "metadata" / f"{docs.repo_id}.from.txt"
        tag.write_bytes(f"{LABEL_B}\r\n".encode())
        (tools / "merged-from.txt").write_bytes(f"{LABEL_B}\r\n".encode())
        _map_drive(prefix.prefix, "d", discs.meta)
        run = _Run(prefix,
                   f"C:\\lcsas-1317k-{case}\\recovery\\scripts\\restore.bat",
                   discs.env(LCSAS_RELOCATED="D:\\"))
        try:
            run.expect("Newest data disc: ")
            _map_drive(prefix.prefix, "d", discs.other)
            run.send("")
            seen = run.answer("Restore to which folder?", "q")
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        _assert_clean(out)
        assert rc == 65, f"rc={rc}\n{out}"
        assert (f"[lcsas-restore] keeping the backup sets read from {LABEL_B}, "
                "a newer disc") in seen, seen
        assert "lists more, and its list is used" not in out, out
        assert _note(LABEL_B, docs) + STEPS in seen, seen
        assert tag.read_text().strip() == LABEL_B
    finally:
        discs.done()


def test_a_restore_that_carries_on_says_it_without_the_first_steps(
        request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """"Resume LCSAS restore.bat" carries on with the tools folder's
    copy, read from the disc that leaves out a backup.  It says so (not
    the steps to quit and start again: it carries on with the same
    backup), and the closing lines say what to do next."""
    prefix = _prefix(request)
    discs = _TwoLocations(tmp_path, packs_on=LABEL_B)
    docs = discs.docs
    try:
        tools = discs.tools(prefix, "lcsas-1317r")
        copy = tools / "metadata" / docs.repo_id
        shutil.rmtree(copy)
        shutil.copytree(discs.behind / "metadata" / docs.repo_id, copy)
        (tools / "metadata" / f"{docs.repo_id}.from.txt").write_bytes(
            f"{LABEL_B}\r\n".encode())
        (tools / "merged-from.txt").write_bytes(f"{LABEL_B}\r\n".encode())
        # What restore.bat's :save_resume writes when a restore stops.
        (tools / "resume.cfg").write_bytes(
            (f"# What carries on.  No password.\r\nbackup_set={docs.repo_id}\r\n"
             "restore_folder=C:\\docs-1317r\r\nmeta=D:\\\r\n"
             "letters= D\r\nsnapshot=latest\r\nolder=\r\n").encode())
        stopped = prefix.drive_c / "docs-1317r"
        shutil.rmtree(stopped, ignore_errors=True)
        stopped.mkdir()
        (stopped / ".lcsas-restore-marker").write_bytes(
            f"{docs.repo_id}\r\n".encode())
        # (A missing pack cache trips wine, not cmd: see
        # test_a_resumed_second_set_then_another_set_keeps_the_first_folder.)
        (tools / "pack-cache" / "ab").mkdir(parents=True)
        (tools / "pack-cache" / "ab" / "abcd.pack").write_bytes(b"cached")
        _map_drive(prefix.prefix, "d", discs.behind)
        run = _Run(prefix, ["C:\\lcsas-1317r\\recovery\\scripts\\restore.bat",
                            "--resume"],
                   {"TOOLS": "C:\\lcsas-1317r", "LCSAS_ANOTHER_SET": "0"})
        try:
            seen = run.answer("Password: ", docs.password)
            run.expect("Restore complete")
        finally:
            rc = run.finish()
        out = run.text
        print(out)
        _assert_clean(out)
        assert rc == 0, f"rc={rc}\n{out}"
        note = _note(LABEL_B, docs)
        assert note + "\r\n" in seen, seen
        assert STEPS not in out, out
        closing = out[out.index("Restore complete"):]
        assert note + CLOSING_STEPS in closing, closing
        _assert_restored(stopped, docs, out)
    finally:
        discs.done()


class _NoneListed:
    """The documents set and the photos set on two discs.  LABEL_B, the
    highest-numbered, is of the location that is behind: it lists no
    backup of the documents set.  LABEL_A, of the other location, lists
    one.  Each lists the photos set's backup, and LABEL_A's copy of that
    set holds one more index file, so the two copies can be told apart.
    The META disc lists a backup of each."""

    def __init__(self, tmp_path: Path) -> None:
        self.docs, self.photos = _docs(), _photos()
        for s in (self.docs, self.photos):
            _build_set(tmp_path, s)
        sets = [self.docs, self.photos]
        self.meta = tmp_path / "meta"
        _write_meta(self.meta, sets)
        catalog = _catalog(tmp_path / "cat.db", sets, None)
        self.other = tmp_path / "disc_a"
        self.behind = tmp_path / "disc_b"
        _write_disc(self.other, LABEL_A, sets, sets, catalog)
        _write_disc(self.behind, LABEL_B, sets, [], catalog)
        for f in (self.behind / "metadata" / self.docs.repo_id / "snapshots").iterdir():
            f.unlink()
        index = self.other / "metadata" / self.photos.repo_id / "index"
        shutil.copy2(next(index.iterdir()), index / ("0" * 64))
        self.empty = tmp_path / "no-disc"
        self.empty.mkdir()
        _make_read_only(self.meta)

    def env(self, **extra: str) -> dict[str, str]:
        return {"LCSAS_RELOCATED": "D:\\",
                "LCSAS_BACKUP_SET": self.docs.repo_id,
                "LCSAS_PASSWORD": self.docs.password, **extra}

    def tools(self, prefix: _Wine, name: str) -> Path:
        return _tools(prefix, _Archive(
            self.meta, {LABEL_A: self.other, LABEL_B: self.behind},
            [self.docs, self.photos]), name)

    def done(self) -> None:
        _make_writable(self.meta)


@pytest.mark.parametrize("case", ["more", "as-many", "fewer"])
def test_the_switch_of_discs_reads_the_other_sets_again(
        request: pytest.FixtureRequest, tmp_path: Path, case: str) -> None:
    """The highest-numbered disc lists no backup of the documents set;
    the other location's disc, put in at the question, does.  Up to rc17
    the photos set's copy stayed as read from the first disc, and
    "Restore another backup set" restored that disc's list of it with
    nothing said.  It is read again from the disc now used when that
    disc lists every backup the copy lists and one more ("more").  Not
    when it lists the same backups ("as-many": nothing to gain) or
    fewer ("fewer"): the copy stays, as the older-disc question would
    leave it (review V4)."""
    prefix = _prefix(request)
    discs = _NoneListed(tmp_path)
    docs, photos = discs.docs, discs.photos
    try:
        first = discs.behind / "metadata" / photos.repo_id / "snapshots"
        other = discs.other / "metadata" / photos.repo_id / "snapshots"
        if case != "as-many":
            (newer,) = _listed(photos.repo)
            older = _add_older_backup(photos)
            shutil.copy2(photos.repo / "snapshots" / older, other / older)
        if case == "fewer":
            # The first disc lists two backups of the photos set; the
            # other location's disc only the older of them.
            shutil.copy2(photos.repo / "snapshots" / older, first / older)
            (other / newer).unlink()
        tools = discs.tools(prefix, f"lcsas-1317s-{case}")
        _map_drive(prefix.prefix, "d", discs.meta)
        run = _Run(prefix,
                   f"C:\\lcsas-1317s-{case}\\recovery\\scripts\\restore.bat",
                   discs.env())
        try:
            run.expect("Newest data disc: ")
            _map_drive(prefix.prefix, "d", discs.behind)
            run.send("")
            asked = run.expect(ASK)
            _map_drive(prefix.prefix, "d", discs.other)
            run.send("")
            took = run.answer("Restore to which folder?", "q")
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        print(out)
        _assert_clean(out)
        assert rc == 65, f"rc={rc}\n{out}"
        # A disc that lists no backup has no older backup to offer.
        assert "restore the OLDER backup" not in out, out
        assert (f" The data disc labelled {LABEL_B} lists no backup of "
                f"'{docs.name_cmd}'.\r\n") in asked, asked
        assert f" Found the data disc labelled {LABEL_A} in drive D:\r\n" in took, took
        meta = tools / "metadata"
        assert (meta / f"{docs.repo_id}.from.txt").read_text().strip() == LABEL_A
        tag = (meta / f"{photos.repo_id}.from.txt").read_text().strip()
        index = [p.name for p in (meta / photos.repo_id / "index").iterdir()]
        reading = f"[lcsas-restore] reading the other backup sets on {LABEL_A}:\r\n"
        if case == "more":
            assert reading in took, took
            assert tag == LABEL_A
            assert "0" * 64 in index, index
            assert len(_listed(meta / photos.repo_id)) == 2
        else:
            assert reading not in out, out
            assert tag == LABEL_B
            assert "0" * 64 not in index, index
            assert len(_listed(meta / photos.repo_id)) == (
                2 if case == "fewer" else 1)
        assert not (tools / "metadata-new").exists()
    finally:
        discs.done()


@pytest.mark.parametrize("meta_in, how", [
    (True, "s"), (False, "s"), (True, "enter")])
def test_s_uses_the_meta_discs_copies_in_a_run_again(
        request: pytest.FixtureRequest, tmp_path: Path, meta_in: bool,
        how: str) -> None:
    """The only data disc lists no backup of the set: the run ends with
    nothing restored and says the next step, a run again from the META
    disc with S at the question for the newest data disc.  That run
    uses the META disc's copy, which lists a backup: up to rc17 it kept
    the copy read from the data disc, and asked about that disc again.
    With the META disc out of the drive nothing can be read from it:
    the copy stays, and that is said.  Five empty answers there ("Going
    on with the copies on the META disc.") do what S does ("enter")."""
    prefix = _prefix(request)
    discs = _NoneListed(tmp_path)
    docs = discs.docs
    name = f"lcsas-1317m-{int(meta_in)}-{how}"
    try:
        tools = discs.tools(prefix, name)
        copy = tools / "metadata" / docs.repo_id
        tag = tools / "metadata" / f"{docs.repo_id}.from.txt"
        script = f"C:\\{name}\\recovery\\scripts\\restore.bat"

        # --- the run that ends with nothing restored ----------------------
        _map_drive(prefix.prefix, "d", discs.meta)
        run = _Run(prefix, script, discs.env())
        try:
            run.expect("Newest data disc: ")
            _map_drive(prefix.prefix, "d", discs.behind)
            run.send("")
            for _ in range(3):
                run.answer(ASK, "")
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        print(out)
        _assert_clean(out)
        assert rc == 1, f"rc={rc}\n{out}"
        assert (" No other data disc after three tries: nothing was restored.\r\n"
                + NEXT_STEP) in out, out
        assert tag.read_text().strip() == LABEL_B
        assert _listed(copy) == []

        # --- the run again, S ---------------------------------------------
        _map_drive(prefix.prefix, "d", discs.meta if meta_in else discs.empty)
        run = _Run(prefix, script, discs.env())
        try:
            if how == "s":
                run.answer("Newest data disc: ", "s")
            else:
                for _ in range(5):
                    run.answer("Newest data disc: ", "")
            # With the META disc's copy the folder is asked next; with
            # the data disc's, which lists none, another disc is.
            seen = run.answer("Restore to which folder?" if meta_in else ASK, "q")
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        print(out)
        _assert_clean(out)
        assert rc == 65, f"rc={rc}\n{out}"
        # Five empty answers are not the reader's choice, as S is: what
        # those copies may lack is said too.
        said = (" Using the copies on the META disc.\r\n" if how == "s"
                else " Going on with the copies on the META disc.\r\n"
                     " Those copies may lack the latest backups.\r\n"
                     " The META disc's copy may name a backup that is on "
                     "no disc.\r\n")
        assert said in seen, seen
        if meta_in:
            assert "lists no backup" not in out, out
            assert "The META disc is not in the drive" not in out, out
            assert not tag.exists()
            assert not (tools / "merged-from.txt").exists()
            assert _listed(copy) == _listed(discs.meta / "metadata" / docs.repo_id)
            assert _listed(copy), "the META disc's copy lists a backup"
        else:
            assert (" The META disc is not in the drive, so the copies read from the\r\n"
                    f" data disc labelled {LABEL_B} are used.\r\n") in seen, seen
            assert tag.read_text().strip() == LABEL_B
            assert _listed(copy) == []
        assert not (tools / "metadata-new").exists()
    finally:
        discs.done()
