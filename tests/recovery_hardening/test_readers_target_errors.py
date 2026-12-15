"""rc15 restore-path fixes, driven through the real readers.

Tier 1 is the dev-built ``lcsas-restore`` (``LCSAS_RESTORE_BIN``, else
``recovery/build/lcsas-restore``; coverage-c points it at the
instrumented build).  Tier 3 is the generated ``python_reader.py``.
Repositories come from ``tests/unit/tier3_repo_builder.py``, so no
rustic is needed.

- #1046: without a terminal, a pack that is not found is named once.
- #1058: a file name of 242-255 bytes restores (the partial file's
  name fits), and the restore goes on after it.
- #1059: a name too long for the target, or a file too big for it, is
  listed with the same reason by both readers (exit 4).
- #1060: tier 1 checks the ftruncate that sets a sparse file's size.
- #1068: a name equal to another apart from case, on a file system that
  treats them as one, is listed the same way by both readers.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.tier3_repo_builder import PASSWORD, build_repo

REPO_ROOT = Path(__file__).resolve().parents[2]
FAILURES = "RESTORE_FAILURES.txt"


def _tier1() -> Path:
    env_bin = os.environ.get("LCSAS_RESTORE_BIN")
    p = Path(env_bin) if env_bin else (
        REPO_ROOT / "recovery" / "build" / "lcsas-restore")
    if not (p.is_file() and os.access(p, os.X_OK)):
        pytest.skip("no dev-built lcsas-restore; run `make -C recovery`")
    return p


_SCRIPT: dict[str, Path] = {}


def _tier3(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if "p" not in _SCRIPT:
        from lcsas.restore.standalone_builder import build_standalone

        d = tmp_path_factory.mktemp("reader")
        script = d / "python_reader.py"
        script.write_text(build_standalone())
        _SCRIPT["p"] = script
    return _SCRIPT["p"]


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("LCSAS_")}


def _run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - our own reader
        cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env=_env(), timeout=60, check=False, **kw)  # type: ignore[arg-type]


def _pwfile(tmp_path: Path) -> Path:
    pw = tmp_path / "pw"
    pw.write_bytes(PASSWORD + b"\n")
    return pw


def run_tier1(repo: Path, target: Path, tmp_path: Path,
              **kw: object) -> subprocess.CompletedProcess[str]:
    empty = tmp_path / "no-discs"
    empty.mkdir(exist_ok=True)
    return _run([str(_tier1()), "--repo", str(repo),
                 "--password-file", str(_pwfile(tmp_path)),
                 "--mount-parent", str(empty), "--interactive", "off",
                 "--restore-folder", str(target)], **kw)


def run_tier3(script: Path, repo: Path, target: Path, tmp_path: Path,
              **kw: object) -> subprocess.CompletedProcess[str]:
    return _run([sys.executable, "-I", str(script), "--repo", str(repo),
                 "--password-file", str(_pwfile(tmp_path)),
                 "--interactive", "off", "--restore-folder", str(target)],
                **kw)


def rows(target: Path) -> list[tuple[str, str]]:
    """RESTORE_FAILURES.txt rows as (path under target, reason)."""
    f = target / FAILURES
    if not f.is_file():
        return []
    lines = f.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines[lines.index("path\treason\tblob_id") + 1:]:
        path, reason = line.split("\t")[:2]
        out.append((path.removeprefix(f"{target}/"), reason))
    return sorted(out)


# ── #1046 ────────────────────────────────────────────────────────────


def test_pack_not_found_named_once_without_a_terminal(tmp_path: Path) -> None:
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": b"alpha\n", "b": b"beta\n"},
                      pack_per_blob=True, layout=layout)
    pack = layout["b"][0]
    (repo / "data" / pack[:2] / pack).unlink()
    target = tmp_path / "out"
    res = run_tier1(repo, target, tmp_path)
    assert res.returncode == 4, res.stderr
    bare = [ln for ln in res.stderr.splitlines()
            if ln == f"pack not found: {pack}"]
    assert len(bare) == 1, res.stderr
    assert rows(target) == [("b", f"pack not found: {pack}")]


# ── #1058 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("reader", ["tier1", "tier3"])
def test_long_names_restore(reader: str, tmp_path: Path,
                            tmp_path_factory: pytest.TempPathFactory) -> None:
    """The issue's repro: before #1058 tier 1 stopped at the long name
    with exit 1 and restored nothing after it; tier 3 listed it."""
    long254 = "a" * 250 + ".txt"
    long255 = "b" * 251 + ".txt"
    repo = build_repo(tmp_path, {long254: b"hello", long255: b"world",
                                 "short.txt": b"ok"})
    target = tmp_path / "out"
    if reader == "tier1":
        res = run_tier1(repo, target, tmp_path)
    else:
        res = run_tier3(_tier3(tmp_path_factory), repo, target, tmp_path)
    assert res.returncode == 0, res.stderr
    assert (target / long254).read_bytes() == b"hello"
    assert (target / long255).read_bytes() == b"world"
    assert (target / "short.txt").read_bytes() == b"ok"
    assert sorted(p.name for p in target.iterdir()) == sorted(
        [long254, long255, "short.txt"])


# ── #1059 / #1060 ────────────────────────────────────────────────────

TOO_LONG = "the name is too long for the target file system"
TOO_BIG = "the file is too big for the target file system"


def _restore(reader: str, repo: Path, target: Path, tmp_path: Path,
             tmp_path_factory: pytest.TempPathFactory,
             **kw: object) -> subprocess.CompletedProcess[str]:
    if reader == "tier1":
        return run_tier1(repo, target, tmp_path, **kw)
    return run_tier3(_tier3(tmp_path_factory), repo, target, tmp_path, **kw)


@pytest.mark.parametrize("reader", ["tier1", "tier3"])
def test_names_too_long_are_listed(
        reader: str, tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory) -> None:
    """#1059: a folder and a file whose names are 256 bytes are listed
    with the same reason by both readers, exit 4; before, tier 1 stopped
    at the file with exit 1 and tier 3 gave an "OSError: ..." reason."""
    dname, fname = "d" * 256, "f" * 256
    repo = build_repo(tmp_path, {dname: {"in.txt": b"in"},
                                 fname: b"data", "z.txt": b"z"})
    target = tmp_path / "out"
    res = _restore(reader, repo, target, tmp_path, tmp_path_factory)
    assert res.returncode == 4, res.stderr
    assert rows(target) == sorted([(f"{dname}/", TOO_LONG),
                                   (fname, TOO_LONG)]), res.stderr
    assert (target / "z.txt").read_bytes() == b"z"
    assert f"NOT RESTORED: {target}/{fname} ({TOO_LONG})" in res.stderr


def _fsize_limit(limit: int) -> object:
    def apply() -> None:
        import resource
        import signal

        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    return apply


@pytest.mark.skipif(sys.platform == "win32", reason="RLIMIT_FSIZE is POSIX")
@pytest.mark.parametrize("reader", ["tier1", "tier3"])
@pytest.mark.parametrize("content", [
    pytest.param(b"A" * 100_000, id="write"),
    # Tier 1 leaves the zeros as a hole and sets the size with ftruncate
    # (#1060); tier 3 writes them.
    pytest.param(b"A" + bytes(100_000), id="sparse-tail"),
])
def test_file_too_big_is_listed(
        reader: str, content: bytes, tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory) -> None:
    """#1059/#1060: a file larger than the target can hold (EFBIG, as
    FAT32 past 4 GiB) is listed by both readers, nothing is left at its
    path, and the restore goes on; before #1060 tier 1 left a short
    sparse file and exited 0."""
    repo = build_repo(tmp_path, {"big.bin": content, "z.txt": b"z"})
    target = tmp_path / "out"
    res = _restore(reader, repo, target, tmp_path, tmp_path_factory,
                   preexec_fn=_fsize_limit(64 * 1024))
    assert res.returncode == 4, res.stderr
    assert rows(target) == [("big.bin", TOO_BIG)], res.stderr
    assert not (target / "big.bin").exists()
    assert (target / "z.txt").read_bytes() == b"z"
    assert sorted(p.name for p in target.iterdir()) == [FAILURES, "z.txt"]


# ── #1068 ────────────────────────────────────────────────────────────

CLASH = ("same name as another item in this folder apart from "
         "upper/lower case or trailing dots and spaces; this "
         "computer treats them as one")


@pytest.mark.skipif(sys.platform == "win32", reason="hard links stand in "
                    "for a file system that ignores case")
def test_case_clash_same_in_both_readers(
        tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """#1068: both readers list the same clash, with the same reason and
    exit 4.  A file system that ignores case (Windows, macOS) is made
    with hard links: README (finished, so the resume keeps it), and
    Readme and readme as more names of it."""
    repo = build_repo(tmp_path, {"README": b"", "Readme": {"in": b"x"},
                                 "readme": b"other", "z.txt": b"z"})
    got = {}
    for reader in ("tier1", "tier3"):
        target = tmp_path / f"out-{reader}"
        target.mkdir()
        readme = target / "README"
        readme.write_bytes(b"")
        t = 1768471200  # 2026-01-15T10:00:00Z, the builder's mtime
        os.utime(readme, (t, t))
        os.link(readme, target / "Readme")
        os.link(readme, target / "readme")
        res = _restore(reader, repo, target, tmp_path, tmp_path_factory)
        assert res.returncode == 4, res.stderr
        assert readme.stat().st_nlink == 3, reader
        assert (target / "z.txt").read_bytes() == b"z"
        assert f"NOT RESTORED: {target}/readme ({CLASH})" in res.stderr
        got[reader] = rows(target)
    assert got["tier1"] == [("Readme/", CLASH), ("readme", CLASH)]
    assert got["tier3"] == got["tier1"]


def test_case_clash_reason_is_the_same_text() -> None:
    """The two readers spell the reason the same, byte for byte."""
    tree_c = (REPO_ROOT / "recovery" / "src" / "lcsas-restore"
              / "tree.c").read_text(encoding="utf-8")
    from lcsas.restore.restic_fallback import _CASE_CLASH

    assert _CASE_CLASH == CLASH
    i = tree_c.index("#define CASE_CLASH_REASON")
    j = tree_c.index("\n\n", i)
    c_text = "".join(re.findall(r'"([^"]*)"', tree_c[i:j]))
    assert c_text == CLASH


#: The pages that quote the clash reason, and how many times each.
CLASH_PAGES = {"RESTORE.txt": 2, "RESTORE_WINDOWS.txt": 1, "TIERS.txt": 1}


def test_case_clash_reason_quoted_whole_in_the_pages() -> None:
    """#1139: since #1129 the reason also covers names that differ only
    in trailing dots and spaces; every page that quotes it quotes the
    words the readers print (line breaks aside), never the older
    "upper/lower case" alone."""
    docs = REPO_ROOT / "recovery" / "docs"
    for page, times in CLASH_PAGES.items():
        text = " ".join((docs / page).read_text(encoding="utf-8").split())
        assert text.count(CLASH) == times, (
            f"{page} quotes the clash reason {text.count(CLASH)} time(s), "
            f"want {times}: {CLASH!r}")
        assert "upper/lower case; this computer" not in text, page


# ── #1187 ────────────────────────────────────────────────────────────


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0,
                    reason="needs a non-root POSIX user (DAC)")
@pytest.mark.parametrize("reader", ["tier1", "tier3"])
def test_items_the_target_refuses_are_listed(
        reader: str, tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory) -> None:
    """#1187: a file or folder the target will not take for a reason
    #1059 does not name (here a folder this user may not write to,
    EACCES) is listed and the restore goes on, exit 4.  Tier 1 stopped
    the whole restore at the first such file ("tree restore failed",
    exit 1); tier 3 already went on, with the error's Python class and
    message as the reason; both now give tier 1's words, with the
    system's text for the error.  The restore folder holds an
    earlier restore's sub/, which can be written; RESTORE_FAILURES.txt
    cannot be (the lines on the screen say what was not restored)."""
    repo = build_repo(tmp_path, {"a.txt": b"A", "new": {"n.txt": b"N"},
                                 "sub": {"s.txt": b"S"}})
    target = tmp_path / "out"
    (target / "sub").mkdir(parents=True)
    target.chmod(0o555)
    try:
        res = _restore(reader, repo, target, tmp_path, tmp_path_factory)
    finally:
        target.chmod(0o755)
    assert res.returncode == 4, res.stderr
    assert "tree restore failed" not in res.stderr
    assert (target / "sub" / "s.txt").read_bytes() == b"S"
    assert not (target / "a.txt").exists()
    assert not (target / "new").exists()
    # The same words in both readers (tier 3 gave the error's Python
    # class and message before).
    assert (f"NOT RESTORED: {target}/a.txt (the file could not be "
            "written: Permission denied)") in res.stderr
    assert (f"NOT RESTORED: {target}/new/ (the folder could not be "
            "made: Permission denied)") in res.stderr


# ── #1241 ────────────────────────────────────────────────────────────


def _twins(tmp_path: Path, item: str = "b") -> tuple[Path, str, str]:
    """Every blob in two packs; the two packs of *item*'s blob ("" the
    root folder's tree) in the order the readers try them (pack id
    order)."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": b"alpha\n", "b": b"beta\n"},
                      pack_per_blob=True, layout=layout, twin_packs=True)
    pack = layout[item][0]
    first, second = sorted([pack, layout[f"twin-{pack}"][0]])
    return repo, first, second


@pytest.mark.parametrize("reader", ["tier1", "tier3"])
@pytest.mark.parametrize("gone", ["first", "second"])
@pytest.mark.parametrize("item", ["b", ""], ids=["file", "root-tree"])
def test_a_blob_in_two_packs_is_read_from_either(
        reader: str, gone: str, item: str, tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory) -> None:
    """#1241: the index lists every blob in two packs (as after a prune
    that repacked); with either one gone, both readers restore it: a
    file's data and the root folder's tree.  Before, each read one pack
    only, and not the same one."""
    repo, first, second = _twins(tmp_path, item)
    pack = first if gone == "first" else second
    (repo / "data" / pack[:2] / pack).unlink()
    target = tmp_path / "out"
    res = _restore(reader, repo, target, tmp_path, tmp_path_factory)
    assert res.returncode == 0, res.stderr
    assert (target / "b").read_bytes() == b"beta\n"
    assert (target / "a").read_bytes() == b"alpha\n"
    assert "pack not found" not in res.stderr


@pytest.mark.parametrize("reader", ["tier1", "tier3"])
def test_a_blob_in_no_pack_names_the_first(
        reader: str, tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory) -> None:
    """#1241: neither pack there: both readers list the file with the
    first pack (tier 1 names it once on the screen, #1046)."""
    repo, first, second = _twins(tmp_path)
    for pack in (first, second):
        (repo / "data" / pack[:2] / pack).unlink()
    target = tmp_path / "out"
    res = _restore(reader, repo, target, tmp_path, tmp_path_factory)
    assert res.returncode == 4, res.stderr
    assert rows(target) == [("b", f"pack not found: {first}")]
    if reader == "tier1":
        bare = [ln for ln in res.stderr.splitlines()
                if ln.startswith("pack not found: ")]
        assert bare == [f"pack not found: {first}"], res.stderr


# ── #1191 ────────────────────────────────────────────────────────────

_FAMILY1: dict[str, object] = {"time": "2026-12-01T02:00:00Z",
                               "paths": ["/data/family1"],
                               "hostname": "host-a"}
_FAMILY2: dict[str, object] = {"time": "2026-12-01T02:00:41Z",
                               "paths": ["/data/family2"],
                               "hostname": "host-a"}
_LAPTOP: dict[str, object] = {"time": "2026-12-01T01:00:00Z",
                              "paths": ["/data/family2"],
                              "hostname": "laptop"}


def _note(err: str) -> list[str]:
    """The "latest" note (#1191) without the readers' prefixes: from its
    first line to the end of the output."""
    lines = [re.sub(r"^\[(lcsas-restore|restic-fallback)\] ", "", ln)
             for ln in err.splitlines()]
    for i, line in enumerate(lines):
        if line.startswith("Note: a restore takes one snapshot"):
            return lines[i:]
    return []


@pytest.mark.parametrize("snapshots,fail", [
    pytest.param([_FAMILY1, _FAMILY2], False, id="other-folders"),
    pytest.param([_LAPTOP, _FAMILY1, _FAMILY2], False, id="two-computers"),
    pytest.param([_FAMILY1, _FAMILY2], True, id="not-all-restored"),
    pytest.param([{**_FAMILY2, "time": "2026-11-01T02:00:00Z"}, _FAMILY2],
                 False, id="same-folders"),
])
def test_latest_note_is_the_same_in_both_readers(
        snapshots: list[dict[str, object]], fail: bool, tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory) -> None:
    """#1191: after a restore of "latest" both readers name the
    snapshots of other folders (or computers) made within a day of it,
    in the same words, last; also when an item was not restored."""
    layout: dict[str, list[str]] = {}
    repo = build_repo(tmp_path, {"a": b"alpha\n", "b": b"beta\n"},
                      pack_per_blob=True, layout=layout,
                      snapshots=snapshots)
    if fail:
        pack = layout["b"][0]
        (repo / "data" / pack[:2] / pack).unlink()
    got = {}
    for reader in ("tier1", "tier3"):
        target = tmp_path / f"out-{reader}"
        res = _restore(reader, repo, target, tmp_path, tmp_path_factory)
        assert res.returncode == (4 if fail else 0), res.stderr
        got[reader] = _note(res.stderr)
    assert got["tier1"] == got["tier3"]
    if snapshots[0] is _FAMILY1 or snapshots[0] is _LAPTOP:
        assert got["tier1"], "no note"
        assert got["tier1"][-1] == "      run again with --snapshot ID."
    else:
        assert got["tier1"] == []
