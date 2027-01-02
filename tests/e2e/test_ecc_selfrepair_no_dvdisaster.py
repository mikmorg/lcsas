"""Always-on RS03 self-repair with ONLY the in-house tool [FMT-01].

The headline gate for FMT-01: prove that a corrupted RS03-augmented disc
image is repaired byte-identically using NOTHING but the bundled LCSAS
tooling (``lcsas-ecc``) -- no ``dvdisaster``, no ``ddrescue`` -- even when
a ``dvdisaster`` on PATH actively fails (exits 127).

Unlike ``tests/integration/test_ecc_repair.py`` (which augments with the
real dvdisaster and pads to a ~700 MB full medium, hence opt-in + slow),
this test builds a TINY unpadded augmented image with the in-repo fixture
generator (``recovery/tests/ecc_make_fixture.c``, which reuses the
shipped rs03 encoder/decoder), so it runs in well under a second and ships
in the default suite.

Flow:
  1. compile ecc_make_fixture + lcsas-ecc from source with cc;
  2. generate a small RS03 image; snapshot its data region;
  3. overwrite a data sector (simulated bit-rot) -> verify reports damage;
  4. put a dvdisaster shim that exits 127 first on PATH;
  5. run ``lcsas-ecc fix`` -> assert it repairs the data byte-identically.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RECOVERY = REPO_ROOT / "recovery"
ECC_DIR = RECOVERY / "src" / "lcsas-ecc"
FIXTURE_SRC = RECOVERY / "tests" / "ecc_make_fixture.c"

SECTOR = 2048

_CC = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")

pytestmark = pytest.mark.skipif(
    _CC is None,
    reason="needs a C compiler (cc/gcc/clang) to build the ecc fixture + tool",
)


def _compile(out: Path, *sources: Path, includes: tuple[Path, ...] = ()) -> None:
    cmd = [
        _CC, "-std=c89", "-O1", "-D_POSIX_C_SOURCE=200809L",
        "-D_FILE_OFFSET_BITS=64", "-Wno-long-long",
    ]
    for inc in includes:
        cmd += ["-I", str(inc)]
    cmd += [str(s) for s in sources]
    cmd += ["-o", str(out)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, f"compile failed:\n{res.stderr}"


@pytest.fixture(scope="module")
def ecc_tools(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Build (ecc_make_fixture, lcsas-ecc) once for the module."""
    bdir = tmp_path_factory.mktemp("ecc_tools")
    gf = ECC_DIR / "gf256.c"
    rs = ECC_DIR / "rs03.c"
    main = ECC_DIR / "main.c"

    fixture = bdir / "ecc_make_fixture"
    _compile(fixture, FIXTURE_SRC, gf, rs, includes=(ECC_DIR,))

    ecc = bdir / "lcsas-ecc"
    _compile(ecc, main, gf, rs, includes=(ECC_DIR,))
    return fixture, ecc


def _make_fixture(fixture_bin: Path, out: Path) -> None:
    res = subprocess.run([str(fixture_bin), str(out)],
                         capture_output=True, text=True)
    assert res.returncode == 0, f"fixture gen failed:\n{res.stderr}"
    assert out.is_file() and out.stat().st_size > 0


def _dvdisaster_127_shim(dirpath: Path) -> dict[str, str]:
    """Return an env whose PATH has a dvdisaster that always exits 127."""
    dirpath.mkdir(parents=True, exist_ok=True)
    shim = dirpath / "dvdisaster"
    shim.write_text("#!/bin/sh\necho 'dvdisaster: shimmed (exit 127)' >&2\nexit 127\n")
    shim.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{dirpath}{os.pathsep}{env.get('PATH', '')}"
    return env


def test_selfrepair_byte_identical_without_dvdisaster(
    ecc_tools: tuple[Path, Path], tmp_path: Path
) -> None:
    fixture_bin, ecc = ecc_tools
    img = tmp_path / "disc.img"
    _make_fixture(fixture_bin, img)

    env = _dvdisaster_127_shim(tmp_path / "shimbin")
    # Sanity: the shim really fails, so any success below is lcsas-ecc's.
    assert subprocess.run(["dvdisaster"], env=env,
                          capture_output=True).returncode == 127

    original = img.read_bytes()

    # A clean image verifies OK (exit 0).
    r = subprocess.run([str(ecc), "verify", str(img)], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, f"clean image should verify: {r.stderr}"

    # Corrupt one data sector (sector 5 is well inside the data region).
    data = bytearray(original)
    base = 5 * SECTOR
    for i in range(base, base + 64):
        data[i] ^= 0xFF
    img.write_bytes(bytes(data))
    assert img.read_bytes() != original

    # verify must now report damage (exit 1), NOT crash / NOT pass.
    r = subprocess.run([str(ecc), "verify", str(img)], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 1, (
        f"corrupted image must report damage (exit 1); got {r.returncode}\n"
        f"{r.stdout}\n{r.stderr}"
    )

    # Repair in place using ONLY lcsas-ecc (dvdisaster on PATH exits 127).
    r = subprocess.run([str(ecc), "fix", str(img)], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, (
        f"lcsas-ecc fix should fully repair; got {r.returncode}\n"
        f"{r.stdout}\n{r.stderr}"
    )

    # The repaired image is byte-identical to the original.
    assert img.read_bytes() == original, "repair was not byte-identical"

    # And it verifies clean again.
    r = subprocess.run([str(ecc), "verify", str(img)], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, f"repaired image should verify clean: {r.stderr}"


def test_fix_to_out_leaves_source_untouched(
    ecc_tools: tuple[Path, Path], tmp_path: Path
) -> None:
    """`lcsas-ecc fix --out F` writes the repair to F, not in place."""
    fixture_bin, ecc = ecc_tools
    img = tmp_path / "disc.img"
    _make_fixture(fixture_bin, img)
    original = img.read_bytes()

    data = bytearray(original)
    base = 7 * SECTOR
    for i in range(base, base + 64):
        data[i] ^= 0xAA
    corrupted = bytes(data)
    img.write_bytes(corrupted)

    out = tmp_path / "repaired.img"
    r = subprocess.run([str(ecc), "fix", str(img), "--out", str(out)],
                       capture_output=True, text=True)
    assert r.returncode == 0, f"fix --out failed: {r.stderr}"
    # Source unchanged; output is the byte-identical repair.
    assert img.read_bytes() == corrupted, "source image must be untouched"
    assert out.read_bytes() == original, "out image must be the clean repair"


# ---- #1066: damage to the CRC layer itself --------------------------------
#
# The fixture's geometry (ecc_make_fixture.c): 3 sectors per layer, 85 data
# layers (84 data + the CRC layer), so the CRC layer is sectors 252..254.
# CRC sector 252+i holds the CRCs of the data sectors at position i+1.
FIRST_CRC = 84 * 3


@pytest.fixture(scope="module")
def images(
    ecc_tools: tuple[Path, Path], tmp_path_factory: pytest.TempPathFactory,
) -> dict[bool, bytes]:
    """The clean fixture image, with CrcBlocks and legacy, built once
    (each build solves 170 parity roots per position)."""
    fixture_bin, _ = ecc_tools
    d = tmp_path_factory.mktemp("ecc_images")
    out: dict[bool, bytes] = {}
    for legacy in (False, True):
        img = d / f"legacy{int(legacy)}.img"
        args = [str(fixture_bin), str(img)] + (["--legacy"] if legacy else [])
        assert subprocess.run(args, capture_output=True).returncode == 0
        out[legacy] = img.read_bytes()
    return out


def _zero_sectors(img: Path, sectors: list[int]) -> None:
    data = bytearray(img.read_bytes())
    for s in sectors:
        data[s * SECTOR:(s + 1) * SECTOR] = bytes(SECTOR)
    img.write_bytes(bytes(data))


@pytest.mark.parametrize("legacy", [False, True], ids=["crcblocks", "legacy"])
@pytest.mark.parametrize(
    "victims",
    [
        [FIRST_CRC + 1],                    # the CRC sector alone
        [FIRST_CRC + 1, 7 * 3 + 2],         # + a data sector it covered
        [FIRST_CRC + 2, 3 * 3 + 0],         # the wrap: last CRC sector
    ],
    ids=["crc-only", "crc+covered-data", "crc-wrap+data"],
)
def test_crc_layer_damage_repairs(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
    legacy: bool, victims: list[int],
) -> None:
    """A zeroed CRC sector (what `dd conv=noerror,sync` leaves for an
    unreadable one) is one damaged sector, not 84, and fix repairs it:
    before #1066 verify blamed every data sector the CRC sector covered
    and fix refused to write.  `legacy` is an image with no CrcBlocks,
    as lcsas-ecc augment wrote them before."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    original = images[legacy]
    img.write_bytes(original)
    _zero_sectors(img, victims)

    r = subprocess.run([str(ecc), "verify", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert f"-- {len(victims)} damaged sector(s): " in r.stdout, r.stdout

    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert img.read_bytes() == original, "repair was not byte-identical"
    assert not Path(str(img) + ".part").exists()


# ---- #1071: fix never damages the image it was given ----------------------

def _damaged_fixture(clean: bytes, img: Path) -> bytes:
    img.write_bytes(clean)
    _zero_sectors(img, [5])
    return img.read_bytes()


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
def test_fix_full_disk_keeps_original(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
) -> None:
    """The repaired copy goes to <image>.part first.  A full disk while
    writing it (here: .part is /dev/full) leaves the image as it was and
    says so -- the old fix truncated the image in place first."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    damaged = _damaged_fixture(images[False], img)
    part = tmp_path / "disc.img.part"
    part.symlink_to("/dev/full")

    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "disc.img is unchanged" in r.stderr, r.stderr
    assert img.read_bytes() == damaged
    assert not part.is_symlink() and not part.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_fix_unwritable_dir_keeps_original(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
) -> None:
    _, ecc = ecc_tools
    d = tmp_path / "ro"
    d.mkdir()
    img = d / "disc.img"
    damaged = _damaged_fixture(images[False], img)
    d.chmod(0o555)
    try:
        r = subprocess.run([str(ecc), "fix", str(img)],
                           capture_output=True, text=True)
    finally:
        d.chmod(0o755)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "is unchanged" in r.stderr, r.stderr
    assert img.read_bytes() == damaged


def test_fix_replaces_stale_part(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
) -> None:
    """A .part left by an interrupted run is overwritten, then renamed."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    _damaged_fixture(images[False], img)
    part = tmp_path / "disc.img.part"
    part.write_bytes(b"left over from an interrupted repair")

    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert img.read_bytes() == images[False]
    assert not part.exists()


# Every data sector at position 0, and 90 of the 170 parity sectors
# there: 174 damaged > 170 roots.  (Position 0 spares the ECC header,
# sector 250 = layer 83 position 1.)  Its CRC sector (252), which holds
# the CRCs of position 1, is left intact.
PAST_PARITY_AT_0 = [layer * 3 for layer in range(84)] + [
    255 + k * 3 for k in range(90)
]


def test_fix_uncorrectable_writes_nothing(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
) -> None:
    """Damage past capacity at the only damaged position: nothing can be
    repaired, so exit 1, image untouched, no .part left."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    img.write_bytes(images[False])
    _zero_sectors(img, PAST_PARITY_AT_0)
    damaged = img.read_bytes()
    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert ("NOT REPAIRED" in r.stdout
            and "-- 0 sector(s) reconstructed, 174 still damaged" in r.stdout
            ), r.stdout
    assert "nothing was repaired" in r.stderr, r.stderr
    assert img.read_bytes() == damaged
    assert not Path(str(img) + ".part").exists()


def test_fix_partial_repair_keeps_the_rest(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
) -> None:
    """#1188: position 0 past its parity no longer costs the rest.  One
    data sector at position 1 and one at position 2 are repaired
    byte-identically and written in place; position 0 stays exactly as
    it was; fix says how many sectors it repaired and how many are still
    damaged, and exits 1.  The old fix wrote nothing."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    original = images[False]
    img.write_bytes(original)
    _zero_sectors(img, PAST_PARITY_AT_0 + [0 * 3 + 1, 5 * 3 + 2])
    damaged = img.read_bytes()

    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert ("PARTLY REPAIRED" in r.stdout
            and "-- 2 sector(s) reconstructed, 174 still damaged" in r.stdout
            ), r.stdout
    assert "at 1 of 3 damaged codeword position(s)" in r.stderr, r.stderr
    assert not Path(str(img) + ".part").exists()
    repaired = img.read_bytes()
    assert len(repaired) == len(original)
    for s in range(len(original) // SECTOR):
        want = damaged if s % 3 == 0 else original
        assert repaired[s * SECTOR:(s + 1) * SECTOR] == \
            want[s * SECTOR:(s + 1) * SECTOR], f"sector {s}"

    # What is left is position 0's damage, by kind.
    r = subprocess.run([str(ecc), "verify", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "-- 174 damaged sector(s): 84 data, 0 CRC, 90 parity" in r.stdout, (
        r.stdout)


def test_fix_leaves_a_position_it_cannot_check(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
) -> None:
    """#1188 review: position 0 past its parity, and its CRC sector
    (which holds the CRCs of position 1) lost with it.  The data sector
    lost at position 1 decodes, but nothing outside the decode can
    check it, so it is not written: position 1 stays as it was, and fix
    says so.  Position 2 is repaired."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    original = images[False]
    img.write_bytes(original)
    _zero_sectors(img, PAST_PARITY_AT_0 + [FIRST_CRC, 0 * 3 + 1, 5 * 3 + 2])
    damaged = img.read_bytes()

    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert ("PARTLY REPAIRED" in r.stdout
            and "-- 1 sector(s) reconstructed, 176 still damaged" in r.stdout
            ), r.stdout
    assert "at 2 of 3 damaged codeword position(s)" in r.stderr, r.stderr
    assert "could not be checked" in r.stderr, r.stderr
    repaired = img.read_bytes()
    for s in range(len(original) // SECTOR):
        want = damaged if s % 3 in (0, 1) else original
        assert repaired[s * SECTOR:(s + 1) * SECTOR] == \
            want[s * SECTOR:(s + 1) * SECTOR], f"sector {s}"


def test_fix_partial_repair_to_out(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
) -> None:
    """A part repair with --out goes to that file; the image is left as
    it was."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    img.write_bytes(images[False])
    _zero_sectors(img, PAST_PARITY_AT_0 + [5 * 3 + 2])
    damaged = img.read_bytes()
    out = tmp_path / "repaired.img"
    r = subprocess.run([str(ecc), "fix", str(img), "--out", str(out)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "-- 1 sector(s) reconstructed, 174 still damaged" in r.stdout, (
        r.stdout)
    assert img.read_bytes() == damaged
    got = out.read_bytes()
    assert got[17 * SECTOR:18 * SECTOR] == images[False][17 * SECTOR:18 * SECTOR]


# ---- #1070: an ECC header that fails its own CRC --------------------------
#
# The fixture's ECC header is the two sectors at 250 (= its data_sectors).
HEADER = FIRST_CRC - 2


@pytest.mark.parametrize(
    ("legacy", "offset", "source"),
    [
        (False, 68, "recorded in its CRC blocks"),   # the sectors field
        (False, None, "recorded in its CRC blocks"),  # the whole sector
        (True, 84, "its parity confirms"),           # not geometry, no blocks
    ],
    ids=["sectors-field", "zeroed", "legacy-creator-byte"],
)
def test_damaged_header_rebuilt_and_repaired(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
    legacy: bool, offset: int | None, source: str,
) -> None:
    """A header that fails its self-CRC is not trusted as it stands: the
    layout comes from the CrcBlocks (or, with none, from its own fields
    once the parity confirms them), verify counts the header sector, and
    fix rewrites it.  Before #1070 a damaged sectors field gave "no RS03
    ECC header" (exit 2) and a damaged geometry field a wrong layout."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    original = images[legacy]
    data = bytearray(original)
    assert data[HEADER * SECTOR:HEADER * SECTOR + 16] == b"*dvdisaster*RS03"
    if offset is None:
        data[HEADER * SECTOR:(HEADER + 1) * SECTOR] = bytes(SECTOR)
    else:
        data[HEADER * SECTOR + offset] ^= 0x10
    img.write_bytes(bytes(data))

    r = subprocess.run([str(ecc), "info", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "header in" in r.stderr and source in r.stderr, r.stderr
    assert "sectors per layer : 3" in r.stdout, r.stdout

    r = subprocess.run([str(ecc), "verify", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "-- 1 damaged sector(s): 1 data, 0 CRC, 0 parity" in r.stdout, (
        r.stdout)

    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert img.read_bytes() == original, "repair was not byte-identical"

    # The rewritten header holds up on its own again.
    r = subprocess.run([str(ecc), "info", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "damaged" not in r.stderr, r.stderr


def test_damaged_geometry_without_crcblocks_is_refused(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
) -> None:
    """No CrcBlocks and a damaged geometry field: there is nothing to
    rebuild the layout from, so "no RS03 header" (exit 2) and the image
    untouched -- never a repair under a wrong layout."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    data = bytearray(images[True])
    data[HEADER * SECTOR + 120] ^= 0x10            # sectorsPerLayer
    img.write_bytes(bytes(data))
    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 2, r.stdout + r.stderr
    assert img.read_bytes() == bytes(data)


# ---- #1121: header and CrcBlocks gone: the layout computed as dvdisaster
# does, from the ISO volume size (sector 16) and the medium size ----------

COMPUTED = "computed from its ISO volume size and medium size"


@pytest.fixture(scope="module")
def headless_image(
    ecc_tools: tuple[Path, Path], tmp_path_factory: pytest.TempPathFactory,
) -> tuple[bytes, bytes]:
    """(intact, headless): a legacy fixture image (no CrcBlocks) with an
    ISO volume descriptor at sector 16, and the same with its header
    sector zeroed -- nothing left in it records the layout."""
    fixture_bin, _ = ecc_tools
    img = tmp_path_factory.mktemp("ecc_pvd") / "legacy_pvd.img"
    r = subprocess.run([str(fixture_bin), str(img), "--legacy-pvd"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    intact = img.read_bytes()
    assert intact[16 * SECTOR:16 * SECTOR + 6] == b"\x01CD001"
    assert int.from_bytes(intact[16 * SECTOR + 80:16 * SECTOR + 84],
                          "little") == HEADER
    data = bytearray(intact)
    data[HEADER * SECTOR:(HEADER + 1) * SECTOR] = bytes(SECTOR)
    return intact, bytes(data)


def test_headless_image_repairs_through_computed_layout(
    ecc_tools: tuple[Path, Path], headless_image: tuple[bytes, bytes],
    tmp_path: Path,
) -> None:
    """Header zeroed, no CrcBlocks: before #1121, "no RS03 ECC header"
    (exit 2).  Now the layout is computed from the volume size and the
    image size, taken once the parity confirms it, and fix restores the
    image byte-identically."""
    _, ecc = ecc_tools
    intact, headless = headless_image
    img = tmp_path / "disc.img"
    img.write_bytes(headless)

    r = subprocess.run([str(ecc), "info", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert COMPUTED in r.stderr, r.stderr
    assert "sectors per layer : 3" in r.stdout, r.stdout
    assert f"data sectors      : {HEADER}" in r.stdout, r.stdout

    r = subprocess.run([str(ecc), "verify", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "-- 1 damaged sector(s): 1 data, 0 CRC, 0 parity" in r.stdout, (
        r.stdout)

    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert img.read_bytes() == intact, "repair was not byte-identical"

    r = subprocess.run([str(ecc), "info", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "damaged" not in r.stderr, r.stderr


@pytest.mark.parametrize(
    "change",
    ["grown", "cut", "volume-size"],
    ids=["wrong-medium-size", "cut-inside-crc-layer", "wrong-volume-size"],
)
def test_computed_layout_not_confirmed_is_refused(
    ecc_tools: tuple[Path, Path], headless_image: tuple[bytes, bytes],
    tmp_path: Path, change: str,
) -> None:
    """The computed layout is taken only when the parity confirms it.
    The headless image itself is repaired (the test above); the same
    image with a wrong medium size (510 sectors appended: 1275 / 255 is
    5, so spl 4, 5, 6 and the CD-R's 1409 are tried, all wrong), cut
    inside its CRC layer, or with a wrong volume size (252 gives ndata
    86: right spl, exact codewords, but CRC slots read from a parity
    sector) is refused -- exit 2, image untouched -- never repaired
    under a guessed layout."""
    _, ecc = ecc_tools
    _, headless = headless_image
    img = tmp_path / "disc.img"
    img.write_bytes(headless)
    r = subprocess.run([str(ecc), "info", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 0 and COMPUTED in r.stderr, r.stdout + r.stderr

    data = bytearray(headless)
    if change == "grown":
        data += bytes(510 * SECTOR)
    elif change == "cut":
        # Inside the CRC layer (252..254): the header (250) is still in
        # the image, so the layout is computed -- and not confirmed.
        del data[254 * SECTOR:]
    else:
        data[16 * SECTOR + 80:16 * SECTOR + 84] = (252).to_bytes(4, "little")
    img.write_bytes(bytes(data))

    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "no RS03 ECC header" in r.stderr, r.stderr
    assert "REPAIRED" not in r.stdout, r.stdout
    assert img.read_bytes() == bytes(data), "a refused image must be untouched"
    assert not Path(str(img) + ".part").exists()


# ---- #1067: a ddrescue read-error map (--map) -----------------------------

def _ddrescue_map(path: Path, bad_sectors: list[int], total: int) -> None:
    """Write a mapfile exactly as GNU ddrescue -b2048 does: hex byte
    positions, '-' for each unreadable sector, '+' between."""
    lines = [
        "# Mapfile. Created by GNU ddrescue version 1.30",
        "# Command line: ddrescue -b2048 /dev/sr0 disc.iso disc.map",
        "# Start time:   2026-12-09 07:42:24",
        "# Current time: 2026-12-09 07:42:31",
        "# Finished",
        "# current_pos  current_status  current_pass",
        f"0x{(total - 1) * SECTOR:08X}     +               1",
        "#      pos        size  status",
    ]
    pos = 0
    for s in sorted(set(bad_sectors)):
        if s * SECTOR > pos:
            lines.append(f"0x{pos:08X}  0x{s * SECTOR - pos:08X}  +")
        lines.append(f"0x{s * SECTOR:08X}  0x{SECTOR:08X}  -")
        pos = (s + 1) * SECTOR
    if pos < total * SECTOR:
        lines.append(f"0x{pos:08X}  0x{total * SECTOR - pos:08X}  +")
    path.write_text("\n".join(lines) + "\n")


# At position 1: 10 data sectors (layers 0..9; the CRC layer flags them)
# and 85 parity sectors (layers 85..169).  Read back as garbage, nothing
# flags those parity sectors, so the decoder meets them as errors at two
# roots each: 10 + 2*85 > 170 roots without the map; 95 erasures <= 170
# with it.  (Read back as zeros, they are flagged without a map since
# #1189: test_zero_filled_parity_repairs_without_a_map.)
MAP_VICTIMS = [layer * 3 + 1 for layer in range(10)] + [
    layer * 3 + 1 for layer in range(85, 170)
]


def _garble_sectors(img: Path, sectors: list[int]) -> None:
    data = bytearray(img.read_bytes())
    for s in sectors:
        data[s * SECTOR:(s + 1) * SECTOR] = b"\xa5" * SECTOR
    img.write_bytes(bytes(data))


def test_zero_filled_parity_repairs_without_a_map(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
) -> None:
    """#1189: dd writes zeros for a sector it cannot read.  A parity
    sector of zeros is an erasure now, as a ddrescue map would make it,
    so the documented dd path gets the whole parity: the damage that
    needed the map before is repaired without one."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    original = images[False]
    img.write_bytes(original)
    _zero_sectors(img, MAP_VICTIMS)
    r = subprocess.run([str(ecc), "verify", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "-- 95 damaged sector(s): 10 data, 0 CRC, 85 parity" in r.stdout, (
        r.stdout)
    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert img.read_bytes() == original, "repair was not byte-identical"


def test_map_repairs_past_crc_only_capacity(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
) -> None:
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    original = images[False]
    total = len(original) // SECTOR
    img.write_bytes(original)
    _zero_sectors(img, MAP_VICTIMS[:10])
    _garble_sectors(img, MAP_VICTIMS[10:])
    damaged = img.read_bytes()
    mapfile = tmp_path / "disc.map"
    _ddrescue_map(mapfile, MAP_VICTIMS, total)

    # Without the map: only the 10 data sectors are seen, and fix fails
    # (exit 1) leaving the image as it was.
    r = subprocess.run([str(ecc), "verify", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "-- 10 damaged" in r.stdout, r.stdout
    r = subprocess.run([str(ecc), "fix", str(img)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert img.read_bytes() == damaged

    # With it: all 95 are erasures, and fix repairs byte-identically.
    r = subprocess.run([str(ecc), "verify", str(img), "--map", str(mapfile)],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "-- 95 damaged" in r.stdout, r.stdout
    assert "95 unreadable sector(s)" in r.stderr, r.stderr
    out = tmp_path / "repaired.img"
    r = subprocess.run([str(ecc), "fix", str(img), "--map", str(mapfile),
                        "--out", str(out)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert out.read_bytes() == original, "repair was not byte-identical"
    assert img.read_bytes() == damaged, "--out leaves the image as it is"
    # The options in the other order, in place.
    r = subprocess.run([str(ecc), "fix", str(img), "--out", str(img),
                        "--map", str(mapfile)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert img.read_bytes() == original


@pytest.mark.parametrize("with_map", [False, True], ids=["zeros", "map"])
def test_fix_goes_on_after_a_crc_sector_is_repaired(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
    with_map: bool,
) -> None:
    """#1354: one run of fix repairs all that can be repaired.  The CRC
    sector at position 0 is lost, and at position 1, whose data it
    covers, one data sector and 169 of the 170 parity sectors.  While
    the CRC sector is lost every data sector of position 1 is suspect,
    past the parity; once it is repaired only one is, and position 1
    needs exactly its 170 roots.  fix stopped after the first step, and
    a second run was needed.  With a map the lost parity sectors hold
    garbage, which only the map tells: it counts in the second round
    too."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    original = images[False]
    img.write_bytes(original)
    parity = [255 + k * 3 + 1 for k in range(169)]
    _zero_sectors(img, [FIRST_CRC, 0 * 3 + 1])
    args = [str(ecc), "fix", str(img)]
    if with_map:
        _garble_sectors(img, parity)
        mapfile = tmp_path / "disc.map"
        _ddrescue_map(mapfile, [FIRST_CRC, 0 * 3 + 1, *parity],
                      len(original) // SECTOR)
        args += ["--map", str(mapfile)]
    else:
        _zero_sectors(img, parity)
    r = subprocess.run(args, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.startswith("REPAIRED: "), r.stdout
    assert "-- 171 sector(s) reconstructed" in r.stdout, r.stdout
    assert img.read_bytes() == original, "repair was not byte-identical"


@pytest.mark.parametrize(
    "text",
    [
        "this is not a mapfile\n",
        "0 + 1\n0x800 0x1000 +\n",                  # does not start at 0
        "0 + 1\n0 0x1000 +\n0x2000 0x800 -\n",      # a gap
        "0 + 1\n0 0x1000 bad\n",                    # unknown status
    ],
    ids=["garbage", "not-from-0", "gap", "status"],
)
def test_malformed_map_is_refused(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
    text: str,
) -> None:
    """A map that is not exactly a ddrescue mapfile is refused (exit 3,
    with the reason), never partly used, and the image is untouched."""
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    img.write_bytes(images[False])
    _zero_sectors(img, [5])
    damaged = img.read_bytes()
    mapfile = tmp_path / "disc.map"
    mapfile.write_text(text)
    for cmd in ("verify", "fix"):
        r = subprocess.run([str(ecc), cmd, str(img), "--map", str(mapfile)],
                           capture_output=True, text=True)
        assert r.returncode == 3, r.stdout + r.stderr
        assert "is not a ddrescue mapfile we can use" in r.stderr, r.stderr
    assert img.read_bytes() == damaged
    r = subprocess.run([str(ecc), "fix", str(img), "--map",
                        str(tmp_path / "missing.map")],
                       capture_output=True, text=True)
    assert r.returncode == 3 and "cannot open the map" in r.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["fix", "{img}", "--mpa", "x"],             # a typo is not ignored
        ["fix", "{img}", "--map"],                  # missing argument
        ["fix", "{img}", "--out", "a", "--out", "b"],
        ["verify", "{img}", "--out", "x"],          # verify writes nothing
        ["info", "{img}", "--map", "x"],
        ["augment", "{img}", "--map", "x"],
        ["fix", "{img}", "extra"],
    ],
)
def test_unexpected_arguments_are_refused(
    ecc_tools: tuple[Path, Path], images: dict[bool, bytes], tmp_path: Path,
    args: list[str],
) -> None:
    _, ecc = ecc_tools
    img = tmp_path / "disc.img"
    img.write_bytes(images[False])
    r = subprocess.run([str(ecc)] + [a.format(img=img) for a in args],
                       capture_output=True, text=True)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "usage: lcsas-ecc" in r.stderr and "--map MAPFILE" in r.stderr
    assert img.read_bytes() == images[False]
