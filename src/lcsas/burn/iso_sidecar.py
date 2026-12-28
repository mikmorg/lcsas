"""What travels with a staged ISO to the computer that burns it (#1299).

``lcsas burn-iso`` opens no catalog, so it knew neither the hash of the
ISO that was staged nor the location its disc is for: a copy damaged on
the way was burned, passed its own read-back (which compares the disc with
that copy, #664), and was found only by ``catalog import-receipts``, after
a write-once disc was spent.

``lcsas stage`` therefore writes a small JSON file beside each ISO,
``<label>.iso.staged``, once the ISO is finished: its SHA-256, its size,
the location the volume was staged for, the burn session and the
volume's media type (#1312).  ``burn-iso``
reads it when it is beside the ISO it is given.  It holds no secret, and
it is in the staging area only, never on a disc.  Its name does not end in
``.json``, so ``import-receipts *.json`` in a folder that also holds ISOs
takes the receipts alone.

This file and the burn receipt both say what the disc must hold, so
either can stand in for the ISO when a disc is only checked
(``burn-iso --verify-only``, :func:`checking_file`): the ISOs need not be
kept for the yearly check (#1216).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from lcsas.burn.receipt import _write_json
from lcsas.exceptions import LcsasError

_SUFFIX = ".staged"
_SHA256 = re.compile(r"[0-9a-f]{64}")


class IsoSidecarError(LcsasError):
    """A ``.iso.staged`` file that cannot be used; the message says why."""


@dataclass(frozen=True)
class IsoSidecar:
    """What ``stage`` recorded of one finished ISO."""

    volume_label: str
    session_id: str
    #: The location the volume was staged for; "" when none is recorded.
    location: str
    iso_sha256: str
    #: None when the catalog holds no size for it.
    iso_size_bytes: int | None
    #: The media type the volume was staged for, so the blank to put in
    #: (#1312: the volumes of one session may differ); "" when the file
    #: was written before that.
    media_type: str = ""

    def write(self, iso_path: Path) -> Path:
        """Write the file beside *iso_path* (fsynced); returns its path."""
        path = sidecar_path(iso_path)
        _write_json({
            "volume_label": self.volume_label,
            "session_id": self.session_id,
            "location": self.location,
            "iso_sha256": self.iso_sha256,
            "iso_size_bytes": self.iso_size_bytes,
            "media_type": self.media_type,
        }, path)
        return path


def sidecar_path(iso_path: Path) -> Path:
    """The file that travels with *iso_path*: ``<name>.iso.staged``."""
    return iso_path.with_name(iso_path.name + _SUFFIX)


def checking_file(path: Path) -> Path | None:
    """The small file that ``burn-iso`` *path* names in place of an ISO,
    or None when *path* is an ISO (or nothing) (#1216).

    *path* itself when it holds a JSON object: a ``.iso.staged`` file or
    a burn receipt, whatever its name.  When there is no *path*, the
    ``.iso.staged`` file that was beside it."""
    if path.is_file():
        try:
            with open(path, "rb") as f:
                return path if f.read(64).lstrip()[:1] == b"{" else None
        except OSError:
            return None
    beside = sidecar_path(path)
    return beside if not path.exists() and beside.is_file() else None


def read_checking_file(path: Path) -> IsoSidecar:
    """What *path* (:func:`checking_file`) says the disc must hold.

    Raises :class:`IsoSidecarError` when it cannot be read, or does not
    say the volume, the SHA-256 and the size of the ISO: without them
    there is nothing to check a disc against."""
    found = _read(path)
    missing = [name for name, value in (
        ("volume label", found.volume_label.strip()),
        ("ISO size", found.iso_size_bytes)) if not value]
    if missing:
        raise IsoSidecarError(f"{path} does not say the {' or the '.join(missing)}")
    return found


def read_sidecar(iso_path: Path) -> IsoSidecar | None:
    """What ``stage`` recorded of *iso_path*; None when no file is beside
    it (staged by an older LCSAS, or the ISO was copied alone).

    Raises :class:`IsoSidecarError` when the file is there but cannot be
    read: it was damaged on its way, so the ISO may be too.
    """
    path = sidecar_path(iso_path)
    return _read(path) if path.exists() else None


def _read(path: Path) -> IsoSidecar:
    """The ``.iso.staged`` file or burn receipt *path*, checked."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise IsoSidecarError(f"{path} cannot be read: {exc}") from exc
    if not isinstance(data, dict):
        raise IsoSidecarError(f"{path} is not a JSON object")
    text = {key: data.get(key, "") for key in
            ("volume_label", "session_id", "location", "iso_sha256",
             "media_type")}
    if text["session_id"] is None:  # a burn receipt with no session
        text["session_id"] = ""
    bad = [key for key, value in text.items() if not isinstance(value, str)]
    size = data.get("iso_size_bytes")
    if size is not None and (isinstance(size, bool) or not isinstance(size, int)):
        bad.append("iso_size_bytes")
    if "iso_sha256" not in bad and not _SHA256.fullmatch(text["iso_sha256"]):
        bad.append("iso_sha256")
    if bad:
        raise IsoSidecarError(f"{path} has an invalid {', '.join(bad)}")
    return IsoSidecar(iso_size_bytes=size, **text)
