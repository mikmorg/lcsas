"""Meta disc builder — assembles the tree for a self-contained meta disc.

A meta disc contains everything needed to restore data from LCSAS
archive discs, minus only the password:

* Portable copies of ``rustic``, ``xorriso``, and ``python3``
  with all required shared libraries.
* The full LCSAS source code.
* The one restore driver, ``restore.sh`` (``recovery/scripts/restore.sh``
  from the source tree), at the disc root.
* ``START_HERE.txt``, which points at the on-disc manuals
  (``recovery/docs/RESTORE.txt``, ``RESTORE_WINDOWS.txt``).
* The developer files, ``README.md``, ``pyproject.toml`` and the project
  documentation (``docs/``), under ``source/`` (#1008).
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import logging
import os
import posixpath
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # sqlite3 is imported lazily where it is actually used
    import sqlite3
    from collections.abc import Callable, Collection, Iterator

    from lcsas.config.table_join import TableJoin
    from lcsas.db.repos import RetiredSet
    from lcsas.staging.repo_marker import RepoMarker

from lcsas.config.settings import LCSASConfig
from lcsas.meta.bundler import ToolBundler
from lcsas.meta.required_contents import (
    APPROVED_TARGETS,
    musl_loader_name,
    required_meta_paths,
)
from lcsas.meta.upstream import (
    DVDISASTER_SOURCE_SUBDIR,
    PYTHON_TRIPLE_OVERRIDE,
    UpstreamError,
    UpstreamPin,
    default_cache_root,
    dvdisaster_source_pin,
    pin_for,
    read_upstream_pins,
    read_verified_archive,
    stale_cache_copies,
    write_payload,
)
from lcsas.meta.upstream import payload as upstream_payload
from lcsas.utils.fs import PYTHON_BYTECODE, is_dir_bounded
from lcsas.utils.hashing import sha256_file
from lcsas.utils.pack_layout import is_rustic_file, rustic_files, skip_not_rustic

_logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────


class MetaBuildError(Exception):
    """A meta disc could not be built completely / safely."""


_REQUIRED_TOOLS = ("rustic", "xorriso")
_OPTIONAL_TOOLS = ("dvdisaster",)

# Directories / files to copy from the LCSAS source tree.
_SOURCE_ITEMS = ("src",)
_DOC_ITEMS = ("docs", "README.md", "pyproject.toml")
#: Where the developer files (_DOC_ITEMS) go on the META disc (#1008):
#: under source/, so the top level holds what an heir uses.
SOURCE_DIR = "source"
#: The widest line of the owner's text on the META disc's START_HERE.txt
#: (#1010 pre-tag): as on a data disc's (START_HERE_WIDTH), where the
#: owner's own line breaks are kept too.
_START_HERE_TEXT_WIDTH = 78

# FMT-02: the pinned dvdisaster RS03 source tarball is bundled on every
# meta disc so a future engineer can re-implement RS03 repair from the
# exact source docs/DVDISASTER_RS03_FORMAT.md transcribes.  The filename
# is the single source of truth in recovery/UPSTREAM.sha256
# (category ``dvdisaster/src/``); we read it from there rather than
# hard-coding the version twice.
def _dvdisaster_source_pin(recovery_dir: Path) -> UpstreamPin | None:
    """The pin of the dvdisaster source tarball in *recovery_dir*."""
    return dvdisaster_source_pin(
        read_upstream_pins(recovery_dir / "UPSTREAM.sha256"))


def pinned_dvdisaster_source_name(recovery_dir: Path) -> str | None:
    """Return the dvdisaster source tarball filename pinned in UPSTREAM.sha256.

    The basename of the first ``dvdisaster/src/<filename>`` pin, or
    ``None`` when there is none.
    """
    pin = _dvdisaster_source_pin(recovery_dir)
    return pin.filename if pin is not None else None


@contextlib.contextmanager
def read_catalog(src: Path) -> Iterator[sqlite3.Connection]:
    """A read-only connection to the master catalog that sees every
    committed row (#861).

    ``mode=ro`` reads the write-ahead log, so rows that were committed but
    not yet checkpointed into the main file are seen.  ``immutable=1``
    ignores the log: on a live catalog it read stale rows, or no tables
    at all on a new one.  ``mode=ro`` cannot open a WAL-mode catalog in a
    folder this process may not write when the ``-shm`` file is missing
    (SQLite cannot create it).  The catalog and its log are then copied
    to a temporary folder and read there, so the log is still applied.
    """
    import sqlite3
    import tempfile

    from lcsas.db.disc_catalog import sqlite_file_uri

    # Quoted: a '#' or '?' in the path opened another, empty file (#1093).
    conn = sqlite3.connect(sqlite_file_uri(src, "mode=ro"), uri=True)
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.OperationalError:
        conn.close()
        with tempfile.TemporaryDirectory(prefix="lcsas-catalog-") as tmp:
            copy = Path(tmp) / "catalog.db"
            shutil.copyfile(src, copy)
            wal = src.with_name(src.name + "-wal")
            if wal.is_file():
                shutil.copyfile(wal, copy.with_name(copy.name + "-wal"))
            conn = sqlite3.connect(copy)
            try:
                yield conn
            finally:
                conn.close()
        return
    try:
        yield conn
    finally:
        conn.close()


def _write_and_sync(path: Path, content: str) -> None:
    """Write *content* to *path* and fsync to disk."""
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())


def _get_tool_version(tool_path: Path) -> str:
    """Run *tool_path* with common version flags and return the version string.

    Tries ``--version``, then ``version`` (rustic uses bare ``version``).
    Returns ``"unknown"`` if all attempts fail.
    """
    import subprocess

    for args in ([str(tool_path), "--version"], [str(tool_path), "version"]):
        try:
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=10,
                env={
                    **os.environ,
                    "LD_LIBRARY_PATH": str(tool_path.parent.parent / "lib")
                    + ":" + os.environ.get("LD_LIBRARY_PATH", ""),
                },
            )
            if result.returncode == 0 and result.stdout.strip():
                # Return first non-empty line
                for line in result.stdout.strip().splitlines():
                    if line.strip():
                        return line.strip()
        except (subprocess.TimeoutExpired, OSError):
            continue
    return "unknown"


def render_meta_volume_info_txt(built_at: datetime) -> str:
    """The text of the meta disc's VOLUME_INFO.txt (#491, UX 010).

    The plain-text twin of the meta disc's ``volume_info.json``, for an
    heir who cannot read JSON: what this disc is, when it was built, the
    LCSAS version, and that it holds the tools but no catalog.
    """
    from lcsas import __version__

    built = built_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    return (
        "ABOUT THIS DISC\n"
        "===============\n"
        "\n"
        "This is the LCSAS META disc.  It holds the recovery tools, the\n"
        "instructions and the source code needed to restore the files on\n"
        "the archive's data discs.  It holds no backup data and no\n"
        "catalog: the catalog is on every data disc.\n"
        "\n"
        f"  Built on:      {built}\n"
        f"  Made with:     LCSAS version {__version__}\n"
        "\n"
        "If you have more than one META disc, use the newest one that was\n"
        "kept with the data discs you have.\n"
        "\n"
        "To get your files back, read START_HERE.txt on this disc first.\n"
        "volume_info.json describes this disc for computer programs.\n"
    )


# The non-interactive wrapper on the meta disc, relative to its root: the
# source tree's recovery/scripts/restore_auto.sh, copied with the rest of
# recovery/.  It runs restore.sh once per backup set.
RESTORE_AUTO_SCRIPT_PATH = "recovery/scripts/restore_auto.sh"

# Files older builds wrote that #689 retired: a rebuild into an old
# output folder removes them, so the disc holds one restore driver.
_RETIRED_META_FILES = (
    "restore_legacy.sh",
    "restore-auto.sh",
    "restore_c89.sh",
    "recovery/scripts/restore_legacy.sh",
    "recovery/scripts/restore-auto.sh",
    "tools/restore_single_drive.py",
    # #1008: START_HERE.txt covers what these said.
    "README_RESTORE.md",
    "README_RESTORE.txt",
)


# ── recovery/ bundling: which files go on the disc (#562) ────────────

# The two manifests under recovery/ that MANIFEST.sha256 never lists: the
# curation rule in recovery/Makefile excludes both (a manifest cannot list
# itself), so neither counts as a file the manifest is missing.
UNLISTED_MANIFESTS = frozenset({"MANIFEST.sha256", "docs/MANIFEST.sha256"})

# Developer-process files an heir does not need (#724).  The audit-gate
# family stays in recovery/docs/, where recovery/Makefile,
# recovery/scripts/exemptions_check.py and the tests read it, so the
# builder leaves it out of the copy and out of both on-disc manifests.
# The owner's other recovery records live in docs/development/recovery/,
# which _bundle_docs skips.  Paths are relative to recovery/ and docs/.
DEV_ONLY_RECOVERY_FILES = frozenset({
    "docs/AUDIT.md",
    "docs/EXEMPTIONS.md",
    "docs/SANITIZER_SUPPRESSIONS.txt",
    "docs/STATUS_LEDGER.md",
    # #1228: agent instructions, and the audit gate's fault-injection and
    # benchmark tools.  No target an heir builds with needs them.
    "CLAUDE.md",
    "scripts/malloc_inject.c",
    "scripts/run_coverage_fault_inject.sh",
    "scripts/run_fault_inject.py",
    "scripts/scaling_bench.py",
})
DEV_ONLY_DOC_DIRS = frozenset({"development/recovery"})


def about_size(n: int) -> str:
    """*n* bytes as the heir pages round a size: one decimal in TB or
    GB, whole MB below 1 GB (#1296)."""
    for unit, size in (("TB", 10**12), ("GB", 10**9)):
        if n >= size:
            return f"{n / size:.1f} {unit}"
    if n >= 10**6:
        return f"{n // 10**6} MB"
    return "less than 1 MB"


def _skip_relpaths(
    src_root: Path, skipped: Collection[str],
) -> Callable[[str, list[str]], set[str]]:
    """``copytree`` ignore callable: skip *skipped* (paths under *src_root*)."""

    def ignore(directory: str, names: list[str]) -> set[str]:
        rel_dir = PurePosixPath(Path(directory).relative_to(src_root).as_posix())
        return {n for n in names if (rel_dir / n).as_posix() in skipped}

    return ignore


# Build debris that never belongs on a meta disc (recovery/.gitignore).
# Applied to the whole tree when git cannot say which files are tracked.
_RECOVERY_DEBRIS = (
    "build", "build-*", "dist", "__pycache__", "*.pyc", "*.pyo", "*.o", "*.a",
)

# recovery/bin/ in the source tree: one folder per target, under a short
# name.  The disc has the same programs under the rust triple only (#1228),
# where _bundle_tier1_binaries puts them.
SHORT_ARCH_BIN_DIRS = frozenset({
    "bin/x86_64", "bin/aarch64", "bin/armv7",
    "bin/aarch64-macos", "bin/x86_64-macos", "bin/x86_64-windows",
})

# Fuzzer output that recovery/fuzz/.gitignore keeps out of git, by the
# directory it sits in: in fuzz/corpus/<target>/, names that start with
# eight hex digits; in fuzz/crashes/<target>/, names that start with a
# hex digit or with "crash_".  Curated inputs there (seed_*, and a few
# named ones such as tree/real_tree.json) are tracked and do not match.
# Only the fallback copy uses this; in a git checkout git decides.
_FUZZ_OUTPUT_PATTERNS = {
    "corpus": ("[0-9a-f]" * 8 + "*",),
    "crashes": ("[0-9a-f]*", "crash_*"),
}

# Environment overrides that would make git answer for some other git
# repository than the one recovery/ sits in (a git hook, for one, sets
# GIT_DIR or GIT_INDEX_FILE for its children).
_GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


def _is_fuzz_output(rel: PurePosixPath) -> bool:
    """True when *rel* (relative to recovery/) is gitignored fuzzer output."""
    parts = rel.parts
    if len(parts) != 4 or parts[0] != "fuzz":
        return False
    patterns = _FUZZ_OUTPUT_PATTERNS.get(parts[1], ())
    return any(fnmatch.fnmatchcase(parts[3], pat) for pat in patterns)


def _fallback_recovery_ignore(
    src_root: Path,
) -> Callable[[str, list[str]], set[str]]:
    """``copytree`` ignore callable for a recovery/ tree outside git.

    Skips build debris, gitignored fuzzer output, the developer files and
    the short-name bin/ folders.  The fuzzer check
    looks at the parent directory, not just the name: tracked files such
    as ``tests/fixtures/repo/index/<sha256>`` are hex-named too.
    """
    debris = shutil.ignore_patterns(*_RECOVERY_DEBRIS)
    dev_only = _skip_relpaths(
        src_root, DEV_ONLY_RECOVERY_FILES | SHORT_ARCH_BIN_DIRS)

    def ignore(directory: str, names: list[str]) -> set[str]:
        skipped = set(debris(directory, names)) | dev_only(directory, names)
        rel_dir = PurePosixPath(Path(directory).relative_to(src_root).as_posix())
        skipped.update(n for n in names if _is_fuzz_output(rel_dir / n))
        return skipped

    return ignore


def _git_tracked_files(directory: Path) -> tuple[list[str] | None, str]:
    """List the git-tracked files under *directory*, relative to it.

    This is the oracle ``make -C recovery manifest`` builds
    MANIFEST.sha256 from (``git ls-files --cached -- .``).  Returns
    ``(paths, "")``, or ``(None, reason)`` when git cannot answer: git is
    not installed, *directory* is not in a git work tree, or git tracks
    nothing under it (a copy that merely sits inside some other git
    repository).
    """
    env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION_VARS}
    try:
        proc = subprocess.run(
            ["git", "-C", str(directory), "ls-files", "--cached", "-z", "--", "."],
            capture_output=True, timeout=120, check=False, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"git could not be run: {exc}"
    if proc.returncode != 0:
        lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        return None, lines[-1] if lines else f"git exited {proc.returncode}"
    paths = [os.fsdecode(p) for p in proc.stdout.split(b"\0") if p]
    if not paths:
        return None, "git tracks no files under it"
    return paths, ""


def _copy_tracked_tree(
    src: Path,
    dst: Path,
    *,
    skip_dirs: Collection[str],
    fallback_ignore: Callable[[str, list[str]], Collection[str]],
) -> None:
    """Copy the git-tracked files of *src* to *dst* (security-10, #1223).

    As ``_copy_recovery_tree`` does for recovery/: in a git checkout only
    the tracked files go on the disc, so a stray untracked file in the
    work tree (a note, a scratch script, a key file) stays off it.
    Tracked files under *skip_dirs* (paths relative to *src*) stay off
    too.  Outside a git checkout the whole tree is copied with
    *fallback_ignore*, with a warning.
    """
    tracked, why_not = _git_tracked_files(src)
    if tracked is None:
        _logger.warning(
            "Meta disc: git cannot say which files in %s are tracked (%s); "
            "it may not be a git checkout. Copying the whole directory, "
            "minus Python bytecode. Any other file there goes on the disc. "
            "Build the meta disc from a git checkout to bundle only "
            "tracked files.",
            src, why_not,
        )
        shutil.copytree(str(src), str(dst), ignore=fallback_ignore)
        return

    dst.mkdir(parents=True)
    gone: list[str] = []
    for rel in tracked:
        if any(rel == d or rel.startswith(d + "/") for d in skip_dirs):
            continue
        src_file = src / rel
        if not src_file.is_file():
            gone.append(rel)  # in the index, deleted from the work tree
            continue
        dst_file = dst / rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(src_file), str(dst_file))
    if gone:
        _logger.warning(
            "Meta disc: %d tracked file(s) in %s are missing from the work "
            "tree and were not bundled: %s",
            len(gone), src, ", ".join(gone),
        )


def manifest_listed_paths(manifest: Path) -> set[str]:
    """The recovery/-relative paths a MANIFEST.sha256 lists, without "./"."""
    listed: set[str] = set()
    for line in manifest.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split("  ", 1)
        if len(parts) == 2:
            rel = parts[1]
            listed.add(rel[2:] if rel.startswith("./") else rel)
    return listed


def files_outside_manifest(
    recovery_root: Path, listed: Collection[str]
) -> list[str]:
    """Files under *recovery_root* that *listed* does not name, sorted.

    *listed* holds recovery/-relative paths without "./".  These are the
    files ``lcsas meta verify --strict`` reports as EXTRA; the two
    manifests themselves never count (``UNLISTED_MANIFESTS``).
    """
    listed_set = set(listed)
    extras: list[str] = []
    for path in recovery_root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(recovery_root).as_posix()
        if rel in UNLISTED_MANIFESTS or rel in listed_set:
            continue
        extras.append(rel)
    return sorted(extras)


def recovery_manifests(recovery_root: Path) -> dict[str, str]:
    """Compute the two integrity manifests of a recovery/ tree (#894).

    Returns ``{"MANIFEST.sha256": text, "docs/MANIFEST.sha256": text}``
    (the second only when there is a docs/ folder), each built from the
    files under *recovery_root* as they stand:

    * ``MANIFEST.sha256`` lists every file except the two manifests:
      first every file outside ``bin/``, sorted by path as
      ``LC_ALL=C sort`` sorts it, which is the row set and order
      ``make -C recovery manifest`` writes for a git checkout; then the
      files under ``bin/``, sorted folder by folder, which is where and
      how the builder has always added them.
    * ``docs/MANIFEST.sha256`` lists every file under docs/ except any
      file named MANIFEST.sha256, sorted by path, relative to docs/.

    Rows are ``<sha256>  ./<path>``, one per line, as ``sha256sum``
    writes them.  For UTF-8 names, sorting by characters gives the
    byte order ``LC_ALL=C sort`` uses.
    """
    source: list[str] = []
    built: list[str] = []
    docs: list[str] = []
    for path in recovery_root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(recovery_root).as_posix()
        if rel in UNLISTED_MANIFESTS:
            continue
        if rel.startswith("bin/"):
            built.append(rel)
            continue
        source.append(rel)
        if rel.startswith("docs/") and path.name != "MANIFEST.sha256":
            docs.append(rel)

    def rows(paths: list[str], strip: str = "") -> str:
        return "".join(
            f"{sha256_file(recovery_root / rel)}  ./{rel.removeprefix(strip)}\n"
            for rel in paths
        )

    manifests = {
        "MANIFEST.sha256": rows(sorted(source))
        + rows(sorted(built, key=lambda rel: rel.split("/"))),
    }
    if (recovery_root / "docs").is_dir():
        manifests["docs/MANIFEST.sha256"] = rows(sorted(docs), "docs/")
    return manifests


# ── The disc root's manifest (#1074) ─────────────────────────────────

#: The META disc's root manifest: one ``sha256sum`` row for every file on
#: the disc outside recovery/ (restore.sh, restore.bat, python_reader.py,
#: combine_shares.py, the pages at the top, tools/, lcsas/, source/ and
#: metadata/).  recovery/ keeps its own MANIFEST.sha256, made as
#: ``make -C recovery manifest`` makes it; between them the two list
#: every file on the disc.
ROOT_MANIFEST = "MANIFEST.sha256"
#: build()'s in-progress marker, removed when the build ends, and
#: written again with the reason when ``meta build`` refuses the built
#: tree (``MetaVolumeBuilder.refuse``).  ``meta verify`` fails on a tree
#: that holds it, printing its text (#1223).
INCOMPLETE_MARKER = ".incomplete"
_INCOMPLETE_MARKER = INCOMPLETE_MARKER

#: Every name a META build writes at the top of its output folder, or
#: an older build wrote there (#1113).  build() removes each one before
#: it writes anything, so a rebuild into an old output folder keeps no
#: file the new build would not write: not the old tools/lib/pythonX.Y
#: and keyshare (ToolBundler skips what is there), nor PASSWORD_INFO.txt
#: and CONFIG_SUMMARY.txt from a build that had a config, nor a
#: recovery/ when this build bundles none.  The root MANIFEST.sha256
#: (#1074) hashes every file outside recovery/, so a stale file would be
#: vouched for.  A name not in this set is not the builder's to remove:
#: build() refuses to start instead (see _clear_previous_build).
GENERATED_TOP_LEVEL = frozenset({
    ROOT_MANIFEST,
    _INCOMPLETE_MARKER,
    "START_HERE.txt",
    "PASSWORD_INFO.txt",
    "CONFIG_SUMMARY.txt",
    "DISC_CARE.txt",
    "VOLUME_INFO.txt",
    "volume_info.json",
    "restore.sh",
    "restore.bat",
    "combine_shares.py",
    "python_reader.py",
    "lcsas",
    "recovery",
    "tools",
    "metadata",
    SOURCE_DIR,
    # What older builds put at the top: the retired drivers and pages
    # (#689, #1008) and the developer files #1008 moved into source/.
    *(rel for rel in _RETIRED_META_FILES if "/" not in rel),
    *_DOC_ITEMS,
})


def root_manifest_paths(disc_root: Path) -> list[str]:
    """The files the disc root's MANIFEST.sha256 lists, sorted.

    Every file under *disc_root* except recovery/ (its own manifests
    cover it), the root manifest itself and the build's ``.incomplete``
    marker; paths relative to *disc_root*, sorted as ``LC_ALL=C sort``
    sorts UTF-8 names.  A link to a file counts, hashed as the file it
    leads to (as ``sha256sum -c`` reads it); a link to a folder is not
    followed.  ``meta verify --strict`` reports a file found here that
    the manifest does not list.
    """
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(disc_root):
        rel_dir = Path(dirpath).relative_to(disc_root).as_posix()
        if rel_dir == ".":
            dirnames[:] = [d for d in dirnames if d != "recovery"]
            rel_dir = ""
        for name in filenames:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if rel in (ROOT_MANIFEST, _INCOMPLETE_MARKER):
                continue
            if os.path.isfile(os.path.join(dirpath, name)):
                found.append(rel)
    return sorted(found)


def root_manifest(disc_root: Path) -> str:
    """The text of the disc root's MANIFEST.sha256 (#1074): a
    ``<sha256>  ./<path>`` row, as ``sha256sum`` writes it, for each of
    ``root_manifest_paths``."""
    return "".join(
        f"{sha256_file(disc_root / rel)}  ./{rel}\n"
        for rel in root_manifest_paths(disc_root)
    )


# ── Links in the developer docs under source/ (#1045) ────────────────

# The (target) half of a Markdown link [text](target).
_MD_LINK_TARGET = re.compile(r"(\]\()([^)\s]+)")
# Where a repository tree is on the META disc, when it is not under
# source/: recovery/ stays at the top, src/ is lcsas/src/ (_bundle_source).
_DISC_TREES = {"recovery": "recovery", "src": "lcsas/src"}


def relink_disc_markdown(text: str, doc: PurePosixPath) -> str:
    """*text* of the Markdown doc *doc* with its links fixed for the disc.

    *doc* is the doc's path in the repository (``README.md``,
    ``docs/RECOVERY_GUIDE.md``); on the META disc it is under ``source/``
    (#1008), while ``recovery/`` is at the top and ``src/`` is
    ``lcsas/src/``.  So a relative link into ``recovery/`` or ``src/``
    led nowhere on the disc (#1045).  Each such link is rewritten to the
    relative path that reaches the same file on the disc, its ``#anchor``
    and trailing "/" kept; every other link and byte is left as it is.
    """
    disc_doc_dir = posixpath.dirname(posixpath.join(SOURCE_DIR, str(doc)))

    def fix(match: re.Match[str]) -> str:
        target = match.group(2)
        if (target.startswith(("#", "/")) or "://" in target
                or target.startswith("mailto:")):
            return match.group(0)
        path, hash_, anchor = target.partition("#")
        repo_path = posixpath.normpath(
            posixpath.join(posixpath.dirname(str(doc)), path))
        top, _, rest = repo_path.partition("/")
        if top not in _DISC_TREES:
            return match.group(0)
        on_disc = posixpath.join(_DISC_TREES[top], rest) if rest else (
            _DISC_TREES[top])
        new = posixpath.relpath(on_disc, disc_doc_dir)
        if path.endswith("/"):
            new += "/"
        return match.group(1) + new + hash_ + anchor

    return _MD_LINK_TARGET.sub(fix, text)


# ── Per-repo metadata bundling (#435) ────────────────────────────────

# Wall-clock bound on the "is this mirror reachable?" probe.  A stat()
# against a stale NFS/CIFS mount does not fail — it blocks for the
# mount's timeout, which is unbounded from our side (#427 closed the
# same hole in load_config).  Five seconds is far longer than any live
# mount needs to answer and far shorter than a stale mount's timeout.
_MIRROR_PROBE_TIMEOUT_S = 5.0


#: The bounded mirror probe lives in lcsas.utils.fs (shared with `lcsas status`, #1003).
_is_dir_bounded = is_dir_bounded


@dataclass(frozen=True)
class RepoMetadataResult:
    """Outcome of bundling one catalogued repository's metadata.

    ``bundled`` False means this meta disc carries no keys for the
    repository — its packs cannot be decrypted from this disc alone.  That is
    a survivable, deliberate state (a deregistered repo, a mirror that
    is offline at build time), but never a silent one: it is warned to
    the log and recorded in ``volume_info.json`` on the disc.

    ``retired`` and ``packs_on_discs`` are the two *facts* the key gate
    (#437) needs to tell a real survivability gap from a stale catalog
    row.  This class only reports them; whether they add up to a failed
    build is decided in ``cmd_meta_build``, mirroring the existing
    ``missing_required_contents()`` / RST-05 split.
    """

    repo_id: str
    # For the build's log and summary only: volume_info.json leaves it
    # out, as no path of the building computer goes on a disc (#1201).
    mirror_path: str
    bundled: bool
    detail: str = ""
    parts: tuple[str, ...] = ()
    # repositories.status == 'retired' (schema v10).  Always False for a
    # catalog older than v10, which has no such column: those repos
    # pre-date retirement and are therefore active.
    retired: bool = False
    # How many of this repo's packs sit on a volume that still exists.
    # 0 means nothing on any disc needs this repo's keys.
    packs_on_discs: int = 0


def _holds_a_key(keys: Path) -> bool:
    """Whether *keys* is a folder holding a key file rustic reads: one
    named by a 64-character id (#1200)."""
    return keys.is_dir() and any(is_rustic_file(p) for p in keys.iterdir())


def _raise_mirror_damage(
    set_name: str, damaged: set[str], catalog: Path | None,
) -> None:
    """#1176: stop the META build on a damaged mirror, with the message
    ``stage`` gives for it (#947): which packs, on which discs.  A tree
    of a snapshot that is on the discs cannot be read in the mirror, so
    which snapshots are on discs cannot be told; ``stage`` refuses the
    same mirror, and the fix (copy the pack back from a disc) is the
    same for both."""
    from lcsas.packs.mirror_damage import (
        MirrorDamageError,
        damage_message,
        discs_holding,
    )

    discs: dict[str, list[str]] = {sha: [] for sha in damaged}
    if catalog is not None:
        with read_catalog(catalog) as conn:
            discs = discs_holding(conn, damaged)
    raise MirrorDamageError(damage_message(set_name, discs, unreadable=True))


class MetaVolumeBuilder:
    """Assembles the tree for a self-contained meta disc.

    Usage::

        builder = MetaVolumeBuilder(Path("/tmp/meta"))
        meta_root = builder.build()
        # meta_root is ready for ISO mastering via xorriso

    The meta disc layout::

        output_dir/
        ├── MANIFEST.sha256   SHA-256 of every file outside recovery/
        ├── START_HERE.txt    the one-page start
        ├── restore.sh        the one restore driver
        ├── restore.bat       the restore script for Windows
        ├── DISC_CARE.txt     how to store and handle the discs
        ├── VOLUME_INFO.txt   plain-text "what this disc is"
        ├── volume_info.json  self-describing metadata
        ├── combine_shares.py the share-card combiner (Python)
        ├── python_reader.py  the tier-3 Python reader
        ├── lcsas/
        │   └── src/lcsas/    LCSAS Python package
        ├── recovery/         tier-1 binaries, scripts (restore_auto.sh
        │                     for automation), docs (RESTORE.txt)
        ├── tools/
        │   ├── bin/          rustic, xorriso, python3
        │   └── lib/          shared libs + python stdlib
        └── source/           README.md, pyproject.toml, docs/ (the
                              developer files, #1008)

    With a catalog the disc also has ``metadata/`` (every backup set's
    keys, index and snapshots).
    """

    # python-build-standalone publishes Windows CPython only for the
    # *-msvc triple, while rustic/restic ship *-gnu — so UPSTREAM.sha256
    # pins the Windows python under x86_64-pc-windows-msvc (see its
    # header note "PBS don't ship gnu").  The per-target copy loop
    # iterates rust triples keyed to rustic; this override remaps ONLY
    # the python cache lookup so the Windows python is actually found
    # on a freshly-fetched cache (#404).
    PYTHON_TRIPLE_OVERRIDE = PYTHON_TRIPLE_OVERRIDE

    def __init__(
        self,
        output_dir: Path,
        project_root: Path | None = None,
        config: LCSASConfig | None = None,
        catalog_db_path: Path | None = None,
        recovery_dir: Path | None = None,
        bundle_recovery_toolchain: bool = True,
        allow_no_zstd: bool = False,
        allow_no_dvdisaster_source: bool = False,
        allow_missing_metadata: bool = False,
    ) -> None:
        """
        Args:
            output_dir: Where to build the meta disc directory tree.
            project_root: Root of the LCSAS project (containing ``src/``).
                If *None*, auto-detected from this module's path.
            config: Optional LCSAS configuration.  When provided,
                START_HERE.txt and PASSWORD_INFO.txt are generated on the
                meta disc using the survivability fields.
        """
        self._output = output_dir
        self._config = config
        self._catalog_db_path = catalog_db_path
        self._bundle_recovery_toolchain = bundle_recovery_toolchain
        self._allow_no_zstd = allow_no_zstd
        self._allow_no_dvdisaster_source = allow_no_dvdisaster_source
        # The source tarball on this disc, for volume_info.json; None when
        # it was left off (--allow-no-dvdisaster-source).
        self._dvdisaster_source: str | None = None
        # #437: the owner accepted a known key gap for this build.  The
        # exit-code policy lives in cmd_meta_build, but the flag has to
        # reach the builder because _write_volume_info runs inside build()
        # — the disc itself must carry the fact that gaps were accepted.
        self._allow_missing_metadata = allow_missing_metadata
        # Whether the native ``zstandard`` package was bundled for this
        # build host's arch/CPython.  Recorded in volume_info.json so
        # ``lcsas meta verify`` can report tier-3 native-zstd coverage.
        # (Tier-3 zstd ALSO works via the bundled pure-Python decoder on
        # every target, so a False here is a speed note, not a gap.)
        self._native_zstd_bundled = False
        # Per-repo outcome of _bundle_metadata (#435).  Empty until it
        # runs; stays empty when there is no catalog to read (such a
        # build bundles no repository metadata by design).
        self._metadata_results: list[RepoMetadataResult] = []

        # #1095: only an explicit project root can name another tree than
        # the running code's; the default is that code's own checkout.
        self._project_root_given = project_root is not None
        if project_root is None:
            # meta/ → lcsas/ → src/ → (project root)
            self._project_root = Path(__file__).resolve().parents[3]
        else:
            self._project_root = project_root.resolve()

        if recovery_dir is None:
            self._recovery_dir = self._project_root / "recovery"
        else:
            self._recovery_dir = recovery_dir.resolve()

    @property
    def output_dir(self) -> Path:
        return self._output

    @property
    def project_root(self) -> Path:
        return self._project_root

    def build(self) -> Path:
        """Build the complete meta disc tree.

        Returns:
            Path to the meta disc root directory.
        """
        # The disc's one restore driver comes from the recovery/ tree;
        # check for it before the slow tool bundling (#689).
        self._require_restore_driver(self._recovery_dir / "scripts" / "restore.sh")
        self._require_running_source()
        self._require_joinable_tables()
        self._output.mkdir(parents=True, exist_ok=True)
        # After the checks above, so a refused build leaves an earlier
        # build as it was (#1113).
        self._clear_previous_build()

        # Mark incomplete until all steps succeed
        incomplete_marker = self._output / _INCOMPLETE_MARKER
        incomplete_marker.write_text("Meta disc build in progress\n")

        self._bundle_tools()
        self._bundle_source()
        self._bundle_docs()
        self._bundle_dvdisaster_source()
        self._bundle_standalone_restorer()
        self._bundle_keyshare_combiner()
        self._bundle_metadata()
        if self._bundle_recovery_toolchain:
            self._bundle_recovery_toolchain_artifacts()
        self._write_restore_script()
        self._write_volume_info()
        self._write_start_here()
        # Last: it hashes every file outside recovery/ (#1074).
        _write_and_sync(self._output / ROOT_MANIFEST, root_manifest(self._output))

        # Build complete — remove the marker.  `meta build`'s gates run
        # after this; a refusal writes it back with the reason (refuse).
        incomplete_marker.unlink(missing_ok=True)

        return self._output

    def refuse(self, reason: str) -> None:
        """Mark the built tree as refused: write the ``.incomplete``
        marker again, with *reason* (#1223).

        ``meta build`` runs its completeness and key gates after
        ``build()`` has removed the marker and written both manifests, so
        without this a refused tree looked finished and ``meta verify``
        passed it.  ``meta verify`` fails on a tree that holds the
        marker and prints this text.
        """
        _write_and_sync(
            self._output / INCOMPLETE_MARKER,
            "This META disc build was refused; do not burn it.\n"
            f"{reason.rstrip()}\n"
            "Fix the cause and run 'lcsas meta build' again.\n",
        )

    def _join(
        self, conn: sqlite3.Connection, *, name_key_files: bool = False,
    ) -> TableJoin:
        """The config join of the build's config and *conn*: the one
        answer to which ``[repos.<name>]`` table each catalog repository
        has, for both its mirror and its marker.  It may resolve mirror
        paths (``Reads.PATHS``).  With *name_key_files* it also applies
        rule (b) of the join, with a time bound (#1167, #427):
        :meth:`_require_joinable_tables` only."""
        from lcsas.config.table_join import Reads, TableJoin

        if not name_key_files:
            return TableJoin.of(conn, self._config, reads=Reads.PATHS)
        from lcsas.utils.fs import MIRROR_PROBE_TIMEOUT_S

        return TableJoin.of(conn, self._config, reads=Reads.PATHS,
                            name_key_files=MIRROR_PROBE_TIMEOUT_S)

    def _require_joinable_tables(self) -> None:
        """Owner decision 4 (#1160): a ``[repos.<name>]`` table the config
        join refuses stops the build before anything is written, naming
        every refused table: which repository's metadata and marker its
        mirror gives would be a guess.  Nothing to check without a config
        or a catalog.  That join applies rule (b) too (#1167): a table
        placed by its name whose mirror holds another repository's key
        file is refused, or the META disc would carry that repository's
        metadata and marker as the table's.  So is a table whose name is
        another catalog repository's, as ``config check`` reports it
        (#1186, #1287)."""
        if self._config is None or self._catalog_db_path is None:
            return
        src = Path(self._catalog_db_path)
        if not src.is_file():
            return
        import sqlite3

        from lcsas.config.table_join import RefusedTablesError

        try:
            with read_catalog(src) as conn:
                join = self._join(conn, name_key_files=True)
        except sqlite3.DatabaseError:
            return  # _bundle_metadata says what it cannot read
        try:
            join.refuse_any("Nothing was built.")
        except RefusedTablesError as exc:
            raise MetaBuildError(f"{exc}\n{exc.recovery_hint}") from None

    def _clear_previous_build(self) -> None:
        """Remove what an earlier build left in the output folder (#1113).

        Each step below writes its own files, and several skip what is
        already there, so a rebuild into an old output folder kept files
        the new build does not write (the old Python standard library
        and keyshare package under tools/lib/, the config pages of a
        build that had a config), and the root MANIFEST.sha256 then
        vouched for them.  Every name in ``GENERATED_TOP_LEVEL`` is
        removed first, as ``_bundle_metadata`` removes metadata/ (#1075),
        so the rebuilt folder holds what a build into an empty one does.

        A name outside that set was not written by a META build.  It is
        not removed: the build stops with a MetaBuildError naming it,
        before anything is removed, because the root manifest would
        otherwise list it as part of the disc.
        """
        foreign = sorted(
            entry.name for entry in self._output.iterdir()
            if entry.name not in GENERATED_TOP_LEVEL
        )
        if foreign:
            raise MetaBuildError(
                f"the output folder {self._output} holds "
                f"{', '.join(foreign)}, which a META build does not write. "
                "The disc's MANIFEST.sha256 would list it as part of the "
                "disc. Build into an empty folder (or a folder an earlier "
                "META build made), or move it out first."
            )
        for name in sorted(GENERATED_TOP_LEVEL):
            old = self._output / name
            if old.is_dir() and not old.is_symlink():
                shutil.rmtree(old)
            elif old.exists() or old.is_symlink():
                old.unlink()

    def missing_required_contents(self) -> list[str]:
        """Return required-contents paths absent from the built output.

        RST-05: walks the 2026-06 required-contents contract
        (``required_meta_paths``) against ``self._output``.  A path that
        names a directory (e.g. ``tools``) is satisfied by the directory
        existing; everything else must be a file.  Empty list ⇒ complete.
        """
        missing: list[str] = []
        for rel in required_meta_paths():
            target = self._output / rel
            if rel == "tools":
                if not target.is_dir():
                    missing.append(rel)
            elif not target.is_file():
                missing.append(rel)
        # Per-repo metadata keys (issue #367): each repository copied under
        # metadata/<repo>/ must carry its keys/ subtree — without a
        # repository's keys its packs cannot be decrypted, so a missing
        # keys/ is restore-blocking, not a hedge.  #1200: a keys/ with no
        # key file rustic reads (the mirror held only other files, which
        # are not copied) is as missing.
        metadata_root = self._output / "metadata"
        if metadata_root.is_dir():
            for repo_dir in sorted(metadata_root.iterdir()):
                if repo_dir.is_dir() and not _holds_a_key(repo_dir / "keys"):
                    missing.append(f"metadata/{repo_dir.name}/keys")
        return missing

    def missing_recommended_contents(self) -> list[str]:
        """Recommended-but-not-required paths absent from the built output.

        Issue #367: stock restic (the tier-2b "standard tools" hedge) and
        lcsas-shares (the SLIP-0039 combiner).  Absence WARNS but does not
        fail the completeness gate — a disc carrying the tier-1 lcsas-restore
        and the tier-3 CPython path can still restore fully without them.
        """
        from lcsas.meta.required_contents import recommended_meta_paths
        return [
            rel for rel in recommended_meta_paths()
            if not (self._output / rel).is_file()
        ]

    # ── Tool bundling ────────────────────────────────────────────

    def _bundle_tools(self) -> None:
        """Bundle rustic, xorriso, and Python with shared libs.

        Also bundles optional tools (dvdisaster) if available on PATH,
        a copy of rustic as ``rustic-static`` when the host's rustic is
        statically linked, and the ``zstandard`` Python package for
        zstd-compressed repo support.
        """
        tools_dir = self._output / "tools"
        bundler = ToolBundler(tools_dir)

        for tool in _REQUIRED_TOOLS:
            bundler.bundle_binary(tool)

        for tool in _OPTIONAL_TOOLS:
            if shutil.which(tool):
                bundler.bundle_binary(tool)

        bundler.bundle_python()

        # Bundle the native ``zstandard`` package for fast tier-3 restore
        # of zstd-compressed repos (rustic v2 default).  This copies the
        # BUILD HOST's arch/CPython-specific C extension, so it only helps
        # restore hosts that match.  Cross-target / future-CPython hosts
        # fall back to the bundled pure-Python decoder
        # (``lcsas.restore._zstd_pure``), which is slower but always works.
        #
        # RST-04: if the build host has no ``zstandard`` at all the native
        # copy is silently absent; fail loud unless explicitly allowed, so
        # an owner who WANTED the fast path isn't surprised by a
        # pure-Python-only meta disc.
        self._native_zstd_bundled = (
            bundler.bundle_python_package("zstandard") is not None
        )
        if not self._native_zstd_bundled and not self._allow_no_zstd:
            raise MetaBuildError(
                "zstandard is not installed on the build host — the fast "
                "tier-3 restore path for zstd-compressed (default) repositories "
                "would not be bundled. The pure-Python decoder still works "
                "(slower), but if you want the native fast path, install it "
                "(pip install zstandard). Pass --allow-no-zstd to build "
                "anyway."
            )

        # Bundle the stdlib-only SLIP-0039 keyshare package (+ wordlist.txt)
        # so the standalone combine_shares.py pre-step can reconstruct a
        # split repository password.  Lands as top-level ``keyshare`` under the
        # bundled stdlib (importlib resolves it to .../lcsas/keyshare).
        bundler.bundle_python_package("lcsas.keyshare")

        # Glibc-independent fallback: if the bundled rustic is statically
        # linked (no shared deps), copy it as tools/bin/rustic-static too.
        bundled_rustic = bundler.bin_dir / "rustic"
        if bundled_rustic.is_file():
            from lcsas.meta.bundler import get_shared_libs

            dst = bundler.bin_dir / "rustic-static"
            if not get_shared_libs(bundled_rustic) and not dst.exists():
                shutil.copy2(str(bundled_rustic), str(dst))
                os.chmod(str(dst), 0o755)

    # ── Source bundling ──────────────────────────────────────────

    def _bundle_source(self) -> None:
        """Copy the LCSAS source tree into the meta disc tree: its
        git-tracked files only, in a git checkout (#1223)."""
        lcsas_dir = self._output / "lcsas"

        for item_name in _SOURCE_ITEMS:
            src = self._project_root / item_name
            dst = lcsas_dir / item_name
            if src.is_dir():
                if dst.exists():
                    shutil.rmtree(str(dst))
                _copy_tracked_tree(
                    src, dst, skip_dirs=(),
                    fallback_ignore=shutil.ignore_patterns(
                        "__pycache__",
                        "*.pyc",
                        "*.pyo",
                        "*.egg-info",
                        ".git",
                    ),
                )
            elif src.is_file():
                lcsas_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(src), str(dst))

    def _bundle_docs(self) -> None:
        """Copy the developer files (``_DOC_ITEMS``) into ``source/`` on
        the meta disc tree (#1008).

        ``docs/development/recovery/`` (the owner's recovery records,
        #724) stays in the repository.  A rebuild into an old output
        folder removes the copies older builds put at the top.

        Relative Markdown links into ``recovery/`` and ``src/`` are
        rewritten to where those trees are on the disc
        (``relink_disc_markdown``, #1045).
        """
        for item_name in _DOC_ITEMS:
            src = self._project_root / item_name
            dst = self._output / SOURCE_DIR / item_name
            old = self._output / item_name
            if old.is_dir() and not old.is_symlink():
                shutil.rmtree(str(old))
            elif old.exists() or old.is_symlink():
                old.unlink()
            if src.is_dir():
                if dst.exists():
                    shutil.rmtree(str(dst))
                dev_only = _skip_relpaths(src, DEV_ONLY_DOC_DIRS)

                def ignore(
                    d: str, n: list[str],
                    x: Callable[[str, list[str]], set[str]] = dev_only,
                ) -> set[str]:
                    return set(PYTHON_BYTECODE(d, n)) | x(d, n)

                _copy_tracked_tree(
                    src, dst, skip_dirs=DEV_ONLY_DOC_DIRS,
                    fallback_ignore=ignore,
                )
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(src), str(dst))
        source = self._output / SOURCE_DIR
        if source.is_dir():
            for doc in sorted(source.rglob("*.md")):
                if not doc.is_file():
                    continue
                rel = PurePosixPath(doc.relative_to(source).as_posix())
                with open(doc, encoding="utf-8", newline="") as fh:
                    text = fh.read()
                relinked = relink_disc_markdown(text, rel)
                if relinked != text:
                    with open(doc, "w", encoding="utf-8", newline="") as fh:
                        fh.write(relinked)

    def _bundle_dvdisaster_source(self) -> None:
        """Bundle the pinned dvdisaster RS03 source tarball (FMT-02).

        ``docs/DVDISASTER_RS03_FORMAT.md`` is only re-implementable
        against the *exact* source it transcribes; that source must
        therefore travel on the meta disc, not at a dormant GitHub URL.
        The tarball is pinned in ``recovery/UPSTREAM.sha256`` (category
        ``dvdisaster/src/``) and fetched into the recovery cache by
        ``recovery/scripts/fetch_upstream.sh``; here the bytes that were
        checked against the pin are written to ``tools/src/`` on the meta
        disc (#1223).

        Fail loud if the tarball is pinned but absent from the cache —
        a meta disc whose RS03 spec points at source that isn't on the
        disc is exactly the broken hedge FMT-02 fixes.  Pass
        ``allow_no_dvdisaster_source`` (or ``--allow-no-dvdisaster-source``)
        to build without it.
        """
        pin = _dvdisaster_source_pin(self._recovery_dir)
        if pin is None:
            if self._allow_no_dvdisaster_source:
                return
            raise MetaBuildError(
                "no dvdisaster source tarball is pinned in "
                f"{self._recovery_dir / 'UPSTREAM.sha256'} (category "
                "dvdisaster/src/). docs/DVDISASTER_RS03_FORMAT.md would "
                "point at source that does not travel on the disc. Pin it "
                "or pass --allow-no-dvdisaster-source."
            )

        cache_root = default_cache_root()
        try:
            data = read_verified_archive(cache_root, pin)
        except UpstreamError as exc:
            raise MetaBuildError(
                "the dvdisaster source in the recovery cache is not the one "
                f"recovery/UPSTREAM.sha256 pins: {exc}. Delete "
                f"{cache_root / pin.relpath} and run "
                "`sh recovery/scripts/fetch_upstream.sh` again."
            ) from exc
        if data is None:
            if self._allow_no_dvdisaster_source:
                return
            raise MetaBuildError(
                f"pinned dvdisaster source {pin.filename} not found in the "
                f"recovery cache ({cache_root / pin.relpath}). Run "
                "`sh recovery/scripts/fetch_upstream.sh` to download it, or pass --allow-no-dvdisaster-source to "
                "build a meta disc whose RS03 spec lacks its reference "
                "source."
            )

        dst_dir = self._output / DVDISASTER_SOURCE_SUBDIR
        dst_dir.mkdir(parents=True, exist_ok=True)
        (dst_dir / pin.filename).write_bytes(data)
        self._dvdisaster_source = pin.filename

    # ── Script / doc generation ──────────────────────────────────

    def _bundle_standalone_restorer(self) -> None:
        """Place python_reader.py at the meta disc root.

        This provides the tier-3 Python restore path when no rustic/restic
        binary is available.  The script is auto-generated from the
        LCSAS source modules and has zero external dependencies
        (except optional ``zstandard`` for zstd-compressed repos).
        """
        from lcsas.restore.standalone_builder import build_standalone

        restorer_path = self._output / "python_reader.py"
        _write_and_sync(restorer_path, build_standalone())
        os.chmod(str(restorer_path), 0o755)

    def _bundle_keyshare_combiner(self) -> None:
        """Place combine_shares.py at the meta disc root.

        This standalone, stdlib-only pre-step reconstructs a SLIP-0039
        split repository password (any K of N shares) and prints it so an heir
        can feed it to the normal restore flow.  It imports ONLY the
        bundled ``lcsas.keyshare`` package, so reconstruction survives
        even if the rest of LCSAS is broken.

        Manifest pinning: ``combine_shares.py`` and the bundled
        ``keyshare/wordlist.txt`` are NOT rows in
        ``recovery/MANIFEST.sha256``.  That "files-we-author" manifest
        is rooted at, and ``find``-verified against, the ``recovery/``
        tree (the tier-1 C binary, vendored sqlite/zstd, recovery
        scripts).  These two artifacts live in the main ``src/`` tree
        and are copied onto the meta disc at build time -- exactly like
        ``python_reader.py``, which is likewise absent from that
        manifest.  They are pinned by git
        (every ``src/`` file is version-controlled) and the wordlist is
        additionally guarded by the 45 official SLIP-0039 conformance
        vectors in the test suite.  Adding ``./src/...`` rows to a
        ``recovery/``-rooted manifest would be flagged as unexpected by
        its own verifier, so the correct treatment is build-time shipping,
        documented here.
        """
        src = Path(__file__).parent / "combine_shares.py"
        if not src.is_file():
            raise FileNotFoundError(
                f"combine_shares.py missing from source tree: {src}"
            )
        dst = self._output / "combine_shares.py"
        shutil.copy2(str(src), str(dst))
        os.chmod(str(dst), 0o755)

    def _bundle_recovery_toolchain_artifacts(self) -> None:
        """Bundle the C89 + POSIX-sh recovery toolchain onto the meta disc.

        Layout produced under ``output_dir/recovery/``::

            recovery/
            ├── bin/<arch>/lcsas-restore       (if built)
            ├── bin/<arch>/lcsas-shares      (if built)
            ├── bin/<arch>/lcsas-ecc           (if built)
            ├── src/                            C source
            ├── vendored/                       sqlite + zstd amalgamation
            ├── scripts/                        POSIX-sh drivers
            ├── docs/                           plain-text docs
            ├── Makefile
            └── VERSION

        Which source files are copied is decided by
        ``_copy_recovery_tree``: in a git checkout, only the tracked ones
        (#562).

        Missing per-arch binaries are silently skipped; the recovery
        cascade falls through to the vendored ``rustic-static`` (tier 2)
        and ultimately the Python reader (tier 3) when the
        prebuilt binary is absent.  See ``recovery/scripts/restore.sh``.
        """
        src = self._recovery_dir
        if not src.is_dir():
            # build() and _write_restore_script fail loud without it (#689).
            return

        dst = self._output / "recovery"
        if dst.exists():
            shutil.rmtree(str(dst))
        self._copy_recovery_tree(src, dst)

        # _write_restore_script copies scripts/restore.sh to the disc
        # root as restore.sh, the disc's one restore driver (#689).

        # Surface restore.bat at the meta disc root so Windows heirs
        # who insert the disc see "restore.bat" in File Explorer and
        # can double-click it without descending into recovery/scripts/.
        new_bat = dst / "scripts" / "restore.bat"
        if new_bat.is_file():
            top_bat = self._output / "restore.bat"
            shutil.copy2(str(new_bat), str(top_bat))

        # Phase 21.1: bundle per-target prebuilt rustic + python from the
        # upstream cache populated by `make fetch-recovery`.  Tolerant of
        # a missing or partial cache so single-arch developer builds
        # keep working without the full ~600 MB download.
        self._bundle_upstream_binaries(dst)

        # The tier-1 programs committed in recovery/bin/<short-arch>/.
        # Tolerant of a missing one for the same reason.
        self._bundle_tier1_binaries(dst)

        # Phase 21.4: regenerate the meta disc's recovery/MANIFEST.sha256
        # so every bundled binary (tier 1 from _bundle_tier1_binaries,
        # tier 2 + 3 from _bundle_upstream_binaries) is part of the
        # single integrity manifest an heir can `sha256sum -c`
        # against.  Must run after BOTH bundlers, so it stays here at
        # the orchestrator level rather than inside either bundler.
        self._regenerate_recovery_manifest(dst)

    def _copy_recovery_tree(self, src: Path, dst: Path) -> None:
        """Copy the source files of recovery/ that belong on the meta disc.

        recovery/MANIFEST.sha256 lists the files we author, and git is
        its oracle: every tracked file under recovery/ except ``bin/`` and
        the two manifests.  So in a git checkout this copies exactly the
        tracked files, less ``bin/``: ``_bundle_tier1_binaries`` puts the
        committed programs on the disc under their rust triple.  Untracked
        files, such as the thousands of fuzzer-generated corpus entries a local ``make audit-gate``
        leaves behind, stay off the disc (#562).  Tracked files are copied
        as they are in the work tree, local edits included.

        Outside a git checkout (a source tarball, say) git cannot say
        what is tracked, so the whole tree is copied minus build debris
        and the fuzzer output ``recovery/fuzz/.gitignore`` names, with a
        warning: any other stray file goes on the disc, and the manifests
        computed from the tree list it (#894).
        """
        tracked, why_not = _git_tracked_files(src)
        if tracked is None:
            _logger.warning(
                "Meta disc: git cannot list the tracked files in %s (%s); "
                "it may not be a git checkout. Copying the "
                "whole directory, minus build debris and fuzzer output. Any "
                "other file there goes on the disc and into its manifest. "
                "Build the meta disc from a git checkout to bundle only "
                "tracked files (#562).",
                src, why_not,
            )
            shutil.copytree(
                str(src), str(dst), ignore=_fallback_recovery_ignore(src),
            )
            return

        dst.mkdir(parents=True)
        gone: list[str] = []
        for rel in tracked:
            if rel.split("/", 1)[0] == "bin":
                continue  # _bundle_tier1_binaries (#1228)
            if rel in DEV_ONLY_RECOVERY_FILES:
                continue  # stays in the repository (#724)
            src_file = src / rel
            if not src_file.is_file():
                gone.append(rel)  # in the index, deleted from the work tree
                continue
            dst_file = dst / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src_file), str(dst_file))
        if gone:
            _logger.warning(
                "Meta disc: %d tracked recovery/ file(s) are missing from "
                "the work tree and were not bundled: %s",
                len(gone), ", ".join(gone),
            )

    def unlisted_recovery_files(self) -> list[str]:
        """Files under the built recovery/ that its MANIFEST.sha256 omits.

        The same set ``lcsas meta verify --strict`` reports as EXTRA, so
        ``cmd_meta_build`` can warn at build time rather than leave it to
        a verify run (#562).  Call it after ``build()``: later build steps
        still write into recovery/.  Empty when there is no
        recovery/MANIFEST.sha256 to compare against.
        """
        recovery_root = self._output / "recovery"
        manifest = recovery_root / "MANIFEST.sha256"
        if not manifest.is_file():
            return []
        return files_outside_manifest(
            recovery_root, manifest_listed_paths(manifest)
        )

    def _verify_cached_upstream_archives(self, cache_root: Path) -> None:
        """Re-verify every PRESENT cached upstream archive against
        recovery/UPSTREAM.sha256 before copying (issue #372).

        fetch_upstream.sh verifies on download, but a cache entry can rot or
        be tampered with between fetch and burn.  Raise MetaBuildError on
        any hash mismatch so a corrupted rustic/restic/python never reaches
        a burned disc.  Absent archives are skipped — a partial cache is a
        legitimate single-arch build, and the per-target loop already
        skips absent targets — so this fails only on genuine corruption.
        """
        mismatches: list[str] = []
        for pin in read_upstream_pins(self._recovery_dir / "UPSTREAM.sha256"):
            cached = cache_root / pin.relpath
            if not cached.is_file():
                continue  # partial cache — the copy loop skips it too
            got = sha256_file(cached)
            if got != pin.sha256:
                mismatches.append(
                    f"{pin.relpath}: expected {pin.sha256}, got {got}"
                )
        if mismatches:
            raise MetaBuildError(
                "cached upstream artifact(s) FAILED re-verification against "
                "recovery/UPSTREAM.sha256 — refusing to bundle a possibly "
                "corrupted or tampered cache (issue #372):\n  "
                + "\n  ".join(mismatches)
            )

    def _bundle_upstream_binaries(self, recovery_dst: Path) -> None:
        """Unpack the pinned upstream archives onto the disc, per target.

        Reads the archives pinned in ``recovery/UPSTREAM.sha256`` from
        ``$LCSAS_RECOVERY_CACHE`` (default
        ``~/.cache/lcsas/recovery-binaries``).  For every approved target
        whose archives are in the cache, writes:

            recovery_dst/bin/<target>/rustic-static[.exe]   (rustic archive)
            recovery_dst/bin/<target>/restic[.exe]          (restic archive)
            recovery_dst/bin/<target>/python/               (CPython archive)
            recovery_dst/bin/<target>/python/lib/ld-musl-<arch>.so.1
                                     (Alpine minirootfs; Linux musl only, #714)

        #832: the bytes come from the archive itself, checked against its
        pin in the same read, never from the copy fetch_upstream.sh
        unpacks beside it.  If that unpacked copy differs from the
        archive, the build fails and names the file: the cache was
        changed after the fetch.

        Archives absent from the cache are skipped silently — the
        recovery cascade in ``restore.sh`` handles the empty case, and
        the required-contents gate in ``cmd_meta_build`` reports what a
        full build lacks.
        """
        cache_root = default_cache_root()
        if not cache_root.is_dir():
            return  # No cache → meta build still works for single-arch path.

        # Issue #372 — supply-chain: re-verify every present archive
        # (dvdisaster source included) before anything is unpacked, so
        # one bad archive stops the build whatever target it serves.
        self._verify_cached_upstream_archives(cache_root)
        pins = read_upstream_pins(self._recovery_dir / "UPSTREAM.sha256")

        stale: list[str] = []
        # Approved targets per docs/history/CROSS_PLATFORM_META_RFC.md §3.
        # The pins name the archives, so an extra folder in the cache can
        # never extend what we ship.
        for target in APPROVED_TARGETS:
            bin_dst = recovery_dst / "bin" / target
            # Rustic and restic first, then python (which replaces the whole
            # python/ tree), then the musl loader into that tree.
            for category in ("rustic", "restic", "python", "musl"):
                pin = pin_for(pins, category, target)
                if pin is None:
                    continue
                loader = musl_loader_name(target)
                if category == "musl" and (
                    loader is None or not (bin_dst / "python").is_dir()
                ):
                    continue
                try:
                    data = read_verified_archive(cache_root, pin)
                    if data is None:  # partial cache
                        unpacked = cache_root / pin.category / pin.target
                        if unpacked.is_dir() and any(unpacked.iterdir()):
                            _logger.warning(
                                "Meta disc: %s is not in the recovery "
                                "cache, so nothing from %s was bundled; "
                                "only the pinned archive is used (#832). "
                                "Run `make fetch-recovery` to fetch it.",
                                pin.relpath, unpacked,
                            )
                        continue
                    entries = upstream_payload(pin, data, musl_loader=loader)
                except UpstreamError as exc:
                    raise MetaBuildError(
                        f"cannot bundle {pin.relpath} from the recovery "
                        f"cache: {exc}"
                    ) from exc
                if category == "python" and (bin_dst / "python").exists():
                    shutil.rmtree(bin_dst / "python")
                bin_dst.mkdir(parents=True, exist_ok=True)
                try:
                    write_payload(entries, bin_dst)
                except UpstreamError as exc:
                    raise MetaBuildError(
                        f"cannot bundle {pin.relpath}: {exc}"
                    ) from exc
                stale.extend(stale_cache_copies(
                    entries, cache_root / pin.category / pin.target,
                ))

        if stale:
            shown = stale[:10]
            more = len(stale) - len(shown)
            raise MetaBuildError(
                "the recovery cache was changed after it was fetched: its "
                "unpacked copy of a pinned upstream archive differs from "
                "the archive (#832). The disc gets only the archive's "
                "bytes, but find out why before you burn anything. Then "
                f"delete {cache_root} and run `make fetch-recovery` again. "
                "Changed files:\n  "
                + "\n  ".join(shown)
                + (f"\n  ... and {more} more" if more > 0 else "")
            )

    def _bundle_tier1_binaries(self, recovery_dst: Path) -> None:
        """Copy the committed tier-1 programs into per-target folders.

        The repository keeps ``lcsas-restore``, ``lcsas-shares`` and
        ``lcsas-ecc`` in ``recovery/bin/<short-arch>/``; restore.sh,
        restore.bat and the heir docs look for them in
        ``recovery/bin/<rust-triple>/``.  This is the only step that puts
        them on the disc, under the triple only (#1228).

        In a git checkout only tracked files are copied, as in the rest
        of recovery/: a program built by hand and left in recovery/bin/
        stays off the disc, with a warning (#1223).  A tracked one that
        differs from the commit is ``changed_tier1_binaries``'s to name.

        A missing program is skipped here; the required-contents check
        after the build names it.
        """
        # rust-triple → (short_arch_dir_name, lcsas-restore_filename)
        # Phase 21.12 closed the last open mapping; every approved
        # target now has a tier-1 path.  Keyed off APPROVED_TARGETS
        # (RST-05) so the map can never drift from the contract.
        tier1_map: dict[str, tuple[str, str] | None] = {
            "x86_64-unknown-linux-musl":     ("x86_64", "lcsas-restore"),
            "aarch64-unknown-linux-musl":    ("aarch64", "lcsas-restore"),
            "armv7-unknown-linux-gnueabihf": ("armv7", "lcsas-restore"),
            "aarch64-apple-darwin":          ("aarch64-macos", "lcsas-restore"),
            "x86_64-apple-darwin":           ("x86_64-macos", "lcsas-restore"),
            "x86_64-pc-windows-gnu":         ("x86_64-windows", "lcsas-restore.exe"),
        }
        assert set(tier1_map) == set(APPROVED_TARGETS), (
            "tier1_map keys drifted from APPROVED_TARGETS "
            "(src/lcsas/meta/required_contents.py)"
        )

        src_recovery = self._recovery_dir
        tracked, _why_not = _git_tracked_files(src_recovery)
        untracked: list[str] = []
        for rust_triple, mapping in tier1_map.items():
            if mapping is None:
                continue
            short_arch, exe_name = mapping
            # KEY-05: the static share combiner is part of the
            # tier-1 binary family — relocate it next to lcsas-restore
            # so the heir docs can name one on-disc Windows path
            # (bin\<rust-triple>\lcsas-shares.exe).
            #
            # FMT-01: the in-house RS03 ECC tool ``lcsas-ecc`` is likewise
            # a required member of the tier-1 binary family — it is the
            # bundled "my disc is scratched" repair tool restore.sh
            # --check-disc dispatches.  It is copied here next to
            # lcsas-restore; the post-build required-contents gate
            # (required_target_paths → missing_required_contents) FAILS
            # LOUD if any target's lcsas-ecc is absent, so a bare
            # skip-if-absent here can never produce a silently incomplete
            # meta disc (mirrors how lcsas-restore completeness is
            # enforced).
            suffix = ".exe" if exe_name.endswith(".exe") else ""
            for name in (
                exe_name,
                f"lcsas-shares{suffix}",
                f"lcsas-ecc{suffix}",
            ):
                src_bin = src_recovery / "bin" / short_arch / name
                if not src_bin.is_file():
                    continue
                rel = f"bin/{short_arch}/{name}"
                if tracked is not None and rel not in tracked:
                    untracked.append(f"recovery/{rel}")
                    continue
                dst_bin_dir = recovery_dst / "bin" / rust_triple
                dst_bin_dir.mkdir(parents=True, exist_ok=True)
                dst_bin = dst_bin_dir / name
                shutil.copy2(str(src_bin), str(dst_bin))
                # Preserve the executable bit on Unix targets (Windows
                # binaries don't care about the +x mode, but extra +x
                # never hurts).
                os.chmod(str(dst_bin), 0o755)
        if untracked:
            _logger.warning(
                "Meta disc: %d program(s) in recovery/bin/ are not in git "
                "and were not bundled: %s",
                len(untracked), ", ".join(untracked),
            )

    def changed_tier1_binaries(self) -> list[str]:
        """The files in recovery/bin/ that differ from the last commit.

        The committed programs are the ones the bin-parity gate rebuilt
        and compared; a changed one is not (#1223).  ``cmd_meta_build``
        refuses to build from it.  Empty outside a git checkout, where
        git cannot say; the build then warns.
        """
        env = {k: v for k, v in os.environ.items()
               if k not in _GIT_LOCATION_VARS}
        try:
            proc = subprocess.run(
                ["git", "-C", str(self._recovery_dir),
                 "-c", "core.fileMode=false", "diff", "--name-only",
                 "--relative", "-z", "HEAD", "--", "bin"],
                capture_output=True, timeout=120, check=False, env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode != 0:
            return []
        return [f"recovery/{os.fsdecode(p)}"
                for p in proc.stdout.split(b"\0") if p]

    def _regenerate_recovery_manifest(self, recovery_dst: Path) -> None:
        """Write recovery/MANIFEST.sha256 and recovery/docs/MANIFEST.sha256.

        Both are computed from the files now in the built recovery/ tree
        (``recovery_manifests``): the source files copied from the
        repository and the per-target binaries the bundlers put under
        ``bin/<target>/``.  So the meta disc's manifests list exactly the
        files on the disc, and an heir can ``sha256sum -c`` either one.
        Files left off the disc (``DEV_ONLY_RECOVERY_FILES``) get no row.
        Must run after every step that adds a file under recovery/.

        Idempotent: re-running rewrites both files from the tree.
        """
        for rel, text in recovery_manifests(recovery_dst).items():
            _write_and_sync(recovery_dst / rel, text)

    def _bundle_metadata(self) -> None:
        """Copy each repository's metadata (keys, config, index, snapshots) onto the meta disc.

        The meta disc does NOT carry a catalog.db — it would always be
        stale (pre-dating data discs burned after the meta disc).
        Instead, the restore script bootstraps from the catalog on the
        first data disc the heir inserts, and upgrades organically
        when it encounters a fresher catalog on a later disc.

        We do bundle repository metadata (keys, config, index, snapshots)
        because keys are needed to decrypt packs and don't go stale.

        Only the snapshots whose packs are all on burned discs are
        copied (#1176), the rule the data discs follow (#657): a snapshot
        made after the last burn is on no disc, so on this disc it would
        make the heir's newest data disc look older than this copy, and
        "latest" here would ask for packs that no disc holds.  Burned
        means a durable volume (``get_archived_pack_ids``); before any
        disc is burned no snapshot is copied, and ``snapshots/`` is
        left empty.  Working that out reads each snapshot's trees in the
        mirror with the backup set's password, so it needs the build's
        config.  With no config, no password file or a walk that fails,
        every snapshot is copied, as before #1176, and a warning says so;
        for a retired set with no password file, as ``stage`` does, with
        no warning (it is never staged again, #1020, and may have lost its
        table).  A tree that cannot be read although its pack is on a
        burned disc is a damaged mirror: the build stops with the message
        ``stage`` gives for it (#947, :class:`MirrorDamageError`).

        A repo whose mirror is unreachable is skipped rather than fatal
        — a stale catalog row (a deregistered repo, a mirror offline at
        build time) must not block a meta disc.  But the skip is
        recorded, not silent (#435): every outcome lands in
        ``metadata_results``, which the log, the build summary, and
        ``volume_info.json`` on the disc all report.

        Each folder that gets anything copied into it also gets its
        backup set marker, ``LCSAS_BACKUP_SET.txt`` (rc6 C1): the same file,
        from the same renderer, as on the data discs.

        From ``keys/``, ``index/`` and ``snapshots/`` only rustic's own
        files are copied, those named by a 64-character id, as on the
        data discs (#1200): a password file kept in ``keys/`` stays off
        the disc, and a warning names it.

        A ``metadata/`` an earlier build left in the output folder is
        removed first, as the other bundling steps clear theirs (#1075):
        the copies below skip what is already there, so a rebuild kept
        the old key after a password change, missed new snapshots and
        kept the folder of a set the catalog no longer has.
        """
        self._metadata_results = []
        stale = self._output / "metadata"
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale)
        elif stale.exists() or stale.is_symlink():
            stale.unlink()
        if self._catalog_db_path is None:
            return
        src = Path(self._catalog_db_path)
        if not src.is_file():
            return

        import sqlite3
        with read_catalog(src) as conn:
            # Named columns for the readers below; a Row still unpacks
            # like a tuple.
            conn.row_factory = sqlite3.Row
            has_name = "name" in {
                str(c[1]) for c in conn.execute(
                    "PRAGMA table_info(repositories)")
            }
            named = [
                (str(r[0]), str(r[1] or ""), str(r[2] or ""))
                for r in conn.execute(
                    "SELECT repo_id, mirror_path, "
                    f"{'name' if has_name else 'repo_id'} FROM repositories"
                )
            ]
            rows = [(repo_id, path) for repo_id, path, _name in named]
            join = self._join(conn) if self._config is not None else None
            if join is not None:
                # #958: the config owns a mirror's path; the catalog's is
                # the last one scan saw (blank on a rebuilt catalog).
                from lcsas.config.mirrors import mirror_path as find_mirror

                joined = {r.repo_id: r for r in join.repositories}
                rows = [
                    (repo_id, str(find_mirror(join, joined[repo_id]) or ""))
                    for repo_id, _path, _name in named
                ]
            retired = self._read_retired_repos(conn)
            packs_on_discs = self._read_packs_on_discs(conn)
            markers = self._read_repo_markers(
                conn, [r[0] for r in rows], join)
            if join is not None:
                self._warn_split_drift(conn, join)
            retired_sets = self._read_retired_sets(conn)
            # #1176: the packs on burned discs, read now (the walk of
            # each mirror below runs with the catalog closed).
            held = self._read_held_packs(conn, [r[0] for r in rows])
            set_names = {rid: name for rid, _path, name in named}
            # Each set's password_file, or why there is none.
            password_files: dict[str, Path | str] = {}
            for repo_id, _path in rows:
                table = join.table(repo_id) if join is not None else None
                if join is None:
                    password_files[repo_id] = "the build has no config"
                elif table is None:
                    password_files[repo_id] = (
                        "the config has no [repos.<name>] table for it")
                elif table.password_file is None:
                    password_files[repo_id] = (
                        f"[repos.{table.name}] has no password_file")
                else:
                    password_files[repo_id] = table.password_file

        meta_root = self._output / "metadata"
        meta_root.mkdir(parents=True, exist_ok=True)
        # #992: the retired sets by id, as on the data discs: the restore
        # scripts take this disc's list of sets, and a retired set's
        # metadata is not bundled (its mirror is gone).
        from lcsas.staging.metadata import write_retired_sets_file
        write_retired_sets_file(meta_root, retired_sets)
        for repo_id, mirror_path in rows:
            is_retired = repo_id in retired
            n_on_discs = packs_on_discs.get(repo_id, 0)
            if not mirror_path:
                self._record_metadata_skip(
                    repo_id, "",
                    "no mirror_path in the config or the catalog",
                    retired=is_retired, packs_on_discs=n_on_discs,
                )
                continue
            mp = Path(mirror_path)
            # Bounded probe only.  The copies below stay in this
            # process: abandoning a shutil.copytree on a timeout would
            # leave it writing a partial keys/ into the output after
            # build() returned successfully — a truncated key is worse
            # than a hang.  A mirror that goes stale *between* this
            # probe and the copy therefore still blocks; the probe is
            # what is bounded, per #435's acceptance criteria.
            reachable = _is_dir_bounded(mp)
            if reachable is None:
                self._record_metadata_skip(
                    repo_id, str(mp),
                    f"mirror did not answer within {_MIRROR_PROBE_TIMEOUT_S:g}s "
                    "(stale or hung mount?)",
                    retired=is_retired, packs_on_discs=n_on_discs,
                )
                continue
            if not reachable:
                self._record_metadata_skip(
                    repo_id, str(mp), "mirror path is not a readable directory",
                    retired=is_retired, packs_on_discs=n_on_discs,
                )
                continue
            dst_repo = meta_root / repo_id
            dst_repo.mkdir(parents=True, exist_ok=True)
            allow: set[str] | None = None
            if (mp / "snapshots").is_dir():
                allow = self._snapshots_on_discs(
                    set_names.get(repo_id) or repo_id, repo_id, mp,
                    password_files.get(repo_id, "the build has no config"),
                    held.get(repo_id) if held is not None else None,
                    retired=is_retired, catalog=src)
            copied: list[str] = []
            for sub in ("config", "keys", "index", "snapshots"):
                s = mp / sub
                d = dst_repo / sub
                if (sub == "snapshots" and allow is not None and s.is_dir()
                        and not d.exists()):
                    # #1176: as on the data discs (#657), the folder is
                    # kept even when no snapshot is on a burned disc yet.
                    d.mkdir()
                    for snap in rustic_files(s):
                        if snap.name in allow:
                            shutil.copy2(str(snap), str(d / snap.name))
                elif s.is_file() and not d.exists():
                    shutil.copy2(str(s), str(d))
                elif s.is_dir() and not d.exists():
                    # #1200: only rustic's own files, as on the data
                    # discs, so a password file kept in keys/ stays off.
                    shutil.copytree(str(s), str(d), ignore=skip_not_rustic)
                if sub == "keys" and s.is_dir() and not _holds_a_key(d):
                    # #1200: the folder is there, with no key rustic
                    # reads; missing_required_contents() fails the build.
                    _logger.warning(
                        "Meta disc: the mirror of repository '%s' (%s) has "
                        "no key file rustic reads in keys/ (one named by a "
                        "64-character id): without one this disc could not "
                        "decrypt that repository.", repo_id, mp,
                    )
                    continue
                if d.exists():
                    copied.append(sub)
            marker = markers.get(repo_id)
            if copied and marker is not None:
                from lcsas.staging.repo_marker import write_repo_marker
                write_repo_marker(dst_repo, marker)
            self._metadata_results.append(
                RepoMetadataResult(
                    repo_id=repo_id,
                    mirror_path=str(mp),
                    bundled=True,
                    parts=tuple(copied),
                    retired=is_retired,
                    packs_on_discs=n_on_discs,
                )
            )

    @staticmethod
    def _read_held_packs(
        conn: sqlite3.Connection, repo_ids: list[str],
    ) -> dict[str, set[str]] | None:
        """#1176: each repository's packs (by pack ID) that are on a
        durable volume, as ``lcsas stage`` reads them for the data discs
        (#657).  None when the catalog cannot say (a hand-rolled catalog
        without the volume tables): then nothing is filtered."""
        import sqlite3

        from lcsas.db.queries import get_archived_pack_ids

        try:
            return {rid: get_archived_pack_ids(conn, rid) for rid in repo_ids}
        except sqlite3.Error:
            return None

    @staticmethod
    def _snapshots_on_discs(
        set_name: str, repo_id: str, mirror: Path, password_file: Path | str,
        held: set[str] | None, *, retired: bool = False,
        catalog: Path | None = None,
    ) -> set[str] | None:
        """#1176: the snapshot IDs of *mirror* whose packs are all in
        *held* (on burned discs), or None when that cannot be worked
        out: then every snapshot is copied, and a warning says why.
        *password_file* is the set's file, or why it has none.

        As ``stage`` (#994): a retired set with no password file is
        copied unfiltered with no warning.  As ``stage`` (#947): a tree
        that cannot be read although its pack is on a burned disc means
        the mirror is damaged, and :class:`MirrorDamageError` stops the
        build, naming the discs that hold each pack (*catalog*)."""
        set_label = (f"'{set_name}'" if set_name == repo_id
                     else f"'{set_name}' ({repo_id})")
        why = ""
        if held is None:
            why = "the catalog does not say which packs are on discs"
        elif isinstance(password_file, str):
            why = password_file
        elif not password_file.is_file():
            why = f"its password_file {password_file} is not a file"
        if why and retired and held is not None:
            _logger.info(
                "Meta disc: every snapshot of retired repository %s is "
                "copied (%s).", set_label, why)
            return None
        if not why:
            from lcsas.packs.snapshot_coverage import snapshot_coverage

            assert held is not None and isinstance(password_file, Path)
            try:
                cov = snapshot_coverage(mirror, password_file, held)
            except Exception as exc:  # noqa: BLE001 - never block a meta disc
                why = (f"its snapshots could not be checked "
                       f"({type(exc).__name__}: {exc})")
            else:
                damaged = cov.unreadable_tree_packs & held
                if damaged:
                    _raise_mirror_damage(set_name, damaged, catalog)
                return set(cov.complete)
        _logger.warning(
            "Meta disc: every snapshot of repository %s is copied, also "
            "any whose packs are on no burned disc yet, because %s.  The "
            "heir's newest data disc may then look older than this disc's "
            "copy (#1176).", set_label, why,
        )
        return None

    def _read_repo_markers(
        self, conn: sqlite3.Connection, repo_ids: list[str],
        join: TableJoin | None = None,
    ) -> dict[str, RepoMarker]:
        """Each catalogued repository's backup set marker (rc6 C1).

        Names: the table name the config *join* gives the repo_id when
        the build has a config, else the catalog name, else the id.  Split: the catalog's
        recorded split, else none; only a catalog with no ``key_escrow``
        table (before schema v9) takes the config's split instead.  A
        hand-rolled catalog with no ``name`` column or no ``key_escrow``
        table still gets a marker (name = id).
        """
        from lcsas.staging.repo_marker import repo_markers

        if join is None and self._config is not None:
            join = self._join(conn)
        config_names = join.config_names() if join is not None else {}
        return repo_markers(
            conn, repo_ids, config=self._config, config_names=config_names,
        )

    def _warn_split_drift(
        self, conn: sqlite3.Connection, join: TableJoin,
    ) -> None:
        """#1160 fork 1: the markers on this disc state each set's
        recorded split, whatever lcsas.toml says.  Where the two disagree
        (split drift), one warning line per active repository, with the
        sentence ``stage`` refuses with.  The build goes on: a META disc
        is never blocked, and its markers follow the record.  Nothing on
        a catalog older than schema v9 (``PasswordStates.drifts``), and
        nothing from a catalog whose ``key_escrow`` cannot be read: the
        markers read it with the same tolerance (``repo_markers``)."""
        import sqlite3

        from lcsas.db.password_state import password_states

        try:
            drifts = password_states(
                conn, self._config, join, tolerate_damage=True,
            ).drifts()
        except sqlite3.DatabaseError as exc:
            _logger.debug("split drift not checked: %s", exc)
            return
        for drift in drifts:
            _logger.warning("WARNING: %s", drift.text)

    @staticmethod
    def _read_retired_repos(conn: sqlite3.Connection) -> set[str]:
        """Repo ids marked retired in the catalog (schema v10+).

        A catalog older than v10 has no ``status`` column at all — and
        this reader is deliberately permissive about catalog vintage, so
        probe for the column rather than letting the query raise.  No
        column means nobody has been retired yet.
        """
        try:
            cols = {
                r[1] for r in conn.execute(
                    "PRAGMA table_info(repositories)"
                ).fetchall()
            }
        except Exception:  # pragma: no cover - malformed catalog
            return set()
        if "status" not in cols:
            return set()
        try:
            return {
                r[0] for r in conn.execute(
                    "SELECT repo_id FROM repositories WHERE status = 'retired'"
                ).fetchall()
            }
        except Exception:  # pragma: no cover - malformed catalog
            return set()

    @staticmethod
    def _read_retired_sets(conn: sqlite3.Connection) -> list[RetiredSet]:
        """The catalog's retired backup sets with their last disc (#992).

        Permissive like the readers above: a catalog older than v10 (no
        ``status`` column), or a hand-rolled one without the volume
        tables, has none.
        """
        from lcsas.db.repos import retired_backup_sets

        if not MetaVolumeBuilder._read_retired_repos(conn):
            return []
        try:
            return retired_backup_sets(conn)
        except Exception:  # pragma: no cover - malformed catalog
            return []

    @staticmethod
    def _read_packs_on_discs(conn: sqlite3.Connection) -> dict[str, int]:
        """Per-repo count of packs that live on a volume which still exists.

        ``volumes.status != 'DESTROYED'`` is the same filter the tier-1 C
        reader applies (see ``TIER1_FROZEN_SURFACE`` in db/schema.py), so
        the key gate and the C reader agree on what "data that
        still exists" means.

        Deliberately NOT filtered on ``packs.is_pruned``: is_pruned is not
        part of the tier-1 frozen surface, so tier-1 will happily restore
        a pruned pack that is still on a disc.  A repo whose only
        on-disc packs are pruned therefore still needs its keys.

        Missing tables yield an empty mapping rather than raising — a
        catalog oddity must never block a meta disc, and hand-rolled
        minimal catalogs (tests, partial legacy catalogs) may carry
        ``repositories`` alone.
        """
        try:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        except Exception:  # pragma: no cover - malformed catalog
            return {}
        if not {"packs", "volume_packs", "volumes"} <= tables:
            return {}
        try:
            return {
                r[0]: r[1] for r in conn.execute(
                    "SELECT p.repo_id, COUNT(DISTINCT p.pack_id) "
                    "FROM packs p "
                    "JOIN volume_packs vp ON vp.pack_id = p.pack_id "
                    "JOIN volumes v ON v.volume_id = vp.volume_id "
                    "WHERE v.status != 'DESTROYED' "
                    "GROUP BY p.repo_id"
                ).fetchall()
            }
        except Exception:  # pragma: no cover - malformed catalog
            return {}

    def _archive_bytes(self) -> int | None:
        """The archive's size when this disc is built, from the catalog
        (#1296): every pack on a disc that still exists, each counted
        once (another location's discs hold the same packs packed
        differently).  The packs are what the restore's pack cache
        copies.  None with no catalog, no pack on a disc, or a catalog
        that cannot say: a catalog oddity must never block a meta disc.
        Not filtered on ``packs.is_pruned``, like
        :meth:`_read_packs_on_discs`: a pruned pack still on a disc is
        still read."""
        if self._catalog_db_path is None:
            return None
        try:
            with read_catalog(Path(self._catalog_db_path)) as conn:
                row = conn.execute(
                    "SELECT COALESCE(SUM(size_bytes), 0) FROM packs "
                    "WHERE pack_id IN ("
                    " SELECT vp.pack_id FROM volume_packs vp"
                    " JOIN volumes v ON v.volume_id = vp.volume_id"
                    " WHERE v.status != 'DESTROYED')"
                ).fetchone()
        except Exception:  # a catalog without the pack tables
            return None
        total = int(row[0]) if row is not None else 0
        return total or None

    def _record_metadata_skip(
        self, repo_id: str, mirror_path: str, detail: str,
        retired: bool = False, packs_on_discs: int = 0,
    ) -> None:
        """Log and record a repository whose metadata was NOT bundled."""
        _logger.warning(
            "Meta disc: NO repository metadata bundled for repo '%s' "
            "(mirror %s): %s — this disc carries no keys for that repository, "
            "so its packs cannot be decrypted from the meta disc alone.",
            repo_id, mirror_path or "<unset>", detail,
        )
        self._metadata_results.append(
            RepoMetadataResult(
                repo_id=repo_id,
                mirror_path=mirror_path,
                bundled=False,
                detail=detail,
                retired=retired,
                packs_on_discs=packs_on_discs,
            )
        )

    @property
    def metadata_results(self) -> list[RepoMetadataResult]:
        """Per-repo outcome of the last ``_bundle_metadata`` run (#435)."""
        return list(self._metadata_results)

    def _require_restore_driver(self, driver: Path) -> None:
        """Fail loud when the recovery/ tree's restore.sh is missing.

        The meta disc has one restore driver, ``recovery/scripts/restore.sh``
        (#689).  The builder used to fall back to a legacy bash driver
        when there was no recovery/ tree; that driver is retired, and a
        meta disc without the recovery/ tree has no tier-1 binaries
        either.  So a build from an install with no recovery/ tree (a
        wheel, or the host-A Docker image, which copies only ``src/``)
        stops here with a clear message instead of burning a disc that
        cannot restore.
        """
        if not self._bundle_recovery_toolchain:
            raise MetaBuildError(
                "bundle_recovery_toolchain=False leaves the meta disc with no "
                "restore driver: recovery/scripts/restore.sh comes from the "
                "recovery/ tree (#689)."
            )
        if driver.is_file():
            return
        raise MetaBuildError(
            f"the restore driver {driver} is missing. A meta disc needs "
            "the recovery/ tree of an LCSAS source checkout: run "
            "`lcsas meta build` from the checkout, or pass "
            "--project-root <checkout>."
        )

    def _require_running_source(self) -> None:
        """Refuse a build whose running ``lcsas`` is not the project's.

        Most of the disc comes from ``project_root`` (``lcsas/src``,
        ``recovery/``), but the tier-3 reader (``python_reader.py``), the
        share combiner and the bundled ``keyshare`` are made from the
        ``lcsas`` package this process imported.  ``--project-root X``
        with an ``lcsas`` installed from another commit put two source
        trees on one disc (#1095), and the stamped build SHA named
        neither for certain.  Without ``project_root`` the root is the
        running code's own tree, so there is nothing to check.  Run the project's own code:
        ``PYTHONPATH=X/src python3 -m lcsas meta build --project-root X``.
        """
        if not self._project_root_given:
            return
        import lcsas

        running = Path(lcsas.__file__).resolve().parent
        expected = (self._project_root / "src" / "lcsas").resolve()
        if running == expected:
            return
        raise MetaBuildError(
            f"the running LCSAS code is {running}, but --project-root is "
            f"{self._project_root}: the disc would mix two source trees "
            "(the tier-3 reader and the share combiner come from the "
            "running code, the rest from the project root). Run the "
            "project's own code: PYTHONPATH="
            f"{self._project_root / 'src'} python3 -m lcsas meta build "
            f"--project-root {self._project_root} ... (#1095)."
        )

    def _build_sha(self) -> str:
        """The short git commit of ``project_root`` ("unknown" outside git).

        It ends in ``-dirty`` when a tracked file that goes on the disc
        differs from that commit (#1223), so a disc never claims to be a
        commit it is not.

        Read from the project root, the tree most of the disc comes from
        (#1095), with git's location variables cleared as
        ``_git_tracked_files`` does.  A project root that is not the top
        of its own checkout (a source tarball unpacked inside some other
        repository) has no commit of its own: "unknown".
        """
        env = {k: v for k, v in os.environ.items()
               if k not in _GIT_LOCATION_VARS}
        try:
            proc = subprocess.run(
                ["git", "-C", str(self._project_root), "rev-parse",
                 "--show-toplevel", "--short", "HEAD"],
                capture_output=True, text=True, timeout=60, check=False,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            return "unknown"
        lines = proc.stdout.split("\n")
        if proc.returncode != 0 or len(lines) < 2 or not lines[1].strip():
            return "unknown"
        if Path(lines[0]).resolve() != self._project_root.resolve():
            return "unknown"
        sha = lines[1].strip()
        try:
            changed = subprocess.run(
                ["git", "-C", str(self._project_root),
                 "-c", "core.fileMode=false", "diff", "--quiet", "HEAD",
                 "--", "recovery", "src", *_DOC_ITEMS],
                capture_output=True, timeout=120, check=False, env=env,
            ).returncode
        except (OSError, subprocess.TimeoutExpired):
            return sha
        return f"{sha}-dirty" if changed == 1 else sha

    def _write_restore_script(self) -> None:
        """Install the meta disc's one restore driver as ``/restore.sh``.

        It is the POSIX-sh driver ``recovery/scripts/restore.sh`` from the
        bundled recovery/ tree, stamped with the build SHA and date.  It
        is Python-free for tiers 1-2 and only touches Python at tier 3
        (LCSAS_ALLOW_PYTHON_TIER).  The copy left in recovery/scripts/
        becomes a two-line redirect to the root one, so the disc holds
        the driver once.  No recovery/ tree is a build error (#689).
        """
        script_path = self._output / "restore.sh"
        new_driver = self._output / "recovery" / "scripts" / "restore.sh"
        self._require_restore_driver(new_driver)
        # Files an older build left behind: the retired drivers (#689).
        for rel in _RETIRED_META_FILES:
            (self._output / rel).unlink(missing_ok=True)
        shutil.copy2(str(new_driver), str(script_path))
        os.chmod(str(script_path), 0o755)
        # Stamp build SHA + date into the restore script placeholders.
        _sha = self._build_sha()
        _build_date = date.today().isoformat()
        _content = script_path.read_text(encoding="utf-8")
        _content = _content.replace("@@BUILD_SHA@@", _sha).replace(
            "@@BUILD_DATE@@", _build_date
        )
        _write_and_sync(script_path, _content)
        # Replace the inner copy with a redirect so heirs (and agents)
        # who navigate into recovery/scripts/ land on the root-level
        # entry, not a silent duplicate.  "$(dirname "$0")/../../restore.sh"
        # resolves to /mnt/restore.sh wherever the disc is mounted.
        _write_and_sync(
            new_driver,
            "#!/bin/sh\n"
            "exec \"$(dirname \"$0\")/../../restore.sh\" \"$@\"\n",
        )
        os.chmod(str(new_driver), 0o755)
        # The recovery/MANIFEST.sha256 row for scripts/restore.sh was
        # written from the source-tree file, but we just replaced that
        # file with the redirect stub above.  Refresh the row so an heir's
        # `sha256sum -c recovery/MANIFEST.sha256` matches the stub on
        # disc instead of reporting a scary MISMATCH on the single most
        # important recovery file (issue #365).
        self._refresh_recovery_manifest_row(new_driver, "./scripts/restore.sh")

    def _refresh_recovery_manifest_row(
        self, on_disc: Path, rel: str, *, add_missing: bool = False
    ) -> None:
        """Update one row of recovery/MANIFEST.sha256 to match a file we
        rewrote after the manifest was generated.

        ``rel`` is the manifest-relative path (e.g. ``./scripts/restore.sh``).
        No-op when the manifest is absent (older builds).  A manifest with
        no such row is left alone, unless ``add_missing`` is set: then the
        row is appended, for a file the builder itself adds under
        recovery/ (``lcsas meta verify --strict`` and the BOOT-07 gate
        reject any file there that has no row).  Keeps every other row
        untouched.
        """
        manifest = self._output / "recovery" / "MANIFEST.sha256"
        if not manifest.is_file():
            return
        new_row = f"{sha256_file(on_disc)}  {rel}"
        out: list[str] = []
        replaced = False
        for line in manifest.read_text(encoding="utf-8").splitlines():
            parts = line.strip().split("  ", 1)
            if len(parts) == 2 and parts[1] == rel:
                out.append(new_row)
                replaced = True
            else:
                out.append(line)
        if not replaced and add_missing:
            out.append(new_row)
            replaced = True
        if replaced:
            _write_and_sync(manifest, "\n".join(out) + "\n")

    def _write_volume_info(self) -> None:
        """Write self-describing metadata for the meta disc."""
        # Determine which optional tools were actually bundled
        tools_bin = self._output / "tools" / "bin"
        bundled_tools = list(_REQUIRED_TOOLS) + ["python3"]
        for tool in _OPTIONAL_TOOLS:
            if (tools_bin / tool).exists():
                bundled_tools.append(tool)
        if (tools_bin / "rustic-static").exists():
            bundled_tools.append("rustic-static")

        # Collect tool versions
        tool_versions = {
            "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        }
        for tool_name in ("rustic", "xorriso", "dvdisaster"):
            tool_path = tools_bin / tool_name
            if tool_path.exists():
                tool_versions[tool_name] = _get_tool_version(tool_path)
        if (tools_bin / "rustic-static").exists():
            tool_versions["rustic-static"] = _get_tool_version(
                tools_bin / "rustic-static"
            )

        built_at = datetime.now(UTC)
        info = {
            "type": "meta",
            "description": "LCSAS meta disc — tools + source for restoring the archive",
            "created_at": built_at.isoformat(),
            "platform": f"linux-{os.uname().machine}",
            "python_version": (
                f"{sys.version_info.major}.{sys.version_info.minor}"
                f".{sys.version_info.micro}"
            ),
            "contents": {
                "tools": bundled_tools,
                "tool_versions": tool_versions,
                "lcsas_source": True,
                "restore_script": "restore.sh",
                # Key name kept for readers of older discs.  Since #689
                # it names the one non-interactive wrapper,
                # recovery/scripts/restore_auto.sh.
                "restore_auto_script": RESTORE_AUTO_SCRIPT_PATH,
                "documentation": True,
            },
            # Tier-3 zstd capability (RST-04).  ``native_zstd`` records
            # whether the build host's ``zstandard`` C extension was bundled
            # (fast path, host-arch/CPython-specific).  ``pure_python_zstd``
            # is always True: the stdlib-only decoder
            # (lcsas.restore._zstd_pure) ships in the LCSAS source and works
            # on every target / CPython minor.
            "zstd_support": {
                "native_zstd": self._native_zstd_bundled,
                "native_zstd_arch": (
                    f"linux-{os.uname().machine}-cp"
                    f"{sys.version_info.major}{sys.version_info.minor}"
                    if self._native_zstd_bundled else None
                ),
                "pure_python_zstd": True,
            },
            # The dvdisaster source archive in tools/src/, or null when it
            # was left off (--allow-no-dvdisaster-source): how `meta verify
            # --strict` tells a lost archive from one never put on (#1223).
            "dvdisaster_source": self._dvdisaster_source,
            # Which catalogued repositories' metadata (keys/, config,
            # index, snapshots) this disc actually carries (#435).  A
            # repo listed under ``not_bundled`` has NO keys here — its
            # packs cannot be decrypted from this disc alone.  Both
            # lists are empty on a no-catalog build, which bundles no
            # repository metadata by design.
            # ``acknowledged`` is true when this disc was built with
            # --allow-missing-metadata (#437): the owner was told a
            # live repo's keys are absent and chose to master it anyway.
            # Recorded here so the *disc* carries that fact — years later
            # a restoring heir can tell an accepted gap from a defect.
            # A not-bundled entry has no mirror path: the building
            # computer's paths stay off discs (#958, #1201); the build's
            # log and summary name it for the owner.
            "repo_metadata": {
                "acknowledged": self._allow_missing_metadata,
                "bundled": [
                    {"repo_id": r.repo_id, "parts": list(r.parts)}
                    for r in self._metadata_results if r.bundled
                ],
                "not_bundled": [
                    {
                        "repo_id": r.repo_id,
                        "reason": r.detail,
                        "retired": r.retired,
                        "packs_on_discs": r.packs_on_discs,
                    }
                    for r in self._metadata_results if not r.bundled
                ],
            },
            "requires": {
                "password": "The backup set's password (typed, or in a password file)",
                "data_isos": "LCSAS data discs or their ISO images",
            },
        }
        info_path = self._output / "volume_info.json"
        with open(info_path, "w", encoding="utf-8") as f:
            json.dump(info, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        _write_and_sync(
            self._output / "VOLUME_INFO.txt", render_meta_volume_info_txt(built_at)
        )

    def _write_start_here(self) -> None:
        """Write START_HERE.txt to the meta disc.

        One renderer serves both build variants (UX-05): the
        production (config) build gets the same per-OS dispatch and
        path-qualified commands as the no-config build, plus the
        survivability fields.  The data-disc generator
        (``HolographicInjector.write_start_here``) is deliberately
        NOT used here — its text points at data-disc-only files
        (RESTORE_INSTRUCTIONS.txt) and carries no runnable command.
        """
        from lcsas.staging.metadata import HolographicInjector

        injector = HolographicInjector(self._output)
        # #1293: the META disc speaks for every data disc, so it warns of
        # 100 GB media when [defaults] or any collection uses it.
        injector.write_disc_care(self._config)
        if self._config is not None:
            _write_and_sync(self._output / "PASSWORD_INFO.txt",
                            self._render_meta_password_info(self._config))
            # #966: the META disc has START_HERE.txt, not a data
            # disc's RESTORE_INSTRUCTIONS.txt.
            # #1032 Q7a: and it lists no backup set.
            injector.write_config_summary(self._config,
                                          restore_doc="START_HERE.txt",
                                          list_sets=False)
        text = self._render_meta_start_here(self._config)
        _write_and_sync(self._output / "START_HERE.txt", text)

    @staticmethod
    def _render_meta_password_info(config: LCSASConfig) -> str:
        """Render the meta disc's PASSWORD_INFO.txt text (#1032 Q7a).

        Nothing here depends on the backup sets or their splits: the
        page points at the highest-numbered data disc's PASSWORD_INFO.txt
        (``HolographicInjector.write_key_info``), which lists each set,
        its password and its split, with the by-hand share-card steps.
        A set added or split after this disc was made is on that page,
        so a META disc is rebuilt only for a new LCSAS version.  What
        stays is archive-wide: where the owner keeps the password.
        """
        from lcsas.config.owner_text import OwnerText
        from lcsas.staging.metadata import wrap_text

        lines = [
            "PASSWORD INFORMATION",
            "====================",
            "",
            "Use the highest-numbered data disc you have: it knows every",
            "backup set.  PASSWORD_INFO.txt at the top of that disc lists",
            "each backup set and which password opens it.  When a",
            "password is split into share cards, it says how many cards",
            "rebuild it, and it has the steps to rebuild it by hand (the",
            "restore asks for the cards itself).",
            "",
            "This disc does not list the backup sets or their passwords:",
            "a backup set added after it was made would be missing.",
            "",
        ]
        hint = OwnerText.of(config).password_hints
        if hint:
            lines += [
                "WHERE TO FIND THE PASSWORD(S)",
                "-----------------------------",
                *wrap_text(hint, ""),
                "",
            ]
        lines += [
            "ABOUT THE PASSWORD AND THESE DISCS",
            "----------------------------------",
            "Your password is NOT written on any disc.  The discs DO",
            "carry password-locked key files — that is what your",
            "password opens.  Anyone who holds a disc can try password",
            "guesses against it forever, so the password must be long",
            "and random.  See source/docs/DISC_CONFIDENTIALITY.md on",
            "this disc for the full stolen-disc threat model.",
            "",
        ]
        return "\n".join(lines)

    def _render_meta_start_here(self, config: LCSASConfig | None) -> str:
        """Render the meta disc's START_HERE.txt text (UX-05).

        The document always carries the per-OS dispatch (Windows /
        macOS / Linux) with mount-path-qualified commands and the
        honest no-OS routing (UX-03).  When *config* is given, the
        survivability fields (owner, description, password-storage hints,
        technical contact) are merged in.

        #1001: one start command per system, the estate card's (no
        flag: the script asks for the folder); what the restore will
        ask, in its order.
        #1032 Q7a: no backup set, password or split is named here.
        The page points at the highest-numbered data disc's
        START_HERE.txt and PASSWORD_INFO.txt, so a set added or split
        later never makes this disc out of date.
        Every file the text references must exist on the meta disc
        (guarded by tests/unit/test_meta_builder.py), except the two
        files of the pointer, which are on the data disc it names.
        """
        from lcsas.config.owner_text import OwnerText
        from lcsas.staging.metadata import wrap_text

        def wrapped(text: str, indent: str, first: str | None = None) -> str:
            """The owner's *text*, wrapped to the page (#1010 pre-tag: a
            long contact or list of sets ran past it)."""
            return "".join(f"{line}\n" for line in wrap_text(
                text, indent, first=first, width=_START_HERE_TEXT_WIDTH))

        # The meta disc is always labelled LCSAS_META, whatever the archive's
        # label_prefix (#588): the estate card and every heir doc name that
        # label, and docs/workflows/meta-disc.md masters it with -V LCSAS_META.
        label = "LCSAS_META"

        # No LCSAS disc is bootable (the live-boot path was dropped per
        # BOOT-01/BOOT-07), so the no-OS route must never claim the disc
        # boots (UX-03): heirs get the borrow-a-computer + live-USB
        # routing that works today.
        no_os_block = """\
  >>> No working computer at all <<<
       These discs are NOT bootable, but they do NOT require
       a special computer.  Use any other computer — a
       friend's, a library's, or a cheap second-hand laptop.
       Windows, macOS and Linux all work (pick your section
       above).
       If a computer has no operating system at all, ask a
       helper to make a "live Linux USB stick" (free; search
       for "create Ubuntu live USB"), start the computer
       from it, then follow the macOS/Linux steps above.
       (See recovery/docs/BOOT.txt for the steps.)
"""

        about_block = ""
        key_hints_block = ""
        contact_block = ""
        # #1296: the free space a restore takes: the pack cache grows
        # toward the whole archive's size, on top of the restored files.
        # The size is the catalog's at build time: an estimate, since
        # discs added later make it grow.
        archive_bytes = self._archive_bytes()
        if archive_bytes is None:
            size_block = "    Typical archives are 10 GB to several TB.\n"
        else:
            size_block = (
                "    When this disc was made, the archive was about\n"
                f"    {about_size(archive_bytes)}; more if discs were added "
                "since.\n")
        if config is not None:
            owner_text = OwnerText.of(config)
            owner = (owner_text.archive_owner
                     or "the person who created this archive")
            description = owner_text.archive_description or (
                "digital files backed up using LCSAS"
            )
            about_block = (
                "WHOSE FILES ARE THESE?\n"
                "\n"
                "  These discs hold backup copies of digital files\n"
                + wrapped(f"created by {owner}.", "  ")
                + "\n"
                + wrapped(description, "  ", first="  Contents: ")
                + "\n"
            )
            # #1154: never a placeholder hint (EDIT ME, the example).
            if owner_text.password_hints:
                hints = wrapped("\n".join(
                    line.strip()
                    for line in owner_text.password_hints.strip().splitlines()
                ), "      ")
                key_hints_block = f"    Where to find the password:\n{hints}"
            if owner_text.technical_contact:
                contact_block = (
                    "  The archive owner suggested this technical contact:\n"
                    + wrapped(owner_text.technical_contact, "      ")
                    + "\n"
                )

        return f"""\
╔══════════════════════════════════════════════════════════╗
║                        START HERE                        ║
╚══════════════════════════════════════════════════════════╝

This is the LCSAS META disc — it contains everything needed
to restore the files on the LCSAS archive discs.

{about_block}╔══ Pick the section for your operating system ═══════════╗

  >>> Windows 10 or 11 <<<
       Open this disc in File Explorer and double-click
       restore.bat
       Do not click inside its black window: a click pauses
       the restore (the title starts with "Select").  Press
       Esc to let it go on.
       (See recovery/docs/RESTORE_WINDOWS.txt for details.)

  >>> macOS <<<
       Open Terminal, then run:
           sh /Volumes/{label}/restore.sh
       (See recovery/docs/RESTORE.txt for details.)

  >>> Linux <<<
       Open a terminal, then run:
           sh /media/$USER/{label}/restore.sh
       If the disc does not open by itself, type
           sudo mount /dev/sr0 /mnt
       and then use /mnt in place of /media/$USER/{label}
       in every command on this page.
       (See recovery/docs/RESTORE.txt for details.)

{no_os_block}
╚══════════════════════════════════════════════════════════╝

WHAT THE RESTORE WILL ASK YOU

  1. Your NEWEST data disc: take this disc out and put that one
     in (the latest year in its label, then the highest number).
     Discs from two locations: read "WHICH DISC DO I START WITH?"
     in recovery/docs/RESTORE.txt first (on Windows, "THE NEWEST
     DATA DISC FIRST" in recovery/docs/RESTORE_WINDOWS.txt).
     If it says that disc may be an older one, see "A WRONG OR
     MIXED-UP DISC" in recovery/docs/RESTORE.txt (on Windows, the
     end of "MORE THAN ONE BACKUP SET" in
     recovery/docs/RESTORE_WINDOWS.txt).
  2. Which backup set, when the discs hold more than one.
  3. The folder to restore into (ENTER takes the one it offers).
  4. The password, or the share cards when the password is
     split.  On macOS and Linux nothing shows on the screen
     while you type a password: that is normal.
  5. Each further data disc, by its label.  If you do not have
     a disc, type S and ENTER: the files on it are left out.
  6. Whether to restore another backup set, when the discs hold
     more than one.
  After "Restore complete", the number of files restored and the
  folder they are in, it is done when it says "The restore is
  finished." (the same line says when the disc can come out).

IF THE COMPUTER REFUSES TO RUN IT

  The files on this disc are fine: a safety setting on the
  computer is in the way.  Copy the disc to your home folder
  and run the copy instead (it needs about 1 GB of space;
  delete ~/lcsas-meta when the restore has finished).

  macOS says "cannot be opened because the developer cannot
  be verified", or the restore stops with "Killed":
      cp -R /Volumes/{label} ~/lcsas-meta
      xattr -dr com.apple.quarantine ~/lcsas-meta
      sh ~/lcsas-meta/restore.sh

  Linux says "Permission denied", says "the recovery programs
  are on this disc, but this computer will not run them", or
  falls back to the slow Python tier (tier 3).  That happens
  when the files sit on a USB stick or another place that may
  not run programs:
      cp -R /media/$USER/{label} ~/lcsas-meta
      chmod -R u+x ~/lcsas-meta/recovery/bin
      sh ~/lcsas-meta/restore.sh

WHAT YOU NEED

  * The password for the backup set you want to restore (the
    owner should have written it down separately from the
    discs).
{key_hints_block}  * Your data discs.  Use the highest-numbered data disc you
    have: it knows every backup set.  START_HERE.txt at the top
    of that disc names the backup sets.  PASSWORD_INFO.txt
    beside it says which password opens each one and, for a
    password split into share cards, how to rebuild it by hand.
    This disc does not list them: a backup set added after it
    was made would be missing.
  * Enough free disk space on your computer: about the size of
    the whole archive (the restore keeps a copy of what it reads
    from the discs), plus the size of the files you restore.
{size_block}  * A USB Blu-ray reader (or any optical drive that can read
    the disc format used by this archive).  100 GB discs (BDXL,
    M-DISC 100) need a drive that says it reads BDXL: many
    Blu-ray drives do not.

IF A DISC WILL NOT READ

  A scratched or damaged disc can often be repaired: every
  disc carries extra repair data.  See "REPAIRING A DAMAGED
  DISC" in recovery/docs/RESTORE.txt (on Windows, "A DISC IS
  MISSING OR WILL NOT READ" in recovery/docs/RESTORE_WINDOWS.txt).

WHAT HAPPENS IF YOU LOSE THE PASSWORD

  The data cannot be restored.  This is by design — only the
  password unlocks the encryption.  There is no back door, no
  spare copy of the password held anywhere, and no company or
  service can unlock it for you.

INHERITED A WHOLE STACK OF DISCS?

  Look at the disc labels.  At least one of them will be
  labelled {label} (or similar): a META disc like this one.
  Start with it.  If there are several, use the newest one
  that was kept with these data discs; if that one fails, use
  the one burned closest in date to the data discs.  The
  restore first asks for your newest data disc: the latest
  year in its label, then the highest number (the full label
  is printed on the disc).  It knows the
  newest backups, unless the discs kept at its location were
  behind when it was made: with discs from two locations,
  take the highest-numbered disc of each (see item 1 of WHAT
  THE RESTORE WILL ASK YOU).  After that the restore tells you
  which data disc to insert next.

NEED HELP?

{contact_block}  Take all the discs plus the password to any computer
  professional.  Any system administrator or IT professional
  should be able to follow the instructions in
  recovery/docs/RESTORE.txt.

  The full source code is in recovery/src/, so a sufficiently
  motivated future implementer can rebuild the tooling from
  scratch even if every prebuilt binary on the disc has gone
  unusable.

  source/ (project files and documentation) is not needed for a restore.
"""
