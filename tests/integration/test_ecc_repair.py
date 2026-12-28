"""RS03 ECC repair: real dvdisaster augment → damage → repair → recover.

Issue #302. Every existing dvdisaster test is mocked, and the corrupt-disc
failover test stubs the ECC layer entirely (``_NoOpDVDisaster``). This is the
only test that exercises the **real** RS03 error-correction layer end to end:
it masters an ISO, augments it with real dvdisaster RS03 ECC, overwrites data
sectors to simulate bit-rot, repairs the image from the embedded ECC, and
asserts the ISO's file content is recovered byte-for-byte.

This is the layer that defends against disc bit-rot — and it sits *below* the
tier-1 binary's Poly1305/SHA-256 integrity gates (which reject corruption
rather than heal it; see #301). So this is the genuine bit-rot-recovery path,
and until now nothing exercised it against the real binary.

SLOW + opt-in. RS03 augmented-image mode pads a small image up to a full
optical medium (≈700 MB here), so each dvdisaster pass takes minutes. The test
is gated behind ``LCSAS_ECC_REPAIR=1`` so it never runs in the default suite::

    LCSAS_ECC_REPAIR=1 pytest tests/integration/test_ecc_repair.py -v -m integration

Validated manually 2026-05-29: augment(15%) → overwrite 20 data sectors →
repair → extract recovered all 20 files byte-identical.
"""

from __future__ import annotations

import hashlib
import os
import random
import shutil
import subprocess
from pathlib import Path

import pytest

from lcsas.config.media import MediaType
from lcsas.ecc.dvdisaster import (
    MIN_EFFECTIVE_REDUNDANCY_PCT,
    SubprocessDVDisasterRunner,
    rs03_pad_target_bytes,
    rs03_redundancy_pct,
    smallest_fitting_medium_bytes,
)
from lcsas.iso.xorriso import (
    XORRISO_DEFAULT_PADDING_BYTES,
    SubprocessXorrisoRunner,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_xorriso,
    pytest.mark.requires_dvdisaster,
    pytest.mark.skipif(
        not os.environ.get("LCSAS_ECC_REPAIR"),
        reason="set LCSAS_ECC_REPAIR=1 to run the slow RS03 ECC repair test "
        "(augments a real ISO; multi-minute dvdisaster passes)",
    ),
]

SECTOR = 2048
RNG_SEED = 20260529
NUM_FILES = 20
# Deprecated and ignored since BURN-07 (RS03 augmented mode cannot take a
# redundancy setting; it pads to the smallest fitting medium) — still passed
# through the production wrapper to pin the signature-stability contract.
REDUNDANCY_PCT = 15
# Damage well within ECC capacity: 20 sectors out of a multi-hundred-sector
# data region, far below the configured redundancy.
DAMAGE_SECTORS = 20
DAMAGE_START_SECTOR = 100


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _make_iso(src: Path, iso: Path, label: str = "ECCTEST") -> None:
    subprocess.run(
        ["xorriso", "-as", "mkisofs", "-r", "-J", "-iso-level", "3",
         "-V", label, "-o", str(iso), str(src)],
        check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )


def _extract(iso: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["xorriso", "-indev", str(iso), "-osirrox", "on",
         "-extract", "/", str(dest)],
        check=False, capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )


def _damage_sectors(iso: Path, n_sectors: int, start_sector: int) -> None:
    """Overwrite ``n_sectors`` 2 KiB sectors with 0xFF to simulate bit-rot.

    The sectors remain *readable* (this is a file image, not failing media),
    so the only corruption signal is dvdisaster's per-sector CRC layer — which
    is exactly what RS03 repair must detect and correct.
    """
    buf = bytearray(iso.read_bytes())
    for s in range(start_sector, start_sector + n_sectors):
        off = s * SECTOR
        if off + SECTOR <= len(buf):
            buf[off:off + SECTOR] = b"\xff" * SECTOR
    iso.write_bytes(buf)


def test_rs03_repairs_bitrot_byte_identical(tmp_path: Path) -> None:
    runner = SubprocessDVDisasterRunner()

    # 1. Source data + manifest of expected hashes.
    src = tmp_path / "src"
    src.mkdir()
    rng = random.Random(RNG_SEED)
    manifest: dict[str, str] = {}
    for i in range(NUM_FILES):
        data = rng.randbytes(rng.randint(100_000, 200_000))
        name = f"file_{i:03d}.bin"
        (src / name).write_bytes(data)
        manifest[name] = hashlib.sha256(data).hexdigest()

    # 2. Master an ISO and augment it with real RS03 ECC (production wrapper).
    iso = tmp_path / "vol.iso"
    _make_iso(src, iso)
    base_size = iso.stat().st_size
    runner.augment_iso(iso, redundancy_pct=REDUNDANCY_PCT)
    padded_size = iso.stat().st_size
    assert padded_size > base_size, "augment must grow the image with ECC"
    # BURN-07 / #732: smallest_fitting_medium_bytes mirrors dvdisaster's
    # CalcRS03Layout, so it predicts the augmented size to the byte
    # (735,836,160 = 255 × 1409 × 2048 for the CD rung).  The staging
    # pre-flight and the redundancy check both rely on it.
    assert padded_size == smallest_fitting_medium_bytes(base_size), (
        f"augmented size {padded_size:,} differs from the model "
        f"({smallest_fitting_medium_bytes(base_size):,})"
    )
    print(
        f"RS03 effective redundancy: {base_size:,} -> {padded_size:,} bytes "
        f"(~{(padded_size - base_size) / base_size * 100:.0f}%)"
    )

    # 3. A freshly augmented image verifies clean.
    assert runner.verify_iso(iso) is True, "augmented image should verify clean"

    # 4. Simulate bit-rot inside the data region; verify must detect it.
    _damage_sectors(iso, DAMAGE_SECTORS, DAMAGE_START_SECTOR)
    assert runner.verify_iso(iso) is False, "verify must detect the damage"

    # 5. Repair from the embedded RS03 ECC. repair_iso() confirms the outcome
    #    by re-verifying the image rather than trusting dvdisaster's `-f` exit
    #    code (which is nonzero even on a successful corrective repair), so it
    #    returns True iff the image is actually intact again. See #305.
    assert runner.repair_iso(iso) is True, "repair_iso must report success"

    # 6. Ground truth: every file extracts byte-for-byte identical.
    out = tmp_path / "extracted"
    _extract(iso, out)
    recovered = {p.name: _sha(p) for p in out.iterdir() if p.is_file()}
    for name, expected in manifest.items():
        assert name in recovered, f"missing after repair: {name}"
        assert recovered[name] == expected, (
            f"{name}: content not recovered byte-identical after RS03 repair"
        )


def _padded_fixture(tmp_path: Path, seed: int) -> tuple[Path, dict[str, str]]:
    """Random files plus a sparse filler: an ISO of ~344,000 sectors."""
    src = tmp_path / "src"
    src.mkdir()
    rng = random.Random(seed)
    manifest: dict[str, str] = {}
    for i in range(NUM_FILES):
        data = rng.randbytes(rng.randint(100_000, 200_000))
        name = f"file_{i:03d}.bin"
        (src / name).write_bytes(data)
        manifest[name] = hashlib.sha256(data).hexdigest()
    with open(src / "zz_filler.bin", "wb") as f:
        f.truncate(344_000 * SECTOR - 4_000_000)
    return src, manifest


def _master_padded(src: Path, iso: Path, target: int) -> None:
    """Master ``src`` again with padding inside the ISO volume, as stage
    does (#732), and check the volume size in the PVD grew with it."""
    xorriso = SubprocessXorrisoRunner()
    base = iso.stat().st_size
    xorriso.create_iso(
        src, iso, "ECCPAD",
        padding_bytes=target - base + XORRISO_DEFAULT_PADDING_BYTES,
    )
    assert iso.stat().st_size == target
    with open(iso, "rb") as f:
        f.seek(16 * SECTOR + 80)
        assert int.from_bytes(f.read(4), "little") * SECTOR == target


def test_padded_image_verifies_and_repairs(tmp_path: Path) -> None:
    """#732: an ISO padded inside its volume still verifies and repairs.

    dvdisaster looks for its ECC header right after the ISO volume size
    in the PVD, so the padding must be inside the volume.  Pads to the
    last size that stays on the CD rung (346,612 sectors, 8 roots), so
    the image stays CD-sized and the test stays as cheap as the others.
    """
    runner = SubprocessDVDisasterRunner()
    src, manifest = _padded_fixture(tmp_path, RNG_SEED + 3)
    iso = tmp_path / "vol.iso"
    SubprocessXorrisoRunner().create_iso(src, iso, "ECCPAD")
    cd_edge = (246 * 1409 - 2) * SECTOR
    _master_padded(src, iso, cd_edge)

    runner.augment_iso(iso)
    assert iso.stat().st_size == smallest_fitting_medium_bytes(cd_edge)
    assert iso.stat().st_size == 735_836_160        # still the CD rung
    assert runner.verify_iso(iso) is True

    _damage_sectors(iso, DAMAGE_SECTORS, DAMAGE_START_SECTOR)
    assert runner.verify_iso(iso) is False, "verify must detect the damage"
    assert runner.repair_iso(iso) is True, "repair_iso must report success"

    out = tmp_path / "extracted"
    out.mkdir()
    cmd = ["xorriso", "-indev", str(iso), "-osirrox", "on"]
    for name in manifest:                # not the 700 MB filler
        cmd += ["-extract", f"/{name}", str(out / name)]
    subprocess.run(cmd, check=True, capture_output=True, text=True,
                   stdin=subprocess.DEVNULL)
    for name, expected in manifest.items():
        assert _sha(out / name) == expected, (
            f"{name}: not recovered byte-identical after RS03 repair of a "
            f"padded image"
        )


def test_thin_image_padded_moves_up_a_rung(tmp_path: Path) -> None:
    """#732: a thin part-filled ISO, padded the way stage pads it, lands
    on the next rung.

    Small-scale stand-in for the BD25 case (a 4.5 GB ISO just under the
    DVD rung): a ~704 MB ISO sits just under the CD rung with ~4.7%
    parity; padded, dvdisaster puts it on the DVD rung.  Checks the
    size and that the ECC header sits right after the ISO volume, where
    dvdisaster looks for it.  A full dvdisaster -t of a 4.7 GB image
    takes well over 10 minutes, so it is not run here; in the #732
    experiment, -t on such an image recognised the RS03 header and found
    every data sector good.  Needs ~5.5 GB of temp space.
    """
    runner = SubprocessDVDisasterRunner()
    src, _manifest = _padded_fixture(tmp_path, RNG_SEED + 5)
    iso = tmp_path / "vol.iso"
    SubprocessXorrisoRunner().create_iso(src, iso, "ECCPAD")
    base_size = iso.stat().st_size
    assert rs03_redundancy_pct(base_size) < MIN_EFFECTIVE_REDUNDANCY_PCT, (
        f"fixture ISO of {base_size:,} bytes is not in the thin band"
    )
    target = rs03_pad_target_bytes(base_size, MediaType.BD25.capacity_bytes)
    assert target is not None and target > base_size
    _master_padded(src, iso, target)

    runner.augment_iso(iso)
    assert iso.stat().st_size == smallest_fitting_medium_bytes(target)
    assert iso.stat().st_size == 4_700_160_000      # the DVD rung
    with open(iso, "rb") as f:
        f.seek(target)                   # right after the ISO volume
        hdr = f.read(SECTOR)
    assert hdr[0:12] == b"*dvdisaster*" and hdr[12:16] == b"RS03"
    assert int.from_bytes(hdr[68:76], "little") * SECTOR == target
    assert int.from_bytes(hdr[120:128], "little") == 2_295_104 // 255
    assert rs03_redundancy_pct(target) >= MIN_EFFECTIVE_REDUNDANCY_PCT


def test_rs03_fails_loud_when_damage_exceeds_capacity(tmp_path: Path) -> None:
    """Damage ABOVE the ECC correction capacity must fail loud — #302.

    The companion test proves recoverable damage round-trips byte-identical.
    This proves the other half of the contract: when damage exceeds what RS03
    can correct, repair_iso() must report **failure** (return False), so the
    recovery path (restore/executor.py:82) aborts / falls back to another disc
    copy rather than silently proceeding with un-repaired, corrupt data.

    It also real-binary-validates the unrecoverable->False branch of the #305
    fix (repair_iso confirms via re-verify): the unit tests mock that branch;
    here a real dvdisaster `-f` runs against a genuinely unrecoverable image.
    """
    runner = SubprocessDVDisasterRunner()

    src = tmp_path / "src"
    src.mkdir()
    rng = random.Random(RNG_SEED + 1)
    for i in range(NUM_FILES):
        (src / f"file_{i:03d}.bin").write_bytes(
            rng.randbytes(rng.randint(100_000, 200_000))
        )

    iso = tmp_path / "vol.iso"
    _make_iso(src, iso)
    runner.augment_iso(iso, redundancy_pct=REDUNDANCY_PCT)

    # Obliterate the LAST 80% of the medium's sectors — far beyond any RS03
    # redundancy. (RS03 pads a small image up to a full medium, so the
    # configured % yields a high absolute redundancy; we damage a large
    # fraction to exceed it unambiguously rather than tune to the exact
    # correction threshold.)
    #
    # Damage the TAIL, preserving the first 20% (the ISO header + the leading
    # RS03 ECC headers), so dvdisaster still RECOGNIZES the image as
    # ECC-augmented and attempts — then fails — correction. Wiping from
    # sector 0 instead destroys the ECC signature, after which dvdisaster
    # reports "no ECC / clean" and the damage goes UNDETECTED (verify would
    # wrongly pass). Validated empirically: tail-80% → verify False, repair
    # False; sector-0-80% → verify True (signature gone).
    total_sectors = iso.stat().st_size // SECTOR
    keep = int(total_sectors * 0.2)
    _damage_sectors(iso, n_sectors=total_sectors - keep, start_sector=keep)

    # Detection still works...
    assert runner.verify_iso(iso) is False, "verify must detect the damage"

    # ...but repair must REPORT FAILURE rather than silently claim success.
    # This is the anti-silent-restore contract: a False here is what makes the
    # executor log "ECC repair failed" and stop trusting this disc.
    assert runner.repair_iso(iso) is False, (
        "repair_iso must report failure when damage exceeds ECC capacity "
        "(no silent partial restore)"
    )


def _resolve_lcsas_ecc() -> str | None:
    """Locate a runnable lcsas-ecc: PATH first, then the committed host bin."""
    import platform
    on_path = shutil.which("lcsas-ecc")
    if on_path:
        return on_path
    mach = platform.machine().lower()
    short = {
        "x86_64": "x86_64", "amd64": "x86_64",
        "aarch64": "aarch64", "arm64": "aarch64",
    }.get(mach)
    if short:
        cand = (
            Path(__file__).resolve().parents[2]
            / "recovery" / "bin" / short / "lcsas-ecc"
        )
        if cand.is_file():
            return str(cand)
    return None


def test_lcsas_ecc_repairs_dvdisaster_augmented_image(tmp_path: Path) -> None:
    """Cross-conformance: the in-house lcsas-ecc decoder repairs an image
    that the REAL dvdisaster augmented (FMT-01).

    This is the proof that lcsas-ecc reads dvdisaster-written RS03 parity
    byte-exactly -- the differential check between the two implementations.
    Opt-in via LCSAS_ECC_REPAIR=1 (shares the slow-augment gate above) and
    additionally requires a runnable lcsas-ecc binary.

    FMT-01 / #321: this was the conformance gate. lcsas-ecc now reads
    dvdisaster's RS03 parity exactly -- the un-inverted CRC, the chain-back
    CRC-layer ordering, and the RS(255) decoder parameterised to
    dvdisaster's FCR=112 / PRIM_ELEM=11 / 254-L position convention -- so a
    freshly dvdisaster-augmented image verifies clean, and damage within
    capacity is repaired byte-identically. This is a hard gate (no longer
    xfail).
    """
    from lcsas.ecc.dvdisaster import LcsasEccRunner

    ecc_bin = _resolve_lcsas_ecc()
    if ecc_bin is None:
        pytest.skip("no runnable lcsas-ecc (build: make -C recovery ecc-arches)")

    dvd = SubprocessDVDisasterRunner()
    ecc = LcsasEccRunner(ecc_binary=ecc_bin)

    # Source data + expected hashes.
    src = tmp_path / "src"
    src.mkdir()
    rng = random.Random(RNG_SEED + 7)
    manifest: dict[str, str] = {}
    for i in range(NUM_FILES):
        data = rng.randbytes(rng.randint(100_000, 200_000))
        name = f"file_{i:03d}.bin"
        (src / name).write_bytes(data)
        manifest[name] = hashlib.sha256(data).hexdigest()

    # Augment with the REAL dvdisaster, then verify with the IN-HOUSE tool.
    iso = tmp_path / "vol.iso"
    _make_iso(src, iso)
    dvd.augment_iso(iso, redundancy_pct=REDUNDANCY_PCT)
    assert ecc.verify_iso(iso) is True, (
        "lcsas-ecc must verify a freshly dvdisaster-augmented image clean"
    )

    # Damage, detect with lcsas-ecc, repair with lcsas-ecc.
    _damage_sectors(iso, DAMAGE_SECTORS, DAMAGE_START_SECTOR)
    assert ecc.verify_iso(iso) is False, "lcsas-ecc must detect the damage"
    assert ecc.repair_iso(iso) is True, "lcsas-ecc must repair the dvd image"

    # Ground truth: byte-identical extraction after the in-house repair.
    out = tmp_path / "extracted"
    _extract(iso, out)
    recovered = {p.name: _sha(p) for p in out.iterdir() if p.is_file()}
    for name, expected in manifest.items():
        assert recovered.get(name) == expected, (
            f"{name}: not recovered byte-identical after lcsas-ecc repair "
            f"of a dvdisaster-augmented image"
        )


def test_dvdisaster_on_an_image_with_no_ecc_data(tmp_path: Path) -> None:
    """#1216: ``dvdisaster -t`` exits 0 for such an image; the runner
    must not call that a pass."""
    from lcsas.exceptions import EccImageError

    src = tmp_path / "src"
    src.mkdir()
    (src / "file.bin").write_bytes(random.Random(RNG_SEED).randbytes(100_000))
    iso = tmp_path / "vol.iso"
    _make_iso(src, iso)
    with pytest.raises(EccImageError):
        SubprocessDVDisasterRunner().verify_iso(iso)


def test_dvdisaster_repairs_lcsas_ecc_augmented_image(tmp_path: Path) -> None:
    """Reverse cross-conformance (FMT-01 phase 2): the REAL dvdisaster
    recognises, verifies, and repairs an image that the in-house
    ``lcsas-ecc augment`` encoded -- byte-identically.

    The forward test proves lcsas-ecc reads dvdisaster's parity; this proves
    dvdisaster reads OURS, i.e. ``lcsas-ecc augment`` writes a genuinely
    dvdisaster-compatible full-medium RS03 image (right layout, header, CRC
    layer and parity). That is what lets the burn pipeline drop dvdisaster
    from the encode side while the produced discs stay repairable by the
    real tool too.

    Opt-in via LCSAS_ECC_REPAIR=1 (augment pads to a full ~700 MB medium)
    and requires a runnable lcsas-ecc binary.
    """
    from lcsas.ecc.dvdisaster import LcsasEccRunner

    ecc_bin = _resolve_lcsas_ecc()
    if ecc_bin is None:
        pytest.skip("no runnable lcsas-ecc (build: make -C recovery ecc-arches)")

    dvd = SubprocessDVDisasterRunner()
    ecc = LcsasEccRunner(ecc_binary=ecc_bin)

    src = tmp_path / "src"
    src.mkdir()
    rng = random.Random(RNG_SEED + 11)
    manifest: dict[str, str] = {}
    for i in range(NUM_FILES):
        data = rng.randbytes(rng.randint(100_000, 200_000))
        name = f"file_{i:03d}.bin"
        (src / name).write_bytes(data)
        manifest[name] = hashlib.sha256(data).hexdigest()

    # Augment with the IN-HOUSE tool, then verify with the REAL dvdisaster.
    iso = tmp_path / "vol.iso"
    _make_iso(src, iso)
    ecc.augment_iso(iso, redundancy_pct=REDUNDANCY_PCT)
    assert dvd.verify_iso(iso) is True, (
        "real dvdisaster must recognise + verify the lcsas-ecc-augmented "
        "image clean (not 'medium.ecc: not present')"
    )

    # Damage, then let the REAL dvdisaster detect + repair using OUR parity.
    _damage_sectors(iso, DAMAGE_SECTORS, DAMAGE_START_SECTOR)
    assert dvd.verify_iso(iso) is False, "dvdisaster must detect the damage"
    assert dvd.repair_iso(iso) is True, (
        "real dvdisaster must repair the lcsas-ecc-augmented image"
    )

    # Ground truth: byte-identical extraction after dvdisaster's repair.
    out = tmp_path / "extracted"
    _extract(iso, out)
    recovered = {p.name: _sha(p) for p in out.iterdir() if p.is_file()}
    for name, expected in manifest.items():
        assert recovered.get(name) == expected, (
            f"{name}: not recovered byte-identical after dvdisaster repaired "
            f"a lcsas-ecc-augmented image"
        )


def test_lcsas_ecc_repairs_crc_layer_damage(tmp_path: Path) -> None:
    """#1066 against real dvdisaster parity: a zeroed CRC sector plus one
    data sector it covered is two damaged sectors, and lcsas-ecc repairs
    both byte-identically.

    dvdisaster lays a CrcBlock (cookie, geometry, self-CRC) over the end
    of every CRC sector; lcsas-ecc reads it to tell a damaged CRC sector
    from damaged data.  Before #1066 the zeroed CRC sector made verify
    blame all 84 data sectors it covered and fix refuse to write.  This
    is the proof that lcsas-ecc's CrcBlock reading matches the bytes
    dvdisaster writes.
    """
    from lcsas.ecc.dvdisaster import LcsasEccRunner

    ecc_bin = _resolve_lcsas_ecc()
    if ecc_bin is None:
        pytest.skip("no runnable lcsas-ecc (build: make -C recovery ecc-arches)")

    dvd = SubprocessDVDisasterRunner()
    ecc = LcsasEccRunner(ecc_binary=ecc_bin)

    src = tmp_path / "src"
    src.mkdir()
    rng = random.Random(RNG_SEED + 13)
    manifest: dict[str, str] = {}
    for i in range(NUM_FILES):
        data = rng.randbytes(rng.randint(100_000, 200_000))
        name = f"file_{i:03d}.bin"
        (src / name).write_bytes(data)
        manifest[name] = hashlib.sha256(data).hexdigest()

    iso = tmp_path / "vol.iso"
    _make_iso(src, iso)
    dvd.augment_iso(iso, redundancy_pct=REDUNDANCY_PCT)

    with open(iso, "rb") as f:
        f.seek(16 * SECTOR + 80)
        hdr_pos = int.from_bytes(f.read(4), "little")
        f.seek(hdr_pos * SECTOR)
        hdr = f.read(SECTOR)
    assert hdr[0:16] == b"*dvdisaster*RS03"
    ndata = int.from_bytes(hdr[76:80], "little")
    spl = int.from_bytes(hdr[120:128], "little")
    first_crc = (ndata - 1) * spl
    # CRC sector at position 99 holds the CRCs of position 100; layer 0
    # position 100 is image sector 100, inside the files' data.
    pos = DAMAGE_START_SECTOR
    buf = bytearray(iso.read_bytes())
    for s in (first_crc + pos - 1, pos):
        buf[s * SECTOR:(s + 1) * SECTOR] = bytes(SECTOR)
    iso.write_bytes(bytes(buf))
    del buf

    r = subprocess.run([ecc_bin, "verify", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "-- 2 damaged sector(s): 1 data, 1 CRC, 0 parity" in r.stdout, (
        r.stdout)
    assert ecc.repair_iso(iso) is True, "lcsas-ecc must repair it"
    assert ecc.verify_iso(iso) is True
    assert dvd.verify_iso(iso) is True, "dvdisaster must agree it is intact"

    out = tmp_path / "extracted"
    _extract(iso, out)
    recovered = {p.name: _sha(p) for p in out.iterdir() if p.is_file()}
    for name, expected in manifest.items():
        assert recovered.get(name) == expected, (
            f"{name}: not recovered byte-identical after lcsas-ecc repaired "
            f"CRC-layer damage"
        )


def _augmented_fixture(tmp_path: Path, seed: int) -> tuple[Path, bytes]:
    """A dvdisaster-augmented ISO of NUM_FILES random files, and its bytes."""
    src = tmp_path / "src"
    src.mkdir()
    rng = random.Random(seed)
    for i in range(NUM_FILES):
        (src / f"file_{i:03d}.bin").write_bytes(
            rng.randbytes(rng.randint(100_000, 200_000))
        )
    iso = tmp_path / "vol.iso"
    _make_iso(src, iso)
    SubprocessDVDisasterRunner().augment_iso(iso, redundancy_pct=REDUNDANCY_PCT)
    return iso, iso.read_bytes()


def _header_sector(iso_bytes: bytes) -> int:
    """The RS03 header's sector: right after the ISO volume (PVD size)."""
    return int.from_bytes(iso_bytes[16 * SECTOR + 80:16 * SECTOR + 84], "little")


@pytest.mark.parametrize("damage", ["sectors-field", "zeroed"])
def test_lcsas_ecc_rebuilds_damaged_dvdisaster_header(
    tmp_path: Path, damage: str,
) -> None:
    """#1070: lcsas-ecc checks the RS03 header's self-CRC.  A damaged
    header of a REAL dvdisaster image is not trusted; the layout is
    rebuilt from the CrcBlocks dvdisaster wrote, the header sector is
    counted as damage, and fix restores the image byte-identically --
    which real dvdisaster then accepts as intact.  This proves lcsas-ecc
    reads dvdisaster's CrcBlocks as dvdisaster writes them."""
    ecc_bin = _resolve_lcsas_ecc()
    if ecc_bin is None:
        pytest.skip("no runnable lcsas-ecc (build: make -C recovery ecc-arches)")

    iso, original = _augmented_fixture(tmp_path, RNG_SEED + 17)
    hdr = _header_sector(original)
    assert original[hdr * SECTOR:hdr * SECTOR + 16] == b"*dvdisaster*RS03"
    buf = bytearray(original)
    if damage == "zeroed":
        buf[hdr * SECTOR:(hdr + 1) * SECTOR] = bytes(SECTOR)
    else:
        buf[hdr * SECTOR + 68] ^= 0x01       # the sectors field
    iso.write_bytes(bytes(buf))
    del buf

    r = subprocess.run([ecc_bin, "verify", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "recorded in its CRC blocks" in r.stderr, r.stderr
    assert "-- 1 damaged sector(s): 1 data, 0 CRC, 0 parity" in r.stdout, (
        r.stdout)

    r = subprocess.run([ecc_bin, "fix", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert iso.read_bytes() == original, "repair was not byte-identical"
    assert SubprocessDVDisasterRunner().verify_iso(iso) is True, (
        "dvdisaster must agree the repaired image is intact"
    )


def _write_mapfile(path: Path, bad: list[int], total_sectors: int) -> None:
    """A ddrescue mapfile marking `bad` sectors unreadable.  Written by
    the real ``ddrescuelog`` when it is installed (CI installs gddrescue),
    else by hand in the same format."""
    tool = shutil.which("ddrescuelog")
    if tool:
        subprocess.run(
            [tool, "-b2048", f"-s{total_sectors * SECTOR}",
             "--create-mapfile=-+", str(path)],
            input="".join(f"{s}\n" for s in sorted(bad)),
            check=True, capture_output=True, text=True,
        )
        return
    lines = ["# Mapfile. Created by GNU ddrescuelog version 1.30",
             "0x00000000     ?               1"]
    pos = 0
    for s in sorted(set(bad)):
        if s * SECTOR > pos:
            lines.append(f"0x{pos:08X}  0x{s * SECTOR - pos:08X}  +")
        lines.append(f"0x{s * SECTOR:08X}  0x{SECTOR:08X}  -")
        pos = (s + 1) * SECTOR
    if pos < total_sectors * SECTOR:
        lines.append(f"0x{pos:08X}  0x{total_sectors * SECTOR - pos:08X}  +")
    path.write_text("\n".join(lines) + "\n")


def test_lcsas_ecc_map_repairs_past_crc_only_capacity(tmp_path: Path) -> None:
    """#1067: a ddrescue read-error map makes unreadable sectors erasures.

    On a REAL dvdisaster image, one codeword position loses 10 data
    sectors (the CRC layer flags them) and enough parity sectors, read
    back as garbage (which nothing flags: the decoder meets them as
    unknown errors at two roots each), to exceed the parity without the
    map.  `lcsas-ecc fix` fails without it; with `--map` every loss is an
    erasure at one root each, and the image is restored byte-identically
    -- which dvdisaster then accepts as intact.  (Parity read back as
    zeros needs no map since #1189: the next test.)"""
    ecc_bin = _resolve_lcsas_ecc()
    if ecc_bin is None:
        pytest.skip("no runnable lcsas-ecc (build: make -C recovery ecc-arches)")

    iso, original = _augmented_fixture(tmp_path, RNG_SEED + 19)
    hdr = _header_sector(original) * SECTOR
    ndata = int.from_bytes(original[hdr + 76:hdr + 80], "little")
    nroots = int.from_bytes(original[hdr + 80:hdr + 84], "little")
    spl = int.from_bytes(original[hdr + 120:hdr + 128], "little")
    total = len(original) // SECTOR
    assert ndata + nroots == 255 and 255 * spl == total
    n_data = 10
    n_parity = (nroots - n_data) // 2 + 1          # n_data + 2*n_parity > nroots
    assert n_data + n_parity <= nroots
    pos = DAMAGE_START_SECTOR                     # inside the files' data
    victims = [layer * spl + pos for layer in range(n_data)] + [
        layer * spl + pos for layer in range(ndata, ndata + n_parity)
    ]
    buf = bytearray(original)
    for s in victims[:n_data]:
        buf[s * SECTOR:(s + 1) * SECTOR] = bytes(SECTOR)
    for s in victims[n_data:]:
        buf[s * SECTOR:(s + 1) * SECTOR] = b"\xa5" * SECTOR
    iso.write_bytes(bytes(buf))
    damaged = bytes(buf)
    del buf
    mapfile = tmp_path / "disc.map"
    _write_mapfile(mapfile, victims, total)

    r = subprocess.run([ecc_bin, "fix", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert iso.read_bytes() == damaged, "a failed fix must not touch the image"

    r = subprocess.run([ecc_bin, "fix", str(iso), "--map", str(mapfile)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"{len(victims)} unreadable sector(s)" in r.stderr, r.stderr
    assert iso.read_bytes() == original, "repair was not byte-identical"
    assert SubprocessDVDisasterRunner().verify_iso(iso) is True


def _nonzero(original: bytes, sectors: list[int]) -> int:
    """How many of `sectors` hold something other than zeros in the good
    image: zeroing one that is zeros already (the ISO's own padding) is
    no damage, and verify rightly does not count it."""
    zero = bytes(SECTOR)
    return sum(original[s * SECTOR:(s + 1) * SECTOR] != zero for s in sectors)


def _geometry(original: bytes) -> tuple[int, int, int]:
    """(ndata, nroots, sectors per layer) from the image's RS03 header."""
    hdr = _header_sector(original) * SECTOR
    ndata = int.from_bytes(original[hdr + 76:hdr + 80], "little")
    nroots = int.from_bytes(original[hdr + 80:hdr + 84], "little")
    spl = int.from_bytes(original[hdr + 120:hdr + 128], "little")
    assert ndata + nroots == 255 and 255 * spl == len(original) // SECTOR
    return ndata, nroots, spl


def test_lcsas_ecc_zero_filled_parity_needs_no_map(tmp_path: Path) -> None:
    """#1189 on a REAL dvdisaster image: dd writes zeros for a sector it
    cannot read.  The same loss as the map test above, but read back as
    zeros (what `dd conv=noerror,sync` leaves), is repaired WITHOUT a
    map: an all-zero parity sector is an erasure, as the map would make
    it.  Before #1189 the zeros met the decoder as unknown errors and
    fix failed."""
    ecc_bin = _resolve_lcsas_ecc()
    if ecc_bin is None:
        pytest.skip("no runnable lcsas-ecc (build: make -C recovery ecc-arches)")

    iso, original = _augmented_fixture(tmp_path, RNG_SEED + 29)
    ndata, nroots, spl = _geometry(original)
    n_data = 10
    n_parity = (nroots - n_data) // 2 + 1          # n_data + 2*n_parity > nroots
    pos = DAMAGE_START_SECTOR
    victims = [layer * spl + pos for layer in range(n_data)] + [
        layer * spl + pos for layer in range(ndata, ndata + n_parity)
    ]
    buf = bytearray(original)
    for s in victims:
        buf[s * SECTOR:(s + 1) * SECTOR] = bytes(SECTOR)
    iso.write_bytes(bytes(buf))
    del buf

    n_bad = _nonzero(original, victims[:n_data])
    r = subprocess.run([ecc_bin, "verify", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert (f"-- {n_bad + n_parity} damaged sector(s): {n_bad} data, 0 CRC, "
            f"{n_parity} parity") in r.stdout, r.stdout
    r = subprocess.run([ecc_bin, "fix", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert iso.read_bytes() == original, "repair was not byte-identical"
    assert SubprocessDVDisasterRunner().verify_iso(iso) is True


def test_lcsas_ecc_partial_repair_keeps_every_proven_sector(
    tmp_path: Path,
) -> None:
    """#1188 on a REAL dvdisaster image: one codeword position past its
    parity no longer costs the repair of the others.

    Position 100 loses every data sector, its CRC sector and 90 parity
    sectors (175 > 170 roots); position 200 loses one data sector of the
    files.  `lcsas-ecc fix` (through the owner-side runner) repairs
    position 200 in place, leaves position 100 exactly as it was, and
    reports failure (exit 1 -> False), so the caller still knows damage
    remains.  The old fix refused to write anything."""
    from lcsas.ecc.dvdisaster import LcsasEccRunner

    ecc_bin = _resolve_lcsas_ecc()
    if ecc_bin is None:
        pytest.skip("no runnable lcsas-ecc (build: make -C recovery ecc-arches)")

    iso, original = _augmented_fixture(tmp_path, RNG_SEED + 31)
    ndata, nroots, spl = _geometry(original)
    lost, kept = DAMAGE_START_SECTOR, 2 * DAMAGE_START_SECTOR
    data_lost = [layer * spl + lost for layer in range(ndata - 1)]
    victims = data_lost + [
        layer * spl + lost for layer in range(ndata - 1, ndata + 90)
    ]                                    # the CRC sector, 90 parity sectors
    left = _nonzero(original, data_lost) + 1 + 90
    assert left > nroots, "the damage at `lost` must exceed the parity"
    assert _nonzero(original, [kept]) == 1      # layer 0: the files' data
    victims.append(kept)
    buf = bytearray(original)
    for s in victims:
        buf[s * SECTOR:(s + 1) * SECTOR] = bytes(SECTOR)
    iso.write_bytes(bytes(buf))
    damaged = bytes(buf)
    del buf

    r = subprocess.run([ecc_bin, "fix", str(iso), "--out",
                        str(tmp_path / "copy.iso")],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert f"-- 1 sector(s) reconstructed, {left} still damaged" in r.stdout, (
        r.stdout)
    (tmp_path / "copy.iso").unlink()

    assert LcsasEccRunner(ecc_binary=ecc_bin).repair_iso(iso) is False, (
        "a part repair must still report that damage remains"
    )
    repaired = iso.read_bytes()
    assert len(repaired) == len(original)
    for s in range(len(original) // SECTOR):
        want = damaged if s % spl == lost else original
        assert repaired[s * SECTOR:(s + 1) * SECTOR] == \
            want[s * SECTOR:(s + 1) * SECTOR], f"sector {s}"


def _file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _write_at(path: Path, offset: int, data: bytes) -> None:
    with path.open("r+b") as f:
        f.seek(offset)
        f.write(data)


def test_lcsas_ecc_computes_layout_without_header_or_crcblocks(
    tmp_path: Path,
) -> None:
    """#1121: with the RS03 header zeroed and no CrcBlocks, lcsas-ecc
    computes the layout as dvdisaster does -- ndata from the ISO volume
    size in the PVD, the layer size from the medium size -- and takes it
    only once the parity confirms it.

    dvdisaster always writes CrcBlocks, and a CrcBlock is part of its
    CRC sector, so zeroing it in place would leave every codeword with
    an error (which the parity rightly refuses to confirm).  So the
    image is first made one with no CrcBlocks: the REAL dvdisaster
    image, its CrcBlocks stripped, and its parity re-solved by
    ``lcsas-ecc fix --map`` with every parity sector unreadable.  Its
    data, header, padding, CRC slots and layout are dvdisaster's.  Then
    the header sector is zeroed: before #1121 lcsas-ecc said "no RS03
    ECC header" (exit 2); now fix restores it byte-identically.  The
    same image with a wrong medium size, or cut short of its CRC layer,
    is refused (exit 2, untouched), never repaired under a guess.

    The ISO is padded (inside its volume, as stage pads) to the last
    size on the CD rung, so the image has 8 roots: re-solving 8 parity
    layers takes seconds where 170 would take many minutes."""
    ecc_bin = _resolve_lcsas_ecc()
    if ecc_bin is None:
        pytest.skip("no runnable lcsas-ecc (build: make -C recovery ecc-arches)")

    src, _ = _padded_fixture(tmp_path, RNG_SEED + 23)
    iso = tmp_path / "vol.iso"
    SubprocessXorrisoRunner().create_iso(src, iso, "ECCHDR")
    _master_padded(src, iso, (246 * 1409 - 2) * SECTOR)
    SubprocessDVDisasterRunner().augment_iso(iso)
    with iso.open("rb") as f:
        f.seek(16 * SECTOR + 80)
        hdr = int.from_bytes(f.read(4), "little")
        base = hdr * SECTOR
        f.seek(base)
        header = f.read(SECTOR)
    assert header[:16] == b"*dvdisaster*RS03"
    ndata = int.from_bytes(header[76:80], "little")
    spl = int.from_bytes(header[120:128], "little")
    total = iso.stat().st_size // SECTOR
    first_crc = (ndata - 1) * spl
    first_ecc = first_crc + spl
    assert (ndata, spl) == (247, 1409) and 255 * spl == total

    # No CrcBlocks: as older lcsas-ecc augment wrote the CRC layer, the
    # slots and then zeros (from slot ndata - 1 on, which takes the block
    # at byte 1024 with it); then re-solve the parity with every parity
    # sector an erasure.
    slots_end = 4 * (ndata - 1)
    with iso.open("r+b") as f:
        for s in range(first_crc, first_ecc):
            f.seek(s * SECTOR + slots_end)
            f.write(bytes(SECTOR - slots_end))
    mapfile = tmp_path / "parity.map"
    mapfile.write_text(
        "# Mapfile. Created by GNU ddrescue version 1.30\n"
        f"0x{(total - 1) * SECTOR:08X}     +               1\n"
        f"0x00000000  0x{first_ecc * SECTOR:08X}  +\n"
        f"0x{first_ecc * SECTOR:08X}  0x{(total - first_ecc) * SECTOR:08X}  -\n"
    )
    r = subprocess.run([ecc_bin, "fix", str(iso), "--map", str(mapfile)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run([ecc_bin, "verify", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    intact = _file_sha(iso)

    # The header zeroed: nothing in the image records the layout now.
    _write_at(iso, base, bytes(SECTOR))
    headless = _file_sha(iso)
    r = subprocess.run([ecc_bin, "verify", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "computed from its ISO volume size and medium size" in r.stderr, (
        r.stderr
    )
    assert "-- 1 damaged sector(s): 1 data, 0 CRC, 0 parity" in r.stdout, (
        r.stdout)

    # A wrong medium size: 510 sectors appended put the image size two
    # layers past its own (spl+2 and either side), and past the CD-R
    # rung.  Refused, untouched.
    with iso.open("ab") as f:
        f.write(bytes(510 * SECTOR))
    grown = _file_sha(iso)
    r = subprocess.run([ecc_bin, "fix", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "no RS03 ECC header" in r.stderr, r.stderr
    assert _file_sha(iso) == grown, "a refused image must be untouched"
    assert not Path(str(iso) + ".part").exists()
    os.truncate(iso, total * SECTOR)
    assert _file_sha(iso) == headless

    # The right size: repaired through the computed layout.
    r = subprocess.run([ecc_bin, "fix", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _file_sha(iso) == intact, "repair was not byte-identical"
    r = subprocess.run([ecc_bin, "info", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "damaged" not in r.stderr, r.stderr

    # Cut short of the CRC layer: the computed layout (the CD-R rung's,
    # and the right one) has no CRC layer or parity to confirm it.
    _write_at(iso, base, bytes(SECTOR))
    os.truncate(iso, first_crc * SECTOR)
    cut = _file_sha(iso)
    r = subprocess.run([ecc_bin, "fix", str(iso)],
                       capture_output=True, text=True)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "no RS03 ECC header" in r.stderr, r.stderr
    assert _file_sha(iso) == cut, "a refused image must be untouched"
    assert not Path(str(iso) + ".part").exists()
