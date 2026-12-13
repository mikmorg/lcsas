"""The Python reader's parse-phase output is pinned byte for byte (R2, #1160).

R2 moves tier 3's command line out of a text block in the builder into a
module of its own.  That move must not change a byte an heir sees, so
this test pins what the SHIPPED file prints before it reaches the
restorer: ``--help``, and every refusal of a command line it cannot take
(the usage errors, exit 2).  Each case records the exit code, stdout and
stderr.

The subject is the shipped single file, so this test stays a subprocess
test: it builds ``python_reader.py`` with :func:`build_standalone`, and
runs it under ``python3 -I`` in a temporary folder with relative paths
(so no path of this machine is in the text), ``COLUMNS=80`` and no
``LCSAS_*`` variable.

argparse lays out help and errors differently from Python 3.13, so the
golden is for 3.11 and 3.12, and is regenerated only under one of them
(the script refuses a newer Python).  If you change this text on
purpose, regenerate the golden in the same commit and say so in the PR::

    PYTHONPATH=src python3.12 tests/unit/test_python_reader_usage_golden.py \\
        > tests/unit/golden/python_reader_usage.txt
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

GOLDEN = Path(__file__).resolve().parent / "golden" / "python_reader_usage.txt"

#: A repository folder and a password file that exist, and the restore
#: folder (which need not).
_GOOD = ("--repo", "repo", "--password-file", "pw", "--restore-folder", "out")

#: (case name, arguments).  Every case stops before the restorer is built.
CASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("--help", ("--help",)),
    ("no arguments", ()),
    ("--target x", ("--target", "x")),
    ("--target=x", ("--repo", "repo", "--password-file", "pw", "--target=x")),
    ("a missing repository",
     ("--repo", "no-repo", "--password-file", "pw", "--restore-folder", "out")),
    ("a missing password file",
     ("--repo", "repo", "--password-file", "no-pw", "--restore-folder", "out")),
    ("--restore-folder left off", ("--repo", "repo", "--password-file", "pw")),
    ("--interactive maybe", (*_GOOD, "--interactive", "maybe")),
    ("--bogus", ("--bogus",)),
    ("--bogus with a full command line", (*_GOOD, "--bogus")),
)


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LCSAS_")}
    env["COLUMNS"] = "80"
    return env


def usage_dump() -> str:
    """What the shipped reader prints for every case, one section each."""
    from lcsas.restore.standalone_builder import build_standalone

    sections = []
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "python_reader.py").write_text(build_standalone())
        (folder / "repo").mkdir()
        (folder / "pw").write_text("secret\n")
        for name, argv in CASES:
            r = subprocess.run(
                [sys.executable, "-I", "python_reader.py", *argv],
                cwd=folder, env=_env(), stdin=subprocess.DEVNULL,
                capture_output=True, text=True, check=False, timeout=60,
            )
            sections.append(
                f"===== {name} =====\n"
                f"exit {r.returncode}\n"
                f"--- stdout ---\n{r.stdout}"
                f"--- stderr ---\n{r.stderr}"
            )
        # Nothing was restored or created.
        assert sorted(p.name for p in folder.iterdir()) == [
            "pw", "python_reader.py", "repo"]
    return "".join(sections)


@pytest.mark.skipif(
    sys.version_info >= (3, 13),
    reason="argparse reformats help and errors from Python 3.13; "
    "the golden is from 3.11/3.12",
)
def test_usage_output_matches_golden() -> None:
    expected = GOLDEN.read_text(encoding="utf-8")
    actual = usage_dump()
    assert actual == expected, (
        "The Python reader's usage output changed.  If that is intended, "
        f"regenerate {GOLDEN.name} (see this module's docstring)."
    )


def test_golden_covers_every_case() -> None:
    """Every case is in the golden, and every case there is a usage
    error (exit 2) except ``--help`` (exit 0)."""
    text = GOLDEN.read_text(encoding="utf-8")
    for name, _argv in CASES:
        section = text.split(f"===== {name} =====\n", 1)[1]
        code = section.split("\n", 1)[0]
        assert code == ("exit 0" if name == "--help" else "exit 2"), name
    assert text.count("===== ") == len(CASES)
    assert "Traceback" not in text


if __name__ == "__main__":
    if sys.version_info >= (3, 13):
        sys.exit("regenerate the golden under Python 3.11 or 3.12: "
                 "argparse lays its text out differently from 3.13")
    sys.stdout.write(usage_dump())
