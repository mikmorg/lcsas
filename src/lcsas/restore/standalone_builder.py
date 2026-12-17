"""Build tier 3, the Python reader (``python_reader.py``), from source modules.

Concatenates the modules of :data:`INLINED` (``_aes_pure.py``,
``_aes_fast.py``, ``_zstd_pure.py``, ``_disc_search.py``,
``restic_fallback.py`` and, last, the command line
``_python_reader_cli.py``) into a single file that can be placed on
every data disc.  Their imports of each other are removed by one rule,
:func:`_inline_imports`.  The output has no imports from the ``lcsas``
package — it is completely self-contained and can run with nothing but
Python ≥ 3.10 stdlib (plus optional ``zstandard``).

Usage::

    from lcsas.restore.standalone_builder import build_standalone

    text = build_standalone()
    Path("python_reader.py").write_text(text)

The generated script's command line (``_python_reader_cli.py``)::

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
    "_python_reader_cli",
)

_PACKAGE = "lcsas.restore."


def build_standalone() -> str:
    """Return the text of a self-contained python_reader.py.

    Reads each module of :data:`INLINED` from this directory, in that
    order, removes its imports of the earlier ones (:func:`_inline_imports`)
    and its header (:func:`_strip_header`), and concatenates them after
    :data:`_HEADER`.  The last, ``_python_reader_cli``, ends in the
    file's ``__main__`` tail.
    """
    bodies = [
        "\n".join(_strip_header(
            _inline_imports((_SRC_DIR / f"{name}.py").read_text(), name)))
        for name in INLINED
    ]
    return _HEADER + "\n\n".join(bodies) + "\n"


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
    #    - src/lcsas/restore/_python_reader_cli.py  (the command line)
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
