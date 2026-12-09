"""Checks on a mastered volume ISO before its hash is recorded (#1098).

:meth:`BurnOrchestrator._master_volume` runs these between mastering the
ISO and giving it its final name:

- :func:`hash_image_and_extents` hashes the whole image (the hash that
  is recorded and that the burn's read-back must match) and, in the same
  read, each pack file inside it, so the packs can be checked against
  their IDs.  Staged packs are hardlinks to the live mirror, so a pack
  can change between ``stage_packs``' hash and xorriso's read.
"""

from __future__ import annotations

import hashlib
import logging
import queue
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path

from lcsas.exceptions import StagingError
from lcsas.utils.pack_layout import pack_dest_path

_logger = logging.getLogger(__name__)

# 1 MiB reads: few enough Python-level calls for a 100 GB image.
_READ_BYTES = 1 << 20
_PROGRESS_BYTES = 1 << 30


class IsoPackError(StagingError):
    """A pack file inside the mastered ISO is missing or does not hash to
    its pack ID (#1098)."""


def _shorts(ids: Sequence[str]) -> str:
    return ", ".join(i[:12] for i in ids[:5]) + ("..." if len(ids) > 5 else "")


def pack_extents_in_iso(
    listing: Mapping[str, Sequence[tuple[int, int]]],
    pack_ids: Sequence[str],
    label: str,
) -> dict[str, Sequence[tuple[int, int]]]:
    """Each pack's extents in the image, from the ISO's file *listing*.

    *listing* maps an ISO path (``/data/ab/ab12...``, the staging layout)
    to its extents.  Raises :class:`IsoPackError` when *pack_ids* is empty
    (a check of nothing must not pass) or a pack is not in the image.
    """
    if not pack_ids:
        raise IsoPackError(
            f"Volume {label}: no packs are recorded for it, so its ISO "
            f"cannot be checked. The volume was not staged."
        )
    found: dict[str, Sequence[tuple[int, int]]] = {}
    missing: list[str] = []
    for pack_id in pack_ids:
        extents = listing.get(pack_dest_path(Path("/data"), pack_id).as_posix())
        if extents:
            found[pack_id] = extents
        else:
            missing.append(pack_id)
    if missing:
        raise IsoPackError(
            f"Volume {label}: {len(missing)} of its {len(pack_ids)} pack(s) "
            f"are not in the mastered ISO: {_shorts(missing)}. The volume "
            f"was not staged.",
            recovery_hint="Run 'lcsas stage' again. If it happens again, "
                          "report it: the ISO did not get the staged files.",
        )
    return found


def check_pack_hashes(label: str, hashes: Mapping[str, str]) -> None:
    """Refuse an ISO whose pack files do not hash to their pack IDs.

    *hashes* maps each pack ID to the SHA-256 of its bytes read back out
    of the image.  A staged pack is a hardlink to the mirror's file, so a
    mismatch means the mirror's copy changed after ``stage_packs`` checked
    it and before xorriso read it.
    """
    bad = sorted(pack_id for pack_id, digest in hashes.items()
                 if digest != pack_id)
    if bad:
        raise IsoPackError(
            f"Volume {label}: {len(bad)} pack(s) in the mastered ISO do not "
            f"match their pack IDs: {_shorts(bad)}. A staged pack is "
            f"normally the mirror's own file (a hardlink), so the mirror's "
            f"copy changed after staging checked it, before the ISO was "
            f"mastered. The "
            f"volume was not staged and nothing of it can be burned.",
            recovery_hint=(
                "Make sure nothing writes to the mirror while staging (a "
                "backup, prune or sync), run 'rustic check --read-data' on "
                "the repository, then run 'lcsas stage' again."
            ),
        )


def hash_image_and_extents(
    path: Path,
    extents: Mapping[str, Sequence[tuple[int, int]]],
) -> tuple[str, dict[str, str]]:
    """SHA-256 of the whole file and of each ``extents`` entry, in one read.

    *extents* maps a name to its ``(byte offset, byte length)`` ranges in
    the file, hashed in the order given.  Returns ``(file sha256, {name:
    sha256})``.  A range past the end of the file is hashed as far as the
    file goes, so its hash is wrong, never missing.

    The whole-file hash runs in a second thread (hashlib releases the GIL
    on large updates), so on a machine with a spare core the range hashes
    add no time to the hash the stage records anyway.
    """
    segments = sorted(
        (offset, offset + length, name)
        for name, parts in extents.items()
        for offset, length in parts
        if length > 0
    )
    hashers = {name: hashlib.sha256() for name in extents}
    whole = hashlib.sha256()
    chunks: queue.Queue[bytes | None] = queue.Queue(maxsize=16)

    def _whole() -> None:
        while (chunk := chunks.get()) is not None:
            whole.update(chunk)

    worker = threading.Thread(target=_whole, daemon=True)
    worker.start()
    pos = 0
    first = 0  # segments before this one are fully hashed
    next_log = _PROGRESS_BYTES
    try:
        with open(path, "rb") as f:
            while chunk := f.read(_READ_BYTES):
                chunks.put(chunk)
                end = pos + len(chunk)
                view = memoryview(chunk)
                i = first
                while i < len(segments) and segments[i][0] < end:
                    start, stop, name = segments[i]
                    lo, hi = max(start, pos), min(stop, end)
                    if lo < hi:
                        hashers[name].update(view[lo - pos:hi - pos])
                    if stop > end:
                        break  # continues in the next chunk
                    i += 1
                    first = i
                pos = end
                if pos >= next_log:
                    _logger.info("Hashing %s: %.1f GB processed...",
                                 path.name, pos / 1e9)
                    next_log += _PROGRESS_BYTES
    finally:
        chunks.put(None)
        worker.join()
    return whole.hexdigest(), {n: h.hexdigest() for n, h in hashers.items()}
