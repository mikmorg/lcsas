"""restore.sh and a disc that is older, or of another archive (#952).

An archive burned in two sessions (``tests/contract/journeys.py``'s
``build_sessions``: real rustic, the owner's own commands): the first
data disc knows one backup, the second disc and the META disc two.

- A data disc whose snapshot list is a strict subset of the copy in
  hand (the META disc's) is no longer used without a word: a person is
  asked (S keeps the copy); with nobody to answer the disc is used, and
  a note says so.
- At that question no key has two meanings (#1002): ENTER looks again
  (the same disc still in is said, and the question asked again), O
  restores the disc's older backup and the restore says so before it
  starts and in its closing banner (a resumed run too), S keeps the
  copy in hand and its line says which copy that is.
- A data disc none of whose backup sets is this archive's is refused:
  its sets are not listed, its catalog not taken.  With a META disc that
  carries no sets, the first data disc accepted defines the archive.

The questions run through a pipe with ``LCSAS_INTERACTIVE=on`` (so
``make shell-coverage`` traces them); the journeys in
``tests/contract/journeys.py`` run the same under a terminal, both
scripts.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.contract.journeys import (
    FIRST,
    SESSIONS,
    Archive,
    build_sessions,
    writable,
)

pytestmark = [pytest.mark.integration, pytest.mark.requires_rustic,
              pytest.mark.requires_xorriso]

DOC = "documents"


@pytest.fixture(scope="module")
def archive(tmp_path_factory: pytest.TempPathFactory):
    work = tmp_path_factory.mktemp("sessions")
    built = build_sessions(SESSIONS["two sessions, another archive's disc"], work)
    runnable_in_place(built.meta)
    yield built
    for d in (built.meta, *built.discs.values(), *built.foreign.values()):
        writable(d)


def runnable_in_place(meta: Path) -> None:
    """The META disc's programs executable, as on a mounted disc: the
    journeys' folders drop every x bit, and these runs do not relocate
    (which copies the programs and sets it)."""
    for f in (meta / "recovery" / "bin").rglob("*"):
        if f.is_file():
            f.chmod(0o555)


def _run(archive: Archive, tmp: Path, discs: list[Path], *, stdin: str = "",
         interactive: str = "on", meta: Path | None = None,
         env: dict[str, str] | None = None, password: str | None = None,
         resume: bool = False,
         relocate: bool = False) -> subprocess.CompletedProcess[str]:
    """``restore.sh`` from the META disc with ``discs`` in reach; with
    ``resume``, the ``resume.sh`` an earlier run in ``tmp`` left.  With
    ``relocate`` the script copies itself and the META disc's copies of
    the sets into the tools folder first, as a run off a disc does (the
    copy runs under /bin/sh, so it adds nothing to make shell-coverage):
    for the runs whose tools folder a later run carries on from."""
    mnt = tmp / "mnt"
    if mnt.exists():
        shutil.rmtree(mnt)
    mnt.mkdir()
    for d in discs:
        os.symlink(d, mnt / d.name)
    for sub in ("home", "tmp"):
        (tmp / sub).mkdir(exist_ok=True)
    pw = tmp / "pw.txt"
    pw.write_text(archive.sets[DOC].password if password is None else password)
    meta = meta or archive.meta
    if resume:
        cmd = ["sh", str(tmp / "tools" / "resume.sh"), "--password-file", str(pw)]
    else:
        cmd = ["sh", str(meta / "restore.sh"), "--password-file", str(pw),
               "--restore-folder", str(tmp / "out")]
    full = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp / "home"),
        "TMPDIR": str(tmp / "tmp"),
        "LCSAS_MOUNT_DIRS": str(mnt),
        # In place, not relocated: the copy that relocation starts runs
        # under /bin/sh, which make shell-coverage cannot trace.
        "LCSAS_NO_RELOCATE": "1",
        "LCSAS_TOOLS_DIR": str(tmp / "tools"),
        "LCSAS_NEWEST_DISC_PROMPT": "0",
        "LCSAS_ANOTHER_SET": "0",
        "LCSAS_INTERACTIVE": interactive,
        "LCSAS_ALLOW_TMPFS_RESTORE_FOLDER": "1",
        **(env or {}),
    }
    if relocate:
        del full["LCSAS_NO_RELOCATE"]
        full["LCSAS_META_DISC"] = str(meta)
    return subprocess.run(
        cmd, input=stdin, capture_output=True, text=True, env=full, timeout=300,
    )


#: #1002: the older-disc question, when the copy in hand is the META disc's;
#: its S line warns that the copy may name a backup on no disc (#1229).
QUESTION = (
    "\nIf you have a newer data disc, or the highest-numbered disc kept at\n"
    "another location, put it in now.\n"
    "ENTER: I put in another disc: look again.\n"
    "O then ENTER: I have neither: restore the OLDER backup on this one.\n"
    "S then ENTER: use the copy from the META disc.\n"
    "  The META disc's copy may name a backup that is on no disc.\n"
    "Q then ENTER: quit.\n"
    "ENTER, O, S or Q: ")
#: #1002: said before the restore starts, after O.
OLDER_BEFORE = ("You chose an older disc.  The backup restored next is the newest "
                "on THIS\ndisc; a newer data disc, or the highest-numbered disc "
                "kept at another\nlocation, may hold a newer one.\n")


def _older_banner(label: str) -> str:
    """#1002: the line the closing banner gains after O."""
    return (f" This was an OLDER backup (disc {label}).  If you find\n"
            " a data disc with a later label, or the discs kept at another\n"
            " location, run the restore again with them.\n")


def _shas(folder: Path) -> set[str]:
    return {hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*") if p.is_file()}


def _oldest(archive: Archive) -> Path:
    return archive.disc("oldest")


def test_older_disc_with_nobody_to_answer_is_used_and_said(
        archive: Archive, tmp_path: Path) -> None:
    res = _run(archive, tmp_path, [_oldest(archive)], interactive="off")
    assert res.returncode == 0, res.stderr[-3000:]
    assert ("This disc carries 1 backup of 'documents'; the copy from the "
            "META disc knows 2.") in res.stderr
    # #1313: or a disc of a location whose discs are behind.
    assert ("It may be an older disc, or a newer one from which a backup was removed.\n"
            "Or the backups it lacks are only on another location's discs.\n"
            "Nobody is here to answer, so this disc") in res.stderr
    assert set(archive.sets[FIRST.format(DOC)].manifest.values()) <= _shas(tmp_path / "out")
    # #1002: no question, and nobody chose: the lines after O are not said.
    assert "ENTER, O, S or Q" not in res.stderr
    assert "You chose an older disc" not in res.stderr
    assert "This was an OLDER backup" not in res.stderr


def test_older_disc_s_keeps_the_meta_discs_copy(archive: Archive, tmp_path: Path) -> None:
    """S: the set's copy used is the META disc's, not the disc's.  The
    restore then needs the newer disc, which is not here, so the run is
    stopped at the disc question (input ended)."""
    res = _run(archive, tmp_path, [_oldest(archive)], stdin="s\n")
    assert QUESTION in res.stderr, res.stderr[-3000:]
    assert "Using that copy" in res.stderr
    assert "You chose an older disc" not in res.stderr
    repo_id = archive.sets[DOC].repo_id
    assert (f"using backup set folder {archive.meta}/metadata/{repo_id}"
            in res.stderr), res.stderr[-3000:]
    # Kept for the next set and a resumed run.
    assert res.returncode != 0
    kept = tmp_path / "tools" / "metadata" / ".kept-sets"
    assert kept.read_text().split() == [repo_id]


def test_older_disc_q_stops(archive: Archive, tmp_path: Path) -> None:
    res = _run(archive, tmp_path, [_oldest(archive)], stdin="x\nq\n")
    assert res.returncode == 65, res.stderr[-3000:]
    assert "Press ENTER, or type O, S or Q, then ENTER." in res.stderr


def test_older_disc_enter_looks_again_and_o_restores_the_older_backup(
        archive: Archive, tmp_path: Path) -> None:
    """#1002: ENTER meant both "I put in a newer disc" and "use this
    one", and nothing after it said an older backup was restored.  Now
    ENTER with the same disc still in says so and asks again; O restores
    the disc's backup, and the restore says so before it starts and in
    its closing banner."""
    oldest = _oldest(archive)
    res = _run(archive, tmp_path, [oldest], stdin="\no\n")
    err = res.stderr
    assert res.returncode == 0, err[-3000:]
    assert err.count(QUESTION) == 2, err[-3000:]
    assert (f"No newer data disc found: this is still the disc labelled "
            f"{oldest.name}.\n") in err
    assert set(archive.sets[FIRST.format(DOC)].manifest.values()) <= _shas(tmp_path / "out")
    # Before the reader's own line, and inside the closing banner.
    before = err.index(OLDER_BEFORE)
    assert before < err.index("Restoring the backup of "), err[-3000:]
    banner = err.index(" Restore complete.  ")
    assert err.index(_older_banner(oldest.name)) > banner, err[-3000:]
    # The end of a run after a complete restore (item 6).
    assert err.rstrip().endswith(
        "The restore is finished.  You may take the disc out of the drive.\n"
        f"The tools folder ({tmp_path / 'tools'}) was removed."), err[-1500:]
    assert not (tmp_path / "tools").exists()


def test_older_disc_enter_then_the_end_of_the_input_uses_the_disc(
        archive: Archive, tmp_path: Path) -> None:
    """ENTER with the same disc still in asks again; the input then
    ends, which counts as more ENTERs, as restore.bat reads it (#1029
    item 7): the third in a row uses the disc, as O does, and says so,
    before the restore and in its closing banner."""
    oldest = _oldest(archive)
    res = _run(archive, tmp_path, [oldest], stdin="\n")
    err = res.stderr
    assert res.returncode == 0, err[-3000:]
    assert err.count(QUESTION) == 3, err[-3000:]
    assert err.count("No newer data disc found: this is still the disc") == 2
    assert ("No other disc after three tries, so the OLDER backup on this disc\n"
            f"({oldest.name}) is used.\n") in err, err[-3000:]
    assert set(archive.sets[FIRST.format(DOC)].manifest.values()) <= _shas(tmp_path / "out")
    assert OLDER_BEFORE in err
    assert _older_banner(oldest.name) in err


def test_older_disc_enter_three_times_uses_its_older_backup(
        archive: Archive, tmp_path: Path) -> None:
    """#1029 item 7: restore.sh asked for as long as ENTER was pressed;
    restore.bat used the disc at the third.  Both now use it at the
    third ENTER in a row with the same disc still in; an answer that is
    not a key starts the count again."""
    oldest = _oldest(archive)
    res = _run(archive, tmp_path, [oldest], stdin="\n\nx\n\n\n\n")
    err = res.stderr
    assert res.returncode == 0, err[-3000:]
    assert err.count(QUESTION) == 6, err[-3000:]
    assert err.count("No newer data disc found: this is still the disc") == 4
    assert err.count("No other disc after three tries") == 1
    assert OLDER_BEFORE in err and _older_banner(oldest.name) in err
    # (The disc taken out and five ENTERs with none in: the journey
    # "older disc at the question, taken out and none put in", both
    # scripts under a terminal.)


def test_older_disc_enter_after_a_newer_disc_goes_on_with_it(
        archive: Archive, tmp_path: Path) -> None:
    """ENTER after a swap: the newer disc is looked at, knows as many
    backups as the copy in hand, and the newest backup is restored with
    no word of an older one.  The drive is a link that is repointed once
    the question is on the screen, then ENTER is typed (the journeys do
    the same under a pty)."""
    import time

    oldest, newest = _oldest(archive), archive.disc("newest")
    mnt = tmp_path / "mnt"
    mnt.mkdir()
    drive = mnt / "drive"
    os.symlink(oldest, drive)
    for sub in ("home", "tmp"):
        (tmp_path / sub).mkdir()
    pw = tmp_path / "pw.txt"
    pw.write_text(archive.sets[DOC].password)
    env = {
        "PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path / "tmp"), "LCSAS_MOUNT_DIRS": str(mnt),
        "LCSAS_NO_RELOCATE": "1", "LCSAS_TOOLS_DIR": str(tmp_path / "tools"),
        "LCSAS_NEWEST_DISC_PROMPT": "0", "LCSAS_ANOTHER_SET": "0",
        "LCSAS_INTERACTIVE": "on", "LCSAS_ALLOW_TMPFS_RESTORE_FOLDER": "1",
    }
    shell = "sh"
    trace = os.environ.get("LCSAS_SHELL_TRACE")
    if trace and os.environ.get("LCSAS_TRACE_VIA_BASH"):
        # make shell-coverage: Popen is not rewritten as subprocess.run is.
        shell, env["LCSAS_SHELL_TRACE"] = "bash", trace
    err_file = tmp_path / "stderr.txt"
    with open(err_file, "w") as err_out:
        proc = subprocess.Popen(
            [shell, str(archive.meta / "restore.sh"), "--password-file", str(pw),
             "--restore-folder", str(tmp_path / "out")],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=err_out, text=True)
        try:
            deadline = time.monotonic() + 120
            while "ENTER, O, S or Q: " not in err_file.read_text():
                assert time.monotonic() < deadline, err_file.read_text()[-3000:]
                assert proc.poll() is None, err_file.read_text()[-3000:]
                time.sleep(0.1)
            # The swap, then ENTER.
            os.unlink(drive)
            os.symlink(newest, drive)
            assert proc.stdin is not None
            proc.stdin.write("\n")
            proc.stdin.close()
            assert proc.wait(timeout=300) == 0, err_file.read_text()[-3000:]
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    err = err_file.read_text()
    assert err.count(QUESTION) == 1, err[-3000:]
    assert "No newer data disc found" not in err
    assert "You chose an older disc" not in err and "This was an OLDER backup" not in err
    assert set(archive.sets[DOC].manifest.values()) <= _shas(tmp_path / "out")


def test_older_disc_o_is_still_said_when_the_restore_is_carried_on(
        archive: Archive, tmp_path: Path) -> None:
    """#1002: O, then the run stops at the password (the file's is
    wrong; Q).  The tools folder stays, and the stop text names it and
    says what the next run asks for.  resume.sh skips the older-disc
    question, and still says that the backup is an older one."""
    oldest = _oldest(archive)
    tools = tmp_path / "tools"
    res = _run(archive, tmp_path, [oldest], stdin="o\nq\n", password="not-it",
               relocate=True)
    assert res.returncode == 77, res.stderr[-3000:]
    repo_id = archive.sets[DOC].repo_id
    assert (tools / "metadata" / ".older-sets").read_text() == f"{repo_id}\t{oldest.name}\n"
    assert ("It asks for the password again.  When everything is restored you may\n"
            f"delete the tools folder {tools} (not your restored files).\n") in res.stderr
    assert "Delete that folder" not in res.stderr
    assert "The restore is finished" not in res.stderr

    res = _run(archive, tmp_path, [oldest], resume=True)
    err = res.stderr
    assert res.returncode == 0, err[-3000:]
    assert "ENTER, O, S or Q" not in err
    assert OLDER_BEFORE in err, err[-3000:]
    assert _older_banner(oldest.name) in err, err[-3000:]
    assert set(archive.sets[FIRST.format(DOC)].manifest.values()) <= _shas(tmp_path / "out")
    assert f"The tools folder ({tools}) was removed." in err


def test_older_disc_o_is_not_said_once_a_newer_disc_has_been_read(
        archive: Archive, tmp_path: Path) -> None:
    """The O mark names the disc.  A later run that reads a newer disc
    restores the newest backup, and says nothing of an older one."""
    oldest, newest = _oldest(archive), archive.disc("newest")
    res = _run(archive, tmp_path, [oldest], stdin="o\nq\n", password="not-it",
               relocate=True)
    assert res.returncode == 77, res.stderr[-3000:]
    res = _run(archive, tmp_path, [oldest, newest], relocate=True)
    assert res.returncode == 0, res.stderr[-3000:]
    assert "You chose an older disc" not in res.stderr
    assert "This was an OLDER backup" not in res.stderr
    assert set(archive.sets[DOC].manifest.values()) <= _shas(tmp_path / "out")


def test_older_disc_s_names_the_copy_it_keeps(archive: Archive, tmp_path: Path) -> None:
    """#1002: S keeps the copy in hand, which is not always the META
    disc's.  A first run read the newest disc (two backups) and stopped
    at the password; then a disc with a LATER label that knows one backup
    is put in (the other case the question names: a newer disc from which
    a backup was removed).  The S line names the copy as the lines above
    it do: the one read from the first run's disc."""
    newest = archive.disc("newest")
    res = _run(archive, tmp_path, [newest], stdin="q\n", password="not-it",
               relocate=True)
    assert res.returncode == 77, res.stderr[-3000:]
    later = tmp_path / "discs" / (newest.name[:-4] + "0009")
    shutil.copytree(_oldest(archive), later, symlinks=True)
    writable(later)
    for name in ("VOLUME_INFO.txt", "volume_info.json"):
        f = later / name
        f.write_text(f.read_text().replace(_oldest(archive).name, later.name))
    res = _run(archive, tmp_path, [later], stdin="s\n", relocate=True)
    err = res.stderr
    assert (f"This disc carries 1 backup of 'documents'; the copy read from the "
            f"disc labelled {newest.name} knows 2.\n") in err, err[-3000:]
    assert ("O then ENTER: I have neither: restore the OLDER backup on this one.\n"
            f"S then ENTER: use the copy read from the disc labelled {newest.name}.\n"
            "Q then ENTER: quit.\n"
            "ENTER, O, S or Q: ") in err, err[-3000:]
    assert "use the copy from the META disc" not in err
    assert "Using that copy" in err
    repo_id = archive.sets[DOC].repo_id
    assert (tmp_path / "tools" / "metadata" / ".kept-sets").read_text().split() == [repo_id]


def test_a_disc_of_another_archive_is_refused(archive: Archive, tmp_path: Path) -> None:
    foreign = archive.disc("foreign")
    res = _run(archive, tmp_path, [*archive.discs.values(), foreign], interactive="off",
               env={"LCSAS_BACKUP_SET": "photos"})
    assert res.returncode == 1, res.stderr[-3000:]
    assert f"The disc labelled {foreign.name} belongs to a" in res.stderr
    (listed,) = [ln for ln in res.stderr.splitlines() if "not among" in ln]
    assert listed.endswith(f"backup sets: documents (id {archive.sets[DOC].repo_id})")
    # Its catalog is not taken either.
    assert f"using catalog {tmp_path / 'mnt' / foreign.name}" not in res.stderr


def test_a_meta_disc_with_no_sets_takes_them_from_the_first_data_disc(
        archive: Archive, tmp_path: Path) -> None:
    meta = tmp_path / "meta" / "LCSAS_META"
    shutil.copytree(archive.meta, meta, symlinks=True)
    writable(meta)
    shutil.rmtree(meta / "metadata")
    runnable_in_place(meta)  # writable() took the x bits off
    foreign = archive.disc("foreign")
    res = _run(archive, tmp_path, [*archive.discs.values(), foreign], interactive="off",
               meta=meta)
    assert res.returncode == 0, res.stderr[-3000:]
    assert f"The disc labelled {foreign.name} belongs to a" in res.stderr
    assert "Several backup sets" not in res.stderr
    assert set(archive.sets[DOC].manifest.values()) <= _shas(tmp_path / "out")
