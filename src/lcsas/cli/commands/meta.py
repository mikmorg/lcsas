"""``lcsas meta``: build, verify."""

from __future__ import annotations

import argparse
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.cli.common import (
    _load_config_opt,
    _missing_catalog_hint,
    _resolve_db_path,
)
from lcsas.exceptions import CatalogError
from lcsas.log import get_logger

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig

logger = get_logger()


def _meta_build_catalog(
    args: argparse.Namespace, config: LCSASConfig | None,
) -> Path | None:
    """The catalog whose repositories' metadata goes on the META disc.

    None with no config and no ``--catalog``: the generic META disc of a
    release.  A catalog that is named and not there is refused (#1221):
    the build left the repositories' keys off the disc and said nothing.
    """
    if config is None and not args.db:
        return None
    db_path = _resolve_db_path(args, config)
    if not db_path.is_file():
        raise CatalogError(
            f"No catalog at {db_path}. Nothing was built.",
            recovery_hint=_missing_catalog_hint(db_path),
        )
    return db_path


def cmd_meta_build(args: argparse.Namespace) -> int:
    """Build a self-contained meta disc with all the recovery tools."""
    from lcsas.meta.builder import MetaBuildError, MetaVolumeBuilder

    # Config for the survivability fields (START_HERE.txt,
    # PASSWORD_INFO.txt).  #1221: a config that is named or found and does
    # not load stops the build, as it stops every other command: a warning
    # scrolled past, and the disc came out with no owner text and no keys.
    config = _load_config_opt(args)
    if config is not None:
        # #1009, #1154: START_HERE.txt prints the owner text; a meta disc
        # burned with the template's EDIT ME keeps it.  With no password
        # hint at all, the page says nothing about where the password is.
        from lcsas.config.owner_text import PrintedOn, require_owner_text
        require_owner_text(config, PrintedOn.META_DISC)
        # #1200: the build copies from every mirror onto the disc.
        from lcsas.config.settings import refuse_password_files_in_mirrors
        refuse_password_files_in_mirrors(config, "meta build")
    db_path = _meta_build_catalog(args, config)

    output = args.output.resolve()
    # #1223: refuse what would stop the image before the build starts.
    iso: Path | None = getattr(args, "iso", None)
    if iso is not None:
        from lcsas.burn import tool_versions
        from lcsas.ecc.dvdisaster import SubprocessDVDisasterRunner
        from lcsas.iso.xorriso import SubprocessXorrisoRunner
        from lcsas.meta.image import image_path_problem

        iso = iso.resolve()
        problem = image_path_problem(iso, output)
        if problem is not None:
            logger.error("%s. Nothing was built.", problem)
            return 1
        tool_versions.check_tool_versions(
            SubprocessXorrisoRunner(), SubprocessDVDisasterRunner(),
            apply_ecc=True)

    builder = MetaVolumeBuilder(
        output_dir=output,
        project_root=args.project_root,
        config=config,
        catalog_db_path=db_path,
        allow_no_dvdisaster_source=getattr(
            args, "allow_no_dvdisaster_source", False
        ),
        allow_missing_metadata=getattr(
            args, "allow_missing_metadata", False
        ),
    )

    # #1223: the committed tier-1 programs are the ones bin-parity rebuilt
    # and compared.  Refuse a changed one before anything is written.
    changed = builder.changed_tier1_binaries()
    if changed:
        names = ", ".join(changed)
        if getattr(args, "allow_incomplete", False):
            logger.warning(
                "%d file(s) in recovery/bin/ differ from the last commit "
                "and go on this meta disc, because --allow-incomplete was "
                "given: %s", len(changed), names,
            )
        else:
            logger.error(
                "%d file(s) in recovery/bin/ differ from the last commit: "
                "%s. A meta disc carries the committed programs, which a "
                "gate rebuilds and compares. Put them back with 'git "
                "checkout HEAD -- recovery/bin', or commit the new ones "
                "from the bin-parity artifact. --allow-incomplete builds a "
                "disc for development with them. Nothing was written.",
                len(changed), names,
            )
            return 1

    logger.info(f"Building meta disc in {output} ...")
    try:
        builder.build()
    except FileNotFoundError as e:
        logger.error(f"{e}")
        return 1
    except MetaBuildError as e:
        logger.error(f"{e}")
        return 1

    # Issue #562: name at build time the files that `meta verify --strict`
    # would report as EXTRA, so a stray file shows here instead of only
    # when (and if) the owner runs a strict verify.  A warning, not a
    # failure: the disc can still restore.
    unlisted = builder.unlisted_recovery_files()
    if unlisted:
        shown = ", ".join(unlisted[:10])
        if len(unlisted) > 10:
            shown += f", and {len(unlisted) - 10} more"
        logger.warning(
            "The meta disc's recovery/ holds %d file(s) that "
            "recovery/MANIFEST.sha256 does not list, so `lcsas meta verify "
            "--strict` will fail: %s. The manifest is computed from the "
            "files in recovery/, so a build step wrote these after it; "
            "please report this as a bug.",
            len(unlisted), shown,
        )

    # RST-05: required-contents completeness gate (default ON).  A
    # meta disc missing per-target binaries or root restore artifacts
    # is incomplete; fail loud unless --allow-incomplete.
    #
    # Issue #443: the per-repo metadata/<repo>/keys entries (#367) are
    # split out of that gate. "--allow-incomplete" means "dev build
    # lacking per-target binaries" — habitual, and lives in build
    # scripts. A missing repo key is the SAME survivability gap #437
    # already gates behind --allow-missing-metadata (mirror unreachable
    # at build time); it must not be silenced by the dev-build flag just
    # because this time the mirror *was* reachable but had no keys/.
    # So: group 1 (the per-repo keys entries) answers only to
    # --allow-missing-metadata; group 2 (everything else) keeps today's
    # --allow-incomplete behaviour unchanged.
    missing = builder.missing_required_contents()
    if missing:
        from lcsas.meta.required_contents import is_per_repo_keys_gap
        keys_missing = [m for m in missing if is_per_repo_keys_gap(m)]
        other_missing = [m for m in missing if not is_per_repo_keys_gap(m)]
        gate_failed = False
        refused: list[str] = []

        if other_missing:
            if getattr(args, "allow_incomplete", False):
                logger.warning(
                    "Meta disc is INCOMPLETE (%d required artifact(s) "
                    "missing) — building anyway because --allow-incomplete "
                    "was given. Missing: %s",
                    len(other_missing), ", ".join(other_missing),
                )
            else:
                from lcsas.meta.required_contents import APPROVED_TARGETS
                logger.error(
                    "Meta disc is INCOMPLETE — %d required artifact(s) "
                    "missing:", len(other_missing),
                )
                for target in APPROVED_TARGETS:
                    prefix = f"recovery/bin/{target}/"
                    target_missing = [
                        m[len(prefix):] if m.startswith(prefix) else m
                        for m in other_missing
                        if m.startswith(prefix)
                        or m == f"recovery/bin/{target}/python"
                    ]
                    if target_missing:
                        logger.error(
                            "  [%s] %s", target, ", ".join(target_missing)
                        )
                root_missing = [
                    m for m in other_missing
                    if not m.startswith("recovery/bin/")
                ]
                if root_missing:
                    logger.error("  [root] %s", ", ".join(root_missing))
                logger.error(
                    "Fetch the upstream programs (sh recovery/scripts/"
                    "fetch_upstream.sh); the lcsas-* programs are committed "
                    "in recovery/bin/, so one that is missing means an "
                    "incomplete checkout. Or pass --allow-incomplete for a "
                    "dev build."
                )
                gate_failed = True
                refused.append(
                    f"INCOMPLETE: {len(other_missing)} required artifact(s) "
                    f"missing: {', '.join(other_missing)}"
                )

        if keys_missing:
            repo_ids = sorted(
                m[len("metadata/"):-len("/keys")] for m in keys_missing
            )
            if getattr(args, "allow_missing_metadata", False):
                logger.warning(
                    "ACKNOWLEDGED: %d repository(ies) bundled onto this meta disc "
                    "have NO keys/ in their metadata — building anyway "
                    "because --allow-missing-metadata was given. This disc "
                    "CANNOT decrypt: %s",
                    len(keys_missing), ", ".join(repo_ids),
                )
                logger.warning(
                    "Recorded on the disc as repo_metadata.acknowledged in "
                    "volume_info.json."
                )
            else:
                logger.error(
                    "Meta disc is missing metadata/<repo>/keys for %d "
                    "repository(ies) — this meta disc could not decrypt them: %s",
                    len(keys_missing), ", ".join(repo_ids),
                )
                logger.error(
                    "--allow-incomplete does NOT cover this — a missing "
                    "repo key is a survivability gap, not a dev-build "
                    "hedge. Resolve this in one of two ways:"
                )
                logger.error(
                    "  1. Mount/repair the mirror so its keys/ subtree is "
                    "present and holds the repository's key files (named "
                    "by a 64-character id), then rebuild — the fix that "
                    "actually makes the disc restorable."
                )
                logger.error(
                    "  2. `--allow-missing-metadata` to accept the gap for "
                    "this build; the acknowledgement is recorded on the "
                    "disc."
                )
                gate_failed = True
                refused.append(
                    "No metadata/<repo>/keys for: " + ", ".join(repo_ids)
                )

        if gate_failed:
            # #1223: the tree looks finished (build() removed the marker
            # and wrote both manifests); mark it refused, for meta verify.
            builder.refuse("\n".join(refused))
            return 1

    # Issue #367: recommended-contents advisory (WARN only).  A meta disc
    # missing the tier-2b restic hedge or lcsas-shares can still
    # restore via tier 1 + tier 3, so warn rather than fail — and stock
    # restic comes from the upstream cache, so it is legitimately absent on
    # a cold-cache build.
    recommended_missing = builder.missing_recommended_contents()
    if recommended_missing:
        logger.warning(
            "Meta disc is missing %d RECOMMENDED artifact(s) (it can still "
            "restore without them — stock restic tier-2b hedge and/or "
            "lcsas-shares): %s",
            len(recommended_missing), ", ".join(recommended_missing),
        )

    # Issue #435: state which repos' Rustic keys this disc carries.  An
    # unreachable mirror is skipped by design (a stale catalog row must
    # not block a meta disc) — but shipping a meta disc that cannot
    # decrypt a repository has to be a decision the owner sees, not an
    # accident discovered during a restore.
    results = builder.metadata_results
    if results:
        bundled = [r for r in results if r.bundled]
        skipped = [r for r in results if not r.bundled]
        logger.info(
            "Repository metadata bundled for %d of %d catalogued repository(ies): %s",
            len(bundled), len(results),
            ", ".join(r.repo_id for r in bundled) or "(none)",
        )
        if skipped:
            logger.warning(
                "%d repository(ies) have NO keys on this meta disc: %s — their "
                "packs cannot be decrypted from this disc alone. Mount the "
                "mirror(s) and rebuild if that is not what you want.",
                len(skipped), ", ".join(r.repo_id for r in skipped),
            )

        # Issue #437: the key gate.  Reporting alone (#436) still lets a
        # build script that only checks the exit code master and burn a
        # disc that cannot decrypt a repository's packs.  Fail the build —
        # but ONLY for a gap that is genuinely a survivability defect:
        #
        #   * has packs on a volume that still exists  (data is out there
        #     right now that needs these keys), AND
        #   * is not retired  (the owner has not said the mirror is
        #     gone for good — `lcsas repo retire`), AND
        #   * got no keys bundled.
        #
        # Everything else keeps #436's behaviour exactly: report, exit 0.
        # That includes an empty repo, a freshly-registered repo, a
        # retired repo, and — load-bearing — a build with no catalog at
        # all, which bundles zero repos by design and is a supported,
        # tested configuration.  A rule that failed 2-of-3 repos while
        # passing 0-of-3 is the incoherence #437 exists to avoid.
        gaps = [
            r for r in skipped
            if not r.retired and r.packs_on_discs > 0
        ]
        if gaps:
            if getattr(args, "allow_missing_metadata", False):
                logger.warning(
                    "ACKNOWLEDGED: %d repository(ies) with packs on discs have NO "
                    "keys on this meta disc — building anyway because "
                    "--allow-missing-metadata was given. This disc CANNOT "
                    "decrypt: %s",
                    len(gaps),
                    ", ".join(
                        f"{r.repo_id} ({r.packs_on_discs} pack(s) on discs)"
                        for r in gaps
                    ),
                )
                logger.warning(
                    "Recorded on the disc as repo_metadata.acknowledged in "
                    "volume_info.json."
                )
            else:
                logger.error(
                    "Meta disc carries NO Rustic keys for %d repository(ies) whose "
                    "packs are on discs that still exist — this meta disc "
                    "could not decrypt them:", len(gaps),
                )
                for r in gaps:
                    logger.error(
                        "  %s — %d pack(s) on discs; mirror %s: %s",
                        r.repo_id, r.packs_on_discs,
                        r.mirror_path or "<unset>", r.detail,
                    )
                logger.error("Resolve this in one of three ways:")
                logger.error(
                    "  1. Mount the mirror(s) above and rebuild — the fix "
                    "that actually makes the disc restorable."
                )
                logger.error(
                    "  2. `lcsas repo retire <repo>` if a mirror is gone "
                    "for good. Reversible, and it keeps the repo's pack and "
                    "snapshot history (`repo remove` refuses a repository "
                    "with packs on burned discs). Also drop its "
                    "[repos.<name>] block from "
                    "your config — retirement is a catalog fact, and scan/"
                    "burn still fail on a config mirror_path that is gone."
                )
                logger.error(
                    "  3. `--allow-missing-metadata` to accept the gap for "
                    "this build; the acknowledgement is recorded on the disc."
                )
                builder.refuse(
                    "No Rustic keys for repositories whose packs are on "
                    "discs: " + ", ".join(r.repo_id for r in gaps)
                )
                return 1

    logger.info(f"Meta disc built successfully at {output}")
    logger.info("Contents:")
    logger.info("  recovery/       Recovery programs for every computer, and the manuals")
    logger.info("  lcsas/          LCSAS source code")
    logger.info("  restore.sh      Bootstrap restore script")
    logger.info("  MANIFEST.sha256 SHA-256 of every file outside recovery/")
    logger.info("  source/         README.md, pyproject.toml, docs/")
    logger.info("  START_HERE.txt  Plain-language guide for heirs")
    return 0 if iso is None else _write_image(output, iso)


def _write_image(tree: Path, iso: Path) -> int:
    """``meta build --iso``: check the finished *tree* and make the ISO
    image to burn from it."""
    from lcsas.ecc.dvdisaster import SubprocessDVDisasterRunner
    from lcsas.iso.xorriso import SubprocessXorrisoRunner
    from lcsas.meta.image import write_meta_image
    from lcsas.utils.hashing import sha256_file

    if cmd_meta_verify(argparse.Namespace(output=tree, strict=True)) != 0:
        logger.error("No ISO image was made: the META disc in %s did not "
                     "pass its check.", tree)
        return 1
    logger.info("Making the ISO image %s ...", iso)
    write_meta_image(tree, iso, SubprocessXorrisoRunner(),
                     SubprocessDVDisasterRunner())
    logger.info("ISO image: %s (%s bytes, with RS03 error correction)",
                iso, f"{iso.stat().st_size:,}")
    logger.info("SHA-256:   %s", sha256_file(iso))
    logger.info("Burn it once for each location: lcsas burn-iso %s",
                shlex.quote(str(iso)))
    return 0


def cmd_meta_record(args: argparse.Namespace) -> int:
    """``lcsas meta record --location NAME``: record one burned meta disc
    and where it is kept (#1009), so ``lcsas status`` can say how many
    there are and where."""
    from lcsas import __version__
    from lcsas.cli.common import _open_catalog
    from lcsas.db.meta_discs import (
        META_LABEL,
        list_meta_discs,
        meta_disc_summary,
        record_meta_disc,
    )

    config = _load_config_opt(args)
    with _open_catalog(args, db_path=_resolve_db_path(args, config)) as conn:
        try:
            disc = record_meta_disc(
                conn, args.location, burn_date=args.burn_date,
                lcsas_version=__version__,
            )
        except ValueError as exc:
            logger.error(f"{str(exc).rstrip('.')}. Nothing was recorded.")
            return 1
        logger.info(f"Recorded a {META_LABEL} disc at {disc.location} (disc "
                    f"number {disc.id}, burned {disc.burn_date[:10]}, LCSAS "
                    f"{__version__}).")
        if len(list_meta_discs(conn, location=disc.location,
                               statuses=("ACTIVE",))) > 1:
            logger.info(
                f"An older meta disc is also in service at {disc.location}. "
                f"If this one replaces it, record that with 'lcsas disc "
                f"deprecate {META_LABEL} {disc.location} --disc-number N' "
                f"('lcsas location discs {disc.location}' shows N)."
            )
        logger.info(f"META discs: {meta_disc_summary(conn)}")
    return 0


def cmd_meta_verify(args: argparse.Namespace) -> int:
    """Audit a built meta disc against its two manifests.

    Phase 21.8.  Mirrors `make verify-recovery` (which audits the
    upstream-binary cache on the build host) but operates on the
    output of `lcsas meta build` — useful for catching bit-rot on
    a meta disc directory before it's mastered into an ISO, or
    for periodic disc-health checks on a mounted meta disc.

    It also checks every row of the disc root's MANIFEST.sha256 (every
    file outside recovery/, #1074): the root restore.sh the heir runs,
    restore.bat, tools/ and metadata/ are read on every verify, not only
    a strict one (#1223).  A disc built before the root manifest passes a
    plain verify with a warning; ``--strict`` reports it ABSENT, with the
    vintage note.

    ``--strict`` also reports a file on either side that its manifest
    does not list; checks that each per-target tier-1 binary is built for
    its target (ELF/PE/Mach-O header, #1074); compares the bundled
    upstream files with their pinned archives (#832); and compares the
    dvdisaster source archive with its pin (#1223).  When the recovery
    cache lacks an archive, the PASSED line says how many were not
    compared.
    """
    out = args.output.resolve()
    if not out.is_dir():
        logger.error("%s is not a folder that exists. Is the META disc "
                     "mounted? Nothing was checked.", out)
        return 1
    # #1223: a build that stopped part way, or that `meta build` refused,
    # leaves .incomplete; its manifests may still pass every check.
    from lcsas.meta.builder import INCOMPLETE_MARKER
    marker = out / INCOMPLETE_MARKER
    if marker.is_file():
        text = marker.read_text(encoding="utf-8", errors="replace").strip()
        logger.error(
            "Meta disc verify FAILED: %s holds %s, so its build did not "
            "finish or was refused. Do not burn it. It says:\n%s",
            out, INCOMPLETE_MARKER, text,
        )
        return 1
    manifest_path = out / "recovery" / "MANIFEST.sha256"
    if not manifest_path.is_file():
        logger.error(
            "No recovery/MANIFEST.sha256 under %s — is this really a meta disc?",
            out,
        )
        return 1

    recovery_root = manifest_path.parent
    expected = _read_manifest(manifest_path)
    if not expected:
        logger.error("Manifest %s contained no entries.", manifest_path)
        return 1

    mismatched: list[tuple[str, str, str]] = []
    missing: list[str] = []
    checked = _check_rows(recovery_root, expected, "", missing, mismatched)

    extras: list[str] = []
    upstream_problems: list[str] = []
    absent: list[str] = []
    wrong_arch: list[str] = []
    not_compared = 0
    root_checked = 0
    # #1074: the files outside recovery/ (the root restore.sh the heir
    # runs, restore.bat, python_reader.py, tools/, metadata/ ...) are in
    # the disc root's MANIFEST.sha256.  Every verify reads them (#1223:
    # the owner's yearly check is a plain one).  A disc built before it
    # has none: a warning, or ABSENT with the vintage note under --strict.
    from lcsas.meta.builder import ROOT_MANIFEST, root_manifest_paths
    root_manifest = out / ROOT_MANIFEST
    root_rows: dict[str, str] = {}
    if root_manifest.is_file():
        root_rows = _read_manifest(root_manifest)
        root_checked = _check_rows(
            out, root_rows, _AT_ROOT, missing, mismatched)
    elif args.strict:
        absent.append(ROOT_MANIFEST)

    if args.strict:
        if root_manifest.is_file():
            extras.extend(
                f"{rel}{_AT_ROOT}" for rel in root_manifest_paths(out)
                if rel not in root_rows
            )

        # #1074: every per-target tier-1 binary must be for its target.
        # The manifests list what was bundled, so a binary built for the
        # wrong machine passes every hash check.  An absent one is the
        # required-contents check's to report.
        from lcsas.meta.binary_arch import arch_problem
        from lcsas.meta.required_contents import (
            APPROVED_TARGETS as _TARGETS,
        )
        from lcsas.meta.required_contents import tier1_binary_paths
        for target in _TARGETS:
            for rel in tier1_binary_paths(target):
                binary = out / rel
                if binary.is_file():
                    problem = arch_problem(binary, target)
                    if problem:
                        wrong_arch.append(f"{rel} {problem}")

        # The two manifests are never counted: the curation rule in
        # recovery/Makefile keeps both out of MANIFEST.sha256 (a manifest
        # cannot list itself).  `meta build` warns with the same check.
        from lcsas.meta.builder import files_outside_manifest
        extras[:0] = files_outside_manifest(recovery_root, expected.keys())

        # #832: the manifest above was written by the build, so it cannot
        # show that rustic-static, restic, the python tree and the musl
        # loader are the bytes of the archives pinned in
        # recovery/UPSTREAM.sha256.  Unpack those archives from the
        # recovery cache and compare.  A mounted disc carries no archives,
        # so where the cache lacks one, say so and go on.
        from lcsas.meta.required_contents import APPROVED_TARGETS
        from lcsas.meta.upstream import (
            check_bundled_upstream,
            check_dvdisaster_source,
            default_cache_root,
        )
        cache_root = default_cache_root()
        upstream = check_bundled_upstream(
            recovery_root, cache_root, APPROVED_TARGETS,
        )
        check_dvdisaster_source(out, upstream)
        upstream_problems = upstream.problems
        not_compared = len(upstream.unchecked)
        if upstream.not_on_disc:
            logger.warning(
                "Not on this disc, so not checked: %s (the source of the "
                "disc repair format; a build may leave it out).",
                ", ".join(upstream.not_on_disc),
            )
        if upstream.unchecked:
            logger.warning(
                "Not checked against their pinned archives, which are not "
                "in the recovery cache (%s): %s. Run `make fetch-recovery` "
                "on this machine to check them.",
                cache_root, ", ".join(upstream.unchecked),
            )
        if upstream.checked:
            logger.info(
                "%d bundled upstream file(s) match the archives pinned in "
                "recovery/UPSTREAM.sha256.",
                upstream.checked,
            )

    # RST-05: required-contents check, independent of the manifest.  The
    # manifest is regenerated from whatever was bundled, so it cannot
    # catch a *never-bundled* target — this contract check can.  Rooted
    # at the meta disc output dir (not recovery/), so it also covers the
    # root-level restore artifacts that live outside recovery/.
    from lcsas.meta.required_contents import (
        KEYSHARE_PATHS,
        VINTAGE_NOTE,
        has_older_keyshare,
        required_meta_paths,
    )
    older_keyshare = has_older_keyshare(out)
    for rel in required_meta_paths():
        if older_keyshare and rel in KEYSHARE_PATHS:
            continue  # a disc from before keyshare/ moved (#1224)
        if not (out / rel).is_file():
            absent.append(rel)

    for rel in sorted(missing):
        logger.error("  MISSING  %s", rel)
    for rel, want, got in sorted(mismatched):
        logger.error(
            "  MISMATCH %s\n    expected %s\n    got      %s",
            rel, want, got,
        )
    for rel in sorted(extras):
        logger.error("  EXTRA    %s  (present on disk but absent from manifest)", rel)
    for rel in sorted(absent):
        logger.error("  ABSENT   %s  (required by the meta disc contract)", rel)
    for problem in upstream_problems:
        logger.error("  UPSTREAM %s", problem)
    for problem in wrong_arch:
        logger.error("  ARCH     %s", problem)

    total_issues = (
        len(missing) + len(mismatched) + len(extras) + len(absent)
        + len(upstream_problems) + len(wrong_arch)
    )
    if total_issues:
        logger.error(
            "Meta disc verify FAILED: %d issue(s) "
            "(%d missing, %d mismatched, %d extra, %d absent, "
            "%d not from the pinned upstream archives, "
            "%d built for the wrong machine).",
            total_issues, len(missing), len(mismatched), len(extras),
            len(absent), len(upstream_problems), len(wrong_arch),
        )
        if absent:
            logger.error("Note: %s", VINTAGE_NOTE)
        return 1

    if args.strict:
        logger.info(
            "Every file on the disc is in its manifest, and every "
            "tier-1 binary is built for its target.",
        )
    # #1223: the last line must not read as if everything was compared
    # when the recovery cache lacks pinned archives.
    passed = "Meta disc verify PASSED"
    if not_compared:
        passed += (
            f", but the files of {not_compared} pinned archive(s) were NOT "
            "compared with them (not in the recovery cache)"
        )
    if root_manifest.is_file():
        logger.info(
            "%s: %d files match recovery/MANIFEST.sha256 "
            "and %d match MANIFEST.sha256 at the disc root; all "
            "required-contents artifacts present.",
            passed, checked, root_checked,
        )
    else:
        # A disc built before the root manifest: a plain verify passes it
        # as it always did, but says what it could not read (#1223).
        logger.warning(
            "No %s at the disc root (a META disc built before "
            "v1.0.0-rc15): the files outside recovery/, the root "
            "restore.sh and restore.bat included, were not checked; "
            "--strict fails such a disc.", ROOT_MANIFEST,
        )
        logger.info(
            "%s: %d files match recovery/MANIFEST.sha256; "
            "all required-contents artifacts present.",
            passed, checked,
        )
    return 0


#: How verify names a row of the disc root's manifest: the recovery/
#: manifest's rows are named relative to recovery/.
_AT_ROOT = "  (MANIFEST.sha256 at the disc root)"


def _read_manifest(manifest: Path) -> dict[str, str]:
    """``{path: sha256}`` from a ``sha256sum``-format manifest, its "./"
    dropped; comments and blank lines skipped."""
    rows: dict[str, str] = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split("  ", 1)
        if len(parts) != 2:
            logger.warning("Malformed manifest line: %r", line)
            continue
        sha, rel = parts
        # Manifest entries look like "./scripts/restore.sh"; normalize.
        rows[rel[2:] if rel.startswith("./") else rel] = sha.lower()
    return rows


def _check_rows(
    root: Path, rows: dict[str, str], label: str,
    missing: list[str], mismatched: list[tuple[str, str, str]],
) -> int:
    """Hash each file *rows* lists under *root*; add each missing or
    mismatched one (its name followed by *label*) to the lists.
    Returns how many matched."""
    from lcsas.utils.hashing import sha256_file

    matched = 0
    for rel, want_sha in rows.items():
        path = root / rel
        if not path.is_file():
            missing.append(f"{rel}{label}")
            continue
        got = sha256_file(path)
        if got != want_sha:
            mismatched.append((f"{rel}{label}", want_sha, got))
        else:
            matched += 1
    return matched
