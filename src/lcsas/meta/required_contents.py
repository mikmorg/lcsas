"""Required-contents contract for the meta disc (RST-05).

The meta disc carries per-target tier-1 binaries
(``lcsas-restore``), the upstream ``rustic-static`` hedge, bundled
CPython trees, the share combiner, and the restore scripts an heir
double-clicks.  Historically every per-target artifact was treated as
*optional* — a missing binary was a silent ``continue``, and
``_regenerate_recovery_manifest`` then rebuilt the manifest from whatever
happened to be present, so ``lcsas meta verify`` validated an incomplete
bundle as PASS.  An owner could burn a meta disc missing the
Windows / macOS / aarch64 binaries with zero failing gate.

This module is the single source of truth for *what a complete
meta disc must contain*.  It is imported by:

* ``meta/builder.py`` — the ``_bundle_tier1_binaries`` target map, and
  the post-build completeness gate (``cmd_meta_build --require-complete``).
* ``cli/main.py`` — ``cmd_meta_verify`` runs the same existence check so
  verify catches both "never bundled" and "manifest self-referentially
  regenerated".
* ``tests/recovery_hardening/test_meta_bundling_completeness.py`` — drives
  its per-target assertions from ``required_meta_paths`` so the test and
  the builder cannot drift.

The contract reflects the 2026-06 required-contents agreement: all six
approved rust triples (``docs/history/CROSS_PLATFORM_META_RFC.md`` §6 Q6)
plus the root-level restore artifacts.  Older meta discs that predate this contract
will (correctly) report ABSENT for targets they never shipped — that is
the desired honest signal, not a false alarm.

Two levels (issue #367):

* **Required** (``required_meta_paths`` + per-repository
  ``metadata/<repo>/keys``) — restore-BLOCKING.  Missing any of these fails
  ``--require-complete``.
* **Recommended** (``recommended_meta_paths``: stock restic tier-2b hedge,
  lcsas-shares) — WARNS but does not fail: a disc with tier 1 + tier 3
  still allows a restore, and stock restic is legitimately absent when the
  upstream cache is empty.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

# The six approved rust triples — single source of truth.  Mirrored into
# `_bundle_tier1_binaries.tier1_map` (which also carries the short-arch
# directory + exe name) and the recovery-hardening test.
APPROVED_TARGETS: tuple[str, ...] = (
    "x86_64-unknown-linux-musl",
    "aarch64-unknown-linux-musl",
    "armv7-unknown-linux-gnueabihf",
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
    "x86_64-pc-windows-gnu",
)

# Windows targets carry .exe suffixes; everything else is bare.
_WINDOWS_TARGETS = frozenset({"x86_64-pc-windows-gnu"})

# The package combine_shares.py imports, beside it at the disc root (#1224).
KEYSHARE_PATHS: tuple[str, ...] = tuple(
    f"keyshare/{name}" for name in (
        "__init__.py", "cards.py", "codec.py", "slip39.py", "wordlist.py",
        "wordlist.txt",
    )
)

# Root-level artifacts every complete meta disc must carry.  These live
# outside recovery/ (so the recovery/ manifest never covers them; the
# disc root's MANIFEST.sha256 does, #1074) but are load-bearing for the
# restore flow an heir actually uses.
#
# The root restore.sh is the driver the heir runs.  The build copies it
# from recovery/scripts/restore.sh and leaves a two-line redirect in its
# place, so the recovery/ copy proves nothing about the root one: a lost
# or truncated root restore.sh passed this check until #1074 listed it.
#
# Deliberately NOT required: recovery/scripts/restore_auto.sh (automation
# only; no heir restore depends on it, so a disc without it is not
# incomplete), nor VOLUME_INFO.txt, which only describes the disc.
_ROOT_ARTIFACTS: tuple[str, ...] = (
    "python_reader.py",
    "combine_shares.py",
    "START_HERE.txt",
    "restore.sh",
    "recovery/scripts/restore.sh",
    "restore.bat",
    *KEYSHARE_PATHS,
)


def has_older_keyshare(disc_root: Path) -> bool:
    """Is this a disc from before #1224, whose combine_shares.py finds
    ``keyshare`` under ``tools/lib/python3.X/``?  Such a disc restores,
    so ``meta verify`` does not ask it for ``keyshare/`` at the root."""
    return any(disc_root.glob("tools/lib/python*/keyshare/wordlist.txt"))


def _tier1_exe(target: str) -> str:
    return "lcsas-restore.exe" if target in _WINDOWS_TARGETS else "lcsas-restore"


def _rustic_name(target: str) -> str:
    return "rustic-static.exe" if target in _WINDOWS_TARGETS else "rustic-static"


def _ecc_name(target: str) -> str:
    # FMT-01: the in-house RS03 ECC verify/repair tool, bundled per
    # target so the heir-facing "scratched disc" repair path
    # (restore.sh --check-disc → lcsas-ecc) works off the meta disc with
    # no externally-installed dvdisaster.  Required, not optional.
    return "lcsas-ecc.exe" if target in _WINDOWS_TARGETS else "lcsas-ecc"


def tier1_binary_paths(target: str) -> list[str]:
    """The tier-1 binaries of one target, relative to the disc root:
    ``lcsas-restore``, ``lcsas-ecc`` and ``lcsas-shares`` (``.exe`` on
    Windows) under ``recovery/bin/<target>/``.  ``meta verify --strict``
    checks each one's format and machine (#1074)."""
    return [
        f"recovery/bin/{target}/{name}"
        for name in (_tier1_exe(target), _ecc_name(target),
                     _keyshare_name(target))
    ]


def python_tree_marker(target: str) -> str:
    """Relative path proving the bundled CPython tree for ``target`` is real.

    python-build-standalone extracts a ``bin/python3`` on Linux/macOS and
    a top-level ``python.exe`` on Windows; the bundler copies the whole
    tree under ``recovery/bin/<target>/python/`` either way.
    """
    base = f"recovery/bin/{target}/python"
    if target in _WINDOWS_TARGETS:
        return f"{base}/python.exe"
    return f"{base}/bin/python3"


# The Linux CPython builds (python-build-standalone, *-linux-musl) are
# dynamically linked against musl's loader, /lib/ld-musl-<arch>.so.1,
# which glibc hosts lack (#714).  The disc carries that loader next to
# the interpreter; restore.sh runs the interpreter through it when it
# cannot start on its own.  Pinned in recovery/UPSTREAM.sha256 (musl/).
# The armv7 build is a glibc (gnueabihf) one and needs none.
MUSL_LOADER_ARCH: dict[str, str] = {
    "x86_64-unknown-linux-musl": "x86_64",
    "aarch64-unknown-linux-musl": "aarch64",
}


def musl_loader_name(target: str) -> str | None:
    """The musl loader's file name for ``target``, or None if it needs none."""
    arch = MUSL_LOADER_ARCH.get(target)
    return f"ld-musl-{arch}.so.1" if arch else None


def musl_loader_path(target: str) -> str | None:
    """Relative path of the bundled musl loader for ``target`` (or None)."""
    name = musl_loader_name(target)
    if name is None:
        return None
    return f"recovery/bin/{target}/python/lib/{name}"


def required_target_paths(target: str) -> list[str]:
    """Relative paths a complete meta disc must contain for one target."""
    paths = [
        f"recovery/bin/{target}/{_tier1_exe(target)}",
        f"recovery/bin/{target}/{_rustic_name(target)}",
        f"recovery/bin/{target}/{_ecc_name(target)}",
        python_tree_marker(target),
    ]
    loader = musl_loader_path(target)
    if loader is not None:
        paths.append(loader)
    return paths


def required_meta_paths() -> list[str]:
    """Every relative path a complete meta disc must contain.

    Ordered targets-first (grouped per triple), then root artifacts, so
    callers can report missing items grouped by target.
    """
    paths: list[str] = []
    for target in APPROVED_TARGETS:
        paths.extend(required_target_paths(target))
    paths.extend(_ROOT_ARTIFACTS)
    return paths


def _restic_name(target: str) -> str:
    return "restic.exe" if target in _WINDOWS_TARGETS else "restic"


def _keyshare_name(target: str) -> str:
    return "lcsas-shares.exe" if target in _WINDOWS_TARGETS else "lcsas-shares"


def recommended_target_paths(target: str) -> list[str]:
    """Relative paths a complete meta disc is RECOMMENDED to bundle for
    one target (issue #367).

    Unlike ``required_target_paths`` these are hedges, not restore-blockers:
    a disc with the tier-1 ``lcsas-restore`` and the tier-3 CPython path
    still allows a full restore without them, so their absence WARNS rather than
    fails the completeness gate.

    * stock ``restic`` — the tier-2b "standard tools" hedge, sourced from the
      upstream cache (``recovery/UPSTREAM.sha256``), so it is legitimately
      absent on a build whose upstream cache is empty.
    * ``lcsas-shares`` — the SLIP-0039 combiner, only needed to rebuild
      a password that was split into K-of-N shares.
    """
    return [
        f"recovery/bin/{target}/{_restic_name(target)}",
        f"recovery/bin/{target}/{_keyshare_name(target)}",
    ]


def recommended_meta_paths() -> list[str]:
    """Every relative path a complete meta disc is recommended to bundle.

    Absence WARNS but does not fail ``--require-complete`` (see
    ``recommended_target_paths``).
    """
    paths: list[str] = []
    for target in APPROVED_TARGETS:
        paths.extend(recommended_target_paths(target))
    return paths


def is_per_repo_keys_gap(path: str) -> bool:
    """True if ``path`` names a per-repository ``metadata/<repo>/keys`` entry.

    ``MetaVolumeBuilder.missing_required_contents()`` appends these
    (issue #367) when a bundled repository's metadata carries no ``keys/``
    subtree — a survivability gap distinct from the rest of that list
    (missing per-target binaries / root restore artifacts). Issue #443:
    ``cmd_meta_build`` uses this predicate to route the two kinds of gap
    to different overrides — ``--allow-incomplete`` for everything else,
    ``--allow-missing-metadata`` for this one, matching the #437 key gate
    it shares its failure mode with ("this meta disc cannot decrypt
    repository X").

    Matched precisely rather than by substring: exactly three path
    segments, ``metadata`` / ``<repo>`` / ``keys`` — a repository ID cannot
    itself contain ``/`` in practice, but this stays exact rather than
    relying on that.
    """
    parts = path.split("/")
    return (
        len(parts) == 3
        and parts[0] == "metadata"
        and parts[1] != ""
        and parts[2] == "keys"
    )


# Human-facing note printed by both gates so the owner understands an
# ABSENT verdict against an older disc is expected, not a defect.
VINTAGE_NOTE = (
    "this check reflects the 2026-06 required-contents contract; older "
    "discs may predate it."
)
