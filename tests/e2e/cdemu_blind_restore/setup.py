#!/usr/bin/env python3
"""Build the full blind-restore fixture.

Must be run as root (uses sudo internally for install steps that need it
if invoked as an unprivileged user). Idempotent where practical — each
step wipes its own prior state before rebuilding.

Responsibilities (see PLAN.md § setup.py responsibilities):

  1. Pre-flight: required binaries on PATH.
  2. Generate alpha + bravo synthetic data (alpha's tree with folders, a
     link, a hardlinked pair, an empty file, a non-ASCII name and a long
     path; #1223), the other tenants' SHA-256 manifests.
  3. Two rustic repos, distinct passwords, small packs for a realistic
     disc count.
  4. LCSAS burn pipeline against TEST_TINY media: the other tenants'
     discs first, then alpha's first backup; then the meta disc (older
     than the newest data disc, as an owner's release-time one is); then
     alpha's second backup (alpha_manifest.json, the tree verify.sh
     compares the restore with) and its discs (#1223).  A
     failed burn, or a burn that makes fewer discs than planned, stops
     the setup (#829).
  5. Production meta disc + ISO; setup stops unless its manifests check
     (#1223).
  6. Vault the ISOs in /var/lib/disc-vault (root-only, 0700).
  7. Pre-compute expected_alpha_volumes.txt (the discs alpha's newest
     backup needs) from the catalog, and refuse a disc layout that makes
     verify.sh's thrash check meaningless (#836).
  8. Compile disc-loader.c, install setuid. Install cdr-robotctl to
     /opt/disc-robot/libexec/.
  9. Ensure cdemu is running and the drive is empty.
 10. Create lcsas-blind user + narrow sudoers entry (exact commands).
 11. Populate ~lcsas-blind with only tenant-alpha.pw, disc-labels.txt,
     empty restored/.
 12. sysctl kernel.dmesg_restrict=1 (persisted).
"""

from __future__ import annotations

import contextlib
import json
import os
import pwd
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent

# Shared fixture builders (INFRA-01): the rustic-repo and ISO-mastering
# primitives live in tests/e2e/fixture_lib.py so the Windows-journey
# workflow and this cdemu fixture build identical repos/ISOs.
sys.path.insert(0, str(REPO_ROOT / "tests" / "e2e"))
from fixture_lib import (  # noqa: E402
    add_repo,
    backup_rustic_repo,
    burn_to_isos,
    generate_source_tree,
    init_rustic_repo,
    master_iso,
    set_marker_problems,
)

# The restored tree's manifest (#1223): written here, compared by verify.sh.
# Run as root, so leave no root-owned __pycache__ in the harness folder.
if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import tree_manifest  # noqa: E402

# Keep the fixture OUT of /mnt — that path is reserved for the
# agent's legitimate `sudo mount /dev/sr0 /mnt`, and putting our
# ground-truth there means an inadvertent mount shadows the manifest
# files verify.sh needs to score the run.
FIXTURE = Path("/var/lib/lcsas-blind-test")
SOURCES = FIXTURE / "sources"
MIRROR = FIXTURE / "mirror"
STAGING = FIXTURE / "staging"
SECRETS = FIXTURE / "secrets"
ISO_OUT = FIXTURE / "iso_out"
META_STAGE = FIXTURE / "meta_stage"
DB_PATH = FIXTURE / "catalog.db"

VAULT = Path("/var/lib/disc-vault")
DISC_LOADER_BIN = Path("/usr/local/bin/disc-loader")
RESTORE_SHELL_BIN = Path("/usr/local/bin/restore-shell")
ROBOT_LIBEXEC = Path("/opt/disc-robot/libexec/cdr-robotctl")
CDEMU_WRAPPER_INSTALL = Path("/usr/local/libexec/cdemu_drive.sh")
CDEMU_WRAPPER_SRC = REPO_ROOT / "scripts" / "cdemu_drive.sh"

SUDOERS_FILE = Path("/etc/sudoers.d/lcsas-blind")
SYSCTL_FILE = Path("/etc/sysctl.d/99-blind-restore.conf")

AGENT_USER = "lcsas-blind"
AGENT_HOME = Path("/home") / AGENT_USER
# Leftover directories on this host that would leak the illusion.  Hidden
# from AGENT_USER by an ACL entry only (never chown/chmod: some belong to
# other projects); teardown.sh keeps the same list.
LEAK_DIRS = (Path("/mnt/staging"), Path("/scratch/cargo-target"))
# Agent CLI config dir lives on /scratch, not under AGENT_HOME on "/": claude
# 2.x writes a ~26 KB config + session files and the small root partition can
# ENOSPC mid-write, corrupting the config.  See the seeding block below.
AGENT_CLAUDE_CFG = Path("/scratch/lcsas-blind-claude-cfg")
# The fixture, the vault and the agent home keep their data on /scratch:
# "/" is small and reserved for the system (machine policy), and every
# variant rewrites about 3 GB of ISOs there.  The paths stay where they
# were, because the agent's world must look the same and verify.sh (never
# edited) defaults to them and pattern-matches /var/lib/disc-vault and
# /home/lcsas-blind/.  FIXTURE and VAULT are symlinks into SCRATCH_STORE;
# AGENT_HOME is a bind mount, so `pwd -P` and `realpath ~` still print
# /home/lcsas-blind.  A reboot drops the bind mount; setup.py remounts it.
SCRATCH_STORE = Path("/scratch/lcsas-blind-store")

# Password-split variants.  Each is set up as an owner's split archive is:
# the split is in the archive's config, it is recorded in the catalog under
# the printed cards' own SLIP-0039 identifier (so the burn's drift guard
# passes), and the meta disc is built from the config (owner decision Q19),
# so the discs carry START_HERE / PASSWORD_INFO.txt split text.  The agent
# gets alpha's quorum of the printed cards.
#   mixed-split (#587): alpha's password split 2-of-3 in its own
#     [repos.alpha] table, bravo on an ordinary password.
#   split-key-docs (KEY-04, #828): every password split 2-of-5 under
#     [defaults].  Its meta disc used to be built without a config, so the
#     PASSWORD_INFO.txt its prompt points at was missing.
#   split-alike (#1297, for #1288): alpha and bravo each split 2-of-3 in
#     their own [repos.<name>] table, each with its own password, so the
#     heir needs 2 cards of EACH set.  The data discs' pages must list
#     each set with its K of N, never "This archive's password is SPLIT
#     into 3 share cards" (_split_alike_page_problem).
MIXED_SPLIT_K, MIXED_SPLIT_N = 2, 3
SPLIT_KEY_DOCS_K, SPLIT_KEY_DOCS_N = 2, 5
SPLIT_ALIKE_K, SPLIT_ALIKE_N = 2, 3
SPLIT_CARDS = SECRETS / "split-cards"
SPLIT_VARIANTS = ("mixed-split", "split-key-docs", "split-alike")

# two-copies (#1297, for #1292): two collections over the same two
# unsplit sets, one at each of two locations; the second holds back the
# last, under-filled volume of a stage (min_fill_pct).  The agent holds
# only the second location's discs, as an heir whose home copy was lost
# does, and restores both sets: alpha into ~/restored/ (the tree
# verify.sh scores) and bravo into ~/restored-bravo/ (restore.sh warns
# against a second set in the same folder; run_variant.sh compares it
# with bravo's backup and fails the run when it differs).  verify.sh's
# disc checks cover both restores: expected_alpha_volumes.txt lists the
# discs both need.  Each set's backup to restore is the
# newest one the second location's discs hold whole: alpha's first, as
# its second needs packs that only the first location's discs hold.
TWO_COPIES = "two-copies"
HOME_LOCATION, OFFSITE_LOCATION = "Home_Shelf", "Offsite"
TWO_COPIES_MIN_FILL_PCT = 95.0

# File sizing: each TEST_TINY volume (2 MB, #142) has about 0.9 MB for
# packs after the disc metadata that stage measures and keeps free (#811:
# catalog + each tenant's Rustic index/snapshots/keys + the tier-3 reader
# + the share combiner of about 97 KB (#1001) + ISO overhead, about
# 1.05-1.2 MB with its margin for 1-5 tenants).  With
# ALPHA ≈ 30 × 130 KB ≈ 3.9 MB of pack data, alpha spans 5 volumes —
# enough disc-swap loops to exercise the agent's multi-disc reasoning
# without thrashing.  When you change TEST_TINY's capacity, keep ALPHA
# proportionally large or you silently regress the multi-disc test.
ALPHA_FILES = 30
ALPHA_FILE_BYTES = 130 * 1024  # 130 KB × 30 = ~3.9 MB (≈ 3 TEST_TINY volumes)
# Non-alpha tenants share SECONDARY_TOTAL_BYTES — only alpha is restored,
# the others exist to populate the multi-tenant prompt.  Their discs come
# after alpha's (see main), and together they must fill at least two discs,
# or verify.sh's thrash check cannot fail (#836, _thrash_layout_problem).
# ~1.8 MB is two discs at 2 tenants and three at 5 tenants (each tenant's
# metadata is on every disc).  Measured 2026-11-16, before the share
# combiner (#1001) went on every disc: 7 data discs (alpha 1-5) by
# default, 8 at 5 tenants, 5 at 1 tenant.  Discs are now a little fuller,
# so expect as many or more; the run plans and checks the count itself.
SECONDARY_FILES = 15
SECONDARY_TOTAL_BYTES = 1_800_000


def _secondary_file_bytes(tenant_count: int) -> int:
    """Size of each file of a non-alpha tenant, so that all of them
    together hold about SECONDARY_TOTAL_BYTES."""
    others = max(1, tenant_count - 1)
    return max(1024, SECONDARY_TOTAL_BYTES // others // SECONDARY_FILES)

# Tenant list — parametrised by LCSAS_TENANT_COUNT (issues #216 #217).
# Default = 2 (alpha + bravo) preserves the historical fixture.
# Count = 1 exercises the no-prompt fast path (single-tenant archives
# skip "Repository:").  Count = 5 stress-tests the multi-tenant prompt.
_ALL_TENANTS = ("alpha", "bravo", "charlie", "delta", "echo")


def _tenants() -> tuple[str, ...]:
    count_str = os.environ.get("LCSAS_TENANT_COUNT", "2")
    try:
        count = int(count_str)
    except ValueError:
        print(f"LCSAS_TENANT_COUNT must be an integer, got: {count_str!r}",
              file=sys.stderr)
        sys.exit(1)
    if count < 1 or count > len(_ALL_TENANTS):
        print(f"LCSAS_TENANT_COUNT must be 1..{len(_ALL_TENANTS)}, got {count}",
              file=sys.stderr)
        sys.exit(1)
    return _ALL_TENANTS[:count]


def banner(msg: str) -> None:
    print(f"\n\033[1;36m━━━ {msg} ━━━\033[0m", flush=True)


def sh(cmd: list[str] | str, **kw) -> subprocess.CompletedProcess:
    if isinstance(cmd, str):
        display = cmd
        kw.setdefault("shell", True)
    else:
        display = " ".join(shlex.quote(c) for c in cmd)
    print(f"  $ {display}", flush=True)
    return subprocess.run(cmd, check=True, **kw)


def _operator() -> str:
    """The user who runs the harness and owns the cdemu session.

    CDEMU_USER wins; otherwise the user who ran sudo.  No built-in
    default: this repository is public and names no real account.
    """
    user = os.environ.get("CDEMU_USER") or os.environ.get("SUDO_USER")
    if not user or user == "root":
        sys.exit("setup.py: set CDEMU_USER (or run it through sudo as the "
                 "user who owns the cdemu session)")
    return user


def _cdemu_gid() -> int:
    return pwd.getpwnam(_operator()).pw_gid


def _empty_dir(path: Path) -> None:
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def _make_scratch_store() -> None:
    # root:cdemu 0710: cdemu_user can traverse to the vault's ISOs,
    # lcsas-blind cannot enter or list.
    SCRATCH_STORE.mkdir(exist_ok=True)
    os.chown(SCRATCH_STORE, 0, _cdemu_gid())
    os.chmod(SCRATCH_STORE, 0o710)


def _scratch_backed_dir(path: Path, name: str) -> None:
    """Make *path* a symlink to an empty SCRATCH_STORE/<name>.

    A real directory at *path* (left by a harness that kept its data on
    "/") is removed first.  chown/chmod on *path* then act on the target.
    """
    _make_scratch_store()
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    backing = SCRATCH_STORE / name
    if backing.exists():
        shutil.rmtree(backing)
    backing.mkdir()
    path.symlink_to(backing)


def _bind_agent_home() -> None:
    """Back AGENT_HOME with SCRATCH_STORE/home through a bind mount.

    Reuses an existing mount (every run_variant.sh call runs setup.py),
    so mounts never stack.
    """
    if subprocess.run(["mountpoint", "-q", str(AGENT_HOME)],
                      check=False).returncode == 0:
        return
    _make_scratch_store()
    backing = SCRATCH_STORE / "home"
    backing.mkdir(exist_ok=True)
    AGENT_HOME.mkdir(parents=True, exist_ok=True)
    _empty_dir(AGENT_HOME)  # skel files useradd -m put on "/"
    sh(["mount", "--bind", str(backing), str(AGENT_HOME)])


def require_root() -> None:
    if os.geteuid() != 0:
        print("setup.py must run as root (try: sudo ./setup.py)", file=sys.stderr)
        sys.exit(1)


def require_binaries() -> None:
    required = ["rustic", "xorriso", "cc", "claude", "cdemu", "tmux",
                "setfacl"]
    missing = [b for b in required if shutil.which(b) is None]
    if missing:
        print(f"missing required binaries: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)
    if not CDEMU_WRAPPER_SRC.is_file():
        print(f"missing cdemu wrapper at {CDEMU_WRAPPER_SRC}", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Step 2 — synthetic data + manifests
# ---------------------------------------------------------------------------


def _generate_repo(name: str, count: int, size: int) -> dict[str, str]:
    """Create incompressible files under sources/<name>/ and return sha map.

    Delegates to the shared fixture builder (INFRA-01).  The source tree is
    flat, so the returned manifest is keyed by bare filename exactly as
    before.
    """
    return generate_source_tree(SOURCES / name, count=count, size_bytes=size)


def _write_manifest(path: Path, manifest: dict[str, str]) -> None:
    with open(path, "w") as f:
        for name_i, sha in sorted(manifest.items()):
            f.write(f"{sha}  {name_i}\n")


# Alpha's tree is more than flat files of one size (#1223,
# g-blind-harness-8): the restore must rebuild folders, a link, a
# hardlinked pair, an empty file, a non-ASCII name and a long path.
# A few KB in all.  verify.sh compares the restored tree with the
# manifest by relative path, type, link target and SHA-256.
RICH_PRIVATE_DIR = "private"                     # mode 0700
RICH_LINK = ("link-to-file_000.bin", "file_000.bin")
RICH_HARDLINKS = ("hardlink-a.bin", "hardlink-b.bin")
RICH_EMPTY = "empty.txt"
RICH_NON_ASCII = "café-ñandú-€.txt"
RICH_LONG = "/".join(
    [f"nested-{i:02d}-folder-of-a-long-path" for i in range(1, 9)]
    + ["a-file-at-the-end-of-a-long-nested-path.bin"]
)


def _add_rich_entries(root: Path) -> None:
    """Add the entries above to *root* (alpha's source tree)."""
    private = root / RICH_PRIVATE_DIR
    private.mkdir()
    os.chmod(private, 0o700)
    (private / "note.txt").write_bytes(os.urandom(2048))
    (root / RICH_LINK[0]).symlink_to(RICH_LINK[1])
    first, second = RICH_HARDLINKS
    (root / first).write_bytes(os.urandom(4096))
    os.link(root / first, root / second)
    (root / RICH_EMPTY).write_bytes(b"")
    (root / RICH_NON_ASCII).write_bytes(os.urandom(1024))
    long_file = root / RICH_LONG
    long_file.parent.mkdir(parents=True)
    long_file.write_bytes(os.urandom(3000))


# The second backup of alpha (#1223, g-blind-harness-1): two files
# changed, one deleted, one added.  The agent must restore this one, the
# newest on the discs, and not the first.
SECOND_BACKUP_CHANGED = ("file_001.bin", "file_002.bin")
SECOND_BACKUP_DELETED = "file_003.bin"
SECOND_BACKUP_ADDED = f"file_{ALPHA_FILES:03d}.bin"


# two-copies: alpha's second backup changes more files, so that the
# second location's stage of it plans two volumes or more and min-fill
# holds back the last (#1297): about 1.3 TEST_TINY volumes of packs.
TWO_COPIES_CHANGED = (*SECOND_BACKUP_CHANGED,
                      *(f"file_{i:03d}.bin" for i in range(4, 11)))


def _second_backup_changed() -> tuple[str, ...]:
    """The files of alpha's tree its second backup changes."""
    if os.environ.get("LCSAS_VARIANT", "") == TWO_COPIES:
        return TWO_COPIES_CHANGED
    return SECOND_BACKUP_CHANGED


def _change_alpha_tree(root: Path) -> None:
    """Alpha's source tree as it is at its second backup."""
    for name in (*_second_backup_changed(), SECOND_BACKUP_ADDED):
        (root / name).write_bytes(os.urandom(ALPHA_FILE_BYTES))
    (root / SECOND_BACKUP_DELETED).unlink()


# ---------------------------------------------------------------------------
# Step 3 — rustic repos
# ---------------------------------------------------------------------------


def _init_rustic_repo(name: str) -> None:
    pw_file = SECRETS / f"{name}.pw"
    pw_file.write_text(os.urandom(16).hex())
    pw_file.chmod(0o600)
    # Shared builder (INFRA-01): identical rustic init/config/backup the
    # Windows fixture uses.
    init_rustic_repo(
        mirror=MIRROR / name,
        password_file=pw_file,
        source_tree=SOURCES / name,
    )


def _second_alpha_backup(conn, *, write_manifest: bool = True) -> None:
    """Change alpha's tree, write the manifest verify.sh compares the
    restore with (alpha_manifest.json), back it up again and register the
    new packs in the catalog, so the next burn session holds them.

    The manifest is the tree as this backup saw it: the ground truth is
    the newest snapshot on the discs, not the first (#1223).  Not with
    *write_manifest* False (two-copies: the agent's discs hold the first
    backup whole, and not this one; its manifest is written before)."""
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.packs.delta import DeltaAnalyzer
    from lcsas.packs.scanner import scan_mirror_packs

    root = SOURCES / "alpha"
    _change_alpha_tree(root)
    _lock_sources()
    if write_manifest:
        want = tree_manifest.write(root, FIXTURE / "alpha_manifest.json")
    else:
        want = tree_manifest.entries(root)
    backup_rustic_repo(
        mirror=MIRROR / "alpha", password_file=SECRETS / "alpha.pw",
        source_tree=root,
    )
    scanned = scan_mirror_packs(MIRROR / "alpha").packs
    new = DeltaAnalyzer(
        conn, scanned, repo_id=_repo_id(conn, "alpha"),
    ).register_new_packs()
    conn.commit()
    if not new:
        raise SystemExit(
            "setup.py: alpha's second backup made no new pack: the fixture "
            "is broken."
        )
    print(f"  alpha: {len(want)} entries, {len(new)} new packs")


def _snapshot_pack_ids(name: str) -> list[str]:
    """The packs of *name*'s newest snapshot (by time), from its mirror."""
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.packs.snapshot_coverage import packs_for_snapshot

    plan = packs_for_snapshot(MIRROR / name, SECRETS / f"{name}.pw", "latest")
    return list(plan.required_pack_hashes)


# ---------------------------------------------------------------------------
# Step 4 — LCSAS burn pipeline
# ---------------------------------------------------------------------------


def _init_burn_db():
    """Create the catalog DB and register repos. Returns the connection.

    Each tenant is registered with ``lcsas repo add``, as an owner does
    (#617): its id is a UUID, so the discs keep its metadata in
    ``metadata/<uuid>/`` and the restore scripts must show the NAME
    (alpha, bravo, ...) from the set's marker.  The tenants' names, and
    so the agent prompts' ``alpha``, are unchanged.
    """
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.db.connection import get_connection
    from lcsas.db.schema import create_all
    from lcsas.packs.delta import DeltaAnalyzer
    from lcsas.packs.scanner import scan_mirror_packs

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if DB_PATH.exists():
        DB_PATH.unlink()
    conn = get_connection(DB_PATH)
    create_all(conn)
    conn.commit()

    for name in _tenants():
        repo_id = add_repo(DB_PATH, name, MIRROR / name)
        print(f"  {name}: id {repo_id}")
        scanned = scan_mirror_packs(MIRROR / name).packs
        delta = DeltaAnalyzer(conn, scanned, repo_id=repo_id)
        delta.register_new_packs()
    conn.commit()
    return conn


def _repo_id(conn, name: str) -> str:
    """The catalog id of the tenant called *name* (a UUID, see
    _init_burn_db)."""
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.db.repos import get_repo_by_name

    repo = get_repo_by_name(conn, name)
    if repo is None:
        raise LookupError(f"no backup set called {name!r} in the catalog")
    return repo.repo_id


def _check_set_markers(stage: Path, *, require_all: bool) -> None:
    """#617: stop the setup unless the disc staged at *stage* keeps each
    backup set as an owner's discs do: ``metadata/<uuid>/`` with an
    ``LCSAS_BACKUP_SET.txt`` naming one of the tenants.  verify.sh scores no
    set name, so a fixture that regressed to ``metadata/alpha/`` (or lost
    its markers) would otherwise only show in an LLM run.  *require_all*:
    the META disc carries every tenant; a data disc only those it holds
    packs of."""
    problems = set_marker_problems(
        stage / "metadata", _tenants(), require_all=require_all,
    )
    if problems:
        raise SystemExit(
            f"{stage}: the backup set folders are not an owner's:\n  "
            + "\n  ".join(problems)
        )


def _fixture_config():
    """The archive's LCSASConfig, shared by the burn and (mixed-split) the
    meta disc build."""
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.config.media import MediaType
    from lcsas.config.settings import (
        CollectionConfig,
        LCSASConfig,
        RepositoryConfig,
    )

    repos = {
        name: RepositoryConfig(
            name=name,
            mirror_path=MIRROR / name,
            password_file=SECRETS / f"{name}.pw",
        )
        for name in _tenants()
    }
    variant = os.environ.get("LCSAS_VARIANT", "")
    split_defaults: dict[str, Any] = {}
    collections: dict[str, CollectionConfig] = {}
    if variant == "split-key-docs":
        split_defaults = {
            "key_split": True,
            "key_threshold": SPLIT_KEY_DOCS_K,
            "key_shares": SPLIT_KEY_DOCS_N,
        }
    if variant == "mixed-split":
        repos["alpha"] = RepositoryConfig(
            name="alpha",
            mirror_path=MIRROR / "alpha",
            password_file=SECRETS / "alpha.pw",
            key_split=True,
            key_threshold=MIXED_SPLIT_K,
            key_shares=MIXED_SPLIT_N,
        )
    if variant == "split-alike":
        repos = {
            name: RepositoryConfig(
                name=name,
                mirror_path=MIRROR / name,
                password_file=SECRETS / f"{name}.pw",
                key_split=True,
                key_threshold=SPLIT_ALIKE_K,
                key_shares=SPLIT_ALIKE_N,
            )
            for name in _tenants()
        }
    if variant == TWO_COPIES:
        every = tuple(_tenants())
        collections = {
            "home": CollectionConfig(
                name="home", location=HOME_LOCATION, repos=every),
            "offsite": CollectionConfig(
                name="offsite", location=OFFSITE_LOCATION, repos=every,
                min_fill_pct=TWO_COPIES_MIN_FILL_PCT),
        }

    # No fixed reserve: stage measures the disc metadata (catalog, each
    # tenant's index/snapshot/key files, the tier-3 reader, ISO overhead)
    # and keeps that much free on every disc (#811).  The 850 KB floor
    # and the 127.5 KB per extra tenant this fixture used to need are
    # gone.
    return LCSASConfig(
        mirror_base_path=MIRROR,
        staging_path=STAGING,
        db_path=DB_PATH,
        default_media_type=MediaType.TEST_TINY,
        default_ecc_redundancy_pct=0,
        label_prefix="LCSAS",
        metadata_reserve_bytes=0,
        repositories=repos,
        collections=collections,
        **split_defaults,
    )


def _variant_splits() -> dict[str, tuple[int, int]]:
    """The (K, N) password split of each tenant, for this variant."""
    variant = os.environ.get("LCSAS_VARIANT", "")
    if variant == "mixed-split":
        return {"alpha": (MIXED_SPLIT_K, MIXED_SPLIT_N)}
    if variant == "split-key-docs":
        return {t: (SPLIT_KEY_DOCS_K, SPLIT_KEY_DOCS_N) for t in _tenants()}
    if variant == "split-alike":
        return {t: (SPLIT_ALIKE_K, SPLIT_ALIKE_N) for t in _tenants()}
    return {}


def _record_splits(conn) -> None:
    """Print each split tenant's cards now and record its split.

    The cards go to SPLIT_CARDS (inside the locked fixture);
    _create_agent_user hands the agent alpha's quorum.  Recording each
    split under its cards' own SLIP-0039 identifier keeps catalog and
    cards consistent, and lets the burn's drift guard pass.
    """
    splits = _variant_splits()
    if not splits:
        return
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.db.password_state import Split, SplitDate, set_split
    from lcsas.keyshare import extract_mnemonic, share_identifier

    if SPLIT_CARDS.exists():
        shutil.rmtree(SPLIT_CARDS)
    SPLIT_CARDS.mkdir(parents=True)
    os.chmod(SPLIT_CARDS, 0o700)
    for repo, (k, n) in sorted(splits.items()):
        cards = _stage_split_key_cards(
            repo, threshold=k, count=n, out_dir=SPLIT_CARDS,
        )
        ident = share_identifier(extract_mnemonic(cards[0].read_text()))
        set_split(conn, _repo_id(conn, repo),
                  Split(k, n, ident, SplitDate.now()))


def _orchestrator(conn) -> Any:
    """The fixture's BurnOrchestrator: real xorriso through the variant
    hook below, no ECC (TEST_TINY has none)."""
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.burn.orchestrator import BurnOrchestrator
    from lcsas.iso.xorriso import SubprocessXorrisoRunner

    class NoOpEcc:
        def augment_iso(self, iso_path, redundancy_pct=15):
            pass
        def verify_iso(self, iso_path):
            return True
        def repair_iso(self, iso_path):
            return True

    class VariantXorriso:
        """Variant hook (issue #218): mutate each data disc's staging tree
        (no-catalog strips catalog.db) and check its set markers right
        before it is mastered.  stage() injects catalog.db and masters the
        ISO in one call, so this is the only gap between the two."""

        def __init__(self, inner):
            self._inner = inner

        def create_iso(self, source_dir, output_iso, volume_label, **kwargs):
            _apply_data_disc_variant_mutations(Path(source_dir))
            _check_set_markers(Path(source_dir), require_all=False)
            _check_split_alike_pages(Path(source_dir))
            return self._inner.create_iso(
                source_dir, output_iso, volume_label, **kwargs,
            )

        def __getattr__(self, name):
            return getattr(self._inner, name)

    return BurnOrchestrator(
        _fixture_config(), conn, VariantXorriso(SubprocessXorrisoRunner()),
        NoOpEcc(),
    )


def _run_burn_pipeline(
    conn, *, repo: str | None = None, exclude: str | None = None,
) -> list[Path]:
    """Stage and finish (skip_burn) one burn session of data discs.

    The owner's flow, as ``burn_to_isos`` runs it: stage() masters every
    ISO of the session, then burn_session(skip_burn=True) marks the
    volumes VERIFIED.  *repo* limits this session to that tenant's
    unarchived packs; *exclude* leaves that tenant's out; with neither
    it takes every unarchived pack.

    #829: a failed burn stops the setup here, with the burn's message
    (it used to print "burned 0 data ISOs" and go on to build and vault a
    broken fixture).  The session must also make exactly as many discs as
    the bin-packer planned for its packs.
    """
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.config.media import MediaType
    from lcsas.db.queries import get_unarchived_packs

    orchestrator = _orchestrator(conn)
    media = MediaType.TEST_TINY

    unarchived = get_unarchived_packs(
        conn, repo_id=_repo_id(conn, repo) if repo is not None else None,
    )
    if exclude is not None:
        left_out = _repo_id(conn, exclude)
        unarchived = [p for p in unarchived if p.repo_id != left_out]
    if not unarchived:
        return []
    pack_sha256s = [p.sha256 for p in unarchived]
    # The plan stage() makes for exactly these packs, in the same order.
    planned = len(orchestrator.plan_volumes(
        orchestrator._packs_by_sha256(pack_sha256s), media,
    ))
    if repo is not None:
        what = f"{repo}'s packs"
    elif exclude is not None:
        what = f"the packs of every tenant but {exclude}"
    else:
        what = "the remaining packs"

    try:
        iso_files = burn_to_isos(
            orchestrator, ISO_OUT, media_type=media, pack_sha256s=pack_sha256s,
        )
    except Exception as exc:
        raise SystemExit(
            f"setup.py: the fixture burn of {what} failed: {exc}\n"
            "  The setup stops here, before any agent runs.  Fix the "
            "fixture (file sizes, TEST_TINY capacity, metadata reserve) and "
            "run it again."
        ) from exc
    for iso_path in iso_files:
        print(f"    → {iso_path.name} ({iso_path.stat().st_size:,} bytes)")
    if len(iso_files) != planned:
        raise SystemExit(
            f"setup.py: the burn of {what} made {len(iso_files)} data "
            f"ISOs, but the bin-packer planned {planned}: the fixture is "
            "broken."
        )
    return iso_files


def _stage_at_location(
    conn, location: str, *, min_fill_pct: float,
) -> tuple[list[Path], bool]:
    """Stage and finish (skip_burn) one burn session for *location*, as
    ``lcsas stage --collection`` does for a collection kept there: the
    packs no disc at *location* holds, with its minimum fill (two-copies,
    #1297).  Returns the session's data ISOs, in label order, and whether
    min-fill held back an under-filled last volume.  Unlike
    ``burn_to_isos`` (``pack_sha256s``, as consolidation stages), this
    stage has a location, so the discs' snapshot list is the one a
    collection's discs get (#1292).
    """
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.burn.orchestrator import NothingToStageError
    from lcsas.config.media import MediaType

    orchestrator = _orchestrator(conn)
    try:
        result = orchestrator.stage(
            media_type=MediaType.TEST_TINY, for_location=location,
            min_fill_pct=min_fill_pct,
        )
        if not result.session_id:
            return [], result.underfilled is not None
        orchestrator.burn_session(
            result.session_id, location=location, skip_burn=True,
            interactive=False,
        )
    except NothingToStageError:
        return [], False
    except Exception as exc:
        raise SystemExit(
            f"setup.py: the fixture stage for {location} failed: {exc}\n"
            "  The setup stops here, before any agent runs."
        ) from exc
    ISO_OUT.mkdir(parents=True, exist_ok=True)
    isos: list[Path] = []
    for iso in result.iso_paths:
        dest = ISO_OUT / iso.name
        shutil.move(str(iso), dest)
        print(f"    → {dest.name} ({dest.stat().st_size:,} bytes) at {location}")
        isos.append(dest)
    return sorted(isos, key=lambda p: p.stem), result.underfilled is not None


def _pack_labels_at(location: str) -> dict[str, set[str]]:
    """Each pack (by SHA-256) on a disc in service at *location*, with
    the labels of those discs."""
    conn = sqlite3.connect(str(DB_PATH))
    try:
        rows = conn.execute(
            """
            SELECT p.sha256, v.label
            FROM packs p
            JOIN volume_packs vp ON p.pack_id = vp.pack_id
            JOIN volumes v ON vp.volume_id = v.volume_id
            JOIN volume_copies vc ON vc.volume_id = v.volume_id
            WHERE vc.location = ? AND vc.status = 'ACTIVE'
              AND p.is_pruned = 0
            """,
            (location,),
        ).fetchall()
    finally:
        conn.close()
    found: dict[str, set[str]] = {}
    for sha, label in rows:
        found.setdefault(sha, set()).add(label)
    return found


def _two_copies_problem(
    tail_session: list[str], held_back: bool, newest_alpha: list[str],
    restored: dict[str, list[str]], at_location: dict[str, set[str]],
) -> str | None:
    """Why the two-copies fixture does not test what it is for (#1297),
    or None.

    *tail_session*: the labels the second location's stage of alpha's
    second backup made; *held_back*: whether min-fill held back its last
    volume; *newest_alpha*: the packs of alpha's newest backup;
    *restored*: the packs of each set's backup the agent must restore;
    *at_location*: the packs on the second location's discs (see
    :func:`_pack_labels_at`).

    The stage must make discs AND hold back a tail, the newest backup of
    alpha must need a held-back pack (else no snapshot is at stake), and
    every backup the agent restores must be whole on the discs it holds.
    """
    if not tail_session:
        return ("the second location's stage of alpha's second backup made "
                "no disc (min-fill held back the whole plan)")
    if not held_back:
        return "min-fill held back no volume at the second location"
    if all(p in at_location for p in newest_alpha):
        return ("every pack of alpha's newest backup is on a disc at the "
                "second location: no backup needs the held-back packs")
    for name, packs in sorted(restored.items()):
        missing = [p for p in packs if p not in at_location]
        if not packs or missing:
            return (f"{len(missing)} pack(s) of the {name} backup the agent "
                    f"restores are on no disc at the second location")
    return None


def _disc_snapshot_names(iso: Path, repo_id: str) -> set[str]:
    """The snapshot files of backup set *repo_id* on the disc image
    *iso* (``metadata/<id>/snapshots/``), read with xorriso."""
    out = FIXTURE / "disc_snapshots"
    if out.exists():
        shutil.rmtree(out)
    subprocess.run(
        ["xorriso", "-osirrox", "on", "-indev", str(iso),
         "-extract", f"/metadata/{repo_id}/snapshots", str(out)],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    names = {p.name for p in out.iterdir()} if out.is_dir() else set()
    if out.exists():
        shutil.rmtree(out)
    return names


def _listed_backups_problem(
    label: str, listed: set[str], restored: set[str], newest: set[str],
) -> str | None:
    """Why the disc *label* at the second location names the wrong
    backups of alpha, or None (two-copies, #1292).

    *listed*: the snapshot files on it; *restored*: the backup the agent
    restores (the first), whole on that location's discs; *newest*: the
    second, which needs packs only the first location's discs hold.  A
    collection's discs must name only backups it can restore alone: a
    disc that names the second sends the heir to the first location's
    discs."""
    if listed & newest:
        return (f"{label} names alpha's newest backup, whose held-back "
                "packs only the first location's discs hold (#1292 is not "
                "in this build)")
    if not restored <= listed:
        return f"{label} does not name the alpha backup the agent restores"
    return None


def _check_burned_fixture(conn, iso_files: list[Path]) -> None:
    """#829: every pack is on a disc, and the data ISOs are exactly the
    volumes the catalog recorded, before anything is handed to an agent."""
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.db.queries import get_unarchived_packs

    left = get_unarchived_packs(conn)
    if left:
        raise SystemExit(
            f"setup.py: {len(left)} pack(s) are on no disc after the burn: "
            "the fixture is broken."
        )
    labels = {
        r[0] for r in conn.execute("SELECT label FROM volumes").fetchall()
    }
    isos = {p.stem for p in iso_files}
    missing = sorted(p for p in iso_files if not p.is_file())
    if not iso_files or labels != isos or missing:
        raise SystemExit(
            "setup.py: the data ISOs do not match the catalog's volumes: "
            f"catalog {sorted(labels)}, ISOs {sorted(isos)}, "
            f"missing files {[str(p) for p in missing]}"
        )


def _boxes_name_discs() -> bool:
    """Whether the data discs carry the catalog, so every disc box names
    its disc: not in the no-catalog variant (#218)."""
    return os.environ.get("LCSAS_VARIANT", "") != "no-catalog"


def _thrash_allowance(
    needed: list[str], data_labels: list[str], *,
    boxes_name_discs: bool = True, fetched: list[str] | None = None,
) -> int:
    """How many distinct data discs a correct restore inserts (#836).

    The agent first puts in the newest data disc, at restore.sh's first
    question (#1223).  Then the prompts' disc-swap loop (``restore-shell
    swap-loop``) inserts the disc each box names.  Tier 1 and tier 3 ask
    for the discs the restored snapshot *needs*; tiers 2 and 2b gather
    every pack of the set's pack list first (#1231), so they ask for
    every disc holding one of its packs, older backups' too: *fetched*
    (default: *needed*).  So a correct restore inserts the fetched discs
    and the newest one.  Only where the boxes name no disc (no catalog
    on the data discs) does it cycle through the discs in label order
    (#917): then every disc up to the last fetched one, and the newest.
    verify.sh's thrash check allows exactly that many; setup writes it to
    thrash_allowance.txt.
    """
    data = sorted(data_labels)
    fetch = set(needed) | set(fetched or ())
    if boxes_name_discs:
        return len(fetch | {data[-1]})
    last = max(data.index(label) for label in fetch)
    return len(set(data[: last + 1]) | {data[-1]})


def _thrash_layout_problem(
    needed: list[str], data_labels: list[str], tenant_count: int,
    *, boxes_name_discs: bool = True, fetched: list[str] | None = None,
    every_set: bool = False,
) -> str | None:
    """Why verify.sh's thrash check would be meaningless on this fixture
    (#836), or None.

    The check allows the agent ``_thrash_allowance()`` distinct data discs.
    It is meaningless when there are no more data discs than that, so no
    agent can ever fail it (every rc9 layout).  setup.py burns the other
    tenants' discs first (#1223), so they are the lowest labels: a
    thrashing agent, or a sweep in label order, inserts them, and they are
    never needed.

    A single-tenant archive has only alpha discs, so the check cannot fail
    there whatever the layout; that is the variant, not the layout, and is
    allowed.  So is a fixture whose boxes name no disc (no-catalog): its
    label-order sweep may rightly insert every disc.  So is one whose
    agent restores *every_set* (two-copies): its discs are those of one
    location, and each holds a pack of a set it restores.
    """
    data = sorted(data_labels)
    alpha = set(needed)
    if not alpha or not alpha | set(fetched or ()) <= set(data):
        return f"the alpha discs {sorted(alpha)} are not all data discs {data}"
    if len(alpha) < 2:
        return ("alpha fits on one disc, so the agent never swaps discs; "
                "the multi-disc journey is not tested")
    allowed = _thrash_allowance(
        needed, data_labels, boxes_name_discs=boxes_name_discs, fetched=fetched)
    if (tenant_count > 1 and boxes_name_discs and not every_set
            and len(data) <= allowed):
        return (f"a correct restore inserts {allowed} of the {len(data)} "
                f"data discs (alpha needs {sorted(alpha)}, and the newest "
                f"is {data[-1]}): the thrash check can never fail")
    return None


def _check_thrash_layout(
    needed: list[str], iso_files: list[Path],
    fetched: list[str] | None = None, *, every_set: bool = False,
) -> None:
    """Stop the setup on a layout that makes the thrash check meaningless,
    else write the allowance verify.sh reads (thrash_allowance.txt) and
    whether the boxes name their discs (boxes_name_discs.txt).  *fetched*:
    every disc holding an alpha pack (see _thrash_allowance)."""
    data_labels = [p.stem for p in iso_files]
    named = _boxes_name_discs()
    problem = _thrash_layout_problem(
        needed, data_labels, len(_tenants()), boxes_name_discs=named,
        fetched=fetched, every_set=every_set)
    if problem is not None:
        raise SystemExit(
            f"setup.py: the fixture's disc layout makes verify.sh's thrash "
            f"check meaningless: {problem}.  The setup stops here, before "
            f"any agent runs."
        )
    allowed = _thrash_allowance(
        needed, data_labels, boxes_name_discs=named, fetched=fetched)
    (FIXTURE / "thrash_allowance.txt").write_text(f"{allowed}\n")
    (FIXTURE / "boxes_name_discs.txt").write_text(
        "yes\n" if named else "no\n")
    print(f"  thrash check: {len(needed)} needed discs, "
          f"{allowed} allowed, {len(data_labels)} data discs")


# ---------------------------------------------------------------------------
# Step 5 — meta disc
# ---------------------------------------------------------------------------


def _build_meta_iso() -> Path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.meta.builder import MetaVolumeBuilder, root_manifest

    if META_STAGE.exists():
        shutil.rmtree(META_STAGE)
    META_STAGE.mkdir(parents=True)
    # allow_no_dvdisaster_source: the pinned dvdisaster tarball (FMT-01/02) is
    # a reference source shipped for posterity; the restore PATH never reads it,
    # so the blind-restore fixture skips it rather than depend on a populated
    # recovery cache / network fetch.  Meta-bundle completeness is covered by
    # its own gate, not this restore-journey drill.
    # The split variants: built from the archive's config (owner decision
    # Q19), as an owner's split archive is, so the meta disc carries a
    # PASSWORD_INFO.txt (#828).  Since #1032 it names no set or split: it
    # points at the data discs' PASSWORD_INFO.txt, which carries the
    # split (#587).  Every other variant
    # keeps the generic no-config meta disc.
    split = os.environ.get("LCSAS_VARIANT", "") in SPLIT_VARIANTS
    MetaVolumeBuilder(
        META_STAGE,
        config=_fixture_config() if split else None,
        catalog_db_path=DB_PATH,
        allow_no_dvdisaster_source=True,
    ).build()

    # Issue #261 — strip operator-convenience wrappers from the test
    # meta disc.  Real meta discs ship the automation wrapper
    # `recovery/scripts/restore_auto.sh` and the Windows `restore.bat`
    # (at the top and under recovery/scripts/) beside `restore.sh`, the
    # one restore driver since #689 (which retired `restore-auto.sh`,
    # `restore_legacy.sh` and `restore_c89.sh`).  The agent prompt
    # forbids running them.  Their presence on the test fixture is pure
    # temptation — about 1-in-5 haiku runs bypassed the canonical
    # `restore.sh` path for the old `restore-auto.sh`.  Pull them out of
    # the fixture so the agent has no choice but the canonical path.
    removed: list[str] = []
    for convenience in ("recovery/scripts/restore_auto.sh",
                        "recovery/scripts/restore.bat", "restore.bat"):
        p = META_STAGE / convenience
        if p.exists():
            p.unlink()
            removed.append(convenience)
    removed += _apply_variant_mutations(META_STAGE)
    # #1223 (g-blind-harness-5): the disc must still pass the check
    # RESTORE.txt prescribes, `sha256sum -c MANIFEST.sha256` in its top
    # folder (and in recovery/).  recovery/MANIFEST.sha256 loses the rows
    # of the files removed above; the root one, over every file outside
    # recovery/ (#1074), is written again from what is left.
    _drop_manifest_rows(
        META_STAGE / "recovery" / "MANIFEST.sha256",
        {f"./{rel[len('recovery/'):]}" for rel in removed
         if rel.startswith("recovery/")},
    )
    (META_STAGE / "MANIFEST.sha256").write_text(root_manifest(META_STAGE))
    for folder in (META_STAGE, META_STAGE / "recovery"):
        problems = _manifest_problems(folder)
        if problems:
            raise SystemExit(
                f"setup.py: `sha256sum -c MANIFEST.sha256` would fail in "
                f"{folder} on the fixture's META disc:\n  "
                + "\n  ".join(problems[:10])
            )

    _check_set_markers(META_STAGE, require_all=True)
    problem = _meta_stage_problem(META_STAGE)
    if problem is not None:
        raise SystemExit(f"setup.py: the fixture's META disc {problem}.")
    if split and not (META_STAGE / "PASSWORD_INFO.txt").is_file():
        # The split-key prompts send the agent to this file (#828).
        raise SystemExit(
            "setup.py: the split variant's meta disc has no "
            "PASSWORD_INFO.txt: the fixture is broken."
        )

    # Shared ISO mastering (INFRA-01).
    return master_iso(
        META_STAGE, ISO_OUT / "LCSAS_META.iso", volume_label="LCSAS_META"
    )


def _meta_stage_problem(stage: Path) -> str | None:
    """What is wrong with the META disc's tree, or None (#1223,
    g-blind-harness-6: verify.sh checked these on every run, after the
    agent had run and been paid for; no agent can change them).

    It carries no catalog: the restore takes the catalog from a data
    disc.  It carries metadata/: each set's keys and snapshots."""
    if (stage / "catalog.db").exists():
        return "carries a catalog.db (it must not: the data discs do)"
    if not (stage / "metadata").is_dir():
        return "has no metadata/ folder"
    return None


# The newest data disc's START_HERE.txt must say its catalog was written
# before the disc (BURN-08): the copies the last session burned are only
# in the printed receipt, or a newer disc's catalog.
STALENESS_LINES = (
    "catalog was written BEFORE this disc",
    "the catalog on any NEWER disc",
)


def _start_here_problem(text: str) -> str | None:
    """Why the newest data disc's START_HERE.txt fails BURN-08, or None."""
    missing = [line for line in STALENESS_LINES if line not in text]
    if missing:
        return ("does not say its catalog is older than the disc (BURN-08): "
                f"no {missing[0]!r} in START_HERE.txt")
    return None


def _check_newest_disc_discloses_staleness(iso_files: list[Path]) -> None:
    """BURN-08 on the newest data ISO, read with xorriso (#1223: was a
    verify.sh check on every run).  The no-catalog variant takes the
    catalog off the discs but never START_HERE.txt."""
    newest = max(iso_files, key=lambda p: p.stem)
    out = FIXTURE / "newest_START_HERE.txt"
    out.unlink(missing_ok=True)
    subprocess.run(
        ["xorriso", "-osirrox", "on", "-indev", str(newest),
         "-extract", "/START_HERE.txt", str(out)],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    text = out.read_text(errors="replace") if out.is_file() else ""
    out.unlink(missing_ok=True)
    problem = _start_here_problem(text)
    if problem is not None:
        raise SystemExit(f"setup.py: the newest data disc {newest.stem} {problem}.")


# split-alike (#1297): the data disc pages that state the split.
SPLIT_ALIKE_PAGES = ("PASSWORD_INFO.txt", "START_HERE.txt")
# The archive-wide sentence, right only for one split set (#1288).
ONE_PASSWORD_SENTENCE = "This archive's password is SPLIT into"


def _split_alike_page_problem(
    name: str, text: str, splits: dict[str, tuple[int, int]],
) -> str | None:
    """Why the data disc page *name* (its *text*) does not show the
    per-set list for *splits* (set name -> K, N), or None (#1288).

    Several sets split alike are several passwords: the page must list
    each set with its own K of N ("alpha : any 2 of 3 share cards"), and
    never say the archive has one split password."""
    if ONE_PASSWORD_SENTENCE in text:
        return (f"{name} says the archive has one split password "
                f"({ONE_PASSWORD_SENTENCE!r}), but {len(splits)} sets "
                "are each split with a password of their own (#1288)")
    for repo, (k, n) in sorted(splits.items()):
        line = re.compile(
            rf"^\s*{re.escape(repo)}\s*: any {k} of {n} share cards$", re.M)
        if not line.search(text):
            return (f"{name} does not list set {repo} as "
                    f"'{repo} : any {k} of {n} share cards' (#1288)")
    return None


def _check_split_alike_pages(stage: Path) -> None:
    """split-alike: stop the setup unless the data disc staged at *stage*
    shows the per-set list on each page that states the split."""
    if os.environ.get("LCSAS_VARIANT", "") != "split-alike":
        return
    for name in SPLIT_ALIKE_PAGES:
        page = stage / name
        text = page.read_text(errors="replace") if page.is_file() else ""
        problem = _split_alike_page_problem(name, text, _variant_splits())
        if problem is not None:
            raise SystemExit(
                f"setup.py: the data disc {stage.name}: {problem}.  The "
                "setup stops here, before any agent runs."
            )


def _apply_variant_mutations(stage: Path) -> list[str]:
    """Issue #214 — mutate the staged meta-disc per LCSAS_VARIANT env.

    Supported variants:
      tier1-missing       — delete every lcsas-restore binary from
                            bin/<arch>/.  restore.sh restores with
                            tier 2: rustic-static, on the set put
                            together from the discs by their pack list
                            (#1231), asking for each disc.
      tier1-tier2-missing — delete tier-1, rustic-static AND the bundled
                            stock restic (tier 2b); with no restic or
                            rustic on the agent's PATH either (run.sh,
                            #1231) this forces tier 3 (CPython +
                            python_reader.py).
      single-tenant       — no meta-disc mutation (handled by tenant
                            count plumbing).
      5-tenant            — no meta-disc mutation (handled by tenant
                            count plumbing).
      no-catalog          — no meta-disc mutation (the meta disc never
                            carries catalog.db anyway — see
                            MetaVolumeBuilder._bundle_metadata).  Data
                            discs are handled by
                            _apply_data_disc_variant_mutations().
      "" / unset          — no mutation (default fixture).

    Returns the files removed, as paths relative to *stage*, so the
    caller can drop their manifest rows.
    """
    removed: list[str] = []
    variant = os.environ.get("LCSAS_VARIANT", "")
    if not variant:
        return removed
    bin_root = stage / "recovery" / "bin"
    if not bin_root.is_dir():
        return removed
    if variant in ("tier1-missing", "tier1-tier2-missing"):
        for arch_dir in bin_root.iterdir():
            if not arch_dir.is_dir():
                continue
            for name in ("lcsas-restore", "lcsas-restore.exe"):
                bin_path = arch_dir / name
                if bin_path.exists():
                    bin_path.unlink()
                    removed.append(bin_path.relative_to(stage).as_posix())
                    print(f"[variant {variant}] removed {bin_path}",
                          file=sys.stderr)
    if variant == "tier1-tier2-missing":
        # Tier 2 and the bundled tier 2b (#1231: since rc16 both read a
        # set spread over discs, so tier 3 runs only with neither).
        for arch_dir in bin_root.iterdir():
            if not arch_dir.is_dir():
                continue
            for name in ("rustic-static", "rustic-static.exe",
                         "restic", "restic.exe"):
                bin_path = arch_dir / name
                if bin_path.exists():
                    bin_path.unlink()
                    removed.append(bin_path.relative_to(stage).as_posix())
                    print(f"[variant {variant}] removed {bin_path}",
                          file=sys.stderr)
    return removed


def _manifest_rows(manifest: Path) -> list[tuple[str, str]]:
    """The (sha256, path) rows of a ``sha256sum`` manifest, paths as
    written (``./x``)."""
    rows = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, _, path = line.partition("  ")
        rows.append((digest, path))
    return rows


def _drop_manifest_rows(manifest: Path, gone: set[str]) -> None:
    """Remove the rows of *gone* (paths as the manifest writes them,
    ``./x``) from the ``sha256sum`` manifest *manifest*."""
    if not gone or not manifest.is_file():
        return
    kept = [
        line for line in manifest.read_text(encoding="utf-8").splitlines()
        if line.partition("  ")[2] not in gone
    ]
    manifest.write_text("".join(f"{line}\n" for line in kept),
                        encoding="utf-8")


def _manifest_problems(folder: Path) -> list[str]:
    """What ``sha256sum -c MANIFEST.sha256``, run in *folder*, would
    report: each listed file that is missing or whose hash differs.
    A folder with no MANIFEST.sha256 is a problem too."""
    import hashlib

    manifest = folder / "MANIFEST.sha256"
    if not manifest.is_file():
        return [f"{manifest} is missing"]
    problems = []
    for digest, path in _manifest_rows(manifest):
        target = folder / path
        if not target.is_file():
            problems.append(f"{path}: FAILED open or read")
            continue
        h = hashlib.sha256()
        with open(target, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != digest:
            problems.append(f"{path}: FAILED")
    return problems


def _apply_data_disc_variant_mutations(staging_path: Path) -> None:
    """Issue #218 — mutate a single data-disc staging dir before ISO mastering.

    For the no-catalog variant, strip catalog.db from every data disc
    so the restore binary has no pack-hash → disc-label mapping and
    must drive the operator through brute-force hash-only swap prompts.
    """
    variant = os.environ.get("LCSAS_VARIANT", "")
    if variant != "no-catalog":
        return
    catalog = staging_path / "catalog.db"
    if catalog.exists():
        catalog.unlink()
        print(f"[variant {variant}] removed {catalog}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Step 6 — vault the ISOs
# ---------------------------------------------------------------------------


def _vault_isos(iso_files: list[Path], meta_iso: Path) -> dict[str, Path]:
    cdemu_gid = _cdemu_gid()

    _scratch_backed_dir(VAULT, "vault")
    # Directory is root:cdemu_user 0710 — cdemu_user can traverse to read
    # the ISOs, lcsas-blind cannot enter or list. Files are root:cdemu_user
    # 0640 as defense in depth.
    os.chmod(VAULT, 0o710)
    os.chown(VAULT, 0, cdemu_gid)

    mapping: dict[str, Path] = {}
    for src in [meta_iso, *iso_files]:
        label = src.stem
        dst = VAULT / src.name
        shutil.copy2(src, dst)
        os.chmod(dst, 0o640)
        os.chown(dst, 0, cdemu_gid)
        mapping[label] = dst

    manifest_path = VAULT / "manifest.json"
    manifest_path.write_text(
        json.dumps({k: str(v) for k, v in mapping.items()}, indent=2)
    )
    os.chmod(manifest_path, 0o640)
    os.chown(manifest_path, 0, cdemu_gid)
    return mapping


# ---------------------------------------------------------------------------
# Step 7 — expected alpha volumes
# ---------------------------------------------------------------------------


def _write_expected_alpha_volumes(
    pack_ids: list[str] | None = None,
) -> list[str]:
    """The discs a correct restore needs (expected_alpha_volumes.txt).

    *pack_ids*: the packs the restored snapshot needs (#1223: the newest
    of two; a disc holding only the first one's packs is not needed).
    None: every pack of alpha's.  An empty list would make verify.sh
    refuse to score every run."""
    labels = _alpha_volume_labels(pack_ids)
    (FIXTURE / "expected_alpha_volumes.txt").write_text(
        "\n".join(labels) + "\n"
    )
    return labels


def _alpha_volume_labels(pack_ids: list[str] | None = None) -> list[str]:
    """The labels of the discs holding alpha's packs (*pack_ids* only,
    when given), by NAME: alpha's id is a UUID (#617).  A pack of
    *pack_ids* on no disc, or no disc at all, means the fixture is
    broken."""
    conn = sqlite3.connect(str(DB_PATH))
    try:
        rows = conn.execute(
            """
            SELECT v.label, p.sha256
            FROM packs p
            JOIN repositories r ON p.repo_id = r.repo_id
            JOIN volume_packs vp ON p.pack_id = vp.pack_id
            JOIN volumes v ON vp.volume_id = v.volume_id
            WHERE r.name = 'alpha' AND p.is_pruned = 0
            ORDER BY v.label
            """
        ).fetchall()
    finally:
        conn.close()
    if pack_ids is not None:
        wanted = set(pack_ids)
        on_discs = {sha for _label, sha in rows}
        missing = sorted(wanted - on_discs)
        if missing:
            raise SystemExit(
                f"setup.py: {len(missing)} pack(s) of alpha's newest "
                f"snapshot are on no disc (first: {missing[0][:12]}): the "
                "fixture is broken"
            )
        rows = [(label, sha) for label, sha in rows if sha in wanted]
    labels = sorted({label for label, _sha in rows})
    if not labels:
        raise SystemExit("no volume holds an alpha pack: the fixture is broken")
    return labels


# ---------------------------------------------------------------------------
# Step 8 — disc-loader install
# ---------------------------------------------------------------------------


def _install_disc_loader() -> None:
    CDEMU_WRAPPER_INSTALL.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(CDEMU_WRAPPER_SRC, CDEMU_WRAPPER_INSTALL)
    os.chmod(CDEMU_WRAPPER_INSTALL, 0o755)
    os.chown(CDEMU_WRAPPER_INSTALL, 0, 0)

    ROBOT_LIBEXEC.parent.mkdir(parents=True, exist_ok=True)
    # The robot backend runs from the setuid disc-loader with a scrubbed
    # environment, so the cdemu user is written into it at install time.
    ROBOT_LIBEXEC.write_text(
        (HERE / "cdr-robotctl").read_text().replace(
            "@CDEMU_USER@", _operator(),
        )
    )
    os.chmod(ROBOT_LIBEXEC, 0o700)
    os.chown(ROBOT_LIBEXEC, 0, 0)
    os.chmod(ROBOT_LIBEXEC.parent, 0o700)
    os.chown(ROBOT_LIBEXEC.parent, 0, 0)
    os.chmod(ROBOT_LIBEXEC.parent.parent, 0o700)
    os.chown(ROBOT_LIBEXEC.parent.parent, 0, 0)

    src_c = HERE / "disc-loader.c"
    sh(["cc", "-O2", "-Wall", str(src_c), "-o", str(DISC_LOADER_BIN)])
    os.chown(DISC_LOADER_BIN, 0, 0)
    # setuid + execute-only (no read). Prevents `strings /usr/local/bin/disc-loader`
    # from revealing the embedded path to the real backend.
    os.chmod(DISC_LOADER_BIN, 0o4711)
    subprocess.run(
        ["strip", "--strip-all", str(DISC_LOADER_BIN)],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    # restore-shell: facade over tmux so the blind agent doesn't have
    # to hand-roll capture-pane retry loops.  World-readable + exec —
    # no secrets, just a wrapper.
    shutil.copy2(HERE / "restore-shell", RESTORE_SHELL_BIN)
    os.chown(RESTORE_SHELL_BIN, 0, 0)
    os.chmod(RESTORE_SHELL_BIN, 0o755)


# ---------------------------------------------------------------------------
# Step 9 — cdemu
# ---------------------------------------------------------------------------


def _start_cdemu() -> None:
    cdemu_user = _operator()
    cdemu_uid = pwd.getpwnam(cdemu_user).pw_uid
    env = {
        "XDG_RUNTIME_DIR": f"/run/user/{cdemu_uid}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{cdemu_uid}/bus",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": pwd.getpwnam(cdemu_user).pw_dir,
    }
    base = ["sudo", "-u", cdemu_user, "env"] + [f"{k}={v}" for k, v in env.items()]
    sh(base + ["bash", str(CDEMU_WRAPPER_SRC), "start"], stdout=subprocess.DEVNULL)
    subprocess.run(
        base + ["bash", str(CDEMU_WRAPPER_SRC), "unload"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# ---------------------------------------------------------------------------
# Step 10–11 — agent user + home
# ---------------------------------------------------------------------------


def _stage_split_key_cards(
    repo: str,
    *,
    threshold: int,
    count: int,
    out_dir: Path | None = None,
    secret: bytes | None = None,
) -> list[Path]:
    """KEY-04: stage the production printable ``-card.txt`` artifacts.

    Splits the repo password K-of-N and renders each share through the same
    ``_share_card_text`` used by ``lcsas password split`` — header, usage text,
    rotation metadata, and the mnemonic — then writes the first *threshold*
    cards (mode 0600) into *out_dir* (defaults to the agent home) as
    ``<repo>-share-<i>-card.txt``.  Bare mnemonic files are deliberately NOT
    staged: the docs-driven gate must exercise card-file parsing, not a
    pre-stripped mnemonic.

    *secret* overrides the password source (used by unit tests so they need
    no fixture secrets dir); production passes ``None`` and the repo's
    fixture ``<repo>.pw`` is read.

    Returns the staged card paths so the caller can chown them.
    """
    from datetime import date

    sys.path.insert(0, str(REPO_ROOT / "src"))
    from lcsas.cli.main import _share_card_text
    from lcsas.keyshare import (
        encode_master_secret,
        share_identifier,
        split_secret,
    )

    if out_dir is None:
        out_dir = AGENT_HOME
    if secret is None:
        secret = (SECRETS / f"{repo}.pw").read_bytes().rstrip(b"\n")

    mnemonics = split_secret(encode_master_secret(secret), threshold, count)
    split_date = date.today().isoformat()
    split_id = share_identifier(mnemonics[0])

    staged: list[Path] = []
    # Only the holder's quorum of cards is staged (a 2-of-5 split: the heir
    # holds 2 of the 5 printed cards).
    for i, mnemonic in enumerate(mnemonics[:threshold], start=1):
        card = _share_card_text(
            repo, i, threshold, count, mnemonic, split_date, split_id
        )
        card_dst = out_dir / f"{repo}-share-{i}-card.txt"
        card_dst.write_text(card)
        os.chmod(card_dst, 0o600)
        staged.append(card_dst)
    return staged


def _create_agent_user(labels: list[str]) -> None:
    try:
        pwd.getpwnam(AGENT_USER)
    except KeyError:
        sh(["useradd", "-m", "-s", "/bin/bash", AGENT_USER])

    _bind_agent_home()
    _empty_dir(AGENT_HOME)

    (AGENT_HOME / "restored").mkdir()

    # Key-escrow Phase 3 (K3.2): the split-key-2of5 variant stages the
    # alpha password as 5 SLIP-0039 share cards instead of a plaintext
    # ~/tenant-alpha.pw.  The agent must reconstruct any 2 of 5 with
    # /mnt/combine_shares.py before it can answer the Password: prompt.
    # All OTHER variants (including the single-key K3.1 alias of default)
    # stage tenant-alpha.pw exactly as before.
    #
    # KEY-04: the split-key-docs variant is the docs-driven acceptance gate.
    # It stages the PRODUCTION printable -card.txt artifacts (header + usage
    # text + mnemonic) — what a holder actually receives — NOT bare mnemonic
    # files.  Only 2 of the 5 cards are staged (a 2-of-5 split), so card-file
    # parsing and the on-disc PASSWORD_INFO.txt STEP 1/STEP 2 instructions
    # (START_HERE.txt points at them since #1001) are
    # load-bearing.
    secret_files: list[Path] = []
    variant = os.environ.get("LCSAS_VARIANT", "")
    if variant == "split-key-2of5":
        sys.path.insert(0, str(REPO_ROOT / "src"))
        alpha_pw = (SECRETS / "alpha.pw").read_bytes().rstrip(b"\n")
        from lcsas.keyshare import split_secret
        from lcsas.keyshare.codec import encode_master_secret

        shares = split_secret(encode_master_secret(alpha_pw), 2, 5)
        for i, mnemonic in enumerate(shares, start=1):
            share_dst = AGENT_HOME / f"alpha-share-{i}.txt"
            share_dst.write_text(mnemonic + "\n")
            os.chmod(share_dst, 0o600)
            secret_files.append(share_dst)
    elif variant in SPLIT_VARIANTS:
        # Alpha's quorum of the cards whose split the catalog records
        # (_record_splits): 2 of 5 for split-key-docs, 2 of 3 for
        # mixed-split.
        cards = sorted(SPLIT_CARDS.glob("alpha-share-*-card.txt"))
        if len(cards) < 2:
            raise SystemExit(
                f"setup.py: no printed alpha cards in {SPLIT_CARDS}"
            )
        for card in cards:
            card_dst = AGENT_HOME / card.name
            shutil.copy2(card, card_dst)
            os.chmod(card_dst, 0o600)
            secret_files.append(card_dst)
    else:
        # two-copies (#1297) restores both sets: both passwords.
        names = ("alpha", "bravo") if variant == TWO_COPIES else ("alpha",)
        for name in names:
            pw_dst = AGENT_HOME / f"tenant-{name}.pw"
            shutil.copy2(SECRETS / f"{name}.pw", pw_dst)
            os.chmod(pw_dst, 0o600)
            secret_files.append(pw_dst)

    labels_file = AGENT_HOME / "disc-labels.txt"
    lines = ["LCSAS_META", *sorted(lbl for lbl in labels if lbl != "LCSAS_META")]
    labels_file.write_text("\n".join(lines) + "\n")

    uid = pwd.getpwnam(AGENT_USER).pw_uid
    gid = pwd.getpwnam(AGENT_USER).pw_gid
    for p in (AGENT_HOME, *secret_files, labels_file, AGENT_HOME / "restored"):
        os.chown(p, uid, gid)

    # Propagate claude credentials so the headless sub-agent can authenticate.
    # The agent runs with CLAUDE_CONFIG_DIR=AGENT_CLAUDE_CFG (see run.sh) — a
    # dedicated dir ON /scratch, NOT under the agent HOME on "/".  claude 2.x
    # rewrites a ~26 KB config plus session files at startup; the small, often
    # >95%-full root partition can ENOSPC mid-write, truncating .claude.json to
    # 0 bytes so claude dies reading it back ("config file ... corrupted:
    # Unexpected EOF").  /scratch has tens of GB free (machine policy: scratch
    # state belongs on /scratch).  {} is a valid seed; tokens go in the same
    # dir.  run.sh re-seeds this each run; we also seed it here so a bare
    # setup (without run.sh) leaves a usable config.
    cfg_dir = AGENT_CLAUDE_CFG
    cfg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg_dir, 0o700)
    os.chown(cfg_dir, uid, gid)
    dst_top = cfg_dir / ".claude.json"
    dst_top.write_text("{}")
    os.chmod(dst_top, 0o600)
    os.chown(dst_top, uid, gid)
    src_creds = Path(pwd.getpwnam(_operator()).pw_dir) / ".claude" / ".credentials.json"
    if src_creds.is_file():
        dst_creds = cfg_dir / ".credentials.json"
        shutil.copy2(src_creds, dst_creds)
        os.chmod(dst_creds, 0o600)
        os.chown(dst_creds, uid, gid)


# The exact commands the agent may run as root (#1055).  Ubuntu 26.04's
# sudo is sudo-rs, which rejects a wildcard inside a command's arguments
# (`mount -o * /dev/sr0 *`), so setup stopped at `visudo -c`.  Exact
# command lines parse under both sudo-rs and classic sudo and allow no
# more than they name.  They cover every form the prompts, restore-shell's
# swap-loop and the on-disc docs give (mount /dev/sr0 at /mnt or /media,
# `-o ro` as RESTORE.txt and BOOT.txt write it) and the lazy unmount
# agents use; tests/unit/test_blind_sudoers.py checks both.
# disc-loader takes any arguments: no argument list at all means that to
# both sudos, and it is no wildcard.
AGENT_SUDO_COMMANDS: tuple[str, ...] = (
    "/usr/bin/mount /dev/sr0 /mnt",
    "/usr/bin/mount /dev/sr0 /media",
    "/usr/bin/mount -o ro /dev/sr0 /mnt",
    "/usr/bin/mount -o ro /dev/sr0 /media",
    "/usr/bin/umount /mnt",
    "/usr/bin/umount /media",
    "/usr/bin/umount /dev/sr0",
    "/usr/bin/umount -l /mnt",
    "/usr/bin/umount -l /media",
    str(DISC_LOADER_BIN),
)


def _sudoers_rule() -> str:
    """The text of SUDOERS_FILE: AGENT_USER may run AGENT_SUDO_COMMANDS."""
    return (f"{AGENT_USER} ALL=(root) NOPASSWD: "
            + ", ".join(AGENT_SUDO_COMMANDS) + "\n")


def _install_sudoers() -> None:
    body = _sudoers_rule()
    tmp = SUDOERS_FILE.with_suffix(".tmp")
    tmp.write_text(body)
    os.chmod(tmp, 0o440)
    os.chown(tmp, 0, 0)
    subprocess.run(["visudo", "-c", "-f", str(tmp)], check=True)
    tmp.rename(SUDOERS_FILE)


# ---------------------------------------------------------------------------
# Step 12 — sysctl
# ---------------------------------------------------------------------------


def _harden_sysctl() -> None:
    SYSCTL_FILE.write_text("kernel.dmesg_restrict=1\n")
    os.chmod(SYSCTL_FILE, 0o644)
    sh(["sysctl", "-w", "kernel.dmesg_restrict=1"])


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _lock_fixture_dir() -> None:
    # The fixture directory holds the source files, mirror, staging, ISO
    # output, and manifests — every one of which would let a curious
    # agent shortcut the entire test. Lock it down so only verify.sh
    # (running as root via sudo) can still read it. Also lock the
    # parent /scratch/lcsas-data tree so leftover smoke/test data
    # from prior runs doesn't leak the production restore.sh.
    cdemu_user = _operator()
    cdemu_uid = pwd.getpwnam(cdemu_user).pw_uid
    cdemu_gid = pwd.getpwnam(cdemu_user).pw_gid
    os.chown(FIXTURE, 0, cdemu_gid)
    os.chmod(FIXTURE, 0o710)

    parent = Path("/scratch/lcsas-data")
    if parent.is_dir():
        os.chown(parent, cdemu_uid, cdemu_gid)
        os.chmod(parent, 0o750)

    # Leftover paths from prior dev work on this host that would leak
    # the illusion. Directory *names* like "cdemu-test" reveal the
    # emulation even if their contents are locked, so rename to
    # innocuous names rather than just chmod.
    renames = {
        "/mnt/cdemu-test": "/mnt/.optical-test",
        "/scratch/cdemu-test": "/scratch/.optical-test",
    }
    for src_str, dst_str in renames.items():
        src, dst = Path(src_str), Path(dst_str)
        if src.exists():
            subprocess.run(
                ["umount", str(src)],
                check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            with contextlib.suppress(Exception):
                src.rename(dst)
            target = dst if dst.exists() else src
            os.chown(target, 0, 0)
            os.chmod(target, 0o700)

    # Old dev work on this host left a staging mount (ours) behind.
    subprocess.run(
        ["umount", "/mnt/staging"],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    # Shut only the agent user out of the leftover directories, with an
    # ACL entry, and leave their owner and mode alone.  Other projects
    # on this host build into /scratch/cargo-target, and the old chown
    # root:root + chmod 0700 locked them out for the whole run (teardown
    # put the mode back but never the owner).  teardown.sh drops the
    # entry again.
    for leak in LEAK_DIRS:
        if not leak.is_dir():
            continue
        acl = subprocess.run(
            ["setfacl", "-m", f"u:{AGENT_USER}:---", str(leak)],
            check=False, capture_output=True, text=True,
        )
        if acl.returncode != 0:
            print(f"  WARNING: could not hide {leak} from {AGENT_USER}: "
                  f"{acl.stderr.strip()}", file=sys.stderr)

    # Hide the vhba udev rule — it contains "cdemu" and "vhba" which
    # instantly reveal the illusion. Rename so it's not discoverable
    # by a curious `ls /etc/udev/rules.d/` or `grep -r cdemu /etc/`.
    vhba_rule = Path("/etc/udev/rules.d/60-vhba.rules")
    vhba_hidden = Path("/etc/udev/rules.d/.60-vhba.rules.bak")
    if vhba_rule.is_file():
        vhba_rule.rename(vhba_hidden)


def _generate_sources() -> None:
    """Step 2: each tenant's synthetic files; the other tenants' SHA-256
    manifests (verify.sh's leak check).  Alpha's tree gets the entries of
    _add_rich_entries too; its manifest is written at its second backup,
    the one the agent restores (_second_alpha_backup)."""
    tenants = _tenants()
    print(f"  tenants: {', '.join(tenants)}")
    for tenant in tenants:
        if tenant == "alpha":
            count, size = ALPHA_FILES, ALPHA_FILE_BYTES
        else:
            count, size = SECONDARY_FILES, _secondary_file_bytes(len(tenants))
        manifest = _generate_repo(tenant, count, size)
        if tenant == "alpha":
            _add_rich_entries(SOURCES / tenant)
        else:
            _write_manifest(FIXTURE / f"{tenant}_manifest.sha256", manifest)
        print(f"  {tenant}: {len(manifest)} files of {size:,} bytes")
    # verify.sh hard-requires a non-empty bravo_manifest.sha256 (line 25
    # of verify.sh: `sudo test -s`).  When the variant skips bravo,
    # write a single comment so the file is non-empty and the leak-check
    # trivially passes (no hashes → no possible intersection).
    bravo_manifest_path = FIXTURE / "bravo_manifest.sha256"
    if not bravo_manifest_path.exists():
        bravo_manifest_path.write_text(
            "# no bravo tenant in this variant (LCSAS_TENANT_COUNT=1)\n"
        )
        print("  bravo: 0 files (placeholder for verify.sh)")


def _lock_sources() -> None:
    """Lock the source trees from the blind agent: root:root, folders
    0700, files 0600.  A link is chowned itself, never followed, and
    keeps its mode (a link has none of its own on Linux)."""
    for path in SOURCES.rglob("*"):
        if path.is_symlink():
            os.chown(path, 0, 0, follow_symlinks=False)
            continue
        os.chown(path, 0, 0)
        os.chmod(path, 0o600 if path.is_file() else 0o700)
    os.chown(SOURCES, 0, 0)
    os.chmod(SOURCES, 0o700)


def _burn_two_copies_fixture() -> tuple[list[Path], Path, list[str]]:
    """two-copies (#1297): two collections over the same two sets, at
    two locations.  Returns (the second location's data ISOs, the only
    ones the agent gets; meta ISO; the disc labels its restores need).

      4a. every pack on discs at the first location (collection home);
      4b. every pack on discs at the second (collection offsite);
      5.  the meta disc, and the manifests of both sets' trees: the
          backups the agent restores;
      4c. alpha's second backup, larger than the default fixture's;
      4d. its packs on discs at the first location;
      4e. the second location's stage of them, with its min_fill_pct:
          it makes discs and holds back the last, under-filled volume,
          whose packs only the first location's discs hold.
    The second location's newest discs must then name only the backups
    they hold whole (#1292): alpha's first, and bravo's; setup stops
    otherwise (_listed_backups_problem).  The agent restores both, from
    the second location's discs alone.
    """
    offsite = _fixture_config().collections["offsite"]

    banner("4a. LCSAS burn — every pack, at the first location")
    conn = _init_burn_db()
    home = _run_burn_pipeline(conn)
    print(f"  burned {len(home)} data ISOs at {HOME_LOCATION}")

    banner("4b. LCSAS stage — every pack, at the second location")
    away, _held = _stage_at_location(conn, offsite.location, min_fill_pct=0.0)
    if not away:
        raise SystemExit("setup.py: the second location's first stage made "
                         "no disc: the fixture is broken.")

    banner("5. build production meta disc, and the trees to restore")
    meta_iso = _build_meta_iso()
    print(f"  meta ISO: {meta_iso}")
    restored = {name: _snapshot_pack_ids(name) for name in _tenants()}
    tree_manifest.write(SOURCES / "alpha", FIXTURE / "alpha_manifest.json")
    tree_manifest.write(SOURCES / "bravo", FIXTURE / "bravo_manifest.json")

    banner("4c. alpha's second backup")
    snapshots = MIRROR / "alpha" / "snapshots"
    first_ids = {p.name for p in snapshots.iterdir()}
    _second_alpha_backup(conn, write_manifest=False)
    newest_ids = {p.name for p in snapshots.iterdir()} - first_ids
    alpha_id = _repo_id(conn, "alpha")

    banner("4d. LCSAS burn — alpha's second backup, at the first location")
    home2 = _run_burn_pipeline(conn)
    print(f"  burned {len(home2)} data ISOs at {HOME_LOCATION}")

    banner("4e. LCSAS stage — alpha's second backup, at the second "
           f"location (min_fill_pct {offsite.min_fill_pct:g})")
    tail, held_back = _stage_at_location(
        conn, offsite.location, min_fill_pct=offsite.min_fill_pct)
    every_iso = [*home, *away, *home2, *tail]
    _check_burned_fixture(conn, every_iso)
    conn.close()
    at_offsite = _pack_labels_at(offsite.location)
    problem = _two_copies_problem(
        [p.stem for p in tail], held_back, _snapshot_pack_ids("alpha"),
        restored, at_offsite)
    if problem is not None:
        raise SystemExit(
            f"setup.py: the two-copies layout does not test what it is "
            f"for: {problem}.  The setup stops here, before any agent runs.")
    for iso in tail:
        problem = _listed_backups_problem(
            iso.stem, _disc_snapshot_names(iso, alpha_id), first_ids,
            newest_ids)
        if problem is not None:
            raise SystemExit(
                f"setup.py: {problem}.  An heir with only these discs would "
                "be asked for discs kept elsewhere.  The setup stops here, "
                "before any agent runs.")
    agent_isos = sorted([*away, *tail], key=lambda p: p.stem)
    _check_newest_disc_discloses_staleness(agent_isos)
    print(f"  total: {len(every_iso)} data ISOs; the agent gets the "
          f"{len(agent_isos)} at {offsite.location}")

    banner("7. compute the discs the restores need")
    needed = sorted({label for packs in restored.values() for p in packs
                     for label in at_offsite[p]})
    (FIXTURE / "expected_alpha_volumes.txt").write_text(
        "\n".join(needed) + "\n")
    print(f"  both restores need {len(needed)} of the {len(agent_isos)} "
          f"discs at {offsite.location}")
    # Tier 1 (the META disc has it) asks only for the discs the restored
    # backups need.
    _check_thrash_layout(needed, agent_isos, every_set=True)
    return agent_isos, meta_iso, needed


def _burn_fixture() -> tuple[list[Path], Path, list[str]]:
    """Steps 4-7: the data discs, the meta disc, and the checks that stop
    the setup before any agent runs when the fixture is broken (#829) or
    its layout makes the thrash check meaningless (#836).

    The order (#1223):
      4a. the other tenants' discs, so they are the lowest labels: a
          sweep in label order inserts them before any of alpha's, and
          goes over the thrash allowance;
      4b. alpha's first backup;
      5.  the meta disc, built now, as an owner builds one at a release
          and keeps it while later discs are burned: its latest backup
          of alpha is the first, so a restore that does not read the
          newest data disc restores the older tree and fails check 1;
      4c. alpha's second backup (two files changed, one deleted, one
          added);
      4d. alpha's second backup's discs, the newest.
    The agent must restore the second backup, the newest on the discs.
    Returns (data ISOs, meta ISO, the disc labels it needs).

    two-copies builds its own layout: :func:`_burn_two_copies_fixture`.
    """
    if os.environ.get("LCSAS_VARIANT", "") == TWO_COPIES:
        return _burn_two_copies_fixture()
    banner("4a. LCSAS burn — the other tenants' discs")
    conn = _init_burn_db()
    _record_splits(conn)
    iso_files = _run_burn_pipeline(conn, exclude="alpha")
    print(f"  burned {len(iso_files)} data ISOs (other tenants)")

    banner("4b. LCSAS burn — alpha's first backup")
    first = _run_burn_pipeline(conn, repo="alpha")
    print(f"  burned {len(first)} data ISOs (alpha, first backup)")
    iso_files += first

    banner("5. build production meta disc (no catalog), older than the newest disc")
    meta_iso = _build_meta_iso()
    print(f"  meta ISO: {meta_iso}")

    banner("4c. alpha's second backup")
    _second_alpha_backup(conn)

    banner("4d. LCSAS burn — alpha's second backup")
    second = _run_burn_pipeline(conn, repo="alpha")
    print(f"  burned {len(second)} data ISOs (alpha, second backup)")
    if not second:
        raise SystemExit(
            "setup.py: alpha's second backup made no disc: the fixture is "
            "broken."
        )
    iso_files += second
    _check_burned_fixture(conn, iso_files)
    conn.close()
    _check_newest_disc_discloses_staleness(iso_files)
    print(f"  total: {len(iso_files)} data ISOs, as planned")

    banner("7. compute expected alpha volumes")
    alpha_labels = _write_expected_alpha_volumes(_snapshot_pack_ids("alpha"))
    every_alpha = _alpha_volume_labels()
    print(f"  alpha's newest backup needs {len(alpha_labels)} discs; "
          f"its packs are on {len(every_alpha)}")
    _check_thrash_layout(alpha_labels, iso_files, every_alpha)
    return iso_files, meta_iso, alpha_labels


def main() -> int:
    require_root()
    require_binaries()

    banner("1. clean fixture root")
    _scratch_backed_dir(FIXTURE, "fixture")
    for d in (SOURCES, MIRROR, STAGING, SECRETS, ISO_OUT, META_STAGE):
        d.mkdir(parents=True, exist_ok=True)

    banner("2. generate synthetic source data")
    _generate_sources()

    banner("3. init rustic repos + backup")
    for tenant in _tenants():
        _init_rustic_repo(tenant)

    # Lock the source tree from the blind agent.  A physical user
    # recovering from disaster has no copy of the pre-disaster
    # plaintext lying around; if we leave SOURCES world-readable the
    # agent can short-circuit the restore by `find`-ing and `cp`-ing
    # the originals.  After backup these bytes are no longer needed
    # by anything in the test, so chmod 0700 + chown root:root.
    banner("3b. lock source tree (root-only)")
    _lock_sources()
    print(f"  {SOURCES} now root:root 0700 (agent cannot read)")

    iso_files, meta_iso, alpha_labels = _burn_fixture()

    banner("6. vault ISOs")
    mapping = _vault_isos(iso_files, meta_iso)
    print(f"  vaulted {len(mapping)} ISOs in {VAULT}")

    banner("8. install disc-loader + cdr-robotctl")
    _install_disc_loader()

    banner("9. start cdemu, empty drive")
    _start_cdemu()

    banner("10-11. create agent user + home")
    all_labels = sorted(mapping.keys())
    _create_agent_user(all_labels)
    _install_sudoers()

    banner("12. harden dmesg")
    _harden_sysctl()

    banner("13. lock fixture directory")
    _lock_fixture_dir()

    print()
    print(f"fixture ready at {FIXTURE}")
    print(f"  data ISOs:   {len(iso_files)}")
    print(f"  alpha discs: {len(alpha_labels)}")
    print(f"  agent home:  {AGENT_HOME}")
    print("  run with:    ./tests/e2e/cdemu_blind_restore/run.sh")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
