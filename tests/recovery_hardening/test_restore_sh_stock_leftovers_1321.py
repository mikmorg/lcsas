"""Hardening (#1321): what a rustic or restic that failed left behind is
never taken for a restored file.

On a damaged pack restic exits 1 but leaves the file at its name, with
holes, and with the right size and date.  Tiers 1 and 3 keep a file with
the right size and date unread, so the restore ended 0 with wrong files.
restore.sh now has rustic and restic write into LCSAS_NOT_FINISHED/files
in the restore folder, and moves the files into place only when the
program ended with 0.

The programs here are stubs.  The stock one writes a file of the right
size and date with the wrong bytes; the reader (tier 1 or tier 3) is a
few lines of Python with the real readers' rule: a file with the right
size and date is kept, unread.  The discs, the pack list and the stub
that checks the packs (exit 134 for a bad one) come from test_restore_sh_tier2_assembly.py.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.recovery_hardening.test_restore_sh_tier2_assembly import (
    HOST_TARGET,
    LABELS,
    Fixture,
    _damage,
    _exe,
    _fixture,
    _real_fixture,
    _run,
    _same_files,
    requires_restic,
)

STAGE = "LCSAS_NOT_FINISHED"
MTIME = 1_500_000_001
WANT = {"alpha/one.bin": b"1" * 5000, "alpha/sub/two words.bin": b"2" * 7000}
FAILURES_HEAD = "LCSAS restore: these items were NOT restored\npath\treason\tblob_id\n"

READER = f'''
import json, os, sys
args = sys.argv[1:]
if "--help" in args or any(a.startswith("--list-") for a in args):
    raise SystemExit(0)
root = args[args.index("--restore-folder") + 1]
who = os.environ.get("READER_NAME", "TIER3")
only = os.environ.get(who + "_ONLY")
bad = os.environ.get(who + "_BAD")
rows = ""
for name, text in json.load(open(os.environ["WANT_JSON"])).items():
    if only and name != only:
        continue
    path = os.path.join(root, name)
    try:
        st = os.lstat(path)
        same = st.st_size == len(text) and abs(st.st_mtime - {MTIME}) < 2
    except OSError:
        same = False
    if same:
        print(who, "KEPT", name)
    elif name == bad:
        rows += path + "\\tpack damaged: 00\\t\\n"
    else:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".partial", "w") as f:
            f.write(text)
        os.utime(path + ".partial", ({MTIME}, {MTIME}))
        os.replace(path + ".partial", path)
        print(who, "WROTE", name)
if rows:
    with open(os.path.join(root, "RESTORE_FAILURES.txt"), "w") as f:
        f.write({FAILURES_HEAD!r} + rows)
    raise SystemExit(4)
raise SystemExit(int(os.environ.get(who + "_EXIT", "0")))
'''

# rustic or restic: STOCK=fail leaves holes and exits 1, kill also kills
# restore.sh first, term sends it a TERM, ok restores every file.
STOCK = """\
case "$1" in --help|-V|--version|version) exit 0 ;; esac
case " $* " in *" snapshots "*) exit 0 ;; esac
prev=""; target=""
for a in "$@"; do
    [ "$prev" != --target ] || target="$a"
    prev="$a"
done
[ -n "$target" ] || target="$prev"
echo STOCK_RAN
mkdir -p "$target/alpha/sub"
if [ "$STOCK" = ok ]; then
    cp -R "$STOCK_SRC/." "$target/"
else
    head -c 5000 /dev/zero > "$target/alpha/one.bin"
    head -c 7000 /dev/zero > "$target/alpha/sub/two words.bin"
fi
touch -d @1500000001 "$target/alpha/one.bin" "$target/alpha/sub/two words.bin"
case "$STOCK" in
    ok)   exit 0 ;;
    kill) kill -9 "$PPID" ;;
    term) kill -TERM "$PPID" ;;
esac
exit 1
"""


def _setup(tmp_path: Path, *, restic: bool = False, tier3: bool = True) -> Fixture:
    fx = _fixture(tmp_path, tier2=False, python=False)
    bindir = fx.recovery / "bin" / HOST_TARGET
    _exe(bindir / ("restic" if restic else "rustic-static"), STOCK)
    (tmp_path / "reader.py").write_text(READER)
    if tier3:
        (tmp_path / "python_reader.py").write_text(READER)
        _exe(fx.stubs / "python3", f'exec "{sys.executable}" "$@"\n')
    (tmp_path / "want.json").write_text(
        json.dumps({k: v.decode() for k, v in WANT.items()}))
    for name, data in WANT.items():
        src = tmp_path / "src" / name
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(data)
    return fx


def _tier_1(fx: Fixture) -> None:
    _exe(fx.recovery / "bin" / HOST_TARGET / "lcsas-restore",
         f'READER_NAME=TIER1; export READER_NAME\n'
         f'exec "{sys.executable}" "{fx.tmp / "reader.py"}" "$@"\n')


def _go(fx: Fixture, stock: str, **extra: str) -> subprocess.CompletedProcess[str]:
    env = {"STOCK": stock, "STOCK_SRC": str(fx.tmp / "src"),
           "WANT_JSON": str(fx.tmp / "want.json"), **extra}
    if fx.target.exists():
        env.setdefault("LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER", "1")
    return _run(fx, **env)


def _right(fx: Fixture) -> None:
    for name, data in WANT.items():
        path = fx.target / name
        assert path.read_bytes() == data, name
        assert abs(path.stat().st_mtime - MTIME) < 2, name
    assert not (fx.target / STAGE).exists()


@pytest.mark.parametrize("restic", [False, True], ids=["rustic", "restic"])
def test_the_next_tier_restores_what_a_failed_one_left(tmp_path: Path, restic: bool) -> None:
    fx = _setup(tmp_path, restic=restic)
    res = _go(fx, "fail")
    assert res.returncode == 0, res.stderr
    assert "STOCK_RAN" in res.stdout and res.stdout.count("TIER3 WROTE") == 2, res.stdout
    assert "Restore complete.  2 files restored to:" in res.stderr
    _right(fx)


@pytest.mark.parametrize("reader", ["tier 1", "tier 3"])
def test_a_killed_run_then_a_second_run(tmp_path: Path, reader: str) -> None:
    """Killed (kill -9, a power cut): no wrong file is at its name, and
    the next run, with another tools folder, removes the leftovers."""
    fx = _setup(tmp_path)
    first = _go(fx, "kill")
    assert first.returncode == -9, first.stderr
    note = (fx.target / STAGE / "READ_ME.txt").read_text()
    assert "did not finish" in note and "run the restore again" in note
    assert (fx.target / STAGE / "files" / "alpha" / "one.bin").is_file()
    assert not (fx.target / "alpha").exists()

    (fx.recovery / "bin" / HOST_TARGET / "rustic-static").unlink()
    if reader == "tier 1":
        _tier_1(fx)
        # A power cut can lose what was just written: the note is empty.
        (fx.target / STAGE / "READ_ME.txt").write_text("")
    res = _go(fx, "fail", LCSAS_TOOLS_DIR=str(tmp_path / "other-tools"),
              LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER="0")
    assert res.returncode == 0, res.stderr
    assert "removing what an earlier, unfinished run of rustic or restic left in" in res.stderr
    assert res.stdout.count(" WROTE ") == 2, res.stdout
    _right(fx)


def test_a_stopped_run_leaves_nothing(tmp_path: Path) -> None:
    fx = _setup(tmp_path)
    res = _go(fx, "term")
    assert res.returncode == 143, res.stderr
    assert "What rustic\nhad written is removed: some of it may be incomplete." in res.stderr
    assert "The files\nrestored so far stay" not in res.stderr
    assert not (fx.target / STAGE).exists() and not (fx.target / "alpha").exists()


@pytest.mark.parametrize("stock", ["fail", "ok"])
def test_files_that_were_there_before_are_not_touched(tmp_path: Path, stock: str) -> None:
    fx = _setup(tmp_path)
    (fx.target / "alpha" / "sub").mkdir(parents=True)
    mine = [fx.target / "mine.txt", fx.target / "alpha" / "sub" / "mine too.txt"]
    for p in mine:
        p.write_text("mine")
        os.utime(p, (1_000_000_000, 1_000_000_000))
    res = _go(fx, stock)
    assert res.returncode == 0, res.stderr
    for p in mine:
        assert p.read_text() == "mine" and p.stat().st_mtime == 1_000_000_000, p
    _right(fx)


def test_a_run_that_worked_is_put_in_place(tmp_path: Path) -> None:
    """Exit 0: every file, link and folder with its own mode and date, in
    a folder that holds part of an earlier restore, and no other tier."""
    fx = _setup(tmp_path)
    src = tmp_path / "src" / "alpha"
    (src / "link").symlink_to("one.bin")
    (src / ".hidden\nname").write_text("h")
    (src / "ro").mkdir()
    (src / "ro" / "r").write_text("r")
    (src / "ro").chmod(0o555)
    old = fx.target / "alpha"
    (old / "ro").mkdir(parents=True)
    (old / "one.bin").write_bytes(b"old")
    (old / "sub").symlink_to(tmp_path)  # never written through
    (old / "ro").chmod(0o555)
    try:
        res = _go(fx, "ok")
        assert res.returncode == 0, res.stderr
        assert "TIER3" not in res.stdout
        _right(fx)
        assert (old / "link").is_symlink() and (old / ".hidden\nname").read_text() == "h"
        assert (old / "ro" / "r").read_text() == "r"
        assert (old / "ro").stat().st_mode & 0o777 == 0o555
        assert not (tmp_path / "two words.bin").exists()
    finally:
        (old / "ro").chmod(0o755)
        (src / "ro").chmod(0o755)


def test_a_folder_in_the_way_is_not_success(tmp_path: Path) -> None:
    fx = _setup(tmp_path)
    (fx.target / "alpha" / "one.bin").mkdir(parents=True)
    res = _go(fx, "ok", TIER3_ONLY="alpha/sub/two words.bin")
    assert "not put in place, a folder with this name is already there:" in res.stderr
    assert "[tier 2] exited 1, falling through to tier 3" in res.stderr
    assert "checking every pack" not in res.stderr
    assert (fx.target / "alpha" / "one.bin").is_dir()


def test_a_file_tier_1_finished_stays(tmp_path: Path) -> None:
    """Tier 1 finished one file and failed, then rustic failed: tier 3
    keeps that file, though it could not read it again."""
    fx = _setup(tmp_path)
    _tier_1(fx)
    res = _go(fx, "fail", LCSAS_TIER_FALLBACK="1", TIER1_ONLY="alpha/one.bin",
              TIER1_EXIT="1", TIER3_BAD="alpha/one.bin")
    assert res.returncode == 0, res.stderr
    assert "STOCK_RAN" in res.stdout and "TIER3 KEPT alpha/one.bin" in res.stdout
    _right(fx)


def test_a_file_no_tier_can_restore_is_listed_and_not_there(tmp_path: Path) -> None:
    fx = _setup(tmp_path)
    res = _go(fx, "fail", TIER3_BAD="alpha/one.bin")
    assert res.returncode == 4, res.stderr
    assert "one.bin" in (fx.target / "RESTORE_FAILURES.txt").read_text()
    assert not (fx.target / "alpha" / "one.bin").exists()
    assert not (fx.target / STAGE).exists()


def test_no_other_program_the_files_are_kept_apart(tmp_path: Path) -> None:
    """They are all there is: kept, not under their names, and said."""
    fx = _setup(tmp_path, tier3=False)
    res = _go(fx, "fail", LCSAS_ALLOW_PYTHON_TIER="0")
    assert res.returncode == 1, res.stderr
    assert "no other restore program can\n         run here." in res.stderr
    assert str(fx.target / STAGE / "files") in res.stderr
    assert (fx.target / STAGE / "files" / "alpha" / "one.bin").is_file()
    assert not (fx.target / "alpha").exists()


def test_a_folder_of_that_name_that_is_not_ours_stays(tmp_path: Path) -> None:
    fx = _setup(tmp_path)
    (fx.target / STAGE).mkdir(parents=True)
    (fx.target / STAGE / "theirs").write_text("theirs")
    res = _go(fx, "ok")
    assert res.returncode == 0, res.stderr
    assert "cannot make the folder" in res.stderr and "STOCK_RAN" not in res.stdout
    assert res.stdout.count("TIER3 WROTE") == 2
    assert (fx.target / STAGE / "theirs").read_text() == "theirs"


def test_a_folder_restore_bat_did_not_finish_is_refused(tmp_path: Path) -> None:
    fx = _setup(tmp_path)
    fx.target.mkdir()
    (fx.target / f"{STAGE}.txt").write_text("LCSAS: ...\r\n")
    res = _go(fx, "ok")
    assert res.returncode == 65, res.stderr
    assert "Restore into a new, empty\nfolder instead." in res.stderr
    assert "STOCK_RAN" not in res.stdout and "TIER3" not in res.stdout


# ── A second, good copy of a pack in another drive ─────────────────


def _both_discs_hold_every_pack(fx: Fixture) -> None:
    for n in (1, 2):
        for sha, (data, _label) in fx.packs.items():
            d = fx.mounts / f"disc{n}" / "data" / sha[:2]
            d.mkdir(parents=True, exist_ok=True)
            (d / sha).write_bytes(data)


def _pack(fx: Fixture, disc: int, sha: str) -> Path:
    return fx.mounts / f"disc{disc}" / "data" / sha[:2] / sha


@pytest.mark.parametrize("same_label", [False, True])
def test_a_good_copy_on_another_disc_is_used(tmp_path: Path, same_label: bool) -> None:
    """Each disc has a bad copy of another pack, one of them cut short:
    rustic fails, the copies are checked, and it runs once more on the
    good ones.  So too for two copies of one disc (one label)."""
    fx = _fixture(tmp_path)
    _both_discs_hold_every_pack(fx)
    if same_label:
        (fx.mounts / "disc2" / "VOLUME_INFO.txt").write_text(f"  Label:  {LABELS[0]}\n")
    one, two, *_ = sorted(fx.packs)
    _damage(_pack(fx, 1, one))
    _pack(fx, 2, two).write_bytes(fx.packs[two][0][:100])
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "damaged or unreadable copies of packs: " in res.stderr
    assert "Each has a good copy too." in res.stderr
    assert "[tier 2] running rustic once more, on the good copies" in res.stderr
    assert (fx.target / "RESTORED_BY_rustic").is_file()
    assert "TIER3_RAN" not in res.stdout


def test_no_good_copy_goes_on_to_tier_3(tmp_path: Path) -> None:
    fx = _fixture(tmp_path)
    _both_discs_hold_every_pack(fx)
    one = min(fx.packs)
    _damage(_pack(fx, 1, one))
    _damage(_pack(fx, 2, one))
    res = _run(fx)
    assert res.returncode == 0, res.stderr
    assert "Not all have a good\n         copy on the discs in the drives." in res.stderr
    assert "once more" not in res.stderr and "TIER3_RAN" in res.stdout


def test_no_damaged_pack_no_second_run(tmp_path: Path) -> None:
    """The packs are checked once a run, not again for tier 2b."""
    fx = _fixture(tmp_path, bundled_restic=True)
    res = _run(fx, STUB_EXIT="5")
    assert res.returncode == 0, res.stderr
    assert res.stderr.count("checking every pack on the discs for damage") == 1
    assert "no damaged pack was found" in res.stderr and "once more" not in res.stderr
    log = (tmp_path / "stub.log").read_text()
    assert log.count(" restore latest ") == 2, log
    assert "TIER3_RAN" in res.stdout


@pytest.mark.requires_rustic
@requires_restic
@pytest.mark.parametrize("second_copy", [False, True], ids=["one copy", "a good copy too"])
def test_real_restic_on_a_damaged_pack(tmp_path: Path, second_copy: bool) -> None:
    """The real restic and one damaged chunk of a file of 12.  With no
    good copy (and no tier 3) the file it left, of the right size, is
    not at its name; with a good copy on the other disc the restore is
    complete."""
    fx, src = _real_fixture(tmp_path, big=True)
    bindir = fx.recovery / "bin" / HOST_TARGET
    (bindir / "rustic-static").unlink()
    restic = shutil.which("restic")
    assert restic
    shutil.copy2(restic, bindir / "restic")
    pack = max((p for p in fx.mounts.glob("disc*/data/*/*")), key=lambda p: p.stat().st_size)
    good = pack.read_bytes()
    pack.unlink()
    # The newer disc's copy is linked first: the damaged one.
    for disc in (1, 2) if second_copy else (2,):
        path = _pack(fx, disc, pack.name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(good)
    bad = bytearray(good)
    bad[len(bad) // 2] ^= 0xFF  # in big.bin, which is most of the pack
    _pack(fx, 2, pack.name).write_bytes(bytes(bad))
    res = _run(fx)
    assert "[tier 2b] using stock restic" in res.stderr, res.stderr
    if second_copy:
        assert res.returncode == 0, res.stderr
        assert "[tier 2b] running restic once more, on the good copies" in res.stderr
        _same_files(src, fx.target)
    else:
        assert res.returncode != 0, res.stderr
        at_their_names = [p for p in fx.target.rglob("*.bin")
                          if STAGE not in p.relative_to(fx.target).parts]
        assert at_their_names == [], res.stderr
        # What #1321 is about: the right size, not the right bytes.
        (left,) = (fx.target / STAGE / "files").rglob("big.bin")
        want = (src / "big.bin").read_bytes()
        assert left.stat().st_size == len(want) and left.read_bytes() != want
