"""Build tier 3, the Python reader (``python_reader.py``), from source modules.

Concatenates the modules of :data:`INLINED` (``_aes_pure.py``,
``_aes_fast.py``, ``_zstd_pure.py``, ``_disc_search.py`` and
``restic_fallback.py``) into a single file that can be placed on every
data disc.  Their imports of each other are removed by one rule,
:func:`_inline_imports`.  The output has no imports from the ``lcsas``
package — it is completely self-contained and can run with nothing but
Python ≥ 3.10 stdlib (plus optional ``zstandard``).

Usage::

    from lcsas.restore.standalone_builder import build_standalone

    text = build_standalone()
    Path("python_reader.py").write_text(text)

The generated script supports CLI usage::

    python3 python_reader.py --repo /path/to/cache \\
        --password-file password.txt --restore-folder /output
"""

from __future__ import annotations

import ast
import re
import textwrap
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent

#: The modules of the single file, in order: a module may import only the
#: ones before it (:func:`_inline_imports`).
INLINED: tuple[str, ...] = (
    "_aes_pure", "_aes_fast", "_zstd_pure", "_disc_search", "restic_fallback",
)

_PACKAGE = "lcsas.restore."


def build_standalone() -> str:
    """Return the text of a self-contained python_reader.py.

    Reads each module of :data:`INLINED` from this directory, in that
    order, removes its imports of the earlier ones (:func:`_inline_imports`)
    and its header (:func:`_strip_header`), and concatenates them after
    :data:`_HEADER` and before the ``__main__`` CLI block.
    """
    bodies = [
        "\n".join(_strip_header(
            _inline_imports((_SRC_DIR / f"{name}.py").read_text(), name)))
        for name in INLINED
    ]
    return _HEADER + "\n\n".join(bodies) + "\n\n" + _CLI_BLOCK


#: One source line with its ending, as the tokenizer counts lines.
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")


def _inline_imports(source: str, module: str) -> str:
    """Return *source*, the text of the inlined *module*, with its
    imports of the earlier inlined modules removed.

    In the single file those modules' names are already defined above,
    so ``from lcsas.restore.X import a, b as c`` is removed wherever it
    is (a lazy import inside a function or an ``except`` too): each
    ``a as c`` becomes ``c = a`` at the import's indent, and a plain
    name or ``a as a`` leaves nothing.

    An import the single file cannot do without is refused with a
    ValueError naming ``src/lcsas/restore/<module>.py:<line>``: an
    lcsas module that is not inlined, or not inlined before *module*;
    ``import lcsas...``; a relative import; ``import *``; an import
    sharing its line with other code; and a removal that would leave a
    block empty.
    """
    where = f"src/lcsas/restore/{module}.py"
    if module not in INLINED:
        raise ValueError(f"{where}: {module} is not an inlined module")
    earlier = INLINED[:INLINED.index(module)]
    # Lines as ast numbers them: ended by \n, \r\n or \r only.
    # (str.splitlines also breaks on form feed, \x85, U+2028 and
    # others, which would shift every removal onto the wrong line.)
    lines = _LINE.findall(source)
    tree = ast.parse(source)

    # Each import to remove -> its lines (first, last; 1-based) and the
    # bindings that replace them.
    removed: dict[ast.stmt, tuple[int, int, list[str]]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "lcsas":
                    raise ValueError(
                        f"{where}:{node.lineno}: import {alias.name}: only "
                        "'from lcsas.restore.X import ...' can be inlined")
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level:
            raise ValueError(
                f"{where}:{node.lineno}: a relative import cannot be inlined")
        name = node.module or ""
        if name.split(".")[0] != "lcsas":
            continue
        leaf = name.removeprefix(_PACKAGE)
        if leaf == name or leaf not in INLINED:
            raise ValueError(
                f"{where}:{node.lineno}: {name} is not an inlined module")
        if leaf not in earlier:
            raise ValueError(
                f"{where}:{node.lineno}: {name} is not inlined before {module}")
        if any(alias.name == "*" for alias in node.names):
            raise ValueError(
                f"{where}:{node.lineno}: import * from {name} cannot be inlined")
        first, last = node.lineno, node.end_lineno or node.lineno
        # The offsets count UTF-8 bytes.
        indent = lines[first - 1].encode()[:node.col_offset].decode()
        after = lines[last - 1].encode()[node.end_col_offset or 0:].decode().strip()
        if indent.strip() or (after and not after.startswith("#")):
            raise ValueError(
                f"{where}:{node.lineno}: the import of {name} shares a line "
                "with other code")
        removed[node] = (first, last, [
            f"{indent}{alias.asname} = {alias.name}\n"
            for alias in node.names
            if alias.asname and alias.asname != alias.name
        ])

    # A block left with no statement would not compile.
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if (isinstance(block, list) and block
                    and not isinstance(node, ast.Module)
                    and all(stmt in removed and not removed[stmt][2]
                            for stmt in block)):
                raise ValueError(
                    f"{where}:{getattr(node, 'lineno', block[0].lineno)}: "
                    "removing its imports of inlined modules leaves this "
                    "block empty")

    for first, last, binding in sorted(removed.values(), reverse=True):
        lines[first - 1:last] = binding
    return "".join(lines)


def _strip_header(source: str) -> list[str]:
    """Strip leading docstring and ``from __future__`` imports."""
    lines = source.splitlines()
    out: list[str] = []
    skipping_docstring = False
    past_header = False

    for line in lines:
        stripped = line.strip()
        # Inside a multi-line docstring — keep skipping until close
        if skipping_docstring:
            if '"""' in stripped:
                skipping_docstring = False
            continue
        # Skip blank lines at top
        if not past_header and not stripped:
            continue
        # Skip module docstring
        if not past_header and stripped.startswith('"""'):
            if stripped.count('"""') >= 2:
                # Single-line docstring
                continue
            skipping_docstring = True
            continue
        # Skip __future__ imports
        if stripped.startswith("from __future__"):
            continue
        past_header = True
        out.append(line)

    return out


_HEADER = textwrap.dedent("""\
    #!/usr/bin/env python3
    # ═══════════════════════════════════════════════════════════════════
    #  LCSAS Python reader (recovery tier 3)
    #
    #  This file is AUTO-GENERATED from:
    #    - src/lcsas/restore/_aes_pure.py   (AES-256-CTR implementation)
    #    - src/lcsas/restore/_aes_fast.py   (native AES-256-CTR selector)
    #    - src/lcsas/restore/_zstd_pure.py  (pure-Python zstd decompressor)
    #    - src/lcsas/restore/_disc_search.py  (finds packs on the discs)
    #    - src/lcsas/restore/restic_fallback.py  (restic repository reader)
    #
    #  It restores data from a restic/rustic repository using ONLY
    #  Python 3 standard library.  zstd-compressed (rustic v2 default)
    #  repositories decompress via the built-in pure-Python decoder; the
    #  'zstandard' package is used instead when Python can import it
    #  (~100x faster).
    #
    #  Usage:
    #    python3 python_reader.py --repo /path/to/cache \\\\
    #        --password-file password.txt --restore-folder /path/to/output
    #
    #  NO pip packages, NO native binaries, NO internet REQUIRED.
    #
    #  AES-256-CTR uses a native OpenSSL when one is safe and passes a
    #  known-answer test: the libcrypto library (ctypes; Windows, and
    #  glibc Pythons on Linux) or the 'openssl' command.  Else pure
    #  Python at ~0.15 MB/s (about 2 hours per GB).  The log line
    #  "AES-256-CTR: using ..." says which.
    #
    #  The 'openssl' command takes the repository's data key (not the
    #  password) on its command line.  Other users of this computer can
    #  read it while it runs, and a computer with process accounting or
    #  an exec audit log keeps it in that log.  On such a computer run
    #  with LCSAS_TIER3_AES=pure (slow) to keep the key off the command
    #  line:
    #    LCSAS_TIER3_AES=pure python3 python_reader.py ...
    #
    #  Requires Python 3.10 or newer (stdlib only).
    # ═══════════════════════════════════════════════════════════════════
    from __future__ import annotations

    import sys

    if sys.version_info < (3, 10):
        sys.exit(
            "This restore script needs Python 3.10 or newer. "
            f"You are running {sys.version.split()[0]}. "
            "Use the bundled python3 from the META disc instead "
            "(see START_HERE.txt)."
        )


""")

_CLI_BLOCK = textwrap.dedent("""\
    # ── CLI entry point ──────────────────────────────────────────────

    def _cli_main() -> None:
        import argparse

        parser = argparse.ArgumentParser(
            description="LCSAS tier-3 Python reader: restores a restic/rustic repository",
            epilog=(
                "Place this script on every data disc so that data can be "
                "restored even without the META disc or any native binaries."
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
        parser.epilog += (
            "  LCSAS_PACK_CACHE_DIR names a folder to copy each data "
            "disc into once it is found, so no disc has to go back in "
            "later (unset or empty: no copy)."
        )

        for tok in sys.argv[1:]:
            if tok == "--target" or tok.startswith("--target="):
                # argparse's own usage-error exit (2), as for any
                # other bad argument.
                parser.exit(
                    2,
                    "python_reader.py: --target was renamed: "
                    "use --restore-folder\\n",
                )

        args = parser.parse_args()

        repo_path = Path(args.repo)
        pw_file = Path(args.password_file)

        if not repo_path.is_dir():
            parser.error(f"Repository path not found: {repo_path}")
        if not pw_file.is_file():
            parser.error(f"Password file not found: {pw_file}")

        if args.interactive == "auto":
            interactive = sys.stdin.isatty()
        else:
            interactive = args.interactive == "on"

        mount_points: list[Path] | None = None
        if args.mount_point:
            # Search the repository's own data/ first, then each mount point
            # in the order given.
            mount_points = [repo_path / "data"] + [Path(m) for m in args.mount_point]

        # --catalog is optional; a missing path is treated the same as
        # "no catalog supplied" -- the framed prompt's catalog branch
        # gracefully degrades to the legacy line.  We pass None when
        # the path doesn't exist so the lookup helper short-circuits
        # without even trying sqlite3.connect.
        catalog_path: Path | None = None
        if args.catalog:
            cand = Path(args.catalog)
            if cand.is_file():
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

        restorer = PurePythonRestorer(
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

        if args.info:
            import pprint
            info = restorer.repo_info()
            pprint.pprint(info)
            return

        if args.list_snapshots:
            snaps = restorer.list_snapshots()
            if not snaps:
                print("No snapshots found.", file=sys.stderr)
                return
            for snap in snaps:
                print(
                    f"{snap.snapshot_id[:12]}  {snap.time}  "
                    f"{snap.hostname}  {', '.join(snap.paths)}"
                )
            if restorer.unreadable_snapshots:
                # #1064: tier 1's line.
                print(f"({len(restorer.unreadable_snapshots)} snapshot "
                      "file(s) could not be read; see the warnings above)")
            return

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
        try:
            restorer.restore(target=target, snapshot_id=snapshot_id)
        except KeyboardInterrupt:
            print("\\n[lcsas-restore] aborted by user.", file=sys.stderr)
            sys.exit(130)
        except RestoreAbortedError as exc:
            # #658: 'q' or end of input at the disc prompt (exit 75, as
            # in tier 1), or a full target filesystem (exit 74, as in
            # tier 1).  Must come before the catch-all below.
            print(f"[lcsas-restore] {exc}", file=sys.stderr)
            sys.exit(exc.exit_code)
        except NoKeyUnlockedError as exc:
            # #805: a key file rejected the password: exit 77, as tier 1
            # does (EXIT_WRONG_PASSWORD), so restore.sh can ask again.
            # Key files that are all unreadable are no password verdict:
            # exit 1 below.
            if not exc.rejected:
                print(f"[lcsas-restore] restore could not start: {exc}",
                      file=sys.stderr)
                sys.exit(1)
            print(f"[lcsas-restore] wrong password: {exc}", file=sys.stderr)
            sys.exit(EXIT_WRONG_PASSWORD)
        except SnapshotChoiceError as exc:
            # #1064: "latest" not taken while a snapshot file could not
            # be read (tier 1's words, exit 1).
            print(exc, file=sys.stderr)
            sys.exit(1)
        except Exception as exc:
            # #1064: say what stopped it, and whether anything was
            # restored; the password is named only while no key file
            # had unlocked the repository.
            what = f"{type(exc).__name__}: {exc}"
            if restorer.walk_started:
                print(
                    f"[lcsas-restore] the restore stopped: {what}\\n"
                    "  The files restored before it are in place; the same "
                    "command run again carries on where it stopped.",
                    file=sys.stderr,
                )
            elif restorer.key_unlocked:
                print(
                    f"[lcsas-restore] restore could not start: {what}\\n"
                    "  Check the --repo path, and that the repository "
                    "metadata is present.",
                    file=sys.stderr,
                )
            else:
                print(
                    f"[lcsas-restore] restore could not start: {what}\\n"
                    "  Check the password, --repo path, and that the "
                    "repository metadata is present.",
                    file=sys.stderr,
                )
            sys.exit(1)

        # Exit 4 (EXIT_NOT_ALL_RESTORED, as tier 1, #875) only for
        # errors: special files this system cannot create and links the
        # target cannot hold are listed in RESTORE_FAILURES.txt but do
        # not fail the restore (#783).  Exit 2 stays argparse's usage
        # error.  #1008: restore() has said how many files were restored
        # and what the others need, as tier 1 does; nothing more here.
        if restorer.failures:
            sys.exit(EXIT_NOT_ALL_RESTORED)


    if __name__ == "__main__":
        _cli_main()
""")
