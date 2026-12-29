#!/usr/bin/env python3
"""Manual single-drive restore smoke test.

Builds a tiny synthetic repository, runs the LCSAS burn pipeline against
it to produce a handful of small ISO images, builds the production
meta disc + ISO image, and then drives the production ``restore.sh`` in
single-drive mode against a cdemu-backed virtual drive: each disc it asks
for is loaded and mounted where restore.sh looks for discs (#756).

This exists to gate the blind-restore acceptance test: if this smoke
test cannot complete the restore with the unmodified production meta
disc, the blind rig won't either.

Run as:  sudo python3 scripts/smoke_single_drive.py  (root: mount, cdemu)

The meta disc build reads the pinned upstream files from the recovery
cache, which under sudo is root's (~root/.cache/lcsas/...).  Point it
at a filled one (``sh recovery/scripts/fetch_upstream.sh`` fills it):

    sudo env "PATH=$PATH" LCSAS_RECOVERY_CACHE=/path/to/cache \
        python3 scripts/smoke_single_drive.py

A drill aid run by hand on the lab VM (CDEmu is shared: take a broker
window), not a CI gate.  CI runs the same restore.sh loop and driver
without root or cdemu in tests/integration/test_interactive_restore.py.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path("/mnt/lcsas-data/smoke")
SRC_DIR = ROOT / "source"
MIRROR_DIR = ROOT / "mirror/smoke"
STAGING_DIR = ROOT / "staging"
ISO_OUT = ROOT / "iso_out"
DB_PATH = ROOT / "catalog.db"
META_STAGE = ROOT / "meta_stage"
META_ISO = ISO_OUT / "LCSAS_META.iso"
RESTORE_TARGET = ROOT / "restored"
# restore.sh's work folder is its tools folder (LCSAS_TOOLS_DIR); it looks
# for discs in MOUNT_DIR (LCSAS_MOUNT_DIRS), where the drive is mounted.
TOOLS_DIR = ROOT / "lcsas-tools"
MOUNT_DIR = ROOT / "mnt"
PW_FILE = ROOT / "smoke.pw"
CDEMU = Path(__file__).parent / "cdemu_drive.sh"
# The repository root, for tests.e2e.restore_sh_driver (and src/ for lcsas).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPO_NAME = "smoke"
REPO_PASSWORD = "smoke-test-password"


def sh(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    print(f"  $ {' '.join(shlex.quote(c) for c in cmd)}")
    return subprocess.run(cmd, check=True, **kw)


def banner(msg: str) -> None:
    print(f"\n\033[1;36m━━━ {msg} ━━━\033[0m")


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


def clean_root() -> None:
    if ROOT.exists():
        # use sudo in case prior runs left root-owned files (mounts, restore output)
        subprocess.run(["sudo", "rm", "-rf", str(ROOT)], check=True)
    ROOT.mkdir(parents=True)
    for d in (SRC_DIR, MIRROR_DIR.parent, STAGING_DIR, ISO_OUT,
              META_STAGE, RESTORE_TARGET, MOUNT_DIR):
        d.mkdir(parents=True, exist_ok=True)


def generate_source() -> dict[str, str]:
    """Create a handful of random files and return {relpath: sha256}.

    Sized for TEST_TINY media (1 MB) — each file is ~100 KB so several
    packs are produced, exercising the multi-disc swap loop without any
    individual pack exceeding the volume capacity.
    """
    manifest: dict[str, str] = {}
    for i in range(40):
        name = f"file_{i:02d}.bin"
        blob = os.urandom(100_000)  # 100 KB each → ~4 MB total
        (SRC_DIR / name).write_bytes(blob)
        manifest[name] = hashlib.sha256(blob).hexdigest()
    print(f"  generated {len(manifest)} files in {SRC_DIR}")
    return manifest


def init_rustic_and_backup() -> None:
    PW_FILE.write_text(REPO_PASSWORD)
    PW_FILE.chmod(0o600)
    MIRROR_DIR.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "RUSTIC_REPOSITORY": str(MIRROR_DIR),
           "RUSTIC_PASSWORD_FILE": str(PW_FILE)}
    sh(["rustic", "init"], env=env)
    sh(["rustic", "config",
        "--set-datapack-size", "200KiB",
        "--set-datapack-size-limit", "300KiB",
        "--set-treepack-size", "100KiB",
        "--set-treepack-size-limit", "200KiB"], env=env)
    sh(["rustic", "backup", str(SRC_DIR)], env=env)


def run_lcsas_burn() -> list[Path]:
    """Use the LCSAS Python API to scan and burn to ISOs."""
    # Add src/ to path so we can import lcsas
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

    from lcsas.burn.orchestrator import BurnOrchestrator
    from lcsas.config.media import MediaType
    from lcsas.config.settings import LCSASConfig, RepositoryConfig
    from lcsas.db.connection import get_connection
    from lcsas.db.queries import get_unarchived_packs
    from lcsas.db.repos import register_repo
    from lcsas.db.schema import create_all
    from lcsas.iso.xorriso import SubprocessXorrisoRunner
    from lcsas.packs.delta import DeltaAnalyzer
    from lcsas.packs.scanner import scan_mirror_packs

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(DB_PATH)
    create_all(conn)

    register_repo(conn, REPO_NAME, REPO_NAME, str(MIRROR_DIR))
    conn.commit()

    scanned = scan_mirror_packs(MIRROR_DIR)
    if scanned.errors:
        raise SystemExit(f"mirror scan incomplete: {scanned.errors}")
    delta = DeltaAnalyzer(conn, scanned.packs, repo_id=REPO_NAME)
    delta.register_new_packs()
    conn.commit()

    unarchived = get_unarchived_packs(conn)
    print(f"  {len(unarchived)} packs to archive")

    config = LCSASConfig(
        mirror_base_path=MIRROR_DIR.parent,
        staging_path=STAGING_DIR,
        db_path=DB_PATH,
        default_media_type=MediaType.TEST_TINY,
        label_prefix="LCSAS",
        metadata_reserve_bytes=500_000,
        repositories={
            REPO_NAME: RepositoryConfig(
                name=REPO_NAME,
                mirror_path=MIRROR_DIR,
                password_file=PW_FILE,
            ),
        },
    )

    class NoOpEcc:
        def augment_iso(self, iso_path):
            pass
        def verify_iso(self, iso_path):
            return True
        def repair_iso(self, iso_path):
            return True

    orchestrator = BurnOrchestrator(
        config, conn, SubprocessXorrisoRunner(), NoOpEcc()
    )

    # The owner's flow (#699 removed prepare/execute): stage every ISO in
    # one burn session, then finish it with skip_burn (no drive).
    iso_files: list[Path] = []
    try:
        result = orchestrator.stage(media_type=MediaType.TEST_TINY)
        orchestrator.burn_session(
            result.session_id, skip_burn=True, interactive=False,
        )
    except ValueError as e:
        print(f"  stage stopped: {e}")
        result = None
    ISO_OUT.mkdir(parents=True, exist_ok=True)
    for staged in (result.iso_paths if result else []):
        iso_path = ISO_OUT / staged.name
        shutil.move(str(staged), iso_path)
        iso_files.append(iso_path)
        print(f"    → {iso_path.name} ({iso_path.stat().st_size:,} bytes)")

    conn.close()
    print(f"  produced {len(iso_files)} data ISOs")
    return iso_files


def build_meta_disc() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from lcsas.meta.builder import MetaVolumeBuilder

    builder = MetaVolumeBuilder(META_STAGE)
    builder.build()
    print(f"  meta disc staged at {META_STAGE}")

    sh([
        "xorriso", "-as", "mkisofs",
        "-V", "LCSAS_META",
        "-R", "-J",
        "-o", str(META_ISO),
        str(META_STAGE),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"  meta ISO: {META_ISO}")


# ---------------------------------------------------------------------------
# Restore via cdemu-backed /dev/sr0
# ---------------------------------------------------------------------------


def cdemu_cmd(*args: str) -> list[str]:
    """``bash cdemu_drive.sh ARGS``, as the user who ran sudo when root.

    cdemu_drive.sh refuses root: cdemu-daemon is that user's systemd
    --user service on their session bus (as cdr-robotctl runs it).
    """
    cmd = ["bash", str(CDEMU), *args]
    user = os.environ.get("SUDO_USER")
    if os.geteuid() != 0 or not user or user == "root":
        return cmd
    uid = subprocess.run(["id", "-u", user], check=True, capture_output=True,
                         text=True).stdout.strip()
    return ["sudo", "-u", user,
            f"XDG_RUNTIME_DIR=/run/user/{uid}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
            *cmd]


def cdemu(*args: str) -> None:
    sh(cdemu_cmd(*args), stdout=subprocess.DEVNULL)


def cdemu_device() -> str:
    out = subprocess.run(cdemu_cmd("device"), check=True,
                         capture_output=True, text=True).stdout.strip()
    return out or "/dev/sr0"


_in_drive: list[Path] = []


def eject(drive: Path) -> None:
    _in_drive.clear()
    if os.path.ismount(drive):
        subprocess.run(["umount", str(drive)], check=False)
    with contextlib.suppress(Exception):
        cdemu("unload")


def mount_disc(device: str, drive: Path, tries: int = 20,
               pause: float = 0.5) -> None:
    """Mount the disc just loaded.  The virtual drive once said "no medium
    found" 0.6 s after a load that had succeeded (rc18 gate, cause not
    found), so try again for about 10 s, and say so in the log.  The last
    try raises, as a drive that stays empty must fail the smoke test."""
    cmd = ["mount", "-o", "ro", device, str(drive)]
    for n in range(1, tries):
        if subprocess.run(cmd, check=False).returncode == 0:
            if n > 1:
                print(f"[smoke] NOTE: the disc mounted only at try {n}")
            return
        time.sleep(pause)
    sh(cmd)


def insert(iso: Path, device: str, drive: Path) -> None:
    """Put *iso* in the cdemu drive and mount it where restore.sh looks.
    A disc already in stays (tier 1 may be reading it)."""
    if _in_drive == [iso] and os.path.ismount(drive):
        return
    eject(drive)
    time.sleep(0.3)
    cdemu("load", str(iso))
    time.sleep(0.6)
    drive.mkdir(parents=True, exist_ok=True)
    mount_disc(device, drive)
    _in_drive.append(iso)


def run_restore(iso_files: list[Path]) -> int:
    """Run the META disc's restore.sh under a pseudoterminal and answer it
    as an heir with one drive would (#756).

    restore.sh finds discs where they are mounted (LCSAS_MOUNT_DIRS):
    each disc is loaded into the cdemu drive and mounted at
    MOUNT_DIR/sr0.  Step 0 asks for the newest data disc; tier 1 then
    names each disc it needs, which is loaded, then ENTER.  The command
    line and the prompts come from tests/e2e/restore_sh_driver.py.
    """
    from tests.e2e.restore_sh_driver import (
        ENTER,
        QUIT,
        DiscPicker,
        build_restore_cmd,
        build_restore_env,
        drive_restore,
    )

    cdemu("start")
    device = cdemu_device()
    drive = MOUNT_DIR / "sr0"
    eject(drive)

    restore_sh = META_STAGE / "restore.sh"
    assert restore_sh.is_file(), f"missing {restore_sh}"

    data_isos = sorted(iso_files, key=lambda p: p.stem)
    by_label = {f.stem: f for f in data_isos}
    newest = data_isos[-1]
    picker = DiscPicker(list(by_label))

    def answer(prompt, n):
        if prompt.kind == "newest":
            print(f"\n[smoke] inserting the newest data disc {newest.stem}")
            insert(newest, device, drive)
            return ENTER
        if prompt.kind == "ram":
            return b"y\n"
        if prompt.kind != "disc":
            return None  # N: no other backup set
        label = picker.pick(prompt.labels)
        if label is None:
            print(f"\n[smoke] unknown disc labels {prompt.labels}; quitting")
            return QUIT
        want = by_label[label]
        print(f"\n[smoke] swapping to {want.stem}")
        insert(want, device, drive)
        return ENTER

    cmd = build_restore_cmd(META_STAGE, key=PW_FILE,
                            target=RESTORE_TARGET, repo=REPO_NAME)
    env = build_restore_env(
        home=ROOT, tools_dir=TOOLS_DIR, mount_dir=MOUNT_DIR,
        meta_disc=META_STAGE, tmpdir=ROOT / "tmp",
        path=os.environ.get("PATH", "/usr/sbin:/usr/bin:/sbin:/bin"),
    )
    (ROOT / "tmp").mkdir(exist_ok=True)
    print(f"  $ {' '.join(shlex.quote(c) for c in cmd)}")

    def echo(chunk: bytes) -> None:
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()

    try:
        rc, _out = drive_restore(cmd, env, answer, timeout=900, echo=echo)
    finally:
        eject(drive)
    return rc


def verify_restore(manifest: dict[str, str]) -> bool:
    """Compare every source file's SHA-256 against the restored copy."""
    # restore.sh --restore-folder DIR restores into DIR itself (the retired
    # driver used DIR/<set>, #756); the snapshot's absolute source path
    # is kept below it, so find the source folder inside.
    restored_root = RESTORE_TARGET
    matches = list(restored_root.rglob("file_00.bin"))
    if not matches:
        print(f"  no restored files found under {restored_root}")
        return False
    restored_base = matches[0].parent
    ok = True
    for name, sha in manifest.items():
        p = restored_base / name
        if not p.is_file():
            print(f"  MISSING: {name}")
            ok = False
            continue
        actual = hashlib.sha256(p.read_bytes()).hexdigest()
        if actual != sha:
            print(f"  HASH MISMATCH: {name}")
            ok = False
    return ok


def main() -> int:
    banner("1. clean + generate source")
    clean_root()
    manifest = generate_source()

    banner("2. rustic init + backup")
    init_rustic_and_backup()

    banner("3. LCSAS burn → ISOs")
    iso_files = run_lcsas_burn()
    if len(iso_files) < 2:
        print("\n[smoke] WARNING: only 1 disc — swap loop not exercised")

    banner("4. build production meta disc + ISO")
    build_meta_disc()

    banner("5. drive restore.sh via cdemu")
    rc = run_restore(iso_files)
    print(f"\n  restore.sh exit code: {rc}")
    if rc != 0:
        return rc

    banner("6. verify restored files")
    ok = verify_restore(manifest)
    print("\n" + ("  ✅ SMOKE TEST PASSED" if ok else "  ❌ SMOKE TEST FAILED"))
    with contextlib.suppress(Exception):
        cdemu("unload")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
