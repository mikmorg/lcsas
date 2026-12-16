"""Which machine a tier-1 binary on the META disc is built for (#1074).

``lcsas meta verify --strict`` reads the header of every per-target
tier-1 binary (``recovery/bin/<rust triple>/lcsas-restore``,
``lcsas-ecc``, ``lcsas-shares``) and checks that its format and machine
are the target's: a Linux build in a macOS folder, or an x86-64 build in
the aarch64 folder, passes every hash check (the manifest is written
from what was bundled) and fails only on the heir's computer.

Standard library only: the headers are read here, not by ``file``.

* ELF: ``EI_CLASS`` (32- or 64-bit), ``EI_DATA`` (byte order) and
  ``e_machine``.
* PE: ``MZ``, ``e_lfanew`` → ``PE\\0\\0``, the COFF ``Machine`` and the
  optional header's magic (PE32 or PE32+).
* Mach-O: a thin 64-bit file's ``cputype``.  A universal ("fat") file is
  reported as such: the builder ships thin binaries only.

A Linux target's binary must also be static: no ``PT_INTERP`` program
header, whose loader a bare or musl host may lack (#1223).  The armv7
one must be hard-float (``EF_ARM_ABI_FLOAT_HARD`` in ``e_flags``).
Only the tier-1 binaries are checked; the bundled CPython is dynamic by
design and travels with its musl loader (``MUSL_LOADER_ARCH``).
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

from lcsas.meta.required_contents import APPROVED_TARGETS

#: What each approved target's tier-1 binaries must be: (format, machine),
#: as read_binary_format() words them.
EXPECTED_FORMAT: dict[str, tuple[str, str]] = {
    "x86_64-unknown-linux-musl": ("ELF 64-bit LSB", "x86-64"),
    "aarch64-unknown-linux-musl": ("ELF 64-bit LSB", "AArch64"),
    "armv7-unknown-linux-gnueabihf": ("ELF 32-bit LSB", "ARM"),
    "aarch64-apple-darwin": ("Mach-O 64-bit", "arm64"),
    "x86_64-apple-darwin": ("Mach-O 64-bit", "x86-64"),
    "x86_64-pc-windows-gnu": ("PE32+", "x86-64"),
}
assert set(EXPECTED_FORMAT) == set(APPROVED_TARGETS), (
    "EXPECTED_FORMAT drifted from APPROVED_TARGETS "
    "(src/lcsas/meta/required_contents.py)"
)

_ELF_MACHINES = {3: "x86", 40: "ARM", 62: "x86-64", 183: "AArch64",
                 243: "RISC-V", 8: "MIPS", 20: "PowerPC", 21: "PowerPC64"}
_PE_MACHINES = {0x8664: "x86-64", 0x14C: "x86", 0xAA64: "ARM64",
                0x1C0: "ARM", 0x1C4: "ARM Thumb-2"}
_MACHO_CPUS = {0x01000007: "x86-64", 0x0100000C: "arm64", 7: "x86",
               12: "ARM", 0x01000012: "PowerPC64", 18: "PowerPC"}

# How much of the file the header checks need: the ELF and Mach-O
# fields are in the first 20 bytes; a PE's are at e_lfanew, which the
# linkers put within the first few hundred bytes.
_HEAD = 4096


def read_binary_format(path: Path) -> tuple[str, str] | None:
    """``(format, machine)`` of the executable at *path*, or None when it
    is none of ELF, PE or Mach-O (or too short to say)."""
    with open(path, "rb") as fh:
        head = fh.read(_HEAD)
    if head[:4] == b"\x7fELF" and len(head) >= 20:
        bits = {1: "32-bit", 2: "64-bit"}.get(head[4], f"class {head[4]}")
        order = {1: "<", 2: ">"}.get(head[5])
        if order is None:
            return f"ELF {bits}", f"byte order {head[5]}"
        (machine,) = struct.unpack_from(order + "H", head, 18)
        endian = "LSB" if order == "<" else "MSB"
        return (f"ELF {bits} {endian}",
                _ELF_MACHINES.get(machine, f"machine {machine}"))
    if head[:2] == b"MZ" and len(head) >= 0x40:
        (lfanew,) = struct.unpack_from("<I", head, 0x3C)
        if lfanew + 26 <= len(head) and head[lfanew:lfanew + 4] == b"PE\0\0":
            (machine,) = struct.unpack_from("<H", head, lfanew + 4)
            (magic,) = struct.unpack_from("<H", head, lfanew + 24)
            kind = {0x10B: "PE32", 0x20B: "PE32+"}.get(magic, "PE")
            return kind, _PE_MACHINES.get(machine, f"machine 0x{machine:x}")
        return "MZ (DOS)", "no PE header"
    if len(head) >= 8:
        magic = head[:4]
        if magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
            (cpu,) = struct.unpack_from("<i", head, 4)
            bits = "64-bit" if magic[0] == 0xCF else "32-bit"
            return (f"Mach-O {bits}",
                    _MACHO_CPUS.get(cpu & 0xFFFFFFFF, f"cputype 0x{cpu:x}"))
        if magic in (b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce"):
            return "Mach-O big-endian", "not a macOS on Intel or Apple Silicon"
        if magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
            return "Mach-O universal (fat)", "several machines"
    return None


#: The Linux targets, whose tier-1 binaries must also be static: no
#: PT_INTERP, so no loader from the host is needed (#1223).  A glibc
#: build of the right machine names /lib64/ld-linux-x86-64.so.2 there
#: and fails on a musl host or a host without that loader.
_STATIC_ELF_TARGETS = frozenset({
    "x86_64-unknown-linux-musl",
    "aarch64-unknown-linux-musl",
    "armv7-unknown-linux-gnueabihf",
})
#: armv7 binaries must be built for the hard-float ABI the target's
#: name says (gnueabihf): ``EF_ARM_ABI_FLOAT_HARD`` in ``e_flags``.
_HARD_FLOAT_TARGETS = frozenset({"armv7-unknown-linux-gnueabihf"})
_EF_ARM_ABI_FLOAT_HARD = 0x400
_PT_INTERP = 3


def elf_link_problem(path: Path, target: str) -> str | None:
    """Why the ELF at *path*, already read as *target*'s format and
    machine, cannot run on a bare *target* host, or None.

    Walks the program headers (``e_phoff``, ``e_phnum``,
    ``e_phentsize``) for a ``PT_INTERP`` segment: a dynamically linked
    binary needs the loader it names.  For armv7, also requires
    ``EF_ARM_ABI_FLOAT_HARD`` in ``e_flags``.  A header whose offsets
    run past the end of the file is reported as malformed, never raised:
    ``meta verify`` must finish and print every problem it found.
    """
    try:
        return _elf_link_problem(path, target)
    except (OSError, ValueError, struct.error) as exc:
        return f"has a malformed ELF header ({exc})"


def _elf_link_problem(path: Path, target: str) -> str | None:
    with open(path, "rb") as fh:
        size_on_disk = os.fstat(fh.fileno()).st_size
        head = fh.read(64)
        if len(head) < 20 or head[:4] != b"\x7fELF":
            return "is not an ELF file"
        is64 = head[4] == 2
        order = "<" if head[5] == 1 else ">"
        size = 64 if is64 else 52
        if len(head) < size:
            return "has a truncated ELF header"
        if is64:
            (phoff,) = struct.unpack_from(order + "Q", head, 32)
            (flags, _ehsize, phentsize, phnum) = struct.unpack_from(
                order + "IHHH", head, 48)
        else:
            (phoff,) = struct.unpack_from(order + "I", head, 28)
            (flags, _ehsize, phentsize, phnum) = struct.unpack_from(
                order + "IHHH", head, 36)
        if (target in _HARD_FLOAT_TARGETS
                and not flags & _EF_ARM_ABI_FLOAT_HARD):
            return (f"is not built for the hard-float ABI (e_flags "
                    f"0x{flags:x} lacks EF_ARM_ABI_FLOAT_HARD 0x400); "
                    f"{target} needs it")
        if phnum == 0:
            return None
        if phentsize < (56 if is64 else 32):
            return (f"has a malformed program header table (entry size "
                    f"{phentsize})")
        if phoff + phnum * phentsize > size_on_disk:
            return "has a program header table that runs past the end of the file"
        fh.seek(phoff)
        table = fh.read(phnum * phentsize)
        if len(table) < phnum * phentsize:
            return "has a program header table that runs past the end of the file"
        for i in range(phnum):
            (p_type,) = struct.unpack_from(order + "I", table, i * phentsize)
            if p_type != _PT_INTERP:
                continue
            (p_offset,) = struct.unpack_from(
                order + ("Q" if is64 else "I"), table,
                i * phentsize + (8 if is64 else 4))
            if p_offset >= size_on_disk:
                return ("is dynamically linked (a PT_INTERP segment, its "
                        f"offset past the end of the file); {target} needs "
                        "a static binary")
            fh.seek(p_offset)
            interp = fh.read(256).split(b"\0", 1)[0].decode("ascii", "replace")
            return (f"is dynamically linked (PT_INTERP {interp or '?'}); "
                    f"{target} needs a static binary")
    return None


def arch_problem(path: Path, target: str) -> str | None:
    """Why the binary at *path* cannot run on *target*, or None if it can.

    *target* is an approved rust triple.  The words name what the file
    is and what the target needs, for ``meta verify`` to print.  A
    Linux target's binary must also be static, and an armv7 one
    hard-float (``elf_link_problem``).
    """
    want = EXPECTED_FORMAT[target]
    got = read_binary_format(path)
    if got == want:
        if target in _STATIC_ELF_TARGETS:
            return elf_link_problem(path, target)
        return None
    what = "not an ELF, PE or Mach-O executable" if got is None else (
        f"{got[0]}, {got[1]}")
    return f"is {what}; {target} needs {want[0]}, {want[1]}"
