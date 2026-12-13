"""Unit tests for the standalone restorer builder."""

from __future__ import annotations

import ast
import re
import runpy

import pytest

from lcsas.restore.standalone_builder import (
    INLINED,
    _inline_imports,
    _strip_header,
    build_standalone,
)

# ── _strip_header tests ────────────────────────────────────────────


class TestStripHeader:
    """Tests for the header-stripping helper."""

    def test_strips_single_line_docstring(self):
        src = '"""Module docstring."""\nimport os\n'
        result = _strip_header(src)
        assert result == ["import os"]

    def test_strips_multiline_docstring(self):
        src = '"""First line.\n\nMore info.\n"""\nimport os\n'
        result = _strip_header(src)
        assert result == ["import os"]

    def test_strips_future_import(self):
        src = "from __future__ import annotations\nimport os\n"
        result = _strip_header(src)
        assert result == ["import os"]

    def test_strips_leading_blank_lines(self):
        src = "\n\n\nimport os\n"
        result = _strip_header(src)
        assert result == ["import os"]

    def test_preserves_body_blank_lines(self):
        src = "import os\n\nimport sys\n"
        result = _strip_header(src)
        assert result == ["import os", "", "import sys"]

    def test_preserves_indentation(self):
        src = "def foo():\n    pass\n"
        result = _strip_header(src)
        assert result == ["def foo():", "    pass"]

    def test_triple_quote_inside_body_not_stripped(self):
        """A triple-quoted string in the body must NOT be stripped."""
        src = 'import os\n\nx = """hello"""\ny = 1\n'
        result = _strip_header(src)
        # The line should be preserved (may have escaping differences)
        assert any('hello' in line for line in result)
        assert "y = 1" in result

    def test_docstring_then_future_then_code(self):
        src = '"""Doc."""\nfrom __future__ import annotations\nimport os\n'
        result = _strip_header(src)
        assert result == ["import os"]

    def test_multiline_docstring_with_triple_quotes_inside(self):
        """Closing triple-quote of docstring should not re-enter skip mode."""
        src = '"""\nLine 1.\nLine 2.\n"""\nimport os\n'
        result = _strip_header(src)
        assert result == ["import os"]


# ── build_standalone tests ─────────────────────────────────────────


class TestBuildStandalone:
    """Tests for the full build_standalone() output."""

    @pytest.fixture(scope="class")
    def standalone_text(self):
        """Build the standalone text once for all tests in this class."""
        return build_standalone()

    def test_is_valid_python(self, standalone_text):
        """The output must compile without syntax errors."""
        tree = ast.parse(standalone_text)
        assert tree.body

    def test_no_lcsas_imports(self, standalone_text):
        """The output must not reference the lcsas package."""
        matches = re.findall(r"^(?:from|import)\s+lcsas\b", standalone_text, re.MULTILINE)
        assert matches == [], f"Found lcsas imports: {matches}"

    def test_contains_aes_symbols(self, standalone_text):
        """Key symbols from _aes_pure.py must be present."""
        for symbol in ("aes_ctr", "aes_encrypt_block", "key_schedule"):
            assert symbol in standalone_text, f"Missing AES symbol: {symbol}"

    def test_contains_restorer_class(self, standalone_text):
        """PurePythonRestorer must be defined in the output."""
        assert "class PurePythonRestorer" in standalone_text

    def test_contains_cli_block(self, standalone_text):
        """The CLI entry point must be present."""
        assert "_cli_main" in standalone_text
        assert '__name__ == "__main__"' in standalone_text

    def test_starts_with_shebang(self, standalone_text):
        assert standalone_text.startswith("#!/usr/bin/env python3")

    def test_has_future_annotations(self, standalone_text):
        """Exactly one ``from __future__ import annotations`` line."""
        count = standalone_text.count("from __future__ import annotations")
        assert count == 1, f"Expected 1 __future__ import, found {count}"

    def test_minimum_length(self, standalone_text):
        """Sanity check: output should be substantial."""
        lines = standalone_text.splitlines()
        assert len(lines) > 500, f"Only {len(lines)} lines — too short"

    def test_no_duplicate_class_definitions(self, standalone_text):
        """Should not have duplicate class defs from bad concatenation."""
        class_defs = re.findall(r"^class (\w+)", standalone_text, re.MULTILINE)
        dupes = [c for c in class_defs if class_defs.count(c) > 1]
        assert dupes == [], f"Duplicate class definitions: {set(dupes)}"


# ── _inline_imports: the inlined modules' imports of each other ────


class TestInlineImports:
    """One AST rule replaces the per-import regex rules (R2, #1160):
    an import of an EARLIER inlined module is removed, and an alias
    becomes a binding to the name the earlier module defined."""

    def test_the_inlined_modules_in_order(self):
        assert INLINED == ("_aes_pure", "_aes_fast", "_zstd_pure",
                           "_disc_search", "restic_fallback")

    def test_an_aliased_lazy_import_becomes_a_binding_at_its_indent(self):
        src = (
            "try:\n"
            "    import zstandard\n"
            "except ImportError:\n"
            "    from lcsas.restore._zstd_pure import decompress as _dz\n"
            "    from lcsas.restore._zstd_pure import ZstdError as _Ze, decompress\n"
            "    x = 1\n"
        )
        assert _inline_imports(src, "restic_fallback") == (
            "try:\n"
            "    import zstandard\n"
            "except ImportError:\n"
            "    _dz = decompress\n"
            "    _Ze = ZstdError\n"
            "    x = 1\n"
        )

    def test_plain_names_and_x_as_x_leave_nothing(self):
        src = (
            "import os\n"
            "from lcsas.restore._aes_fast import FastAesCtr\n"
            "from lcsas.restore._aes_pure import (\n"
            "    aes_ctr,\n"
            "    key_schedule,\n"
            ")\n"
            "# Re-exported: callers import these from here.\n"
            "from lcsas.restore._disc_search import (\n"
            "    EXIT_READER_QUIT as EXIT_READER_QUIT,\n"
            ")\n"
            "x = 1\n"
        )
        assert _inline_imports(src, "restic_fallback") == (
            "import os\n"
            "# Re-exported: callers import these from here.\n"
            "x = 1\n"
        )

    def test_text_that_is_not_an_import_is_kept(self):
        src = (
            '"""Use it as:\n'
            "\n"
            "    from lcsas.restore.restic_fallback import PurePythonRestorer\n"
            '"""\n'
            "SRC = 'from lcsas.restore._aes_pure import aes_ctr'\n"
        )
        assert _inline_imports(src, "restic_fallback") == src

    def test_a_module_with_no_lcsas_import_is_unchanged(self):
        src = "import struct\n\n\ndef f():\n    return struct\n"
        assert _inline_imports(src, "_aes_pure") == src

    def test_lines_are_counted_as_python_counts_them(self):
        # A form feed (a PEP 8 page break) and U+2028 in a string end a
        # line for str.splitlines but not for ast: the removal must
        # still land on the import's own line.
        src = (
            "# part one\x0c\n"
            "\x0c\n"
            "S = 'a b\x85c'\n"
            "from lcsas.restore._aes_pure import aes_ctr as _ctr\n"
            "x = 1\n"
        )
        out = _inline_imports(src, "_aes_fast")
        assert out == (
            "# part one\x0c\n"
            "\x0c\n"
            "S = 'a b\x85c'\n"
            "_ctr = aes_ctr\n"
            "x = 1\n"
        )
        compile(out, "<inlined>", "exec")

    @pytest.mark.parametrize(
        ("src", "words"),
        [
            # Not an inlined module at all.
            ("x = 1\nfrom lcsas.restore.planner import plan\n",
             "lcsas.restore.planner is not an inlined module"),
            ("from lcsas.db import catalog\n",
             "lcsas.db is not an inlined module"),
            # An inlined module, but not an earlier one.
            ("from lcsas.restore.restic_fallback import X\n",
             "lcsas.restore.restic_fallback is not inlined before _aes_fast"),
            ("from lcsas.restore._aes_fast import FastAesCtr\n",
             "lcsas.restore._aes_fast is not inlined before _aes_fast"),
            # Forms the rule cannot rewrite.
            ("import lcsas.restore._aes_pure\n", "import lcsas.restore._aes_pure"),
            ("def f():\n    import lcsas\n", "import lcsas"),
            ("from . import _aes_pure\n", "a relative import"),
            ("from lcsas.restore._aes_pure import *\n", "import *"),
            ("x = 1; from lcsas.restore._aes_pure import aes_ctr\n",
             "shares a line"),
        ],
    )
    def test_an_import_it_cannot_inline_is_refused(self, src, words):
        with pytest.raises(ValueError, match=re.escape(words)) as caught:
            _inline_imports(src, "_aes_fast")
        line = src[:src.index("import")].count("\n") + 1
        assert str(caught.value).startswith(
            f"src/lcsas/restore/_aes_fast.py:{line}: ")

    def test_a_block_the_removal_would_empty_is_refused(self):
        src = (
            "try:\n"
            "    import zstandard\n"
            "except ImportError:\n"
            "    from lcsas.restore._zstd_pure import decompress\n"
        )
        with pytest.raises(ValueError, match=r"restic_fallback\.py:3: .*empty"):
            _inline_imports(src, "restic_fallback")

    def test_a_module_not_inlined_is_refused(self):
        with pytest.raises(ValueError, match="planner is not an inlined module"):
            _inline_imports("x = 1\n", "planner")

    def test_every_lcsas_import_of_the_real_modules_is_inlined(self):
        """The real modules pass the rule, and leave no lcsas import."""
        from lcsas.restore import standalone_builder

        for name in INLINED:
            out = _inline_imports(
                (standalone_builder._SRC_DIR / f"{name}.py").read_text(), name)
            assert not [
                node for node in ast.walk(ast.parse(out))
                if isinstance(node, ast.ImportFrom)
                and (node.module or "").startswith("lcsas")
            ], name


# ── Native AES selector ─────────────────────────────────────────────

_CONCATENATED = tuple(f"{name}.py" for name in INLINED)


def _top_level_names(source: str) -> set[str]:
    """Names a module defines at top level (defs, classes, assignments)."""
    names: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(
                    sub.id for sub in ast.walk(target) if isinstance(sub, ast.Name)
                )
    return names


class TestFastAesInStandalone:
    """The generated reader carries the native-AES selector."""

    @pytest.fixture(scope="class")
    def standalone_text(self):
        return build_standalone()

    def test_selector_is_inlined(self, standalone_text):
        for symbol in ("class FastAesCtr", "def select_aes_ctr_backend",
                       "_AESF_KAT_CT", "_AESF_CTYPES_SRC",
                       "def _aes_ctr_fast"):
            assert symbol in standalone_text, symbol
        # Its import of the pure aes_ctr became a binding to the inlined
        # function, placed after that function is defined.
        assert "_aesf_pure_ctr = aes_ctr" in standalone_text
        assert (standalone_text.index("def aes_ctr(")
                < standalone_text.index("_aesf_pure_ctr = aes_ctr"))

    def test_restore_command_allows_the_openssl_command(self, standalone_text):
        cli = standalone_text[standalone_text.index("def _cli_main"):]
        assert "allow_openssl_command()" in cli
        assert cli.index("allow_openssl_command()") < cli.index(
            "restorer = PurePythonRestorer(")

    def test_no_name_collisions_between_concatenated_modules(self):
        """One namespace: a name defined in two of the modules would
        silently replace the first (a second ``aes_ctr`` or ``_log``)."""
        from lcsas.restore import standalone_builder

        names = {
            fname: _top_level_names(
                (standalone_builder._SRC_DIR / fname).read_text())
            for fname in _CONCATENATED
        }
        clashes = [
            f"{name}: {a} and {b}"
            for i, a in enumerate(_CONCATENATED)
            for b in _CONCATENATED[i + 1:]
            for name in sorted(names[a] & names[b])
        ]
        assert clashes == [], clashes

    def test_generated_reader_runs_its_own_selector(
        self, standalone_text, tmp_path, monkeypatch,
    ):
        """Exec the generated text and drive the selector inside it."""
        script = tmp_path / "python_reader.py"
        script.write_text(standalone_text)
        ns = runpy.run_path(str(script), run_name="lcsas_standalone_probe")
        monkeypatch.setenv("LCSAS_TIER3_AES", "pure")
        backend, notes = ns["select_aes_ctr_backend"](False)
        assert backend.name == "pure" and notes == ["LCSAS_TIER3_AES=pure"]
        assert ns["_aesf_self_test"](backend) is None
        monkeypatch.delenv("LCSAS_TIER3_AES")
        backend, _notes = ns["select_aes_ctr_backend"](True)
        assert ns["_aesf_self_test"](backend) is None
