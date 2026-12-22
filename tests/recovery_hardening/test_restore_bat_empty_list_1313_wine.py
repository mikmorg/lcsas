r"""restore.bat and a data disc that lists no backup of the set, under wine (#1313).

The counterpart of ``test_restore_sh_empty_list_1313.py``, which says
why a disc can list no backup (the discs kept at its location are
behind) and what the script does about it.  Here restore.bat runs under
wine against real backup sets (``test_restore_bat_journey_wine.py``'s
fixtures):

- the disc is named, with the reason, and another data disc asked for,
  in restore.sh's words; another disc put into the one drive is used,
  and the restore goes on from it;
- a disc that lists a backup and is in another drive already is used
  with no question;
- Q stops with 65; the third empty answer in a row with the same disc
  still in ends the run with 1 (cmd cannot tell an empty answer from the
  end of its input);
- nothing is asked when the disc lists a backup.

The question about the disc in the drive also says, once, that with
discs from two locations the other location's highest-numbered disc may
list a newer backup.

Wine's cmd is not real cmd (see test_restore_bat_wine_smoke.py); the
real-Windows runs are the windows-e2e job in CI.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests.recovery_hardening.test_restore_bat_journey_wine import (  # noqa: F401
    LABEL_A,
    LABEL_B,
    RESTORE_BAT,
    WIN_BIN,
    _assert_clean,
    _assert_restored,
    _build_set,
    _catalog,
    _docs,
    _make_read_only,
    _make_writable,
    _map_drive,
    _Run,
    _Set,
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
            f"restore.bat empty-list wine test requires wine "
            f"(present={_WINE_OK}), {RESTORE_BAT} and the Windows programs "
            f"in {WIN_BIN}"
        ),
    ),
]

ASK = "ENTER or Q: "
TWO_LOCATIONS = (
    " With discs from two locations, the other location's highest-numbered\r\n"
    " disc may list a newer backup: see \"THE NEWEST DATA DISC FIRST\" in\r\n"
    " RESTORE_WINDOWS.txt.\r\n")
QUESTION = (
    "\r\n"
    " Take it out and put in another data disc: the highest-numbered one\r\n"
    " kept at another location or, failing that, a lower-numbered one.\r\n"
    " ENTER: another disc is in: look at it.\r\n"
    " Q then ENTER: quit.\r\n"
    + ASK)


def _no_backup(label: str, s: _Set) -> str:
    return (f" The data disc labelled {label} lists no backup of '{s.name_cmd}'.\r\n"
            " When it was made, the discs kept at its location did not hold a\r\n"
            " whole backup of this backup set.  Another data disc may list one.\r\n")


def _found(label: str, drive: str, s: _Set) -> str:
    return (f" Found the data disc labelled {label} in drive {drive}:\r\n"
            f" it lists a backup of '{s.name_cmd}'.\r\n")


def _prefix(request: pytest.FixtureRequest) -> _Wine:
    """The module's wine prefix, with every drive letter empty (the
    journey module's ``fresh``; asked for by name, as test_journeys.py
    does, so that no argument has a fixture's name)."""
    got: _Wine = request.getfixturevalue("fresh")
    return got


class _Discs:
    """The documents set on two discs.  LABEL_B, the highest-numbered,
    is of the location that is behind: it holds no pack of the set and
    lists no backup of it (an empty snapshots\\ folder, as staging leaves
    it).  LABEL_A, of the other location, holds every pack and lists the
    backup.  The META disc was made before the set, so it has no copy to
    compare (the older-disc question is not this test's)."""

    def __init__(self, tmp_path: Path) -> None:
        self.docs = _docs()
        _build_set(tmp_path, self.docs)
        self.meta = tmp_path / "meta"
        _write_meta(self.meta, [])
        catalog = _catalog(tmp_path / "cat.db", [self.docs], None)
        self.good = tmp_path / "disc_a"
        self.behind = tmp_path / "disc_b"
        _write_disc(self.good, LABEL_A, [self.docs], [self.docs], catalog)
        _write_disc(self.behind, LABEL_B, [self.docs], [], catalog)
        listed = self.behind / "metadata" / self.docs.repo_id / "snapshots"
        for f in listed.iterdir():
            f.unlink()
        assert listed.is_dir() and not list(listed.iterdir())
        _make_read_only(self.meta)

    def env(self, tools: str, **extra: str) -> dict[str, str]:
        return {"LCSAS_NO_RELOCATE": "1", "LCSAS_TOOLS_DIR": f"C:\\{tools}",
                "LCSAS_BACKUP_SET": self.docs.repo_id,
                "LCSAS_PASSWORD": self.docs.password, **extra}

    def done(self) -> None:
        _make_writable(self.meta)


def test_the_disc_is_named_and_another_disc_put_in_goes_on(
        request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """One drive.  The highest-numbered disc is in: the question about
    it says what discs from two locations change.  It lists no backup of
    the set: named, with the reason, before the folder and the password.
    The other location's disc goes in, ENTER: it is used, and the files
    are restored from it."""
    prefix = _prefix(request)
    discs = _Discs(tmp_path)
    docs = discs.docs
    try:
        _map_drive(prefix.prefix, "g", discs.meta)
        _map_drive(prefix.prefix, "d", discs.behind)
        run = _Run(prefix, "G:\\restore.bat", discs.env("lcsas tools 1313a"))
        try:
            newest = run.answer("Newest data disc: ", "")
            said = run.expect(ASK)
            _map_drive(prefix.prefix, "d", discs.good)
            run.send("")
            took = run.answer("Restore to which folder?", "C:\\docs-1313a")
            run.expect("Restore complete")
        finally:
            rc = run.finish()
        out = run.text
        print(out)  # the screen, for a reviewer (pytest -s)
        _assert_clean(out)
        assert rc == 0, f"rc={rc}\n{out}"
        assert (TWO_LOCATIONS + "\r\n"
                f" The disc in the drive is {LABEL_B}.\r\n") in newest, newest
        assert out.count("With discs from two locations") == 1, out
        assert _no_backup(LABEL_B, docs) + QUESTION in said, said
        assert "Restore to which folder?" not in said, said
        assert _found(LABEL_A, "D", docs) in took, took
        assert out.count(ASK) == 1, out
        _assert_restored(prefix.drive_c / "docs-1313a", docs, out)
    finally:
        discs.done()


def test_a_disc_that_lists_one_in_another_drive_is_used_with_no_question(
        request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """Two drives: the highest-numbered disc, which lists none, in D:
    and the other location's disc in E:.  The first is named, the second
    used, and nothing is asked."""
    prefix = _prefix(request)
    discs = _Discs(tmp_path)
    docs = discs.docs
    try:
        _map_drive(prefix.prefix, "g", discs.meta)
        _map_drive(prefix.prefix, "d", discs.behind)
        _map_drive(prefix.prefix, "e", discs.good)
        run = _Run(prefix, "G:\\restore.bat",
                   discs.env("lcsas tools 1313b", LCSAS_NEWEST_DISC_PROMPT="0"))
        try:
            seen = run.answer("Restore to which folder?", "C:\\docs-1313b")
            run.expect("Restore complete")
        finally:
            rc = run.finish()
        out = run.text
        _assert_clean(out)
        assert rc == 0, f"rc={rc}\n{out}"
        assert _no_backup(LABEL_B, docs) + _found(LABEL_A, "E", docs) in seen, seen
        assert ASK not in out, out
        _assert_restored(prefix.drive_c / "docs-1313b", docs, out)
    finally:
        discs.done()


@pytest.mark.parametrize("case", ["q", "no-answer"])
def test_q_quits_and_three_empty_answers_end_the_run(
        request: pytest.FixtureRequest, tmp_path: Path, case: str) -> None:
    """Q then ENTER: 65, nothing restored (another answer is asked
    again).  The same disc still in at three empty answers in a row: 1,
    nothing restored, so a run whose input has ended does not ask for
    ever."""
    prefix = _prefix(request)
    discs = _Discs(tmp_path)
    try:
        _map_drive(prefix.prefix, "g", discs.meta)
        _map_drive(prefix.prefix, "d", discs.behind)
        run = _Run(prefix, "G:\\restore.bat",
                   discs.env(f"lcsas tools 1313 {case}",
                             LCSAS_NEWEST_DISC_PROMPT="0"))
        try:
            if case == "q":
                run.answer(ASK, "x")
                run.answer(ASK, "q")
            else:
                for _ in range(3):
                    run.answer(ASK, "")
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        _assert_clean(out)
        assert _no_backup(LABEL_B, discs.docs) + QUESTION in out, out
        assert "Restore to which folder?" not in out, out
        assert "Password: " not in out, out
        if case == "q":
            assert rc == 65, f"rc={rc}\n{out}"
            assert " Press ENTER, or type Q then ENTER.\r\n" in out, out
            assert "Stopped; nothing was restored." in out, out
            assert out.count(ASK) == 2, out
        else:
            assert rc == 1, f"rc={rc}\n{out}"
            assert out.count(f" This is still the disc labelled {LABEL_B}.\r\n") == 2, out
            assert (" No other data disc after three tries: nothing was "
                    "restored.\r\n") in out, out
            assert out.count(ASK) == 3, out
    finally:
        discs.done()


def test_not_asked_when_the_disc_lists_a_backup(
        request: pytest.FixtureRequest, tmp_path: Path) -> None:
    prefix = _prefix(request)
    discs = _Discs(tmp_path)
    try:
        _map_drive(prefix.prefix, "g", discs.meta)
        _map_drive(prefix.prefix, "d", discs.good)
        run = _Run(prefix, "G:\\restore.bat",
                   discs.env("lcsas tools 1313c", LCSAS_NEWEST_DISC_PROMPT="0"))
        try:
            run.answer("Restore to which folder?", "q")
            run.expect("Press any key")
        finally:
            rc = run.finish()
        out = run.text
        _assert_clean(out)
        assert rc == 65, f"rc={rc}\n{out}"
        assert "lists no backup" not in out, out
        assert ASK not in out, out
    finally:
        discs.done()
