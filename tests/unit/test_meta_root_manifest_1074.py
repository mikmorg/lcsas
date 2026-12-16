"""The META disc's root files have a manifest; the tier-1 binaries are
checked for their machine (#1074).

The heir runs the root ``restore.sh``; the build replaces
``recovery/scripts/restore.sh`` with a two-line redirect, and the only
manifest was ``recovery/MANIFEST.sha256``.  So the root ``restore.sh``,
``restore.bat``, ``python_reader.py``, ``combine_shares.py``, ``tools/``
and ``metadata/`` had no hash row anywhere: a truncated root
``restore.sh`` passed the build gate, ``meta verify --strict`` and an
heir's ``sha256sum -c``.  Now:

* the root ``restore.sh`` is a required artifact;
* the build writes ``MANIFEST.sha256`` at the disc root, a row for every
  file outside ``recovery/``, which ``sha256sum -c`` reads;
* ``meta verify`` checks it (MISSING, MISMATCH; ABSENT on a disc built
  before it), plain since #1223; ``--strict`` adds EXTRA and checks that
  each per-target tier-1 binary is built for its target's machine (ELF,
  PE, Mach-O headers) and, on Linux, static (#1223).
"""

from __future__ import annotations

import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from lcsas.meta.binary_arch import (
    EXPECTED_FORMAT,
    arch_problem,
    read_binary_format,
)
from lcsas.meta.builder import (
    ROOT_MANIFEST,
    MetaVolumeBuilder,
    root_manifest,
    root_manifest_paths,
)
from lcsas.meta.required_contents import (
    APPROVED_TARGETS,
    required_meta_paths,
    tier1_binary_paths,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The committed tier-1 binaries' folders (recovery/bin/<short arch>/)
#: and the rust triple each is bundled under (_bundle_tier1_binaries).
SHORT_ARCH = {
    "x86_64": "x86_64-unknown-linux-musl",
    "aarch64": "aarch64-unknown-linux-musl",
    "armv7": "armv7-unknown-linux-gnueabihf",
    "aarch64-macos": "aarch64-apple-darwin",
    "x86_64-macos": "x86_64-apple-darwin",
    "x86_64-windows": "x86_64-pc-windows-gnu",
}

_ELF = {"x86-64": 62, "AArch64": 183, "ARM": 40}
_MACHO = {"x86-64": 0x01000007, "arm64": 0x0100000C}


#: ``EF_ARM_ABI_FLOAT_HARD`` plus EABI version 5, as the committed
#: armv7 binaries carry it.
_ARM_HARD_FLOAT = 0x05000400
_PT_LOAD, _PT_INTERP = 1, 3


def elf_file(
    machine: int, *, bits: int = 64, flags: int = 0,
    interp: bytes | None = None,
) -> bytes:
    """A little-endian ELF executable header with one PT_LOAD program
    header, plus a PT_INTERP one naming *interp* when it is given."""
    is64 = bits == 64
    ehsize, phentsize = (64, 56) if is64 else (52, 32)
    types = [_PT_LOAD] + ([_PT_INTERP] if interp is not None else [])
    data_at = ehsize + phentsize * len(types)
    ident = b"\x7fELF" + bytes([2 if is64 else 1, 1, 1]) + bytes(9)
    if is64:
        head = ident + struct.pack(
            "<HHIQQQIHHHHHH", 2, machine, 1, 0, ehsize, 0, flags, ehsize,
            phentsize, len(types), 0, 0, 0)
    else:
        head = ident + struct.pack(
            "<HHIIIIIHHHHHH", 2, machine, 1, 0, ehsize, 0, flags, ehsize,
            phentsize, len(types), 0, 0, 0)
    phdrs = b""
    for p_type in types:
        offset = data_at if p_type == _PT_INTERP else 0
        size = len(interp or b"") + 1 if p_type == _PT_INTERP else 0
        if is64:
            phdrs += struct.pack("<IIQQQQQQ", p_type, 4, offset, 0, 0,
                                 size, size, 1)
        else:
            phdrs += struct.pack("<IIIIIIII", p_type, offset, 0, 0, size,
                                 size, 4, 1)
    tail = (interp + b"\0") if interp is not None else b""
    return head + phdrs + tail


def minimal_header(target: str) -> bytes:
    """The smallest file ``arch_problem`` accepts as *target*'s: for
    Linux, a whole static ELF header (armv7 hard-float, #1223)."""
    fmt, machine = EXPECTED_FORMAT[target]
    if fmt.startswith("ELF"):
        bits = 64 if "64-bit" in fmt else 32
        flags = _ARM_HARD_FLOAT if machine == "ARM" else 0
        return elf_file(_ELF[machine], bits=bits, flags=flags)
    if fmt == "PE32+":
        head = bytearray(0x40 + 26)
        head[:2] = b"MZ"
        struct.pack_into("<I", head, 0x3C, 0x40)
        head[0x40:0x44] = b"PE\0\0"
        struct.pack_into("<H", head, 0x44, 0x8664)
        struct.pack_into("<H", head, 0x40 + 24, 0x20B)
        return bytes(head)
    return b"\xcf\xfa\xed\xfe" + struct.pack("<I", _MACHO[machine]) + bytes(8)


# ── the required list ────────────────────────────────────────────────


def test_the_root_restore_sh_is_required() -> None:
    paths = required_meta_paths()
    assert "restore.sh" in paths
    assert "restore.bat" in paths


# ── the header reader ────────────────────────────────────────────────


@pytest.mark.parametrize("short_arch", sorted(SHORT_ARCH))
def test_the_committed_tier1_binaries_are_for_their_target(
    short_arch: str,
) -> None:
    folder = REPO_ROOT / "recovery" / "bin" / short_arch
    binaries = sorted(p for p in folder.iterdir() if p.is_file())
    assert binaries, folder
    for binary in binaries:
        assert arch_problem(binary, SHORT_ARCH[short_arch]) is None, binary


@pytest.mark.parametrize("target", APPROVED_TARGETS)
def test_minimal_headers_read_as_their_target(
    tmp_path: Path, target: str,
) -> None:
    path = tmp_path / "bin"
    path.write_bytes(minimal_header(target))
    assert read_binary_format(path) == EXPECTED_FORMAT[target]


@pytest.mark.parametrize(("built_for", "folder", "words"), [
    ("x86_64-unknown-linux-musl", "aarch64-unknown-linux-musl",
     "ELF 64-bit LSB, x86-64"),
    ("aarch64-unknown-linux-musl", "armv7-unknown-linux-gnueabihf",
     "ELF 64-bit LSB, AArch64"),
    ("x86_64-unknown-linux-musl", "x86_64-apple-darwin", "ELF 64-bit"),
    ("x86_64-apple-darwin", "aarch64-apple-darwin", "Mach-O 64-bit, x86-64"),
    ("x86_64-pc-windows-gnu", "x86_64-unknown-linux-musl", "PE32+, x86-64"),
])
def test_a_binary_for_another_machine_is_named(
    tmp_path: Path, built_for: str, folder: str, words: str,
) -> None:
    path = tmp_path / "bin"
    path.write_bytes(minimal_header(built_for))
    problem = arch_problem(path, folder)
    assert problem is not None and words in problem
    assert folder in problem


@pytest.mark.parametrize("target", APPROVED_TARGETS)
def test_minimal_headers_pass_the_arch_check(
    tmp_path: Path, target: str,
) -> None:
    path = tmp_path / "bin"
    path.write_bytes(minimal_header(target))
    assert arch_problem(path, target) is None


# ── a Linux tier-1 binary is static; armv7 is hard-float (#1223) ─────


@pytest.mark.parametrize(("target", "machine", "bits", "flags", "interp"), [
    ("x86_64-unknown-linux-musl", "x86-64", 64, 0,
     b"/lib64/ld-linux-x86-64.so.2"),
    ("aarch64-unknown-linux-musl", "AArch64", 64, 0,
     b"/lib/ld-linux-aarch64.so.1"),
    ("armv7-unknown-linux-gnueabihf", "ARM", 32, _ARM_HARD_FLOAT,
     b"/lib/ld-linux-armhf.so.3"),
])
def test_a_dynamically_linked_linux_binary_is_named(
    tmp_path: Path, target: str, machine: str, bits: int, flags: int,
    interp: bytes,
) -> None:
    """The right machine, but glibc and dynamic, as the Makefile's own
    x86_64 recipe (plain ``cc``, no ``-static``) builds it."""
    path = tmp_path / "bin"
    path.write_bytes(elf_file(_ELF[machine], bits=bits, flags=flags,
                              interp=interp))
    assert read_binary_format(path) == EXPECTED_FORMAT[target]
    problem = arch_problem(path, target)
    assert problem == (
        f"is dynamically linked (PT_INTERP {interp.decode()}); {target} "
        f"needs a static binary")


def test_a_soft_float_armv7_binary_is_named(tmp_path: Path) -> None:
    path = tmp_path / "bin"
    path.write_bytes(elf_file(_ELF["ARM"], bits=32, flags=0x05000200))
    problem = arch_problem(path, "armv7-unknown-linux-gnueabihf")
    assert problem is not None
    assert "hard-float" in problem and "EF_ARM_ABI_FLOAT_HARD" in problem


def test_a_short_elf_header_or_program_header_table_is_named(
    tmp_path: Path,
) -> None:
    path = tmp_path / "bin"
    # The 20 bytes read_binary_format needs, but not a whole ELF header.
    path.write_bytes(elf_file(_ELF["x86-64"])[:20])
    assert "truncated ELF header" in str(
        arch_problem(path, "x86_64-unknown-linux-musl"))
    # A program header table past the end of the file.
    path.write_bytes(elf_file(_ELF["x86-64"])[:64])
    assert "past the end of the file" in str(
        arch_problem(path, "x86_64-unknown-linux-musl"))


@pytest.mark.parametrize(
    ("field_at", "value"),
    [
        (32, 2**64 - 1),  # e_phoff: too big for a seek
        (32, 2**63 - 1),  # e_phoff: a seek the kernel refuses
        (64 + 56 + 8, 2**64 - 2),  # the PT_INTERP entry's p_offset
    ],
)
def test_a_header_offset_past_the_file_is_reported_not_raised(
    tmp_path: Path, field_at: int, value: int,
) -> None:
    """#1256 review: a wild offset must be a problem verify prints, not
    an exception that aborts verify before it prints what it found."""
    data = bytearray(elf_file(_ELF["x86-64"], interp=b"/lib/ld.so"))
    struct.pack_into("<Q", data, field_at, value)
    path = tmp_path / "bin"
    path.write_bytes(bytes(data))
    problem = arch_problem(path, "x86_64-unknown-linux-musl")
    assert problem is not None
    assert "past the end of the file" in problem or "malformed" in problem


def test_macos_and_windows_binaries_are_not_walked(tmp_path: Path) -> None:
    """The static rule is for the Linux targets only: a Mach-O or PE
    header with nothing after it still passes."""
    for target in ("aarch64-apple-darwin", "x86_64-pc-windows-gnu"):
        path = tmp_path / target
        path.write_bytes(minimal_header(target))
        assert arch_problem(path, target) is None


def test_a_truncated_or_foreign_file_is_named(tmp_path: Path) -> None:
    path = tmp_path / "bin"
    path.write_bytes(b"\x7fEL")
    assert "not an ELF, PE or Mach-O" in str(
        arch_problem(path, "x86_64-unknown-linux-musl"))
    path.write_bytes(b"\xca\xfe\xba\xbe" + bytes(8))
    assert "universal" in str(arch_problem(path, "aarch64-apple-darwin"))


# ── the manifest the build writes ────────────────────────────────────


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A real build(), less the ~200 MB tool bundling (one small file
    stands in for tools/) and with an empty upstream cache."""
    if not (REPO_ROOT / "recovery" / "scripts" / "restore.sh").is_file():
        pytest.skip("no recovery/ tree in this checkout")
    tmp = tmp_path_factory.mktemp("meta-1074")
    out = tmp / "meta"
    with pytest.MonkeyPatch.context() as mp:
        cache = tmp / "empty-cache"
        cache.mkdir()
        mp.setenv("LCSAS_RECOVERY_CACHE", str(cache))
        builder = MetaVolumeBuilder(out, allow_no_dvdisaster_source=True)

        def _no_tools() -> None:
            (out / "tools" / "bin").mkdir(parents=True, exist_ok=True)
            (out / "tools" / "lib").mkdir(parents=True, exist_ok=True)
            (out / "tools" / "bin" / "rustic").write_bytes(b"stand-in\n")

        mp.setattr(builder, "_bundle_tools", _no_tools)
        builder.build()
    return out


def test_the_root_manifest_lists_every_file_outside_recovery(
    built: Path,
) -> None:
    text = (built / ROOT_MANIFEST).read_text(encoding="utf-8")
    rows = [line.split("  ", 1)[1] for line in text.splitlines()]
    assert rows == sorted(rows)
    listed = {r.removeprefix("./") for r in rows}
    for rel in ("restore.sh", "restore.bat", "python_reader.py",
                "combine_shares.py", "START_HERE.txt", "VOLUME_INFO.txt",
                "volume_info.json", "DISC_CARE.txt", "tools/bin/rustic",
                "source/README.md"):
        assert rel in listed, rel
    assert ROOT_MANIFEST not in listed
    assert ".incomplete" not in listed
    assert not any(r.startswith("recovery/") for r in listed)
    on_disc = {
        p.relative_to(built).as_posix() for p in built.rglob("*")
        if p.is_file() and p.relative_to(built).parts[0] != "recovery"
    } - {ROOT_MANIFEST}
    assert listed == on_disc
    assert text == root_manifest(built)


def test_sha256sum_checks_the_root_manifest(built: Path) -> None:
    if shutil.which("sha256sum") is None:
        pytest.skip("no sha256sum")
    proc = subprocess.run(
        ["sha256sum", "--quiet", "-c", ROOT_MANIFEST], cwd=built,
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_the_walk_skips_recovery_the_marker_and_folder_links(
    tmp_path: Path,
) -> None:
    root = tmp_path / "disc"
    (root / "recovery").mkdir(parents=True)
    (root / "recovery" / "x").write_text("x")
    (root / "a.txt").write_text("a")
    (root / ".incomplete").write_text("building")
    (root / ROOT_MANIFEST).write_text("old\n")
    (root / "sub").mkdir()
    (root / "sub" / "b.txt").write_text("b")
    (root / "link.txt").symlink_to("a.txt")
    (root / "dirlink").symlink_to("sub")
    assert root_manifest_paths(root) == ["a.txt", "link.txt", "sub/b.txt"]


# ── meta verify --strict ─────────────────────────────────────────────


def _copy(built: Path, tmp_path: Path) -> Path:
    out = tmp_path / "meta"
    shutil.copytree(built, out, symlinks=True)
    return out


def _verify(out: Path) -> int:
    from lcsas.cli.main import main

    return main(["meta", "verify", str(out), "--strict"])


def _with_tier1_headers(out: Path) -> None:
    """The dev build bundles the committed tier-1 binaries; make sure the
    one the tests swap exists for every target."""
    for target in APPROVED_TARGETS:
        for rel in tier1_binary_paths(target):
            path = out / rel
            if not path.is_file():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(minimal_header(target))


def test_strict_passes_the_root_manifest_of_a_fresh_build(
    built: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    out = _copy(built, tmp_path)
    caplog.set_level("INFO")
    _verify(out)
    assert "(MANIFEST.sha256 at the disc root)" not in caplog.text
    assert "ARCH" not in caplog.text


def test_strict_catches_a_truncated_root_restore_sh(
    built: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    out = _copy(built, tmp_path)
    data = (out / "restore.sh").read_bytes()
    (out / "restore.sh").write_bytes(data[: len(data) // 2])
    assert _verify(out) == 1
    assert "MISMATCH restore.sh  (MANIFEST.sha256 at the disc root)" in (
        caplog.text)


def test_strict_catches_missing_and_extra_root_files(
    built: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    out = _copy(built, tmp_path)
    (out / "combine_shares.py").unlink()
    (out / "tools" / "stowaway").write_text("x")
    assert _verify(out) == 1
    assert "MISSING  combine_shares.py  (MANIFEST.sha256 at the disc root)" in (
        caplog.text)
    assert "EXTRA    tools/stowaway  (MANIFEST.sha256 at the disc root)" in (
        caplog.text)


def test_strict_reports_a_disc_without_a_root_manifest(
    built: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    out = _copy(built, tmp_path)
    (out / ROOT_MANIFEST).unlink()
    assert _verify(out) == 1
    assert f"ABSENT   {ROOT_MANIFEST}" in caplog.text
    assert "older discs may predate it" in caplog.text


def test_strict_catches_a_binary_for_the_wrong_machine(
    built: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    out = _copy(built, tmp_path)
    _with_tier1_headers(out)
    target = "aarch64-unknown-linux-musl"
    swapped = out / f"recovery/bin/{target}/lcsas-restore"
    swapped.write_bytes(minimal_header("x86_64-unknown-linux-musl"))
    # Keep both manifests in step, so only the header gives it away.
    MetaVolumeBuilder(out)._regenerate_recovery_manifest(out / "recovery")
    assert _verify(out) == 1
    assert (f"ARCH     recovery/bin/{target}/lcsas-restore is ELF 64-bit "
            f"LSB, x86-64; {target} needs ELF 64-bit LSB, AArch64") in (
                caplog.text)
    assert "1 built for the wrong machine" in caplog.text
