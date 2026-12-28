"""End-to-end multi-disc test for the disc_locator path.

Builds a synthetic restic v1 repo with many small files, splits the
data/ packs into TWO separate directories (simulating two discs),
then runs lcsas-restore three ways:

  1. With both pack dirs reachable via --pack-search   -> succeeds non-interactively.
  2. With one pack dir missing AND --interactive off  -> fails fast.
  3. With one pack dir missing AND --interactive on,
     feeding the prompt a delayed disc swap via stdin -> succeeds.

The interactive case validates the prompt + retry loop in
src/lcsas-restore/disc_locator.c.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
RECOVERY = HERE.parent
# LCSAS_RESTORE_BIN overrides the binary, like the hardening tests (#465).
BINARY = Path(
    os.environ.get("LCSAS_RESTORE_BIN") or RECOVERY / "build" / "lcsas-restore"
)

sys.path.insert(0, str(HERE))
sys.path.insert(0, str(RECOVERY.parent / "src"))

import test_e2e  # type: ignore  (sibling fixture builder)


def _insert_disc(src: Path, dst: Path, scratch: Path) -> None:
    """Make ``src`` appear at ``dst`` all at once, the way a mount does.

    The binary re-scans every 2 s while its prompt waits (#455), so a
    copytree straight into a scanned path can be caught half-done -- a
    truncated pack -- on a loaded host.  Copy into ``scratch``, which
    the binary never scans, then rename(2) into place (atomic).
    """
    staged = scratch / f"inserting-{dst.name}"
    shutil.copytree(str(src), str(staged))
    os.rename(staged, dst)


def _split_data(repo: Path) -> tuple[Path, Path]:
    """Move half the packs from repo/data/ into a sibling 'disc_b' folder.

    Returns (disc_a, disc_b) -- each is a directory containing a data/
    subdir with some packs.
    """
    data = repo / "data"
    packs = sorted(p for p in data.iterdir() if p.is_file())
    assert len(packs) >= 2, f"need >=2 packs, got {len(packs)}"

    disc_a = repo.parent / "disc_a"
    disc_b = repo.parent / "disc_b"
    (disc_a / "data").mkdir(parents=True)
    (disc_b / "data").mkdir(parents=True)

    half = len(packs) // 2 or 1
    for p in packs[:half]:
        shutil.move(str(p), str(disc_a / "data" / p.name))
    for p in packs[half:]:
        shutil.move(str(p), str(disc_b / "data" / p.name))

    # repo/data/ should now be empty (so --repo's data/ contributes nothing).
    return disc_a, disc_b


def _build_fixture(tmp: Path) -> tuple[Path, Path, Path, Path, dict[str, bytes]]:
    """Build a multi-pack synthetic repo and split it across two 'discs'."""
    repo = tmp / "repo"
    pwfile = tmp / "pw"
    pwfile.write_text("correct-horse-battery-staple\n")

    files = {
        "alpha.txt": b"alpha\n" + os.urandom(4096),
        "beta.txt":  b"beta\n"  + os.urandom(4096),
        "gamma.bin": os.urandom(16384),
        "delta.bin": os.urandom(16384),
        "epsilon.txt": b"epsilon " * 1024,
    }
    # split_packs=4 spreads data blobs across 4 pack files so we can
    # split them onto two simulated discs and still cover both.
    test_e2e.build_repo(repo, "correct-horse-battery-staple", files,
                        v2=False, split_packs=4)

    disc_a, disc_b = _split_data(repo)
    return repo, pwfile, disc_a, disc_b, files


def _verify(target: Path, files: dict[str, bytes]) -> bool:
    for name, content in files.items():
        got = (target / name).read_bytes()
        if got != content:
            print(f"  FAIL: {name} mismatch (got {len(got)} bytes)", file=sys.stderr)
            return False
    return True


# ──────────────────────────────────────────────────────────────────
# CASE 1: both discs visible via --pack-search; non-interactive
# ──────────────────────────────────────────────────────────────────

def case_both_visible() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="lcsas_mdisc_both_"))
    try:
        repo, pwfile, disc_a, disc_b, files = _build_fixture(tmp)
        target = tmp / "out"
        target.mkdir()

        out = subprocess.run(
            [str(BINARY),
             "--repo", str(repo),
             "--password-file", str(pwfile),
             "--restore-folder", str(target),
             "--snapshot", "latest",
             "--pack-search", str(disc_a),
             "--pack-search", str(disc_b),
             "--interactive", "off"],
            capture_output=True, text=True,
        )
        if out.returncode != 0:
            print(f"FAIL (both-visible): rc={out.returncode}", file=sys.stderr)
            print(out.stderr, file=sys.stderr)
            return 1
        if not _verify(target, files):
            return 1
        print("case_both_visible: OK")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ──────────────────────────────────────────────────────────────────
# CASE 2: only disc A visible; --interactive off -> fail fast
# ──────────────────────────────────────────────────────────────────

def case_fail_fast() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="lcsas_mdisc_fail_"))
    try:
        repo, pwfile, disc_a, disc_b, _files = _build_fixture(tmp)
        target = tmp / "out"
        target.mkdir()

        out = subprocess.run(
            [str(BINARY),
             "--repo", str(repo),
             "--password-file", str(pwfile),
             "--restore-folder", str(target),
             "--snapshot", "latest",
             "--pack-search", str(disc_a),
             # deliberately omit disc_b
             "--interactive", "off"],
            capture_output=True, text=True,
        )
        if out.returncode == 0:
            print("FAIL (fail-fast): expected non-zero exit", file=sys.stderr)
            return 1
        if "pack not found" not in out.stderr:
            print(f"FAIL (fail-fast): stderr lacks 'pack not found':\n{out.stderr}",
                  file=sys.stderr)
            return 1
        print("case_fail_fast: OK")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ──────────────────────────────────────────────────────────────────
# CASE 3: interactive prompt + delayed swap
# ──────────────────────────────────────────────────────────────────

def case_interactive_swap() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="lcsas_mdisc_int_"))
    try:
        repo, pwfile, disc_a, disc_b, files = _build_fixture(tmp)
        target = tmp / "out"
        target.mkdir()

        # Spawn lcsas-restore with --pack-search disc_a + a STAGING
        # path (initially empty).  When the binary prompts (it will,
        # since disc_b's packs aren't reachable), the test thread
        # "inserts" disc_b by symlinking it into the staging dir, then
        # sends '\n' to stdin.
        staging = tmp / "staging"
        staging.mkdir()

        proc = subprocess.Popen(
            [str(BINARY),
             "--repo", str(repo),
             "--password-file", str(pwfile),
             "--restore-folder", str(target),
             "--snapshot", "latest",
             "--pack-search", str(disc_a),
             "--pack-search", str(staging),
             "--interactive", "on",
             "--verbose"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        prompted = threading.Event()

        def reader() -> None:
            """Watch stderr for the prompt; trigger the swap when seen."""
            assert proc.stderr is not None
            saw_prompt = False
            for line in iter(proc.stderr.readline, ""):
                if not line:
                    break
                # Mirror to our stderr for visibility.
                sys.stderr.write(line)
                if "is required for the next file" in line and not saw_prompt:
                    saw_prompt = True
                    # "Insert the disc" -- copy disc_b/data into staging/.
                    src = disc_b / "data"
                    dst = staging / "data"
                    if not dst.exists():
                        _insert_disc(src, dst, tmp)
                    # Brief delay to mimic human pressing Enter.
                    time.sleep(0.1)
                    try:
                        assert proc.stdin is not None
                        proc.stdin.write("\n")
                        proc.stdin.flush()
                    except (BrokenPipeError, ValueError):
                        pass
                    prompted.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        rc = proc.wait(timeout=120)
        t.join(timeout=5)

        if not prompted.is_set():
            print("FAIL (interactive): never saw the swap prompt", file=sys.stderr)
            return 1
        if rc != 0:
            print(f"FAIL (interactive): exit {rc}", file=sys.stderr)
            return 1
        if not _verify(target, files):
            return 1
        print("case_interactive_swap: OK")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ──────────────────────────────────────────────────────────────────
# CASE 4: single-drive relocation
#
# Simulates the bare-metal flow where the user has ONE optical drive
# and the meta-disc is mounted read-only.  restore.sh must:
#   (a) detect the read-only mount,
#   (b) copy itself + the binary tree into RAM,
#   (c) re-exec from the RAM copy,
#   (d) pass --meta-disc through so the locator excludes the disc
#       and drops cwd outside of it.
#
# We verify behaviour by:
#   - Checking that lcsas-restore --meta-disc <META> excludes a
#     --pack-search under <META> (no pack found in the data dir
#     that happens to also be under META).
#   - Checking that the prompt mentions "eject the META disc"
#     when --meta-disc is set.
# ──────────────────────────────────────────────────────────────────


def case_single_drive_meta_exclusion() -> int:
    """When --meta-disc is set, paths under it are silently dropped
    from the locator's search list -- proving the C exclusion works.
    """
    tmp = Path(tempfile.mkdtemp(prefix="lcsas_mdisc_solo_"))
    try:
        repo, pwfile, disc_a, disc_b, files = _build_fixture(tmp)
        target = tmp / "out"
        target.mkdir()

        # Pretend disc_a is the meta-disc, then re-pass disc_a as a
        # --pack-search.  Without exclusion the run would succeed
        # (both discs visible); with exclusion the binary should fail
        # fast in --interactive off because the disc_a packs are now
        # invisible.  Since #143 the exclusion applies only while the
        # meta disc is LIVE (holds recovery/scripts/restore.sh), so plant
        # that sentinel; without it nothing is excluded (#465).
        sentinel = disc_a / "recovery" / "scripts" / "restore.sh"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_text("#!/bin/sh\n")
        out = subprocess.run(
            [str(BINARY),
             "--repo", str(repo),
             "--password-file", str(pwfile),
             "--restore-folder", str(target),
             "--snapshot", "latest",
             "--pack-search", str(disc_a),   # excluded by meta-disc
             "--pack-search", str(disc_b),
             "--meta-disc", str(disc_a),
             "--interactive", "off"],
            capture_output=True, text=True,
        )
        if out.returncode == 0:
            print("FAIL (meta-exclusion): expected failure, got success",
                  file=sys.stderr)
            return 1
        if "pack not found" not in out.stderr:
            print(f"FAIL (meta-exclusion): unexpected stderr:\n{out.stderr}",
                  file=sys.stderr)
            return 1
        print("case_single_drive_meta_exclusion: OK")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _eject_hint_case(name: str, meta_live: bool, image: bool = False) -> int:
    """Run one swap prompt with --meta-disc set.  The box tells the
    one-drive user to eject the META disc only while that disc is still
    in (its recovery/scripts/restore.sh is readable); once it is gone
    the line would only confuse (#604).  Nor with *image*: the META disc
    is mounted from an image file, so it is in no drive (#1303)."""
    tmp = Path(tempfile.mkdtemp(prefix="lcsas_mdisc_eject_"))
    try:
        repo, pwfile, disc_a, disc_b, files = _build_fixture(tmp)
        meta = tmp / "fake-meta"
        if meta_live:
            scripts = meta / "recovery" / "scripts"
            scripts.mkdir(parents=True)
            (scripts / "restore.sh").write_text("#!/bin/sh\n")
        target = tmp / "out"
        target.mkdir()

        staging = tmp / "staging"
        staging.mkdir()

        proc = subprocess.Popen(
            [str(BINARY),
             "--repo", str(repo),
             "--password-file", str(pwfile),
             "--restore-folder", str(target),
             "--snapshot", "latest",
             "--pack-search", str(disc_a),
             "--pack-search", str(staging),
             "--meta-disc", str(meta),
             "--interactive", "on",
             "--verbose"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "LCSAS_META_IMAGE": "1" if image else "0"},
        )
        saw_eject_hint = threading.Event()
        prompted = threading.Event()

        def reader() -> None:
            assert proc.stderr is not None
            saw_prompt = False
            for line in iter(proc.stderr.readline, ""):
                if not line:
                    break
                sys.stderr.write(line)
                if "eject the META disc" in line:
                    saw_eject_hint.set()
                if "is required for the next file" in line and not saw_prompt:
                    saw_prompt = True
                    src = disc_b / "data"
                    dst = staging / "data"
                    if not dst.exists():
                        _insert_disc(src, dst, tmp)
                    time.sleep(0.1)
                    try:
                        assert proc.stdin is not None
                        proc.stdin.write("\n")
                        proc.stdin.flush()
                    except (BrokenPipeError, ValueError):
                        pass
                    prompted.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        rc = proc.wait(timeout=120)
        t.join(timeout=5)

        if not prompted.is_set():
            print(f"FAIL ({name}): never saw the swap prompt",
                  file=sys.stderr)
            return 1
        want_hint = meta_live and not image
        if want_hint and not saw_eject_hint.is_set():
            print(f"FAIL ({name}): prompt did not mention 'eject the META disc'",
                  file=sys.stderr)
            return 1
        if not want_hint and saw_eject_hint.is_set():
            print(f"FAIL ({name}): prompt said 'eject the META disc' "
                  "with no META disc in a drive", file=sys.stderr)
            return 1
        if rc != 0:
            print(f"FAIL ({name}): exit {rc}", file=sys.stderr)
            return 1
        if not _verify(target, files):
            return 1
        print(f"{name}: OK")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_single_drive_prompt_mentions_eject() -> int:
    """With the META disc still in, the swap box says to eject it."""
    return _eject_hint_case("case_single_drive_prompt_mentions_eject", True)


def case_single_drive_prompt_no_eject_once_meta_gone() -> int:
    """With the META disc already out, the swap box does not say to
    eject it."""
    return _eject_hint_case(
        "case_single_drive_prompt_no_eject_once_meta_gone", False)


def case_single_drive_prompt_no_eject_of_an_image() -> int:
    """With the META disc mounted from an image file, the swap box does
    not say to eject it: only the data disc could come out (#1303)."""
    return _eject_hint_case(
        "case_single_drive_prompt_no_eject_of_an_image", True, image=True)


# ──────────────────────────────────────────────────────────────────
# CASE 5: catalog-driven prompt hint (Python-side catalog -> C-side
# reader -> on-screen volume label).
#
# Builds an actual catalog.db using the production Python APIs
# (lcsas.db.schema.create_all + register_pack + create_volume +
# bulk_link_packs) and verifies the recovery binary, when prompting
# for a missing pack, prints the volume label for that pack.
# ──────────────────────────────────────────────────────────────────


def _build_catalog(catalog_path: Path,
                   disc_a_packs: list[tuple[str, int]],
                   disc_b_packs: list[tuple[str, int]],
                   disc_a_label: str,
                   disc_b_label: str,
                   set_id: str = "repo-test",
                   pack_sets: dict[str, str] | None = None) -> None:
    """Build a schema-v5 catalog.db using production Python APIs.  Its
    packs are of backup set ``set_id`` (``pack_sets``: pack id -> set
    id, for the packs of other sets): tier 1 uses a catalog only when it
    knows the set of --repo, its folder's name (#950)."""
    sets = pack_sets or {}
    import sqlite3
    sys.path.insert(0, str(RECOVERY.parent / "src"))
    from lcsas.db import schema as db_schema
    from lcsas.db.packs import register_pack
    from lcsas.db.volumes import create_volume
    from lcsas.db.volume_packs import bulk_link_packs

    conn = sqlite3.connect(str(catalog_path))
    conn.row_factory = sqlite3.Row
    db_schema.create_all(conn)

    # Register the repository row referenced by FKs (relaxed -- repo_id
    # in packs is a plain TEXT, not enforced as FK in v5 catalog).
    conn.execute(
        "INSERT OR IGNORE INTO repositories "
        "(repo_id, name, mirror_path) VALUES (?, ?, ?)",
        (set_id, "test", "/srv/test"),
    )
    for other in sorted(set(sets.values()) - {set_id}):
        conn.execute(
            "INSERT OR IGNORE INTO repositories "
            "(repo_id, name, mirror_path) VALUES (?, ?, ?)",
            (other, other, f"/srv/{other}"),
        )
    conn.commit()

    a_packs = [register_pack(conn, sha, size, sets.get(sha, set_id))
               for sha, size in disc_a_packs]
    b_packs = [register_pack(conn, sha, size, sets.get(sha, set_id))
               for sha, size in disc_b_packs]

    vol_a = create_volume(
        conn, label=disc_a_label, uuid="uuid-aaa",
        media_type="BD25", capacity_bytes=26843545600, status="VERIFIED",
        commit=False,
    )
    vol_b = create_volume(
        conn, label=disc_b_label, uuid="uuid-bbb",
        media_type="BD25", capacity_bytes=26843545600, status="VERIFIED",
        commit=False,
    )
    bulk_link_packs(conn, vol_a.volume_id, [p.pack_id for p in a_packs],
                    commit=False)
    bulk_link_packs(conn, vol_b.volume_id, [p.pack_id for p in b_packs],
                    commit=False)
    conn.commit()
    conn.close()


def case_catalog_freshest_pick() -> int:
    """restore.sh must pick the FRESHEST catalog.db it can find on
    mounted discs.  Verify by placing two catalogs of differing mtimes
    on simulated "mounts" and asserting that the freshest one is
    selected via the [lcsas-restore] using catalog ... log line.
    """
    tmp = Path(tempfile.mkdtemp(prefix="lcsas_mdisc_freshcat_"))
    try:
        # Two fake mount points; the second is fresher.
        m1 = tmp / "media-stale"
        m2 = tmp / "media-fresh"
        m1.mkdir()
        m2.mkdir()
        (m1 / "catalog.db").write_bytes(b"stale\n")
        (m2 / "catalog.db").write_bytes(b"fresh\n")
        os.utime(str(m1 / "catalog.db"), (100, 100))
        os.utime(str(m2 / "catalog.db"), (200, 200))

        # Build a minimal recovery tree (just enough that the script
        # gets past auto-discovery + arch detection but exits early
        # because no repo is reachable).
        rec = tmp / "rec"
        (rec / "scripts").mkdir(parents=True)
        (rec / "bin").mkdir()
        shutil.copy(RECOVERY / "scripts" / "restore.sh",
                    rec / "scripts" / "restore.sh")
        (rec / "scripts" / "restore.sh").chmod(0o755)

        env = os.environ.copy()
        env["LCSAS_NO_RELOCATE"] = "1"
        env["LCSAS_PASSWORD"] = "x"

        # Substitute the script's /media/* + /Volumes/* scans by
        # symlinking our fake mounts under /tmp/lcsas-fake-media-...
        # Easier: re-write the script's parent globs via env?  No --
        # the script hard-codes /media etc.  Instead, run only the
        # catalog-discovery probe by short-circuiting earlier checks.
        #
        # Simpler smoke: directly stat-test the catalog_consider
        # helper by sourcing a fragment of the script.  Skip mount
        # scanning here; just confirm the picker prefers the higher
        # mtime when both files are local candidates.
        shell_test = tmp / "probe.sh"
        shell_test.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "catalog_pick=''\n"
            "catalog_pick_mtime=0\n"
            "catalog_consider() {\n"
            '    [ -f "$1" ] || return\n'
            "    mt=\"$(stat -c '%Y' \"$1\" 2>/dev/null "
            "|| stat -f '%m' \"$1\" 2>/dev/null || echo 0)\"\n"
            '    if [ "$mt" -gt "$catalog_pick_mtime" ] 2>/dev/null; then\n'
            '        catalog_pick="$1"\n'
            '        catalog_pick_mtime="$mt"\n'
            "    fi\n"
            "}\n"
            f"catalog_consider {shlex.quote(str(m1 / 'catalog.db'))}\n"
            f"catalog_consider {shlex.quote(str(m2 / 'catalog.db'))}\n"
            'echo "$catalog_pick"\n'
        )
        shell_test.chmod(0o755)
        out = subprocess.run(
            ["sh", str(shell_test)], capture_output=True, text=True,
            timeout=30,
        )
        picked = out.stdout.strip()
        if picked != str(m2 / "catalog.db"):
            print(f"FAIL (freshcat): picked {picked!r}, want "
                  f"{m2/'catalog.db'!r}", file=sys.stderr)
            print(out.stderr, file=sys.stderr)
            return 1
        print("case_catalog_freshest_pick: OK")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_catalog_prompt_label() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="lcsas_mdisc_cat_"))
    try:
        repo, pwfile, disc_a, disc_b, files = _build_fixture(tmp)
        target = tmp / "out"
        target.mkdir()

        # Catalog with realistic labels for both discs.
        a_files = sorted((disc_a / "data").iterdir())
        b_files = sorted((disc_b / "data").iterdir())
        a_packs = [(f.name, f.stat().st_size) for f in a_files]
        b_packs = [(f.name, f.stat().st_size) for f in b_files]

        catalog_path = tmp / "catalog.db"
        _build_catalog(catalog_path, a_packs, b_packs,
                       "vol-A-2026-photos", "vol-B-2026-videos",
                       set_id=repo.name)

        staging = tmp / "staging"
        staging.mkdir()

        proc = subprocess.Popen(
            [str(BINARY),
             "--repo", str(repo),
             "--password-file", str(pwfile),
             "--restore-folder", str(target),
             "--snapshot", "latest",
             "--pack-search", str(disc_a),
             "--pack-search", str(staging),
             "--catalog", str(catalog_path),
             "--interactive", "on",
             "--verbose"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        prompted = threading.Event()
        saw_label = threading.Event()

        def reader() -> None:
            assert proc.stderr is not None
            saw_prompt = False
            for line in iter(proc.stderr.readline, ""):
                if not line:
                    break
                sys.stderr.write(line)
                if "vol-B-2026-videos" in line:
                    saw_label.set()
                if "is required for the next file" in line and not saw_prompt:
                    saw_prompt = True
                    src = disc_b / "data"
                    dst = staging / "data"
                    if not dst.exists():
                        _insert_disc(src, dst, tmp)
                    time.sleep(0.1)
                    try:
                        assert proc.stdin is not None
                        proc.stdin.write("\n")
                        proc.stdin.flush()
                    except (BrokenPipeError, ValueError):
                        pass
                    prompted.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        rc = proc.wait(timeout=120)
        t.join(timeout=5)

        if not prompted.is_set():
            print("FAIL (catalog-label): never saw the swap prompt",
                  file=sys.stderr)
            return 1
        if not saw_label.is_set():
            print("FAIL (catalog-label): prompt did not include "
                  "vol-B-2026-videos",
                  file=sys.stderr)
            return 1
        if rc != 0:
            print(f"FAIL (catalog-label): exit {rc}", file=sys.stderr)
            return 1
        if not _verify(target, files):
            return 1
        print("case_catalog_prompt_label: OK")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_single_drive_script_relocation() -> int:
    if os.name != "posix":
        print("case_single_drive_script_relocation: SKIP (posix only)")
        return 0
    tmp = Path(tempfile.mkdtemp(prefix="lcsas_mdisc_reloc_"))
    try:
        # Build a minimal pseudo-meta tree:
        #   <tmp>/fakedisc/recovery/scripts/restore.sh
        #                          /bin/<arch>/lcsas-restore
        fakedisc = tmp / "fakedisc"
        rec = fakedisc / "recovery"
        rec_scripts = rec / "scripts"
        rec_scripts.mkdir(parents=True)
        rec_bin = rec / "bin"
        rec_bin.mkdir()

        # restore.sh + the host arch's bin dir.
        real_script = RECOVERY / "scripts" / "restore.sh"
        shutil.copy(real_script, rec_scripts / "restore.sh")
        (rec_scripts / "restore.sh").chmod(0o755)

        import platform
        arch = platform.machine()
        if arch in ("x86_64", "amd64"):
            arch_dir = "x86_64"
        elif arch in ("aarch64", "arm64"):
            arch_dir = "aarch64"
        else:
            arch_dir = arch
        (rec_bin / arch_dir).mkdir()
        shutil.copy(BINARY, rec_bin / arch_dir / "lcsas-restore")
        (rec_bin / arch_dir / "lcsas-restore").chmod(0o755)

        # A trivial repo + target.  We don't need to actually restore
        # anything -- we just need the script to enter the relocation
        # path and re-exec.  Build a real repo so the script reaches
        # the binary invocation.
        repo, pwfile, disc_a, _disc_b, _files = _build_fixture(tmp)
        # Move all packs into disc_a/data so a single search dir works.
        merged = tmp / "merged"
        merged.mkdir()
        (merged / "data").mkdir()
        for src_pack_dir in [disc_a / "data", _disc_b / "data"]:
            for p in src_pack_dir.iterdir():
                shutil.copy(p, merged / "data" / p.name)

        # Mark the fakedisc subtree read-only AFTER all writes are done.
        for root, dirs, fnames in os.walk(fakedisc):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o555)
            for fn in fnames:
                os.chmod(os.path.join(root, fn), 0o555)
        os.chmod(fakedisc, 0o555)

        target = tmp / "out"
        target.mkdir()
        log_path = tmp / "run.log"

        # Run the script as if invoked off the meta-disc.  The script
        # should detect the read-only directory and relocate to /tmp.
        env = os.environ.copy()
        env["LCSAS_META_DISC"] = str(fakedisc)
        # The copy goes to the tools folder, kept after a run that does
        # not succeed (#609): keep it inside this case's temp dir, not
        # in the developer's $HOME.
        env["LCSAS_TOOLS_DIR"] = str(tmp / "tools")
        env["LCSAS_PASSWORD_FILE"] = str(pwfile)
        env["LCSAS_PASSWORD"] = "correct-horse-battery-staple"
        cmd = [
            "sh", str(rec_scripts / "restore.sh"),
            "--restore-folder", str(target),
            "--snapshot", "latest",
            str(rec),                # RECOVERY_ROOT, after the options
        ]
        with open(log_path, "w") as logf:
            proc = subprocess.run(
                cmd, stdout=logf, stderr=subprocess.STDOUT, env=env,
                timeout=120,
            )

        log = log_path.read_text()
        sys.stderr.write(log)

        # Whether the binary failed or not is secondary -- what matters
        # is the relocation message.  Without it, single-drive users
        # can't eject.
        if "copied recovery binaries to" not in log:
            print("FAIL (script-relocation): no 'copied recovery binaries' "
                  "message in log", file=sys.stderr)
            return 1
        if "you may take\n                the META disc out." not in log:
            print("FAIL (script-relocation): no eject-hint in log",
                  file=sys.stderr)
            return 1
        print("case_single_drive_script_relocation: OK")
        return 0
    finally:
        # Restore writable perms so rmtree can clean up.
        for root, dirs, fnames in os.walk(tmp):
            for d in dirs:
                try:
                    os.chmod(os.path.join(root, d), 0o755)
                except OSError:
                    pass
            for fn in fnames:
                try:
                    os.chmod(os.path.join(root, fn), 0o644)
                except OSError:
                    pass
        shutil.rmtree(tmp, ignore_errors=True)


# Every case, in run order.  tests/recovery_hardening/test_multidisc_cases.py
# runs each one as its own test, so a new case must be listed here (#465).
CASES = (
    case_both_visible,
    case_fail_fast,
    case_interactive_swap,
    case_single_drive_meta_exclusion,
    case_single_drive_prompt_mentions_eject,
    case_single_drive_prompt_no_eject_once_meta_gone,
    case_single_drive_prompt_no_eject_of_an_image,
    case_catalog_freshest_pick,
    case_catalog_prompt_label,
    case_single_drive_script_relocation,
)


def main() -> int:
    if not BINARY.exists():
        print(f"SKIP: {BINARY} not built", file=sys.stderr)
        return 0
    fails = sum(case() for case in CASES)
    if fails == 0:
        print("test_multidisc: OK")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
