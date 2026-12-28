r"""restore.bat's tier 2 on LCSAS discs, the small junction version (#1231).

Owner decision 3 on #1231: restore.bat runs rustic-static.exe for a
backup set read from the discs only when ONE place already holds every
pack of the set's pack list (metadata\<id>\LCSAS_PACKS.txt, first line
"# lcsas-pack-list 1 complete=yes"): the pack cache, or one data disc in
a drive.  It then puts the set together in <tools>\tier2-repo\<id>, data\
there a junction (mklink /J) to that place's data\, runs rustic-static
with --no-cache, and removes the junction by itself (rmdir with no /s).
It copies no pack and asks for no disc: a set spread over several discs
with no full pack cache has no tier 2 on Windows, and the script says so.

Each run here is restore.bat under wine with the stub .exe of the
script contract (tests/contract/script_contract.py) as lcsas-restore.exe
and rustic-static.exe.  The stub rustic-static.exe opens a pack under
its --repository while it runs (its .probe file) and says
STUB_PROBE_OK when it can: proof that it read through the junction.
Its arguments go to rustic-static.argv.  The runs do not relocate
(LCSAS_NO_RELOCATE=1: wine cannot end a batch at (goto)), so the tools
folder is C:\lcsas-tools-N\in-place, which the script deletes with
rmdir /s at the end: the junction must be gone by then, and the place
it pointed to must still hold every pack.  One test runs the relocated
copy instead, started as the relaunch line starts it (LCSAS_RELOCATED),
and then the rest of that line, which deletes the tools folder.

The tests that need a junction skip when wine's cmd makes none (a
module probe runs mklink /J by itself first): wine 10 (the lab's) says
"Failed to open" for the link it has just made, and so does CI's
wine 9, so only windows-e2e's tier-2 junction leg shows them (#1253).
The others need wine and a Windows C compiler for the stub (mingw or
zig), as the script contract does.
Every wine command runs in the prefix's drive_c, a folder wine can
open as its working directory.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from lcsas.staging.metadata import render_pack_list
from tests.contract.script_contract import (
    NEXT_TIER_RAN,
    NoStub,
    WineRig,
    _bat_place,
    build_stub_exe,
)
from tests.recovery_hardening._wine_helpers import (
    stop_and_remove_prefix,
    stop_wineserver,
)
from tests.recovery_hardening.test_restore_bat_wine_smoke import (
    _harden_prefix_drives,
    _init_prefix,
    _map_drive,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_BAT = REPO_ROOT / "recovery" / "scripts" / "restore.bat"
TRIPLE = "x86_64-pc-windows-gnu"
SET = "alpha"
PASSWORD = "pw"
LABEL_A = "LCSAS_TEST_2026_0001"
LABEL_B = "LCSAS_TEST_2026_0002"
#: Four invented packs (their names are their SHA-256, as on a disc).
PACK_DATA = tuple(f"pack {n} of set alpha\n".encode() * 50 for n in range(4))
PACKS = tuple(hashlib.sha256(d).hexdigest() for d in PACK_DATA)
MARK_NO = "# lcsas-pack-list 1 complete=no"
PROBE_OK = "STUB_PROBE_OK"
SPREAD = "On Windows a backup set spread over several data discs,"
CANNOT = "rustic-static.exe cannot restore this backup set either"

pytestmark = pytest.mark.integration


# ── The rig: a wine prefix, the stub, whether junctions work ─────────


@dataclass
class _Rig:
    wine: WineRig
    #: None when wine's cmd makes a junction to another drive letter that
    #: reads through; else why not (the junction tests skip).
    no_junction: str | None
    #: None when a plain rmdir removes such a junction and leaves what it
    #: points to; else why not (the "tier2-repo is gone" checks xfail;
    #: the "nothing was deleted through it" checks never do).
    no_unlink: str | None


def _junction_probe(rig: WineRig, base: Path) -> tuple[str | None, str | None]:
    """Make a junction with wine's cmd, by itself, from C: to a mapped
    drive letter, as restore.bat does; read a file through it; remove it
    with a plain rmdir.  (no_junction, no_unlink): None for what works,
    else what happened."""
    target = base / "junction-target"
    (target / "data").mkdir(parents=True, exist_ok=True)
    (target / "data" / "canary.txt").write_text("canary\n")
    _map_drive(rig.prefix, "p", target)
    link_host = rig.prefix / "drive_c" / "junction-probe" / "link"
    link_host.parent.mkdir(parents=True, exist_ok=True)
    try:
        made = subprocess.run(
            ["wine", "cmd", "/c",
             r"mklink /J C:\junction-probe\link P:\data >nul"
             r" & if exist C:\junction-probe\link\canary.txt echo JUNCTION_OK"],
            env=rig.env, cwd=rig.prefix / "drive_c", capture_output=True, text=True,
            errors="replace", timeout=120)
        if "JUNCTION_OK" not in made.stdout:
            return ("wine's cmd made no junction to another drive that reads "
                    f"through (mklink /J, exit {made.returncode}): "
                    f"{(made.stdout + made.stderr).strip()[:300]}"), None
        gone = subprocess.run(
            ["wine", "cmd", "/c",
             r"rmdir C:\junction-probe\link"
             r" & if not exist C:\junction-probe\link\ echo UNLINK_OK"],
            env=rig.env, cwd=rig.prefix / "drive_c", capture_output=True, text=True,
            errors="replace", timeout=120)
        if not (target / "data" / "canary.txt").is_file():
            # Never xfail this: a plain rmdir went through the junction.
            pytest.fail("wine's rmdir (no /s) deleted what a junction points to")
        if "UNLINK_OK" not in gone.stdout or os.path.lexists(link_host):
            return None, ("wine's cmd cannot remove a junction with a plain rmdir: "
                          f"{(gone.stdout + gone.stderr).strip()[:300]}")
        return None, None
    finally:
        _harden_prefix_drives(rig.prefix)


@pytest.fixture(scope="module")
def rig(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Rig]:
    """One wine prefix and one stub .exe for the module."""
    if not shutil.which("wine"):
        pytest.skip("restore.bat's tier 2 runs need wine")
    base = tmp_path_factory.mktemp("bat-tier2")
    try:
        stub = build_stub_exe(base / "stub" / "stub.exe")
    except NoStub as exc:
        pytest.skip(str(exc))
    # The same bounded wineboot probe as the other restore.bat suites
    # (#390): a wedged wineboot skips, it does not grind.
    with tempfile.TemporaryDirectory() as probe:
        env = {**os.environ, "WINEDEBUG": "-all", "WINEPREFIX": probe,
               "DISPLAY": ""}
        try:
            subprocess.run(["wine", "wineboot", "--init"], env=env,
                           capture_output=True, timeout=90)
        except subprocess.TimeoutExpired:
            pytest.skip("wineboot did not initialise a prefix within 90s (#390)")
        except OSError:
            pytest.skip("wine is not runnable on this host")
        finally:
            stop_wineserver(probe)
    prefix = base / "wineprefix"
    wine = WineRig(prefix=prefix, env=_init_prefix(prefix), stub=stub)
    try:
        no_junction, no_unlink = _junction_probe(wine, base)
        yield _Rig(wine=wine, no_junction=no_junction, no_unlink=no_unlink)
    finally:
        stop_and_remove_prefix(prefix)


def _needs_junction(rig: _Rig) -> None:
    if rig.no_junction:
        pytest.skip(rig.no_junction)


# ── The discs ───────────────────────────────────────────────────────


def _set_folder(folder: Path, key: str) -> None:
    """A backup set's metadata as a disc holds it: config, keys\\,
    index\\, snapshots\\ (one invented file each)."""
    (folder / "keys").mkdir(parents=True, exist_ok=True)
    (folder / "keys" / key).write_text("key\n")
    (folder / "index").mkdir(exist_ok=True)
    (folder / "index" / "i1").write_text("index\n")
    (folder / "snapshots").mkdir(exist_ok=True)
    (folder / "snapshots" / "s1").write_text("snapshot\n")
    (folder / "config").write_text("config\n")


def _list(complete: bool = True, packs: tuple[str, ...] = PACKS) -> str:
    """LCSAS_PACKS.txt as the stage writes it (every pack on LABEL_A)."""
    return render_pack_list(
        {p: (len(PACK_DATA[PACKS.index(p)]), [LABEL_A]) for p in packs},
        complete=complete)


def _write_list(folder: Path, text: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "LCSAS_PACKS.txt").write_text(text, newline="\n")


def _put_packs(root: Path, which: tuple[int, ...]) -> None:
    """data\\<xx>\\<sha256> under ``root``, as on a disc and in the cache."""
    for n in which:
        dst = root / "data" / PACKS[n][:2]
        dst.mkdir(parents=True, exist_ok=True)
        (dst / PACKS[n]).write_bytes(PACK_DATA[n])


def _data_disc(path: Path, which: tuple[int, ...]) -> Path:
    """A data disc in a drive: data\\ with the packs ``which``, and a
    metadata\\ folder (restore.bat takes a drive with both for one)."""
    _put_packs(path, which)
    (path / "metadata").mkdir(parents=True, exist_ok=True)
    return path


def _packs_intact(root: Path, which: tuple[int, ...]) -> list[str]:
    """The packs ``which`` that are no longer under ``root``, as written."""
    gone = []
    for n in which:
        f = root / "data" / PACKS[n][:2] / PACKS[n]
        if not f.is_file() or f.read_bytes() != PACK_DATA[n]:
            gone.append(PACKS[n])
    return gone


@dataclass
class _Meta:
    root: Path
    bindir: Path
    repo: Path


def _meta(work: Path, rig: _Rig, *, tier1_rc: int | None, t2_rc: int = 0,
          probe: str | None = None) -> _Meta:
    """The META disc: restore.bat, the set alpha (no pack list, as on a
    META disc), the stub as rustic-static.exe (exit ``t2_rc``, says
    NEXT_TIER_RAN, probes ``probe`` under its --repository, the first
    pack by default) and, unless ``tier1_rc`` is None, the stub as
    lcsas-restore.exe exiting with it."""
    root = work / "meta"
    scripts = root / "recovery" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(RESTORE_BAT, scripts / "restore.bat")
    bindir = root / "recovery" / "bin" / TRIPLE
    bindir.mkdir(parents=True)
    _bat_place(rig.wine.stub, bindir / "rustic-static.exe", t2_rc, (NEXT_TIER_RAN,))
    (bindir / "rustic-static.probe").write_text(
        (probe or f"data\\{PACKS[0][:2]}\\{PACKS[0]}") + "\n")
    if tier1_rc is not None:
        _bat_place(rig.wine.stub, bindir / "lcsas-restore.exe", tier1_rc)
    repo = root / "metadata" / SET
    _set_folder(repo, "k-meta")
    return _Meta(root=root, bindir=bindir, repo=repo)


@dataclass
class _Ran:
    rc: int
    out: str
    tools: Path
    argv: list[list[str]]


def _wine_cmd(argv: list[str], env: dict[str, str], cwd: Path,
              folder: str, password: str | None) -> tuple[int, str]:
    """Run it; return the exit code and what it said.  The password is
    sent only once its prompt is out: wine's ``set /p`` takes everything
    that is in the pipe as one answer."""
    if password is None:
        res = subprocess.run(argv, input=folder, env=env, cwd=cwd,
                             capture_output=True, text=True, errors="replace",
                             timeout=180)
        return res.returncode, res.stdout + res.stderr
    proc = subprocess.Popen(argv, env=env, cwd=cwd, bufsize=0,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    assert proc.stdin is not None and proc.stdout is not None
    stop = threading.Timer(180, proc.kill)
    stop.start()
    try:
        proc.stdin.write(folder.encode())
        seen = b""
        while b"Password: " not in seen:
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                break
            seen += chunk
        rest, _ = proc.communicate(password.encode())
    finally:
        stop.cancel()
    out = (seen + rest).decode("utf-8", "replace").replace("\r\n", "\n")
    return proc.returncode, out


def _run(rig: _Rig, meta: _Meta, drives: dict[str, Path],
         env_extra: dict[str, str] | None = None, *,
         args: tuple[str, ...] = (), tools_name: str | None = None,
         type_password: bool = False) -> _Ran:
    """restore.bat from E: (the META disc), the other drives mapped, the
    folder question answered E:\\restored, as the script contract runs it.
    ``type_password``: at the prompt, not in LCSAS_PASSWORD."""
    wine = rig.wine
    _harden_prefix_drives(wine.prefix)
    _map_drive(wine.prefix, "e", meta.root)
    for letter, path in drives.items():
        _map_drive(wine.prefix, letter, path)
    wine.runs += 1
    name = tools_name or f"lcsas-tools-t2-{wine.runs}"
    env = {
        **wine.env,
        "LCSAS_NO_RELOCATE": "1",
        "LCSAS_PLATFORM": TRIPLE,
        "LCSAS_NEWEST_DISC_PROMPT": "0",
        "LCSAS_TOOLS_DIR": f"C:\\{name}",
        "LCSAS_BACKUP_SET": SET,
        "LCSAS_PASSWORD": PASSWORD,
        "LCSAS_INTERACTIVE": "off",
        "LCSAS_SKIP_SPACE_CHECK": "1",
    }
    for var in ("LCSAS_PASSWORD_FILE", "LCSAS_SHARES_DIR", "LCSAS_ANOTHER_SET",
                "LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER", "LCSAS_PACK_CACHE_DIR",
                "LCSAS_TIER_FALLBACK", "LCSAS_RELOCATED"):
        env.pop(var, None)
    if type_password:
        env.pop("LCSAS_PASSWORD")
    env.update(env_extra or {})
    rc, out = _wine_cmd(
        ["wine", "cmd", "/c", "E:\\recovery\\scripts\\restore.bat", *args],
        env, wine.prefix / "drive_c", "E:\\restored\n",
        PASSWORD + "\n" if type_password else None)
    argv_file = meta.bindir / "rustic-static.argv"
    calls: list[list[str]] = []
    if argv_file.is_file():
        call: list[str] = []
        for line in argv_file.read_text(errors="replace").splitlines():
            if line == "--":
                calls.append(call)
                call = []
            else:
                call.append(line)
    return _Ran(rc=rc, out=out, tools=wine.prefix / "drive_c" / name, argv=calls)


def _no_tier2_folder(ran: _Ran) -> list[Path]:
    """Every tier2-repo folder left under the tools folder."""
    if not ran.tools.exists():
        return []
    return list(ran.tools.rglob("tier2-repo"))


def _tier2_folder_gone(rig: _Rig, ran: _Ran) -> None:
    """The junction and tier2-repo are gone.  Where wine's rmdir cannot
    remove a junction (the module probe), the script must have kept
    them, and the tools folder with them: an xfail then, never a pass."""
    left = _no_tier2_folder(ran)
    if rig.no_unlink:
        if left:
            pytest.xfail(rig.no_unlink)
        pytest.fail("tier2-repo is gone although the probe said wine's rmdir "
                    f"cannot remove a junction ({rig.no_unlink})")
    assert left == [], f"tier2-repo left: {left}\n{ran.out}"


def _ran_through_the_junction(ran: _Ran) -> None:
    out = ran.out
    assert "[tier 2] running" in out, out
    assert PROBE_OK in out, f"rustic-static could not read a pack through the junction\n{out}"
    assert NEXT_TIER_RAN in out, out
    assert ran.rc == 0, f"rc={ran.rc}\n{out}"
    assert "Restore complete." in out, out
    assert len(ran.argv) == 1, ran.argv
    args = ran.argv[0]
    assert "--no-cache" in args, args
    repo = args[args.index("--repository") + 1]
    assert repo.lower().endswith(f"\\in-place\\tier2-repo\\{SET}"), repo
    assert args[args.index("--no-cache") + 1:args.index("--no-cache") + 3] == [
        "restore", "latest"], args


# ── The tests ───────────────────────────────────────────────────────


def test_one_disc_holds_the_set_and_tier1_is_missing(rig: _Rig, tmp_path: Path) -> None:
    """lcsas-restore.exe missing (antivirus), the set's pack list complete,
    and the one data disc in a drive holds every pack: rustic-static.exe
    restores the set from that disc through the junction (it said exit
    64 before rc16).  Afterwards the junction is gone and the disc still
    holds every pack: the end of the run deleted in-place\\ with rmdir /s."""
    _needs_junction(rig)
    meta = _meta(tmp_path, rig, tier1_rc=None)
    _write_list(meta.repo, _list())
    disc = _data_disc(tmp_path / "disc_f", (0, 1, 2, 3))
    ran = _run(rig, meta, {"f": disc})
    out = ran.out
    assert "lcsas-restore.exe is missing, so rustic-static.exe restores this" in out, out
    assert "every pack it needs is in F:\\data." in out, out
    assert "[tier 2] reading the packs in F:\\data" in out, out
    assert "the restore program is missing" not in out, out
    _ran_through_the_junction(ran)
    assert _packs_intact(disc, (0, 1, 2, 3)) == [], "the disc lost packs"
    _tier2_folder_gone(rig, ran)


def test_the_pack_cache_holds_the_set_after_tier1_failed(rig: _Rig, tmp_path: Path) -> None:
    """Tier 1 fails (exit 1) on a set read from the discs; the pack cache
    the reader named (LCSAS_PACK_CACHE_DIR) holds every pack, and the
    pack list is on the data disc in a drive only (which holds one pack):
    tier 2 runs from the cache, not the disc (places are never mixed),
    with the index and snapshots of the list's folder.  The reader's own
    cache is left whole."""
    _needs_junction(rig)
    meta = _meta(tmp_path, rig, tier1_rc=1)
    disc = _data_disc(tmp_path / "disc_f", (0,))
    _set_folder(disc / "metadata" / SET, "k-disc")
    _write_list(disc / "metadata" / SET, _list())
    cache_name = f"cache-{rig.wine.runs + 1}"
    cache = rig.wine.prefix / "drive_c" / cache_name
    _put_packs(cache, (0, 1, 2, 3))
    ran = _run(rig, meta, {"f": disc},
               {"LCSAS_PACK_CACHE_DIR": f"C:\\{cache_name}"})
    out = ran.out
    assert "[tier 1] failed with exit code 1; trying tier 2..." in out, out
    assert f"the pack list is in F:\\metadata\\{SET}" in out, out
    assert f"[tier 2] reading the packs in C:\\{cache_name}\\data" in out, out
    _ran_through_the_junction(ran)
    assert _packs_intact(cache, (0, 1, 2, 3)) == [], "the pack cache lost packs"
    assert _packs_intact(disc, (0,)) == [], "the disc lost its pack"
    _tier2_folder_gone(rig, ran)


@pytest.mark.parametrize("tier1", ["missing", "fails"])
def test_a_set_spread_over_two_discs_has_no_tier2(
        rig: _Rig, tmp_path: Path, tier1: str) -> None:
    """Two data discs in drives hold half the packs each, and there is no
    pack cache that holds them all: no tier 2 on Windows (no copies, no
    disc prompts), and the script says so in plain words.  Tier 1
    missing: exit 64 before the folder question.  Tier 1 failing: tier
    1's stop, exit 1, as before rc16."""
    meta = _meta(tmp_path, rig, tier1_rc=None if tier1 == "missing" else 1)
    _write_list(meta.repo, _list())
    disc_f = _data_disc(tmp_path / "disc_f", (0, 1))
    disc_g = _data_disc(tmp_path / "disc_g", (2, 3))
    ran = _run(rig, meta, {"f": disc_f, "g": disc_g})
    out = ran.out
    assert CANNOT in out, out
    assert "no one place holds all of its packs" in out, out
    assert SPREAD in out, out
    for never in ("[tier 2]", NEXT_TIER_RAN, PROBE_OK, "trying tier 2"):
        assert never not in out, f"{never!r}\n{out}"
    assert ran.argv == [], ran.argv
    if tier1 == "missing":
        assert ran.rc == 64, f"rc={ran.rc}\n{out}"
        assert "ERROR: the restore program is missing:" in out, out
        assert "Restore to which folder?" not in out, out
    else:
        assert ran.rc == 1, f"rc={ran.rc}\n{out}"
        assert "The restore stopped before it finished (code 1)." in out, out
    assert _packs_intact(disc_f, (0, 1)) == [] and _packs_intact(disc_g, (2, 3)) == []


BAD = "ERROR: the restore program is there but does not start:"


def _does_not_start(meta: _Meta, when: str = "help") -> None:
    """lcsas-restore.exe is there, but its start check fails (5, as a
    blocked program; see STUB_C): from the beginning, or
    ("help-later") once it has tried the password."""
    (meta.bindir / f"lcsas-restore.{when}").write_text("5\n")


def test_a_restore_program_that_does_not_start_stops_at_once(
        rig: _Rig, tmp_path: Path) -> None:
    """#1219 (restore-bat-2): lcsas-restore.exe is on the disc, but Windows
    does not start it (antivirus, Smart App Control, a Windows that
    cannot run it).  The run asked for the folder and the password and
    then said "The restore stopped before it finished".  Now it stops at
    the banner, exit 64, and names the causes."""
    meta = _meta(tmp_path, rig, tier1_rc=0)
    _does_not_start(meta)
    disc_f = _data_disc(tmp_path / "disc_f", (0, 1))
    ran = _run(rig, meta, {"f": disc_f})
    out = ran.out
    assert ran.rc == 64, f"rc={ran.rc}\n{out}"
    assert BAD in out, out
    assert "Smart App Control" in out and "MANUAL PYTHON RESTORE" in out, out
    for never in ("the restore program is missing", "Restore to which folder?",
                  "[tier 1]", "[tier 2]"):
        assert never not in out, f"{never!r}\n{out}"


def test_a_restore_program_that_does_not_start_gives_way_to_tier2(
        rig: _Rig, tmp_path: Path) -> None:
    """#1219: the same program, and a set with its own data\\: tier 2 reads
    it at once, as when the program is missing."""
    meta = _meta(tmp_path, rig, tier1_rc=1)
    _put_packs(meta.repo, (0, 1, 2, 3))
    _does_not_start(meta)
    ran = _run(rig, meta, {})
    assert ran.rc == 0, f"rc={ran.rc}\n{ran.out}"
    assert "[tier 1]" not in ran.out and NEXT_TIER_RAN in ran.out, ran.out


def test_a_restore_program_blocked_after_the_password_is_said(
        rig: _Rig, tmp_path: Path) -> None:
    """#1219: antivirus takes the program away once it has run, to try the
    password.  Up to rc17 that ended in a generic stop; now it is the
    stop of a program that does not start, exit 64."""
    meta = _meta(tmp_path, rig, tier1_rc=0)
    _does_not_start(meta, "help-later")
    disc_f = _data_disc(tmp_path / "disc_f", (0, 1))
    ran = _run(rig, meta, {"f": disc_f})
    out = ran.out
    assert "checking the password" in out, out
    assert ran.rc == 64, f"rc={ran.rc}\n{out}"
    assert BAD in out, out
    assert "[tier 1]" not in out and "Restore complete" not in out, out


def test_a_crash_at_the_password_check_is_said_after_the_window_is_cleared(
        rig: _Rig, tmp_path: Path) -> None:
    """#1226 (restore-bat-11): lcsas-restore.exe crashes when it tries a
    typed password (#1069).  The line about it was printed and then
    cleared from the window at once, with the password."""
    meta = _meta(tmp_path, rig, tier1_rc=0)
    (meta.bindir / "lcsas-restore.list").write_text("-1073741819\n")
    disc_f = _data_disc(tmp_path / "disc_f", (0, 1))
    out = _run(rig, meta, {"f": disc_f}, type_password=True).out
    assert out.count("could not check the password") == 1, out
    assert "with code -1073741819 (it crashed)." in out, out
    assert (out.index("The window was cleared")
            < out.index("could not check the password")
            < out.index("[tier 1] running")), out


_NO_USE = {
    # name: (the list's text, or None for none; the reason said, or None)
    "no list": (None, None),
    "complete=no": (_list(complete=False), "its pack list is not complete"),
    "no pack": (_list(packs=()), "its pack list names no pack on a disc"),
    "another format": ("# lcsas-pack-list 2 complete=yes\n"
                       + "".join(f"{p}|{len(PACK_DATA[i])}|{LABEL_B}\n"
                                 for i, p in enumerate(PACKS)),
                       "its pack list is not in a format this script knows"),
    "a bad row": (_list() + "not-a-pack-id|12|LCSAS_TEST_2026_0001\n",
                  "its pack list is not in a format this script knows"),
}


@pytest.mark.parametrize("case", list(_NO_USE))
def test_a_list_tier2_may_not_go_by_skips_it(
        rig: _Rig, tmp_path: Path, case: str) -> None:
    """The one data disc in a drive holds every pack, but the set's pack
    list is missing (a disc made before rc16), says complete=no, names no
    pack, or is of another format: tier 2 does not run, and with
    lcsas-restore.exe missing the run stops with 64 as before rc16, with
    the reason when there is a list."""
    text, why = _NO_USE[case]
    meta = _meta(tmp_path, rig, tier1_rc=None)
    if text is not None:
        _write_list(meta.repo, text)
    disc = _data_disc(tmp_path / "disc_f", (0, 1, 2, 3))
    ran = _run(rig, meta, {"f": disc})
    out = ran.out
    assert ran.rc == 64, f"rc={ran.rc}\n{out}"
    assert "ERROR: the restore program is missing:" in out, out
    for never in ("[tier 2]", NEXT_TIER_RAN, PROBE_OK, SPREAD):
        assert never not in out, f"{never!r}\n{out}"
    assert ran.argv == [], ran.argv
    if why is None:
        assert CANNOT not in out, out
    else:
        assert CANNOT in out and why in out, out


def test_a_junction_an_earlier_run_left_is_removed_not_followed(
        rig: _Rig, tmp_path: Path) -> None:
    """A window closed while tier 2 ran leaves <tools>\\in-place\\
    tier2-repo\\<id>\\data, a junction.  The next run removes it by itself
    at its start, before anything else; its end deletes in-place\\ with
    rmdir /s.  What the junction pointed to (here a folder of the
    reader's) must still be whole, and the junction gone."""
    _needs_junction(rig)
    meta = _meta(tmp_path, rig, tier1_rc=0)
    wine = rig.wine
    name = f"lcsas-tools-t2-{wine.runs + 1}"
    tools = wine.prefix / "drive_c" / name
    (tools / "in-place" / "tier2-repo" / SET / "keys").mkdir(parents=True)
    (tools / "in-place" / "tier2-repo" / SET / "keys" / "k").write_text("k\n")
    (tools / ".lcsas-tools").write_text("made by the test\r\n")
    canary = wine.prefix / "drive_c" / f"canary-{wine.runs + 1}"
    _put_packs(canary, (0, 1, 2, 3))
    res = subprocess.run(
        ["wine", "cmd", "/c",
         f"mklink /J C:\\{name}\\in-place\\tier2-repo\\{SET}\\data C:\\{canary.name}\\data"
         f" >nul & if exist C:\\{name}\\in-place\\tier2-repo\\{SET}\\data\\{PACKS[0][:2]}"
         " echo PLANTED"],
        env=wine.env, cwd=wine.prefix / "drive_c", capture_output=True, text=True,
        errors="replace", timeout=120)
    assert "PLANTED" in res.stdout, res.stdout + res.stderr
    ran = _run(rig, meta, {})
    assert ran.tools == tools
    out = ran.out
    # First what matters most: nothing was deleted through the junction.
    assert _packs_intact(canary, (0, 1, 2, 3)) == [], (
        f"a delete went through the junction\n{out}")
    assert ran.rc == 0, f"rc={ran.rc}\n{out}"
    assert "Restore complete." in out, out
    _tier2_folder_gone(rig, ran)


# ── Review of PR 3 (#1231): snapshots, Ctrl-C, no tier 1, long paths ──


#: A snapshot the set's folder holds (the run names it) and one only the
#: data disc with the pack list holds.
SNAP_NEW = "s-new"
SNAP_DISC_ONLY = "s-disc-only"
TRIED = "rustic-static.exe was tried instead, and did not restore"
NOT_RUN = "rustic-static.exe could not be run instead; the reason"


def _disc_with_list(tmp_path: Path, snaps: tuple[str, ...]) -> Path:
    """Data disc F: every pack, the set's folder with a complete pack
    list and the snapshot s1 plus ``snaps``."""
    disc = _data_disc(tmp_path / "disc_f", (0, 1, 2, 3))
    folder = disc / "metadata" / SET
    _set_folder(folder, "k-disc")
    for snap in snaps:
        (folder / "snapshots" / snap).write_text("snapshot\n")
    _write_list(folder, _list())
    return disc


def test_a_list_that_lacks_a_snapshot_of_the_set_is_not_used(
        rig: _Rig, tmp_path: Path) -> None:
    """The set's folder on the META disc has a snapshot (SNAP_NEW) the
    data disc's folder, where the pack list is, does not: that list does
    not speak for it, so rustic-static.exe does not run, and with
    lcsas-restore.exe missing the run stops with 64, saying why."""
    meta = _meta(tmp_path, rig, tier1_rc=None)
    (meta.repo / "snapshots" / SNAP_NEW).write_text("newer snapshot\n")
    disc = _disc_with_list(tmp_path, ())
    ran = _run(rig, meta, {"f": disc})
    out = ran.out
    assert ran.rc == 64, f"rc={ran.rc}\n{out}"
    assert CANNOT in out, out
    assert (f"the pack list in F:\\metadata\\{SET} does not cover its snapshot "
            f"{SNAP_NEW}") in out, out
    for never in ("[tier 2]", NEXT_TIER_RAN, SPREAD):
        assert never not in out, f"{never!r}\n{out}"
    assert ran.argv == [], ran.argv


def test_a_list_that_holds_them_all_restores_the_set_s_own_snapshots(
        rig: _Rig, tmp_path: Path) -> None:
    """The data disc's folder holds every snapshot of the set's folder,
    and one more: tier 2 runs, with the set's snapshots, not the disc's.
    The stub probes the snapshot only the disc holds and must not find
    it under --repository."""
    _needs_junction(rig)
    meta = _meta(tmp_path, rig, tier1_rc=None, probe=f"snapshots\\{SNAP_DISC_ONLY}")
    (meta.repo / "snapshots" / SNAP_NEW).write_text("newer snapshot\n")
    disc = _disc_with_list(tmp_path, (SNAP_NEW, SNAP_DISC_ONLY))
    ran = _run(rig, meta, {"f": disc})
    out = ran.out
    assert ran.rc == 0, f"rc={ran.rc}\n{out}"
    assert "[tier 2] reading the packs in F:\\data" in out, out
    assert NEXT_TIER_RAN in out, out
    assert "STUB_PROBE_MISSING" in out and PROBE_OK not in out, (
        f"tier 2 saw the disc's own snapshot\n{out}")
    assert _packs_intact(disc, (0, 1, 2, 3)) == []
    _tier2_folder_gone(rig, ran)


def test_a_later_drive_s_list_that_covers_the_set_is_used(
        rig: _Rig, tmp_path: Path) -> None:
    """Two data discs in drives carry a pack list: F:'s lacks a snapshot
    of the set's folder, G:'s holds it (and every pack).  F:'s list is
    passed over, not taken as the answer, and tier 2 runs with G:'s."""
    _needs_junction(rig)
    meta = _meta(tmp_path, rig, tier1_rc=None)
    (meta.repo / "snapshots" / SNAP_NEW).write_text("newer snapshot\n")
    disc_f = tmp_path / "disc_f"
    (disc_f / "data").mkdir(parents=True)
    _set_folder(disc_f / "metadata" / SET, "k-f")
    _write_list(disc_f / "metadata" / SET, _list())
    disc_g = tmp_path / "disc_g"
    _put_packs(disc_g, (0, 1, 2, 3))
    _set_folder(disc_g / "metadata" / SET, "k-g")
    (disc_g / "metadata" / SET / "snapshots" / SNAP_NEW).write_text("snapshot\n")
    _write_list(disc_g / "metadata" / SET, _list())
    ran = _run(rig, meta, {"f": disc_f, "g": disc_g})
    out = ran.out
    assert f"the pack list is in G:\\metadata\\{SET}" in out, out
    assert "does not cover its snapshot" not in out, out
    assert "[tier 2] reading the packs in G:\\data" in out, out
    _ran_through_the_junction(ran)
    assert _packs_intact(disc_g, (0, 1, 2, 3)) == []
    _tier2_folder_gone(rig, ran)


def test_ctrl_c_in_tier1_never_starts_tier2(rig: _Rig, tmp_path: Path) -> None:
    """Tier 1 stopped with Ctrl-C (0xC000013A, cmd's -1073741510): the
    reader stopped it, as restore.sh's 130.  One place holds the set, but
    tier 2 does not start: tier 1's stop, and the run can carry on."""
    meta = _meta(tmp_path, rig, tier1_rc=-1073741510)
    _write_list(meta.repo, _list())
    disc = _data_disc(tmp_path / "disc_f", (0, 1, 2, 3))
    ran = _run(rig, meta, {"f": disc})
    out = ran.out
    assert ran.rc != 0, out
    assert "The restore stopped before it finished (code -1073741510)." in out, out
    assert "It was stopped with Ctrl-C." in out, out
    for never in ("[tier 2]", NEXT_TIER_RAN, "trying tier 2", CANNOT):
        assert never not in out, f"{never!r}\n{out}"
    assert ran.argv == [], ran.argv


def test_tier2_that_did_not_restore_with_tier1_missing_stops_with_64(
        rig: _Rig, tmp_path: Path) -> None:
    """lcsas-restore.exe missing, one place holds the set, and
    rustic-static.exe fails (exit 1), or, where wine's cmd makes no
    junction, the set cannot be put together: the run stops as when no
    place held it, exit 64 with the quarantine advice and "was tried",
    never "no working recovery method" (which names a missing
    rustic-static.exe)."""
    meta = _meta(tmp_path, rig, tier1_rc=None, t2_rc=1)
    _write_list(meta.repo, _list())
    disc = _data_disc(tmp_path / "disc_f", (0, 1, 2, 3))
    ran = _run(rig, meta, {"f": disc})
    out = ran.out
    assert ran.rc == 64, f"rc={ran.rc}\n{out}"
    assert "ERROR: the restore program is missing:" in out, out
    assert "no working recovery method" not in out, out
    assert out.count(CANNOT) <= 1, out
    if rig.no_junction:
        assert NOT_RUN in out and TRIED not in out, out
        assert "a junction to F:\\data could not be made" in out, out
    else:
        assert TRIED in out and NOT_RUN not in out, out
        assert "[tier 2] failed with exit code 1." in out, out
    assert _packs_intact(disc, (0, 1, 2, 3)) == []
    assert _no_tier2_folder(ran) == [] or rig.no_unlink, _no_tier2_folder(ran)


@pytest.mark.parametrize("tier1_rc", [1, None], ids=["fails", "missing"])
def test_a_folder_tier2_did_not_finish_is_refused(
        rig: _Rig, tmp_path: Path, tier1_rc: int | None) -> None:
    """#1321: rustic-static.exe fails on a set with its own data\\.  It may
    have left files with holes, with the right size and date, which tier
    1 would keep: the note stays in the folder, and the next run, with a
    tier 1 that works, refuses the folder (65) before any program runs."""
    meta = _meta(tmp_path, rig, tier1_rc=tier1_rc, t2_rc=1)
    _put_packs(meta.repo, (0, 1, 2, 3))
    note = meta.root / "restored" / "LCSAS_NOT_FINISHED.txt"
    ran = _run(rig, meta, {})
    assert ran.rc not in (0, 65), f"rc={ran.rc}\n{ran.out}"
    assert "[tier 2] rustic-static.exe did not finish.  Files it left in" in ran.out, ran.out
    assert note.read_text().startswith("LCSAS: rustic-static.exe did not finish")
    calls = len(ran.argv)

    _bat_place(rig.wine.stub, meta.bindir / "lcsas-restore.exe", 0)
    again = _run(rig, meta, {})
    assert again.rc == 65, f"rc={again.rc}\n{again.out}"
    assert "from the META disc and give it a new, empty folder." in again.out, again.out
    assert "[tier 1]" not in again.out and "[tier 2]" not in again.out, again.out
    assert len(again.argv) == calls, again.argv


def test_a_tier2_that_worked_leaves_no_note(rig: _Rig, tmp_path: Path) -> None:
    meta = _meta(tmp_path, rig, tier1_rc=1, t2_rc=0)
    _put_packs(meta.repo, (0, 1, 2, 3))
    ran = _run(rig, meta, {})
    assert ran.rc == 0, f"rc={ran.rc}\n{ran.out}"
    assert "Restore complete." in ran.out and NEXT_TIER_RAN in ran.out, ran.out
    assert (meta.root / "restored").is_dir()
    assert not (meta.root / "restored" / "LCSAS_NOT_FINISHED.txt").exists()


def test_list_snapshots_with_tier1_missing_still_stops_with_64(
        rig: _Rig, tmp_path: Path) -> None:
    """--list-snapshots: only lcsas-restore.exe lists the snapshots, so
    with it missing the run stops with 64 as before rc16, although one
    place holds every pack of the set."""
    meta = _meta(tmp_path, rig, tier1_rc=None)
    _write_list(meta.repo, _list())
    disc = _data_disc(tmp_path / "disc_f", (0, 1, 2, 3))
    ran = _run(rig, meta, {"f": disc}, args=("--list-snapshots",))
    out = ran.out
    assert ran.rc == 64, f"rc={ran.rc}\n{out}"
    assert "ERROR: the restore program is missing:" in out, out
    for never in ("[tier 2]", NEXT_TIER_RAN, "rustic-static.exe restores this"):
        assert never not in out, f"{never!r}\n{out}"


def test_a_path_too_long_for_windows_is_said_as_such(rig: _Rig, tmp_path: Path) -> None:
    """A tools folder so deep that the path of a pack under tier2-repo
    would be 260 characters or more: the set is not put together, and
    the reason names the length (not "a junction could not be made")."""
    meta = _meta(tmp_path, rig, tier1_rc=None)
    _write_list(meta.repo, _list())
    disc = _data_disc(tmp_path / "disc_f", (0, 1, 2, 3))
    name = f"lcsas-tools-t2-long-{rig.wine.runs + 1}-" + "x" * 160
    ran = _run(rig, meta, {"f": disc}, tools_name=name)
    out = ran.out
    assert ran.rc == 64, f"rc={ran.rc}\n{out}"
    assert "would be longer than Windows allows (260 characters)" in out, out
    assert NOT_RUN in out and TRIED not in out, out
    assert "could not be made" not in out, out
    assert ran.argv == [], ran.argv


def test_a_relocated_run_leaves_no_junction_for_the_relaunch_line(
        rig: _Rig, tmp_path: Path) -> None:
    """The relocated copy (LCSAS_RELOCATED set, as the relaunch line sets
    it) in a tools folder where earlier runs left a junction in
    tier2-repo\\ and in in-place\\tier2-repo\\.  It removes both by
    themselves; at its end it writes .done, and the relaunch line, run
    as wine can run it (without its "(goto) 2>nul & "), deletes the tools
    folder with rmdir /s.  The folders the junctions pointed to must be
    whole.  Where wine's rmdir cannot remove a junction, the copy must
    keep the tools folder (no .done): an xfail then, never a delete."""
    _needs_junction(rig)
    wine = rig.wine
    meta = _meta(tmp_path, rig, tier1_rc=0)
    wine.runs += 1
    name = f"lcsas-tools-t2-reloc-{wine.runs}"
    tools = wine.prefix / "drive_c" / name
    scripts = tools / "recovery" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(RESTORE_BAT, scripts / "restore.bat")
    bindir = tools / "recovery" / "bin" / TRIPLE
    bindir.mkdir(parents=True)
    shutil.copy2(wine.stub, bindir / "lcsas-restore.exe")  # no .rc: exit 0
    shutil.copytree(meta.repo, tools / "metadata" / SET)
    (tools / ".lcsas-tools").write_text("made by the test\r\n")
    canaries = {}
    for where in ("tier2-repo", "in-place\\tier2-repo"):
        canary = wine.prefix / "drive_c" / f"canary-{wine.runs}-{len(canaries)}"
        _put_packs(canary, (0, 1, 2, 3))
        canaries[where] = canary
        link = f"C:\\{name}\\{where}\\{SET}\\data"
        (tools / where.replace("\\", "/") / SET).mkdir(parents=True)
        res = subprocess.run(
            ["wine", "cmd", "/c",
             f"mklink /J {link} C:\\{canary.name}\\data >nul"
             f" & if exist {link}\\{PACKS[0][:2]} echo PLANTED"],
            env=wine.env, cwd=wine.prefix / "drive_c", capture_output=True,
            text=True, errors="replace", timeout=120)
        assert "PLANTED" in res.stdout, res.stdout + res.stderr
    # The relaunch line of the copy on the disc, as wine can run it.
    relaunch = next(ln for ln in RESTORE_BAT.read_text().splitlines()
                    if ln.startswith("(goto) 2>nul & cd /d %SystemDrive%\\ & "
                                     'set "LCSAS_RELOCATED='))
    relaunch = relaunch[len("(goto) 2>nul & "):].replace("%~d0", "E:").replace(" %* ", " ")
    replay = wine.prefix / "drive_c" / f"relaunch-{wine.runs}.bat"
    replay.write_bytes(("@echo off\r\nsetlocal EnableDelayedExpansion\r\n"
                        f'set "TOOLS=C:\\{name}"\r\n{relaunch}\r\n').encode())
    _harden_prefix_drives(wine.prefix)
    _map_drive(wine.prefix, "e", meta.root)
    env = {
        **wine.env,
        "LCSAS_PLATFORM": TRIPLE,
        "LCSAS_NEWEST_DISC_PROMPT": "0",
        "LCSAS_TOOLS_DIR": f"C:\\{name}",
        "LCSAS_BACKUP_SET": SET,
        "LCSAS_PASSWORD": PASSWORD,
        "LCSAS_INTERACTIVE": "off",
        "LCSAS_SKIP_SPACE_CHECK": "1",
    }
    for var in ("LCSAS_NO_RELOCATE", "LCSAS_PASSWORD_FILE", "LCSAS_SHARES_DIR",
                "LCSAS_ANOTHER_SET", "LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER",
                "LCSAS_PACK_CACHE_DIR", "LCSAS_TIER_FALLBACK", "LCSAS_RELOCATED"):
        env.pop(var, None)
    res = subprocess.run(
        ["wine", "cmd", "/c", f"C:\\{replay.name}"],
        input=f"C:\\restored-{wine.runs}\n", env=env, cwd=wine.prefix / "drive_c",
        capture_output=True, text=True, errors="replace", timeout=180)
    out = res.stdout + res.stderr
    # First what matters most: nothing was deleted through a junction.
    for where, canary in canaries.items():
        assert _packs_intact(canary, (0, 1, 2, 3)) == [], (
            f"a delete went through the junction in {where}\n{out}")
    assert "Restore complete." in out, f"rc={res.returncode}\n{out}"
    if rig.no_unlink:
        assert tools.is_dir() and not (tools / ".done").exists(), (
            f"the tools folder went although a junction was left in it\n{out}")
        pytest.xfail(rig.no_unlink)
    assert not tools.exists(), (
        f"the relaunch line did not delete the tools folder\n{out}")
