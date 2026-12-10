"""The check of a burned disc against its ISO image (#969).

One sequence for every reader of a burned disc: ``lcsas burn`` after
each burn (:class:`~lcsas.burn.orchestrator.BurnOrchestrator`), ``lcsas
burn-iso`` and ``lcsas verify``.

1. **Identity** (FMA-03): the disc's ISO 9660 Volume ID must be the
   volume's label.  It was written from the label at mastering time, so
   another one means the disc in the drive is not this volume.
2. **Read-back** (BURN-04): exactly the image's byte length is read back
   from the device and its SHA-256 compared with the image's.  That reads
   every byte of the image, so it proves readability too.
3. Only when no hash is on record does a readability check stand in
   (``xorriso -check_media``), and only where the caller gives one
   (#1081): any readable disc in the tray passes it, so it never stands
   in for a hash that is on record.

:func:`check_disc` returns what it found; each caller says it in its own
words and records it (or not) as its command does.  It writes nothing.
"""

from __future__ import annotations

import enum
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from lcsas.burn import device_verify
from lcsas.iso.xorriso import XorrisoRunner

#: Reads *n* bytes from a device; returns their hex SHA-256 (raises
#: ``OSError`` on a read error or a short read).
DeviceReader = Callable[[str, int], str]


class Found(enum.Enum):
    """What :func:`check_disc` found."""

    #: The disc's Volume ID is not the label (it may be empty: no
    #: written disc, or one whose Volume ID cannot be read).
    WRONG_DISC = "wrong disc"
    #: No hash on record and no readability check given.
    NO_HASH = "no hash"
    #: No hash on record; the readability check passed.
    NO_HASH_READ_OK = "no hash, readable"
    #: No hash on record; the readability check failed.
    NO_HASH_READ_FAILED = "no hash, unreadable"
    #: A hash is on record but not the image's byte length.
    NO_SIZE = "no size"
    #: Reading the disc back failed.
    READ_ERROR = "read error"
    #: The bytes read back do not have the image's hash.
    MISMATCH = "mismatch"
    #: The bytes read back have the image's hash.
    MATCH = "match"


@dataclass(frozen=True)
class RecordedImage:
    """The ISO image a disc must hold, as its caller has it on record."""

    #: Hex SHA-256 of the image; None when no hash is on record.
    sha256: str | None
    #: The image's byte length; None when unknown.
    size_bytes: int | None
    #: With no hash on record: the check that proves the disc readable
    #: (``xorriso -check_media``), or None to have none.
    check_media: Callable[[], bool] | None = None


@dataclass(frozen=True)
class DiscCheck:
    """The result of :func:`check_disc`."""

    found: Found
    #: The Volume ID read from the disc (with WRONG_DISC: what it says).
    disc_id: str = ""
    #: The image as recorded (None with WRONG_DISC: never looked up).
    image: RecordedImage | None = None
    #: The SHA-256 read back (MATCH and MISMATCH).
    device_sha256: str | None = None
    #: The read error (READ_ERROR).
    error: OSError | None = None

    @property
    def passed(self) -> bool:
        """The disc holds the image (or, with no hash on record, reads)."""
        return self.found in (Found.MATCH, Found.NO_HASH_READ_OK)


def check_disc(
    runner: XorrisoRunner,
    device: str,
    label: str,
    image: Callable[[], RecordedImage],
    *,
    read_device: DeviceReader | None = None,
) -> DiscCheck:
    """Check the disc in *device* against the volume *label*'s image.

    *image* gives the image on record; it is called only once the disc
    has been identified as *label*, so a wrong disc costs no lookup (or
    hashing of an ISO file).  *read_device* reads the disc back; by
    default :func:`lcsas.burn.device_verify.read_device_sha256`, looked
    up when the check runs.
    """
    disc_id = runner.read_disc_volume_id(device=device)
    if disc_id != label:
        return DiscCheck(Found.WRONG_DISC, disc_id=disc_id)

    recorded = image()
    if not recorded.sha256:
        if recorded.check_media is None:
            return DiscCheck(Found.NO_HASH, disc_id, recorded)
        found = (Found.NO_HASH_READ_OK if recorded.check_media()
                 else Found.NO_HASH_READ_FAILED)
        return DiscCheck(found, disc_id, recorded)

    if recorded.size_bytes is None:
        return DiscCheck(Found.NO_SIZE, disc_id, recorded)

    reader = (read_device if read_device is not None
              else device_verify.read_device_sha256)
    try:
        device_sha256 = reader(device, recorded.size_bytes)
    except OSError as exc:
        return DiscCheck(Found.READ_ERROR, disc_id, recorded, error=exc)
    found = (Found.MATCH if device_sha256 == recorded.sha256
             else Found.MISMATCH)
    return DiscCheck(found, disc_id, recorded, device_sha256=device_sha256)


def recorded_image(
    conn: sqlite3.Connection,
    volume_id: int,
    check_media: Callable[[int], bool],
) -> RecordedImage:
    """The ISO image of *volume_id* on record in the catalog.

    Hash + length come from ``session_volumes`` (written at stage time),
    falling back to ``volume_copies``: the disc rows survive receipt
    import and catalog rebuild from disc, where session_volumes does not
    (FMA-03).  A pre-v7 session row with no length takes it from its ISO
    file, when that is still there.

    With no hash on record (a volume staged by an early version), the
    readability check is *check_media* of the volume's capacity (#1081).
    """
    expected: str | None = None
    iso_size: int | None = None

    row = conn.execute(
        "SELECT iso_path, iso_sha256, iso_size_bytes FROM session_volumes "
        "WHERE volume_id = ? AND iso_sha256 IS NOT NULL AND iso_sha256 != '' "
        "ORDER BY rowid DESC LIMIT 1",
        (volume_id,),
    ).fetchone()
    if row is not None:
        expected = str(row["iso_sha256"])
        iso_size = row["iso_size_bytes"]
        if iso_size is None and row["iso_path"]:
            iso_file = Path(row["iso_path"])
            if iso_file.exists():
                iso_size = iso_file.stat().st_size
    else:
        # Rebuilt / receipt-imported catalog: session_volumes is empty
        # but the volume_copies rows carry the evidence (schema v8, FMA-03).
        copy_row = conn.execute(
            "SELECT iso_sha256, iso_size_bytes FROM volume_copies "
            "WHERE volume_id = ? AND iso_sha256 IS NOT NULL AND iso_sha256 != '' "
            "ORDER BY (iso_size_bytes IS NULL), id DESC LIMIT 1",
            (volume_id,),
        ).fetchone()
        if copy_row is not None:
            expected = str(copy_row["iso_sha256"])
            iso_size = copy_row["iso_size_bytes"]

    if expected is None:
        (capacity,) = conn.execute(
            "SELECT capacity_bytes FROM volumes WHERE volume_id = ?",
            (volume_id,),
        ).fetchone()
        size: int = iso_size or capacity
        return RecordedImage(None, iso_size,
                             check_media=lambda: check_media(size))
    return RecordedImage(expected, iso_size)
