"""Contract tests: commands printed in the burned docs must match reality.

The recovery manuals (``recovery/docs/*.txt``, ``docs/workflows/*.md``)
are burned onto every meta-disc and followed literally by an heir on a
machine with nothing else installed.  These tests pin the doc-quoted
paths and commands to the actual tool interfaces so drift is caught at
commit time, not decades later (UX-04; contract-test home intended by
UX-02).
"""

from __future__ import annotations

import argparse
import ast
import re
from pathlib import Path

from tests.contract.renames import RENAMES

REPO_ROOT = Path(__file__).resolve().parents[2]


def _recovery_docs() -> list[Path]:
    # The owner's recovery records moved off the disc to
    # docs/development/recovery/ (#724); they stay under these checks.
    return sorted((REPO_ROOT / "recovery" / "docs").glob("*.txt")) + sorted(
        (REPO_ROOT / "docs" / "development" / "recovery").glob("*.txt")
    )


def _workflow_docs() -> list[Path]:
    return sorted((REPO_ROOT / "docs" / "workflows").glob("*.md"))


def _all_docs() -> list[Path]:
    """Every prose doc an heir or operator might follow."""
    return sorted((REPO_ROOT / "docs").rglob("*.md")) + _recovery_docs()


def _tier1_map() -> dict[str, tuple[str, str] | None]:
    """Extract the ``tier1_map`` literal from ``meta/builder.py``.

    The mapping is a function-local variable inside
    ``MetaVolumeBuilder._bundle_tier1_binaries`` so it cannot be
    imported; parse it out of the AST instead of hardcoding the
    triples here (the whole point is to follow the builder).
    """
    src = (REPO_ROOT / "src" / "lcsas" / "meta" / "builder.py").read_text()
    for node in ast.walk(ast.parse(src)):
        target: ast.expr | None = None
        if isinstance(node, ast.AnnAssign):
            target = node.target
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        if (
            isinstance(target, ast.Name)
            and target.id == "tier1_map"
            and getattr(node, "value", None) is not None
        ):
            mapping = ast.literal_eval(node.value)  # type: ignore[attr-defined]
            assert isinstance(mapping, dict) and mapping
            return mapping
    raise AssertionError("tier1_map literal not found in src/lcsas/meta/builder.py")


def test_no_legacy_windows_triple_in_docs() -> None:
    """On-disc Windows paths must use the rust triple, never the
    legacy short-arch name.

    The backslash form (``...x86_64-windows\\...``) is by definition an
    on-disc Windows path; the meta-builder bundles binaries under the
    rust triple (``x86_64-pc-windows-gnu``), so any legacy backslash
    path in a burned manual sends the heir to a directory that does
    not exist.  Forward-slash references to the *source-tree* build
    dir (``recovery/bin/x86_64-windows/``) remain legitimate.
    """
    legacy = "x86_64-windows" + "\\"
    offenders = []
    for doc in _recovery_docs() + _workflow_docs():
        for lineno, line in enumerate(doc.read_text().splitlines(), 1):
            if legacy in line:
                offenders.append(f"{doc.relative_to(REPO_ROOT)}:{lineno}: {line.strip()}")
    assert not offenders, (
        "legacy on-disc windows path (x86_64-windows\\) in docs:\n"
        + "\n".join(offenders)
    )

    # Every on-disc windows bin dir the docs DO name must be a
    # rust-triple key of the meta-builder's tier1_map.  Design-plan
    # docs (*_PLAN.txt) may sketch dirs for targets that do not ship
    # yet (e.g. the Phase W5 msvcrt fallbacks), so only the
    # heir-facing manuals and workflow docs are held to the map.
    triples = set(_tier1_map())
    win_dir = re.compile(r"bin\\([A-Za-z0-9_.-]*windows[A-Za-z0-9_.-]*)\\")
    bad = []
    for doc in _recovery_docs() + _workflow_docs():
        if doc.name.endswith("_PLAN.txt"):
            continue
        for lineno, line in enumerate(doc.read_text().splitlines(), 1):
            for match in win_dir.finditer(line):
                if match.group(1) not in triples:
                    bad.append(
                        f"{doc.relative_to(REPO_ROOT)}:{lineno}: bin\\{match.group(1)}\\"
                    )
    assert not bad, (
        "on-disc windows bin dir not a tier1_map rust triple:\n" + "\n".join(bad)
    )


_INVOKE = re.compile(r"\b(?:python3?|py)(?:\.exe)?\s+\S*python_reader\.py")



def _reader_flags() -> tuple[argparse.ArgumentParser, set[str], set[str]]:
    """The Python reader's parser, and its option strings: those that
    take a value, and those that take none.  Taken from the parser
    itself (``_python_reader_cli.build_parser``), so a flag the reader
    gains or loses is a flag the docs are held to at once."""
    from lcsas.restore._python_reader_cli import PROG, build_parser

    parser = build_parser(PROG)
    value: set[str] = set()
    plain: set[str] = set()
    for action in parser._actions:
        (plain if action.nargs == 0 else value).update(action.option_strings)
    return parser, value, plain


def _is_continued(line: str) -> bool:
    """True when ``line`` ends with a CMD ``^`` or sh ``\\`` line
    continuation (a *lone* trailing char — ``E:\\`` is a drive path,
    not a continuation)."""
    stripped = line.rstrip()
    if not stripped or stripped[-1] not in "^\\":
        return False
    return len(stripped) == 1 or stripped[-2] in " \t"


def _extract_invocations(text: str) -> list[tuple[int, str]]:
    """Return ``(lineno, full_command)`` for every doc-quoted
    python_reader.py run, joining continuation lines."""
    lines = text.splitlines()
    found: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        match = _INVOKE.search(lines[i])
        if match is None:
            i += 1
            continue
        start = i
        first = lines[i][match.start():]
        # Inline-code mentions end at the closing backtick; anything
        # after it is prose, not part of the command.
        first = first.split("`", 1)[0]
        parts = [first]
        cur = first
        while _is_continued(cur) and i + 1 < len(lines):
            i += 1
            cur = lines[i]
            parts.append(cur)
        joined = " ".join(
            part.rstrip().rstrip("^\\").strip() for part in parts
        )
        found.append((start + 1, joined))
        i += 1
    return found


def test_standalone_restorer_invocations_use_real_flags() -> None:
    """Every doc-quoted python_reader.py command must use the
    script's real interface: ``--repo``, ``--password-file`` and
    ``--restore-folder`` are all ``required=True`` and there are NO positional
    arguments, so a positional invocation makes argparse error out.
    Each flag must be one of the parser's own, spelled in full (argparse
    would take an abbreviation; the docs must not teach one), and the
    parser must take the command line.
    ``--help``-style mentions are exempt.
    """
    parser, value_flags, plain_flags = _reader_flags()
    assert {"--repo", "--meta-disc", "--no-resume"} <= value_flags | plain_flags
    problems = []
    for doc in _all_docs():
        for lineno, cmd in _extract_invocations(doc.read_text()):
            where = f"{doc.relative_to(REPO_ROOT)}:{lineno}"
            tokens = [t.strip("`'\"") for t in cmd.split()]
            tokens = [t for t in tokens if t]
            script_idx = next(
                idx for idx, t in enumerate(tokens) if "python_reader.py" in t
            )
            args = tokens[script_idx + 1:]
            # Bare references ("run `python3 python_reader.py`,
            # see ...") and --help pointers are mentions, not commands
            # an heir would copy verbatim.
            if not args or "--help" in args:
                continue
            before = len(problems)
            for flag in ("--repo", "--password-file", "--restore-folder"):
                if flag not in args:
                    problems.append(f"{where}: missing {flag} in: {cmd}")
            idx = 0
            while idx < len(args):
                tok = args[idx]
                if tok in value_flags:
                    idx += 2
                elif tok.startswith("-"):
                    if tok not in plain_flags:
                        problems.append(f"{where}: unknown flag {tok} in: {cmd}")
                    idx += 1
                else:
                    problems.append(f"{where}: positional argument {tok!r} in: {cmd}")
                    idx += 1
            if len(problems) == before:
                try:
                    parser.parse_args(args)
                except SystemExit:
                    problems.append(f"{where}: the reader's parser refuses: {cmd}")
    assert not problems, (
        "doc-quoted python_reader.py commands diverge from the real CLI:\n"
        + "\n".join(problems)
    )


def _meta_build_parser_flags() -> set[str]:
    """Option strings the real ``lcsas meta build`` subparser accepts.

    Root-parser flags (``--config``, ``--catalog``, ...) are deliberately
    NOT included: argparse rejects them after the subcommand, so a doc
    quoting ``lcsas meta build --config ...`` sends the operator to an
    ``unrecognized arguments`` error.
    """
    from lcsas.cli.main import build_parser

    parser: argparse.ArgumentParser = build_parser()
    for path in ("meta", "build"):
        sub = next(
            a for a in parser._actions
            if isinstance(a, argparse._SubParsersAction)
        )
        parser = sub.choices[path]
    return {
        opt for action in parser._actions for opt in action.option_strings
    }


_META_BUILD = re.compile(r"\blcsas(?:\s+\S+)*?\s+meta\s+build\b")


def _extract_meta_build_commands(text: str) -> list[tuple[int, str]]:
    """Return ``(lineno, args_after_meta_build)`` for every doc-quoted
    ``lcsas ... meta build`` command, joining inline-code spans and
    ``\\``-continuations that run onto following lines."""
    lines = text.splitlines()
    found: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        match = _META_BUILD.search(lines[i])
        if match is None:
            i += 1
            continue
        start = i
        in_code = "`" in lines[i][: match.start()]
        parts = [lines[i][match.end():]]
        # The command continues onto the next line while an opened
        # inline-code span has no closing backtick, or the line ends
        # with a shell continuation.
        while i + 1 < len(lines) and (
            (in_code and "`" not in parts[-1]) or _is_continued(parts[-1])
        ):
            i += 1
            parts.append(lines[i])
        if in_code:
            parts[-1] = parts[-1].split("`", 1)[0]
        joined = " ".join(
            part.rstrip().rstrip("^\\").strip() for part in parts
        )
        found.append((start + 1, joined))
        i += 1
    return found


def test_meta_build_flags_in_docs_exist() -> None:
    """Every ``lcsas meta build --<flag>`` mention in the burned docs
    must use a flag the real argparse subparser defines (UX-03).

    This is the gate that kills the ``--recovery-boot`` class of
    failure: BOOT.txt shipped that phantom flag on every meta disc for
    a long time, and nothing checked doc-quoted build commands against
    the CLI.
    """
    real = _meta_build_parser_flags()
    assert "--output" in real  # introspection self-check
    problems = []
    for doc in _all_docs():
        for lineno, cmd in _extract_meta_build_commands(doc.read_text()):
            for token in cmd.split():
                token = token.strip("`'\"[]")
                if not token.startswith("--"):
                    continue
                flag = token.split("=", 1)[0].rstrip(".,;:)")
                if flag not in real:
                    problems.append(
                        f"{doc.relative_to(REPO_ROOT)}:{lineno}: "
                        f"flag {flag} not accepted by `lcsas meta build`"
                    )
    assert not problems, (
        "doc-quoted `lcsas meta build` commands use flags the real CLI "
        "rejects:\n" + "\n".join(problems)
    )


def _restore_sh_help_text() -> str:
    """Extract the ``--help`` heredoc from ``recovery/scripts/restore.sh``."""
    src = (REPO_ROOT / "recovery" / "scripts" / "restore.sh").read_text()
    match = re.search(
        r"-h\|--help\)\s*\n\s*cat <<EOF\n(.*?)\nEOF\n", src, re.DOTALL
    )
    assert match is not None, "could not locate the --help heredoc in restore.sh"
    return match.group(1)


def test_restore_sh_help_starts_from_meta() -> None:
    """The ``--help`` QUICK START must route the operator to the META
    disc (UX-06).

    Data discs carry python_reader.py, docs and packs — never
    restore.sh; only the LCSAS_META disc does (RESTORE.txt).  The old
    "Insert ANY data disc" step 1 walked a first-time heir straight
    into ``sh: can't open /mnt/restore.sh``.
    """
    help_text = _restore_sh_help_text()
    assert "QUICK START" in help_text
    assert "Insert the disc labelled LCSAS_META" in help_text, (
        "--help QUICK START step 1 must start from the LCSAS_META disc "
        "(the only disc that carries restore.sh)"
    )
    assert "ANY data disc" not in help_text, (
        "--help QUICK START must not tell the operator to insert a data "
        "disc: data discs do not carry restore.sh (recovery/docs/RESTORE.txt)"
    )


# ────────────────────────────────────────────────────────────────────
#  restore.sh flags + lcsas CLI flags: docs-vs-reality gates (UX-02)
# ────────────────────────────────────────────────────────────────────

# A doc-quoted restore.sh *invocation*: a token ending exactly in
# ``restore.sh``.  Prose mentions (``restore.sh,``) and file:line
# citations (``restore.sh:368``) fail the lookahead and are skipped.
_RESTORE_SH_INVOKE = re.compile(
    r"(?:^|[\s`('\"])((?:[A-Za-z0-9_.$~{}/<>-]*/)?restore\.sh)(?=$|[\s`)'\"])"
)

_FLAG_TOKEN = re.compile(r"--[a-z][a-z-]*")

# Intentional counter-examples the restore.sh flag gate must skip:
# (corpus-name suffix, command substring).  Use only for docs that
# deliberately show a WRONG command to warn against it.
_RESTORE_SH_ALLOWLIST: set[tuple[str, str]] = set()


def _accepted_restore_sh_flags() -> set[str]:
    """Long flags the real restore.sh flag loop accepts (parsed from
    the ``case "$1" in`` arms, so future flags are picked up
    automatically)."""
    src = (REPO_ROOT / "recovery" / "scripts" / "restore.sh").read_text()
    match = re.search(r"while \[ \$# -gt 0 \]; do\n(.*?)\ndone\n", src, re.DOTALL)
    assert match is not None, "flag-parsing while-loop not found in restore.sh"
    flags = set(re.findall(r"(--[a-z][a-z-]*)\)", match.group(1)))
    assert "--help" in flags, f"sanity: parsed flag set looks wrong: {flags}"
    return flags


def _extract_restore_sh_commands(text: str) -> list[tuple[int, str]]:
    """Return ``(lineno, args_after_script)`` for every doc-quoted
    restore.sh invocation, joining continuation lines and stopping at
    a closing inline-code backtick."""
    lines = text.splitlines()
    found: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        match = _RESTORE_SH_INVOKE.search(lines[i])
        if match is None:
            i += 1
            continue
        start = i
        parts = [lines[i][match.end():].split("`", 1)[0]]
        while _is_continued(parts[-1]) and i + 1 < len(lines):
            i += 1
            parts.append(lines[i].split("`", 1)[0])
        joined = " ".join(part.rstrip().rstrip("^\\").strip() for part in parts)
        found.append((start + 1, joined))
        i += 1
    return found


def _rendered_heir_docs(tmp_path: Path) -> dict[str, str]:
    """Render every *generated* doc that carries restore commands.

    The artifact is the contract (UX-02): the gate scans the rendered
    text an heir actually reads off the disc, not the template source.
    Uses a split-key config so the share-card pre-step blocks render.
    """
    from lcsas.config.settings import LCSASConfig, RepositoryConfig
    from lcsas.meta.builder import MetaVolumeBuilder
    from lcsas.staging.metadata import HolographicInjector

    config = LCSASConfig(
        mirror_base_path=tmp_path / "mirror",
        staging_path=tmp_path / "staging",
        db_path=tmp_path / "db.db",
        key_split=True,
        key_threshold=2,
        key_shares=5,
        repositories={
            "family": RepositoryConfig(
                name="family",
                mirror_path=tmp_path / "mirror" / "family",
                password_file=Path("/keys/family.key"),
            ),
        },
    )
    root = tmp_path / "data-disc"
    root.mkdir()
    injector = HolographicInjector(root)
    injector.write_start_here(config)
    injector.write_key_info(config)
    injector.write_restore_instructions()
    docs = {
        f"<data-disc>/{name}": (root / name).read_text(encoding="utf-8")
        for name in (
            "START_HERE.txt",
            "PASSWORD_INFO.txt",
            "RESTORE_INSTRUCTIONS.txt",
        )
    }
    builder = MetaVolumeBuilder(tmp_path / "meta", config=config)
    docs["<meta>/START_HERE.txt"] = builder._render_meta_start_here(config)
    docs["<meta-noconfig>/START_HERE.txt"] = builder._render_meta_start_here(None)
    docs["<meta>/PASSWORD_INFO.txt"] = builder._render_meta_password_info(config)

    # UX-09: the generated whole-archive Recovery Card carries per-OS
    # restore.sh commands — hold them to the same flag contract.
    from lcsas.cli.main import _estate_card_text

    docs["<estate-card>"] = _estate_card_text(
        owner="Jane Smith",
        description="Family photos 2000-2025",
        technical_contact="Bob (bob@example.org)",
        repositories=["family"],
        key_storage_hints="Safe deposit box #1234",
        key_split=True,
        key_threshold=2,
        key_shares=5,
        label_prefix="LCSAS",
        disc_count=8,
        card_date="2026-06-13",
    )
    return docs


def test_restore_sh_doc_commands_use_only_real_flags(tmp_path: Path) -> None:
    """Every ``--flag`` in a doc-quoted restore.sh command — static
    manuals AND generated heir docs — must be a flag restore.sh's
    parser accepts (UX-02).

    This is the gate that kills the phantom-flag class of failure:
    PASSWORD_INFO.txt shipped ``./restore.sh --restore-folder ~/restored`` for a
    long time while restore.sh accepted no such flag, dead-ending the
    heir right after the hardest step (password reconstruction).
    """
    accepted = _accepted_restore_sh_flags()

    corpus: dict[str, str] = {
        str(doc.relative_to(REPO_ROOT)): doc.read_text()
        for doc in (
            *_all_docs(),
            REPO_ROOT / "src" / "lcsas" / "meta" / "combine_shares.py",
        )
    }
    corpus.update(_rendered_heir_docs(tmp_path))

    problems = []
    flagged_commands = 0
    for name, text in corpus.items():
        for lineno, cmd in _extract_restore_sh_commands(text):
            if any(
                name.endswith(suffix) and substr in cmd
                for suffix, substr in _RESTORE_SH_ALLOWLIST
            ):
                continue
            flags = _FLAG_TOKEN.findall(cmd)
            flagged_commands += bool(flags)
            for flag in flags:
                if flag not in accepted:
                    problems.append(
                        f"{name}:{lineno}: restore.sh does not accept "
                        f"{flag}: restore.sh {cmd}"
                    )
    # Extractor self-check: the corpus is known to contain flagged
    # restore.sh commands (e.g. PASSWORD_INFO's --password-file STEP 2); a count
    # of zero means the scanner broke, not that the docs are clean.
    assert flagged_commands >= 3, (
        f"extractor self-check: only {flagged_commands} restore.sh "
        "commands with flags found across the corpus — scanner broken?"
    )
    assert not problems, (
        "doc-quoted restore.sh commands use flags the real script "
        "rejects:\n" + "\n".join(problems)
    )


_LCSAS_CMD = re.compile(r"(?:^|[\s`$('\"])lcsas\s+")


def _extract_lcsas_commands(text: str) -> list[tuple[int, str]]:
    """Return ``(lineno, args_after_lcsas)`` for every doc-quoted
    ``lcsas`` command (``lcsas-restore`` etc. do not match)."""
    lines = text.splitlines()
    found: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        match = _LCSAS_CMD.search(lines[i])
        if match is None:
            i += 1
            continue
        start = i
        parts = [lines[i][match.end():].split("`", 1)[0]]
        while _is_continued(parts[-1]) and i + 1 < len(lines):
            i += 1
            parts.append(lines[i].split("`", 1)[0])
        joined = " ".join(part.rstrip().rstrip("^\\").strip() for part in parts)
        found.append((start + 1, joined))
        i += 1
    return found


def _lcsas_parser_walk(tokens: list[str]) -> list[str]:
    """Walk doc-quoted ``lcsas`` args through the real argparse tree;
    return a description of every flag the CLI would reject.

    Descends subparsers as subcommand tokens appear and validates each
    ``--flag`` against the parser *at that level* — argparse rejects a
    root flag placed after a subcommand, so position matters.  The
    walk stops at the first unrecognized positional (its arity is
    unknowable from prose).
    """
    from lcsas.cli.main import build_parser

    parser: argparse.ArgumentParser = build_parser()
    problems: list[str] = []
    path = ["lcsas"]
    i = 0
    while i < len(tokens):
        tok = tokens[i].strip("`'\",;:()[]")
        if not tok:
            i += 1
            continue
        if re.fullmatch(r"--[a-zA-Z][a-zA-Z0-9-]*(=.*)?", tok):
            flag = tok.split("=", 1)[0]
            opts = {
                opt: action
                for action in parser._actions
                for opt in action.option_strings
            }
            if flag not in opts:
                problems.append(f"`{' '.join(path)}` does not accept {flag}")
                i += 1
                continue
            consumes_value = "=" not in tok and opts[flag].nargs != 0
            i += 2 if consumes_value else 1
            continue
        sub = next(
            (
                action
                for action in parser._actions
                if isinstance(action, argparse._SubParsersAction)
            ),
            None,
        )
        if sub is not None and tok in sub.choices:
            parser = sub.choices[tok]
            path.append(tok)
            i += 1
            continue
        break
    return problems


def test_lcsas_cli_flags_in_recovery_docs_exist() -> None:
    """Every ``lcsas <sub> --flag`` mention in ``recovery/docs/`` must
    resolve against the real argparse tree (UX-02 Assertion 3 —
    generalizes the UX-03 ``meta build`` gate to every subcommand).

    Red-first catch: PHYSICAL_DISC_VALIDATION.txt quoted
    ``lcsas burn ... --catalog <catalog>``, but ``--catalog`` is a
    root-parser flag that argparse rejects after the subcommand.
    """
    # Walker self-checks against known shapes so a silent breakage of
    # the walker cannot turn the gate into a no-op.
    assert _lcsas_parser_walk(["burn", "--catalog", "x"]), (
        "walker self-check: --catalog after the burn subcommand must be "
        "rejected (root flags are invalid post-subcommand)"
    )
    assert not _lcsas_parser_walk(["--catalog", "x", "burn", "--session", "latest"])

    problems = []
    for doc in _recovery_docs():
        for lineno, cmd in _extract_lcsas_commands(doc.read_text()):
            problems.extend(
                f"{doc.relative_to(REPO_ROOT)}:{lineno}: {prob} | lcsas {cmd}"
                for prob in _lcsas_parser_walk(cmd.split())
            )
    assert not problems, (
        "doc-quoted lcsas commands use flags the real CLI rejects:\n"
        + "\n".join(problems)
    )


def test_split_key_python_fallback_matches_bundle_layout(tmp_path: Path) -> None:
    """The split-key heir docs must offer the per-target CPython
    bundled on the META disc for the combiner pre-step, and the
    documented path must match the layout restore.sh itself probes
    and the meta-builder ships (UX-02).

    Fallback chain pinned: lcsas-shares (static, primary) → system
    python3 → bundled ``recovery/bin/<platform>/python/bin/python3``.
    """
    fallback = "recovery/bin/<platform>/python/bin/python3"
    docs = _rendered_heir_docs(tmp_path)
    # #1001: the by-hand steps are in the data disc's PASSWORD_INFO.txt
    # only; its START_HERE.txt points at it.  #1032 Q7a: the META disc's
    # two pages point at the data disc's.
    assert fallback not in docs["<data-disc>/START_HERE.txt"]
    assert ("PASSWORD_INFO.txt on this disc has the steps."
            in docs["<data-disc>/START_HERE.txt"])
    for name in ("<meta>/START_HERE.txt", "<meta>/PASSWORD_INFO.txt"):
        flat = " ".join(docs[name].split())
        assert fallback not in docs[name], name
        assert "highest-numbered data disc" in flat, name
        assert "PASSWORD_INFO.txt" in flat, name
    for name in ("<data-disc>/PASSWORD_INFO.txt",):
        text = docs[name]
        idx = text.find(fallback)
        assert idx != -1, (
            f"{name}: no bundled-python fallback for the combiner "
            "pre-step — an heir on a host without python3 dead-ends"
        )
        assert "combine_shares.py" in text[idx : idx + 200], (
            f"{name}: the bundled-python fallback must run "
            "combine_shares.py"
        )
        # The example platform folder named in the doc must be a real
        # bundled target, or the heir hunts for a directory that does
        # not exist.
        assert "x86_64-unknown-linux-musl" in text, (
            f"{name}: the doc must name a real example platform folder"
        )
    assert "x86_64-unknown-linux-musl" in _tier1_map()

    # Layout agreement: restore.sh's tier-3 probe and the documented
    # combiner fallback must point into the same bundle tree
    # (recovery/bin/<target>/python/bin/python3 — see
    # MetaVolumeBuilder._bundle_upstream_binaries).
    restore_sh = (REPO_ROOT / "recovery" / "scripts" / "restore.sh").read_text()
    assert "/bin/$TARGET/python/bin/python3" in restore_sh, (
        "restore.sh no longer probes recovery/bin/<target>/python/bin/"
        "python3 — update the heir-doc fallback path to the new layout"
    )


def test_no_stdin_password_claim_for_standalone() -> None:
    """The generated standalone restorer never prompts for the
    password (``--password-file`` is required); the docs must not
    claim otherwise near a python_reader mention."""
    claim = re.compile(r"prompts?\s+for\s+the\s+password", re.IGNORECASE)
    offenders = []
    for doc in _all_docs():
        lines = doc.read_text().splitlines()
        for i, line in enumerate(lines):
            if "python_reader" not in line:
                continue
            for j in range(i, min(i + 4, len(lines))):
                if claim.search(lines[j]):
                    offenders.append(
                        f"{doc.relative_to(REPO_ROOT)}:{j + 1}: {lines[j].strip()}"
                    )
    assert not offenders, (
        "stdin-password claim near python_reader mention:\n"
        + "\n".join(offenders)
    )


def test_architecture_md_no_phantom_disc_readback_claim() -> None:
    """BURN-02 doc gate: architecture.md must not claim a post-burn
    full-disc per-pack SHA-256 read-back.

    The BURN-04 device read-back that exists (``burn/device_verify.py``)
    hashes the whole burned image and compares it with the stage-time
    ISO hash; it does not verify each pack individually.  Per-pack
    verification is the staging-time content hash of every pack and the
    on-demand ``catalog validate --content`` for mounted discs.
    """
    text = (REPO_ROOT / "docs" / "architecture.md").read_text()
    assert (
        "read-back the entire disc and verify SHA-256 of every pack"
        not in text
    ), (
        "docs/architecture.md claims a post-burn per-pack disc read-back "
        "that is not implemented (BURN-02/BURN-04)"
    )


def test_disc_confidentiality_doc_present_and_linked() -> None:
    """FUP-03 docs gate: the stolen-disc threat model must exist and be
    referenced from the owner-facing docs so it cannot rot out of the set."""
    doc = REPO_ROOT / "docs" / "DISC_CONFIDENTIALITY.md"
    assert doc.is_file(), "docs/DISC_CONFIDENTIALITY.md is missing (FUP-03)"

    estate = (REPO_ROOT / "docs" / "ESTATE_PLANNING.md").read_text()
    assert "DISC_CONFIDENTIALITY.md" in estate, (
        "docs/ESTATE_PLANNING.md must reference DISC_CONFIDENTIALITY.md"
    )


# ────────────────────────────────────────────────────────────────────
#  Commands named by the CLI's own help and messages, the README and
#  doc code blocks; label examples everywhere
# ────────────────────────────────────────────────────────────────────

# Strings under src/ where "lcsas" is the program named in prose, not the
# start of a command: (file suffix, phrase).
_PROSE_LCSAS_MENTIONS: set[tuple[str, str]] = {
    ("src/lcsas/db/connection.py", "another lcsas command"),
    ("src/lcsas/db/connection.py", "another lcsas process"),
}


def _subparsers_of(parser: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    return next(
        (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)),
        None,
    )


def _phantom_subcommand(tokens: list[str]) -> str | None:
    """Walk doc-quoted ``lcsas`` args down the real subcommand tree; describe
    the first word that names no subcommand, or return None.

    Flags (and the values they take) are skipped wherever they stand;
    ``_lcsas_parser_walk`` checks them.  The walk stops, satisfied, at the
    first token that is not a bare lowercase word (``<label>``, a path,
    ``...``) or at a command with no subcommands of its own, whose
    positionals cannot be judged from prose.
    """
    from lcsas.cli.main import build_parser

    parser: argparse.ArgumentParser = build_parser()
    path = ["lcsas"]
    i = 0
    while i < len(tokens):
        tok = tokens[i].strip("`'\",.;:()[]")
        if tok.startswith("-"):
            opts = {opt: a for a in parser._actions for opt in a.option_strings}
            action = opts.get(tok.split("=", 1)[0])
            takes_value = action is not None and action.nargs != 0 and "=" not in tok
            i += 2 if takes_value else 1
            continue
        sub = _subparsers_of(parser)
        if sub is None or not re.fullmatch(r"[a-z][a-z0-9-]*", tok):
            return None
        if tok not in sub.choices:
            return f"`{' '.join(path)}` has no subcommand {tok!r}"
        parser = sub.choices[tok]
        path.append(tok)
        i += 1
    return None


def _cli_help_texts() -> list[tuple[str, str]]:
    """``(where, text)`` for every help, description and epilog string in
    the real argparse tree, including each subcommand's one-line help."""
    from lcsas.cli.main import build_parser

    texts: list[tuple[str, str]] = []

    def walk(parser: argparse.ArgumentParser, path: str) -> None:
        for attr in ("description", "epilog"):
            value = getattr(parser, attr)
            if value:
                texts.append((f"{path} ({attr})", value))
        for action in parser._actions:
            if action.help and action.help != argparse.SUPPRESS:
                name = "/".join(action.option_strings) or action.dest
                texts.append((f"{path} {name}", action.help))
            if isinstance(action, argparse._SubParsersAction):
                for choice in action._choices_actions:
                    if choice.help:
                        texts.append((f"{path} {choice.dest}", choice.help))
                for name, sub in action.choices.items():
                    walk(sub, f"{path} {name}")

    walk(build_parser(), "help: lcsas")
    return texts


def _src_string_literals(*, docstrings: bool) -> list[tuple[str, str]]:
    """``(file:line, text)`` for every string literal under ``src/lcsas``.

    F-strings are rendered with ``<value>`` standing in for each field, so
    a command split by a ``{...}`` still reads as one command.
    """
    found: list[tuple[str, str]] = []
    for path in sorted((REPO_ROOT / "src" / "lcsas").rglob("*.py")):
        rel = path.relative_to(REPO_ROOT)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skip: set[int] = set()
        if not docstrings:
            for node in ast.walk(tree):
                if isinstance(
                    node,
                    ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
                ):
                    first = node.body[0] if node.body else None
                    if (
                        isinstance(first, ast.Expr)
                        and isinstance(first.value, ast.Constant)
                        and isinstance(first.value.value, str)
                    ):
                        skip.add(id(first.value))
        # ast.walk is breadth-first, so a JoinedStr is seen before its parts.
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                skip.update(id(part) for part in node.values)
                text = "".join(
                    part.value if isinstance(part, ast.Constant) else "<value>"
                    for part in node.values
                )
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in skip
            ):
                text = node.value
            else:
                continue
            found.append((f"{rel}:{node.lineno}", text))
    return found


def _fenced_code(text: str) -> str:
    """Keep only the lines inside Markdown ``` fences; every other line is
    blanked so line numbers still match the file."""
    out: list[str] = []
    inside = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            inside = not inside
            out.append("")
            continue
        out.append(line if inside else "")
    return "\n".join(out)


def _lcsas_command_problems(corpus: list[tuple[str, str]]) -> tuple[list[str], int]:
    """Check every ``lcsas ...`` command in *corpus* for phantom
    subcommands and misplaced or unknown flags.

    Returns the problems found and how many commands were checked.
    """
    problems: list[str] = []
    checked = 0
    for where, text in corpus:
        for suffix, phrase in _PROSE_LCSAS_MENTIONS:
            if where.split(":", 1)[0].endswith(suffix):
                text = text.replace(phrase, "")
        # A "renamed" refusal names the retired command on purpose (#934).
        for r in RENAMES:
            if r.kind == "command":
                text = text.replace(f"{r.old} was renamed", "")
        for lineno, cmd in _extract_lcsas_commands(text):
            checked += 1
            tokens = cmd.split()
            found = _lcsas_parser_walk(tokens)
            phantom = _phantom_subcommand(tokens)
            if phantom:
                found.insert(0, phantom)
            problems.extend(f"{where} (line {lineno}): {p} | lcsas {cmd}" for p in found)
    return problems, checked


def test_phantom_subcommand_walker_self_check() -> None:
    """The walker must catch a phantom subcommand at any depth and accept
    real paths, or the gates below silently pass."""
    assert _phantom_subcommand(["catalog", "locations", "<label>"])
    assert _phantom_subcommand(["migrate"])
    assert _phantom_subcommand(["restore", "instead."])
    assert not _phantom_subcommand(["volume", "impact", "<label>"])
    assert not _phantom_subcommand(["--config", "x.toml", "password", "split", "--repo", "family"])
    assert not _phantom_subcommand(["verify", "LCSAS_BD25_2026_0001", "--disc"])


def test_lcsas_commands_in_cli_help_and_messages_exist() -> None:
    """Every ``lcsas ...`` command named in the CLI's help, descriptions,
    epilogs and the messages and generated text under ``src/`` must use
    real subcommands, with each flag accepted where it stands.

    Red-first catches: a failed disc read told owners to run
    ``lcsas catalog locations <label>`` (no such subcommand); a password split
    warning said ``lcsas migrate``; DISC_CARE.txt, burned on every disc,
    quoted ``lcsas verify --isos`` (no such flag); and two key messages put
    ``--config`` after the subcommand, which argparse rejects.  Docstrings
    are left out: they may show a wrong command on purpose.
    """
    corpus = _cli_help_texts() + _src_string_literals(docstrings=False)
    problems, checked = _lcsas_command_problems(corpus)
    # Extractor self-check: help and messages name dozens of commands.
    assert checked >= 30, f"only {checked} lcsas commands found — extractor broken?"
    assert not problems, (
        "CLI help or messages name lcsas commands the real CLI rejects:\n"
        + "\n".join(problems)
    )


def test_lcsas_commands_in_readme_and_doc_code_blocks_exist() -> None:
    """Every ``lcsas ...`` command in a fenced code block of README.md or
    ``docs/**/*.md`` must use real subcommands and flags.

    Prose is not checked: it may name a command in order to say that it
    does not exist (``there is no `lcsas events` CLI``).
    """
    docs = [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").rglob("*.md"))]
    corpus = [
        (str(doc.relative_to(REPO_ROOT)), _fenced_code(doc.read_text(encoding="utf-8")))
        for doc in docs
    ]
    problems, checked = _lcsas_command_problems(corpus)
    assert checked >= 30, f"only {checked} lcsas commands found — extractor broken?"
    assert not problems, (
        "doc code blocks name lcsas commands the real CLI rejects:\n"
        + "\n".join(problems)
    )


# Label-shaped text that is not an example of a generated label:
# (file suffix, text).
_LABEL_ALLOWLIST: set[tuple[str, str]] = {
    # Quotes, verbatim, the directory name a burn-iso test fixture uses.
    ("docs/workflows/burn-iso-portable.md", "ARCHIVE_TEST_0001"),
    # Quotes what File Explorer shows for a CD: the 16-character volume
    # name, the label cut short, which is why restore.bat reads the full
    # label from VOLUME_INFO.txt (#605).
    ("recovery/docs/RESTORE_WINDOWS.txt", "LCSAS_CD700_2026"),
}


def _label_media_tokens() -> dict[str, str]:
    """Media token as it appears in a generated label, per media type,
    taken from the real generator (``MDISC100`` -> ``MD100``)."""
    from lcsas.config.media import MediaType
    from lcsas.utils.labels import generate_volume_label

    tokens: dict[str, str] = {}
    for media in MediaType:
        label = generate_volume_label("P", media.label_name, 1)
        tokens[media.name] = label[len("P_"):].rsplit("_", 2)[0]
    return tokens


def test_label_examples_match_the_generator() -> None:
    """Every volume label example in CLI help, ``src/`` strings
    (docstrings included), README.md and the docs must be one that
    ``generate_volume_label`` can produce: ``{PREFIX}_{MEDIA}_{YYYY}_{SEQ}``
    with the media token shortened as the generator does and SEQ of at
    least four digits.

    Red-first catch: the CLI help and README showed
    ``ARCHIVE_MDISC100_0001`` (no year, unshortened media) and
    ``ARCHIVE_MD_2026_001``; labels.py's own docstring showed
    ``LCSAS_BD_2026_0001`` for BD25.
    """
    tokens = _label_media_tokens()
    assert tokens["MDISC100"] == "MD100" and tokens["BD25"] == "BD25"
    alternation = "|".join(
        re.escape(t) for t in sorted(set(tokens.values()), key=len, reverse=True)
    )
    valid = re.compile(rf"[A-Z0-9][A-Z0-9_]*?_(?:{alternation})_\d{{4}}_\d{{4,}}")
    # Loose on purpose, to catch stale shapes too: any upper-case word that
    # carries a media-ish token (full name, short form or bare family) and
    # ends in a number.
    cores = {*tokens, *tokens.values(), "BD", "MD", "BX", "CD", "MDISC", "BDXL", "TEST"}
    core_alt = "|".join(re.escape(c) for c in sorted(cores, key=len, reverse=True))
    candidate = re.compile(
        rf"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*?_(?:{core_alt})(?:_[A-Z0-9]+)*?_\d{{3,}}\b"
    )

    corpus = _cli_help_texts() + _src_string_literals(docstrings=True)
    for doc in [REPO_ROOT / "README.md", *_all_docs()]:
        corpus.append((str(doc.relative_to(REPO_ROOT)), doc.read_text(encoding="utf-8")))

    bad = []
    seen = 0
    from_help = 0
    for where, text in corpus:
        for match in candidate.finditer(text):
            label = match.group(0)
            if any(
                where.split(":", 1)[0].endswith(suffix) and label == allowed
                for suffix, allowed in _LABEL_ALLOWLIST
            ):
                continue
            seen += 1
            from_help += where.startswith("help:")
            if not valid.fullmatch(label):
                line = text.count("\n", 0, match.start()) + 1
                bad.append(f"{where} (line {line}): {label}")
    assert from_help >= 1, "self-check: no label example found in the CLI help"
    assert seen >= 10, f"self-check: only {seen} label examples found — scanner broken?"
    assert not bad, (
        "label examples the generator cannot produce "
        "(expected {PREFIX}_{MEDIA}_{YYYY}_{SEQ}, e.g. LCSAS_BD25_2026_0001):\n"
        + "\n".join(bad)
    )


def test_session_list_status_help_names_the_schema_statuses() -> None:
    """``lcsas session list --status`` must take exactly the burn
    session statuses LCSAS shows, and the session-list line in
    stage-and-burn.md must match it.

    Red-first catch: the help and the doc offered ABORTED, which the
    schema's CHECK rejects (an aborted burn session is recorded as CLEANED).
    """
    from lcsas.cli.main import build_parser
    from lcsas.db.schema import SQL_CREATE_BURN_SESSIONS

    check = re.search(r"CHECK \(status IN \(([^)]*)\)\)", SQL_CREATE_BURN_SESSIONS)
    assert check, "self-check: burn_sessions status CHECK not found"
    statuses = re.findall(r"'([A-Z]+)'", check.group(1))
    # Stored since schema v13; how far a session is, is worked out.
    assert statuses == ["STAGED", "CLEANED"]
    statuses[1:1] = ["PARTIAL", "COMPLETE"]

    root_sub = _subparsers_of(build_parser())
    assert root_sub is not None
    session_sub = _subparsers_of(root_sub.choices["session"])
    assert session_sub is not None
    sess_list = session_sub.choices["list"]
    named = next(list(a.choices) for a in sess_list._actions
                 if "--status" in a.option_strings)
    assert named == statuses, f"--status takes {named}, LCSAS shows {statuses}"

    doc = (REPO_ROOT / "docs" / "workflows" / "stage-and-burn.md").read_text(encoding="utf-8")
    line = re.search(r"`lcsas session list \[--status <([A-Z|]+)>\]`", doc)
    assert line, "self-check: session list line not found in stage-and-burn.md"
    assert line.group(1).split("|") == statuses


def test_repo_flag_help_says_names_not_ids() -> None:
    """Every ``--repo`` flag takes repository names; no help text may
    call them IDs."""
    from lcsas.cli.main import build_parser

    seen = 0

    def walk(parser: argparse.ArgumentParser, path: str) -> list[str]:
        bad: list[str] = []
        nonlocal seen
        for action in parser._actions:
            if "--repo" in action.option_strings:
                seen += 1
                if re.search(r"\bIDs?\b", action.help or ""):
                    bad.append(f"{path}: {action.help}")
            if isinstance(action, argparse._SubParsersAction):
                for name, sub in action.choices.items():
                    bad.extend(walk(sub, f"{path} {name}"))
        return bad

    bad = walk(build_parser(), "lcsas")
    assert seen >= 5, f"self-check: only {seen} --repo flags found"
    assert not bad, "--repo help calls repository names IDs:\n" + "\n".join(bad)
