"""``recovery/scripts/bin_parity.py`` is the one way the shipped tier-1
programs are built (#1223, g-meta-supply-chain-5).

Three recipe tables used to build ``recovery/bin/``, and only this
script's gave the bytes that ship.  ``rebuild`` is stubbed here: the real
rebuild is the bin-parity workflow's.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from lcsas.meta.required_contents import APPROVED_TARGETS, tier1_binary_paths

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "recovery" / "scripts" / "bin_parity.py"


@pytest.fixture
def parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> ModuleType:
    """The script, working on a recovery/ tree in *tmp_path* whose bin/
    holds ``built`` for every program; ``rebuild`` writes ``built``."""
    spec = importlib.util.spec_from_file_location("bin_parity_1223", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "bin_parity_1223", mod)
    spec.loader.exec_module(mod)

    recovery = tmp_path / "recovery"
    monkeypatch.setattr(mod, "RECOVERY", recovery)
    monkeypatch.setattr(mod, "BIN", recovery / "bin")
    monkeypatch.setattr(mod, "PARITY_BUILD", recovery / "build" / "parity")
    monkeypatch.setattr(mod, "PARITY_OUT", recovery / "build" / "parity-out")
    monkeypatch.setattr(mod, "EXEMPT_FILE", recovery / "BIN_PARITY_EXEMPT")
    rebuilt: list[str] = []

    def fake_rebuild(target: object) -> None:
        rebuilt.append(f"{target.arch}/{target.exe}")  # type: ignore[attr-defined]
        out = target.rebuilt  # type: ignore[attr-defined]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"built")

    monkeypatch.setattr(mod, "rebuild", fake_rebuild)
    mod.rebuilt_names = rebuilt  # type: ignore[attr-defined]
    for t in mod.TARGETS:
        path = recovery / "bin" / t.arch / t.exe
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"built")
    return mod


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         *args],
        check=True, capture_output=True,
    )


def _commit_all(parity: ModuleType) -> None:
    top = parity.RECOVERY.parent
    _git(top, "init", "-q")
    _git(top, "add", "recovery/bin")
    _git(top, "commit", "-q", "-m", "bins")


def test_the_table_holds_every_program_the_meta_disc_needs(
    parity: ModuleType,
) -> None:
    built = {
        f"recovery/bin/{parity.TRIPLES[t.arch]}/{t.exe}"
        for t in parity.TARGETS
    }
    assert built == {
        path for target in APPROVED_TARGETS for path in tier1_binary_paths(target)
    }


def test_no_other_rule_builds_a_file_under_bin() -> None:
    """A second recipe drifts from the one CI compares (#1223)."""
    makefile = (REPO_ROOT / "recovery" / "Makefile").read_text(encoding="utf-8")
    assert "tier1-bins:" in makefile
    assert re.findall(r"(?m)^bin/.*", makefile) == []
    # A recipe line that copies into bin/, whatever its rule is called.
    assert re.findall(r"(?m)^\t.*\bcp\b.*\sbin/", makefile) == []


def test_only_rebuilds_one_target(
    parity: ModuleType, capsys: pytest.CaptureFixture[str],
) -> None:
    _commit_all(parity)
    assert parity.main(["--only", "aarch64"]) == 0
    assert parity.rebuilt_names == [
        "aarch64/lcsas-restore", "aarch64/lcsas-shares", "aarch64/lcsas-ecc"]
    assert "PASS: 3 target(s)" in capsys.readouterr().out


def test_an_unknown_target_is_refused(parity: ModuleType) -> None:
    with pytest.raises(SystemExit) as exc:
        parity.main(["--only", "riscv64"])
    assert exc.value.code == 2
    assert parity.rebuilt_names == []


def test_write_replaces_what_differs(
    parity: ModuleType, capsys: pytest.CaptureFixture[str],
) -> None:
    _commit_all(parity)
    old = parity.BIN / "armv7" / "lcsas-ecc"
    old.write_bytes(b"old")
    gone = parity.BIN / "x86_64" / "lcsas-shares"
    gone.unlink()
    # Compared without --write, both fail the gate and stay as they are.
    assert parity.main([]) == 1
    assert old.read_bytes() == b"old" and not gone.exists()

    # Uncommitted changes are the point of --write: they do not fail it.
    assert parity.main(["--write"]) == 0
    assert old.read_bytes() == b"built" and gone.read_bytes() == b"built"
    assert "2 of 18 file(s)" in capsys.readouterr().out


def test_an_uncommitted_change_fails_the_gate(
    parity: ModuleType, capsys: pytest.CaptureFixture[str],
) -> None:
    _commit_all(parity)
    (parity.BIN / "x86_64" / "stray").write_bytes(b"x")
    assert parity.main([]) == 1
    assert "uncommitted changes" in capsys.readouterr().out


def test_build_txt_sends_the_reader_to_the_recipe(
    parity: ModuleType,
) -> None:
    """BUILD.txt on every META disc described an older build: no vendored
    source, one program, flags that gave other bytes (#1224,
    g-meta-supply-chain-4).  It names the recipe instead of copying it."""
    text = (REPO_ROOT / "recovery" / "docs" / "BUILD.txt").read_text(
        encoding="utf-8")
    programs = {t.exe.removesuffix(".exe") for t in parity.TARGETS}
    for name in ("TOOLCHAIN", "scripts/bin_parity.py", *programs):
        assert name in text, name
    assert not re.search(r"\bPhase\b", text)
    # It said the macOS and Windows programs are not compared, so a reader
    # would have put down a changed one to the compiler.
    parity.EXEMPT_FILE = REPO_ROOT / "recovery" / "BIN_PARITY_EXEMPT"
    assert parity.load_exempt() == {}, "BUILD.txt says all are compared"
    assert ("All of them, for Linux, macOS and Windows, come out the same "
            "byte for byte.") in " ".join(text.split())
    assert "not compared" not in " ".join(text.split())
    for word in ("sqlite", "zstd"):
        readme = (REPO_ROOT / "recovery" / "vendored" / word
                  / "README.txt").read_text(encoding="utf-8")
        version = re.search(rf"{word} (\d+\.\d+\.\d+)", text)
        assert version is not None, word
        assert version[1] in readme, (word, version[1])


@pytest.mark.parametrize("inside_a_checkout", [False, True])
def test_a_copy_off_a_disc_is_compared_with_no_git(
    parity: ModuleType, capsys: pytest.CaptureFixture[str],
    inside_a_checkout: bool,
) -> None:
    """BUILD.txt sends a reader here with a copy of the META disc's
    recovery/: bin/ has the long platform names, and git tracks nothing
    in it (the script used to stop with a git error)."""
    if inside_a_checkout:
        _git(parity.RECOVERY.parent, "init", "-q")
    for short, triple in parity.TRIPLES.items():
        (parity.BIN / short).rename(parity.BIN / triple)
    assert parity.main([]) == 0
    out = capsys.readouterr().out
    assert "PASS: 18 target(s)" in out
    assert "not a git checkout" in out

    (parity.BIN / "x86_64-pc-windows-gnu" / "lcsas-ecc.exe").write_bytes(b"?")
    assert parity.main([]) == 1
    assert "STALE   x86_64-windows/lcsas-ecc.exe" in capsys.readouterr().out


def test_ci_installs_the_pinned_zig_by_hash() -> None:
    """#1223 (g-meta-supply-chain-8): CI took zig by its version alone, so
    a wheel put up again under that version would have built the bins."""
    root = Path(__file__).resolve().parents[2]
    pin = (root / "recovery" / "TOOLCHAIN").read_text(encoding="utf-8").strip()
    wanted = (root / ".github" / "requirements" / "ziglang.txt").read_text(
        encoding="utf-8")
    assert f"\n{pin} \\\n" in wanted
    for name in ("bin-parity.yml", "test.yml"):
        text = (root / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert "--require-hashes -r .github/requirements/ziglang.txt" in text, name
        assert "cat recovery/TOOLCHAIN" not in text, name
