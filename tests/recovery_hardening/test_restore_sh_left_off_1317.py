"""restore.sh and a location whose discs are behind (#1317).

A data disc lists only the backups that the discs kept at its own
location hold in full (#1292), and label numbers run across the
locations.  So the highest-numbered disc can be of a location that is
behind: it lists an older backup than the other location's newest disc,
and up to rc16 the restore said nothing ("Restoring the backup of DATE,
the newest on this disc.", then "Restore complete").

Since rc17 such a disc says in the set's marker how many newer backups
its list leaves out (``left_off=``, ``left_off_newest=``).  Here:

- the note is said when the set's copy is taken, with the steps, and
  again in the closing lines; under the list of ``--list-snapshots``;
  not for ``--snapshot ID``;
- the tools folder's copy read from such a disc carries the note, and
  so does a resumed run (without the steps);
- the run again that the steps ask for uses the other location's disc,
  though its number is lower: following the screen alone reaches the
  newest backup; a restore carried on (resume.sh) never changes lists;
- S at the newest data disc question uses the copies on the META disc
  in a run again too (item 4);
- when the question for another data disc switches discs, the other
  sets' copies read from the disc given up go too (item 5);
- a restore program started after another one reads the set's lists
  from the tools folder's copy, not from whichever disc is in the one
  mount folder by then (item 7).

Each test runs under every POSIX shell found here (sh, dash, busybox sh,
bash --posix): restore.sh must run on all of them.  Stub tier 1 and the
real script, as ``test_restore_sh_journey.py`` (its fixtures are used).
"""

from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from .test_restore_sh_journey import (
    DOCS,
    DOCS_ID,
    GOOD_PW,
    PHOTOS,
    PHOTOS_ID,
    RESTORE_SH,
    STUB,
    TINY,
    _data_disc,
    _env,
    _log,
    _marker,
    _meta,
    _put_in,
    _runs,
    _Session,
    _set,
    _single_drive,
    _traced,
)

BEHIND = TINY + "0007"   # the highest-numbered disc: its location is behind
AHEAD = TINY + "0005"    # the other location's highest-numbered disc
SAME = TINY + "0003"     # a lower-numbered disc of the location behind
DATE = "2026-12-20 14:02"

#: The POSIX shells found here.  A shell that is not installed adds no
#: test (and so no skip: the CI jobs count skips); ``sh`` always is.
SHELLS = tuple(s for s in ("sh", "dash", "busybox sh", "bash --posix")
               if shutil.which(s.split()[0]) is not None)


@pytest.fixture(params=SHELLS)
def shell(request: pytest.FixtureRequest) -> list[str]:
    argv: list[str] = request.param.split()
    return argv


def _note(label: str, n: int = 3, name: str = DOCS, date: str = DATE,
          indent: str = "") -> str:
    """The three lines, as both scripts say them."""
    if n == 1:
        what, them = f"1 newer backup of '{name}', of {date}.", "it"
    else:
        what, them = f"{n} newer backups of '{name}', the newest of {date}.", "them"
    return (f"{indent}The data disc labelled {label} leaves out\n"
            f"{indent}{what}\n"
            f"{indent}The discs kept at another location, or a later disc, "
            f"may hold {them}.\n")


#: What to do, when the copy is taken.
STEPS = (
    "To restore the newest backup: quit (Q then ENTER at the next question),\n"
    "take this disc out and run the restore again from the META disc.  When\n"
    "it asks for the newest data disc, put in the highest-numbered disc kept\n"
    "at the other location.  With no such disc, go on with this one.\n")
#: ...and in the closing lines, after "Restore complete".
CLOSING_STEPS = (
    " To restore the newest backup, run the restore again from the META\n"
    " disc, into a new, empty folder: when it asks for the newest data\n"
    " disc, put in the highest-numbered disc kept at the other location.\n")
LIST_STEPS = (
    "To list them, put in the highest-numbered disc kept at the other\n"
    "location and list the snapshots again.\n")
NEXT_STEP = (
    "Run the restore again with another data disc in: the highest-numbered\n"
    "one kept at another location or, failing that, a lower-numbered one.\n"
    "With no other data disc: run it again from the META disc with no data\n"
    "disc in, and type S then ENTER when it asks for the newest data disc.\n"
    "The restore then uses the copies on the META disc.\n")


def _left_off(repo: Path, set_id: str, name: str, n: int, date: str = DATE) -> None:
    """The two lines a stage adds to the marker of a set whose list
    leaves out *n* newer backups."""
    (repo / "LCSAS_BACKUP_SET.txt").write_text(
        _marker(set_id, name) + f"left_off={n}\nleft_off_newest={date}\n")


def _disc(where: Path, label: str, tags: tuple[str, ...], *, left_off: int = 0,
          set_id: str = DOCS_ID, name: str = DOCS) -> Path:
    """A labelled data disc under *where* whose copy of the set lists
    one backup for each of *tags* (none: an empty snapshots/)."""
    root = _data_disc(where, label, label)
    for tag in tags or ("none",):
        repo = _set(root, set_id, name, tag=tag)
    if not tags:
        (repo / "snapshots" / "snapshots-none").unlink()
    if left_off:
        _left_off(repo, set_id, name, left_off)
    return root


def _listed(repo: Path) -> set[str]:
    return {p.name for p in (repo / "snapshots").iterdir()}


def _run(shell: list[str], recovery: Path, env: dict[str, str], *,
         stdin: str = "", args: tuple[str, ...] = (),
         target: Path | None = None) -> subprocess.CompletedProcess[str]:
    folder = ("--restore-folder", str(target)) if target is not None else ()
    return subprocess.run(
        [*shell, str(RESTORE_SH), *folder, *args, str(recovery)],
        input=stdin, capture_output=True, text=True, env=env, timeout=60)


class _ShellSession(_Session):
    """``_Session`` under a named shell (``sh`` keeps the trace rewrite)."""

    def __init__(self, shell: list[str], argv: list[str],
                 env: dict[str, str]) -> None:
        if shell == ["sh"]:
            super().__init__(argv, env)
            return
        _interp, env = _traced(env)
        self.proc = subprocess.Popen(
            [*shell, *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=env)
        self._buf = bytearray()
        self._mark = 0
        self._lock = threading.Lock()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()


def _given(tmp_path: Path, **extra: str) -> dict[str, str]:
    """The set and its password given, nobody at the keyboard."""
    return _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID,
                LCSAS_ANOTHER_SET="0", **extra)


# ── item 1: the note ────────────────────────────────────────────────


def test_the_note_is_said_when_the_copy_is_taken_and_at_the_end(
        tmp_path: Path, shell: list[str]) -> None:
    """Before the password check and every tier, with the steps; again
    after "Restore complete", with the step for a finished restore."""
    _meta_root, recovery = _single_drive(tmp_path)
    disc = _disc(tmp_path / "media", BEHIND, ("old",), left_off=3)
    res = _run(shell, recovery, _given(tmp_path), target=tmp_path / "out")
    err = res.stderr
    assert res.returncode == 0, err
    taken = "\n" + _note(BEHIND) + STEPS
    closing = _note(BEHIND, indent=" ") + CLOSING_STEPS
    assert err.count(taken) == 1, err
    assert err.count(closing) == 1, err
    assert err.count("leaves out") == 2, err
    assert f"repo={disc}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], err
    assert (err.index("using backup set folder") < err.index(taken)
            < err.index("[tier 1] starting") < err.index(" Restore complete.")
            < err.index(closing)), err
    # The closing lines are inside the frame.
    assert closing + "=" * 60 + "\n" in err, err


@pytest.mark.parametrize("n", [1, 12])
def test_the_note_counts_one_backup_or_many(
        tmp_path: Path, shell: list[str], n: int) -> None:
    _meta_root, recovery = _single_drive(tmp_path)
    _disc(tmp_path / "media", BEHIND, ("old",), left_off=n)
    res = _run(shell, recovery, _given(tmp_path), target=tmp_path / "out")
    assert res.returncode == 0, res.stderr
    assert "\n" + _note(BEHIND, n) + STEPS in res.stderr, res.stderr


@pytest.mark.parametrize("lines", [
    "",                                         # an up-to-date location
    "left_off=0\n",
    "left_off=three\n",
    "left_off=1234567\n",                       # not a count a stage writes
    "left_off=-2\nleft_off_newest=2026-12-20 14:02\n",
], ids=["none", "zero", "words", "too-long", "negative"])
def test_a_disc_that_leaves_nothing_out_says_nothing(
        tmp_path: Path, shell: list[str], lines: str) -> None:
    """No line, or one no stage writes (the marker is text off a disc):
    nothing is said, and the restore is what it was."""
    _meta_root, recovery = _single_drive(tmp_path)
    disc = _disc(tmp_path / "media", BEHIND, ("old",))
    marker = disc / "metadata" / DOCS_ID / "LCSAS_BACKUP_SET.txt"
    marker.write_text(_marker(DOCS_ID, DOCS) + lines)
    res = _run(shell, recovery, _given(tmp_path), target=tmp_path / "out")
    assert res.returncode == 0, res.stderr
    assert "leaves out" not in res.stderr, res.stderr
    assert "To restore the newest backup" not in res.stderr, res.stderr


def test_a_date_of_another_form_is_not_shown(
        tmp_path: Path, shell: list[str]) -> None:
    _meta_root, recovery = _single_drive(tmp_path)
    disc = _disc(tmp_path / "media", BEHIND, ("old",))
    marker = disc / "metadata" / DOCS_ID / "LCSAS_BACKUP_SET.txt"
    marker.write_text(_marker(DOCS_ID, DOCS)
                      + "left_off=2\nleft_off_newest=$(echo INJECTED) soon\n")
    res = _run(shell, recovery, _given(tmp_path), target=tmp_path / "out")
    assert res.returncode == 0, res.stderr
    assert (f"\nThe data disc labelled {BEHIND} leaves out\n"
            f"2 newer backups of '{DOCS}'.\n"
            "The discs kept at another location, or a later disc, may hold "
            "them.\n" + STEPS) in res.stderr, res.stderr
    assert "INJECTED" not in res.stderr + res.stdout, res.stderr


def test_the_meta_discs_copy_says_nothing_whatever_its_marker_says(
        tmp_path: Path, shell: list[str]) -> None:
    """Only the copy in use counts: a disc that is up to date is not
    spoken for by another copy of the set (the tools folder's, the META
    disc's), as it would be if the fields were read with set_field."""
    meta, recovery = _single_drive(tmp_path)
    _left_off(meta / "metadata" / DOCS_ID, DOCS_ID, DOCS, 4)
    disc = _disc(tmp_path / "media", AHEAD, ("old", "new"))
    (disc / "metadata" / DOCS_ID / "LCSAS_BACKUP_SET.txt").unlink()
    res = _run(shell, recovery, _given(tmp_path, STUB_RC="1"),
               target=tmp_path / "out")
    assert res.returncode == 1, res.stderr
    assert f"repo={disc}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], res.stderr
    assert "leaves out" not in res.stderr, res.stderr
    # The tools folder's copy now lists what the disc lists: the lines
    # of the copy it was made from do not come along with its marker.
    copy = tmp_path / "tools" / "metadata" / DOCS_ID
    assert _listed(copy) == {"snapshots-old", "snapshots-new"}
    assert "left_off" not in (copy / "LCSAS_BACKUP_SET.txt").read_text()


def test_a_named_snapshot_says_nothing_and_the_list_says_it_under_it(
        tmp_path: Path, shell: list[str]) -> None:
    """--snapshot ID: the person chose the backup.  --list-snapshots:
    the list is this disc's, so what it leaves out is said under it,
    without the steps of a restore."""
    _meta_root, recovery = _single_drive(tmp_path)
    _disc(tmp_path / "media", BEHIND, ("old",), left_off=3)
    named = _run(shell, recovery, _given(tmp_path), target=tmp_path / "out",
                 args=("--snapshot", "0123abcd"))
    assert "leaves out" not in named.stderr, named.stderr
    assert "To restore the newest backup" not in named.stderr, named.stderr
    listed = _run(shell, recovery, _given(tmp_path), args=("--list-snapshots",))
    assert listed.returncode == 0, listed.stderr
    assert "\n" + _note(BEHIND) + LIST_STEPS in listed.stderr, listed.stderr
    assert listed.stderr.count("leaves out") == 1, listed.stderr
    assert "To restore the newest backup" not in listed.stderr, listed.stderr


def test_the_tools_copy_and_a_resumed_run_carry_the_note(
        tmp_path: Path, shell: list[str]) -> None:
    """The first run fails after the copy was made: the tools folder's
    copy has the disc's marker.  A run again with the disc out of the
    drive uses that copy, and says the note with the disc's label.  The
    resumed run says it without the steps (it carries on with the same
    backup) and with the closing step."""
    _meta_root, recovery = _single_drive(tmp_path)
    _disc(tmp_path / "media", BEHIND, ("old",), left_off=3)
    tools = tmp_path / "tools"
    first = _run(shell, recovery, _given(tmp_path, STUB_RC="1"),
                 target=tmp_path / "out")
    assert first.returncode == 1, first.stderr
    assert "\n" + _note(BEHIND) + STEPS in first.stderr, first.stderr
    assert "Restore complete" not in first.stderr
    copy = tools / "metadata" / DOCS_ID
    assert "left_off=3\n" in (copy / "LCSAS_BACKUP_SET.txt").read_text()
    assert (tools / "metadata" / ".from" / DOCS_ID).read_text().strip() == BEHIND

    (tmp_path / "shelf").mkdir()
    _put_in(tmp_path, None)
    again = _run(shell, recovery, _given(tmp_path, STUB_RC="1"),
                 target=tmp_path / "out")
    assert again.returncode == 1, again.stderr
    assert f"repo={copy} " in _runs(tmp_path)[-1], again.stderr
    assert "\n" + _note(BEHIND) + STEPS in again.stderr, again.stderr

    # As resume.sh runs it when it is tied to the copy (LCSAS_RESUME=1).
    resumed = _run(shell, recovery,
                   _given(tmp_path, LCSAS_RESUME="1",
                          LCSAS_NEWEST_DISC_PROMPT="0"),
                   target=tmp_path / "out")
    assert resumed.returncode == 0, resumed.stderr
    assert f"repo={copy} " in _runs(tmp_path)[-1], resumed.stderr
    assert "\n" + _note(BEHIND) in resumed.stderr, resumed.stderr
    assert "To restore the newest backup: quit" not in resumed.stderr
    assert _note(BEHIND, indent=" ") + CLOSING_STEPS in resumed.stderr


# ── the run again: the other location's disc, numbered lower ────────


def _tools_copy(tmp_path: Path, label: str, tags: tuple[str, ...],
                left_off: int = 0, set_id: str = DOCS_ID,
                name: str = DOCS) -> Path:
    """The tools folder as an earlier run left it: the set's copy read
    from the disc *label*, beside the tools copied from the META disc
    (recovery/: a run that ends early removes a tools folder that holds
    nothing of them)."""
    tools = tmp_path / "tools"
    (tools / "recovery").mkdir(parents=True, exist_ok=True)
    for tag in tags or ("none",):
        copy = _set(tools, set_id, name, tag=tag)
    if not tags:
        (copy / "snapshots" / "snapshots-none").unlink()
    if left_off:
        _left_off(copy, set_id, name, left_off)
    (tools / ".lcsas-tools").write_text("")
    (tools / "metadata" / ".from").mkdir(exist_ok=True)
    (tools / "metadata" / ".from" / set_id).write_text(label + "\n")
    return copy


def test_the_other_locations_disc_replaces_a_copy_that_left_backups_out(
        tmp_path: Path, shell: list[str]) -> None:
    """The copy in the tools folder was read from the disc that is
    behind, the higher-numbered one.  The other location's disc lists
    every backup the copy lists and more: it is used, and that is said.
    Up to rc16 the copy ranked above the lower-numbered disc, and the
    run again restored the same backup."""
    _meta_root, recovery = _single_drive(tmp_path)
    copy = _tools_copy(tmp_path, BEHIND, ("old",), left_off=1)
    ahead = _disc(tmp_path / "media", AHEAD, ("old", "new"))
    res = _run(shell, recovery, _given(tmp_path, STUB_RC="1"),
               target=tmp_path / "out")
    err = res.stderr
    assert res.returncode == 1, err
    assert (f"\nThe list of backups of '{DOCS}' read from the disc labelled\n"
            f"{BEHIND} left out newer backups.  The disc labelled\n"
            f"{AHEAD} lists more, and its list is used.\n") in err, err
    assert f"repo={ahead}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], err
    assert "leaves out" not in err, err
    # The tools folder's copy is that disc's now, for the next run.
    assert _listed(copy) == {"snapshots-old", "snapshots-new"}
    assert (tmp_path / "tools" / "metadata" / ".from" / DOCS_ID
            ).read_text().strip() == AHEAD
    assert "left_off" not in (copy / "LCSAS_BACKUP_SET.txt").read_text()


def test_a_disc_that_is_less_behind_replaces_the_copy_and_says_its_own_note(
        tmp_path: Path, shell: list[str]) -> None:
    """The disc put in lists more and says it leaves out fewer backups
    than the copy's disc did: it is used, and its own note is said."""
    _meta_root, recovery = _single_drive(tmp_path)
    copy = _tools_copy(tmp_path, BEHIND, ("old",), left_off=3)
    _disc(tmp_path / "media", AHEAD, ("old", "new"), left_off=2)
    res = _run(shell, recovery, _given(tmp_path, STUB_RC="1"),
               target=tmp_path / "out")
    assert res.returncode == 1, res.stderr
    assert f"{AHEAD} lists more, and its list is used.\n" in res.stderr, res.stderr
    assert "\n" + _note(AHEAD, 2) + STEPS in res.stderr, res.stderr
    assert _listed(copy) == {"snapshots-old", "snapshots-new"}
    assert "left_off=2\n" in (copy / "LCSAS_BACKUP_SET.txt").read_text()


@pytest.mark.parametrize("case", [
    "same-location", "nothing-left-off", "other-list", "as-far-behind",
    "further-behind"])
def test_a_lower_disc_does_not_replace_the_copy_otherwise(
        tmp_path: Path, shell: list[str], case: str) -> None:
    """A lower-numbered disc of the same location lists no more than
    the copy; a copy that left nothing out is the newest word (#952);
    a disc that lacks a backup the copy lists is not "more" (after a
    prune the two lists can each hold a backup the other lacks); and a
    disc whose own marker says it leaves out as many backups, or more,
    is not the disc the person was sent for (review V4)."""
    _meta_root, recovery = _single_drive(tmp_path)
    copy = _tools_copy(tmp_path, BEHIND, ("old",),
                       left_off=0 if case == "nothing-left-off" else 2)
    tags = {"same-location": ("old",), "nothing-left-off": ("old", "new"),
            "other-list": ("new", "newer"), "as-far-behind": ("old", "new"),
            "further-behind": ("old", "new")}[case]
    _disc(tmp_path / "media", SAME, tags,
          left_off={"as-far-behind": 2, "further-behind": 5}.get(case, 0))
    res = _run(shell, recovery, _given(tmp_path, STUB_RC="1"),
               target=tmp_path / "out")
    assert res.returncode == 1, res.stderr
    assert "lists more, and its list is used" not in res.stderr, res.stderr
    assert f"repo={copy} " in _runs(tmp_path)[0], res.stderr
    assert _listed(copy) == {"snapshots-old"}


def test_two_locations_following_the_screen_reaches_the_newest_backup(
        tmp_path: Path, shell: list[str]) -> None:
    """The journey.  The estate has discs from two locations; the
    highest-numbered disc is of the location that is behind.  The person
    starts with it, as the first question asks, reads the note, quits at
    the next question, runs the restore again from the META disc and
    puts in the other location's highest disc: its newer backup is
    restored.  Nothing but the screen told them what to do."""
    meta, recovery = _single_drive(tmp_path)
    for sub in ("keys", "index", "snapshots"):   # the META disc lists the older backup
        shutil.rmtree(meta / "metadata" / DOCS_ID / sub)
        (meta / "metadata" / DOCS_ID / sub).mkdir()
        (meta / "metadata" / DOCS_ID / sub / f"{sub}-old").write_text("old")
    shelf = tmp_path / "shelf"
    behind = _disc(shelf, BEHIND, ("old",), left_off=1)
    ahead = _disc(shelf, AHEAD, ("old", "new"))
    sentinel = meta / "recovery" / "scripts" / "restore.sh"
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
               LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID,
               LCSAS_ANOTHER_SET="0", HOME=str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    # The tools folder as the relocation made it: with the tools in it,
    # it outlives the quit below (an empty one is removed), and the run
    # again finds the first disc's copy in it.
    tools = tmp_path / "tools"
    (tools / "recovery").mkdir(parents=True)
    (tools / ".lcsas-tools").write_text("")

    first = _ShellSession(shell, [str(RESTORE_SH), str(recovery)], env)
    first.expect("highest-numbered one you have.")
    first.expect("ENTER, S or Q: ")
    sentinel.unlink()                                  # the META disc out
    _put_in(tmp_path, behind)                          # the highest disc in
    first.send("\n")
    first.expect(f"Found the data disc labelled {BEHIND}\n")
    first.expect("\n" + _note(BEHIND, 1) + STEPS)
    first.expect("Restore to which folder?")           # the next question
    first.send("q\n")
    assert first.finish() == 65, first.text
    assert not _runs(tmp_path), first.text
    # What the run again starts from: the copy read from the first disc.
    copy = tools / "metadata" / DOCS_ID
    assert (tools / "metadata" / ".from" / DOCS_ID).read_text().strip() == BEHIND
    assert "left_off=1\n" in (copy / "LCSAS_BACKUP_SET.txt").read_text()
    assert _listed(copy) == {"snapshots-old"}

    _put_in(tmp_path, None)                            # that disc out
    sentinel.write_text("# the META disc is in\n")     # the META disc in
    second = _ShellSession(
        shell, [str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"),
                str(recovery)], env)
    second.expect("ENTER, S or Q: ")
    sentinel.unlink()
    _put_in(tmp_path, ahead)                           # the other location's
    second.send("\n")
    second.expect(f"Found the data disc labelled {AHEAD}\n")
    second.expect(f"\nThe list of backups of '{DOCS}' read from the disc labelled\n"
                  f"{BEHIND} left out newer backups.  The disc labelled\n"
                  f"{AHEAD} lists more, and its list is used.\n")
    second.expect(" Restore complete.")
    assert second.finish() == 0, second.text
    [run] = _runs(tmp_path)
    assert f"/{AHEAD}/metadata/{DOCS_ID} " in run, second.text
    assert "leaves out" not in second.text, second.text
    assert "restore the OLDER backup on this one" not in second.text, second.text


def test_a_restore_carried_on_keeps_its_list_with_the_other_disc_in(
        tmp_path: Path, shell: list[str]) -> None:
    """Review V2.  The one-drive journey: the disc's copy of the set is
    in the tools folder before the set is chosen, so when resume.sh is
    written the copy is already that disc's.  resume.sh must be tied to
    it all the same (LCSAS_RESUME=1): it was not, and a restore carried
    on with the other location's disc in the drive took that disc's
    list, so "latest" changed in the middle of a restore into one
    folder.  resume.sh is the one the stopped run wrote."""
    _meta_root, recovery = _single_drive(tmp_path)
    _disc(tmp_path / "media", BEHIND, ("old",), left_off=1)
    ahead = _disc(tmp_path / "shelf", AHEAD, ("old", "new"))
    tools = tmp_path / "tools"
    first = _run(shell, recovery, _given(tmp_path, STUB_RC="1"),
                 target=tmp_path / "out")
    assert first.returncode == 1, first.stderr
    copy = tools / "metadata" / DOCS_ID
    assert (tools / "metadata" / ".from" / DOCS_ID).read_text().strip() == BEHIND
    resume = tools / "resume.sh"
    assert "LCSAS_RESUME=1; export LCSAS_RESUME\n" in resume.read_text()

    _put_in(tmp_path, ahead)              # the other location's disc in
    resumed = subprocess.run(
        [*shell, str(resume)], input="", capture_output=True, text=True,
        env=_env(tmp_path, LCSAS_PASSWORD=GOOD_PW), timeout=60)
    err = resumed.stderr
    assert resumed.returncode == 0, err
    assert f"repo={copy} " in _runs(tmp_path)[-1], err
    assert "lists more, and its list is used" not in err, err
    # (The finished restore removed the tools folder, so the copy cannot
    # be looked at here: the two lines above are the proof.)
    # The same backup, so the note is the first disc's, with the step
    # for a finished restore.
    assert "\n" + _note(BEHIND, 1) in err, err
    assert "To restore the newest backup: quit" not in err, err
    assert _note(BEHIND, 1, indent=" ") + CLOSING_STEPS in err, err


# ── item 4: S, and the endings ──────────────────────────────────────


@pytest.mark.parametrize("meta_in", [True, False])
def test_s_uses_the_copies_on_the_meta_disc_in_a_run_again(
        tmp_path: Path, shell: list[str], meta_in: bool) -> None:
    """The first run ended "nothing was restored": the tools folder
    keeps the set's copy read from the disc that lists no backup.  The
    ending says to run again from the META disc with no data disc in and
    to type S.  S then makes the copy again from the META disc, so its
    list is used; up to rc16 the disc's empty copy went on being used.
    With the META disc out of the drive the copy stays, and that is
    said."""
    meta, recovery = _single_drive(tmp_path)
    copy = _tools_copy(tmp_path, BEHIND, ())
    # Review V7d: the copy was kept with S at the older-disc question in
    # an earlier run.  Made again from the META disc, it is no longer
    # the copy the person chose: left in .kept-sets it would outrank
    # every data disc in the runs after this one.
    kept = tmp_path / "tools" / "metadata" / ".kept-sets"
    if meta_in:
        kept.write_text(f"{DOCS_ID}\n{PHOTOS_ID}\n")
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
               LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID,
               LCSAS_ANOTHER_SET="0", STUB_RC="1")
    s = _ShellSession(
        shell, [str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"),
                str(recovery)], env)
    s.expect("ENTER, S or Q: ")
    if not meta_in:
        (meta / "recovery" / "scripts" / "restore.sh").unlink()
    s.send("s\n")
    s.expect("Skipped: using the copies on the META disc.\n")
    tag = tmp_path / "tools" / "metadata" / ".from" / DOCS_ID
    if meta_in:
        assert s.finish() == 1, s.text
        assert "lists no backup" not in s.text, s.text
        assert len(_runs(tmp_path)) == 1, s.text
        assert _listed(copy) == {"snapshots-meta"}
        assert not tag.exists()
        assert kept.read_text() == f"{PHOTOS_ID}\n"
        return
    s.expect("The META disc is not in the drive, so the copies read from the\n"
             f"data disc labelled {BEHIND} are used.\n")
    s.expect(f"The data disc labelled {BEHIND} lists no backup of '{DOCS}'.\n")
    s.expect("ENTER or Q: ")
    s.send("q\n")
    assert s.finish() == 65, s.text
    assert not _runs(tmp_path), s.text
    assert tag.exists() and not _listed(copy)


def test_three_tries_with_no_disc_use_the_meta_copies_as_s_does(
        tmp_path: Path, shell: list[str]) -> None:
    """A data disc is in at the start and is taken out; the third ENTER
    with none in "goes on with the copies on the META disc".  In a run
    again the tools folder's copy read from a data disc went on being
    used all the same: the copy is now made again from the META disc,
    as S does."""
    meta, recovery = _single_drive(tmp_path)
    copy = _tools_copy(tmp_path, BEHIND, ())
    (tmp_path / "shelf").mkdir()
    _disc(tmp_path / "media", SAME, ("old",))
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
               LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID,
               LCSAS_ANOTHER_SET="0", STUB_RC="1")
    s = _ShellSession(
        shell, [str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"),
                str(recovery)], env)
    s.expect("Otherwise put in the higher one, then press ENTER. ")
    _put_in(tmp_path, None)
    for _ in range(2):
        s.send("\n")
        s.expect("Put in the highest-numbered data disc you have, then press ENTER. ")
    s.send("\n")
    # Not the person's choice, as S is: what those copies may lack is
    # said, with the sentence of the older-disc question's S line.
    s.expect("No data disc after three tries: the restore goes on with the\n"
             "copies on the META disc, and asks for the discs it needs.\n"
             "Those copies may lack the latest backups.\n"
             "The META disc's copy may name a backup that is on no disc.\n")
    assert s.finish() == 1, s.text
    assert "lists no backup" not in s.text, s.text
    assert len(_runs(tmp_path)) == 1, s.text
    assert _listed(copy) == {"snapshots-meta"}
    assert not (tmp_path / "tools" / "metadata" / ".from" / DOCS_ID).exists()


# ── item 5: the other sets' copies from the disc given up ───────────


def test_switching_discs_takes_the_other_sets_from_the_new_disc_too(
        tmp_path: Path, shell: list[str]) -> None:
    """The highest disc lists no backup of the documents and an older
    list of the photos.  Its copies of both sets are in the tools
    folder.  At the question the other location's disc goes in: the
    documents are restored from it.  The photos' copy read from the disc
    given up must go too: tagged with the higher label, it ranked above
    the disc now in, and "Restore another backup set" restored the older
    list of the photos with nothing said."""
    recovery = _meta(tmp_path / "meta")       # a META disc with no set
    shelf = tmp_path / "shelf"
    behind = _disc(shelf, BEHIND, ())
    _set(behind, PHOTOS_ID, PHOTOS, tag="old")
    ahead = _disc(shelf, AHEAD, ("a",))
    _set(ahead, PHOTOS_ID, PHOTOS, tag="old")
    _set(ahead, PHOTOS_ID, PHOTOS, tag="new")
    (tmp_path / "media").mkdir()
    _put_in(tmp_path, behind)
    tools = tmp_path / "tools"
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_PASSWORD=GOOD_PW,
               LCSAS_BACKUP_SET=DOCS_ID, LCSAS_ANOTHER_SET="0", STUB_RC="1",
               LCSAS_RELOCATED=str(tmp_path / "meta"),
               LCSAS_NEWEST_DISC_PROMPT="0")
    s = _ShellSession(
        shell, [str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"),
                str(recovery)], env)
    s.expect(f"The data disc labelled {BEHIND} lists no backup of '{DOCS}'.\n")
    s.expect("ENTER or Q: ")
    # The first disc's copies are in the tools folder by now.
    assert (tools / "metadata" / ".from" / PHOTOS_ID).read_text().strip() == BEHIND
    _put_in(tmp_path, ahead)
    s.send("\n")
    s.expect(f"Found the data disc labelled {AHEAD}\n")
    assert s.finish() == 1, s.text
    assert f"/{AHEAD}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], s.text
    photos = tools / "metadata" / PHOTOS_ID
    assert (tools / "metadata" / ".from" / PHOTOS_ID).read_text().strip() == AHEAD
    assert _listed(photos) == {"snapshots-old", "snapshots-new"}

    # The next set, with the disc now used still in, and with none in.
    for in_drive in (True, False):
        if not in_drive:
            _put_in(tmp_path, None)
        nxt = _run(shell, recovery,
                   _env(tmp_path, LCSAS_PASSWORD=GOOD_PW,
                        LCSAS_BACKUP_SET=PHOTOS_ID, STUB_RC="1"),
                   target=tmp_path / "out2")
        assert nxt.returncode == 1, nxt.stderr
        run = _runs(tmp_path)[-1]
        assert f"/{BEHIND}/" not in run, nxt.stderr
        want = (f"/{AHEAD}/metadata/{PHOTOS_ID} " if in_drive
                else f"repo={photos} ")
        assert want in run, nxt.stderr


@pytest.mark.parametrize("given_up, now_used", [
    (("old", "new"), ("old",)),
    (("old",), ("old",)),
    (("old", "pruned-there"), ("old", "pruned-here")),
], ids=["fewer", "the-same", "other-ones"])
def test_switching_discs_keeps_a_copy_the_new_disc_does_not_list_more_of(
        tmp_path: Path, shell: list[str], given_up: tuple[str, ...],
        now_used: tuple[str, ...]) -> None:
    """A copy is replaced only when the disc now used lists every backup
    it lists and at least one more (review V4).  The disc given up lists
    MORE backups of the photos, the same ones, or (after a prune) one
    the disc now used lacks while that disc has one of its own: the
    copy stays the word on the photos, as the older-disc question would
    leave it."""
    recovery = _meta(tmp_path / "meta")
    shelf = tmp_path / "shelf"
    behind = _disc(shelf, BEHIND, ())
    for tag in given_up:
        _set(behind, PHOTOS_ID, PHOTOS, tag=tag)
    ahead = _disc(shelf, AHEAD, ("a",))
    for tag in now_used:
        _set(ahead, PHOTOS_ID, PHOTOS, tag=tag)
    (tmp_path / "media").mkdir()
    _put_in(tmp_path, behind)
    tools = tmp_path / "tools"
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_PASSWORD=GOOD_PW,
               LCSAS_BACKUP_SET=DOCS_ID, LCSAS_ANOTHER_SET="0", STUB_RC="1",
               LCSAS_RELOCATED=str(tmp_path / "meta"),
               LCSAS_NEWEST_DISC_PROMPT="0")
    s = _ShellSession(
        shell, [str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"),
                str(recovery)], env)
    s.expect("ENTER or Q: ")
    _put_in(tmp_path, ahead)
    s.send("\n")
    s.expect(f"Found the data disc labelled {AHEAD}\n")
    assert s.finish() == 1, s.text
    assert (tools / "metadata" / ".from" / PHOTOS_ID).read_text().strip() == BEHIND
    assert _listed(tools / "metadata" / PHOTOS_ID) == {
        f"snapshots-{tag}" for tag in given_up}


# ── item 7: a later tier reads the tools folder's copy ──────────────

#: Tier 1 that fails after the person changed the disc at its prompt:
#: the one mount folder shows the other disc from then on.
SWAPPING_STUB = STUB.replace(
    'printf \'restored\\n\' > "$target/restored.txt"\n',
    'printf \'restored\\n\' > "$target/restored.txt"\n'
    'if [ -n "${STUB_SWAP_FROM:-}" ]; then\n'
    '    rm -rf "$STUB_SWAP_DRIVE"\n'
    '    cp -R "$STUB_SWAP_FROM" "$STUB_SWAP_DRIVE"\n'
    'fi\n')
#: Tier 3: a python3 that passes the probe, then logs the set's folder
#: it was given and the backups listed there when it started.
TIER3_STUB = """\
#!/bin/sh
case "$1" in -c) exit 0 ;; esac
prev="" repo=""
for a in "$@"; do
    [ "$prev" = "--repo" ] && repo="$a"
    prev="$a"
done
printf 'TIER3 repo=%s lists=%s\\n' "$repo" \\
    "$(ls "$repo/snapshots" | tr '\\n' ' ')" >> "$STUB_LOG"
exit 0
"""


def test_a_later_tier_does_not_read_another_discs_list(
        tmp_path: Path, shell: list[str]) -> None:
    """One drive, mounted by hand at one folder (the script's own
    advice), so the chosen set's folder is a path on that mount.  Tier 1
    starts with disc A in, asks for disc B (the person changes discs),
    then fails; with LCSAS_TIER_FALLBACK=1 tier 3 starts.  Up to rc16 it
    was given the same path, which shows disc B by then: it read B's
    list of backups, so "latest" was another backup, restored over the
    first one's files.  It must read the list the run started with: the
    tools folder's copy, as a resumed run does."""
    assert SWAPPING_STUB != STUB
    meta = tmp_path / "meta"
    recovery = _meta(meta)
    (recovery / "bin").joinpath(*[p.name for p in (recovery / "bin").iterdir()],
                                "lcsas-restore").write_text(SWAPPING_STUB)
    (meta / "python_reader.py").write_text("# stub\n")
    stubbin = tmp_path / "stubbin"
    stubbin.mkdir()
    (stubbin / "python3").write_text(TIER3_STUB)
    (stubbin / "python3").chmod(0o755)
    drive = _disc(tmp_path / "media", "drive", ("a",))        # disc A, in
    (drive / "VOLUME_INFO.txt").write_text(
        f"ABOUT THIS DISC\n===============\n\n  Label:         {AHEAD}\n")
    other = _disc(tmp_path / "shelf", "b", ("b",))            # disc B
    (other / "VOLUME_INFO.txt").write_text(
        f"ABOUT THIS DISC\n===============\n\n  Label:         {SAME}\n")
    env = _given(tmp_path, STUB_RC="1", LCSAS_TIER_FALLBACK="1",
                 STUB_SWAP_FROM=str(other), STUB_SWAP_DRIVE=str(drive),
                 PATH=f"{stubbin}:/usr/bin:/bin")
    res = _run(shell, recovery, env, target=tmp_path / "out")
    log = _log(tmp_path)
    assert f"repo={drive}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], res.stderr
    # The swap happened: the mount folder shows disc B.
    assert _listed(drive / "metadata" / DOCS_ID) == {"snapshots-b"}
    tier3 = [ln for ln in log if ln.startswith("TIER3 ")]
    assert len(tier3) == 1, f"tier 3 did not run:\n{res.stderr}"
    assert tier3[0] == (f"TIER3 repo={tmp_path}/tools/metadata/{DOCS_ID} "
                        "lists=snapshots-a "), (tier3, res.stderr)


def test_a_later_tier_reads_the_copy_of_the_disc_chosen_with_o(
        tmp_path: Path, shell: list[str]) -> None:
    """The same, after O at the older-disc question.  The META disc's
    copy of the set lists two backups and disc A one of them: the person
    types O, to restore the older backup on disc A.  The tools folder's
    copy is then made from disc A and carries its label, so it is the
    copy a later tier is given: tier 1 has the disc changed for disc B
    and fails, and tier 3 must still read disc A's list."""
    meta = tmp_path / "meta"
    recovery = _meta(meta)
    (recovery / "bin").joinpath(*[p.name for p in (recovery / "bin").iterdir()],
                                "lcsas-restore").write_text(SWAPPING_STUB)
    (meta / "python_reader.py").write_text("# stub\n")
    for tag in ("a", "newer"):
        _set(meta, DOCS_ID, DOCS, tag=tag)
    stubbin = tmp_path / "stubbin"
    stubbin.mkdir()
    (stubbin / "python3").write_text(TIER3_STUB)
    (stubbin / "python3").chmod(0o755)
    drive = _disc(tmp_path / "media", "drive", ("a",))        # disc A, in
    (drive / "VOLUME_INFO.txt").write_text(
        f"ABOUT THIS DISC\n===============\n\n  Label:         {AHEAD}\n")
    other = _disc(tmp_path / "shelf", "b", ("b",))            # disc B
    (other / "VOLUME_INFO.txt").write_text(
        f"ABOUT THIS DISC\n===============\n\n  Label:         {SAME}\n")
    env = _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_NEWEST_DISC_PROMPT="0",
               LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID,
               LCSAS_ANOTHER_SET="0", STUB_RC="1", LCSAS_TIER_FALLBACK="1",
               STUB_SWAP_FROM=str(other), STUB_SWAP_DRIVE=str(drive),
               PATH=f"{stubbin}:/usr/bin:/bin")
    s = _ShellSession(
        shell, [str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"),
                str(recovery)], env)
    s.expect(f"This disc carries 1 backup of '{DOCS}'; the copy from the META "
             "disc knows 2.\n")
    s.expect("O then ENTER: I have neither: restore the OLDER backup on this one.\n")
    s.expect("ENTER, O, S or Q: ")
    s.send("o\n")
    s.finish()
    log = _log(tmp_path)
    assert "You chose an older disc." in s.text, s.text
    assert f"repo={drive}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], s.text
    # The swap happened: the mount folder shows disc B.
    assert _listed(drive / "metadata" / DOCS_ID) == {"snapshots-b"}
    tier3 = [ln for ln in log if ln.startswith("TIER3 ")]
    assert len(tier3) == 1, f"tier 3 did not run:\n{s.text}"
    assert tier3[0] == (f"TIER3 repo={tmp_path}/tools/metadata/{DOCS_ID} "
                        "lists=snapshots-a "), (tier3, s.text)
