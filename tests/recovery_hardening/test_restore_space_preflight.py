"""Hardening tests: restore-side free-space preflight [FMA-09].

The burn side checks staging free space before writing a byte;
until FMA-09 the restore side — the path the non-technical heir
actually walks — had no space check at all, so a too-small target
failed with ENOSPC *after* a long disc-swapping session.

These tests pin:

* ``restore.sh`` with a 1 MiB tmpfs ``--restore-folder`` and a catalog
  describing a much larger archive exits with the
  required-vs-available sizing message BEFORE any password or disc
  prompt;
* ``LCSAS_SKIP_SPACE_CHECK=1`` bypasses the check and proceeds to
  the next prompt (the password prompt);
* a target and pack cache on ONE filesystem need the sum of the two,
  on two filesystems each its own share, and what an earlier run
  already wrote counts (#660);
* the ``disc_locator.c`` drain guard refuses to drain into a cache
  on a critically-full (<10 % free) filesystem
  (``LCSAS_TEST_FULL_FS_DIR`` seam in the C unit test);
* the drain copy-failure branch (fs fills up MID-drain) unlinks the
  truncated destination — exercised by the C unit's
  ``RLIMIT_FSIZE`` case, which needs a roomy TMPDIR to get past the
  <10 %-free guard.

Skipped when the harness can't ``sudo mount``/``umount`` a tmpfs
(same gating as test_tier1_target_full.py); the C-unit tests also
skip when ``recovery/build/test_disc_locator`` has not been built.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import sqlite3
import subprocess
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_SH = REPO_ROOT / "recovery" / "scripts" / "restore.sh"
DISC_LOCATOR_TEST_BIN = REPO_ROOT / "recovery" / "build" / "test_disc_locator"

# Default rust-triple the script picks on Linux x86_64 hosts.
HOST_TARGET = "x86_64-unknown-linux-musl"

SIZING_SNIPPET = "Need about"


def _can_sudo_mount() -> bool:
    """True when we can mount/umount a tmpfs without prompting."""
    if shutil.which("mount") is None or shutil.which("umount") is None:
        return False
    res = subprocess.run(
        ["sudo", "-n", "true"], capture_output=True, timeout=5,
    )
    return res.returncode == 0


@contextlib.contextmanager
def _tmpfs(mnt: Path, size: str) -> Iterator[Path]:
    """Mount a user-writable tmpfs of ``size`` at ``mnt``; always unmount."""
    mnt.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["sudo", "mount", "-t", "tmpfs",
         "-o", f"size={size},uid={os.getuid()},gid={os.getgid()},mode=0700",
         "tmpfs", str(mnt)],
        check=True, capture_output=True, timeout=10,
    )
    try:
        yield mnt
    finally:
        subprocess.run(
            ["sudo", "umount", "-l", str(mnt)],
            capture_output=True, timeout=10,
        )
        with contextlib.suppress(OSError):
            mnt.rmdir()


def _make_repo_skeleton(root: Path, name: str) -> Path:
    """Minimal restic-format-shaped repo dir at root/<name>."""
    repo = root / name
    (repo / "keys").mkdir(parents=True)
    (repo / "index").mkdir()
    (repo / "data").mkdir()
    (repo / "snapshots").mkdir()
    (repo / "keys" / "stub_key").write_text("stub")
    return repo


def _install_stub_binary(recovery: Path, target: str, name: str) -> Path:
    """Stub tier binary.

    Mimics the two lcsas-restore behaviours the preflight relies on:
    ``--list-pending-packs`` prints the catalog "Total:" summary line
    (50 MB — far larger than the 1 MiB tmpfs targets used here); any
    other invocation echoes its argv (``ARG: ...``) and exits 0 so
    the tests can tell whether a tier actually ran.
    """
    bin_dir = recovery / "bin" / target
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / name
    stub.write_text(textwrap.dedent("""\
        #!/bin/sh
        for a in "$@"; do
            if [ "$a" = "--list-pending-packs" ]; then
                printf 'Pending packs by disc:\\n'
                printf 'Total: 3 packs, 50.0 MB. They are on 1 disc.\\n'
                exit 0
            fi
        done
        for a in "$@"; do printf 'ARG: %s\\n' "$a"; done
        exit 0
    """))
    stub.chmod(0o755)
    return stub


def _write_catalog(path: Path, total_bytes: int) -> None:
    """Real SQLite catalog with one repo ('alpha') and packs summing
    to ``total_bytes`` — read by the sqlite3-CLI derivation path when
    that tool is on PATH (the stub binary covers hosts without it)."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE repositories (
                repo_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                mirror_path TEXT NOT NULL DEFAULT '',
                encryption_key_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE packs (
                pack_id INTEGER PRIMARY KEY AUTOINCREMENT,
                sha256 TEXT UNIQUE NOT NULL,
                size_bytes INTEGER NOT NULL,
                repo_id TEXT NOT NULL,
                is_pruned INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.execute(
            "INSERT INTO repositories (repo_id, name) VALUES ('alpha', 'alpha')"
        )
        conn.execute(
            "INSERT INTO packs (sha256, size_bytes, repo_id) VALUES (?, ?, 'alpha')",
            ("aa" * 32, total_bytes),
        )
        conn.commit()
    finally:
        conn.close()


def _recovery_fixture(tmp_path: Path) -> Path:
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    _install_stub_binary(recovery, HOST_TARGET, "lcsas-restore")
    _make_repo_skeleton(recovery / "metadata", "alpha")
    _write_catalog(recovery / "catalog.db", 50 * 1024 * 1024)
    return recovery


def _env(**extra: str) -> dict[str, str]:
    env = {
        **os.environ,
        "LCSAS_MOUNT_DIRS": "",
        "LCSAS_NO_RELOCATE": "1",
    }
    for var in (
        "LCSAS_PASSWORD",
        "LCSAS_PASSWORD_FILE",
        "LCSAS_SKIP_SPACE_CHECK",
        "LCSAS_PACK_CACHE_DIR",
    ):
        env.pop(var, None)
    env.update(extra)
    return env


# ── restore.sh: tiny tmpfs target refused before any prompt ──────────


def test_restore_sh_refuses_tiny_target_before_password(tmp_path: Path) -> None:
    """A 1 MiB tmpfs target vs a 50 MB archive must exit with the
    required-vs-available message BEFORE the password prompt fires."""
    if not _can_sudo_mount():
        pytest.skip("passwordless sudo + mount/umount required")
    recovery = _recovery_fixture(tmp_path)

    with _tmpfs(Path(f"/tmp/lcsas-fma09-target-{os.getpid()}"), "1m") as mnt:
        res = subprocess.run(
            ["sh", str(RESTORE_SH), "--restore-folder",
             str(mnt / "restored"), str(recovery)],
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True,
            env=_env(), timeout=30,
            start_new_session=True,
        )

    assert res.returncode != 0, (
        f"a too-small target must abort the restore; got rc=0.\n"
        f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    )
    assert SIZING_SNIPPET in res.stderr, (
        f"the refusal must show the required-vs-available sizing line.\n"
        f"stderr:\n{res.stderr}"
    )
    assert "MB" in res.stderr and "available" in res.stderr, (
        f"the sizing line must name both sizes (50 MB archive vs 1 MiB "
        f"target).\nstderr:\n{res.stderr}"
    )
    assert "Password:" not in res.stderr, (
        f"the space check must fire BEFORE the password prompt — an heir "
        f"must not type a secret into a doomed run.\nstderr:\n{res.stderr}"
    )
    assert "ARG: " not in res.stdout, (
        f"no tier may run when the target is too small.\nstdout:\n{res.stdout}"
    )
    assert "LCSAS_SKIP_SPACE_CHECK" in res.stderr, (
        f"the refusal must name the bypass knob.\nstderr:\n{res.stderr}"
    )


def test_skip_space_check_proceeds_to_password_prompt(tmp_path: Path) -> None:
    """LCSAS_SKIP_SPACE_CHECK=1 bypasses the check: the run reaches the
    next prompt (Password:) despite the too-small target."""
    if not _can_sudo_mount():
        pytest.skip("passwordless sudo + mount/umount required")
    recovery = _recovery_fixture(tmp_path)

    with _tmpfs(Path(f"/tmp/lcsas-fma09-skip-{os.getpid()}"), "1m") as mnt:
        res = subprocess.run(
            ["sh", str(RESTORE_SH), "--restore-folder",
             str(mnt / "restored"), str(recovery)],
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True,
            env=_env(LCSAS_SKIP_SPACE_CHECK="1"), timeout=30,
            start_new_session=True,
        )

    assert SIZING_SNIPPET not in res.stderr, (
        f"LCSAS_SKIP_SPACE_CHECK=1 must silence the sizing refusal.\n"
        f"stderr:\n{res.stderr}"
    )
    assert "Password:" in res.stderr, (
        f"with the check skipped the run must reach the password prompt.\n"
        f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    )


# ── restore.sh: target and pack cache on one or two disks (#660) ─────
#
# The fixture's catalog says 50 MB.  An 80 MiB tmpfs holds one 50 MB
# share but not two, so it tells "needs the sum" from "needs one".


def _run_restore_sh(recovery: Path, target: Path, cache: Path) -> subprocess.CompletedProcess[str]:
    """restore.sh with the pack cache at ``cache`` and its tools folder
    beside the fixture, not in the home folder."""
    return subprocess.run(
        ["sh", str(RESTORE_SH), "--restore-folder", str(target), str(recovery)],
        stdin=subprocess.DEVNULL,
        capture_output=True, text=True,
        env=_env(LCSAS_PACK_CACHE_DIR=str(cache),
                 LCSAS_TOOLS_DIR=str(recovery.parent / "tools")),
        timeout=30, start_new_session=True,
    )


def test_sizes_are_said_in_the_megabytes_of_the_disc_box(
        tmp_path: Path) -> None:
    """#1227: 1 MB is 1000000 bytes wherever a size is said: in tier 1's
    "Total:" line, which restore.sh counts from, in restore.sh, and in
    restore.bat (they said MB and GB of three kinds).  1000000000 bytes
    is "1.0 GB" in both scripts."""
    sh = RESTORE_SH.read_text(encoding="utf-8")
    functions = "".join(
        re.search(rf"^{name}\(\) \{{.*?^\}}\n", sh, re.M | re.S)[0]
        for name in ("human_kb", "pending_kb"))
    stub = tmp_path / "lcsas-restore"
    stub.write_text("#!/bin/sh\necho \"Total: 2 packs, $MB MB.\"\n")
    stub.chmod(0o755)

    def said(mb: str) -> str:
        return subprocess.run(
            ["sh", "-c", functions + 'human_kb "$(pending_kb)"'],
            env={**os.environ, "_RESTORE_BIN_PROBE": str(stub), "MB": mb,
                 "REPO": "r", "catalog_local": "c"},
            capture_output=True, text=True, timeout=30, check=True).stdout

    assert [said(mb) for mb in ("0.2", "50.0", "900.0", "1000.0", "25000.0")
            ] == ["1 MB", "50 MB", "900 MB", "1.0 GB", "25.0 GB"]

    # restore.bat, whose arithmetic wine runs (test_restore_bat_free_space_
    # wine.py): what tier 1 says is what it uses, and 1000 MB is 1.0 GB.
    bat = (RESTORE_SH.with_name("restore.bat")).read_text(encoding="utf-8")
    assert 'set /a "SP_REQ=SP_MIB + 1"\n' in bat
    human = bat.split("\n:sp_human\n")[1].split("goto :eof\n")[0]
    assert 'set /a "SP_G=%~1 / 1000, SP_D=(%~1 %% 1000) / 100"' in human
    assert "1048576" not in bat


def test_same_disk_needs_target_plus_cache(tmp_path: Path) -> None:
    """#660: with the target and the pack cache on ONE filesystem the
    check skipped the second directory, so it asked for 50 MB where the
    restore needs 100 MB.  An 80 MiB disk must now be refused before the
    password prompt, and the message must say why it needs the sum."""
    if not _can_sudo_mount():
        pytest.skip("passwordless sudo + mount/umount required")
    recovery = _recovery_fixture(tmp_path)

    with _tmpfs(Path(f"/tmp/lcsas-660-same-{os.getpid()}"), "80m") as mnt:
        res = _run_restore_sh(recovery, mnt / "restored", mnt / "cache")

    assert res.returncode == 1, (
        f"80 MiB cannot hold a 50 MB restore AND its 50 MB pack cache.\n"
        f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    )
    assert SIZING_SNIPPET in res.stderr, res.stderr
    assert "100 MB" in res.stderr, (
        f"the refusal must ask for the sum of the two (2 x 50 MB).\n"
        f"stderr:\n{res.stderr}"
    )
    assert "on the same disk" in res.stderr, res.stderr
    assert "Password:" not in res.stderr, res.stderr
    assert "ARG: " not in res.stdout, res.stdout


def test_same_disk_counts_what_an_earlier_run_wrote(tmp_path: Path) -> None:
    """A restore that carries on already holds part of the archive: the
    packs in the cache, the files in a target with the restore marker.
    Those count, or a restore that stopped half-way could never carry
    on on the disk it filled.  120 MiB with 40 MB in the cache and 40 MB
    of restored files leaves 40 MB free: 10 + 10 MB still needed, so it
    goes on (counting nothing, it would ask for 100 MB)."""
    if not _can_sudo_mount():
        pytest.skip("passwordless sudo + mount/umount required")
    recovery = _recovery_fixture(tmp_path)

    with _tmpfs(Path(f"/tmp/lcsas-660-resume-{os.getpid()}"), "120m") as mnt:
        (mnt / "cache" / "ab").mkdir(parents=True)
        (mnt / "cache" / "ab" / "ab01").write_bytes(b"\0" * (40 * 1024 * 1024))
        (mnt / "restored").mkdir()
        (mnt / "restored" / ".lcsas-restore-marker").write_text("alpha\n")
        (mnt / "restored" / "half.bin").write_bytes(b"\0" * (40 * 1024 * 1024))
        res = _run_restore_sh(recovery, mnt / "restored", mnt / "cache")

    assert SIZING_SNIPPET not in res.stderr, (
        f"what the earlier run wrote must count towards the restore.\n"
        f"stderr:\n{res.stderr}"
    )
    assert "Password:" in res.stderr, (
        f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    )


def test_two_disks_each_need_their_own_share(tmp_path: Path) -> None:
    """#660: on two filesystems each needs only its own 50 MB, so two
    80 MiB disks pass; a 1 MiB cache disk is refused by name while the
    roomy target disk is not named."""
    if not _can_sudo_mount():
        pytest.skip("passwordless sudo + mount/umount required")
    recovery = _recovery_fixture(tmp_path)
    pid = os.getpid()

    with _tmpfs(Path(f"/tmp/lcsas-660-t-{pid}"), "80m") as tmnt, \
            _tmpfs(Path(f"/tmp/lcsas-660-c-{pid}"), "80m") as cmnt:
        roomy = _run_restore_sh(recovery, tmnt / "restored", cmnt / "cache")
    assert SIZING_SNIPPET not in roomy.stderr, (
        f"two 80 MiB disks each hold their 50 MB share.\n"
        f"stderr:\n{roomy.stderr}"
    )
    assert "Password:" in roomy.stderr, (
        f"stdout:\n{roomy.stdout}\nstderr:\n{roomy.stderr}"
    )

    with _tmpfs(Path(f"/tmp/lcsas-660-t2-{pid}"), "80m") as tmnt, \
            _tmpfs(Path(f"/tmp/lcsas-660-c2-{pid}"), "1m") as cmnt:
        short = _run_restore_sh(recovery, tmnt / "restored", cmnt / "cache")
        cache_dir = str(cmnt / "cache")
        target_dir = str(tmnt / "restored")
    assert short.returncode == 1, short.stderr
    lines = [ln for ln in short.stderr.splitlines() if SIZING_SNIPPET in ln]
    assert len(lines) == 1 and cache_dir in lines[0], (
        f"only the too-small cache disk may be named.\n"
        f"stderr:\n{short.stderr}"
    )
    assert target_dir not in lines[0], short.stderr
    assert "on the same disk" not in short.stderr, short.stderr
    assert "Password:" not in short.stderr, short.stderr


# ── disc_locator.c drain guard + mid-drain fs-full (C unit seams) ─────


def test_disc_locator_drain_guard_on_critically_full_fs(tmp_path: Path) -> None:
    """The drain guard must refuse a cache whose drive has no room for
    the disc plus the margin (5 % of the drive, at most 1 GiB, #634):
    warning on stderr, no pack copied, locate still succeeds (asserted
    inside the C unit via the LCSAS_TEST_FULL_FS_DIR seam)."""
    if not _can_sudo_mount():
        pytest.skip("passwordless sudo + mount/umount required")
    if not DISC_LOCATOR_TEST_BIN.is_file():
        pytest.skip("recovery/build/test_disc_locator not built "
                    "(run `make -C recovery`)")

    with _tmpfs(Path(f"/tmp/lcsas-fma09-full-{os.getpid()}"), "1m") as mnt:
        # Fill the 1 MiB tmpfs to ~98 %: less than the 5 % margin free.
        (mnt / "filler").write_bytes(b"\0" * (1000 * 1024))
        res = subprocess.run(
            [str(DISC_LOCATOR_TEST_BIN)],
            env={**os.environ, "LCSAS_TEST_FULL_FS_DIR": str(mnt)},
            capture_output=True, text=True, timeout=60,
        )

    assert res.returncode == 0, (
        f"C unit assertions failed (truncated/dirty cache or broken "
        f"locate).\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    )
    assert "too little to copy disc" in res.stderr, (
        f"the critically-full guard must warn the operator once.\n"
        f"stderr:\n{res.stderr}"
    )
    assert "skipping critically-full drain-guard test" not in res.stderr, (
        f"the gated case must actually run (not self-skip).\n"
        f"stderr:\n{res.stderr}"
    )


def test_disc_locator_mid_drain_fs_full_unlinks_truncated(tmp_path: Path) -> None:
    """The RLIMIT_FSIZE drain case needs a roomy TMPDIR (>10 % free) to
    get past the guard; a fresh tmpfs guarantees that even on hosts
    whose /tmp is nearly full.  The C unit then asserts the truncated
    cache copy is unlinked and the locate still succeeds.

    The whole C unit runs with this TMPDIR, so the tmpfs must hold all
    of it, not just the RLIMIT case.  Its largest case (rc6 drain on
    first sight) copies 24 MiB into a cache: the copy must pass the
    16 MiB progress step to print a line midway, so it cannot be made
    smaller than that.  64 MiB leaves room for it with the >10 % free
    that the drain guard needs (16 MiB did not: #476 rc6 review)."""
    if not _can_sudo_mount():
        pytest.skip("passwordless sudo + mount/umount required")
    if not DISC_LOCATOR_TEST_BIN.is_file():
        pytest.skip("recovery/build/test_disc_locator not built "
                    "(run `make -C recovery`)")

    with _tmpfs(Path(f"/tmp/lcsas-fma09-roomy-{os.getpid()}"), "64m") as mnt:
        res = subprocess.run(
            [str(DISC_LOCATOR_TEST_BIN)],
            env={**os.environ, "TMPDIR": str(mnt)},
            capture_output=True, text=True, timeout=60,
        )

    assert res.returncode == 0, (
        f"C unit assertions failed.\nstdout:\n{res.stdout}\n"
        f"stderr:\n{res.stderr}"
    )
    assert "copy-failure branch is not exercised" not in res.stderr, (
        f"the roomy TMPDIR must let the RLIMIT case run for real.\n"
        f"stderr:\n{res.stderr}"
    )


# ── restore.sh: the tier-1 fallback really yields a size (#535) ──────


def _install_strict_stub(recovery: Path) -> Path:
    """A stub with tier 1's real argument check: --list-pending-packs
    without --repo DIR and --password-file FILE prints usage and exits 2
    (main.c), else it prints a "Total:" line far larger than any disk."""
    bin_dir = recovery / "bin" / HOST_TARGET
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "lcsas-restore"
    stub.write_text(textwrap.dedent("""\
        #!/bin/sh
        printf '%s\\n' "$*" >> "$(dirname "$0")/argv.log"
        repo=""; pw=""; lpp=0
        while [ $# -gt 0 ]; do
            case "$1" in
                --repo) repo="$2"; shift ;;
                --password-file) pw="$2"; shift ;;
                --list-pending-packs) lpp=1 ;;
            esac
            shift
        done
        if [ -z "$repo" ] || [ -z "$pw" ]; then
            echo "usage: lcsas-restore --repo DIR --password-file FILE ..." >&2
            exit 2
        fi
        if [ "$lpp" = 1 ]; then
            printf 'Total: 9 packs, 99999999.0 MB. They are on 3 discs.\\n'
            exit 0
        fi
        exit 0
    """))
    stub.chmod(0o755)
    return stub


def test_tier1_fallback_size_reaches_the_check(tmp_path: Path) -> None:
    """#535: with no usable sqlite3 answer, the preflight asks tier 1's
    --list-pending-packs for the size.  It called it without --repo and
    --password-file, tier 1 printed usage and exited 2 (stderr dropped),
    and the check silently passed.  A catalog the sqlite3 CLI cannot
    query forces the fallback; a ~95 TB total must stop the run."""
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    stub = _install_strict_stub(recovery)
    repo = _make_repo_skeleton(recovery / "metadata", "alpha")
    (recovery / "catalog.db").write_bytes(b"not a database, sqlite3 cannot query it")

    res = subprocess.run(
        ["sh", str(RESTORE_SH), "--restore-folder", str(tmp_path / "restored"), str(recovery)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        env=_env(), timeout=30, start_new_session=True,
    )

    calls = (stub.parent / "argv.log").read_text().splitlines()
    lpp = [c for c in calls if "--list-pending-packs" in c]
    assert lpp, f"the tier-1 fallback was never asked; calls: {calls}"
    assert f"--repo {repo}" in lpp[0] and "--password-file /dev/null" in lpp[0], lpp[0]
    assert res.returncode == 1, res.stderr
    assert SIZING_SNIPPET in res.stderr, res.stderr
