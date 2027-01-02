"""The ``lcsas`` argument parser.

Each (sub)parser names its handler with ``set_defaults(func=...)``;
:func:`lcsas.cli.main.dispatch` calls it.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from lcsas import __version__
from lcsas.cli.commands.burn import cmd_burn_iso, cmd_burn_session
from lcsas.cli.commands.catalog import (
    cmd_catalog_backup,
    cmd_catalog_import,
    cmd_catalog_rebuild,
    cmd_catalog_reconcile,
    cmd_catalog_validate,
)
from lcsas.cli.commands.config import cmd_config_check
from lcsas.cli.commands.consolidate import cmd_consolidate
from lcsas.cli.commands.copy import cmd_copy
from lcsas.cli.commands.estate import cmd_estate_card
from lcsas.cli.commands.init import cmd_init
from lcsas.cli.commands.key import (
    cmd_key_card,
    cmd_key_combine,
    cmd_key_split,
    cmd_key_unsplit,
    cmd_key_verify,
)
from lcsas.cli.commands.location import cmd_location
from lcsas.cli.commands.meta import cmd_meta_build, cmd_meta_record, cmd_meta_verify
from lcsas.cli.commands.pack import cmd_pack_unprune
from lcsas.cli.commands.recovery import cmd_recovery
from lcsas.cli.commands.repo import (
    cmd_repo_activate,
    cmd_repo_add,
    cmd_repo_list,
    cmd_repo_remove,
    cmd_repo_retire,
)
from lcsas.cli.commands.restore import cmd_restore_exec, cmd_restore_from_disc, cmd_restore_plan
from lcsas.cli.commands.scan import cmd_scan
from lcsas.cli.commands.session import cmd_session_abort, cmd_session_list
from lcsas.cli.commands.stage import cmd_stage
from lcsas.cli.commands.staging import cmd_staging_clean
from lcsas.cli.commands.status import cmd_status
from lcsas.cli.commands.verify import ISO_FROM_SESSION, cmd_verify
from lcsas.cli.commands.volume import cmd_volume_impact, cmd_volume_show
from lcsas.constants import (
    SESSION_CLEANED,
    SESSION_COMPLETE,
    SESSION_PARTIAL,
    SESSION_STAGED,
)
from lcsas.log import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

logger = get_logger()


# Options only the top-level parser knows; `lcsas scan --config x.toml`
# is an argparse "unrecognized arguments" error.
_TOP_LEVEL_OPTIONS = ("--config", "--catalog", "--lock-timeout", "--verbose", "-v")


class _LcsasArgumentParser(argparse.ArgumentParser):
    """Says where a misplaced top-level option goes (#517).

    argparse reports ``lcsas scan --config x.toml`` as a bare
    "unrecognized arguments: --config x.toml", which never says the flag
    belongs before the subcommand.  The exit stays argparse's (status 2,
    nothing run); only the message gains the hint.

    No flag may be shortened (#1209): ``allow_abbrev`` is off, so
    ``--y`` is not ``--yes`` and ``verify --media`` is not
    ``--media-batch``.  A name has no alias (ADR 0005).  Subparsers are
    made with this class, so every command gets the same default.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        if message.startswith("unrecognized arguments:"):
            given = {tok.split("=", 1)[0] for tok in message.split(":", 1)[1].split()}
            misplaced = [opt for opt in _TOP_LEVEL_OPTIONS if opt in given]
            if misplaced:
                opts = " ".join(misplaced)
                message += (
                    f"\n{opts}: top-level option(s); put them before the "
                    f"subcommand, e.g. 'lcsas {misplaced[0]} ... scan', "
                    f"not 'lcsas scan {misplaced[0]} ...'"
                )
        super().error(message)


# Flags renamed before v1.0.0 (#934): old flag -> new flag.  No aliases.
_RENAMED_FLAGS = {
    "--db": "--catalog",
    "--db-path": "--catalog",
    "--allow-escrow-drift": "--allow-split-drift",
    "--target-media": "--media-type",
    # #1009: the glossary's names.
    "--catalog-path": "--catalog",
    "--stale-copies": "--stale-discs",
    "--out": "--output",
    # #1222: a check is skipped with --allow-..., as everywhere else.
    "--no-verify-repo": "--allow-unchecked-password",
    # #1222: "redundancy" is the count of discs (lcsas status --redundancy).
    "--allow-low-redundancy": "--allow-low-ecc",
}
# Flags renamed on one command only (#1222): command -> {old: new}.
# --force said nothing of what it forced, and meant five things; the
# media type had two names.
_RENAMED_COMMAND_FLAGS: dict[tuple[str, ...], dict[str, str]] = {
    ("repo", "add"): {"--force": "--allow-no-repository"},
    ("repo", "remove"): {"--force": "--with-packs"},
    ("staging", "clean"): {"--force": "--yes"},
    ("catalog", "backup"): {"--force": "--overwrite"},
    ("stage",): {"--media": "--media-type"},
}
# Flags removed before v1.0.0, per command: command -> {flag: line}.
# Scoped, unlike _RENAMED_FLAGS: --repo and --skip-verify are real
# flags of other commands.  Each fails with exit 2 and its line, never
# runs (ADR 0005).
_REMOVED_FLAGS: dict[tuple[str, ...], dict[str, str]] = {
    # #1210: accepted and ignored before.
    ("burn",): {
        "--media": "a burn session keeps the media type it was staged "
                   "with; choose it with lcsas stage --media-type, or "
                   "with the media_type or media_types of lcsas stage "
                   "--collection",
        "--repo": "a burn session burns every volume it was staged "
                  "with; choose the repositories with lcsas stage --repo",
    },
    # #1224: the META disc carries no zstandard package any more.
    ("meta", "build"): {
        "--allow-no-zstd": "the META disc no longer carries the zstandard "
                           "package, so nothing about it can be missing; "
                           "leave the option out",
    },
    # #1223: bin_parity.py is the one builder of the shipped binaries.
    ("recovery", "build"): {
        "--arch": "it builds for this computer only; the META disc's "
                  "binaries are the committed ones in recovery/bin/, "
                  "rebuilt with make -C recovery tier1-bins",
        "--cc": "for another compiler, use make -C recovery CC=...",
    },
    ("restore", "from-disc"): {
        "--skip-verify": "the Python reader checks every blob it reads; "
                         "there is no check to skip",
    },
    # #1208: it aborted the session without the question 'session
    # abort' asks (#1096).
    ("stage",): {
        "--force": "to abort a session (delete its volumes not yet "
                   "burned), use lcsas session abort ID (lcsas session "
                   "list shows the IDs); add --dry-run to see what it "
                   "would do first",
    },
}
# Top-level options that take a value (the next token is not the command).
_VALUE_OPTIONS = ("--config", "--catalog", "--lock-timeout")


def _retired_flag(command: list[str], flag: str) -> str | None:
    """The "was renamed" or "was removed" line for *flag* given to
    *command*, else None."""
    for cmd, renames in _RENAMED_COMMAND_FLAGS.items():
        if tuple(command[:len(cmd)]) == cmd and flag in renames:
            return (f"lcsas: lcsas {' '.join(cmd)} {flag} was renamed: "
                    f"use {renames[flag]}")
    for cmd, flags in _REMOVED_FLAGS.items():
        if tuple(command[:len(cmd)]) == cmd and flag in flags:
            return (f"lcsas: lcsas {' '.join(cmd)} {flag} was removed: "
                    f"{flags[flag]}")
    return None


def renamed_message(argv: list[str]) -> str | None:
    """The "was renamed" line when *argv* uses a retired name, else None.

    The old commands ``lcsas key`` and ``lcsas copy``, the old
    subcommand ``lcsas restore standalone`` and the old flags fail with
    exit 2 and this message, never run (#934, #1009).  Checked before
    argparse so no alias exists.  A flag renamed on one command
    (:data:`_RENAMED_COMMAND_FLAGS`, #1222) or removed from it
    (:data:`_REMOVED_FLAGS`, #1208, #1210) fails the same way; the
    "was removed" line says what to do instead.
    """
    command: list[str] = []
    skip = False
    for tok in argv:
        if tok == "--":
            break
        if skip:
            skip = False
            continue
        flag = tok.split("=", 1)[0]
        if flag in _RENAMED_FLAGS:
            return f"lcsas: {flag} was renamed: use {_RENAMED_FLAGS[flag]}"
        retired = _retired_flag(command, flag) if flag.startswith("--") else None
        if retired is not None:
            return retired
        if tok in _VALUE_OPTIONS:
            skip = True
        elif not tok.startswith("-") and len(command) < 2:
            command.append(tok)
    if command[:1] == ["key"]:
        return "lcsas: lcsas key was renamed: use lcsas password"
    if command[:1] == ["copy"]:
        return "lcsas: lcsas copy was renamed: use lcsas disc"
    if command[:2] == ["restore", "standalone"]:
        return ("lcsas: lcsas restore standalone was renamed: "
                "use lcsas restore from-disc")
    return None


def _volume_ref(text: str) -> int | str:
    """argparse type for a volume: a catalog ID (all digits) or a label."""
    return int(text) if text.isdigit() else text


def _usage(line: str) -> Callable[[argparse.Namespace], int]:
    """Handler for a group given no subcommand: log *line*, exit 2
    (usage, #1221)."""
    def handler(args: argparse.Namespace) -> int:
        logger.error(line)
        return 2
    return handler


def _add_disc_number(p: argparse.ArgumentParser, what: str) -> None:
    """``--disc-number N`` (CONTEXT.md, "Disc number", #969)."""
    p.add_argument(
        "--disc-number", type=int, default=None, metavar="N",
        help=f"Which disc, when the volume has several discs {what} at "
             f"that location ('lcsas location discs LOCATION' lists them "
             f"with their disc numbers).",
    )


#: Ends ``lcsas disc --help``: the rest of what an owner does with a
#: disc is under location, status and meta (#1222).
_DISC_EPILOG = """\
elsewhere:
  lcsas location discs LOCATION         the discs kept at a location
  lcsas location move LABEL --to LOCATION
                                        record that a disc moved
  lcsas volume show LABEL               a volume's discs, and its events
  lcsas status --stale-discs            the discs due to be read back
  lcsas status --media-batch NAME       the discs of one batch of blanks
  lcsas meta record --location LOCATION
                                        record a burned META disc
"""

#: Ends ``lcsas --help`` (#1222: the routine; #1221: the exit codes).
#: Printed as it is, not re-wrapped.
_TOP_EPILOG = """\
the monthly routine, after the backup:
  lcsas scan                     find the new packs in the mirrors
  lcsas stage --collection NAME  make the ISO images (or --for-location NAME)
  lcsas burn                     burn them and read each disc back
  lcsas status                   what is on which disc, and the next step
once a year:
  lcsas verify --all             read every disc back
guides: docs/guides/getting-started.md the first time,
        docs/guides/occasional-tasks.md afterwards.

exit codes:
  0    done, or nothing to do
  1    a problem to fix: the messages say which
  2    the command line is wrong, and nothing was done
  75   try again later
  130  stopped with Ctrl-C
  141  the program reading the output went away
'lcsas restore from-disc' also exits 2 for a disc older than another disc it
found, 4 when some items were not restored, 74 for a full disk and 77 for a
wrong password; docs/guides/occasional-tasks.md says more.
"""


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser with all subcommands.

    Each (sub)parser names its handler with ``set_defaults(func=...)``;
    :func:`dispatch` calls it.
    """
    parser = _LcsasArgumentParser(
        prog="lcsas",
        description="Linux Cold Storage Archival Suite — "
                    "orchestrates\nRustic, Xorriso, and DVDisaster for optical archival.",
        epilog=_TOP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "--config", type=Path, default=None,
        help="Path to the TOML config. Default: $LCSAS_CONFIG, else "
             "~/.config/lcsas/lcsas.toml ($XDG_CONFIG_HOME/lcsas/lcsas.toml) "
             "when it is there.",
    )
    parser.add_argument(
        "--catalog", dest="db", type=Path, default=None, metavar="PATH",
        help="Path to the master catalog (overrides config).",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", default=False,
        help="Show full tracebacks on errors.",
    )
    parser.add_argument(
        "--lock-timeout", type=float, default=None,
        help="Seconds to wait for the catalog lock, and for a backup job that "
             "holds the mirrors lock, before failing with exit code 75 "
             "(default: wait forever). Overrides LCSAS_LOCK_TIMEOUT.",
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # --- init ---
    init_p = subparsers.add_parser(
        "init", help="Create the LCSAS catalog (the only command that does).")
    init_p.set_defaults(func=cmd_init)
    # #1009: the same name as the top-level --catalog, here or before
    # 'init' (its own dest, as 'restore from-disc --catalog' has).
    init_p.add_argument("--catalog", dest="db_path", type=Path, default=None,
                        metavar="PATH",
                        help="Path for the master catalog. "
                             "Overrides the config's [paths].catalog when set.")

    # --- repo ---
    repo_p = subparsers.add_parser("repo", help="Manage backup repositories.")
    repo_p.set_defaults(func=_usage("Usage: lcsas repo {add,list,remove,retire,activate}"))
    repo_sub = repo_p.add_subparsers(dest="repo_command")

    repo_add = repo_sub.add_parser("add", help="Register a new repository.")
    repo_add.set_defaults(func=cmd_repo_add)
    repo_add.add_argument("name", help="Repository name (e.g., 'family').")
    repo_add.add_argument("mirror_path", type=Path, help="Path to the local mirror.")
    repo_add.add_argument("--allow-no-repository", action="store_true",
                          help="Register mirror_path even though it holds no "
                               "rustic repository (no 'config' file) yet, "
                               "e.g. a mirror that is not mounted now.")

    repo_list = repo_sub.add_parser("list", help="List registered repositories.")
    repo_list.set_defaults(func=cmd_repo_list)

    repo_rm = repo_sub.add_parser(
        "remove",
        help="Delete a repository from the catalog (never one with packs "
             "on a burned volume).",
        description="Delete a repository from the catalog. Refused, even "
                    "with --with-packs, when any of its packs is on a "
                    "burned volume: its catalog ID is on those discs. Use "
                    "`lcsas repo retire` for a repository whose mirror is "
                    "gone for good.",
    )
    repo_rm.set_defaults(func=cmd_repo_remove)
    repo_rm.add_argument("repo_id", metavar="REPO",
                         help="Repository name (or its catalog ID) to delete.")
    repo_rm.add_argument("--with-packs", action="store_true",
                         help="Also delete its packs and snapshots from the "
                              "catalog when none is on a burned volume. "
                              "Asks you to type 'yes' first.")
    repo_rm.add_argument("--yes", action="store_true",
                         help="With --with-packs: delete without asking (for "
                              "scripts). Without a terminal, --with-packs "
                              "needs --yes.")

    repo_retire = repo_sub.add_parser(
        "retire",
        help="Mark a repository retired (no longer backed up; its discs "
             "are kept).",
        description="Mark a repository retired: it is no longer backed up, "
                    "and its discs are kept. A stage never burns it again, "
                    "and `lcsas meta build` stops requiring its Rustic keys. "
                    "The catalog row and its pack history are kept intact. "
                    "Reversible with `lcsas repo activate`.",
    )
    repo_retire.set_defaults(func=cmd_repo_retire)
    repo_retire.add_argument("repo_id", metavar="REPO",
                             help="Repository name (or its catalog ID) to retire.")

    repo_activate = repo_sub.add_parser(
        "activate",
        help="Mark a retired repository active again.",
    )
    repo_activate.set_defaults(func=cmd_repo_activate)
    repo_activate.add_argument(
        "repo_id", metavar="REPO",
        help="Repository name (or its catalog ID) to activate.")

    # --- scan ---
    scan_p = subparsers.add_parser(
        "scan",
        help="Scan mirrors for new packs and register them in the catalog.",
        epilog=(
            "Exit codes: 0 done; 1 a problem to fix (mirror damage, a "
            "failed snapshot listing, an unknown --repo); 75 try again: "
            "part of a mirror could not be read (not mounted?), or packs "
            "gone from a mirror were not recorded as pruned because there "
            "were too many (mount the mirror and scan again, or confirm a "
            "real prune with --yes-prune)."
        ),
    )
    scan_p.set_defaults(func=cmd_scan)
    scan_p.add_argument(
        "--repo", type=str, default=None, nargs="*",
        help="Specific repository names to scan (default: all).",
    )
    scan_p.add_argument(
        "--no-snapshots", action="store_true", default=False,
        help="Skip snapshot listing (faster if rustic is slow).",
    )
    scan_p.add_argument(
        "--no-prune-sync", action="store_true", default=False,
        help="Don't mark packs as pruned when absent from mirror.",
    )
    scan_p.add_argument(
        "--yes-prune", action="store_true", default=False,
        help="Confirm a mass-prune: allow one scan to mark more than "
             "max(10, 20%% of a repository's active packs) as pruned.",
    )

    # --- pack ---
    pack_p = subparsers.add_parser("pack", help="Manage individual packs in the catalog.")
    pack_p.set_defaults(func=_usage("Usage: lcsas pack {unprune}"))
    pack_sub = pack_p.add_subparsers(dest="pack_command")

    pack_unprune_p = pack_sub.add_parser(
        "unprune",
        help="Restore a wrongly-pruned pack to the active pool.",
    )
    pack_unprune_p.set_defaults(func=cmd_pack_unprune)
    pack_unprune_p.add_argument(
        "sha256", metavar="PACK_ID",
        help="Pack ID: the pack's SHA-256 (a unique prefix is accepted).",
    )

    # --- status ---
    status_p = subparsers.add_parser("status", help="Show archive status summary.")
    status_p.set_defaults(func=cmd_status)
    status_mode = status_p.add_mutually_exclusive_group()
    status_mode.add_argument("--stale-discs", dest="stale_copies",
                          action="store_true", default=False,
                          help="List discs never verified or not "
                               "verified within the threshold.")
    status_p.add_argument("--older-than-days", type=int, default=None,
                          help="Staleness threshold in days for --stale-discs "
                               "and the summary warning, for every location "
                               "(default: the verify_days of the location's "
                               "collection, else 365).")
    status_mode.add_argument("--media-batch", type=str, default=None,
                          metavar="NAME",
                          help="List every disc from this media batch, "
                               "with its location and status: after a "
                               "read error, the discs that may fail "
                               "next.")
    status_mode.add_argument("--redundancy", action="store_true", default=False,
                          help="Blast-radius report: under-replicated packs "
                               "grouped by the volume holding them.")
    status_p.add_argument("--min-copies", type=int, default=2,
                          help="The fewest copies (discs in service) of each "
                               "pack --redundancy accepts (default: 2).")
    status_mode.add_argument("--json", action="store_true", default=False,
                          help="Print the summary as one JSON document on "
                               "stdout (messages go to stderr), with the "
                               "volumes waiting to be burned per location. "
                               "For scripts; see docs/workflows/"
                               "collections.md.")
    status_p.add_argument("--volumes", action="store_true", default=False,
                          help="List every volume. Without it an archive of "
                               "more than 30 volumes shows counts and only "
                               "the volumes that need something. --json "
                               "always lists every volume.")

    # --- burn ---
    burn_p = subparsers.add_parser("burn", help="Burn staged ISOs to disc.")
    burn_p.set_defaults(func=cmd_burn_session)
    # #1210: no --media or --repo; a session keeps what it was staged
    # with (_REMOVED_FLAGS says so).
    burn_p.add_argument("--session", type=str, default=None,
                        help="The burn session to burn (its ID, as printed or "
                             "as its staging folder is named, or 'latest'). "
                             "Default: the one session waiting to be "
                             "burned; with none or several waiting, burn "
                             "lists them. `lcsas stage` makes a session.")
    burn_p.add_argument("--location", type=str, default=None,
                        help="Location where these discs are kept. Must "
                             "already be registered (use `lcsas location "
                             "add` first or pass --create-location). "
                             "Default: the location the session's volumes "
                             "were staged for.")
    burn_p.add_argument("--create-location", action="store_true", default=False,
                        help="Create the --location row if it does not "
                             "already exist (otherwise unknown names are "
                             "rejected to guard against typos).")
    burn_p.add_argument("--allow-other-location", action="store_true",
                        default=False,
                        help="Record the first disc of a volume at "
                             "--location even though the volume was staged "
                             "for another location (without this such a "
                             "burn is refused).")
    burn_p.add_argument("--device", type=str, default=None,
                        help="Optical device path (overrides config).")
    burn_p.add_argument("--no-prompt", action="store_true", default=False,
                        help="Do not pause between discs for the owner "
                             "(for scripted/cdemu runs). Without this, a "
                             "multi-disc burn pauses before each disc to load "
                             "a blank and after each to write the label.")
    burn_p.add_argument("--reburn", action="store_true", default=False,
                        help="Also burn the volumes that already have a "
                             "verified disc at --location (the new disc "
                             "replaces that disc's record). Without this, "
                             "they are skipped.")
    burn_p.add_argument("--dry-run", "-n", action="store_true", default=False,
                        help="Show burn plan without making changes.")
    burn_p.add_argument("--media-batch", type=str, default=None,
                        metavar="NAME",
                        help="The media batch the blank discs come from "
                             "(e.g. the lot number on the spindle), "
                             "recorded on every disc this run records. "
                             "`lcsas status --media-batch NAME` lists them.")

    # --- stage ---
    stage_p = subparsers.add_parser(
        "stage",
        help="Stage ISOs for deferred burning.",
        epilog=(
            "Staging reads every selected pack in full and verifies its "
            "SHA-256 against the catalog before mastering (corrupt mirror "
            "packs abort the stage). Expect one extra full read of all "
            "staged data, e.g. ~14 minutes for 25 GB at 30 MB/s."
        ),
    )
    stage_p.set_defaults(func=cmd_stage)
    stage_p.add_argument("--media-type", dest="media", type=str, default=None,
                         metavar="TYPE",
                         help="Media type (BD25, MDISC100, TEST_TINY, etc.).")
    stage_p.add_argument("--for-location", type=str, default=None,
                         help="Stage only packs missing at this location.")
    stage_p.add_argument("--repo", type=str, default=None, nargs="*",
                         help="Names of the repositories to stage (default: all).")
    stage_p.add_argument("--collection", type=str, default=None,
                         metavar="NAME",
                         help="Stage the [collections.NAME] of the config: "
                              "its repos, for its location (as "
                              "--for-location), on its media_type (or "
                              "its media_types: the last volume on the "
                              "smallest listed type that holds it), with "
                              "its min_fill_pct and max_volumes. Not "
                              "with --repo, "
                              "--for-location or --media-type.")
    stage_p.add_argument("--min-fill", type=float, default=None,
                         metavar="PCT",
                         help="Do not stage a last volume whose packs fill "
                              "less than PCT%% of its pack space (0-100); "
                              "the full volumes before it are staged. "
                              "Default: 0, the last volume is staged "
                              "however full. "
                              "Overrides a collection's min_fill_pct.")
    stage_p.add_argument("--max-volumes", type=int, default=None,
                         metavar="N",
                         help="Stage only the first N volumes of the plan; "
                              "the other packs stay unarchived for the "
                              "next stage. Burn these, then stage again: "
                              "staging space for a few discs suffices for "
                              "a backup of any size. Overrides a "
                              "collection's max_volumes.")
    stage_p.add_argument("--partial", action="store_true", default=False,
                         help="Stage the last volume even if it is below "
                              "the minimum fill.")
    stage_p.add_argument("--fill", action=argparse.BooleanOptionalAction,
                         default=None,
                         help="Fill the space left on the last volume with "
                              "extra copies of packs the location already "
                              "has on another disc, those with the fewest "
                              "copies there first, or do not. Overrides "
                              "fill_last_volume in the config (default: "
                              "fill).")
    stage_p.add_argument("--clean", action="store_true",
                         help="After a burn: delete a burn session's ISO "
                              "images and staging folders; its volumes and "
                              "discs stay in the catalog. For a session "
                              "never burned, 'lcsas session abort'; for "
                              "staging-area folders no session owns, "
                              "'lcsas staging clean'.")
    # #1208: no --force; 'session abort' is the one way to abort, and
    # it asks first (_REMOVED_FLAGS says so).
    stage_p.add_argument("--session", type=str, default=None,
                         help="Burn session ID for --clean, as printed or "
                              "as its staging folder is named (default: "
                              "the latest).")
    stage_p.add_argument("--dry-run", "-n", action="store_true", default=False,
                         help="Show staging plan without creating ISOs or "
                              "catalog rows. With --clean: show what would "
                              "be deleted, and delete nothing.")
    stage_p.add_argument("--allow-split-drift", dest="allow_escrow_drift",
                         action="store_true", default=False,
                         help="Proceed even if lcsas.toml's split/K/N "
                              "disagrees with the recorded split. "
                              "Logged as a volume event. For multi-config "
                              "edge cases only — discs may print share "
                              "instructions that do not match the real split.")
    stage_p.add_argument("--allow-no-password-hint", action="store_true",
                         default=False,
                         help="Stage even though [survivability] "
                              "password_hints is missing, empty or a "
                              "placeholder. The discs then say no hint was "
                              "given. Recorded as a volume event.")
    stage_p.add_argument("--allow-low-ecc", dest="allow_low_redundancy",
                         action="store_true", default=False,
                         help="Stage a volume even if its RS03 error "
                              "correction would be below the 5%% floor, or "
                              "its content exceeds the medium's usable "
                              "bytes. Recorded as a volume event. NOT "
                              "recommended.")
    stage_p.add_argument("--allow-unverified-repo-format",
                         action="store_true", default=False,
                         help="Stage even though a repository cannot be "
                              "checked: it has no password_file, or its "
                              "snapshots cannot be read. The discs may then "
                              "hold backups that no restore can read. NOT "
                              "recommended.")

    # --- burn-iso ---
    burniso_p = subparsers.add_parser(
        "burn-iso",
        help="Burn a single ISO file (standalone, no catalog access required).",
        description=(
            "Burn a single ISO to disc. Useful for split-machine workflows: "
            "stage on one machine, transfer ISOs to a faster burner, then "
            "import the emitted receipts back with 'catalog import-receipts'."
        ),
    )
    burniso_p.set_defaults(func=cmd_burn_iso)
    burniso_p.add_argument("iso_path", type=Path,
                           help="Path to .iso file. With --verify-only also "
                                "its .iso.staged file, or a burn receipt of "
                                "the disc: the ISO need not be kept.")
    burniso_p.add_argument("--device", type=str, default=None,
                           help="Optical device path (overrides config; "
                                "default /dev/sr0 when neither is set).")
    burniso_p.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True,
                           help="Verify after burning: read the disc back and "
                                "compare its SHA-256 with the ISO's "
                                "(use --no-verify to skip).")
    burniso_p.add_argument("--verify-only", action="store_true", default=False,
                           help="Do not burn: check the disc already in the "
                                "drive against the ISO, as --verify does, and "
                                "write a receipt for it (a lost receipt, or "
                                "a yearly check). Given a receipt or an "
                                ".iso.staged file, against the checksum in "
                                "it.")
    # str, not Path: Path() drops a trailing separator, which marks a folder.
    burniso_p.add_argument("--emit-receipt", type=str, default=None,
                           help="Write a burn receipt JSON for later catalog "
                                "import.  A folder (existing, ending in a "
                                "path separator, or a name with no extension) "
                                "gets <label>_<location>.json and is created "
                                "if missing; any other path is the file. A "
                                "disc checked from a receipt gets "
                                "<label>_<location>_CHECKED_<date>.json.")
    burniso_p.add_argument("--label", type=str, default=None,
                           help="Volume label for the receipt. Defaults to the "
                                "ISO's volume ID (the label `lcsas stage` "
                                "mastered it with); for an ISO with none, "
                                "the name of its folder.")
    burniso_p.add_argument("--location", type=str, default=None,
                           help="Location the disc goes to, for the receipt. "
                                "Defaults to the location the ISO was staged "
                                "for, read from the <ISO name>.staged file "
                                "beside it; with no such file it is required "
                                "with --emit-receipt.")
    burniso_p.add_argument("--allow-other-location", action="store_true",
                           default=False,
                           help="Take --location even though the ISO was "
                                "staged for another location (without this it "
                                "is refused).")
    burniso_p.add_argument("--allow-no-staged-file", action="store_true",
                           default=False,
                           help="Burn a data ISO that has no <ISO name>.staged "
                                "file beside it (without this it is refused: "
                                "the copy cannot be checked, and its stage "
                                "may not have finished).")
    burniso_p.add_argument("--session", type=str, default="",
                           help="Optional burn session ID to record in the "
                                "receipt, as printed or as its staging "
                                "folder is named.")

    # --- staging ---
    staging_p = subparsers.add_parser("staging", help="Manage the staging area.")
    staging_p.set_defaults(func=_usage("Usage: lcsas staging {clean}"))
    staging_sub = staging_p.add_subparsers(dest="staging_command")
    staging_clean_p = staging_sub.add_parser(
        "clean",
        help="Delete folders in the staging area that no burn session in "
             "the catalog owns (left by a crash, or by a catalog rebuilt "
             "from discs). One that holds ISO images of a session the "
             "catalog does not know is listed, not deleted. A session's own "
             "ISO images: 'lcsas stage --clean' after its burn, 'lcsas "
             "session abort' if it was never burned.",
    )
    staging_clean_p.set_defaults(func=cmd_staging_clean)
    staging_clean_p.add_argument(
        "--yes", action="store_true", default=False,
        help="Delete without asking (for scripts).",
    )

    # --- location ---
    loc_p = subparsers.add_parser("location", help="Manage the locations where discs are kept.")
    loc_p.set_defaults(func=cmd_location)
    loc_sub = loc_p.add_subparsers(dest="location_command")

    loc_sub.add_parser("list", help="List all locations and their status.")

    loc_add_p = loc_sub.add_parser("add", help="Register a new location.")
    loc_add_p.add_argument("name", help="Location name (e.g. Offsite_Safe).")
    loc_add_p.add_argument("--description", type=str, default="",
                           help="Optional description.")

    loc_status_p = loc_sub.add_parser("status",
                                      help="Show packs present/missing at a location.")
    loc_status_p.add_argument("name", help="Location name.")

    loc_discs_p = loc_sub.add_parser(
        "discs",
        help="List the discs kept at a location, with their status, burn "
             "date, last read-back and media batch.")
    loc_discs_p.add_argument("name", help="Location name.")

    loc_copies_p = loc_sub.add_parser(
        "copies",
        help="Show how many discs at a location hold each pack, and the "
             "fewest copies any pack of each repository's newest backup "
             "has there.")
    loc_copies_p.add_argument("name", help="Location name.")
    loc_copies_p.add_argument("--repo", type=str, default=None,
                              metavar="NAME",
                              help="Only the packs of this repository.")
    loc_copies_p.add_argument("--max", type=int, default=None, metavar="N",
                              help="Only the packs on N discs or fewer.")
    loc_copies_p.add_argument("--packs", action="store_true", default=False,
                              help="List each pack, with the labels of the "
                                   "discs there that hold it, the fewest "
                                   "copies first.")

    loc_rename_p = loc_sub.add_parser(
        "rename", help="Rename a location; its discs and history follow.")
    loc_rename_p.add_argument("old_name", help="Current location name.")
    loc_rename_p.add_argument("new_name", help="New location name.")

    loc_remove_p = loc_sub.add_parser(
        "remove",
        help="Remove a location that no disc record or history names.")
    loc_remove_p.add_argument("name", help="Location name.")

    loc_move_p = loc_sub.add_parser("move",
                                    help="Record a disc moving between locations.")
    loc_move_p.add_argument("volume_label",
                            help="Volume label (e.g. LCSAS_BD25_2026_0001), or "
                            "LCSAS_META for a META disc.")
    loc_move_p.add_argument("--from", dest="from_location", default=None,
                            help="Source location (default: where the "
                                 "volume's discs in service are; "
                                 "required when they are at several).")
    loc_move_p.add_argument("--to", dest="to_location", required=True,
                            help="Destination location.")
    _add_disc_number(loc_move_p, "in service")

    loc_merge_p = loc_sub.add_parser(
        "merge",
        help="Merge one location into another that already exists: every "
             "disc and its history moves there, and the first location "
             "goes.")
    loc_merge_p.add_argument("from_name", metavar="FROM",
                             help="The location that goes.")
    loc_merge_p.add_argument("into_name", metavar="INTO",
                             help="The location that stays and keeps the "
                                  "discs.")
    loc_merge_p.add_argument(
        "--yes", action="store_true", default=False,
        help="Merge without asking (for scripts). Without a terminal, "
             "merge needs --yes.")

    # --- disc ---
    copy_p = subparsers.add_parser(
        "disc",
        help="Record the fate of a disc (deprecate/destroy), or undo it "
             "(reinstate).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_DISC_EPILOG,
    )
    copy_p.set_defaults(func=_usage(
        "Usage: lcsas disc {deprecate,destroy,reinstate}"))
    copy_sub = copy_p.add_subparsers(dest="disc_command")

    copy_dep_p = copy_sub.add_parser(
        "deprecate",
        help="Record a disc as deprecated (e.g. damaged, or its volume deprecated).",
    )
    copy_dep_p.set_defaults(func=cmd_copy)
    copy_dep_p.add_argument("volume_label",
                            help="Volume label (e.g. LCSAS_BD25_2026_0001), or "
                            "LCSAS_META for a META disc.")
    copy_dep_p.add_argument("location",
                            help="Location holding the disc (e.g. Home_Shelf).")
    _add_disc_number(copy_dep_p, "in service")
    copy_dep_p.add_argument(
        "--yes", action="store_true", default=False,
        help="Record it without asking (for scripts). Asks first when the "
             "disc is the volume's last disc in service; without a "
             "terminal that needs --yes.",
    )

    copy_des_p = copy_sub.add_parser(
        "destroy",
        help="Record a disc as destroyed, or with --lost as lost.",
    )
    copy_des_p.set_defaults(func=cmd_copy)
    copy_des_p.add_argument("volume_label",
                            help="Volume label (e.g. LCSAS_BD25_2026_0001), or "
                            "LCSAS_META for a META disc.")
    copy_des_p.add_argument("location",
                            help="Location that held the disc (e.g. Home_Shelf).")
    _add_disc_number(copy_des_p, "that could be meant")
    copy_des_p.add_argument(
        "--lost", action="store_true", default=False,
        help="The disc is lost (whereabouts unknown), not destroyed by you. "
             "Its status is DESTROYED either way; the volume's events "
             "record it as lost. Asks you to type 'yes' first. A lost disc "
             "found again is put back with 'lcsas disc reinstate'.",
    )
    copy_des_p.add_argument(
        "--yes", action="store_true", default=False,
        help="Record it without asking (for scripts). --lost always asks "
             "first, and so does a plain destroy of the volume's last disc "
             "in service; without a terminal those need --yes.",
    )

    copy_rein_p = copy_sub.add_parser(
        "reinstate",
        help="Put a deprecated, destroyed or lost disc back in service (a "
             "disc found again, or recorded by mistake).",
    )
    copy_rein_p.set_defaults(func=cmd_copy)
    copy_rein_p.add_argument("volume_label",
                             help="Volume label (e.g. LCSAS_BD25_2026_0001), or "
                             "LCSAS_META for a META disc.")
    copy_rein_p.add_argument("location",
                             help="Location where the disc is kept (e.g. "
                                  "Home_Shelf).")
    _add_disc_number(copy_rein_p, "out of service")
    copy_rein_p.add_argument(
        "--yes", action="store_true", default=False,
        help="Put it back without asking (for scripts). Without a terminal, "
             "reinstate needs --yes.",
    )

    # --- volume ---
    volume_p = subparsers.add_parser(
        "volume", help="Per-volume catalog queries.",
    )
    volume_p.set_defaults(func=_usage("Usage: lcsas volume {show,impact}"))
    volume_sub = volume_p.add_subparsers(dest="volume_command")

    vol_show_p = volume_sub.add_parser(
        "show",
        help="Show what is recorded about a volume: its status, its discs, "
             "and its events (checks, moves, notes), the newest first.",
    )
    vol_show_p.set_defaults(func=cmd_volume_show)
    vol_show_p.add_argument("volume_label",
                            help="Volume label (e.g. LCSAS_BD25_2026_0001).")

    vol_impact_p = volume_sub.add_parser(
        "impact",
        help="Blast radius: what becomes unrestorable if every disc of "
             "this volume fails?",
    )
    vol_impact_p.set_defaults(func=cmd_volume_impact)
    vol_impact_p.add_argument("volume_label",
                              help="Volume label (e.g. LCSAS_BD25_2026_0001).")
    vol_impact_p.add_argument(
        "--snapshots", action="store_true", default=False,
        help="Also list snapshots referencing at-risk packs (needs the "
             "live mirror, the rustic binary, and --config with the "
             "repository's password_file).",
    )

    # --- catalog ---
    cat_p = subparsers.add_parser("catalog", help="Catalog management.")
    cat_p.set_defaults(func=_usage(
        "Usage: lcsas catalog "
        "{import-receipts|validate|reconcile|rebuild|backup}"
    ))
    cat_sub = cat_p.add_subparsers(dest="catalog_command")
    cat_import_p = cat_sub.add_parser("import-receipts",
                                      help="Import burn receipts from remote burns.")
    cat_import_p.set_defaults(func=cmd_catalog_import)
    cat_import_p.add_argument("receipt_files", nargs="+",
                              help="Receipt JSON files.")
    cat_import_p.add_argument(
        "--allow-unhashed", action="store_true", default=False,
        help="Let a passing receipt make its volume VERIFIED even when the "
             "receipt's ISO hash cannot be matched to the staged ISO (one "
             "of the two hashes is missing). Check the disc first.",
    )
    cat_import_p.add_argument(
        "--allow-incomplete-staging", action="store_true", default=False,
        help="Import a receipt for a volume whose staging did not finish "
             "(no ISO hash recorded, so its ISO may lack RS03 error "
             "correction; or its burn session's stage was killed, so the "
             "disc may list backups whose packs are on no disc). Check the "
             "disc first.",
    )
    cat_import_p.add_argument(
        "--allow-other-location", action="store_true", default=False,
        help="Accept a first disc at a location other than the one its "
             "volume was staged for.",
    )
    cat_import_p.add_argument(
        "--media-batch", type=str, default=None, metavar="NAME",
        help="The media batch the burned discs come from, recorded on "
             "every disc these receipts record.",
    )

    cat_validate_p = cat_sub.add_parser(
        "validate",
        help="Cross-check a mounted disc's data files against its disc catalog.",
    )
    cat_validate_p.set_defaults(func=cmd_catalog_validate)
    cat_validate_p.add_argument(
        "disc",
        type=Path,
        help="Path to a mounted LCSAS disc (must contain catalog.db and data/).",
    )
    cat_validate_p.add_argument(
        "--content",
        action="store_true",
        default=False,
        help="Also read every pack file on the disc and verify its SHA-256 "
             "against the pack ID in its filename (detects bit-rot; reads the full "
             "data payload of the disc).",
    )

    cat_reconcile_p = cat_sub.add_parser(
        "reconcile",
        help="Report (and optionally fix) catalog/physical disagreements: "
             "ghost volumes that were never burned, durable volumes "
             "with no disc in service recorded, and volumes left CONSOLIDATING "
             "by a consolidation with no new volume left.",
    )
    cat_reconcile_p.set_defaults(func=cmd_catalog_reconcile)
    reconcile_mode = cat_reconcile_p.add_mutually_exclusive_group()
    reconcile_mode.add_argument(
        "--dry-run", "-n", action="store_true", default=False,
        help="Report only, and change nothing. This is the default; the "
             "flag only says so.",
    )
    reconcile_mode.add_argument(
        "--fix", action="store_true", default=False,
        help="Delete ghost volumes (never-burned STAGING/BURNING volumes "
             "with zero copies whose staged ISO is gone), returning their "
             "packs to the unarchived pool. A volume whose events show a "
             "disc of it was burned is never deleted. Asks before it "
             "deletes, unless --yes is given. Also returns volumes left "
             "CONSOLIDATING to VERIFIED.",
    )
    cat_reconcile_p.add_argument(
        "--include-waiting", action="store_true", default=False,
        help="With --fix: also delete volumes whose staged ISO still exists "
             "(waiting to be burned, e.g. on another machine). A receipt "
             "for a deleted volume can no longer be imported.",
    )
    cat_reconcile_p.add_argument(
        "--allow-incomplete-location", action="store_true", default=False,
        help="With --fix: also delete a ghost volume although a volume of "
             "the same burn session has a disc in service at the location "
             "it was staged for (without this it is kept: that disc lists "
             "backups whose packs are on the ghost, and the location "
             "cannot restore them until a new stage for it is burned).",
    )
    cat_reconcile_p.add_argument(
        "--yes", action="store_true", default=False,
        help="With --fix: skip the interactive confirmation.",
    )
    cat_reconcile_p.add_argument(
        "--older-than-hours", type=int, default=24,
        help="Treat STAGING/BURNING volumes as ghosts only when older than "
             "this many hours (default: 24; protects in-flight sessions).",
    )

    cat_rebuild_p = cat_sub.add_parser(
        "rebuild",
        help="Rebuild the master catalog by merging disc catalogs.",
    )
    cat_rebuild_p.set_defaults(func=cmd_catalog_rebuild)
    cat_rebuild_p.add_argument(
        "disc_dirs",
        nargs="+",
        type=Path,
        help="Paths to mounted LCSAS discs (each must contain catalog.db).",
    )
    cat_rebuild_p.add_argument(
        "--output", "-o",
        type=Path,
        required=True,
        help="Path for the rebuilt master catalog: a new file, or one "
             "that holds no catalog records.",
    )

    cat_backup_p = cat_sub.add_parser(
        "backup",
        help="Copy the master catalog to a file; safe while cron runs "
             "scan or stage.",
    )
    cat_backup_p.set_defaults(func=cmd_catalog_backup)
    cat_backup_p.add_argument(
        "dest", type=Path,
        help="The backup file to write (e.g. /media/usb/catalog-backup.db).",
    )
    cat_backup_p.add_argument(
        "--overwrite", action="store_true", default=False,
        help="Replace the backup file if it exists.",
    )

    # --- restore ---
    restore_p = subparsers.add_parser("restore", help="Plan or execute a restore.")
    restore_p.set_defaults(func=_usage("Usage: lcsas restore {plan,exec,from-disc}"))
    restore_sub = restore_p.add_subparsers(dest="restore_command")

    plan_p = restore_sub.add_parser("plan", help="Generate a restore pick list.")
    plan_p.set_defaults(func=cmd_restore_plan)
    plan_p.add_argument("snapshot_id", help="Rustic snapshot ID to restore.")
    plan_p.add_argument("--repo", type=str, required=True,
                        help="Repository name containing the snapshot.")

    exec_p = restore_sub.add_parser(
        "exec",
        help="Execute a restore (requires live mirrors and config file).",
        description=(
            "Restore a snapshot using the live rustic mirror and LCSAS config. "
            "Requires --repo; the password file is the repository's "
            "password_file in lcsas.toml unless --password-file names "
            "another. "
            "For offline disc-only restore (no mirrors or config needed), "
            "use: lcsas restore from-disc"
        ),
    )
    exec_p.set_defaults(func=cmd_restore_exec)
    exec_p.add_argument("snapshot_id", help="Rustic snapshot ID to restore.")
    exec_p.add_argument("restore_folder", type=Path,
                        help="The restore folder: where the restored files go.")
    exec_p.add_argument("--repo", type=str, required=True,
                        help="Repository name containing the snapshot.")
    exec_p.add_argument("--password-file", type=Path, default=None,
                        help="Path to the repository password file "
                             "(default: password_file in [repos.<name>] "
                             "of lcsas.toml).")
    exec_p.add_argument("--cache-dir", type=Path, default=None,
                        help="Directory for the restore cache.")
    exec_p.add_argument("--volume-dir", type=Path, default=None,
                        help="Directory containing extracted volume data "
                             "(skips interactive disc prompts).")
    exec_p.add_argument("--iso-dir", type=Path, default=None,
                        help="Directory with the discs' <label>.iso images, if you "
                             "still have them. When packs on a disc are damaged, "
                             "the message names its image and says how to repair "
                             "it. Only for a restore without --volume-dir.")
    exec_p.add_argument("--skip-verify", action="store_true", default=False,
                        help="Skip SHA-256 verification of ingested packs.")

    # restore from-disc — disc-only restore without config or mirror
    fromdisc_p = restore_sub.add_parser(
        "from-disc",
        help="Restore directly from disc — no config file or mirror needed.",
        description=(
            "Restore from a mounted or extracted LCSAS disc without any config "
            "file or live mirror. Works offline from a disc that contains "
            "catalog.db and the repository metadata: give the newest data "
            "disc you have, because its snapshot list decides what can be "
            "restored. "
            "The restore is done by the tier-3 Python reader: it reads packs "
            "from this disc and the discs under --volume-dir, and asks for "
            "any other disc it needs."
        ),
    )
    fromdisc_p.set_defaults(func=cmd_restore_from_disc)
    fromdisc_p.add_argument(
        "disc", type=Path,
        help="The NEWEST data disc you have, mounted or extracted (it must "
             "contain catalog.db). Its snapshot list decides what can be "
             "restored.",
    )
    fromdisc_p.add_argument(
        "restore_folder", type=Path,
        help="The restore folder: where the restored files go.",
    )
    fromdisc_p.add_argument(
        "--password-file", type=Path, required=True,
        help="Path to the repository password file.",
    )
    fromdisc_p.add_argument(
        "--repo", type=str, default=None,
        help="Repository name to restore (auto-selected if only one repository is on the disc).",
    )
    fromdisc_p.add_argument(
        "--snapshot", type=str, default="latest",
        help="Snapshot ID to restore (default: latest).",
    )
    fromdisc_p.add_argument(
        "--volume-dir", type=Path, default=None,
        help="Directory of further discs, one per sub-directory (mounted or "
             "extracted); no disc prompts.",
    )
    fromdisc_p.add_argument(
        "--catalog", type=Path, default=None,
        help="Explicit path to catalog.db (default: <disc>/catalog.db). "
             "'lcsas --catalog X restore from-disc' means the same.",
    )
    fromdisc_p.add_argument(
        "--cache-dir", type=Path, default=None,
        help="Pack cache directory: each disc's packs are copied here the "
             "first time the disc is read, so each disc is needed once.",
    )
    # #1210: no --skip-verify; the reader checks every blob it reads.

    # --- consolidate ---
    cons_p = subparsers.add_parser("consolidate", help="Merge volumes into a larger one.")
    cons_p.set_defaults(func=cmd_consolidate)
    cons_p.add_argument("volume_ids", nargs="*", metavar="VOLUME",
                        type=_volume_ref,
                        help="Volume labels (or catalog volume IDs) to "
                             "consolidate. Not with --all.")
    cons_p.add_argument("--all", dest="consolidate_all", action="store_true",
                        default=False,
                        help="Every VERIFIED volume: re-burn the whole "
                             "archive onto fresh discs. With --deprecate: "
                             "every CONSOLIDATING volume, the sources a "
                             "consolidation staged.")
    cons_p.add_argument("--media-type", dest="target_media", type=str, default=None,
                        metavar="TYPE",
                        help="Media type for the consolidated volumes "
                             "(default: media_type in [defaults] of "
                             "lcsas.toml; MDISC100 with no config).")
    cons_p.add_argument("--collection", type=str, default=None,
                        metavar="NAME",
                        help="Consolidate for the collection NAME: its "
                             "location and its media type (the largest of a "
                             "media_types list). With --all: only the "
                             "VERIFIED volumes whose discs in service are "
                             "all at that location; the others that have a "
                             "disc there are named. Not with --location or "
                             "--media-type.")
    cons_mode = cons_p.add_mutually_exclusive_group()
    cons_mode.add_argument("--dry-run", "-n", action="store_true", default=False,
                        help="Show the plan and change nothing. This is the "
                             "default; the flag only says so.")
    cons_mode.add_argument("--execute", action="store_true", default=False,
                        help="Stage the active packs on new volumes (without "
                             "deprecating the source volumes); burn them "
                             "with `lcsas burn`.")
    cons_mode.add_argument("--deprecate", action="store_true", default=False,
                        help="Once the new volumes are burned and their "
                             "discs verified: mark the source volumes "
                             "DEPRECATED and their discs in service "
                             "deprecated. Refused while a disc holding "
                             "their packs was never read back or failed "
                             "its last check, or while a location where "
                             "they have a disc has no disc of the new "
                             "volumes. Cannot be undone; asks you to type "
                             "'yes' first.")
    cons_p.add_argument("--yes", action="store_true", default=False,
                        help="With --execute or --deprecate: do not ask "
                             "(for scripts). Without a terminal they need "
                             "--yes.")
    cons_p.add_argument("--location", default=None,
                        help="With --execute: the location the new volumes "
                             "are staged for (default: the configured "
                             "default location). A location given here "
                             "must already exist.")
    cons_p.add_argument("--allow-no-password-hint", action="store_true",
                        default=False,
                        help="With --execute: stage even though "
                             "[survivability] password_hints is missing, "
                             "empty or a placeholder. Recorded as a volume "
                             "event.")
    cons_p.add_argument("--allow-unverified-repo-format",
                        action="store_true", default=False,
                        help="With --execute: stage even though a "
                             "repository cannot be checked (it has no "
                             "password_file, or its snapshots cannot be "
                             "read). NOT recommended.")
    cons_p.add_argument("--allow-fewer-locations", action="store_true",
                        default=False,
                        help="With --deprecate: deprecate even though a "
                             "location where a source volume has a disc "
                             "would then hold some of its packs on no disc "
                             "(the new volumes have no disc there). "
                             "Recorded as a volume event.")

    # --- verify ---
    verify_p = subparsers.add_parser(
        "verify",
        help="Verify a volume: read its disc back (default), or check its "
             "ISO image with --iso.",
        description=(
            "Read a volume's disc in the drive back and match it against "
            "the volume's ISO image hash.  Only a disc check makes a BURNED "
            "volume VERIFIED.  With --iso, check the ISO image in the "
            "staging area instead: no disc is read and no status changes."
        ),
    )
    verify_p.set_defaults(func=cmd_verify)
    verify_p.add_argument("volume_label", nargs="?", default=None,
                          help="Label of the volume to verify (omit with --all).")
    verify_mode = verify_p.add_mutually_exclusive_group()
    # #1009 (owner, 2026-11-29): "verify", unqualified, reads the disc
    # (CONTEXT.md); checking the ISO image is the flag.
    verify_mode.add_argument(
        "--iso", nargs="?", const=ISO_FROM_SESSION, type=Path, default=None,
        metavar="PATH",
        help="Check the ISO image instead of a disc: the one staged for the "
             "volume, or the ISO file at PATH. Changes no status. Give the "
             "label first: 'lcsas verify LABEL --iso'.")
    verify_mode.add_argument(
        "--disc", action="store_true", default=False,
        help="Read the disc back. This is the default; the flag only says "
             "so. Needs --location when the volume has no disc recorded.")
    verify_p.add_argument("--device", default=None,
                          help="Optical drive device (overrides config; "
                               "default /dev/sr0 when neither is set).")
    verify_mode.add_argument("--mark-verified", action="store_true", default=False,
                          help="Manually mark the volume as verified (remote "
                               "workflow). Needs --location when the volume "
                               "has no disc recorded.")
    verify_mode.add_argument("--mark-failed", action="store_true", default=False,
                          help="Record that a disc of the volume failed a "
                               "check done elsewhere, without reading it. "
                               "Needs --location when the volume has discs "
                               "in service at more than one.")
    verify_p.add_argument("--detail", default="",
                          help="Detail text for --mark-verified/--mark-failed event.")
    verify_p.add_argument("--all", action="store_true", default=False, dest="verify_all",
                          help="Verify all BURNED/VERIFIED volumes in one run: "
                               "re-read each disc in service, one at a time "
                               "(it asks for each), stamping "
                               "last_verified_at. With --iso: check their "
                               "ISO images instead, asking nothing.")
    verify_p.add_argument("--location", default=None,
                          help="Filter --all to discs/volumes at this location; "
                               "with single-volume --disc, stamp the disc at "
                               "this location (defaults to the volume's only "
                               "disc in service when unambiguous); with --disc, "
                               "record the disc there when none of the volume "
                               "is recorded at it (required with --disc and "
                               "with --mark-verified on a volume with no disc "
                               "recorded); with --mark-verified, record its "
                               "disc at this location; with --mark-failed, "
                               "the disc there failed.")
    verify_p.add_argument(
        "--allow-other-location", action="store_true", default=False,
        help="With --mark-verified or --disc --location: record a volume's "
             "first disc at a location other than the one the volume was "
             "staged for.",
    )
    verify_p.add_argument(
        "--allow-incomplete-staging", action="store_true", default=False,
        help="With --mark-verified or --disc: accept a volume whose staging "
             "did not finish (no ISO hash recorded; its ISO may lack RS03 "
             "error correction). Check the disc first.",
    )
    verify_p.add_argument(
        "--allow-unhashed", action="store_true", default=False,
        help="With --mark-verified: make a volume VERIFIED although no ISO "
             "hash is on record to match its disc to the staged ISO. Check "
             "the disc first.",
    )
    verify_p.add_argument(
        "--media-batch", type=str, default=None, metavar="NAME",
        help="With --disc or --mark-verified: record the media batch of "
             "that disc (also of a disc recorded before), when the check "
             "passes.",
    )
    _add_disc_number(verify_p, "in service (with --disc or --mark-failed)")

    # --- session ---
    session_p = subparsers.add_parser("session", help="Manage burn sessions.")
    session_p.set_defaults(func=_usage("Usage: lcsas session {list,abort}"))
    session_sub = session_p.add_subparsers(dest="session_command")
    sess_list_p = session_sub.add_parser("list", help="List all burn sessions.")
    sess_list_p.set_defaults(func=cmd_session_list)
    sess_list_p.add_argument(
        "--status", type=str.upper, default=None,
        choices=(SESSION_STAGED, SESSION_PARTIAL, SESSION_COMPLETE,
                 SESSION_CLEANED),
        help="Only the sessions with this status, in capitals or not. "
             "An aborted burn session is recorded as CLEANED.",
    )
    sess_abort_p = session_sub.add_parser(
        "abort",
        help="Abort a never-burned session: delete its volumes and return "
             "their packs to the unarchived pool. Refused when a volume of "
             "it was burned but its disc is not recorded yet. After a "
             "burn, 'lcsas stage --clean' deletes the ISO images instead; "
             "'lcsas staging clean' deletes folders no session owns.",
    )
    sess_abort_p.set_defaults(func=cmd_session_abort)
    sess_abort_p.add_argument(
        "ref", nargs="?", default="latest",
        help="Burn session ID, as printed or as its staging folder is "
             "named, or 'latest' (default).",
    )
    sess_abort_p.add_argument(
        "--yes", action="store_true", default=False,
        help="Abort without asking (for scripts); then name the session by "
             "its ID, not 'latest'. Without a terminal, abort needs --yes.",
    )
    sess_abort_p.add_argument(
        "--dry-run", "-n", action="store_true", default=False,
        help="Show what the abort would delete (its volumes never burned, "
             "their packs, ISO images and staging folder, and the volumes "
             "a consolidation returns to VERIFIED), after every check that "
             "would refuse it; delete nothing and ask nothing.",
    )
    sess_abort_p.add_argument(
        "--volume", type=str, default=None,
        help="Abort a single stranded STAGING volume by label instead of "
             "a whole session (for volumes with no session).",
    )
    sess_abort_p.add_argument(
        "--never-burned", action="store_true", default=False,
        help="Confirm that no disc was ever burned of the volumes a catalog "
             "rebuild left with no record of whether they were burned, so "
             "they are deleted too. Never deletes a volume that was "
             "burned but has no disc recorded.",
    )
    sess_abort_p.add_argument(
        "--allow-incomplete-location", action="store_true", default=False,
        help="Delete a never-burned volume although a volume of the same "
             "burn session has a disc in service at the location it was "
             "staged for (without this it is refused: that disc lists "
             "backups whose packs are on the deleted volume, and the "
             "location cannot restore them until a new stage for it is "
             "burned).",
    )

    # --- config ---
    config_p = subparsers.add_parser("config", help="Configuration management.")
    config_p.set_defaults(func=_usage("Usage: lcsas config {check}"))
    config_sub = config_p.add_subparsers(dest="config_command")
    config_check = config_sub.add_parser("check", help="Validate TOML config file.")
    config_check.set_defaults(func=cmd_config_check)

    # --- meta ---
    meta_p = subparsers.add_parser(
        "meta",
        help="Build a self-contained meta disc (recovery tools + source).",
    )
    meta_p.set_defaults(func=_usage("Usage: lcsas meta {build,verify,record}"))
    meta_sub = meta_p.add_subparsers(dest="meta_command")

    meta_build = meta_sub.add_parser(
        "build",
        help="Build a meta disc directory with all the recovery tools.",
    )
    meta_build.set_defaults(func=cmd_meta_build)
    meta_build.add_argument(
        "--output", "-o", type=Path, required=True,
        help="Output directory for the meta disc.",
    )
    meta_build.add_argument(
        "--iso", type=Path, default=None, metavar="FILE",
        help=(
            "Also make the ISO image to burn. Once the build is complete "
            "and has passed the checks of 'lcsas meta verify --strict', "
            "write it to FILE with the label LCSAS_META and with RS03 error "
            "correction, and print its SHA-256. Needs xorriso and "
            "dvdisaster, and about 5 GB free beside FILE."
        ),
    )
    meta_build.add_argument(
        "--project-root", type=Path, default=None,
        help=(
            "LCSAS source checkout to build from (default: the checkout "
            "of the running LCSAS code). It must be that checkout, or the "
            "disc would mix two source trees: run PYTHONPATH=DIR/src "
            "python3 -m lcsas meta build --project-root DIR."
        ),
    )
    meta_build.add_argument(
        "--allow-no-dvdisaster-source", action="store_true",
        help=(
            "Build even if the pinned dvdisaster RS03 source tarball is "
            "absent from the recovery cache. Without this flag the build "
            "fails loud, because docs/DVDISASTER_RS03_FORMAT.md is only "
            "re-implementable against the source it transcribes — that "
            "source must travel on the meta disc. Run "
            "`sh recovery/scripts/fetch_upstream.sh` to populate the cache."
        ),
    )
    meta_build.add_argument(
        "--allow-incomplete", action="store_true",
        help=(
            "Permit a meta disc missing per-target binaries or root "
            "restore artifacts, or built from recovery/bin/ programs that "
            "differ from the last commit (developer builds). By default "
            "the build stops and names every such file, so a disc like "
            "that never ships unnoticed."
        ),
    )
    meta_build.add_argument(
        "--allow-missing-metadata", action="store_true",
        help=(
            "Permit a meta disc that carries no Rustic keys for a live "
            "repository whose packs are on discs. By default that fails the "
            "build: the disc could not decrypt that repository. Deliberately "
            "separate from --allow-incomplete, which means 'dev build lacking "
            "per-target binaries': a habitual flag must not silence a "
            "survivability gap. The acknowledgement is recorded on the meta disc "
            "in volume_info.json."
        ),
    )

    meta_verify = meta_sub.add_parser(
        "verify",
        help="Audit a built meta disc against its two manifests.",
        description=(
            "Reads every file listed in <output>/recovery/MANIFEST.sha256 "
            "and in MANIFEST.sha256 at the disc root, which lists every "
            "file outside recovery/ (restore.sh, restore.bat, tools/, "
            "metadata/), and confirms each one's SHA-256 matches.  Reports "
            "missing files, mismatched hashes, and (when --strict) any "
            "files on the disc that their manifest does not list. "
            "--strict also checks that each tier-1 binary is built for "
            "its target's machine. A tree whose build did not finish or "
            "was refused (it holds .incomplete) fails. "
            "Exits 0 when the meta disc is intact, 1 on any issue."
        ),
    )
    meta_verify.set_defaults(func=cmd_meta_verify)
    meta_verify.add_argument(
        "output", type=Path,
        help="The meta disc directory built by `lcsas meta build`.",
    )
    meta_verify.add_argument(
        "--strict", action="store_true",
        help=(
            "Also flag files absent from their manifest, check the "
            "tier-1 binaries' machine, and compare the upstream files "
            "with their pinned archives."
        ),
    )

    meta_record = meta_sub.add_parser(
        "record",
        help="Record a meta disc you burned and where it is kept, so "
             "'lcsas status' counts it.",
        description=(
            "Record one burned meta disc (LCSAS_META) and the location "
            "where it is kept. Run it once for each meta disc, after "
            "'lcsas burn-iso' burned it. 'lcsas status' and 'lcsas "
            "location discs' then show it; 'lcsas disc deprecate|destroy|"
            "reinstate LCSAS_META LOCATION' and 'lcsas location move "
            "LCSAS_META' record what becomes of it."
        ),
    )
    meta_record.set_defaults(func=cmd_meta_record)
    meta_record.add_argument(
        "--location", required=True,
        help="Registered location where the meta disc is kept.",
    )
    meta_record.add_argument(
        "--burn-date", default=None, metavar="DATE",
        help="When it was burned (YYYY-MM-DD, or a full time); default now.",
    )

    # ── recovery ────────────────────────────────────────────────
    recovery_p = subparsers.add_parser(
        "recovery",
        help="For developers: build and check the C89 + POSIX-sh recovery "
             "toolchain.",
    )
    recovery_p.set_defaults(func=cmd_recovery)
    recovery_sub = recovery_p.add_subparsers(dest="recovery_command")

    rb = recovery_sub.add_parser(
        "build",
        help="Build the recovery binaries for this computer.",
        description=(
            "Build the recovery binaries for this computer into "
            "recovery/build/. The binaries a META disc carries are the "
            "ones in recovery/bin/, which only "
            "recovery/scripts/bin_parity.py writes."
        ),
    )
    # #1096: SUPPRESS, so the sub-flag does not overwrite the top-level
    # `lcsas -v recovery build` with False when it is not given here.
    rb.add_argument(
        "--verbose", "-v", action="store_true", default=argparse.SUPPRESS,
        help="Show full build output.",
    )

    rt = recovery_sub.add_parser(
        "test", help="Run the recovery toolchain unit-test suite.",
    )
    rt.add_argument(
        "--verbose", "-v", action="store_true", default=argparse.SUPPRESS,
        help="Show full test output.",
    )

    rm = recovery_sub.add_parser(
        "manifest",
        help="Compute SHA-256 of every file in recovery/ -> build/MANIFEST.sha256.",
    )
    rm.add_argument(
        "--output", "-o", type=Path, default=None,
        help="Output manifest path (default: recovery/build/MANIFEST.sha256).",
    )

    recovery_sub.add_parser(
        "verify",
        help="Verify reproducible build: builds twice, byte-compares output.",
    )

    # --- key (Shamir / SLIP-0039 password split) ---
    key_p = subparsers.add_parser(
        "password",
        help="Split a repository password into SLIP-0039 shares, or combine them.",
    )
    key_p.set_defaults(func=_usage("Usage: lcsas password {split,unsplit,combine,verify,card}"))
    key_sub = key_p.add_subparsers(dest="password_command")

    key_split = key_sub.add_parser(
        "split",
        help="Split a repository password into K-of-N shares.",
    )
    key_split.set_defaults(func=cmd_key_split)
    key_split.add_argument(
        "--repo", required=True,
        help="Repository name whose password to split.",
    )
    key_split.add_argument(
        "--threshold", "-k", type=int, default=None,
        help="K: shares required to reconstruct (default: config split_threshold).",
    )
    key_split.add_argument(
        "--shares", "-n", type=int, default=None,
        help="N: total shares to produce (default: config split_shares).",
    )
    key_split.add_argument(
        "--password-file", type=Path, default=None,
        help="Read the password from this file instead of the repository's "
             "configured password_file.",
    )
    key_split.add_argument(
        "--output", "-o", dest="out", type=Path, default=None, metavar="DIR",
        help="Output directory for share files (default: ./shares-<repository>/).",
    )
    key_split.add_argument(
        "--allow-unchecked-password", action="store_true",
        help="Skip checking that the password actually unlocks the repository's "
             "key files. Splitting an unchecked password is dangerous; use "
             "only when the mirror's keys/ is unavailable at split time.",
    )
    key_split.add_argument(
        "--record-existing", action="store_true",
        help="Make no new shares: record in the catalog a split already made, "
             "read from its share cards (--share-file), e.g. after a catalog "
             "rebuild that found no record of it. The cards handed out stay "
             "valid.",
    )
    key_split.add_argument(
        "--share-file", action="append", default=None, dest="share_files",
        type=Path,
        help="With --record-existing: a share card of that split "
             "(repeatable). With K cards the password is also checked "
             "against the repository.",
    )
    key_split.add_argument(
        "--yes", action="store_true",
        help="Replace the split the catalog already records for the "
             "repository without asking (for scripts). Without a terminal, "
             "replacing it needs --yes.",
    )

    key_verify = key_sub.add_parser(
        "verify",
        help="Check that shares/a password actually unlock a repository "
             "(annual password drill).",
    )
    key_verify.set_defaults(func=cmd_key_verify)
    key_verify.add_argument(
        "--repo", required=True,
        help="Repository name whose key files to test against.",
    )
    key_verify.add_argument(
        "--share-file", action="append", default=None, dest="share_files",
        type=Path,
        help="A share or share-card file (repeatable). Supply at least the "
             "threshold (K) to reconstruct the password.",
    )
    key_verify.add_argument(
        "--password-file", type=Path, default=None,
        help="Verify this password file directly instead of reconstructing "
             "from shares.",
    )

    key_combine = key_sub.add_parser(
        "combine",
        help="Reconstruct a repository password from K share mnemonics.",
    )
    key_combine.set_defaults(func=cmd_key_combine)
    key_combine.add_argument(
        "--share-file", action="append", default=None, dest="share_files",
        type=Path,
        help="A file containing one share mnemonic (repeatable). "
             "If omitted, shares are read from stdin, one per line or "
             "as a card's rows of words.",
    )
    key_combine.add_argument(
        "--output", "-o", dest="out", type=Path, default=None, metavar="FILE",
        help="Write the reconstructed password here (default: stdout).",
    )

    key_unsplit = key_sub.add_parser(
        "unsplit",
        help="Clear the catalog's record of a repository's password split "
             "(after the split was abandoned).",
        description=(
            "Remove the recorded K-of-N split for one repository from the "
            "catalog, so burned discs stop telling the heir to gather share "
            "cards. It does not touch any share card or the password. Use it "
            "when the split was abandoned and split is false for the "
            "repository."
        ),
    )
    key_unsplit.set_defaults(func=cmd_key_unsplit)
    key_unsplit.add_argument(
        "--repo", required=True,
        help="Repository whose recorded split to clear.",
    )
    key_unsplit.add_argument(
        "--yes", action="store_true",
        help="Do not ask for confirmation.",
    )

    key_card = key_sub.add_parser(
        "card",
        help="Print a paper password card for the DEFAULT (unsplit) "
             "archive — for owners who do NOT split the password.",
    )
    key_card.set_defaults(func=cmd_key_card)
    key_card.add_argument(
        "--repo", default=None,
        help="Repository name the card is for (uses its configured "
             "password_file name and creation context).",
    )
    key_card.add_argument(
        "--output", "-o", dest="out", type=Path, default=None, metavar="FILE",
        help="Write the card here (default: stdout). The password is never "
             "written — the owner fills the PASSWORD box by hand.",
    )
    key_card.add_argument(
        "--no-check-code", action="store_true",
        help="Omit the transcription check code. The check code is the first "
             "4 hex chars of SHA-256(password); it leaks ~16 bits of an "
             "oracle (negligible against a high-entropy password) and lets "
             "an heir confirm they typed the password correctly.",
    )
    key_card.add_argument(
        "--allow-unchecked-password", action="store_true",
        help="Do not check that the password in password_file opens the "
             "repository's key files: the card is then made even when it "
             "does not.",
    )
    key_card.add_argument(
        "--check", type=Path, default=None, metavar="PASSWORD_FILE",
        help="Check mode: recompute the check code from a typed-in password "
             "file and print MATCH/MISMATCH against the code on the card. "
             "Requires --code.",
    )
    key_card.add_argument(
        "--code", default=None,
        help="The 4-char check code from a printed card, compared against "
             "--check's password file. rc 0 on MATCH, 1 on MISMATCH.",
    )

    estate_p = subparsers.add_parser(
        "estate",
        help="Estate-planning artifacts (the whole-archive estate card).",
    )
    estate_p.set_defaults(func=_usage("Usage: lcsas estate card"))
    estate_sub = estate_p.add_subparsers(dest="estate_command")
    estate_card = estate_sub.add_parser(
        "card",
        help="Generate the one-page estate card for the whole archive: owner, "
             "repositories, disc inventory, whether the password is split, and the literal "
             "first command an heir runs.",
    )
    estate_card.set_defaults(func=cmd_estate_card)
    estate_card.add_argument(
        "--output", "-o", dest="output", type=Path, default=None,
        metavar="FILE",
        help="Write the card here (default: stdout).",
    )
    estate_card.add_argument(
        "--allow-no-password-hint", action="store_true", default=False,
        help="Print the card even though [survivability] password_hints is "
             "missing, empty or a placeholder.",
    )

    return parser
