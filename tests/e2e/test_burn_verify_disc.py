"""CDEmu e2e for device read-back verification [BURN-04][FMA-03].

Proves the load-bearing properties end to end against a real (virtual)
optical device:

* ``lcsas verify --disc`` passes for a disc whose bytes match the ISO
  SHA-256 recorded in the catalog, and FAILS when a single byte of the
  backing image differs — the case ``xorriso -check_media`` alone can
  never catch (a bit-flipped disc is still perfectly readable).
* The WRONG disc in the drive (PVD Volume ID ≠ requested label) exits 1
  and records NOTHING — an operator verifying a 50-disc set can no
  longer mark every volume VERIFIED without inserting a single correct
  disc (FMA-03).
* A TRUNCATED burn (medium shorter than the recorded image) fails.
* BATCH re-verification (``verify --all --disc``, FMA-05) walks ACTIVE
  copies disc-by-disc: a passing disc stamps ``last_verified_at`` on
  its copy, a byte-flipped disc records VERIFY_FAIL and is never
  stamped — the disc-rot cadence the staleness report depends on.
* ``lcsas burn-iso --verify`` (the portable path, #664) reads the disc
  back too: a disc whose image differs from the ISO by one byte fails,
  and ``--verify-only`` (#673) checks a burned disc without burning.

Flow of the original BURN-04 drill:
  1. Master a small ISO with xorriso and register it in a fresh catalog
     (volume row + session_volumes row carrying iso_sha256 +
     iso_size_bytes, exactly what ``lcsas stage`` records).
  2. Load the ISO into cdemu device 0 and run
     ``lcsas verify <label> --disc --device /dev/srX`` → expect PASS and
     BURNED → VERIFIED promotion + last_verified_at stamped.
  3. Unload, flip ONE byte in the backing file, reload, re-run → expect
     FAIL (exit 1) with a VERIFY_FAIL event recorded.

SLOW + opt-in (pattern of ``LCSAS_ECC_REPAIR=1``): gated behind
``LCSAS_BURN_E2E=1``, never runs in the default suite::

    LCSAS_BURN_E2E=1 pytest tests/e2e/test_burn_verify_disc.py -v
    # or: make verify-burn-e2e

Requires the cdemu daemon (session bus) and xorriso; commandeers cdemu
device 0 and restores whatever image was loaded there afterwards.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_xorriso,
    pytest.mark.requires_cdemu,
    pytest.mark.skipif(
        not os.environ.get("LCSAS_BURN_E2E"),
        reason="set LCSAS_BURN_E2E=1 to run the cdemu burn-verify drill "
        "(commandeers cdemu device 0; ~30s)",
    ),
]


def _cdemu(*args: str) -> str:
    """Run the cdemu client; fail loud (the test was explicitly opted into)."""
    result = subprocess.run(
        ["cdemu", *args], capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"cdemu {' '.join(args)} failed (rc={result.returncode}): "
            f"{result.stderr.strip()}"
        )
    return result.stdout


CDEMU_DRIVE_SH = Path(__file__).resolve().parents[2] / "scripts" / "cdemu_drive.sh"


def _mapped_node() -> str | None:
    """The SCSI CD-ROM node of cdemu device 0 (e.g. /dev/sr0), or None."""
    for line in _cdemu("device-mapping").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] == "0" and fields[1].startswith("/dev/"):
            return fields[1]
    return None


def _device_node() -> str:
    """Return the SCSI CD-ROM node for cdemu device 0 (e.g. /dev/sr0).

    The daemon can stay up with device 0 unmapped after a run of
    blind-restore teardowns (#768).  Then ``cdemu_drive.sh start``
    restarts it once; if device 0 is still unmapped, fail naming it.
    """
    node = _mapped_node()
    if node is not None:
        return node
    started = subprocess.run(
        ["bash", str(CDEMU_DRIVE_SH), "start"],
        capture_output=True, text=True, timeout=120,
    )
    node = _mapped_node()
    if node is None:
        raise RuntimeError(
            "cdemu device 0 is not mapped to a /dev/srN, even after "
            f"`{CDEMU_DRIVE_SH.name} start` (rc={started.returncode}):\n"
            f"{started.stdout}{started.stderr}"
        )
    return node


def _loaded_image() -> str | None:
    """Return the image currently loaded in cdemu device 0, if any."""
    for line in _cdemu("status").splitlines():
        fields = line.split(None, 2)
        if len(fields) >= 2 and fields[0] == "0":
            return fields[2] if fields[1] == "True" and len(fields) > 2 else None
    return None


def _load(iso: Path, device: str) -> None:
    _cdemu("load", "0", str(iso))
    # Wait for the kernel to see the new medium.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            with open(device, "rb") as fh:
                if fh.read(2048):
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"medium never became readable on {device}")


def _unload() -> None:
    """Empty cdemu device 0, and wait until it reports nothing loaded.

    One ``cdemu unload`` can fail while the kernel or udev still holds
    the medium just after a read (seen once in the rc15 gate: the next
    load then failed with "Device is already loaded").  So retry until
    ``status`` shows the device empty; raise only if it never empties.
    """
    deadline = time.monotonic() + 30
    last: RuntimeError | None = None
    while True:
        try:
            _cdemu("unload", "0")
        except RuntimeError as exc:  # nothing loaded, or the device is busy
            last = exc
        time.sleep(1)
        if _loaded_image() is None:
            return
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"cdemu device 0 still has a medium after unload: {last}")


@pytest.fixture
def cdemu_device():
    """Commandeer cdemu device 0, restoring its previous image afterwards."""
    if shutil.which("cdemu") is None or shutil.which("xorriso") is None:
        pytest.fail("LCSAS_BURN_E2E=1 set but cdemu/xorriso not installed")
    previous = _loaded_image()
    if previous:
        _unload()
    try:
        yield _device_node()
    finally:
        with contextlib.suppress(RuntimeError):
            _unload()
        if previous and Path(previous).exists():
            _cdemu("load", "0", previous)


def test_verify_disc_device_hash_pass_then_byte_flip_fails(
    cdemu_device, tmp_path,
):
    from lcsas.cli.main import main
    from lcsas.db.connection import get_connection
    from lcsas.db.schema import create_all
    from lcsas.db.sessions import add_session_volume, create_session
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.db.volume_events import get_events_for_volume
    from lcsas.db.volumes import create_volume, get_volume_by_label
    from lcsas.utils.hashing import sha256_file
    from tests.unit.volume_status import update_status

    label = "LCSAS-E2E-BURN04"
    location = "E2E_Shelf"

    # 1. Master a small ISO.
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "payload.bin").write_bytes(os.urandom(256 * 1024))
    iso_path = tmp_path / f"{label}.iso"
    subprocess.run(
        ["xorriso", "-as", "mkisofs", "-o", str(iso_path), "-V", label,
         "-r", str(content_dir)],
        check=True, capture_output=True, timeout=120,
    )
    iso_hash = sha256_file(iso_path)
    iso_size = iso_path.stat().st_size

    # 2. Fresh catalog with the volume registered as burned but not yet
    #    read back (BURNED, as an imported `burn-iso --no-verify` receipt
    #    leaves it), hash + size on the session row as stage() records them.
    db_path = tmp_path / "catalog.db"
    conn = get_connection(db_path)
    create_all(conn)
    vol = create_volume(
        conn, label=label, uuid="e2e-burn04-uuid", media_type="TEST_TINY",
        capacity_bytes=2_097_152,
    )
    update_status(conn, vol.volume_id, "BURNING")
    update_status(conn, vol.volume_id, "BURNED")
    session = create_session(
        conn, media_type="TEST_TINY", staging_dir=str(tmp_path),
    )
    add_session_volume(
        conn, session_id=session.session_id, volume_id=vol.volume_id,
        iso_path=str(iso_path), iso_sha256=iso_hash, iso_size_bytes=iso_size,
    )
    conn.execute(
        "INSERT INTO locations (name) VALUES (?)", (location,),
    )
    conn.execute(
        "INSERT INTO volume_copies (volume_id, location, burn_date) "
        "VALUES (?, ?, '2026-01-01T00:00:00+00:00')",
        (vol.volume_id, location),
    )
    conn.commit()
    conn.close()

    # 3. Pristine disc → verify passes, BURNED → VERIFIED, copy stamped.
    _load(iso_path, cdemu_device)
    rc = main([
        "--catalog", str(db_path),
        "verify", label, "--disc", "--device", cdemu_device,
        "--location", location,
    ])
    assert rc == 0, "pristine disc must pass the device hash verify"

    conn = get_connection(db_path)
    vol_after = get_volume_by_label(conn, label)
    assert vol_after.status == "VERIFIED"
    copies = get_copies_for_volume(conn, vol_after.volume_id)
    assert copies and copies[0].last_verified_at is not None
    conn.close()

    # 4. Flip ONE byte in the backing file — the disc stays perfectly
    #    readable (check_media alone would still pass), but the hash
    #    compare must fail.
    _unload()
    flipped = bytearray(iso_path.read_bytes())
    flipped[len(flipped) // 2] ^= 0xFF
    iso_path.write_bytes(bytes(flipped))
    _load(iso_path, cdemu_device)

    rc = main([
        "--catalog", str(db_path),
        "verify", label, "--disc", "--device", cdemu_device,
    ])
    assert rc == 1, "a byte-flipped disc must fail the device hash verify"

    conn = get_connection(db_path)
    events = get_events_for_volume(
        conn, vol_after.volume_id, "VERIFY_FAIL",
    )
    assert events, "the failed verify must leave a VERIFY_FAIL audit event"
    conn.close()


def _master_iso(tmp_path: Path, label: str, payload_size: int = 256 * 1024) -> Path:
    """Master a small ISO whose PVD Volume ID is *label*.

    The payload keeps the image above libmirage's minimum: cdemu's ISO
    parser rejects images much below ~300 sectors ("No parser can
    handle the image file"), and a 64 KiB payload lands under that.
    """
    content_dir = tmp_path / f"content_{label}"
    content_dir.mkdir()
    (content_dir / "payload.bin").write_bytes(os.urandom(payload_size))
    iso_path = tmp_path / f"{label}.iso"
    subprocess.run(
        ["xorriso", "-as", "mkisofs", "-o", str(iso_path), "-V", label,
         "-r", str(content_dir)],
        check=True, capture_output=True, timeout=120,
    )
    return iso_path


def _register_burned_volume(
    db_path: Path,
    label: str,
    iso_path: Path,
    *,
    iso_size_override: int | None = None,
    disc_at: str | None = None,
) -> int:
    """Register *iso_path* as a BURNED volume the way stage() records it.

    With *disc_at*, its disc is recorded at that location too: since #906
    ``verify --disc`` without ``--location`` refuses a volume with no disc
    recorded (as ``--mark-verified`` does, #673)."""
    from lcsas.db.connection import get_connection
    from lcsas.db.schema import create_all
    from lcsas.db.sessions import add_session_volume, create_session
    from lcsas.db.volumes import create_volume
    from lcsas.utils.hashing import sha256_file
    from tests.unit.volume_status import update_status

    conn = get_connection(db_path)
    create_all(conn)
    vol = create_volume(
        conn, label=label, uuid=f"e2e-{label}", media_type="TEST_TINY",
        capacity_bytes=2_097_152,
    )
    update_status(conn, vol.volume_id, "BURNING")
    update_status(conn, vol.volume_id, "BURNED")
    session = create_session(
        conn, media_type="TEST_TINY", staging_dir=str(db_path.parent),
    )
    add_session_volume(
        conn, session_id=session.session_id, volume_id=vol.volume_id,
        iso_path=str(iso_path), iso_sha256=sha256_file(iso_path),
        iso_size_bytes=(
            iso_size_override if iso_size_override is not None
            else iso_path.stat().st_size
        ),
    )
    if disc_at is not None:
        conn.execute("INSERT OR IGNORE INTO locations (name) VALUES (?)",
                     (disc_at,))
        conn.execute(
            "INSERT INTO volume_copies (volume_id, location, burn_date) "
            "VALUES (?, ?, '2026-01-01T00:00:00+00:00')",
            (vol.volume_id, disc_at),
        )
    conn.commit()
    conn.close()
    return vol.volume_id


def test_verify_disc_wrong_disc_records_nothing(cdemu_device, tmp_path):
    """FMA-03: verifying volume A with disc B in the drive must exit 1
    and record nothing — then pass once the right disc is loaded."""
    from lcsas.cli.main import main
    from lcsas.db.connection import get_connection
    from lcsas.db.volumes import get_volume_by_label

    label_a = "LCSAS_E2E_FMA03_A"
    label_b = "LCSAS_E2E_FMA03_B"

    iso_a = _master_iso(tmp_path, label_a)
    iso_b = _master_iso(tmp_path, label_b)

    db_path = tmp_path / "catalog.db"
    vol_id = _register_burned_volume(db_path, label_a, iso_a,
                                     disc_at="E2E_Shelf")

    # Baseline: registration itself logs STATUS_CHANGE audit events —
    # the verify run must add nothing on top of them.
    conn = get_connection(db_path)
    events_before = conn.execute(
        "SELECT COUNT(*) FROM volume_events WHERE volume_id = ?",
        (vol_id,),
    ).fetchone()[0]
    conn.close()

    # Wrong disc (B) in the drive while verifying A.
    _load(iso_b, cdemu_device)
    rc = main([
        "--catalog", str(db_path),
        "verify", label_a, "--disc", "--device", cdemu_device,
    ])
    assert rc == 1, "the wrong disc must never verify"

    conn = get_connection(db_path)
    assert get_volume_by_label(conn, label_a).status == "BURNED"
    n_events = conn.execute(
        "SELECT COUNT(*) FROM volume_events WHERE volume_id = ?",
        (vol_id,),
    ).fetchone()[0]
    assert n_events == events_before, (
        "wrong disc is owner error — nothing recorded"
    )
    conn.close()

    # Right disc → full identity + hash chain passes and promotes.
    _unload()
    _load(iso_a, cdemu_device)
    rc = main([
        "--catalog", str(db_path),
        "verify", label_a, "--disc", "--device", cdemu_device,
    ])
    assert rc == 0, "the correct disc must pass identity + hash verify"

    conn = get_connection(db_path)
    assert get_volume_by_label(conn, label_a).status == "VERIFIED"
    conn.close()


def test_verify_all_disc_batch_stamps_copies(cdemu_device, tmp_path):
    """FMA-05: ``verify --all --disc`` walks ACTIVE copies against real
    (virtual) discs — the matching disc passes and stamps
    last_verified_at on its copy; a byte-flipped disc fails, records
    VERIFY_FAIL, and is never stamped."""
    from unittest.mock import patch

    from lcsas.cli.main import main
    from lcsas.db.connection import get_connection
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.db.volume_events import get_events_for_volume
    from lcsas.db.volumes import get_volume_by_label

    label_a = "LCSAS_E2E_FMA05_A"
    label_b = "LCSAS_E2E_FMA05_B"
    location = "E2E_Shelf"

    iso_a = _master_iso(tmp_path, label_a)
    iso_b = _master_iso(tmp_path, label_b)

    db_path = tmp_path / "catalog.db"
    id_a = _register_burned_volume(db_path, label_a, iso_a)
    id_b = _register_burned_volume(db_path, label_b, iso_b)

    conn = get_connection(db_path)
    conn.execute("INSERT INTO locations (name) VALUES (?)", (location,))
    for vol_id in (id_a, id_b):
        conn.execute(
            "INSERT INTO volume_copies (volume_id, location, burn_date) "
            "VALUES (?, ?, '2026-01-01T00:00:00+00:00')",
            (vol_id, location),
        )
    conn.commit()
    conn.close()

    # Disc B is byte-flipped mid-payload: still perfectly readable and
    # still identifies as B (PVD intact) — only the device-hash compare
    # can catch it.
    flipped = bytearray(iso_b.read_bytes())
    flipped[len(flipped) // 2] ^= 0xFF
    iso_b_flipped = tmp_path / f"{label_b}_flipped.iso"
    iso_b_flipped.write_bytes(bytes(flipped))

    discs = iter([iso_a, iso_b_flipped])

    def operator_inserts_disc(prompt: str = "") -> str:
        """Play the operator: swap the prompted-for disc into the drive.

        A human waits for the drive to spin up before pressing Enter;
        ``_load`` only proves open()+read() works, and xorriso's SCSI
        path can lag the block device right after a cdemu load — so
        poll until the PVD is actually readable.
        """
        from lcsas.iso.xorriso import SubprocessXorrisoRunner

        with contextlib.suppress(RuntimeError):
            _unload()
        _load(next(discs), cdemu_device)
        runner = SubprocessXorrisoRunner()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if runner.read_disc_volume_id(device=cdemu_device):
                return ""
            time.sleep(0.5)
        raise RuntimeError(f"PVD never became readable on {cdemu_device}")

    with patch("builtins.input", side_effect=operator_inserts_disc):
        rc = main([
            "--catalog", str(db_path),
            "verify", "--all", "--disc", "--device", cdemu_device,
        ])
    assert rc == 1, "one failing disc must make the batch exit non-zero"

    conn = get_connection(db_path)
    (copy_a,) = get_copies_for_volume(conn, id_a)
    assert copy_a.last_verified_at is not None, (
        "the passing disc must stamp last_verified_at on its copy"
    )
    assert get_volume_by_label(conn, label_a).status == "VERIFIED"

    (copy_b,) = get_copies_for_volume(conn, id_b)
    assert copy_b.last_verified_at is None, (
        "the byte-flipped disc must never stamp its copy"
    )
    assert get_volume_by_label(conn, label_b).status == "BURNED"
    assert get_events_for_volume(conn, id_b, "VERIFY_FAIL")
    conn.close()


def test_verify_disc_truncated_image_fails(cdemu_device, tmp_path):
    """FMA-03: a medium shorter than the recorded image (truncated burn)
    must fail verification and leave the volume BURNED."""
    from lcsas.cli.main import main
    from lcsas.db.connection import get_connection
    from lcsas.db.volumes import get_volume_by_label

    label = "LCSAS_E2E_FMA03_T"
    iso = _master_iso(tmp_path, label)
    full_size = iso.stat().st_size

    db_path = tmp_path / "catalog.db"
    _register_burned_volume(db_path, label, iso, disc_at="E2E_Shelf")

    # Truncate the backing image by two sectors (PVD at sector 16 stays
    # intact, so the disc still identifies correctly — only the length
    # check can catch this).
    truncated = tmp_path / f"{label}_truncated.iso"
    truncated.write_bytes(iso.read_bytes()[: full_size - 2 * 2048])
    _load(truncated, cdemu_device)

    rc = main([
        "--catalog", str(db_path),
        "verify", label, "--disc", "--device", cdemu_device,
    ])
    assert rc == 1, "a truncated burn must fail verification"

    conn = get_connection(db_path)
    assert get_volume_by_label(conn, label).status == "BURNED"
    conn.close()


def test_burn_iso_readback_pass_then_altered_image_fails(cdemu_device, tmp_path):
    """#664: ``lcsas burn-iso --verify`` reads the disc back and compares its
    SHA-256 with the ISO.  CDEmu cannot be written to, so the "burn" loads a
    copy of the ISO into device 0; everything after it is real: xorriso
    ``-check_media``, the PVD volume ID and the read-back of /dev/srX.

    1. Burn → the disc matches → exit 0, receipt ``verify_passed: true``
       with the hash read back.
    2. Alter one byte of the image behind the device and burn again → the
       disc is still readable and still names the right volume, but the
       read-back differs → exit 1, receipt ``verify_passed: false``.
    3. ``--verify-only`` (#673) against the pristine disc passes without
       burning.
    """
    import json
    from unittest.mock import patch

    from lcsas.cli.main import main
    from lcsas.iso.xorriso import MediaStatus
    from lcsas.utils.hashing import sha256_file

    label = "LCSAS_E2E_BURNISO"
    iso = _master_iso(tmp_path, label)
    iso_hash = sha256_file(iso)
    disc = tmp_path / "disc.iso"  # the image the virtual drive holds

    def burn_by_loading(iso_path, device):
        _load(disc, cdemu_device)

    def burn_iso(receipts: Path, *extra: str) -> tuple[int, dict]:
        runner = "lcsas.iso.xorriso.SubprocessXorrisoRunner"
        with (
            patch(f"{runner}.burn_iso", side_effect=burn_by_loading),
            patch(f"{runner}.media_status", return_value=MediaStatus.BLANK),
        ):
            # #1318: this ISO was mastered here, not staged: it has no
            # .iso.staged file.  The tray is not opened after the "burn"
            # (tests/conftest.py: on CDEmu, eject unloads the image).
            rc = main([
                "burn-iso", str(iso), "--device", cdemu_device,
                "--emit-receipt", f"{receipts}/", "--location", "E2E_Shelf",
                "--allow-no-staged-file", *extra,
            ])
        receipt = json.loads((receipts / f"{label}_E2E_Shelf.json").read_text())
        return rc, receipt

    # 1. A good burn.
    disc.write_bytes(iso.read_bytes())
    rc, receipt = burn_iso(tmp_path / "r1")
    assert rc == 0, "a disc that matches the ISO must pass"
    assert receipt["verify_passed"] is True
    assert receipt["device_sha256"] == iso_hash

    # 2. The image behind the device differs from the ISO by one byte.
    _unload()
    altered = bytearray(iso.read_bytes())
    altered[len(altered) // 2] ^= 0xFF
    disc.write_bytes(bytes(altered))
    rc, receipt = burn_iso(tmp_path / "r2")
    assert rc == 1, "a disc that differs from the ISO must fail the verify"
    assert receipt["verify_passed"] is False
    assert receipt["device_sha256"] not in (None, iso_hash)

    # 3. A lost receipt: check the pristine disc again without burning.
    _unload()
    disc.write_bytes(iso.read_bytes())
    _load(disc, cdemu_device)
    rc, receipt = burn_iso(tmp_path / "r3", "--verify-only")
    assert rc == 0
    assert receipt["verify_only"] is True
    assert receipt["verify_passed"] is True
