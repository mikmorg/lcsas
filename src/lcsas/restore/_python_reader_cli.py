"""The Python reader's command line (recovery tier 3).

The last module of ``standalone_builder.INLINED``: the builder inlines it
after ``restic_fallback``, whose names it uses (its import of them is
removed there), so it is the end of the shipped ``python_reader.py`` and
its ``__main__`` tail runs the file.  Every word it prints is what an
heir sees from tier 3.

* :data:`PROG` -- the shipped file's name.
* :func:`build_parser` -- a fresh parser each call.
* :func:`main` -- run the reader on an argv; return its exit status.

Tests call :func:`main` through the ``reader`` fixture
(tests/python_reader_cli.py).
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from lcsas.restore.restic_fallback import (
    EXIT_NOT_ALL_RESTORED,
    EXIT_WRONG_PASSWORD,
    NoKeyUnlockedError,
    PurePythonRestorer,
    RestoreAbortedError,
    SnapshotChoiceError,
    SnapshotNotFoundError,
    allow_openssl_command,
)

# ── CLI entry point ──────────────────────────────────────────────


#: The name the shipped file has: a given argv's usage lines print it.
PROG = "python_reader.py"


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    """The reader's parser, new on each call.

    *prog* None is argparse's own default, the basename of
    ``sys.argv[0]``.  The ``--meta-disc`` default is LCSAS_META_DISC as
    it is when this is called.  ``--target`` is not an option of it:
    :func:`main` refuses that name before it parses.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description="LCSAS tier-3 Python reader: restores a restic/rustic repository",
        epilog=(
            "Place this script on every data disc so that data can be "
            "restored even without the META disc or any native binaries."
            "  LCSAS_PACK_CACHE_DIR names a folder to copy each data "
            "disc into once it is found, so no disc has to go back in "
            "later (unset or empty: no copy)."
        ),
    )
    parser.add_argument(
        "--repo", required=True,
        help="Path to assembled restic/rustic repository cache",
    )
    parser.add_argument(
        "--password-file", required=True,
        help="Path to the password file",
    )
    parser.add_argument(
        "--restore-folder", required=True,
        help="The restore folder: the directory to restore files into",
    )
    parser.add_argument(
        "--snapshot", default=None,
        help=(
            "Snapshot ID (or the start of one) to restore, or "
            "'latest' (the default): the newest snapshot"
        ),
    )
    parser.add_argument(
        "--list-snapshots", action="store_true",
        help="List available snapshots and exit",
    )
    parser.add_argument(
        "--info", action="store_true",
        help="Show repository info and exit",
    )
    parser.add_argument(
        "--mount-point", action="append", default=None,
        help=(
            "Additional root to scan for pack files (each may contain "
            "data/<XX>/<hex> or data/<hex>).  Pass once per data disc "
            "or mount folder: a disc mounted one level below it "
            "(/media/<user>/<LABEL>) is found too.  The disc-swap "
            "prompt re-scans these on retry.  "
            "Defaults to <repo>/data only."
        ),
    )
    parser.add_argument(
        "--interactive", choices=("on", "off", "auto"), default="auto",
        help=(
            "Disc-swap prompt mode.  'on' prompts on missing packs; "
            "'off' raises FileNotFoundError; 'auto' (default) is 'on' "
            "iff stdin is a TTY."
        ),
    )
    parser.add_argument(
        "--catalog", default=None,
        help=(
            "Path to an LCSAS disc catalog (catalog.db).  When supplied, "
            "the disc-swap prompt resolves the missing pack ID to "
            "the label(s) of the discs that hold it, matching the framed "
            "prompt printed by tier 1's lcsas-restore.  A missing or "
            "corrupt catalog falls back silently to the legacy "
            "prompt that shows only the pack ID."
        ),
    )
    parser.add_argument(
        "--meta-disc", default=os.environ.get("LCSAS_META_DISC") or None,
        help=(
            "Mount point of the META disc (default: LCSAS_META_DISC).  "
            "While it is mounted nothing on it is searched, so it can "
            "come out and the drive be used for data discs."
        ),
    )
    parser.add_argument(
        "--no-resume", action="store_true",
        help=(
            "Restore every file again.  By default a file that is "
            "already in the target with the size and modification "
            "time it has in the snapshot is kept, so a stopped "
            "restore carries on where it stopped."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Python reader and return its exit status.

    *argv* is the arguments after the program name, as
    ``lcsas.cli.main`` takes them.  None means ``sys.argv[1:]``, and the
    usage lines then name the program as argparse always has (so a
    renamed copy prints its own name); a given *argv* prints
    :data:`PROG`.  It never raises SystemExit: ``--help`` returns 0 and
    a usage error 2, after argparse has printed them.  Ctrl-C returns
    130 after one line, never a traceback (#1164).
    """
    try:
        args = _parse(argv)
    except SystemExit as exc:
        # argparse's own exit: 0 after --help, 2 for a usage error.
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(exc.code, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return _aborted()
    try:
        return _run(args)
    except KeyboardInterrupt:
        # _run catches it in its run; this is for the moment after,
        # while it says what happened or counts the failures.
        return _aborted()


def _aborted() -> int:
    """Ctrl-C: the reader's one line, and 130 (what a shell reports for
    tier 1, which keeps SIGINT's default action and dies by it)."""
    print("\n[lcsas-restore] aborted by user.", file=sys.stderr)
    return 130


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    """The command line, or argparse's SystemExit: ``--help``, or a
    usage error (exit 2) for a bad argument or a missing --repo
    folder or password file.  A path that cannot be checked (#1164: a
    folder above it that cannot be searched) is left to the run
    phase, which says what stops it."""
    parser = build_parser(None if argv is None else PROG)
    tokens = sys.argv[1:] if argv is None else list(argv)

    for tok in tokens:
        if tok == "--target" or tok.startswith("--target="):
            # argparse's own usage-error exit (2), as for any
            # other bad argument.
            parser.exit(
                2,
                "python_reader.py: --target was renamed: "
                "use --restore-folder\n",
            )

    args = parser.parse_args(tokens)

    repo_path = Path(args.repo)
    pw_file = Path(args.password_file)

    if _not_there(repo_path.is_dir):
        parser.error(f"Repository path not found: {repo_path}")
    if _not_there(pw_file.is_file):
        parser.error(f"Password file not found: {pw_file}")
    return args


def _not_there(check: Callable[[], bool]) -> bool:
    """True when *check* (a path's is_dir or is_file) says no.

    On Python 3.11 and 3.12 those raise PermissionError (or another
    OSError) where a folder above the path cannot be searched.  That
    is no "not found" (exit 2, a usage error): the run phase opens the
    path and says "restore could not start", exit 1, as tier 1 says it
    cannot read the file (#1164)."""
    try:
        return not check()
    except OSError:
        return False


def _run(args: argparse.Namespace) -> int:
    """Restore (or list, or show) as *args* say; return the exit status.

    #1164: every error after the parse gives one of the lines the
    restore has always given, never a traceback: building the
    restorer (a password file that cannot be read), ``--info`` and
    ``--list-snapshots`` as much as ``restore()``, and Ctrl-C anywhere.
    """
    restorer: PurePythonRestorer | None = None
    try:
        restorer = _restorer(args)

        if args.info:
            import pprint
            info = restorer.repo_info()
            pprint.pprint(info)
            return 0

        if args.list_snapshots:
            snaps = restorer.list_snapshots()
            if not snaps and not restorer.unreadable_snapshots:
                print("No snapshots found.", file=sys.stderr)
                return 0
            for snap in snaps:
                print(
                    f"{snap.snapshot_id[:12]}  {snap.time}  "
                    f"{snap.hostname}  {', '.join(snap.paths)}"
                )
            if restorer.unreadable_snapshots:
                # #1064: tier 1's line.
                print(f"({len(restorer.unreadable_snapshots)} snapshot "
                      "file(s) could not be read; see the warnings above)")
            return 0

        target = Path(args.restore_folder)
        # Tolerant by default (tier 3 is the last resort: one bad blob
        # must NOT abort the whole restore).  A per-file failure is
        # recorded, the rest of the data is restored, and the count is
        # surfaced via restorer.failures with a RESTORE_FAILURES.txt
        # manifest under the target.  Setup-level errors (bad password,
        # missing/corrupt repository) still fail fast with exit 1 and no
        # traceback.
        # #967: "latest" is the default by name, as tier 1 takes it.
        snapshot_id = None if args.snapshot == "latest" else args.snapshot
        restorer.restore(target=target, snapshot_id=snapshot_id)
    except KeyboardInterrupt:
        return _aborted()
    except RestoreAbortedError as exc:
        # #658: 'q' or end of input at the disc prompt (exit 75, as
        # in tier 1), or a full target filesystem (exit 74, as in
        # tier 1).  Must come before the catch-all below.
        print(f"[lcsas-restore] {exc}", file=sys.stderr)
        return exc.exit_code
    except NoKeyUnlockedError as exc:
        # #805: a key file rejected the password: exit 77, as tier 1
        # does (EXIT_WRONG_PASSWORD), so restore.sh can ask again.
        # Key files that are all unreadable are no password verdict:
        # exit 1 below.  #1164: --list-snapshots and --info too, as
        # tier 1 opens the keys before it lists.
        if not exc.rejected:
            print(f"[lcsas-restore] restore could not start: {exc}",
                  file=sys.stderr)
            return 1
        print(f"[lcsas-restore] wrong password: {exc}", file=sys.stderr)
        return EXIT_WRONG_PASSWORD
    except SnapshotChoiceError as exc:
        # #1064: "latest" not taken while a snapshot file could not
        # be read (tier 1's words, exit 1).
        print(exc, file=sys.stderr)
        return 1
    except SnapshotNotFoundError as exc:
        # #1219: tier 1's line.  The repository is all right: nothing
        # about --repo.
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # #1064: say what stopped it, and whether anything was
        # restored; the password is named only while no key file
        # had unlocked the repository.  #1164: no restorer yet (its
        # password file could not be read) is "not unlocked" too.
        what = f"{type(exc).__name__}: {exc}"
        if restorer is not None and restorer.walk_started:
            print(
                f"[lcsas-restore] the restore stopped: {what}\n"
                "  The files restored before it are in place; the same "
                "command run again carries on where it stopped.",
                file=sys.stderr,
            )
        elif restorer is not None and restorer.key_unlocked:
            print(
                f"[lcsas-restore] restore could not start: {what}\n"
                "  Check the --repo path, and that the repository "
                "metadata is present.",
                file=sys.stderr,
            )
        else:
            print(
                f"[lcsas-restore] restore could not start: {what}\n"
                "  Check the password, --repo path, and that the "
                "repository metadata is present.",
                file=sys.stderr,
            )
        return 1

    # Exit 4 (EXIT_NOT_ALL_RESTORED, as tier 1, #875) only for
    # errors: special files this system cannot create and links the
    # target cannot hold are listed in RESTORE_FAILURES.txt but do
    # not fail the restore (#783).  Exit 2 stays argparse's usage
    # error.  #1008: restore() has said how many files were restored
    # and what the others need, as tier 1 does; nothing more here.
    if restorer.failures:
        return EXIT_NOT_ALL_RESTORED
    return 0


def _restorer(args: argparse.Namespace) -> PurePythonRestorer:
    """The restorer *args* ask for.  It reads the password file, so a
    file that cannot be read raises here (#1164: :func:`_run` says so)."""
    repo_path = Path(args.repo)
    pw_file = Path(args.password_file)

    interactive = (
        sys.stdin.isatty() if args.interactive == "auto"
        else args.interactive == "on"
    )

    mount_points: list[Path] | None = None
    if args.mount_point:
        # Search the repository's own data/ first, then each mount point
        # in the order given.
        mount_points = [repo_path / "data"] + [Path(m) for m in args.mount_point]

    # --catalog is optional; a missing path is treated the same as
    # "no catalog supplied" -- the framed prompt's catalog branch
    # gracefully degrades to the legacy line.  We pass None when
    # the path doesn't exist so the lookup helper short-circuits
    # without even trying sqlite3.connect.  #1164: nor when the check
    # itself fails (a folder above it that cannot be searched): a
    # catalog is never a reason to stop, as in tier 1.
    catalog_path: Path | None = None
    if args.catalog:
        cand = Path(args.catalog)
        try:
            found = cand.is_file()
        except OSError:
            found = False
        if found:
            catalog_path = cand
        else:
            print(
                f"[lcsas-restore] --catalog {cand} not found; "
                "prompts will show only the pack ID.",
                file=sys.stderr,
            )

    # This is the restore command: the openssl command may be used
    # for AES (see _aes_fast; its argv carries the key).
    allow_openssl_command()

    # #602: the pack cache, read from the environment as tier 1
    # reads it (restore.sh exports it).  Unset or empty: off.
    cache_env = os.environ.get("LCSAS_PACK_CACHE_DIR", "")
    pack_cache = Path(cache_env) if cache_env else None

    return PurePythonRestorer(
        repo_path=repo_path,
        password_file=pw_file,
        pack_search_paths=mount_points,
        interactive=interactive,
        catalog_path=catalog_path,
        pack_cache_dir=pack_cache,
        resume=not args.no_resume,
        meta_disc=Path(args.meta_disc) if args.meta_disc else None,
        # #950: the backup set is the --repo folder's name, as tier
        # 1 takes it: a catalog of another archive is not used.
        repo_id=repo_path.name,
    )


if __name__ == "__main__":
    sys.exit(main())
