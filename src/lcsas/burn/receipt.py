"""The burn receipt: its shape, its file and its reading (#969).

A burn receipt (CONTEXT.md) is the record of one disc's burn: its
volume, where the disc went, when, and the ISO image's hash.  It is a
JSON file and holds no secret; a copy of each is kept beside the master
catalog, and the owner keeps the files on another computer too.

Two commands write one:

- ``lcsas burn`` (:class:`~lcsas.burn.orchestrator.BurnOrchestrator`),
  for each disc of a burn session, which also says how many packs the
  volume holds;
- ``lcsas burn-iso --emit-receipt``, on a machine with no catalog, which
  instead says how the disc was checked (:class:`BurnIsoCheck`, #734).

``lcsas catalog import-receipts`` reads both (:func:`read_receipt`) and
keeps a copy of each beside the catalog (:meth:`ReceiptFile.write_copy`),
named as ``lcsas burn`` names its own (:func:`durable_receipt_name`).
"""

from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lcsas.exceptions import LcsasError
from lcsas.utils.labels import file_name_part


@dataclass(frozen=True)
class BurnIsoCheck:
    """How ``burn-iso`` checked the disc of its receipt (#734)."""

    #: SHA-256 of the bytes read back from the disc (#664); None when
    #: nothing was read back.
    device_sha256: str | None
    #: True when the run checked a disc burned earlier instead of burning
    #: one: a receipt that replaces a lost one (#673).
    verify_only: bool


@dataclass(kw_only=True)
class BurnReceipt:
    """Burn receipt for one disc, emitted after burning it.

    The fields are in the order of the receipt file's keys.
    """

    volume_label: str
    #: The burn session; burn-iso writes what ``--session`` gave (null
    #: without it), which may be the session's staging folder name.
    session_id: str | None
    location: str
    device: str
    burn_date: str
    iso_sha256: str
    # Post-ECC ISO byte length — travels with the hash so an imported burn
    # receipt (or a catalog rebuilt from the discs) can still device-
    # verify the disc after the ISO file is gone (FMA-03).
    iso_size_bytes: int | None = None
    #: True or False: the disc was read back and matched the ISO, or not.
    #: None: never read back (``burn-iso --no-verify``), so not verified
    #: (#514).
    verify_passed: bool | None
    #: ``lcsas burn`` only: how many packs the volume holds.
    pack_count: int | None = None
    #: ``burn-iso`` only.
    burn_iso: BurnIsoCheck | None = None
    #: Not in the file: the volume's catalog row, for ``lcsas burn``
    #: itself.  Catalog row numbers say nothing outside that catalog, so
    #: a receipt names the volume by its label (#1216).
    volume_id: int | None = field(default=None, compare=False)
    #: Not in the file: ``lcsas burn`` sets it when the disc failed its
    #: read-back and a disc of the volume already recorded at the
    #: location stays in service (a re-burn failed, #1207).
    disc_kept: bool = field(default=False, compare=False)

    def to_json(self) -> dict[str, Any]:
        """The receipt file's JSON object.

        A key a writer does not set is left out: ``pack_count`` from a
        burn-iso receipt, ``device_sha256`` and ``verify_only`` from one
        of ``lcsas burn``.
        """
        data: dict[str, Any] = {
            "volume_label": self.volume_label,
            "session_id": self.session_id,
            "location": self.location,
            "device": self.device,
            "burn_date": self.burn_date,
            "iso_sha256": self.iso_sha256,
            "iso_size_bytes": self.iso_size_bytes,
            "verify_passed": self.verify_passed,
        }
        if self.pack_count is not None:
            data["pack_count"] = self.pack_count
        if self.burn_iso is not None:
            data["device_sha256"] = self.burn_iso.device_sha256
            data["verify_only"] = self.burn_iso.verify_only
        return data

    def write(self, path: Path) -> None:
        """Write the receipt file at *path* (fsynced); its folder is
        created when missing."""
        _write_json(self.to_json(), path)


def durable_receipt_name(
    session_id: str, label: str, location: str,
    *, failed_burn_date: str | None = None,
    checked_date: str | None = None,
) -> str:
    """The name of a receipt kept beside the master catalog, in
    ``<catalog dir>/receipts`` (BURN-08): ``lcsas burn`` writes it, and
    ``catalog import-receipts`` keeps an imported receipt under it (#968).

    The session's ``:`` become ``-``, as in its staging folder's name.

    A receipt whose disc failed its read-back is named with
    *failed_burn_date*, its burn date: ``..._FAILED_<burn date>.json``
    (#1207).  So it never replaces the receipt of a disc that passed
    there (a ``burn --reburn`` whose new disc failed), and each failed
    attempt keeps its own file.  ``import-receipts`` takes any name.
    One of a later check that passed is named with *checked_date*,
    ``..._CHECKED_<date>.json`` (#1216): it must not replace the receipt
    of the burn, which alone says when the disc was burned.
    """
    base = (f"{session_id.replace(':', '-')}_{label}_"
            f"{file_name_part(location)}")
    if failed_burn_date is not None:
        stamp = file_name_part(failed_burn_date.replace(":", "-")) or "undated"
        base += f"_FAILED_{stamp}"
    if checked_date is not None:
        stamp = file_name_part(checked_date.replace(":", "-")) or "undated"
        base += f"_CHECKED_{stamp}"
    return f"{base}.json"


def durable_name_of(
    session_id: str, label: str, location: str,
    verify_passed: bool | None, burn_date: str, *, rechecked: bool = False,
) -> str:
    """:func:`durable_receipt_name` of a receipt: with its burn date when
    its disc failed its read-back (``verify_passed`` false), or when it is
    of a later check of a recorded disc (*rechecked*)."""
    return durable_receipt_name(
        session_id, label, location,
        failed_burn_date=burn_date if verify_passed is False else None,
        checked_date=burn_date if rechecked else None,
    )


def receipt_now() -> str:
    """The burn date ``burn-iso`` writes on its receipt: now, in the form
    receipts always had (``datetime.isoformat``, with microseconds).  A
    receipt is a file, not the catalog; import copies the date to the disc
    record through ``to_utc_iso``."""
    return datetime.now(UTC).isoformat()


def burn_iso_receipt_path(
    target: str, label: str, location: str, *, checked_date: str | None = None,
) -> Path:
    """Where ``burn-iso --emit-receipt TARGET`` writes the receipt (#675).

    TARGET is a folder when it is one, when it ends in a path separator,
    or when it does not exist and has no file extension: the receipt is
    then ``<label>_<location>.json`` inside it (the folder is created when
    the receipt is written).  Any other TARGET is the receipt file itself.

    With *checked_date* (a disc checked from its receipt, #1216) the name
    in the folder is ``<label>_<location>_CHECKED_<date>.json``: the
    folder is likely the one that holds that receipt, and it must stay.
    """
    path = Path(target)
    seps = tuple(s for s in (os.sep, os.altsep) if s)
    if path.is_dir() or target.endswith(seps) or (
        not path.exists() and not path.suffix
    ):
        name = f"{file_name_part(label)}_{file_name_part(location)}"
        if checked_date is not None:
            stamp = file_name_part(checked_date.replace(":", "-"))
            name += f"_CHECKED_{stamp}"
        return path / f"{name}.json"
    return path


def overwrite_refusal(
    out_path: Path, label: str, location: str,
) -> str | None:
    """Why the receipt may not be written to *out_path*, or None (#675).

    A file already there may only be replaced by a receipt for the same
    volume and location (a re-run); anything else is another disc's
    receipt, or not a receipt at all, and is kept.  The folder the receipt
    goes in must be one, or be creatable: a file in its place (e.g. a
    'receipts' file written before #675) is refused too.
    """
    ancestor = out_path.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if ancestor.exists() and not ancestor.is_dir():
        return (
            f"{ancestor} is a file, not a folder, so the receipt cannot be "
            f"written in it.  Move that file aside or give --emit-receipt "
            f"another folder.  Nothing was burned or checked."
        )
    if not out_path.exists():
        return None
    existing: object = None
    if out_path.is_file():
        try:
            with open(out_path, encoding="utf-8") as f:
                existing = json.load(f)
        except (OSError, ValueError):
            existing = None
    if isinstance(existing, dict) and (
        existing.get("volume_label") == label
        and existing.get("location") == location
    ):
        return None
    if isinstance(existing, dict) and "volume_label" in existing:
        owner = (f"the receipt of volume '{existing.get('volume_label')}' "
                 f"at '{existing.get('location')}'")
    else:
        owner = "not a receipt of this volume"
    return (
        f"{out_path} already exists and is {owner}; refusing to overwrite "
        f"it.  Give --emit-receipt a folder (for example 'receipts/') or "
        f"another file name.  Nothing was burned or checked."
    )


def _write_json(data: object, path: Path) -> None:
    """Write *data* as an indented JSON file at *path* (fsynced).

    Written to ``<name>.tmp`` beside it and renamed into place (#1207):
    a power cut while a receipt is written again leaves the old file
    whole, never an empty one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    # The rename itself is durable once its folder is synced (POSIX);
    # best effort: Windows cannot open a folder for it.
    with contextlib.suppress(OSError, AttributeError):
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


# ---------------------------------------------------------------------------
# Reading a receipt
# ---------------------------------------------------------------------------


class InvalidReceiptError(LcsasError):
    """A receipt file that cannot be imported; the message says why."""


_ABSENT = object()


@dataclass(frozen=True)
class ReceiptFile:
    """A receipt file read and checked by :func:`read_receipt`."""

    #: The file's JSON object, as written (any keys).
    raw: dict[str, Any]
    volume_label: str
    location: str
    #: "" when the receipt has none.
    iso_sha256: str
    #: "" when the receipt has none.
    burn_date: str
    iso_size_bytes: int | None
    #: JSON true, false or null (#669).
    verify_passed: bool | None

    def provenance(self, file_name: str) -> dict[str, Any]:
        """What the BURN_RECEIPT_IMPORTED event records of the receipt
        (issue #18): the ISO hash, burn date, session and device, so
        "which device burned this?" and "does the disc hash match?"
        are answered from the catalog alone.  burn_date lets a later
        import see that the receipt was imported (#666).  Not the pack
        row numbers (``pack_ids``) that a receipt of LCSAS v1.0.0-rc17 or
        older lists: the event goes onto every later disc, and nothing
        reads them (#1216)."""
        receipt = self.raw
        provenance: dict[str, Any] = {
            "iso_sha256": self.iso_sha256,
            "burn_date": self.burn_date,
            "session_id": receipt.get("session_id") or "",
            "device": receipt.get("device") or "",
            "receipt_file": file_name,
            "verify_passed": self.verify_passed,
        }
        # #734: how the disc was checked.  `burn-iso` receipts carry
        # the hash read back from the disc (#664, null when nothing
        # was read) and whether the run only checked a disc burned
        # earlier (#673).  Session-burn receipts carry neither; the
        # keys are then left out.
        if "device_sha256" in receipt:
            dev_hash = receipt.get("device_sha256")
            provenance["device_sha256"] = (
                str(dev_hash) if dev_hash is not None else None
            )
        if isinstance(receipt.get("verify_only"), bool):
            provenance["verify_only"] = receipt["verify_only"]
        return provenance

    def write_copy(self, path: Path, session_id: str) -> None:
        """Keep a copy of the receipt at *path* (fsynced), naming
        *session_id*, the session its disc was burned from (#968).
        Every other key is kept as the file had it."""
        _write_json({**self.raw, "session_id": session_id}, path)


def read_receipt(receipt_file: str | Path) -> ReceiptFile:
    """Read and check the receipt file *receipt_file*.

    Raises :class:`InvalidReceiptError` when it is not a UTF-8 JSON object, a
    required key is missing (``volume_label``, ``location``) or a key has
    the wrong type.  ``verify_passed`` must be JSON true, false or null
    (#669: it used to go through bool(), so the string "false" counted
    as passed).
    """
    # ValueError covers JSONDecodeError and the UnicodeDecodeError of a
    # non-UTF-8 file (e.g. UTF-16 from a PowerShell `>` redirect).
    try:
        with open(receipt_file, encoding="utf-8") as f:
            receipt = json.load(f)
    except (ValueError, OSError) as e:
        raise InvalidReceiptError(
            f"Failed to read receipt '{receipt_file}': {e} "
            "(a receipt must be a UTF-8 JSON file), skipping."
        ) from e
    if not isinstance(receipt, dict):
        raise InvalidReceiptError(
            f"Receipt '{receipt_file}' is not a JSON object "
            f"(got {type(receipt).__name__}), skipping."
        )

    missing = [k for k in ("volume_label", "location") if k not in receipt]
    if missing:
        raise InvalidReceiptError(f"Receipt '{receipt_file}' missing keys: "
                                  f"{', '.join(missing)}, skipping.")
    bad_fields = [
        k for k in ("volume_label", "location")
        if not isinstance(receipt[k], str) or not receipt[k].strip()
    ]
    raw_size = receipt.get("iso_size_bytes")
    receipt_size: int | None = None
    if raw_size is not None:
        try:
            if isinstance(raw_size, bool):
                raise ValueError(raw_size)
            receipt_size = int(raw_size)
            if receipt_size < 0:
                raise ValueError(raw_size)
        except (TypeError, ValueError):
            bad_fields.append("iso_size_bytes")
    receipt_hash = receipt.get("iso_sha256") or ""
    if not isinstance(receipt_hash, str):
        bad_fields.append("iso_sha256")
    burn_date = receipt.get("burn_date") or ""
    if not isinstance(burn_date, str):
        bad_fields.append("burn_date")
    raw_verify = receipt.get("verify_passed", _ABSENT)
    if raw_verify is not None and not isinstance(raw_verify, bool):
        bad_fields.append("verify_passed")
    if bad_fields:
        why = ""
        if "verify_passed" in bad_fields:
            got = ("nothing" if raw_verify is _ABSENT
                   else json.dumps(raw_verify))
            why = (" (verify_passed must be JSON true, false or "
                   f"null; got {got})")
        raise InvalidReceiptError(
            f"Receipt '{receipt_file}' has invalid "
            f"{', '.join(bad_fields)}{why}, skipping."
        )
    return ReceiptFile(
        raw=receipt,
        volume_label=receipt["volume_label"],
        location=receipt["location"],
        iso_sha256=receipt_hash,
        burn_date=burn_date,
        iso_size_bytes=receipt_size,
        verify_passed=raw_verify if isinstance(raw_verify, bool) else None,
    )
