"""#969: every method of the real rustic adapter has a real-binary test.

``SubprocessRusticRunner`` is the one real adapter behind the
``RusticRunner`` seam; the unit tests use doubles.  The rule: each of its
public methods is called on a ``SubprocessRusticRunner`` by a test in
``tests/integration/test_rustic_runner_real.py``, which runs the real
``rustic`` (``requires_rustic``).  A method added to the adapter without
such a test fails here.  The first run of that file found ``backup``
unable to read rustic 0.11's output.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from lcsas.rustic.wrapper import SubprocessRusticRunner

_REAL = (Path(__file__).resolve().parents[1] / "integration"
         / "test_rustic_runner_real.py")


def _adapter_methods() -> set[str]:
    """The rustic operations the adapter defines itself (its base class
    adds helpers such as ``check_binary``)."""
    return {
        name for name, value in vars(SubprocessRusticRunner).items()
        if not name.startswith("_") and inspect.isfunction(value)
    }


def _is_requires_rustic(node: ast.expr) -> bool:
    """``pytest.mark.requires_rustic`` (or the conftest ``requires_rustic``)."""
    return (isinstance(node, ast.Attribute) and node.attr == "requires_rustic") \
        or (isinstance(node, ast.Name) and node.id == "requires_rustic")


def _module_marked(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "pytestmark"
                for t in node.targets):
            value = node.value
            marks = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
            if any(_is_requires_rustic(m) for m in marks):
                return True
    return False


def _called_in_tests(tree: ast.Module) -> dict[str, set[str]]:
    """Method name -> the test functions that call it, directly or through
    a module helper (``_repo`` calls ``init_repo``)."""
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

    def calls(fn: ast.FunctionDef, seen: set[str]) -> set[str]:
        out: set[str] = set()
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute):
                out.add(node.func.attr)
            elif isinstance(node.func, ast.Name) and node.func.id in funcs \
                    and node.func.id not in seen:
                out |= calls(funcs[node.func.id], seen | {node.func.id})
        return out

    found: dict[str, set[str]] = {}
    for name, fn in funcs.items():
        if name.startswith("test_"):
            for method in calls(fn, {name}):
                found.setdefault(method, set()).add(name)
    return found


def test_real_binary_file_runs_rustic() -> None:
    tree = ast.parse(_REAL.read_text(encoding="utf-8"))
    assert _module_marked(tree), (
        f"{_REAL.name} must be marked requires_rustic: its tests run the "
        "real binary")
    assert "SubprocessRusticRunner" in _REAL.read_text(encoding="utf-8")


def test_every_adapter_method_has_a_real_binary_test() -> None:
    methods = _adapter_methods()
    assert methods >= {"init_repo", "backup", "snapshots", "restore"}, (
        f"the scan found {sorted(methods)}: it is broken")
    called = _called_in_tests(ast.parse(_REAL.read_text(encoding="utf-8")))
    untested = sorted(m for m in methods if m not in called)
    assert not untested, (
        f"SubprocessRusticRunner.{', '.join(untested)} has no test in "
        f"tests/integration/{_REAL.name} that runs the real rustic: add "
        "one (#969)")
