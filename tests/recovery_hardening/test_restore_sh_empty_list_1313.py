"""restore.sh and a data disc that lists no backup of the chosen set (#1313).

An archive can keep its discs at two locations, each meant to be a whole
copy.  Since #1292 a disc lists only the backups that the discs kept at
its own location hold in full, and label numbers run across the
locations.  So while one location is behind, its newest disc, perhaps
the highest-numbered disc of the archive, lists an older backup than the
other location's newest disc, or none: the set's ``snapshots/`` folder
is there and empty.  Up to rc16 the restore went on to the password and
the reader's "no snapshot" error.

Now, after the set is chosen and before the folder, the password and
every tier:

- the disc is named, with the reason, and another data disc asked for;
- ENTER looks at the discs in now: one that lists a backup of the set is
  used, one that lists none either is named in its turn; Q quits (65);
- a disc that lists one and is in another drive already is used with no
  question;
- with nobody to answer the same is said and the run ends with 1,
  nothing restored; so do three ENTERs with the same disc still in and
  five with no data disc in (the end of the input counts as ENTER);
- nothing is asked when the list is not empty, for ``--snapshot ID`` and
  ``--list-snapshots``, for the META disc's own copy or a disc with no
  label.

The two questions about the newest data disc gain one sentence about
discs from two locations, and the older-disc question one line.

Stub tier 1 and the real script, as ``test_restore_sh_journey.py`` (its
fixtures are used here), so ``make shell-coverage`` traces every line.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from .test_restore_sh_journey import (
    DOCS,
    DOCS_ID,
    GOOD_PW,
    PHOTOS_ID,
    RESTORE_SH,
    TINY,
    _data_disc,
    _env,
    _highest_question,
    _log,
    _meta,
    _put_in,
    _run,
    _runs,
    _Session,
    _set,
    _single_drive,
)

BEHIND = TINY + "0007"   # the highest-numbered disc: its location is behind
OTHER = TINY + "0005"    # another disc that lists no backup of the set
GOOD = TINY + "0003"     # lower-numbered, of the location that is complete

#: The on-screen question, as RESTORE.txt quotes it.
QUESTION = (
    "\nTake it out and put in another data disc: the highest-numbered one\n"
    "kept at another location or, failing that, a lower-numbered one.\n"
    "ENTER: another disc is in: look at it.\n"
    "Q then ENTER: quit.\n"
    "ENTER or Q: ")
#: #1317: the next step, said at each ending with nothing restored.
NEXT_STEP = (
    "Run the restore again with another data disc in: the highest-numbered\n"
    "one kept at another location or, failing that, a lower-numbered one.\n"
    "With no other data disc: run it again from the META disc with no data\n"
    "disc in, and type S then ENTER when it asks for the newest data disc.\n"
    "The restore then uses the copies on the META disc.\n")
NOBODY = "Nobody is here to answer, so nothing was restored.\n" + NEXT_STEP
#: #1313 item 2: said in both boxes and once before the disc-in question.
TWO_LOCATIONS = (
    "With discs from two locations, the other location's highest-numbered\n"
    "disc may list a newer backup: see \"WHICH DISC DO I START WITH?\" in\n"
    "RESTORE.txt.\n")


def _no_backup(label: str, name: str = DOCS) -> str:
    return (f"\nThe data disc labelled {label} lists no backup of '{name}'.\n"
            "When it was made, the discs kept at its location did not hold a\n"
            "whole backup of this backup set.  Another data disc may list one.\n")


def _found(disc: Path, label: str, name: str = DOCS) -> str:
    return (f"Found the data disc labelled {label}\n"
            f"  (at {disc}): it lists a backup of '{name}'.\n")


def _empty(repo: Path) -> Path:
    """The set's snapshots/ folder with no file in it, as staging leaves
    it for a set none of whose backups the location's discs hold (#657)."""
    for f in (repo / "snapshots").iterdir():
        f.unlink()
    return repo


def _disc(where: Path, label: str, *, lists: bool) -> Path:
    """A labelled data disc under *where* with the documents set; with
    *lists* False its copy of the set lists no backup."""
    root = _data_disc(where, label, label)
    repo = _set(root, DOCS_ID, DOCS, tag=label)
    if not lists:
        _empty(repo)
    return root


def _bare_meta(tmp_path: Path) -> Path:
    """A META disc made before the documents set: it carries no copy of
    it, so the older-disc question (#952) has nothing to compare."""
    return _meta(tmp_path / "meta")


def _answered(tmp_path: Path, **extra: str) -> dict[str, str]:
    """A person at the keyboard, the set and its password given."""
    return _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_PASSWORD=GOOD_PW,
                LCSAS_BACKUP_SET=DOCS_ID, LCSAS_ANOTHER_SET="0", **extra)


def _session(tmp_path: Path, recovery: Path, **extra: str) -> _Session:
    return _Session([str(RESTORE_SH), "--restore-folder", str(tmp_path / "out"),
                     str(recovery)], _answered(tmp_path, **extra))


# ── the question ────────────────────────────────────────────────────


def test_nobody_to_answer_says_why_and_restores_nothing(tmp_path: Path) -> None:
    """On a pipe: the disc and the reason, what to do, exit 1; before
    the password check and every tier."""
    recovery = _bare_meta(tmp_path)
    _disc(tmp_path / "media", BEHIND, lists=False)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID))
    assert res.returncode == 1, res.stderr
    assert _no_backup(BEHIND) + NOBODY in res.stderr, res.stderr
    assert "ENTER or Q" not in res.stderr
    assert "using backup set folder" not in res.stderr
    assert not _log(tmp_path), "no tier was run, not even for the password"


def test_enter_with_a_disc_that_lists_a_backup_goes_on(tmp_path: Path) -> None:
    """The question is asked; the other location's disc goes in (a lower
    number); ENTER: it is named and used, and the tools folder's copy of
    the set, read from the disc that lists none, is made again from it."""
    recovery = _bare_meta(tmp_path)
    behind = _disc(tmp_path / "shelf", BEHIND, lists=False)
    good = _disc(tmp_path / "shelf", GOOD, lists=True)
    _put_in(tmp_path, behind)
    s = _session(tmp_path, recovery, STUB_RC="1")
    s.expect(_no_backup(BEHIND) + QUESTION)
    assert not _log(tmp_path), s.text
    _put_in(tmp_path, good)
    s.send("\n")
    in_drive = tmp_path / "media" / GOOD
    s.expect(_found(in_drive, GOOD))
    s.expect(f"using backup set folder {in_drive}/metadata/{DOCS_ID}")
    rc = s.finish()
    assert rc == 1, s.text     # STUB_RC: the tools folder stays, to look at
    assert s.text.count("ENTER or Q: ") == 1, s.text
    assert f"repo={in_drive}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], s.text
    copied = tmp_path / "tools" / "metadata"
    assert sorted(p.name for p in (copied / DOCS_ID / "snapshots").iterdir()) == [
        f"snapshots-{GOOD}"]
    assert (copied / ".from" / DOCS_ID).read_text().strip() == GOOD


def test_q_quits_and_another_answer_is_asked_again(tmp_path: Path) -> None:
    recovery = _bare_meta(tmp_path)
    _disc(tmp_path / "media", BEHIND, lists=False)
    res = _run(recovery, tmp_path / "out", _answered(tmp_path), stdin="x\nq\n")
    assert res.returncode == 65, res.stderr
    assert res.stderr.count(QUESTION) == 2, res.stderr
    assert "Press ENTER, or type Q then ENTER.\n" in res.stderr
    assert "Stopped at your request.\n" in res.stderr, res.stderr
    assert not _log(tmp_path)


def test_q_in_the_next_sets_run_means_no_other_set(tmp_path: Path) -> None:
    """In the run that "Restore another backup set?" starts, Q means no
    other set, as at its menu: the sets before are restored, exit 0."""
    recovery = _bare_meta(tmp_path)
    _disc(tmp_path / "media", BEHIND, lists=False)
    env = _answered(tmp_path, LCSAS_ANOTHER_PASS="1",
                    LCSAS_NEXT_FOLDER=str(tmp_path / "first"),
                    LCSAS_SETS_RESTORED=PHOTOS_ID)
    res = subprocess.run(
        ["sh", str(RESTORE_SH), "--snapshot", "latest", "--", str(recovery)],
        input="q\n", capture_output=True, text=True, env=env, timeout=30)
    assert res.returncode == 0, res.stderr
    assert _no_backup(BEHIND) + QUESTION in res.stderr, res.stderr
    assert "No other backup set restored." in res.stderr
    assert "Stopped at your request." not in res.stderr
    assert not _log(tmp_path)


def test_the_end_of_the_input_is_enter_and_the_third_ends_the_run(
        tmp_path: Path) -> None:
    """The same disc still in: said twice, and the third ENTER in a row
    ends the run with nothing restored.  A run whose input has ended
    does not ask for ever."""
    recovery = _bare_meta(tmp_path)
    _disc(tmp_path / "media", BEHIND, lists=False)
    res = _run(recovery, tmp_path / "out", _answered(tmp_path))
    assert res.returncode == 1, res.stderr
    assert res.stderr.count(QUESTION) == 3, res.stderr
    assert res.stderr.count(f"This is still the disc labelled {BEHIND}.\n") == 2
    assert ("No other data disc after three tries: nothing was restored.\n"
            + NEXT_STEP) in res.stderr
    assert not _log(tmp_path)


def test_no_data_disc_in_is_said_and_the_fifth_enter_ends_the_run(
        tmp_path: Path) -> None:
    recovery = _bare_meta(tmp_path)
    behind = _disc(tmp_path / "shelf", BEHIND, lists=False)
    _put_in(tmp_path, behind)
    s = _session(tmp_path, recovery)
    s.expect(QUESTION)
    _put_in(tmp_path, None)          # taken out, nothing put in
    rc = s.finish()                  # the input ends: ENTER, each time
    assert rc == 1, s.text
    assert s.text.count("ENTER or Q: ") == 5, s.text
    assert ("No data disc after five tries: nothing was restored.\n"
            + NEXT_STEP) in s.text
    assert "This is still the disc" not in s.text
    assert not _log(tmp_path)


def test_another_disc_that_lists_none_is_named_in_its_turn(tmp_path: Path) -> None:
    recovery = _bare_meta(tmp_path)
    shelf = tmp_path / "shelf"
    behind = _disc(shelf, BEHIND, lists=False)
    other = _disc(shelf, OTHER, lists=False)
    good = _disc(shelf, GOOD, lists=True)
    _put_in(tmp_path, behind)
    s = _session(tmp_path, recovery)
    s.expect(_no_backup(BEHIND) + QUESTION)
    _put_in(tmp_path, other)
    s.send("\n")
    s.expect(_no_backup(OTHER) + QUESTION)
    _put_in(tmp_path, good)
    s.send("\n")
    s.expect(_found(tmp_path / "media" / GOOD, GOOD))
    rc = s.finish()
    assert rc == 0, s.text
    assert f"repo={tmp_path}/media/{GOOD}/metadata/{DOCS_ID} " in _runs(tmp_path)[0]


def test_a_disc_that_lists_one_in_another_drive_is_used_with_no_question(
        tmp_path: Path) -> None:
    """Two drives, or both locations' discs copied to folders: the
    highest-numbered disc lists none, a lower one lists a backup.  It is
    named and used, on a pipe too."""
    recovery = _bare_meta(tmp_path)
    media = tmp_path / "media"
    _disc(media, BEHIND, lists=False)
    good = _disc(media, GOOD, lists=True)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID))
    assert res.returncode == 0, res.stderr
    assert _no_backup(BEHIND) + _found(good, GOOD) in res.stderr, res.stderr
    assert "ENTER or Q" not in res.stderr
    assert "Nobody is here to answer" not in res.stderr
    assert f"repo={good}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], res.stderr


def test_the_tools_folders_copy_read_from_such_a_disc_names_that_disc(
        tmp_path: Path) -> None:
    """Run from the tools folder, the META disc gone: its copy of the set
    was read from the disc that lists none (its label is in
    metadata/.from/).  With no disc in, that disc is named; with the
    other location's disc in, that disc is used and the copy made again
    from it, although its label is lower."""
    tools = tmp_path / "tools"
    recovery = _meta(tools)
    (tools / ".lcsas-tools").write_text("")
    _empty(_set(tools, DOCS_ID, DOCS, tag="behind"))
    (tools / "metadata" / ".from").mkdir()
    (tools / "metadata" / ".from" / DOCS_ID).write_text(BEHIND + "\n")
    (tools / "recovery" / "scripts" / "restore.sh").unlink()
    env = _env(tmp_path, LCSAS_RELOCATED=str(tmp_path / "gone-meta"),
               LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID, STUB_RC="1")

    res = _run(recovery, tmp_path / "out", env)
    assert res.returncode == 1, res.stderr
    assert _no_backup(BEHIND) + NOBODY in res.stderr, res.stderr
    assert not _log(tmp_path)

    good = _disc(tmp_path / "media", GOOD, lists=True)
    res = _run(recovery, tmp_path / "out", env)
    assert res.returncode == 1, res.stderr      # STUB_RC, after the tier ran
    assert _no_backup(BEHIND) + _found(good, GOOD) in res.stderr, res.stderr
    assert f"repo={good}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], res.stderr
    md = tools / "metadata"
    assert sorted(p.name for p in (md / DOCS_ID / "snapshots").iterdir()) == [
        f"snapshots-{GOOD}"]
    assert (md / ".from" / DOCS_ID).read_text().strip() == GOOD


# ── when it is not asked ────────────────────────────────────────────


def test_not_asked_when_the_disc_lists_a_backup(tmp_path: Path) -> None:
    recovery = _bare_meta(tmp_path)
    disc = _disc(tmp_path / "media", BEHIND, lists=True)
    res = _run(recovery, tmp_path / "out", _answered(tmp_path))
    assert res.returncode == 0, res.stderr
    assert "lists no backup" not in res.stderr
    assert "ENTER or Q" not in res.stderr
    assert f"repo={disc}/metadata/{DOCS_ID} " in _runs(tmp_path)[0], res.stderr


@pytest.mark.parametrize("args", [("--snapshot", "abcdef12"), ("--list-snapshots",)])
def test_not_asked_for_a_named_backup_or_for_the_list(
        tmp_path: Path, args: tuple[str, ...]) -> None:
    """--snapshot ID: the person named the backup, and the reader says
    when the set has none that starts with it.  --list-snapshots: the
    list is the answer.  Both reach tier 1."""
    recovery = _bare_meta(tmp_path)
    _disc(tmp_path / "media", BEHIND, lists=False)
    res = _run(recovery, tmp_path / "out", _answered(tmp_path), args=args)
    assert "lists no backup" not in res.stderr, res.stderr
    assert "ENTER or Q" not in res.stderr
    assert _log(tmp_path), res.stderr


@pytest.mark.parametrize("copy", ["meta", "no-label"])
def test_not_asked_for_the_meta_discs_copy_or_a_disc_with_no_label(
        tmp_path: Path, copy: str) -> None:
    """Neither says anything about a location: the restore goes on to
    the reader, as before."""
    recovery = _bare_meta(tmp_path)
    if copy == "meta":
        _empty(_set(tmp_path / "meta", DOCS_ID, DOCS))
    else:
        plain = _data_disc(tmp_path / "media", "PLAIN", None)
        _empty(_set(plain, DOCS_ID, DOCS, tag="plain"))
    res = _run(recovery, tmp_path / "out", _answered(tmp_path))
    assert "lists no backup" not in res.stderr, res.stderr
    assert "ENTER or Q" not in res.stderr
    assert _runs(tmp_path), res.stderr


# ── the older-disc question (#952) and a disc that lists none ───────


def test_the_older_disc_note_names_another_locations_discs(tmp_path: Path) -> None:
    """#1313 item 4: a disc whose list is a part of the copy in hand may
    be an older disc, one a backup was removed from, or one of a location
    that is behind.  The note says the third too."""
    meta, recovery = _single_drive(tmp_path)
    (meta / "metadata" / DOCS_ID / "snapshots" / "snapshots-later").write_text("x")
    disc = _data_disc(tmp_path / "media", BEHIND, BEHIND)
    _set(disc, DOCS_ID, DOCS)            # the same file names as the META copy
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID))
    assert res.returncode == 0, res.stderr
    assert (f"This disc carries 1 backup of '{DOCS}'; the copy from the META "
            "disc knows 2.\n"
            "It may be an older disc, or a newer one from which a backup was removed.\n"
            "Or the backups it lacks are only on another location's discs.\n"
            ) in res.stderr, res.stderr
    assert "lists no backup" not in res.stderr


@pytest.mark.parametrize("answer", ["nobody", "s"])
def test_a_disc_that_lists_none_when_the_meta_disc_knows_a_backup(
        tmp_path: Path, answer: str) -> None:
    """The META disc's copy of the set lists a backup and the disc none.
    #1317: the older-disc question is not asked about such a disc (up to
    rc16 it offered "restore the OLDER backup on this one", and the disc
    has none); the question for another data disc is.  With nobody to
    answer, the run says that the disc lists no backup and ends with 1.
    S is no answer there: the ending says how the META disc's copy is
    reached (a run again, S at the newest data disc question;
    test_restore_sh_left_off_1317.py)."""
    _meta_root, recovery = _single_drive(tmp_path)
    _disc(tmp_path / "media", BEHIND, lists=False)
    if answer == "nobody":
        res = _run(recovery, tmp_path / "out",
                   _env(tmp_path, LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID))
    else:
        res = _run(recovery, tmp_path / "out", _answered(tmp_path), stdin="s\n")
    assert res.returncode == 1, res.stderr
    err = res.stderr
    assert "This disc carries 0 backups" not in err, err
    assert "restore the OLDER backup on this one" not in err, err
    assert "Nobody is here to answer, so this disc" not in err, err
    assert not _log(tmp_path)
    if answer == "nobody":
        assert _no_backup(BEHIND) + NOBODY in err, err
        return
    assert _no_backup(BEHIND) + QUESTION in err, err
    assert "Press ENTER, or type Q then ENTER.\n" in err, err
    assert ("No other data disc after three tries: nothing was restored.\n"
            + NEXT_STEP) in err, err


# ── the questions about the newest data disc ────────────────────────


def test_the_newest_disc_box_says_the_other_locations_disc_may_be_newer(
        tmp_path: Path) -> None:
    """#1313 item 2: label numbers run across the locations, so "the
    highest-numbered one you have" can be a disc of a location that is
    behind.  One sentence in the box, the long form in RESTORE.txt."""
    meta, recovery = _single_drive(tmp_path)
    res = _run(recovery, tmp_path / "out",
               _env(tmp_path, LCSAS_INTERACTIVE="on", LCSAS_RELOCATED=str(meta),
                    LCSAS_PASSWORD=GOOD_PW, LCSAS_BACKUP_SET=DOCS_ID),
               stdin="q\n")
    assert res.returncode == 65, res.stderr
    box = "".join(f"  {line}\n" for line in TWO_LOCATIONS.splitlines())
    assert box in res.stderr, res.stderr
    assert res.stderr.count("With discs from two locations") == 1


def test_the_question_with_a_disc_in_says_it_once(tmp_path: Path) -> None:
    """Before the question, not in it: the four lines of rc14 Q10 stay
    as they are, and a question asked again does not say it again."""
    meta, recovery = _single_drive(tmp_path)
    shelf = tmp_path / "shelf"
    high = _disc(shelf, TINY + "0002", lists=True)
    low = _disc(shelf, TINY + "0001", lists=True)
    _put_in(tmp_path, high)
    s = _session(tmp_path, recovery, LCSAS_RELOCATED=str(meta))
    s.expect("\n" + TWO_LOCATIONS + _highest_question(TINY + "0002"))
    _put_in(tmp_path, low)
    s.send("\n")
    s.expect(_highest_question(TINY + "0001"))
    s.send("\n")
    rc = s.finish()
    assert rc == 0, s.text
    assert s.text.count("With discs from two locations") == 1, s.text
