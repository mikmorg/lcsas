"""The ``reader`` fixture: run the Python reader's command line in-process.

Loaded by ``pytest_plugins`` in tests/conftest.py.  The command line is
:func:`lcsas.restore._python_reader_cli.main`, the same code that is
inlined last into the shipped ``python_reader.py`` (R2, #1160), so a test
can run it in the test's own process: monkeypatch reaches the restorer,
and capsys reads what the heir would see.

The fixture is the only blessed way to call ``main`` in a test.  It puts
the process in the state a fresh ``python3 -I python_reader.py`` starts
in, which the subprocess tests got for free:

* no ``LCSAS_*`` variable is set (the subprocess tests scrubbed them);
* the restorer module's once-per-process state is reset: the AES
  backend cache, the openssl-command permission, and the "said once"
  flags;
* ``sys.stdin`` is ALWAYS replaced by the given text.  Under ``pytest
  -s`` at a terminal, ``isatty()`` would be True, and ``--interactive
  auto`` would prompt and wait.

Tests whose subject is the shipped single file itself (its usage output,
the 3.10 floor, the concatenation) stay subprocess tests.
"""

from __future__ import annotations

import io
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass

import pytest

from lcsas.restore import restic_fallback as fb


@dataclass(frozen=True)
class Ran:
    """One run of the reader: its exit status and what it printed."""

    code: int
    out: str
    err: str


class Reader:
    """Calls ``main`` with an argv, a stdin text and extra environment."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch,
                 capsys: pytest.CaptureFixture[str]) -> None:
        self._monkeypatch = monkeypatch
        self._capsys = capsys

    def __call__(self, *argv: str | os.PathLike[str], stdin: str = "",
                 env: Mapping[str, str] | None = None) -> Ran:
        # Imported here, not at the top, so that a run of the suite
        # without this module still collects every other test.
        from lcsas.restore._python_reader_cli import main

        for key, value in (env or {}).items():
            self._monkeypatch.setenv(key, value)
        self._monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        self._capsys.readouterr()
        code = main([os.fspath(a) for a in argv])
        out, err = self._capsys.readouterr()
        return Ran(code, out, err)

    def restore(self, repo: str | os.PathLike[str],
                pw: str | os.PathLike[str],
                folder: str | os.PathLike[str],
                *more: str | os.PathLike[str], stdin: str = "",
                env: Mapping[str, str] | None = None) -> Ran:
        """``--repo REPO --password-file PW --restore-folder FOLDER``
        and *more*."""
        return self("--repo", repo, "--password-file", pw,
                    "--restore-folder", folder, *more, stdin=stdin, env=env)


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch,
           capsys: pytest.CaptureFixture[str]) -> Reader:
    """The Python reader's command line, run in this process."""
    for key in [k for k in os.environ if k.startswith("LCSAS_")]:
        monkeypatch.delenv(key)
    monkeypatch.setattr(fb, "_AES_CTR", None)
    monkeypatch.setattr(fb, "_AES_ALLOW_OPENSSL_COMMAND", False)
    monkeypatch.setattr(fb, "_said_scrypt_pure", False)
    monkeypatch.setattr(fb, "_QUIET", False)
    if hasattr(fb, "_warned_pure_zstd"):
        # Defined only when zstandard cannot be imported.
        monkeypatch.setattr(fb, "_warned_pure_zstd", False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    return Reader(monkeypatch, capsys)
