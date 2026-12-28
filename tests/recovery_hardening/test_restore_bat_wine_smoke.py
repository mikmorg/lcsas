r"""INFRA-01: local wine smoke loop for recovery/scripts/restore.bat.

This is a *development pre-filter*, NOT a gate.  It runs the real Windows
recovery driver (``restore.bat``) through wine's ``cmd`` against a fake
meta tree + data tree mapped onto wine drive letters, and asserts only
coarse outcomes (repo discovered / tier-1 invoked, expected error strings
on the sad paths).

Why coarse: wine's ``cmd`` is an *incomplete* reimplementation of the
Windows command interpreter.  Delayed expansion (``!VAR!``), the exact
``set /p`` stdin-consumption semantics, and ``for %%L in (...)`` drive
enumeration all differ subtly from real Windows.  A green run here means
"the script structure is probably right"; the *truth source* is the
Tier-3 GitHub job (`.github/workflows/windows-e2e.yml`) running on a real
``windows-latest`` runner.

Wine maps drive letters via symlinks under
``$WINEPREFIX/dosdevices/<letter>:`` — so ``ln -s <dir> .../e:`` makes
``if exist E:\data\`` in the .bat resolve against a Linux directory with
no optical hardware involved.

Skips honestly when wine is absent.  Each test uses a throwaway
WINEPREFIX under ``tmp_path`` so it never touches the shared
``/scratch/wine-prefix`` used by the binary-coverage harness.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.recovery_hardening._diff_helpers import non_marker_files
from tests.recovery_hardening._wine_helpers import stop_and_remove_prefix, stop_wineserver

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_BAT = REPO_ROOT / "recovery" / "scripts" / "restore.bat"
RESTORE_EXE = REPO_ROOT / "recovery" / "bin" / "x86_64-windows" / "lcsas-restore.exe"

_WINE_OK = shutil.which("wine") is not None
_BAT_OK = RESTORE_BAT.is_file()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (_WINE_OK and _BAT_OK),
        reason=(
            f"restore.bat wine smoke requires wine (present={_WINE_OK}) "
            f"and {RESTORE_BAT} (present={_BAT_OK})"
        ),
    ),
]

# wine cold-starts a prefix on first use; be generous so a loaded CI host
# does not flake the smoke loop.
TIMEOUT = 120


@pytest.fixture(scope="module", autouse=True)
def _require_working_wineboot() -> None:
    """Skip these tests if wineboot cannot initialise a fresh prefix within a
    bounded time.  On some hosts wineboot's first-run (Mono/Gecko) init hangs
    indefinitely (issue #390); each per-test wine call then burns the full
    TIMEOUT, wedging `make gate`'s shell-coverage phase for many minutes.  A
    single bounded probe fails fast to a clean skip instead of grinding.
    """
    if not _WINE_OK:
        return  # the module skipif already handles a missing wine
    import tempfile
    with tempfile.TemporaryDirectory() as _td:
        env = {**os.environ, "WINEDEBUG": "-all",
               "WINEPREFIX": _td, "DISPLAY": ""}
        try:
            subprocess.run(["wine", "wineboot", "--init"],
                           env=env, capture_output=True, timeout=90)
        except subprocess.TimeoutExpired:
            pytest.skip(
                "wineboot did not initialise a fresh prefix within 90s on "
                "this host (issue #390) — skipping restore.bat wine tests"
            )
        except OSError:
            pytest.skip("wine is not runnable on this host")
        finally:
            stop_wineserver(_td)


@pytest.fixture(autouse=True)
def _stop_test_wineserver(tmp_path: Path):
    """Stop this test's wineserver (#453), then delete its prefix: pytest
    keeps every tmp_path until the session ends (#623, a full CI run ran
    out of disk)."""
    yield
    stop_and_remove_prefix(tmp_path / "wineprefix")



def _harden_prefix_drives(prefix: Path) -> None:
    """Claim every D:-Z: drive letter with an empty throwaway directory.

    restore.bat scans D: through Z: for a ``metadata\\<name>\\`` folder
    (the disc-hunting fallback for when the meta disc isn't at the letter
    it expects).  A fresh WINEPREFIX auto-maps D: (plus the raw D::
    device node) to whatever the host currently has mounted at /media or
    backed by /dev/sr0, and Z: to the host's `/` -- both entirely outside
    the test's control.  Worse, wine's cdrom autodetection re-runs at
    *every* fresh wineserver start and grabs the first free letter it
    finds, so merely deleting D:/D:: only closes that one slot: a
    leftover host mount (the exact condition that broke these tests
    under #440 -- a blind-restore run's teardown left /dev/sr0 mounted at
    /media) simply reappears at the next free letter instead of D:.
    Filling every D-Z slot here, before the test maps its own drives,
    closes all of them at once; `_map_drive` always unlinks-then-relinks,
    so a test's own explicit mapping (e.g. E: -> the fake meta tree)
    still wins over this.
    """
    dosdevices = prefix / "dosdevices"
    dosdevices.mkdir(parents=True, exist_ok=True)
    empty = prefix / "_no_drive"
    empty.mkdir(exist_ok=True)
    for letter in "defghijklmnopqrstuvwxyz":
        for name in (f"{letter}:", f"{letter}::"):
            link = dosdevices / name
            if link.exists() or link.is_symlink():
                link.unlink()
        (dosdevices / f"{letter}:").symlink_to(empty, target_is_directory=True)


def _init_prefix(prefix: Path) -> dict[str, str]:
    """Create a throwaway WINEPREFIX and return the env to use with it."""
    prefix.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "WINEDEBUG": "-all",
        "WINEPREFIX": str(prefix),
        "DISPLAY": "",  # never pop an X11 window
    }
    # `wineboot --init` is slow but deterministic; a bare `wine cmd /c ver`
    # also bootstraps the prefix.  Use the latter — it is enough to create
    # the dosdevices/ tree we symlink into.
    subprocess.run(
        ["wine", "cmd", "/c", "ver"],
        env=env, capture_output=True, text=True, timeout=TIMEOUT,
    )
    # Hermeticity (#440): strip wine's auto-mapped host drives so the
    # D-Z scan in restore.bat can only ever see letters this test maps
    # itself, never a disc the host happens to have mounted.
    _harden_prefix_drives(prefix)
    _private_user_folders(prefix)
    return env


def _private_user_folders(prefix: Path) -> None:
    """Make the prefix user's Desktop and Documents real folders.

    wine links them to the host user's own ~/Desktop and ~/Documents when
    those exist.  restore.bat writes "Resume LCSAS restore.bat" to the
    Desktop (#609), and its default restore folder is
    Documents\\restored: a test must write neither into the host's home.
    """
    for user in (prefix / "drive_c" / "users").glob("*"):
        for name in ("Desktop", "Documents"):
            folder = user / name
            if folder.is_symlink():
                folder.unlink()
                folder.mkdir()


def _map_drive(prefix: Path, letter: str, target: Path) -> None:
    """Symlink ``<letter>:`` in the wine prefix to a Linux directory."""
    dosdevices = prefix / "dosdevices"
    dosdevices.mkdir(parents=True, exist_ok=True)
    link = dosdevices / f"{letter.lower()}:"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(target, target_is_directory=True)


def _make_meta_tree(root: Path, repo_src: Path | None = None) -> None:
    """A meta-disc-shaped tree: recovery/scripts/restore.bat + a repo +
    the bundled Windows tier-1 binary at recovery/bin/<arch>/.

    restore.bat auto-discovers the recovery root one level up from its own
    location (``%~dp0..``), so we mirror the real on-disc layout:
    ``<root>/recovery/scripts/restore.bat`` with ``recovery/bin`` and
    ``recovery/repo`` beside it.  ``repo_src`` copies a real repo (e.g.
    the decryptable fixture) in place of the default empty stub.
    """
    scripts = root / "recovery" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(RESTORE_BAT, scripts / "restore.bat")

    arch = "x86_64-pc-windows-gnu"
    bin_arch = root / "recovery" / "bin" / arch
    bin_arch.mkdir(parents=True)
    if RESTORE_EXE.is_file():
        shutil.copy2(RESTORE_EXE, bin_arch / "lcsas-restore.exe")

    repo = root / "recovery" / "repo"
    if repo_src is not None:
        shutil.copytree(repo_src, repo)
    else:
        (repo / "keys").mkdir(parents=True)
        (repo / "index").mkdir()
        (repo / "data").mkdir()


def _run_bat(
    env: dict[str, str],
    meta_letter: str,
    *,
    stdin_data: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Drive restore.bat under wine with redirected stdin.

    LCSAS_NO_RELOCATE=1 keeps us on the direct flow (no copy-to-%TEMP%
    re-launch).  LCSAS_PLATFORM pins the target triple so detection cannot
    misfire under wine.  LCSAS_NEWEST_DISC_PROMPT=0 skips the question
    for the newest data disc (#605): the meta tree here has no label, so
    it is a META disc, and the question would take the one stdin line.
    """
    run_env = {
        **env,
        "LCSAS_NO_RELOCATE": "1",
        "LCSAS_PLATFORM": "x86_64-pc-windows-gnu",
        "LCSAS_NEWEST_DISC_PROMPT": "0",
        **(extra_env or {}),
    }
    bat = f"{meta_letter.upper()}:\\recovery\\scripts\\restore.bat"
    return subprocess.run(
        ["wine", "cmd", "/c", bat],
        input=stdin_data,
        env=run_env,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
    )


def test_happy_path_discovers_repo_and_invokes_tier1(tmp_path: Path) -> None:
    """With a well-formed meta tree, restore.bat should find the repo and
    reach the tier-1 invocation (printing the `[tier 1] running` banner):
    the step the broken-discovery dead-end (UX-01) fails at.

    The fixture repo, as tier 1 checks the password before that banner;
    the folder on the one stdin line and the password in the environment,
    as wine's ``set /p`` takes the whole pipe as one answer.
    """
    fixture_repo = REPO_ROOT / "recovery" / "tests" / "fixtures" / "repo"
    if not RESTORE_EXE.is_file():
        pytest.skip(f"{RESTORE_EXE} not present")
    if not (fixture_repo / "keys").is_dir():
        pytest.skip("fixture repo not generated; run gen_fixture.py")

    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)

    meta = tmp_path / "meta"
    _make_meta_tree(meta, repo_src=fixture_repo)
    _map_drive(prefix, "e", meta)

    res = _run_bat(env, "e", stdin_data="E:\\restored\n",
                   extra_env={"LCSAS_PASSWORD": "test"})

    out = res.stdout + res.stderr
    # Coarse outcome: discovery succeeded (the banner names the backup
    # set) and the tier-1 program was started.
    for said in ("Backup set:", "[tier 1] running"):
        assert said in out, (
            f"restore.bat did not get as far as {said!r} under wine; "
            f"rc={res.returncode}\n--- output ---\n{out}"
        )


def test_wrong_password_is_terminal_no_tier2_fallthrough(
    tmp_path: Path,
) -> None:
    """Issue #384: a tier-1 wrong-password exit (77) must STOP restore.bat
    -- no 'trying tier 2' fallthrough.  Every tier reads the same keys with
    the same password, and a later tier can leave a partial tree behind
    before it too rejects the password.

    Uses the real committed lcsas-restore.exe against the real fixture
    repo so the 77 comes from the genuine key-decrypt failure path, and
    plants a decoy rustic-static.exe so the no-fallthrough assertion has
    teeth (the tier-2 `if exist` is true).
    """
    fixture_repo = REPO_ROOT / "recovery" / "tests" / "fixtures" / "repo"
    if not RESTORE_EXE.is_file():
        pytest.skip(f"{RESTORE_EXE} not present")
    if not (fixture_repo / "keys").is_dir():
        pytest.skip("fixture repo not generated; run gen_fixture.py")

    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)

    meta = tmp_path / "meta"
    _make_meta_tree(meta, repo_src=fixture_repo)
    # Decoy tier 2: exists, so a fallthrough WOULD print its banner.
    bin_arch = meta / "recovery" / "bin" / "x86_64-pc-windows-gnu"
    (bin_arch / "rustic-static.exe").write_bytes(b"MZ decoy")
    _map_drive(prefix, "e", meta)

    # The target must be a Windows-visible path (cmd cannot mkdir a
    # /scratch/... Unix path).  Reuse the already-mapped E: drive — a
    # second post-boot drive letter is not reliably visible to wine's
    # mountmgr on every host.
    #
    # Wine's `set /p` cannot do sequential multi-line answers: the FIRST
    # prompt slurps the entire remaining stdin into one variable (CRLF
    # or LF alike; a real Windows console reads per line).  So: feed
    # exactly ONE LF-terminated line (the target — a lone line reads
    # cleanly), and deliver the password by pre-setting LCSAS_PASSWORD in the
    # environment — `set /p` at EOF keeps the variable's prior value,
    # which is also genuine cmd semantics on real Windows.
    target = meta / "restored"
    res = _run_bat(
        env, "e",
        stdin_data="E:\\restored\n",
        extra_env={"LCSAS_PASSWORD": "not-the-real-password"},
    )

    out = res.stdout + res.stderr
    assert res.returncode == 77, (
        "restore.bat must propagate tier-1's wrong-password exit 77; "
        f"rc={res.returncode}\n--- output ---\n{out}"
    )
    # #1029 item 1: the wrong password is said when it is tried; the stop
    # says that nothing of the set was restored.
    assert "that password is wrong: it does not open the backup set" in out.lower(), (
        f"operator-facing wrong-password line missing:\n{out}"
    )
    assert "none of its files were restored this time" in out, out
    assert "trying tier 2" not in out and "[tier 2] running" not in out, (
        f"restore.bat fell through to tier 2 on a wrong password:\n{out}"
    )
    # No restored data may be left behind (the resume sentinel is
    # excluded — see _diff_helpers.non_marker_files).
    leftovers = non_marker_files(target)
    assert leftovers == [], (
        f"wrong-password run left a partial tree: {leftovers}"
    )


def test_missing_repo_reports_error(tmp_path: Path) -> None:
    """A meta tree with bin/ but no keys+index repo must hit the
    'no restic repo' error path, not silently proceed."""
    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)

    meta = tmp_path / "meta"
    scripts = meta / "recovery" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(RESTORE_BAT, scripts / "restore.bat")
    # bin/ present so arch detection passes, but NO repo (keys/+index/).
    (meta / "recovery" / "bin" / "x86_64-pc-windows-gnu").mkdir(parents=True)
    _map_drive(prefix, "e", meta)

    target = tmp_path / "restored"
    target.mkdir()
    stdin_data = f"{target}\nhunter2\n\n\n\n\n"
    res = _run_bat(env, "e", stdin_data=stdin_data)

    out = (res.stdout + res.stderr).lower()
    assert "could not find an lcsas backup set" in out, (
        "restore.bat did not report the missing-repo error under wine; "
        f"rc={res.returncode}\n--- output ---\n{res.stdout + res.stderr}"
    )


def _fixture_meta(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """Prefix + E: mapped to a meta tree carrying the decryptable fixture
    repo (password "test") and the committed Windows tier-1 binary."""
    fixture_repo = REPO_ROOT / "recovery" / "tests" / "fixtures" / "repo"
    if not RESTORE_EXE.is_file():
        pytest.skip(f"{RESTORE_EXE} not present")
    if not (fixture_repo / "keys").is_dir():
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)
    meta = tmp_path / "meta"
    _make_meta_tree(meta, repo_src=fixture_repo)
    _map_drive(prefix, "e", meta)
    return env, meta


def test_target_path_with_parenthesis_restores(tmp_path: Path) -> None:
    """#482: a ')' in the target path closed restore.bat's parenthesised
    blocks early (%TARGET% expands before the block is parsed), so the
    tier-1 block never ran.  "Documents (old)"-style names are common."""
    env, meta = _fixture_meta(tmp_path)
    res = _run_bat(
        env, "e",
        stdin_data="E:\\out (old)\\restored\n",
        extra_env={"LCSAS_PASSWORD": "test"},
    )
    out = res.stdout + res.stderr
    assert res.returncode == 0, f"rc={res.returncode}\n--- output ---\n{out}"
    # Under wine the old script still exited 0, but ran the path's tail
    # ("old", "\\restored") as commands and cut the banner short.
    assert " restored to:\n    E:\\out (old)\\restored\n" in out, out
    assert "Can't recognize" not in out and "is not recognized" not in out, out
    restored = non_marker_files(meta / "out (old)" / "restored")
    assert restored, f"nothing restored under the ')' path:\n{out}"


@pytest.mark.parametrize(
    "password", ["on", "OFF", "/?", 'pa"ss'], ids=["on", "off", "help", "quote"],
)
def test_awkward_password_reaches_tier1_verbatim(
    tmp_path: Path, password: str,
) -> None:
    """#482: "on"/"off"/"/?" made `echo !LCSAS_PASSWORD!` act on echo itself and
    write no password; a '"' broke the empty-password `if`.  Each case
    restores a repo whose password is exactly that string."""
    import sys
    if not RESTORE_EXE.is_file():
        pytest.skip(f"{RESTORE_EXE} not present")
    sys.path.insert(0, str(REPO_ROOT / "recovery" / "tests"))
    import test_e2e  # sibling fixture builder

    repo = tmp_path / "repo-src"
    test_e2e.build_repo(repo, password, {"proof.txt": b"awkward password\n"})
    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)
    meta = tmp_path / "meta"
    _make_meta_tree(meta, repo_src=repo)
    _map_drive(prefix, "e", meta)

    res = _run_bat(
        env, "e",
        stdin_data="E:\\restored\n",
        extra_env={"LCSAS_PASSWORD": password},
    )
    out = res.stdout + res.stderr
    assert res.returncode == 0, (
        f"password {password!r} did not reach tier 1 as typed; "
        f"rc={res.returncode}\n--- output ---\n{out}"
    )
    restored = {p.name for p in non_marker_files(meta / "restored")}
    assert "proof.txt" in restored, out


@pytest.mark.parametrize(
    ("answer", "folder"),
    [("E:\\out\\", "out"), ('"E:\\quoted out\\"', "quoted out")],
    ids=["trailing-backslash", "quoted"],
)
def test_target_ending_in_backslash_restores(
    tmp_path: Path, answer: str, folder: str,
) -> None:
    """#615: restore.bat passes the folder as --restore-folder "<folder>", so
    "E:\\out\\" ended in \\", which the program reads as a quote: the
    folder name swallowed every later argument.  The script drops typed
    quotes and trailing backslashes.  A whole drive is refused:
    test_whole_drive_target_is_asked_again."""
    import sys
    if not RESTORE_EXE.is_file():
        pytest.skip(f"{RESTORE_EXE} not present")
    sys.path.insert(0, str(REPO_ROOT / "recovery" / "tests"))
    import test_e2e  # sibling fixture builder

    repo = tmp_path / "repo-src"
    test_e2e.build_repo(repo, "test", {"proof.txt": b"target folder\n"})
    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)
    meta = tmp_path / "meta"
    _make_meta_tree(meta, repo_src=repo)
    _map_drive(prefix, "e", meta)

    res = _run_bat(
        env, "e",
        stdin_data=answer + "\n",
        extra_env={"LCSAS_PASSWORD": "test"},
    )
    out = res.stdout + res.stderr
    assert res.returncode == 0, f"rc={res.returncode}\n--- output ---\n{out}"
    assert f" restored to:\n    E:\\{folder}\n" in out, out  # "1 file", "N files"
    proof = meta / folder / "proof.txt"
    assert proof.is_file() and proof.read_bytes() == b"target folder\n", out


def test_whole_drive_target_is_asked_again(tmp_path: Path) -> None:
    """#615: a whole drive such as E:\\ is refused and the question asked
    again.  Tier 1 makes the folder with mkdir and accepts only "already
    exists"; Windows answers "access denied" for the top of a drive, so
    the restore would stop the same way on every run.  Here stdin is at
    its end by the second question, so the empty answer takes the
    default folder."""
    env, meta = _fixture_meta(tmp_path)
    res = _run_bat(
        env, "e",
        stdin_data="E:\\\n",
        extra_env={"LCSAS_PASSWORD": "test"},
    )
    out = res.stdout + res.stderr
    assert res.returncode == 0, f"rc={res.returncode}\n--- output ---\n{out}"
    assert "E:\\ is a whole drive, not a folder." in out, out
    assert "for example E:\\restored" in out, out
    assert out.count("Restore to which folder?") == 2, out
    assert "\\Documents\\restored" in out, out
    # Nothing was written to the top of E:.
    assert not (meta / ".lcsas-restore-marker").exists(), out


def test_target_left_in_the_environment_is_ignored(tmp_path: Path) -> None:
    """#615: `set /p` keeps the old value on an empty answer, so a TARGET
    already in the caller's environment silently replaced the default
    folder.  restore.bat now clears it before asking."""
    env, meta = _fixture_meta(tmp_path)
    res = _run_bat(
        env, "e",
        stdin_data="\n",
        extra_env={"LCSAS_PASSWORD": "test", "TARGET": "E:\\from-env"},
    )
    out = res.stdout + res.stderr
    assert res.returncode == 0, f"rc={res.returncode}\n--- output ---\n{out}"
    assert not (meta / "from-env").exists(), out
    assert "\\Documents\\restored" in out, out


def test_finished_with_errors_is_reported_as_finished(tmp_path: Path) -> None:
    """#799: tier 1 "finished with errors" (exit 4 since #872, a name
    Windows cannot store listed in RESTORE_FAILURES.txt) is a restore
    that FINISHED:
    restore.bat says how many items were not restored and where the
    list is, gives no carry-on advice, does not run tier 2, and exits 4."""
    import shutil as _sh
    if not RESTORE_EXE.is_file():
        pytest.skip(f"{RESTORE_EXE} not present")
    if not _sh.which("rustic"):
        pytest.skip("rustic not on PATH")
    from tests.recovery_hardening._diff_helpers import build_rustic_repo

    src = tmp_path / "src"
    src.mkdir()
    (src / "ok.txt").write_text("kept\n")
    (src / "a:b.txt").write_text("Windows cannot store this name\n")
    pw = tmp_path / "pw"
    pw.write_text("test-password\n")
    repo = tmp_path / "rusticrepo"
    build_rustic_repo(src, repo, pw)

    prefix = tmp_path / "wineprefix"
    env = _init_prefix(prefix)
    meta = tmp_path / "meta"
    _make_meta_tree(meta, repo_src=repo)
    bin_arch = meta / "recovery" / "bin" / "x86_64-pc-windows-gnu"
    (bin_arch / "rustic-static.exe").write_bytes(b"MZ decoy")
    _map_drive(prefix, "e", meta)

    res = _run_bat(env, "e", stdin_data="E:\\restored\n",
                   extra_env={"LCSAS_PASSWORD": "test-password"})
    out = res.stdout + res.stderr
    assert res.returncode == 4, f"rc={res.returncode}\n--- output ---\n{out}"
    # #1002: "entries", and what one can be.  rc14 Q3: no count of the
    # script's own (the restore program's is the only number).
    assert "The restore finished, but some entries could not be restored." in out, out
    assert "1 entry could not be restored" not in out, out
    assert "An entry can be a whole folder: the files inside it are missing too." in out, out
    assert "E:\\restored\\RESTORE_FAILURES.txt" in out, out
    assert "stopped before it finished" not in out, out
    assert "[tier 2]" not in out and "trying tier 2" not in out, out
    restored = [p.name for p in (meta / "restored").rglob("*") if p.is_file()]
    assert "ok.txt" in restored, restored



def test_old_failures_list_is_removed_before_tier1(tmp_path: Path) -> None:
    """#799: a RESTORE_FAILURES.txt an earlier restore left (it starts
    with the tiers' "LCSAS " header) is removed before tier 1 runs, so a
    list there afterwards is this run's.  Here tier 1 fails before its
    walk (no such snapshot) and writes nothing: with the old list left
    in place, its exit 1 would read as "finished" (exit 4).  The id
    starts with the first 8 letters of the snapshot's, which is all the
    list of snapshots shows, so restore.bat's own check (#966) lets it
    through to tier 1, which finds no snapshot that starts with it."""
    env, meta = _fixture_meta(tmp_path)
    snap = sorted(p.name for p in (meta / "recovery" / "repo" / "snapshots").iterdir())[0]
    wrong = snap[:8] + ("0" if snap[8] != "0" else "1")
    target = meta / "restored"
    target.mkdir()
    (target / "RESTORE_FAILURES.txt").write_text(
        "LCSAS restore: items that were NOT restored.\n\npath\treason\tblob_id\n"
        "old\tname refused: an earlier run\t\n")
    run_env = {**env, "LCSAS_NO_RELOCATE": "1",
               "LCSAS_PLATFORM": "x86_64-pc-windows-gnu",
               "LCSAS_NEWEST_DISC_PROMPT": "0", "LCSAS_PASSWORD": "test",
               "LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER": "1"}
    res = subprocess.run(
        ["wine", "cmd", "/c", "E:\\recovery\\scripts\\restore.bat",
         "--snapshot", wrong],
        input="E:\\restored\n", env=run_env, capture_output=True,
        text=True, timeout=TIMEOUT)
    out = res.stdout + res.stderr
    assert "[tier 1] running" in out, out
    assert res.returncode not in (0, 4), f"rc={res.returncode}\n{out}"
    assert not (target / "RESTORE_FAILURES.txt").exists(), out
    assert "could not be restored" not in out, out
