"""The Python reader's command line, run in-process (R2, #1160).

The command line is the module ``lcsas.restore._python_reader_cli``,
inlined last into the shipped ``python_reader.py``.  These tests call its
``main`` through the ``reader`` fixture (tests/python_reader_cli.py).  The
shipped file's own usage output is pinned by
test_python_reader_usage_golden.py, which stays a subprocess test.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from lcsas.restore import restic_fallback as fb

from .test_python_reader_usage_golden import GOLDEN
from .tier3_repo_builder import PASSWORD, build_repo


@pytest.mark.skipif(
    sys.version_info >= (3, 13),
    reason="argparse reformats help from Python 3.13; the golden is from 3.11/3.12",
)
def test_the_parser_prints_the_shipped_help(monkeypatch):
    """``build_parser(PROG)`` prints, byte for byte, the ``--help`` the
    shipped file prints (the slice-0 golden)."""
    from lcsas.restore._python_reader_cli import PROG, build_parser

    for key in ("LCSAS_META_DISC", "LCSAS_PACK_CACHE_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("COLUMNS", "80")
    section = GOLDEN.read_text(encoding="utf-8").split("===== --help =====\n", 1)[1]
    shipped = section.split("--- stdout ---\n", 1)[1].split("--- stderr ---\n", 1)[0]
    assert build_parser(PROG).format_help() == shipped


def test_a_given_argv_names_the_shipped_program(reader):
    ran = reader("--bogus")
    assert ran.code == 2
    assert ran.out == ""
    assert ran.err.startswith("usage: python_reader.py [-h] --repo REPO")
    assert ran.err.rstrip().endswith(
        "python_reader.py: error: the following arguments are required: "
        "--repo, --password-file, --restore-folder")


def test_a_renamed_copy_names_itself(reader, monkeypatch, capsys):
    """With no argv, ``main`` reads ``sys.argv`` and argparse names the
    program as it always has: the basename of the file that was run."""
    from lcsas.restore._python_reader_cli import main

    monkeypatch.setattr(sys, "argv", ["/x/copy.py", "--bogus"])
    capsys.readouterr()
    assert main() == 2
    err = capsys.readouterr().err
    assert err.startswith("usage: copy.py [-h] --repo REPO")
    assert "python_reader.py" not in err


def test_help_returns_0_and_never_raises(reader):
    ran = reader("--help")
    assert ran.code == 0
    assert ran.out.startswith("usage: python_reader.py [-h]")
    assert ran.err == ""


def test_the_meta_disc_default_is_read_when_the_parser_is_built(monkeypatch):
    from lcsas.restore._python_reader_cli import PROG, build_parser

    required = ["--repo", "r", "--password-file", "p", "--restore-folder", "o"]
    monkeypatch.setenv("LCSAS_META_DISC", "/media/META")
    assert build_parser(PROG).parse_args(required).meta_disc == "/media/META"
    monkeypatch.setenv("LCSAS_META_DISC", "")
    assert build_parser(PROG).parse_args(required).meta_disc is None


def test_the_openssl_command_is_allowed_before_the_restorer_is_built(
    reader, monkeypatch, tmp_path,
):
    """The restore command may use the openssl command for AES (its argv
    carries the key; see _aes_fast): it says so before the restorer is
    built, so the restorer's first AES choice can take it."""
    seen: list[bool] = []

    class BuiltError(Exception):
        pass

    def record(self, *args, **kwargs):
        seen.append(fb._AES_ALLOW_OPENSSL_COMMAND)
        raise BuiltError

    # The module bound the class by name: patch the class itself.
    monkeypatch.setattr(fb.PurePythonRestorer, "__init__", record)
    (tmp_path / "repo").mkdir()
    (tmp_path / "pw").write_text("pw\n")
    assert fb._AES_ALLOW_OPENSSL_COMMAND is False
    ran = reader.restore(tmp_path / "repo", tmp_path / "pw", tmp_path / "out",
                         "--interactive", "off")
    assert seen == [True]
    # #1164: an error building the restorer is one line, not a traceback.
    assert ran.code == 1
    assert ran.err.startswith(
        "[lcsas-restore] restore could not start: BuiltError: \n"), ran.err


def test_a_corrupt_blob_exits_4_and_restores_the_rest(reader, tmp_path):
    """RST-03 / #875: a blob that fails its check skips its file, which
    RESTORE_FAILURES.txt lists; the file before it is in place, the exit
    is 4 (tier 1's code) and there is no traceback."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a.txt": b"alpha\n", "z.txt": b"zulu\n"},
                      pack_per_blob=True, layout=layout)
    (z_pack,) = layout["z.txt"]
    pack = repo / "data" / z_pack[:2] / z_pack
    data = bytearray(pack.read_bytes())
    data[20] ^= 0xFF  # inside the blob's ciphertext (after its 16-byte IV)
    pack.write_bytes(bytes(data))
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    out = tmp_path / "out"

    ran = reader.restore(repo, pw, out, "--interactive", "off")

    assert ran.code == fb.EXIT_NOT_ALL_RESTORED == 4, ran.err
    assert "Traceback" not in ran.err
    assert "RESTORE_FAILURES.txt" in ran.err
    assert (out / "a.txt").read_bytes() == b"alpha\n"
    assert "z.txt" in (out / "RESTORE_FAILURES.txt").read_text()


def test_the_run_phase_never_exits_2() -> None:
    """Exit 2 is argparse's (a usage error, the parse phase).  The run
    phase never returns it, so restore.sh can tell a bad command line
    from a failed restore (the static guard the source-text test of
    ``_CLI_BLOCK`` kept before the move).  The run phase is ``_run``
    and every function of the module it calls, at any depth (#1164:
    ``_restorer``, ``_aborted``)."""
    import ast

    import lcsas.restore._python_reader_cli as cli

    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    phase: set[str] = set()
    todo = ["_run"]
    while todo:
        name = todo.pop()
        if name in phase:
            continue
        phase.add(name)
        todo += [c.func.id for c in ast.walk(funcs[name])
                 if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
                 and c.func.id in funcs]
    assert {"_run", "_restorer", "_aborted"} <= phase, phase
    twos = [(name, n.lineno) for name in sorted(phase)
            for n in ast.walk(funcs[name])
            if isinstance(n, ast.Return)
            and isinstance(n.value, ast.Constant) and n.value.value == 2]
    exits = [(name, n.lineno) for name in sorted(phase)
             for n in ast.walk(funcs[name])
             if isinstance(n, ast.Call) and ast.unparse(n.func) == "sys.exit"]
    assert (twos, exits) == ([], [])


# ── #1164: one line, never a traceback, outside restore() ───────────
#
# The lines and codes are the ones restore() has always given: "restore
# could not start" with exit 1, "wrong password" with 77 (tier 1 opens
# the keys before it lists, and exits 77 there too), and "aborted by
# user." with 130.  tests/contract/restore_contract.py pins tier 1 and
# tier 3 to the same exit for the password file and the listing.

_CHECK_PASSWORD = ("  Check the password, --repo path, and that the "
                   "repository metadata is present.")
_CHECK_REPO = ("  Check the --repo path, and that the repository "
               "metadata is present.")


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="root reads a mode-000 file")
@pytest.mark.parametrize("mode", [(), ("--list-snapshots",), ("--info",)],
                         ids=["restore", "list-snapshots", "info"])
def test_a_password_file_that_cannot_be_read_is_one_line(
    reader, tmp_path: Path, mode: tuple[str, ...],
) -> None:
    """There, but mode 000: the restorer cannot be built.  Tier 1 says
    "cannot read password file" and exits 1."""
    repo = build_repo(tmp_path, {"a.txt": b"alpha\n"})
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    pw.chmod(0)
    try:
        ran = reader.restore(repo, pw, tmp_path / "out", "--interactive",
                             "off", *mode)
    finally:
        pw.chmod(0o600)
    assert ran.code == 1, ran.err
    assert ran.err == (
        "[lcsas-restore] restore could not start: PermissionError: "
        f"[Errno 13] Permission denied: {str(pw)!r}\n{_CHECK_PASSWORD}\n")
    assert "Traceback" not in ran.err
    assert ran.out == ""
    assert not (tmp_path / "out").exists()


def _no_index(repo: Path) -> None:
    shutil.rmtree(repo / "index")


def _no_key_files(repo: Path) -> None:
    for kf in (repo / "keys").iterdir():
        kf.unlink()


def _corrupt_key_file(repo: Path) -> None:
    for kf in (repo / "keys").iterdir():
        kf.write_text("not a key file")


def _wrong_password(repo: Path) -> None:
    (repo.parent / "pw").write_bytes(b"not-the-password\n")


#: (what is wrong, how it is made, exit, the last lines of stderr; a
#: line that ends in "..." is a prefix).
_LISTING_ERRORS: list[tuple[str, Callable[[Path], None], int,
                            Callable[[Path], list[str]]]] = [
    ("index missing", _no_index, 1, lambda repo: [
        "[lcsas-restore] restore could not start: FileNotFoundError: "
        f"Index directory not found: {repo / 'index'}",
        _CHECK_REPO]),
    ("no key files", _no_key_files, 1, lambda repo: [
        "[lcsas-restore] restore could not start: IntegrityError: "
        f"No key files found in {repo / 'keys'}",
        _CHECK_PASSWORD]),
    ("key file corrupt", _corrupt_key_file, 1, lambda repo: [
        f"[lcsas-restore] restore could not start: No key file in "
        f"{repo / 'keys'} could be read: all 1 are unreadable or "
        "corrupt. ..."]),
    ("wrong password", _wrong_password, fb.EXIT_WRONG_PASSWORD, lambda repo: [
        "[lcsas-restore] wrong password: Could not decrypt any key file "
        f"in {repo / 'keys'} \u2014 wrong password? (1 key file(s) "
        "rejected it)"]),
]


@pytest.mark.parametrize("mode", ["--list-snapshots", "--info"])
@pytest.mark.parametrize(("fault", "make", "code", "said"), _LISTING_ERRORS,
                         ids=[row[0] for row in _LISTING_ERRORS])
def test_listing_a_damaged_repository_is_one_line(
    reader, tmp_path: Path, mode: str, fault: str,
    make: Callable[[Path], None], code: int,
    said: Callable[[Path], list[str]],
) -> None:
    """--list-snapshots and --info end as the restore does: the same
    line and exit (#1164; a traceback and exit 1 before)."""
    repo = build_repo(tmp_path, {"a.txt": b"alpha\n"})
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    make(repo)

    ran = reader.restore(repo, pw, tmp_path / "out", "--interactive", "off",
                         mode)

    assert ran.code == code, ran.err
    want = said(repo)
    got = ran.err.splitlines()[-len(want):]
    for w, g in zip(want, got, strict=True):
        if w.endswith("..."):
            assert g.startswith(w[:-3]), ran.err
        else:
            assert g == w, ran.err
    assert "Traceback" not in ran.err
    assert ran.out == ""


@pytest.mark.parametrize(("mode", "method"), [
    ("--list-snapshots", "list_snapshots"),
    ("--info", "repo_info"),
    (None, "__init__"),
])
def test_ctrl_c_outside_the_restore_is_one_line(
    reader, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    mode: str | None, method: str,
) -> None:
    """Ctrl-C while listing, or while the restorer is built: the
    restore's own line and 130 (#1164; a traceback before)."""
    repo = build_repo(tmp_path, {"a.txt": b"alpha\n"})
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")

    def interrupted(self, *args, **kwargs):
        raise KeyboardInterrupt

    # The module bound the class by name: patch the class itself.
    monkeypatch.setattr(fb.PurePythonRestorer, method, interrupted)
    try:
        ran = reader.restore(repo, pw, tmp_path / "out", "--interactive",
                             "off", *([mode] if mode else []))
    except KeyboardInterrupt:
        # Not let through: pytest would end the whole run (INTERRUPTED).
        pytest.fail("Ctrl-C escaped main")

    assert ran.code == 130, ran.err
    assert ran.err.endswith("\n[lcsas-restore] aborted by user.\n"), ran.err
    assert ran.err.count("aborted by user") == 1
    assert "Traceback" not in ran.err
    assert ran.out == ""


def test_ctrl_c_while_the_command_line_is_read_is_one_line(
    reader, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lcsas.restore._python_reader_cli as cli

    def interrupted(argv):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_parse", interrupted)
    try:
        ran = reader("--help")
    except KeyboardInterrupt:
        # Not let through: pytest would end the whole run (INTERRUPTED).
        pytest.fail("Ctrl-C escaped main")
    assert ran.code == 130
    assert ran.err == "\n[lcsas-restore] aborted by user.\n"
    assert ran.out == ""


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="root searches a mode-000 folder")
def test_a_catalog_that_cannot_be_checked_is_not_used(
    reader, tmp_path: Path,
) -> None:
    """--catalog under a folder that cannot be searched: is_file()
    raises there (Python 3.12).  The catalog is not used, with the
    line for one that is not found, and the restore goes on, as tier 1
    does (#1164 review; it stopped with "could not start" before)."""
    repo = build_repo(tmp_path, {"a.txt": b"alpha\n"})
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    locked = tmp_path / "locked"
    locked.mkdir()
    catalog = locked / "catalog.db"
    catalog.write_bytes(b"")
    locked.chmod(0)
    try:
        ran = reader.restore(repo, pw, tmp_path / "out", "--interactive",
                             "off", "--catalog", catalog)
    finally:
        locked.chmod(0o700)
    assert ran.code == 0, ran.err
    assert (f"[lcsas-restore] --catalog {catalog} not found; prompts will "
            "show only the pack ID.") in ran.err.splitlines()
    assert "could not start" not in ran.err
    assert "Traceback" not in ran.err
    assert (tmp_path / "out" / "a.txt").read_bytes() == b"alpha\n"


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="root searches a mode-000 folder")
@pytest.mark.parametrize("which", ["password file", "repository"])
def test_a_path_under_a_folder_that_cannot_be_searched_is_one_line(
    reader, tmp_path: Path, which: str,
) -> None:
    """The parse's is_file()/is_dir() raise there (Python 3.11, 3.12):
    not "not found" (exit 2), but the run phase's line, exit 1, as tier
    1 cannot read it either (#1164 review; a traceback before)."""
    repo = build_repo(tmp_path, {"a.txt": b"alpha\n"})
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    locked = tmp_path / "locked"
    locked.mkdir()
    if which == "password file":
        pw = locked / "pw"
        pw.write_bytes(PASSWORD + b"\n")
        first = f"[Errno 13] Permission denied: {str(pw)!r}"
    else:
        repo = repo.rename(locked / "repo")
        first = f"[Errno 13] Permission denied: {str(repo / 'keys')!r}"
    locked.chmod(0)
    try:
        ran = reader.restore(repo, pw, tmp_path / "out", "--interactive",
                             "off")
    finally:
        locked.chmod(0o700)
    assert ran.code == 1, ran.err
    assert ran.err.splitlines()[-2:] == [
        f"[lcsas-restore] restore could not start: PermissionError: {first}",
        _CHECK_PASSWORD,
    ], ran.err
    assert "Traceback" not in ran.err
    assert "error:" not in ran.err
    assert ran.out == ""
