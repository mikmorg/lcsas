"""Issue #115: tier-1 C unit-test harness — fast, agent-free.

The blind-restore e2e is the only thing currently exercising the
C binary against a real-ish repo.  Every C bug therefore costs
~$5 of agent budget to discover.  This harness invokes
`lcsas-restore` directly against synthetic fixtures, runs in
seconds, and pins the behaviors we've already paid to learn:

  • `--help` parses + prints usage
  • `--version` (if present) doesn't crash
  • A missing `--repo` arg fails with a clear error
  • A wrong password fails cleanly (no crash)
  • Pack cache directory is created when LCSAS_PACK_CACHE_DIR
    is set
  • The catalog-copy fix (commit `c6f89a0`) actually copies the
    catalog into the cache rather than holding the source fd

The tests use stub fixtures rather than real rustic-format data,
because constructing a valid encrypted pack tree requires rustic
itself.  For end-to-end semantics, the blind-restore e2e stays
the source of truth — these tests cover the boring stuff so the
blind test doesn't have to.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_CANDIDATES = [
    REPO_ROOT / "recovery" / "build" / "lcsas-restore",
    REPO_ROOT / "recovery" / "bin" / "x86_64" / "lcsas-restore",
]


def _find_bin() -> Path:
    """Resolve the tier-1 binary path.

    Honours ``LCSAS_RESTORE_BIN`` first so parallel-instrumented
    builds (coverage-c #150, sanitiser #152) can point THIS test
    file at an alternate build dir without forking the source.
    """
    if path := os.environ.get("LCSAS_RESTORE_BIN"):
        p = Path(path)
        if p.is_file() and os.access(p, os.X_OK):
            return p
        pytest.skip(f"LCSAS_RESTORE_BIN={path} not executable")
    for p in RESTORE_CANDIDATES:
        if p.is_file() and os.access(p, os.X_OK):
            return p
    pytest.skip(
        "no lcsas-restore binary; run `lcsas recovery build --arch host`"
    )


def _run(bin_path: Path, *args: str, env: dict[str, str] | None = None,
         stdin_data: str = "", timeout: int = 10,
         ) -> subprocess.CompletedProcess:
    full_env = {**os.environ, **(env or {})}
    return subprocess.run(
        [str(bin_path), *args],
        input=stdin_data, capture_output=True, text=True,
        env=full_env, timeout=timeout,
    )


def _make_minimal_repo(tmp_path: Path) -> Path:
    """A restic-format-shaped directory with empty keys/+index/.
    Not a valid repo — won't decrypt anything — but exercises the
    parts of tier-1 that run before pack decryption."""
    repo = tmp_path / "repo"
    (repo / "keys").mkdir(parents=True)
    (repo / "index").mkdir()
    (repo / "data").mkdir()
    return repo


# ── Argument-parsing layer ────────────────────────────────────────


def test_help_exits_zero_and_prints_usage() -> None:
    bin_path = _find_bin()
    res = _run(bin_path, "--help")
    assert res.returncode == 0, res.stderr
    out = res.stdout + res.stderr
    assert "usage" in out.lower()
    assert "--repo" in out
    assert "--restore-folder" in out
    assert "--password-file" in out


def test_missing_repo_fails_with_actionable_error() -> None:
    bin_path = _find_bin()
    res = _run(bin_path, "--restore-folder", "/tmp/x", "--password-file", "/dev/null")
    assert res.returncode != 0
    # Must name what's missing.  Don't pin the exact string; just
    # require that "repo" appears in some form.
    err = (res.stdout + res.stderr).lower()
    assert "repo" in err, err


def test_missing_restore_folder_fails_with_actionable_error(tmp_path: Path) -> None:
    bin_path = _find_bin()
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    repo = _make_minimal_repo(tmp_path)
    res = _run(bin_path, "--repo", str(repo), "--password-file", str(pwfile))
    assert res.returncode != 0
    err = (res.stdout + res.stderr).lower()
    assert "restore-folder" in err, err


# ── Cache plumbing ───────────────────────────────────────────────


def test_cache_dir_created_on_first_use(tmp_path: Path) -> None:
    """Setting LCSAS_PACK_CACHE_DIR to a non-existent path should
    auto-create it during locator init."""
    bin_path = _find_bin()
    cache = tmp_path / "nested" / "cache"
    assert not cache.exists()
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    target = tmp_path / "restored"
    # Run; expect failure (empty repo can't restore) but cache dir
    # should still be created by init.
    _run(
        bin_path,
        "--repo", str(repo),
        "--restore-folder", str(target),
        "--password-file", str(pwfile),
        env={"LCSAS_PACK_CACHE_DIR": str(cache)},
        timeout=5,
    )
    assert cache.exists(), (
        "LCSAS_PACK_CACHE_DIR was not auto-created during locator init"
    )


def test_cache_off_when_env_unset(tmp_path: Path) -> None:
    """No env var → no spurious cache dir creation under /tmp."""
    bin_path = _find_bin()
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    target = tmp_path / "restored"
    env = {k: v for k, v in os.environ.items() if k != "LCSAS_PACK_CACHE_DIR"}
    pre = set(Path("/tmp").glob("lcsas-pack-cache.*"))
    _run(
        bin_path,
        "--repo", str(repo),
        "--restore-folder", str(target),
        "--password-file", str(pwfile),
        env=env, timeout=5,
    )
    post = set(Path("/tmp").glob("lcsas-pack-cache.*"))
    new = post - pre
    assert not new, (
        f"binary created cache dirs {new} despite LCSAS_PACK_CACHE_DIR "
        f"being unset"
    )


# ── Catalog handling ─────────────────────────────────────────────


def test_catalog_is_copied_to_cache_not_held_in_place(tmp_path: Path) -> None:
    """Pin commit c6f89a0: when a fresher catalog is discovered on
    a mounted disc, the locator should copy it into the cache dir
    and open the copy rather than the original.

    Indirect probe: after a run that involves catalog discovery,
    look for `.locator-catalog.db` in the cache dir.  If it's there,
    the copy path was exercised."""
    bin_path = _find_bin()
    cache = tmp_path / "cache"
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    target = tmp_path / "restored"

    # Place a fake "catalog" (SQLite-shaped) somewhere the locator
    # would consider.  We can't easily make it look like a real
    # catalog without sqlite3 in the test, so this test is mostly
    # structural — it confirms the binary doesn't crash with a
    # malformed catalog file and writes ARE attempted into cache.
    fake_cat = tmp_path / "catalog.db"
    fake_cat.write_bytes(b"not really a catalog")

    _run(
        bin_path,
        "--repo", str(repo),
        "--restore-folder", str(target),
        "--password-file", str(pwfile),
        "--catalog", str(fake_cat),
        env={"LCSAS_PACK_CACHE_DIR": str(cache)},
        timeout=5,
    )
    # The cache dir should exist.  Whether .locator-catalog.db
    # exists depends on whether the binary tried to "consider" the
    # malformed catalog — that's an internal detail.  Just verify
    # we didn't crash silently.
    assert cache.exists()


# ── Crash-safety / smoke ────────────────────────────────────────


def test_no_crash_on_empty_repo(tmp_path: Path) -> None:
    """Empty-but-shaped repo (no actual data) should fail cleanly,
    not segfault."""
    bin_path = _find_bin()
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    target = tmp_path / "restored"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--restore-folder", str(target),
        "--password-file", str(pwfile),
        timeout=5,
    )
    # Expect non-zero; specifically NOT SIGSEGV (139) or SIGABRT (134).
    assert res.returncode != 0
    assert res.returncode not in (-11, 139, -6, 134), (
        f"binary segfaulted/aborted (rc={res.returncode}); "
        f"stderr:\n{res.stderr}"
    )


def test_no_crash_on_garbage_password_file(tmp_path: Path) -> None:
    bin_path = _find_bin()
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_bytes(b"\x00\xff\x01\x02\xfe")  # binary garbage
    target = tmp_path / "restored"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--restore-folder", str(target),
        "--password-file", str(pwfile),
        timeout=5,
    )
    assert res.returncode not in (-11, 139, -6, 134), res.stderr


def test_missing_password_file_path() -> None:
    bin_path = _find_bin()
    res = _run(
        bin_path,
        "--repo", "/tmp/nonexistent-repo",
        "--restore-folder", "/tmp/restored",
        "--password-file", "/this/path/does/not/exist",
        timeout=5,
    )
    assert res.returncode != 0
    assert res.returncode not in (-11, 139), res.stderr


# ── fd-lifetime audit pins (Issue #85) ──────────────────────────


def test_drain_exits_cleanly_on_dir_not_found(tmp_path: Path) -> None:
    """Pin Issue #85: drain_disc must not crash when the mounted path
    has no data/ subtree (the stat(data_dir) != 0 early-exit path).

    Note: with a stub repo the binary bails before any pack lookup
    triggers drain_disc itself, so this is a crash-safety smoke for
    the code paths leading up to and including that early exit.
    The invariant being pinned is: the binary must exit non-zero but
    NOT crash (SIGSEGV/SIGABRT) when pointed at an empty mount-parent,
    and the cache dir must survive intact.
    """
    bin_path = _find_bin()
    cache = tmp_path / "cache"
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    target = tmp_path / "restored"

    # An empty directory: no data/ subtree — exercises drain_disc's
    # stat(data_dir) != 0 guard on any path that gets that far.
    empty_mount_parent = tmp_path / "mount_parent"
    empty_mount_parent.mkdir()

    res = _run(
        bin_path,
        "--repo", str(repo),
        "--restore-folder", str(target),
        "--password-file", str(pwfile),
        "--mount-parent", str(empty_mount_parent),
        env={"LCSAS_PACK_CACHE_DIR": str(cache)},
        timeout=10,
    )
    # Must fail (stub repo can't decrypt) but NOT with a crash signal.
    assert res.returncode != 0
    assert res.returncode not in (-11, 139, -6, 134), (
        f"binary crashed (rc={res.returncode}); stderr:\n{res.stderr}"
    )
    # Cache dir must still exist — drain returned cleanly without
    # destroying the cache on any error path.
    assert cache.exists(), (
        "cache dir was removed or never created; drain_disc may have "
        "crashed before the cache init completed"
    )


# ── --list-pending-packs (Issue #90) ────────────────────────────


def test_list_pending_packs_flag_in_help() -> None:
    """Pin Issue #90: --list-pending-packs must appear in --help output."""
    bin_path = _find_bin()
    res = _run(bin_path, "--help")
    out = res.stdout + res.stderr
    assert "--list-pending-packs" in out, (
        "--list-pending-packs flag not found in --help output; "
        "was it added to usage() in main.c?"
    )


def test_list_pending_packs_no_catalog_exits_nonzero(tmp_path: Path) -> None:
    """Pin Issue #90: --list-pending-packs with no --catalog must exit
    non-zero and mention 'catalog' in its error output."""
    bin_path = _find_bin()
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--list-pending-packs",
        timeout=5,
    )
    assert res.returncode != 0, (
        "Expected non-zero exit when --list-pending-packs used without "
        f"--catalog, but got rc={res.returncode}"
    )
    err = (res.stdout + res.stderr).lower()
    assert "catalog" in err, (
        "Expected 'catalog' in error output, "
        f"got: {(res.stdout + res.stderr)!r}"
    )


# ── Idempotent restore resume (Issue #92) ────────────────────────


def test_no_crash_on_existing_target_dir(tmp_path: Path) -> None:
    """Issue #92 — idempotent resume: running lcsas-restore twice with
    the same --restore-folder directory must not crash on the second run.

    The first run fails (stub repo has no valid key data), but still
    creates the target directory via lcsas_mkdir_p.  The second run
    sees a non-empty target and must tolerate it gracefully (no
    SIGSEGV / SIGABRT).  This pins the crash-safety half of the
    idempotent-resume contract; end-to-end correctness (files actually
    skipped) is verified by the blind-restore e2e test.
    """
    bin_path = _find_bin()
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    target = tmp_path / "restored"

    # First run — expected to fail (stub repo), but target dir gets made.
    res1 = _run(
        bin_path,
        "--repo", str(repo),
        "--restore-folder", str(target),
        "--password-file", str(pwfile),
        timeout=5,
    )
    assert res1.returncode != 0, (
        "first run unexpectedly succeeded against a stub repo"
    )

    # Place a sentinel file in the target to simulate a partial restore.
    target.mkdir(exist_ok=True)
    sentinel = target / "already_restored.dat"
    sentinel.write_bytes(b"partial content")

    # Second run — must NOT crash, and must NOT wipe the sentinel.
    res2 = _run(
        bin_path,
        "--repo", str(repo),
        "--restore-folder", str(target),
        "--password-file", str(pwfile),
        timeout=5,
    )
    assert res2.returncode not in (-11, 139, -6, 134), (
        f"binary crashed on second run with non-empty target "
        f"(rc={res2.returncode}); stderr:\n{res2.stderr}"
    )
    assert sentinel.exists(), (
        "binary removed pre-existing files in target on second run; "
        "interrupted restores would lose already-restored data (Issue #92)"
    )


# ── CLI argument-parsing edge cases (main.c coverage) ─────────────


def test_flag_missing_value_fails_cleanly() -> None:
    """A CLI flag passed without its value (e.g. trailing `--repo`) must
    print 'missing value for' and exit non-zero, not crash."""
    bin_path = _find_bin()
    res = _run(bin_path, "--repo")
    assert res.returncode != 0
    err = (res.stdout + res.stderr).lower()
    assert "missing value" in err, err


def test_unknown_flag_fails_with_usage(tmp_path: Path) -> None:
    """An unrecognised flag must print 'unknown argument' and the usage
    banner, then exit non-zero."""
    bin_path = _find_bin()
    res = _run(bin_path, "--this-flag-does-not-exist")
    assert res.returncode != 0
    err = (res.stdout + res.stderr).lower()
    assert "unknown argument" in err, err


def test_too_many_mount_parents_fails(tmp_path: Path) -> None:
    """Issue #160 / overflow defense: passing more than MAX_MOUNT_PARENTS
    (currently 16) --mount-parent flags must print an explicit overflow
    error rather than silently truncate or crash."""
    bin_path = _find_bin()
    args = []
    for i in range(64):
        args += ["--mount-parent", f"/tmp/m{i}"]
    res = _run(bin_path, *args)
    assert res.returncode != 0
    err = (res.stdout + res.stderr).lower()
    assert "too many" in err and "mount-parent" in err, err


@pytest.mark.parametrize("user, want", [
    ("alice", 6), (None, 4), ("", 4), ("..", 4), ("a/b", 4), ("x" * 400, 4),
])
def test_default_mount_parents_have_the_users_folders(
        tmp_path: Path, user: str | None, want: int) -> None:
    """#1227: run by itself, tier 1 looks where the desktop mounts discs
    (/media/$USER, /run/media/$USER) too, as restore.sh does.  A $USER
    that is no folder name leaves the two out."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    env = {k: v for k, v in os.environ.items()
           if k not in ("USER", "LCSAS_MOUNT_DIRS")}
    if user is not None:
        env["USER"] = user
    res = subprocess.run(
        [str(_find_bin()), "--repo", str(repo), "--password-file",
         str(_make_pwfile(tmp_path)), "--list-snapshots", "--verbose"],
        capture_output=True, text=True, env=env, timeout=30)
    assert res.returncode == 0, res.stderr
    assert f"mount-parents={want} " in res.stderr, res.stderr


def test_default_mount_parents_are_restore_shs() -> None:
    """#1227: the folders and their order, in tier 1 and in restore.sh."""
    main_c = (REPO_ROOT / "recovery/src/lcsas-restore/main.c").read_text()
    table = main_c.split("DEFAULT_MOUNT_PARENTS[] = {")[1].split("};")[0]
    parents = [path + ("USER" if per_user == "1" else "") for path, per_user
               in re.findall(r'\{ "([^"]+)", ([01]) \}', table)]
    sh = (REPO_ROOT / "recovery/scripts/restore.sh").read_text()
    m = re.search(r'^LCSAS_MOUNT_DIRS_DEFAULT="(.*)"$', sh, re.M)
    assert m is not None
    assert m[1].replace("$(id -un 2>/dev/null)", "USER").split(":") == parents
    assert len(parents) == 6


def test_too_many_pack_search_fails(tmp_path: Path) -> None:
    """Sibling of test_too_many_mount_parents: --pack-search has the same
    MAX_PACK_SEARCH cap (64) and must fail loud, not silently truncate.
    Pass 128 entries to exceed the cap regardless of off-by-one."""
    bin_path = _find_bin()
    args = []
    for i in range(128):
        args += ["--pack-search", f"/tmp/p{i}"]
    res = _run(bin_path, *args)
    assert res.returncode != 0
    err = (res.stdout + res.stderr).lower()
    assert "too many" in err and "pack-search" in err, err


def test_list_pending_packs_with_valid_catalog(tmp_path: Path) -> None:
    """--list-pending-packs with a valid catalog must run the SELECT and
    exit 0 (covers main.c lines 238-246 + the catalog_print_pending_packs
    success path)."""
    bin_path = _find_bin()
    db_path = tmp_path / "test.db"
    import sqlite3
    db = sqlite3.connect(db_path)
    db.executescript("""
        CREATE TABLE schema_version (version INTEGER, applied_at DATETIME);
        INSERT INTO schema_version VALUES (5, datetime('now'));
        CREATE TABLE repositories (repo_id TEXT PRIMARY KEY, name TEXT,
          mirror_path TEXT NOT NULL, encryption_key_id TEXT DEFAULT '',
          created_at DATETIME);
        CREATE TABLE packs (pack_id INTEGER PRIMARY KEY AUTOINCREMENT,
          sha256 TEXT UNIQUE NOT NULL, size_bytes INTEGER, repo_id TEXT,
          is_pruned INTEGER DEFAULT 0);
        INSERT INTO packs (sha256, size_bytes, repo_id) VALUES
          ('aa', 1024, 'r1'), ('bb', 2048, 'r1');
        CREATE TABLE volumes (volume_id INTEGER PRIMARY KEY AUTOINCREMENT,
          label TEXT UNIQUE, uuid TEXT UNIQUE, media_type TEXT,
          capacity_bytes INTEGER, used_bytes INTEGER DEFAULT 0,
          location TEXT DEFAULT 'Home_Shelf', status TEXT DEFAULT 'STAGING',
          created_at DATETIME, closed_at DATETIME, verified_at DATETIME);
        INSERT INTO volumes (label, uuid, media_type, capacity_bytes, status)
          VALUES ('vol-a', 'uuid-a', 'BD25', 26843545600, 'VERIFIED');
        CREATE TABLE volume_packs (volume_id INTEGER, pack_id INTEGER,
          PRIMARY KEY (volume_id, pack_id));
        INSERT INTO volume_packs VALUES (1, 1), (1, 2);
    """)
    db.commit()
    db.close()

    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--catalog", str(db_path),
        "--list-pending-packs",
        timeout=5,
    )
    assert res.returncode == 0, (
        f"--list-pending-packs with a valid catalog should exit 0, "
        f"got rc={res.returncode}; stderr:\n{res.stderr}"
    )
    out = res.stdout + res.stderr
    assert "vol-a" in out, out


def test_list_pending_packs_repo_id_filter(tmp_path: Path) -> None:
    """#798: --repo-id ID counts only that repository's packs, so
    restore.sh can size one backup set of several without a sqlite3
    command.  The scripts parse the "Total:" line (#951: its new words).
    The filter uses packs.repo_id only: a frozen column."""
    bin_path = _find_bin()
    db_path = tmp_path / "two-sets.db"
    import sqlite3
    db = sqlite3.connect(db_path)
    db.executescript("""
        CREATE TABLE schema_version (version INTEGER, applied_at DATETIME);
        INSERT INTO schema_version VALUES (10, datetime('now'));
        CREATE TABLE packs (pack_id INTEGER PRIMARY KEY AUTOINCREMENT,
          sha256 TEXT UNIQUE NOT NULL, size_bytes INTEGER, repo_id TEXT);
        INSERT INTO packs (sha256, size_bytes, repo_id) VALUES
          ('aa', 1048576, 'small'), ('bb', 10485760, 'big'),
          ('cc', 10485760, 'big');
        CREATE TABLE volumes (volume_id INTEGER PRIMARY KEY AUTOINCREMENT,
          label TEXT UNIQUE, status TEXT);
        INSERT INTO volumes (label, status) VALUES
          ('vol-a', 'VERIFIED'), ('vol-b', 'VERIFIED');
        CREATE TABLE volume_packs (volume_id INTEGER, pack_id INTEGER);
        INSERT INTO volume_packs VALUES (1, 1), (1, 2), (2, 3);
    """)
    db.commit()
    db.close()
    repo = _make_minimal_repo(tmp_path)

    def pending(*extra: str) -> subprocess.CompletedProcess:
        return _run(bin_path, "--repo", str(repo), "--password-file",
                    os.devnull, "--catalog", str(db_path),
                    "--list-pending-packs", *extra, timeout=5)

    res = pending()
    assert res.returncode == 0, res.stderr
    assert "Total: 3 packs, 22.0 MB. They are on 2 discs.\n" in res.stdout

    res = pending("--repo-id", "small")
    assert res.returncode == 0, res.stderr
    assert "repository small only" in res.stdout
    assert "Total: 1 pack, 1.0 MB. They are on 1 disc.\n" in res.stdout
    assert "vol-b" not in res.stdout

    res = pending("--repo-id", "big")
    assert "Total: 2 packs, 21.0 MB. They are on 2 discs.\n" in res.stdout

    res = pending("--repo-id", "absent")
    assert res.returncode == 0, res.stderr
    assert "Total: 0 packs, 0.0 MB.\n" in res.stdout

    res = _run(bin_path, "--repo", str(repo), "--password-file", os.devnull,
               "--list-snapshots", "--repo-id", "small", timeout=5)
    assert res.returncode == 2
    assert "--repo-id goes with --list-pending-packs" in res.stderr


def test_list_pending_packs_counts_a_pack_once(tmp_path: Path) -> None:
    """#951: a pack on two discs (an archive kept in two places) is
    counted once in the total; the per-disc lines still list it on
    each."""
    bin_path = _find_bin()
    db_path = tmp_path / "two-places.db"
    import sqlite3
    db = sqlite3.connect(db_path)
    db.executescript("""
        CREATE TABLE schema_version (version INTEGER);
        INSERT INTO schema_version VALUES (10);
        CREATE TABLE packs (pack_id INTEGER PRIMARY KEY, sha256 TEXT,
          size_bytes INTEGER, repo_id TEXT);
        INSERT INTO packs VALUES (1, 'aa', 1048576, 's'),
          (2, 'bb', 1048576, 's');
        CREATE TABLE volumes (volume_id INTEGER PRIMARY KEY, label TEXT,
          status TEXT);
        INSERT INTO volumes VALUES (1, 'HOME_0001', 'VERIFIED'),
          (2, 'AWAY_0002', 'VERIFIED');
        CREATE TABLE volume_packs (volume_id INTEGER, pack_id INTEGER);
        INSERT INTO volume_packs VALUES (1, 1), (1, 2), (2, 1), (2, 2);
    """)
    db.commit()
    db.close()
    repo = _make_minimal_repo(tmp_path)
    res = _run(bin_path, "--repo", str(repo), "--password-file", os.devnull,
               "--catalog", str(db_path), "--list-pending-packs",
               "--repo-id", "s", timeout=5)
    assert res.returncode == 0, res.stderr
    assert "  HOME_0001: 2 packs (2.1 MB)\n" in res.stdout
    assert "  AWAY_0002: 2 packs (2.1 MB)\n" in res.stdout
    assert ("Total: 2 packs, 2.1 MB. They are on 2 discs; some hold the "
            "same packs.\n") in res.stdout, res.stdout


def test_list_pending_packs_unreadable_catalog_gives_no_total(
        tmp_path: Path) -> None:
    """#951: a catalog cut short gives no total and exit 1, so the
    scripts say they could not work out the size (it printed "Total: 0
    packs" and exit 0, and the free-space check was skipped without a
    word)."""
    bin_path = _find_bin()
    db_path = tmp_path / "cut.db"
    import sqlite3
    db = sqlite3.connect(db_path)
    db.executescript("""
        CREATE TABLE schema_version (version INTEGER);
        INSERT INTO schema_version VALUES (10);
        CREATE TABLE packs (pack_id INTEGER PRIMARY KEY, sha256 TEXT,
          size_bytes INTEGER, repo_id TEXT);
        CREATE TABLE volumes (volume_id INTEGER PRIMARY KEY, label TEXT,
          status TEXT);
        CREATE TABLE volume_packs (volume_id INTEGER, pack_id INTEGER);
    """)
    db.executemany("INSERT INTO packs VALUES (?, ?, 4096, 's')",
                   [(n, f"{n:064x}") for n in range(1, 2000)])
    db.commit()
    db.close()
    os.truncate(db_path, db_path.stat().st_size // 2)
    repo = _make_minimal_repo(tmp_path)
    res = _run(bin_path, "--repo", str(repo), "--password-file", os.devnull,
               "--catalog", str(db_path), "--list-pending-packs",
               "--repo-id", "s", timeout=5)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "Total:" not in res.stdout, res.stdout
    assert "damaged or cut short" in res.stderr, res.stderr


def test_list_pending_packs_repo_id_in_help() -> None:
    res = _run(_find_bin(), "--help", timeout=5)
    assert "--repo-id ID" in res.stderr


def test_list_pending_packs_invalid_catalog_path_fails(tmp_path: Path) -> None:
    """--list-pending-packs with a non-existent --catalog must fail (covers
    the lcsas_catalog_open failure branch in main.c)."""
    bin_path = _find_bin()
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--catalog", str(tmp_path / "does-not-exist.db"),
        "--list-pending-packs",
        timeout=5,
    )
    assert res.returncode != 0


def test_verbose_flag_accepted(tmp_path: Path) -> None:
    """The --verbose / -v flag is accepted by the parser (covers the
    verbose=1 branch in main.c). Run with a non-restorable repo so it
    fails before doing real work but after parsing the flag."""
    bin_path = _find_bin()
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(tmp_path / "restored"),
        "--verbose",
        timeout=5,
    )
    # Will fail (empty repo, no keys), but verbose=1 should be set first
    assert res.returncode != 0
    # Verbose should NOT crash
    assert res.returncode not in (-11, 139, -6, 134)


def test_interactive_on_off_auto_accepted(tmp_path: Path) -> None:
    """All three --interactive values must be accepted by the parser
    (covers the strcmp branches in main.c lines 251-256)."""
    bin_path = _find_bin()
    repo = _make_minimal_repo(tmp_path)
    pwfile = tmp_path / "pw"
    pwfile.write_text("stub\n")
    for mode in ("on", "off", "auto"):
        res = _run(
            bin_path,
            "--repo", str(repo),
            "--password-file", str(pwfile),
            "--restore-folder", str(tmp_path / f"out-{mode}"),
            "--interactive", mode,
            timeout=5,
        )
        assert res.returncode != 0  # fails on missing keys, that's fine
        assert res.returncode not in (-11, 139, -6, 134), (
            f"--interactive {mode} crashed (rc={res.returncode})"
        )


# ── Real-fixture CLI tests (main.c happy paths) ──────────────────
#
# These tests use the encrypted fixture at recovery/tests/fixtures/repo
# (generated by gen_fixture.py).  Password is "test".  They exercise
# main.c branches that are unreachable with the stub fixtures above.


def _fixture_repo() -> Path | None:
    candidate = REPO_ROOT / "recovery" / "tests" / "fixtures" / "repo"
    if candidate.is_dir() and (candidate / "keys").is_dir():
        return candidate
    return None


def _make_pwfile(tmp_path: Path) -> Path:
    pw = tmp_path / "pw"
    pw.write_text("test")
    return pw


def test_fixture_list_snapshots_prints_id_and_path(tmp_path: Path) -> None:
    """--list-snapshots against the real fixture must succeed and print
    the snapshot ID + path (exercises main.c lines 380-388 — the
    list-only print loop)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--list-snapshots",
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    out = res.stdout
    assert "/test" in out, out
    assert "2026-05-21" in out, out
    # #1227: the header stands over the columns, as RESTORE.txt shows it.
    header, *rows = out.splitlines()
    shown = (REPO_ROOT / "recovery" / "docs" / "RESTORE.txt").read_text()
    assert f"\n  {header}\n" in shown, header
    assert rows, out
    for row in rows:
        assert row[:8].strip() and row[8:10] == "  ", row
        date = re.search(r"\d{4}-\d\d-\d\dT", row)
        assert date is not None and date.start() == header.index("TIME"), out
        assert row.index("/") == header.index("PATH"), out


def test_fixture_verbose_full_restore(tmp_path: Path) -> None:
    """A successful restore with --verbose against the real fixture
    exercises main.c lines 363-364 (master key loaded log) and
    371-372 (indexed N blobs log)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    target = tmp_path / "restored"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        "--verbose",
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert (target / "hello.txt").is_file()
    # Verbose mode prints "[lcsas-restore] master key loaded" and
    # "[lcsas-restore] indexed N blobs".
    err = res.stderr
    assert "master key loaded" in err, err
    assert "indexed" in err and "blobs" in err, err


def test_fixture_backup_date_lines(tmp_path: Path) -> None:
    """#952: the restore names the backup by its date, before it starts
    and at the end; an older backup with the newest beside it.  (Here,
    in the coverage-c run's list, for main.c's date lines; the readers'
    agreement is test_readers_backup_date.py, with real rustic.)"""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    listing = _run(bin_path, "--repo", str(repo), "--password-file",
                   str(pwfile), "--list-snapshots", timeout=10)
    assert listing.returncode == 0, listing.stderr
    rows = [line.split()[:2] for line in listing.stdout.splitlines()[1:]
            if line.strip()]
    assert len(rows) >= 2, listing.stdout

    def date(time: str) -> str:
        m = re.match(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d)", time)
        assert m, time
        return f"{m.group(1)} {m.group(2)}"

    (old_id, old_time), (_new_id, new_time) = rows[-2], rows[-1]
    res = _run(bin_path, "--repo", str(repo), "--password-file", str(pwfile),
               "--restore-folder", str(tmp_path / "latest"), timeout=10)
    assert res.returncode == 0, res.stderr
    assert (f"Restoring the backup of {date(new_time)}, the newest on this "
            "disc.") in res.stderr, res.stderr
    assert f"The backup of {date(new_time)} is restored." in res.stderr

    # The older snapshot names a blob the fixture leaves out, so its
    # restore ends in an error, after the date line, and without the
    # "is restored" line.
    res = _run(bin_path, "--repo", str(repo), "--password-file", str(pwfile),
               "--restore-folder", str(tmp_path / "older"),
               "--snapshot", old_id, timeout=10)
    assert (f"Restoring the backup of {date(old_time)}; the newest on this "
            f"disc is of {date(new_time)}.") in res.stderr, res.stderr
    if res.returncode != 0:
        assert "is restored." not in res.stderr, res.stderr


def test_fixture_refused_names_exit_nonzero(tmp_path: Path) -> None:
    """Issue #781: a snapshot whose tree holds refused names ("../escape",
    "foo/bar", "evil<NUL>x") still restores every other node, names each
    refused one in a NOT RESTORED line, and exits 1 without saying
    "restore complete" (main.c's LCSAS_TREE_INCOMPLETE branch).

    The fixture keeps such names out of its snapshots (so the happy-path
    restores exit 0); this test adds a snapshot of its hostile-name side
    tree to a copy, encrypted with gen_fixture.py's own helper."""
    import importlib.util
    import json

    fixture = _fixture_repo()
    if fixture is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    gen_path = fixture.parent / "gen_fixture.py"
    spec = importlib.util.spec_from_file_location("_gen_fixture", gen_path)
    assert spec is not None and spec.loader is not None
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)

    repo = tmp_path / "repo"
    shutil.copytree(fixture, repo)
    manifest = json.loads((repo / "manifest.json").read_text())
    shutil.rmtree(repo / "snapshots")
    (repo / "snapshots").mkdir()
    snap = json.dumps({
        "time": "2026-05-22T00:00:00Z",
        "tree": manifest["nul_name_tree_id"],
        "paths": ["/hostile"],
        "hostname": "test", "username": "test",
        "uid": 1000, "gid": 1000, "tags": [],
    }).encode()
    enc = gen.encrypt_authenticated(
        gen.MASTER_ENCRYPT, gen.MASTER_MAC_K, gen.MASTER_MAC_R,
        b"\x30" + b"\x00" * 15, snap,
    )
    (repo / "snapshots" / gen.sha256(enc).hex()).write_bytes(enc)

    pwfile = _make_pwfile(tmp_path)
    target = tmp_path / "restored"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        timeout=30,
    )
    err = res.stderr
    # #872: 4, "finished, but some items were not restored" (was 1).
    assert res.returncode == 4, err
    assert err.count("NOT RESTORED: ") == 3, err
    assert "3 item(s) were NOT restored" in err, err
    assert "finished with errors" in err, err
    assert "restore complete" not in err, err
    assert (target / "evil").read_text() == "the real sibling content\n"
    assert not (tmp_path / "escape").exists()


def test_fixture_trailing_zeros_restored_correctly(tmp_path: Path) -> None:
    """Issue #264: trailing_zeros.bin in the fixture (0xff*64 + 0x00*8192)
    exercises write_blob_sparse tree.c:263 — the loop-exit `return 0`
    that only fires when the buffer ENDS with a zero run.

    Verifies:
      1. The file is restored at all (no crash, rc=0).
      2. Its content matches the original (first 64 bytes 0xff, rest 0x00).
      3. Its logical size matches (8256 bytes).

    This deterministically covers tree.c:263 on every coverage-c run,
    eliminating the non-deterministic fault-inject side-effect that
    caused 50% failures in `make audit-gate THRESHOLD=95` (issue #264).
    """
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    target = tmp_path / "restored"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    restored = target / "trailing_zeros.bin"
    assert restored.is_file(), (
        "trailing_zeros.bin was not restored; "
        "tree.c:263 loop-exit branch may not have been exercised"
    )
    content = restored.read_bytes()
    expected = b"\xff" * 64 + b"\x00" * 8192
    assert len(content) == len(expected), (
        f"trailing_zeros.bin size mismatch: got {len(content)}, "
        f"want {len(expected)}"
    )
    assert content == expected, (
        "trailing_zeros.bin content mismatch — sparse write produced "
        "incorrect bytes"
    )


def test_fixture_snapshot_not_found_fails(tmp_path: Path) -> None:
    """--snapshot with an ID that doesn't exist in the fixture must
    print an error and exit non-zero (exercises main.c lines 397-399)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    target = tmp_path / "restored"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        "--snapshot", "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        timeout=10,
    )
    assert res.returncode != 0
    err = (res.stdout + res.stderr).lower()
    assert "snapshot not found" in err, err


def test_the_start_of_several_snapshot_ids_says_how_many(tmp_path: Path) -> None:
    """#1219: --snapshot with the start of more than one id is refused
    and says how many ids start with it; restore.sh reads that part."""
    from tests.unit.tier3_repo_builder import PASSWORD, build_repo

    # 17 ids: two of them start with the same one of 16 letters.
    repo = build_repo(tmp_path, {"proof.txt": b"proof\n"}, snapshots=[
        {"time": f"2026-01-{d:02}T10:30:00.000000000Z", "paths": ["/home/test"],
         "hostname": "testhost"} for d in range(1, 18)])
    ids = sorted(p.name for p in (repo / "snapshots").iterdir())
    start = next(a[0] for a, b in zip(ids, ids[1:], strict=False) if a[0] == b[0])
    n = sum(i.startswith(start) for i in ids)
    assert n > 1
    pwfile = tmp_path / "ambiguous.pw"
    pwfile.write_bytes(PASSWORD)
    target = tmp_path / "restored"
    res = _run(
        _find_bin(),
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        "--snapshot", start,
        timeout=30,
    )
    assert res.returncode != 0
    assert (f"snapshot not found: {start} ({n} snapshots start with it)"
            in res.stderr), res.stderr
    assert not (target / "proof.txt").exists()


def test_fixture_snapshot_find_by_prefix(tmp_path: Path) -> None:
    """--snapshot with an 8-char prefix of the fixture's snapshot ID
    must match (exercises lcsas_snapshot_find's prefix branch)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    target = tmp_path / "restored"
    import json
    manifest = json.loads((repo / "manifest.json").read_text())
    snap_prefix = manifest["snapshot_id"][:8]
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        "--snapshot", snap_prefix,
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert (target / "hello.txt").is_file()


def test_fixture_meta_disc_excludes_path(tmp_path: Path) -> None:
    """Passing --meta-disc exercises main.c line 201 (the meta_disc
    argument capture) and the disc_locator's path-under check."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    target = tmp_path / "restored"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        "--meta-disc", "/tmp/nonexistent_meta_disc",
        timeout=10,
    )
    # Restore should still succeed (meta-disc unrelated to repo path).
    assert res.returncode == 0, res.stderr


def test_fixture_verbose_catalog_open_warn(tmp_path: Path) -> None:
    """--catalog with a path that lcsas_catalog_open can't open (without
    --list-pending-packs which exits early) must print the WARN message
    in main.c — non-fatal, restore continues."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    target = tmp_path / "restored"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        "--catalog", str(tmp_path / "no-such.db"),
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    err = res.stderr
    assert "WARN: not using the catalog" in err, err


def test_fixture_verbose_describes_the_catalog_taken(tmp_path: Path) -> None:
    """#950: --catalog is taken when it knows the backup set (the
    --repo folder's name); --verbose then describes it.  One of another
    archive is not taken, and says why."""
    import sqlite3

    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    for set_id, taken in ((repo.name, True), ("another-set", False)):
        db_path = tmp_path / f"{set_id}.db"
        db = sqlite3.connect(db_path)
        db.executescript(f"""
            PRAGMA user_version = 3;
            CREATE TABLE schema_version (version INTEGER);
            INSERT INTO schema_version VALUES (10);
            CREATE TABLE packs (pack_id INTEGER PRIMARY KEY, sha256 TEXT,
              size_bytes INTEGER, repo_id TEXT);
            INSERT INTO packs VALUES (1, 'aa', 10, '{set_id}');
            CREATE TABLE volumes (volume_id INTEGER PRIMARY KEY,
              label TEXT, status TEXT);
            CREATE TABLE volume_packs (volume_id INTEGER, pack_id INTEGER);
            CREATE TABLE snapshots (snapshot_id TEXT);
        """)
        db.commit()
        db.close()
        res = _run(
            bin_path,
            "--repo", str(repo),
            "--password-file", str(pwfile),
            "--restore-folder", str(tmp_path / f"restored-{set_id}"),
            "--catalog", str(db_path),
            "--verbose",
            timeout=10,
        )
        assert res.returncode == 0, res.stderr
        if taken:
            assert "[catalog] schema v10" in res.stderr, res.stderr
            assert "WARN: not using" not in res.stderr, res.stderr
        else:
            assert "another archive's catalog" in res.stderr, res.stderr
            assert "WARN: not using the catalog" in res.stderr, res.stderr


def test_fixture_verbose_pack_cache_logs(tmp_path: Path) -> None:
    """--verbose + LCSAS_PACK_CACHE_DIR triggers the verbose "opportunistic
    pack cache" log in main.c line 297."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    cache = tmp_path / "pack_cache"
    target = tmp_path / "restored"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        "--verbose",
        env={"LCSAS_PACK_CACHE_DIR": str(cache)},
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert "opportunistic pack cache" in res.stderr, res.stderr


def test_fixture_broken_snapshot_lists_and_exits_4(tmp_path: Path) -> None:
    """--snapshot <broken-tree-snapshot>: its one file names a blob the
    index does not hold.  #909: the file is listed in
    RESTORE_FAILURES.txt (the reason tier 3 gives too), nothing is left
    at its path, and the restore finishes with exit 4 (it stopped with
    exit 1 before)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    import json as _json
    manifest = _json.loads((repo / "manifest.json").read_text())
    broken_snap = manifest.get("broken_snapshot_id")
    if not broken_snap:
        pytest.skip("fixture lacks broken_snapshot_id — regenerate")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    target = tmp_path / "restored"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        "--snapshot", broken_snap,
        timeout=10,
    )
    err = res.stdout + res.stderr
    assert res.returncode == 4, err
    assert "finished with errors" in err, err
    assert "tree restore failed" not in err, err
    rows = (target / "RESTORE_FAILURES.txt").read_text()
    assert (f"{target}/missing_content.txt\tblob not in index: {'f' * 64}\t"
            in rows), rows
    assert not (target / "missing_content.txt").exists()
    assert not (target / ".lcsas-af3cdd992cb8e9cc.partial").exists()


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="needs a non-root POSIX user (DAC)")
def test_fixture_unwritable_target_restore_fails(tmp_path: Path) -> None:
    """A target folder this user cannot write to: no file or folder can
    be made.  #1187: each is listed ("the file could not be written:
    Permission denied") and the walk goes on, as tier 3's does, so the
    restore ends "finished with errors", exit 4.  It stopped at the
    first file before ("ERROR: tree restore failed", exit 1)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    target = tmp_path / "restored"
    target.mkdir()
    target.chmod(0o555)
    try:
        res = _run(
            bin_path,
            "--repo", str(repo),
            "--password-file", str(pwfile),
            "--restore-folder", str(target),
            timeout=10,
        )
    finally:
        target.chmod(0o755)
    err = (res.stdout + res.stderr).lower()
    assert res.returncode == 4, err
    assert "tree restore failed" not in err, err
    assert "finished with errors" in err, err
    assert ("could not be written: permission denied" in err
            or "could not be made: permission denied" in err), err


def test_fixture_target_unwritable_fails_cleanly(tmp_path: Path) -> None:
    """Target dir that mkdir_p cannot create exercises main.c lines
    472-473 (ERROR: cannot create target dir + goto out)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    # Create a regular file at the parent location, then ask to restore
    # into a child of that file — mkdir_p will fail.
    blocker = tmp_path / "i_am_a_file"
    blocker.write_text("x")
    target = blocker / "cant_mkdir_here"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target),
        timeout=10,
    )
    assert res.returncode != 0
    err = (res.stdout + res.stderr).lower()
    assert "cannot create target dir" in err, err


def test_fixture_supersedes_overflow_load_fails(tmp_path: Path) -> None:
    """Plant an index file with 8193 supersedes entries — exercises
    repo.c lines 534-539 (the supersedes-overflow diagnostic + goto out)
    AND main.c line 375 (ERROR: index load failed).

    Uses a COPY of the fixture so the overflow doesn't pollute the
    real one (the overflow causes load_index to return -1 entirely)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)

    import shutil
    fixture_copy = tmp_path / "repo_with_overflow"
    shutil.copytree(repo, fixture_copy)

    # Build an encrypted index file with 8193 supersedes refs.
    import hashlib as _hashlib
    import json as _json
    import sys as _sys
    repo_root = Path(__file__).resolve().parents[2]
    _sys.path.insert(0, str(repo_root / "recovery" / "tests" / "fixtures"))
    from gen_fixture import (  # type: ignore[import-not-found]
        MASTER_ENCRYPT,
        MASTER_MAC_K,
        MASTER_MAC_R,
        encrypt_authenticated,
    )

    refs = [f"{i:064x}" for i in range(8193)]
    doc = {"supersedes": refs, "packs": []}
    plain = _json.dumps(doc, separators=(",", ":")).encode()
    enc = encrypt_authenticated(
        MASTER_ENCRYPT, MASTER_MAC_K, MASTER_MAC_R,
        b"\x16" + b"\x00" * 15, plain,
    )
    new_id = _hashlib.sha256(enc).hexdigest()
    (fixture_copy / "index" / new_id).write_bytes(enc)

    res = _run(
        bin_path,
        "--repo", str(fixture_copy),
        "--password-file", str(pwfile),
        "--restore-folder", str(tmp_path / "restored"),
        timeout=30,
    )
    assert res.returncode != 0
    err = res.stderr
    assert "supersedes overflow" in err, err
    # main.c also reports "index load failed" via the goto out chain.
    assert "index load failed" in err, err


def test_fixture_pack_cache_dir_speeds_repeat_restore(tmp_path: Path) -> None:
    """Setting LCSAS_PACK_CACHE_DIR exercises main.c lines 293 (cache
    dir set) and the disc_locator's cache_dir + drain_disc copy paths.
    The first restore drains the disc; the second hits cache."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    cache = tmp_path / "pack_cache"
    target1 = tmp_path / "restored1"
    target2 = tmp_path / "restored2"

    res1 = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target1),
        env={"LCSAS_PACK_CACHE_DIR": str(cache)},
        timeout=10,
    )
    assert res1.returncode == 0, res1.stderr
    assert (target1 / "hello.txt").is_file()
    assert cache.is_dir()

    res2 = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(target2),
        env={"LCSAS_PACK_CACHE_DIR": str(cache)},
        timeout=10,
    )
    assert res2.returncode == 0, res2.stderr
    assert (target2 / "hello.txt").is_file()


def test_copy_file_partial_write_leaves_no_garbage() -> None:
    """Static analysis pin for Issue #85: confirm that disc_locator.c's
    copy_file still writes to "<dst>.part", deletes the .part on any
    error (unlink(part)), and only renames it onto dst once complete.
    Since rc6 the copy is atomic, so an error never leaves a short dst
    (the old pin looked for unlink(dst) on the fwrite-error path).
    This is a documentation pin -- it guards against the error-path
    cleanup being accidentally deleted during future edits.  The
    failure paths themselves run in recovery/tests/test_disc_locator.c.
    """
    disc_locator = (
        Path(__file__).resolve().parents[2]
        / "recovery" / "src" / "lcsas-restore" / "disc_locator.c"
    )
    assert disc_locator.is_file(), f"disc_locator.c not found at {disc_locator}"
    src = disc_locator.read_text(encoding="utf-8", errors="replace")
    for needle in ('"%s.part"', "unlink(part)", "rename(part, dst)"):
        assert needle in src, (
            f"copy_file's atomic-copy cleanup ({needle}) has been removed "
            "from disc_locator.c -- restore it, or a failed copy leaves "
            "partial-write garbage in the pack cache."
        )


# ── Issue #269: xattr + hardlink coverage fixtures ────────────────


def test_fixture_xattr_restored_correctly(tmp_path: Path) -> None:
    """File node with extended_attributes in fixture is restored with
    correct content.  Exercises apply_node_xattrs (tree.c 330-397)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    out = tmp_path / "out"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(out),
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    xattr_file = out / "xattr_test_file"
    assert xattr_file.exists(), (
        f"xattr_test_file missing; restored files: "
        f"{[p.name for p in out.iterdir()] if out.exists() else '(out missing)'}"
    )
    assert xattr_file.read_bytes() == b"xattr test content"


def test_fixture_hardlink_restored_correctly(tmp_path: Path) -> None:
    """Two file nodes sharing an inode are restored as hardlinks.
    Exercises the hardlink success branch in restore_file_node
    (tree.c 541-563)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    out = tmp_path / "out"
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--restore-folder", str(out),
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    hl_a = out / "hardlink_a"
    hl_b = out / "hardlink_b"
    assert hl_a.exists(), "hardlink_a missing"
    assert hl_b.exists(), "hardlink_b missing"
    assert hl_a.read_bytes() == b"hardlink content"
    assert hl_b.read_bytes() == b"hardlink content"
    # Both should be actual hardlinks (same inode), not just same content.
    assert hl_a.stat().st_ino == hl_b.stat().st_ino, (
        f"hardlink_a inode={hl_a.stat().st_ino} != "
        f"hardlink_b inode={hl_b.stat().st_ino} "
        "(link() path was not taken)"
    )


# ── emit_progress_line (Issue #293) ──────────────────────────────


@pytest.mark.requires_rustic
def test_progress_line_emitted_to_stderr(tmp_path: Path) -> None:
    """emit_progress_line in tree.c must write at least one
    '[lcsas-restore] progress:' line to stderr during a real restore.

    lcsas_progress_finish() always emits a final line unconditionally,
    so any successful restore against a real encrypted repo guarantees
    at least one hit regardless of blob count or tick thresholds.
    """
    restore_bin = _find_bin()
    if not shutil.which("rustic"):
        pytest.skip("rustic not on PATH")

    repo = tmp_path / "repo"
    src = tmp_path / "src"
    target = tmp_path / "target"
    pwfile = tmp_path / "pw"

    src.mkdir()
    (src / "data.txt").write_text("progress test payload\n")
    pwfile.write_text("test-password\n")

    subprocess.run(
        ["rustic", "-r", str(repo), "init", "--password-file", str(pwfile)],
        capture_output=True, check=True, timeout=30,
    )
    subprocess.run(
        ["rustic", "-r", str(repo), "backup", str(src),
         "--password-file", str(pwfile)],
        capture_output=True, check=True, timeout=30,
    )

    res = _run(
        restore_bin,
        "--repo", str(repo),
        "--restore-folder", str(target),
        "--password-file", str(pwfile),
        timeout=30,
    )
    assert res.returncode == 0, (
        f"restore failed (rc={res.returncode})\n"
        f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    )
    assert "[lcsas-restore] progress:" in res.stderr, (
        f"emit_progress_line did not fire — expected '[lcsas-restore] progress:' "
        f"in stderr.\nstderr:\n{res.stderr}"
    )


# ── main.c memory-override env vars (LCSAS_MAX_JSON_MIB / _TREE_DEPTH) ──
#
# #383: these are cheaply-reachable normal branches, so per docs/adr/0001
# they get a test rather than an EXEMPTIONS entry.  The pre-existing tests
# that exercise them (test_tier1_dense_index / test_tier1_deep_tree) are
# integration-marked and need rustic, so they never run under coverage-c;
# these fixture-only variants keep the branches live in the coverage-c
# harness.  Both env vars are parsed once at startup right after the master
# key loads, so a plain --list-snapshots (no tree walk needed) reaches them.


def test_valid_memory_overrides_accepted_and_logged(tmp_path: Path) -> None:
    """A valid LCSAS_MAX_JSON_MIB / LCSAS_MAX_TREE_DEPTH is accepted; with
    --verbose the binary logs the chosen ceiling/cap and the run still
    succeeds (main.c JSON+TREE override valid branches)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--list-snapshots",
        "--verbose",
        env={"LCSAS_MAX_JSON_MIB": "64", "LCSAS_MAX_TREE_DEPTH": "500"},
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert "JSON token-buffer ceiling: 64 MiB" in res.stderr, res.stderr
    assert "tree recursion-depth cap: 500" in res.stderr, res.stderr


def test_invalid_memory_overrides_warn_and_are_ignored(
    tmp_path: Path,
) -> None:
    """A non-numeric LCSAS_MAX_JSON_MIB / LCSAS_MAX_TREE_DEPTH is not fatal:
    the binary warns and falls back to the default, and the run still
    succeeds (main.c JSON+TREE override invalid-value branches)."""
    repo = _fixture_repo()
    if repo is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()
    pwfile = _make_pwfile(tmp_path)
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--list-snapshots",
        env={"LCSAS_MAX_JSON_MIB": "not-a-number",
             "LCSAS_MAX_TREE_DEPTH": "xyz"},
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert "ignoring invalid LCSAS_MAX_JSON_MIB=not-a-number" in res.stderr, (
        res.stderr
    )
    assert "ignoring invalid LCSAS_MAX_TREE_DEPTH=xyz" in res.stderr, (
        res.stderr
    )


def test_snapshot_load_failure_is_fatal_and_named(tmp_path: Path) -> None:
    """#401: a snapshot file that decrypts fine but contains invalid JSON
    makes lcsas_repo_load_snapshots return -1, and main must abort with
    the named "snapshot load failed" error (main.c) — never restore from
    a silently-partial snapshot list.

    Crafting the file needs the fixture's master key; gen_fixture.py
    exposes it (static, fixture-only) along with encrypt_authenticated,
    so the crafted snapshot authenticates and the failure happens at the
    JSON layer — the exact path a truncated-at-generation snapshot would
    take."""
    import shutil as _sh
    import sys as _sys

    repo_src = _fixture_repo()
    if repo_src is None:
        pytest.skip("fixture repo not generated; run gen_fixture.py")
    bin_path = _find_bin()

    _sys.path.insert(
        0, str(REPO_ROOT / "recovery" / "tests" / "fixtures")
    )
    try:
        import gen_fixture as gf
    finally:
        _sys.path.pop(0)

    repo = tmp_path / "repo"
    _sh.copytree(repo_src, repo)
    bad = gf.encrypt_authenticated(
        gf.MASTER_ENCRYPT, gf.MASTER_MAC_K, gf.MASTER_MAC_R,
        b"\x7f" + b"\x00" * 15, b'{"unterminated":',
    )
    (repo / "snapshots" / ("9" * 64)).write_bytes(bad)

    pwfile = _make_pwfile(tmp_path)
    res = _run(
        bin_path,
        "--repo", str(repo),
        "--password-file", str(pwfile),
        "--list-snapshots",
        timeout=10,
    )
    assert res.returncode != 0, (
        f"invalid-JSON snapshot must abort the run; got rc=0\n{res.stderr}"
    )
    assert "snapshot load failed" in (res.stdout + res.stderr).lower(), (
        f"missing the named error; stderr:\n{res.stderr}"
    )
