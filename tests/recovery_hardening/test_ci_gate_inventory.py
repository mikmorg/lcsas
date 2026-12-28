"""Hardening: every skip gate a test reads is declared, and each declared run is real (#1103).

A test that self-skips is a gate: it protects nothing until something
runs it with its variable set, its tool installed or its module present.
The review of 2026-11-11 found gates no workflow ran (#694); the review of
2026-12-08 found this test only checked the variables CLAUDE.md named (8
of the ~30 the tests read), took any Makefile line that sets a variable as
proof the gate runs (``LCSAS_BURN_E2E`` passed through a hand-run target),
and left tool and module skips (attr, root, shamir-mnemonic, stock restic)
outside any inventory, which is how never-run tests slipped through.

1. An AST pass over tests/ finds every skip site -- ``pytest.skip``
   (with the ``if`` test or the ``try`` imports around it),
   ``pytest.mark.skipif``, ``pytest.importorskip`` and the ``requires_*``
   markers of tests/conftest.py -- and the gates that decide it: the
   ``LCSAS_*`` variables it reads from the environment, the tools it looks
   up with ``which``, the modules it imports or finds, and ``geteuid``
   (root).  Module-level names and helpers the condition uses are followed.
   A skip that depends only on data (a file in the tree, a parameter) is
   not a gate and is not listed.
2. Each (gate, test directory) is declared in ``GATES``: ``Runs`` names
   the workflow job that runs those tests with the gate open, ``OnRunner``
   a tool GitHub's ubuntu-24.04 image has, ``HandOnly`` a gate no job opens
   (and why), ``NotAGate`` a variable or module that is not an opt-in.
   A gate found and not declared fails; a declaration nothing needs fails.
3. Each ``Runs`` is checked against the files the gate depends on, not
   prose: the workflow fires (a push or pull_request trigger, or weekly.yml
   calls it); the job runs those tests (its directory, one of the files, or
   a root Makefile target whose recipe names one); and the job's own code
   sets the variable or matches the declared evidence.  A Makefile setter
   counts only when that job runs that target.
4. Every ``LCSAS_*`` CLAUDE.md names is a declared gate (or listed in
   ``NOT_A_GATE_IN_DOCS``), so the docs name no gate this file does not
   know.

The skip ceilings in the workflows (#1099) are the runtime half: a gate
declared ``OnRunner`` that loses its tool turns tests into skips, and the
job's ``--max-skipped`` fails.

Text-level workflow parsing, stdlib only (pattern of test_ci_workflow_parity.py).
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from tests.recovery_hardening.test_workflow_contracts import _code_lines, _on_block

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS = REPO_ROOT / "tests"
CLAUDE_MD = REPO_ROOT / "CLAUDE.md"
MAKEFILE = REPO_ROOT / "Makefile"
GITHUB = REPO_ROOT / ".github"
WORKFLOWS = GITHUB / "workflows"
RUSTIC_ACTION = GITHUB / "actions" / "install-rustic" / "action.yml"


# --------------------------------------------------------------------- #
# Declarations
# --------------------------------------------------------------------- #


@dataclass(frozen=True)
class Runs:
    """The job ``job`` of ``workflow`` runs these tests with the gate open."""

    workflow: str
    job: str
    #: Regex the job's code must match.  None for a variable: the job (or
    #: the ``via_make`` target's recipe) must set it.
    evidence: str | None = None
    #: A root Makefile target the job runs, whose recipe runs the tests.
    via_make: str | None = None
    #: The job runs the command the test only wraps (why), not the test.
    instead: str | None = None


@dataclass(frozen=True)
class OnRunner:
    """A tool on GitHub's ubuntu-24.04 image: no step installs it."""

    why: str = "preinstalled on GitHub's ubuntu-24.04 runner image"


@dataclass(frozen=True)
class HandOnly:
    """No job opens this gate: the tests behind it run by hand only."""

    why: str


@dataclass(frozen=True)
class NotAGate:
    """Read in a skip condition, but not an opt-in (a path override, stdlib)."""

    why: str


Where = Runs | OnRunner | HandOnly | NotAGate

_RUSTIC = r"uses:\s*\./\.github/actions/install-rustic"
_MAKE_DEV = r"\bmake dev\b"
_APT = r"apt-get install[^\n]*\b{}\b"

#: (gate, test directory under tests/) -> where it runs.
GATES: dict[tuple[str, str], Where] = {
    # -- LCSAS_* variables ------------------------------------------------
    ("env:LCSAS_AARCH64_PYTHON", "recovery_hardening"): Runs(
        "opt-in-gates.yml", "tier3-qemu", r"LCSAS_AARCH64_PYTHON=\S",
        via_make="test-tier3-qemu"),
    ("env:LCSAS_ZSTD_QEMU", "recovery_hardening"): Runs(
        "opt-in-gates.yml", "tier3-qemu", via_make="test-tier3-qemu"),
    ("env:LCSAS_BURN_E2E", "e2e"): HandOnly(
        "CDEmu needs the vhba kernel module and root, which GitHub runners "
        "lack: `make verify-burn-e2e` is a release-gate step run by hand on "
        "the lab VM before a tag"),
    ("env:LCSAS_COVERAGE", "recovery_hardening"): Runs(
        "audit-gate.yml", "audit-gate", r"make\s+-C\s+recovery\s+audit-gate",
        instead="the test wraps `make -C recovery coverage-c`, which audit-gate runs"),
    ("env:LCSAS_SANITIZE", "recovery_hardening"): Runs(
        "audit-gate.yml", "audit-gate", r"make\s+-C\s+recovery\s+audit-gate",
        instead="the test wraps `make -C recovery sanitize`, which audit-gate runs"),
    ("env:LCSAS_DIFF", "recovery_hardening"): Runs("opt-in-gates.yml", "diff-petabyte"),
    ("env:LCSAS_PETABYTE", "recovery_hardening"): Runs("opt-in-gates.yml", "diff-petabyte"),
    ("env:LCSAS_FAULT_INJECT", "recovery_hardening"): Runs("opt-in-gates.yml", "fault-inject"),
    ("env:LCSAS_ECC_REPAIR", "integration"): Runs("ecc-repair.yml", "ecc-repair"),
    ("env:LCSAS_FORMAT_CANARY", "recovery_hardening"): Runs("format-canary.yml", "canary"),
    ("env:LCSAS_LIVE_USB_SMOKE", "e2e"): Runs("live-usb-smoke.yml", "live-usb-smoke"),
    ("env:LCSAS_TARGET_FS", "recovery_hardening"): Runs("target-fs.yml", "target-fs"),
    ("env:LCSAS_OLD_RELEASE", "recovery_hardening"): Runs("old-release.yml", "old-release"),
    ("env:LCSAS_RESTIC_BIN", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening", r"LCSAS_RESTIC_BIN=\S"),
    # The job fetches the shipped tier-2 rustic archives into a cache of its
    # own (#1100); the variable's value is "$RUNNER_TEMP/...", which
    # _is_set does not take as a setter, so the evidence names it.
    ("env:LCSAS_RECOVERY_CACHE", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening",
        r"fetch_upstream\.sh --manifest[\s\S]*LCSAS_RECOVERY_CACHE=\$RUNNER_TEMP/"),
    ("env:LCSAS_META_BUILT_DIR", "recovery_hardening"): HandOnly(
        "set by `make meta-gate` (fetch-recovery + build-recovery: network "
        "and the zig/qemu toolchains), run by hand on the lab VM"),
    ("env:LCSAS_KEYSHARE_EXE", "recovery_hardening"): NotAGate(
        "points the wine test at another lcsas-shares.exe; the committed one "
        "is the default, and wine is the gate"),
    ("env:LCSAS_OPTIONAL_ARCHES", "recovery_hardening"): NotAGate(
        "names the targets this host may lack; not an opt-in"),
    ("env:LCSAS_OVMF_CODE", "e2e"): NotAGate(
        "firmware path for the live-USB drill, which LCSAS_LIVE_USB_SMOKE gates"),
    ("env:LCSAS_OVMF_VARS", "e2e"): NotAGate(
        "firmware path for the live-USB drill, which LCSAS_LIVE_USB_SMOKE gates"),
    ("env:LCSAS_RESTORE_BIN", "recovery_hardening"): NotAGate(
        "points a test at another tier-1 binary; without it the test uses "
        "recovery/build/ or the committed one"),
    # -- Python modules ---------------------------------------------------
    ("module:zstandard", "unit"): Runs("test.yml", "test", _MAKE_DEV),
    ("module:zstandard", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening", _MAKE_DEV),
    ("module:shamir_mnemonic", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening",
        r"--require-hashes[\s\\]*-r \.github/requirements/shamir-mnemonic\.txt"),
    ("module:ziglang", "integration"): HandOnly(
        "the test job does not install the ziglang module; bin-parity.yml "
        "cross-builds the six targets with the pinned zig instead.  Run "
        "test_recovery_orchestration.py by hand after `pip install ziglang`"),
    ("module:pty", "integration"): NotAGate("standard library (POSIX)"),
    ("module:sqlite3", "recovery_hardening"): NotAGate("standard library"),
    ("module:test_e2e", "recovery_hardening"): NotAGate(
        "recovery/tests/test_e2e.py, in this tree"),
    # -- root -------------------------------------------------------------
    ("root", "e2e"): HandOnly(
        "the CDEmu drill aid needs root to mount; the ECC self-repair case "
        "skips only AS root and runs"),
    ("root", "integration"): OnRunner(
        "the one site skips only AS root (root ignores read-only modes); "
        "runners are not root"),
    # The setuid/device cases of the reader contract and the links and
    # specials differential run in the job's last step, as root (#1100).
    # The other sites skip only AS root, and the suite's own run is not.
    ("root", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening",
        r"sudo env PATH=\"\$PATH\"[\s\S]*-m pytest[\s\S]*test_links_specials_differential\.py"),
    ("root", "unit"): OnRunner(
        "every site skips only AS root or needs a non-root user; runners "
        "are not root (the unit run has no skips)"),
    # -- tools ------------------------------------------------------------
    ("tool:rustic", "unit"): Runs("test.yml", "test", _RUSTIC),
    ("tool:rustic", "integration"): Runs("test.yml", "test", _RUSTIC),
    ("tool:rustic", "e2e"): Runs("test.yml", "test", _RUSTIC),
    ("tool:rustic", "recovery_hardening"): Runs("test.yml", "recovery-hardening", _RUSTIC),
    ("tool:xorriso", "unit"): Runs("test.yml", "test", _APT.format("xorriso")),
    ("tool:xorriso", "integration"): Runs("test.yml", "test", _APT.format("xorriso")),
    ("tool:xorriso", "e2e"): Runs("test.yml", "test", _APT.format("xorriso")),
    ("tool:xorriso", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening", _APT.format("xorriso")),
    ("tool:dvdisaster", "integration"): Runs(
        "ecc-repair.yml", "ecc-repair", _APT.format("dvdisaster")),
    ("tool:wine", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening", _APT.format("wine")),
    ("tool:qemu-aarch64-static", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening", _APT.format("qemu-user-static")),
    ("tool:qemu-arm-static", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening", _APT.format("qemu-user-static")),
    ("tool:restic", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening", r"install -m 0755 restic"),
    # Stock restic is installed only in the recovery-hardening job, which
    # runs test_restore_instructions_run.py's standard-tools runbook leg as
    # a step of its own (#1100); the other two sites take rustic or restic.
    ("tool:restic", "integration"): Runs(
        "test.yml", "recovery-hardening", r"install -m 0755 restic"),
    ("tool:/usr/bin/time", "recovery_hardening"): Runs(
        "opt-in-gates.yml", "diff-petabyte", _APT.format("time")),
    ("tool:cdemu", "e2e"): HandOnly(
        "CDEmu needs the vhba kernel module and root, which GitHub runners lack"),
    ("tool:getfattr", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening", _APT.format("attr")),
    ("tool:setfattr", "recovery_hardening"): Runs(
        "test.yml", "recovery-hardening", _APT.format("attr")),
    ("tool:bash", "unit"): OnRunner(),
    ("tool:sh", "unit"): OnRunner(),
    ("tool:sha256sum", "unit"): OnRunner("coreutils, on every Linux runner"),
    ("tool:git", "unit"): OnRunner(),
    ("tool:git", "recovery_hardening"): OnRunner(),
    ("tool:make", "unit"): OnRunner(),
    ("tool:make", "recovery_hardening"): OnRunner(),
    ("tool:mount", "recovery_hardening"): OnRunner(),
    ("tool:umount", "recovery_hardening"): OnRunner(),
    ("tool:timeout", "recovery_hardening"): OnRunner(),
    ("tool:flock", "recovery_hardening"): OnRunner(),
    ("tool:sudo", "recovery_hardening"): OnRunner(
        "runners have a non-root user with passwordless sudo"),
    ("tool:setfacl", "recovery_hardening"): OnRunner(),
    ("tool:tmux", "recovery_hardening"): OnRunner(),
    ("tool:mkfs.vfat", "recovery_hardening"): OnRunner(),
    ("tool:docker", "recovery_hardening"): OnRunner(),
    ("tool:python3", "integration"): OnRunner(),
    ("tool:openssl", "unit"): OnRunner(),
    ("tool:openssl", "integration"): OnRunner(),
    ("tool:pwsh", "integration"): OnRunner(),
    ("tool:shellcheck", "unit"): OnRunner(),
    ("tool:cc", "e2e"): OnRunner(),
    ("tool:cc", "integration"): OnRunner(),
    ("tool:cc", "recovery_hardening"): OnRunner(),
    ("tool:gcc", "e2e"): OnRunner(),
    ("tool:gcc", "integration"): OnRunner(),
    ("tool:gcc", "recovery_hardening"): OnRunner(),
    ("tool:clang", "e2e"): OnRunner(),
    ("tool:clang", "integration"): OnRunner(),
    ("tool:clang", "recovery_hardening"): OnRunner(),
}

#: LCSAS_* names CLAUDE.md uses that are not skip gates a test reads.
NOT_A_GATE_IN_DOCS: dict[str, str] = {
    # A cost acknowledgement the blind-restore make targets CHECK for; a
    # person sets it on purpose, nothing should set it for them.
    "LCSAS_BLIND_ACK_COST": "cost acknowledgement, set by a person",
    # How many examples the property tests run (#1104); no test skips
    # without it.
    "LCSAS_HYPOTHESIS_EXAMPLES":
        "example count of the long property run (opt-in-gates.yml), not a skip",
}

#: How a job runs a whole test directory.
DIR_RUNNERS: dict[str, str] = {
    "unit": r"\bmake test-unit\b",
    "integration": r"\bmake test-integration\b",
    "e2e": r"\bmake test-e2e\b",
    "recovery_hardening": r"\bpytest tests/recovery_hardening/\s",
}


# --------------------------------------------------------------------- #
# The AST pass
# --------------------------------------------------------------------- #

_ENV = re.compile(r"^LCSAS_[A-Z0-9_]+$")


def _called(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_environ(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "environ"


def _gates_in(node: ast.AST) -> set[str]:
    """The gates an expression (or a def it reaches) reads."""
    found: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            fname = _called(n.func)
            arg = _const(n.args[0]) if n.args else None
            if arg is None:
                continue
            if fname == "which":
                found.add(f"tool:{arg}")
            elif fname in ("importorskip", "find_spec"):
                found.add(f"module:{arg.split('.')[0]}")
            elif _ENV.match(arg) and (
                    fname == "getenv"
                    or (fname == "get" and isinstance(n.func, ast.Attribute)
                        and _is_environ(n.func.value))):
                found.add(f"env:{arg}")
        elif isinstance(n, ast.Subscript) and _is_environ(n.value):
            arg = _const(n.slice)
            if arg and _ENV.match(arg):
                found.add(f"env:{arg}")
        elif isinstance(n, ast.Compare) and any(_is_environ(c) for c in n.comparators):
            arg = _const(n.left)
            if arg and _ENV.match(arg):
                found.add(f"env:{arg}")
        elif isinstance(n, ast.Attribute) and n.attr == "geteuid":
            found.add("root")
    return found


def _imports(nodes: list[ast.AST]) -> set[str]:
    found: set[str] = set()
    for n in nodes:
        if isinstance(n, ast.Import):
            found |= {f"module:{a.name.split('.')[0]}" for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
            found.add(f"module:{n.module.split('.')[0]}")
    return found


class _Module:
    def __init__(self, source: str) -> None:
        self.tree = ast.parse(source)
        self.parent: dict[ast.AST, ast.AST] = {
            c: n for n in ast.walk(self.tree) for c in ast.iter_child_nodes(n)
        }
        #: module-level name -> what it is bound to (a value or a def)
        self.bound: dict[str, list[ast.AST]] = {}
        for n in self.tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.bound.setdefault(n.name, []).append(n)
                continue
            targets: list[ast.expr] = []
            value: ast.AST | None = None
            if isinstance(n, ast.Assign):
                targets, value = n.targets, n.value
            elif isinstance(n, ast.AnnAssign) and n.value is not None:
                targets, value = [n.target], n.value
            for t in targets:
                if isinstance(t, ast.Name) and value is not None:
                    self.bound.setdefault(t.id, []).append(value)

    def reach(self, node: ast.AST, depth: int = 3) -> list[ast.AST]:
        """*node* and what the module-level names it uses are bound to."""
        out, todo, seen = [node], [(node, depth)], {id(node)}
        while todo:
            cur, left = todo.pop()
            if not left:
                continue
            for n in ast.walk(cur):
                if isinstance(n, ast.Name):
                    for v in self.bound.get(n.id, []):
                        if id(v) not in seen:
                            seen.add(id(v))
                            out.append(v)
                            todo.append((v, left - 1))
        return out

    def condition(self, call: ast.Call) -> list[ast.AST]:
        """What decides whether this skip happens."""
        fname = _called(call.func)
        if fname == "importorskip":
            return [call]
        if fname == "skipif":
            cond = call.args[0] if call.args else next(
                (k.value for k in call.keywords if k.arg == "condition"), None)
            return [cond] if cond is not None else []
        # pytest.skip / pytest.mark.skip: the nearest `if` around it, or the
        # imports of the `try` whose handler it is in.
        node: ast.AST = call
        while node in self.parent:
            up = self.parent[node]
            if isinstance(up, ast.If):
                return [up.test]
            if isinstance(up, ast.ExceptHandler):
                tr = self.parent[up]
                body = tr.body if isinstance(tr, ast.Try) else []
                return [s for s in body if isinstance(s, (ast.Import, ast.ImportFrom))]
            if isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return []
            node = up
        return []

    def sites(self) -> list[tuple[int, set[str]]]:
        """(line, gates) of every skip site in the module."""
        out = []
        for n in ast.walk(self.tree):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr in ("skip", "skipif", "importorskip")):
                continue
            cond = self.condition(n)
            gates = _imports(cond)
            for c in cond:
                for reached in self.reach(c):
                    gates |= _gates_in(reached)
            out.append((n.lineno, gates))
        return out


def _marker_tools(conftest: Path) -> dict[str, str]:
    """{marker: tool} from tests/conftest.py's _REQUIRED_BINARIES."""
    for n in ast.parse(conftest.read_text(encoding="utf-8")).body:
        if isinstance(n, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "_REQUIRED_BINARIES" for t in n.targets):
            assert isinstance(n.value, ast.Dict)
            out = {}
            for k, v in zip(n.value.keys, n.value.values, strict=True):
                assert isinstance(v, ast.Tuple)
                out[str(_const(k))] = str(_const(v.elts[0]))
            return out
    raise AssertionError("tests/conftest.py lost _REQUIRED_BINARIES -- parser broken?")


def skip_gates(tests: Path = TESTS) -> dict[tuple[str, str], set[str]]:
    """{(gate, test directory): {"file:line", ...}} for every skip gate."""
    markers = _marker_tools(tests / "conftest.py")
    found: dict[tuple[str, str], set[str]] = {}
    for path in sorted(tests.rglob("*.py")):
        if path == tests / "conftest.py":
            continue  # its markers count where a test uses them
        rel = path.relative_to(tests).as_posix()
        where = rel.split("/")[0] if "/" in rel else ""
        mod = _Module(path.read_text(encoding="utf-8"))
        for line, gates in mod.sites():
            for g in gates:
                found.setdefault((g, where), set()).add(f"{rel}:{line}")
        for n in ast.walk(mod.tree):
            used = (n.attr if isinstance(n, ast.Attribute)
                    else n.id if isinstance(n, ast.Name) else None)
            if used in markers:
                found.setdefault((f"tool:{markers[used]}", where), set()).add(
                    f"{rel}:{getattr(n, 'lineno', 0)}")
    return found


# --------------------------------------------------------------------- #
# Workflow facts
# --------------------------------------------------------------------- #


def _job_code(workflow: Path) -> dict[str, str]:
    """{job: its code lines (comments dropped)} of a workflow."""
    lines = _code_lines(workflow.read_text(encoding="utf-8"))
    jobs: dict[str, list[str]] = {}
    current: str | None = None
    try:
        start = lines.index("jobs:")
    except ValueError:
        return {}
    for line in lines[start + 1:]:
        if not line.startswith(" "):
            break
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if m:
            current = m.group(1)
            jobs[current] = []
        elif current:
            jobs[current].append(line)
    return {k: "\n".join(v) for k, v in jobs.items()}


def _fires(workflow: Path) -> bool:
    """A push/pull_request trigger, or weekly.yml calls it."""
    on = _on_block(workflow.read_text(encoding="utf-8"))
    if {"push", "pull_request"} & set(on):
        return True
    weekly = "\n".join(_code_lines((WORKFLOWS / "weekly.yml").read_text(encoding="utf-8")))
    return re.search(rf"uses:\s*\./\.github/workflows/{re.escape(workflow.name)}\b",
                     weekly) is not None


def _is_set(var: str, text: str) -> bool:
    # `VAR=1 cmd` / `export VAR=1` / `VAR: "1"` (YAML env).  Not `$VAR`,
    # not `VAR != 1` (a check is not a setter).
    return re.search(
        rf"(?<![$\w]){re.escape(var)}(=|:[ \t]+)[\"']?[^\s\"'$]", text
    ) is not None


def _make_recipe(target: str) -> str:
    """The recipe lines of a root Makefile target."""
    out: list[str] = []
    inside = False
    for line in MAKEFILE.read_text(encoding="utf-8").splitlines():
        if re.match(rf"^{re.escape(target)}\s*:(?!=)", line):
            inside = True
            continue
        if inside:
            if line.startswith("\t"):
                out.append(line)
            elif line.strip() and not line.startswith("#"):
                break
    return "\n".join(out)


def runs_problems(gate: str, test_dir: str, sites: set[str], decl: Runs) -> list[str]:
    """Why ``decl`` is not true of the repository, or [] if it is."""
    wf = WORKFLOWS / decl.workflow
    label = f"{gate} in tests/{test_dir}: {decl.workflow} job {decl.job!r}"
    if not wf.is_file():
        return [f"{label}: no such workflow"]
    if not _fires(wf):
        return [f"{label}: the workflow has no push/pull_request trigger and "
                "weekly.yml does not call it, so it never runs"]
    job = _job_code(wf).get(decl.job)
    if job is None:
        return [f"{label}: no such job"]
    problems: list[str] = []
    files = {f"tests/{s.rsplit(':', 1)[0]}" for s in sites}
    recipe = ""
    if decl.via_make is not None:
        recipe = _make_recipe(decl.via_make)
        if not re.search(rf"\bmake\s+{re.escape(decl.via_make)}\b", job):
            problems.append(f"{label}: does not run `make {decl.via_make}`")
        if not any(f in recipe for f in files):
            problems.append(f"{label}: `make {decl.via_make}` runs none of {sorted(files)}")
    elif decl.instead is None and not (
            re.search(DIR_RUNNERS.get(test_dir, r"(?!)"), job)
            or any(f in job for f in files)):
        problems.append(f"{label}: runs neither tests/{test_dir}/ nor any of {sorted(files)}")
    if decl.evidence is not None:
        if not re.search(decl.evidence, job):
            problems.append(f"{label}: its code does not match {decl.evidence!r}")
    elif gate.startswith("env:") and not (_is_set(gate[4:], job)
                                          or _is_set(gate[4:], recipe)):
        problems.append(f"{label}: neither the job nor a make target it runs sets {gate[4:]}")
    return problems


# --------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------- #

FOUND = skip_gates()


def test_the_ast_pass_finds_the_known_gates() -> None:
    """Derived lists must not go quietly empty."""
    assert len(FOUND) >= 50, f"found only {len(FOUND)} gates -- extractor broken?"
    for gate in (("env:LCSAS_DIFF", "recovery_hardening"),
                 ("env:LCSAS_BURN_E2E", "e2e"),
                 ("tool:wine", "recovery_hardening"),
                 ("tool:rustic", "integration"),
                 ("module:shamir_mnemonic", "recovery_hardening"),
                 ("root", "recovery_hardening")):
        assert gate in FOUND, f"{gate} not found -- extractor broken?"


def test_every_skip_gate_is_declared() -> None:
    undeclared = sorted(set(FOUND) - set(GATES))
    assert not undeclared, (
        "These skip gates are read by tests but declared nowhere, so nothing "
        "says whether any job opens them (#1103).  Add each to GATES: Runs("
        "<workflow>, <job>) if a job runs them, HandOnly(<why>) if none does:\n  "
        + "\n  ".join(f"{g} in tests/{d}: {sorted(FOUND[(g, d)])[:3]}"
                      for g, d in undeclared)
    )


def test_every_declaration_is_still_needed() -> None:
    stale = sorted(set(GATES) - set(FOUND))
    assert not stale, f"GATES declares {stale}, which no test reads any more: drop them"


def test_every_declared_run_is_real() -> None:
    problems = [
        msg
        for (gate, test_dir), decl in sorted(GATES.items())
        if isinstance(decl, Runs) and (gate, test_dir) in FOUND
        for msg in runs_problems(gate, test_dir, FOUND[(gate, test_dir)], decl)
    ]
    assert not problems, "Declared runs that do not happen:\n  " + "\n  ".join(problems)


def test_claude_md_names_no_undeclared_gate() -> None:
    named = set(re.findall(r"\bLCSAS_[A-Z0-9_]+\b", CLAUDE_MD.read_text(encoding="utf-8")))
    assert len(named) >= 3, "CLAUDE.md names no LCSAS_* variables -- regex broken?"
    declared = {g[4:] for g, _ in GATES if g.startswith("env:")}
    unknown = sorted(named - declared - set(NOT_A_GATE_IN_DOCS))
    assert not unknown, (
        f"CLAUDE.md names {unknown}, which no test reads as a skip gate and "
        "NOT_A_GATE_IN_DOCS does not list"
    )
    stale = sorted(set(NOT_A_GATE_IN_DOCS) - named)
    assert not stale, f"NOT_A_GATE_IN_DOCS lists {stale}, which CLAUDE.md no longer names"


def test_extractor_on_a_sample(tmp_path: Path) -> None:
    """The AST pass itself, on every shape of skip it reads."""
    tests = tmp_path / "tests"
    (tests / "unit").mkdir(parents=True)
    (tests / "conftest.py").write_text(
        '_REQUIRED_BINARIES = {"requires_rustic": ("rustic", "no rustic")}\n')
    (tests / "unit" / "test_x.py").write_text(
        "import os, shutil, pytest\n"
        "_WINE = shutil.which('wine')\n"
        "def _ok():\n"
        "    return os.environ.get('LCSAS_A') == '1' and _WINE is not None\n"
        "@pytest.mark.skipif(not _ok(), reason='x')\n"
        "def test_a(): pass\n"
        "def test_b():\n"
        "    if 'LCSAS_B' not in os.environ:\n"
        "        pytest.skip('opt-in')\n"
        "def test_c():\n"
        "    try:\n"
        "        import shamir_mnemonic\n"
        "    except ImportError:\n"
        "        pytest.skip('no module')\n"
        "def test_d():\n"
        "    if os.geteuid() != 0:\n"
        "        pytest.skip('root')\n"
        "@pytest.mark.requires_rustic\n"
        "def test_e(): pass\n"
        "def test_f():\n"
        "    pytest.importorskip('zstandard')\n"
        "def test_g(tmp_path):\n"
        "    if not (tmp_path / 'x').exists():\n"
        "        pytest.skip('data, not a gate')\n"
    )
    got = {g for g, d in skip_gates(tests) if d == "unit"}
    assert got == {"env:LCSAS_A", "tool:wine", "env:LCSAS_B", "module:shamir_mnemonic",
                   "root", "tool:rustic", "module:zstandard"}, got


def test_a_makefile_setter_alone_is_not_a_run() -> None:
    """#1103: LCSAS_BURN_E2E is set only by a hand-run make target; a job
    that runs the directory without setting it must not count."""
    sites = FOUND[("env:LCSAS_BURN_E2E", "e2e")]
    assert runs_problems("env:LCSAS_BURN_E2E", "e2e", sites, Runs("test.yml", "test")), (
        "a job that only runs `make test-e2e` was taken as opening LCSAS_BURN_E2E"
    )
    assert runs_problems("env:LCSAS_DIFF", "recovery_hardening",
                         FOUND[("env:LCSAS_DIFF", "recovery_hardening")],
                         Runs("test.yml", "recovery-hardening"))


def test_rustic_install_lives_only_in_the_action() -> None:
    """The pinned rustic install exists once, in .github/actions/install-rustic
    (#693): it was pasted into five jobs, and a bump had to find them all."""
    assert RUSTIC_ACTION.is_file(), f"missing {RUSTIC_ACTION}"
    assert "releases/download/v${RUSTIC_VERSION}" in RUSTIC_ACTION.read_text()
    pasted = sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in GITHUB.rglob("*.yml")
        if p != RUSTIC_ACTION
        and "rustic-rs/rustic/releases/download" in p.read_text(encoding="utf-8")
    )
    assert not pasted, (
        f"{pasted} download a pinned rustic themselves.  Use "
        "`uses: ./.github/actions/install-rustic` (after actions/checkout) "
        "so the pin lives in one place (#693)."
    )
    users = [
        p.name
        for p in (GITHUB / "workflows").glob("*.yml")
        if "uses: ./.github/actions/install-rustic" in p.read_text(encoding="utf-8")
    ]
    # test.yml, windows-e2e, macos-e2e, live-usb-smoke, opt-in-gates.
    assert len(users) >= 5, f"only {users} use the install-rustic action"
