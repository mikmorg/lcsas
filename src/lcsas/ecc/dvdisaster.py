"""Protocol and implementation for DVDisaster ECC operations."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import NoReturn, Protocol

from lcsas.exceptions import EccImageError, ToolError
from lcsas.utils.subprocess import SubprocessRunnerBase

_logger = logging.getLogger(__name__)

#: What ``dvdisaster -t`` prints (0.79, English) for an image that holds no
#: error-correction data: the name of the separate ECC file it looked for.
_NO_ECC_DATA = ".ecc: not present"

# Below this effective redundancy an RS03-augmented image carries too
# little parity to repair meaningful bit-rot, so we warn LOUDLY instead
# of burying it in an INFO line (issue #371).  RS03 augmented images
# cannot take a redundancy setting -- the padding to the next medium size
# IS the redundancy -- so a volume packed nearly to the medium ceiling
# ships with almost no protection.  The only remedy is to leave headroom
# (pack fewer packs per volume) or move up to a larger medium.
MIN_EFFECTIVE_REDUNDANCY_PCT: float = 5.0

#: An image that would get fewer parity roots than this (of 255) is padded
#: up to the next medium that still fits the disc (#1224).  30 is what a
#: full volume of every Blu-ray type gets (85% of the disc is data), so a
#: part-filled disc is never protected less than a full one.  It is no
#: floor to refuse at: a full volume is within a few MB of 29.
RS03_PAD_BELOW_ROOTS = 30


def _log_effective_redundancy(padded_size: int, iso_size: int) -> None:
    """Report post-augment effective redundancy; warn when it is thin."""
    effective_pct = (
        (padded_size - iso_size) / iso_size * 100 if iso_size else 0.0
    )
    if effective_pct < MIN_EFFECTIVE_REDUNDANCY_PCT:
        _logger.warning(
            "RS03 ECC: image padded to %s bytes but only %d of every 255 "
            "sectors are error correction, ~%.1f%% of the size of the "
            "data (below the %.0f%% floor) -- this disc has thin "
            "bit-rot protection. Pack fewer packs per volume to leave "
            "headroom below the medium size, or use a larger medium.",
            f"{padded_size:,}", rs03_roots(iso_size), effective_pct,
            MIN_EFFECTIVE_REDUNDANCY_PCT,
        )
    else:
        _logger.info(
            "RS03 ECC: image padded to %s bytes: %d of every 255 sectors are "
            "error correction (~%.0f%% of the size of the data)",
            f"{padded_size:,}", rs03_roots(iso_size), effective_pct,
        )


# RS03 augmented images cannot take a redundancy setting; dvdisaster pads
# the image up to a full medium and fills the slack with parity ("Setting
# the redundancy is not possible due to constraints in the format" — man
# dvdisaster, -n under "RS03 images").  These are the NOMINAL capacities of
# the media on that ladder; every production MediaType capacity is one of
# them (tests/unit/test_media_types.py).  The rung dvdisaster actually
# picks, and the exact augmented size, come from RS03_MEDIUM_SECTORS below.
RS03_MEDIUM_LADDER_BYTES: tuple[int, ...] = (
    737_280_000,        # CD (80 min)
    4_700_372_992,      # DVD single layer
    8_543_666_176,      # DVD9 dual layer
    25_025_314_816,     # BD 25 GB single layer
    50_050_629_632,     # BD 50 GB dual layer
    100_103_356_416,    # BDXL 100 GB triple layer
)

RS03_SECTOR_BYTES = 2048
_GF_FIELDMAX = 255
# CalcRS03Layout moves an image up a rung once the smaller medium would
# leave it fewer than 8 Reed-Solomon roots (8 parity layers of 255).
RS03_MIN_ROOTS = 8

# dvdisaster's own medium sizes in 2048-byte sectors (src/dvdisaster.h:
# CDR_SIZE, DVD_SL_SIZE, DVD_DL_SIZE, BD_SL_SIZE, BD_DL_SIZE,
# BDXL_TL_SIZE).  The BD sizes are the defect-management ones (the
# installed 0.79.10 has no other; later patch levels add
# --no-bdr-defect-management, never passed here), so a BD image is about
# 24.2 GB, not 25.0.  recovery/src/lcsas-ecc/rs03.c uses
# the same table.  BDXL_QL (quad layer) is left out: nothing LCSAS burns
# is that large.
RS03_MEDIUM_SECTORS: tuple[int, ...] = (
    359_424,            # CD
    2_295_104,          # DVD single layer
    4_171_712,          # DVD9 dual layer
    11_826_176,         # BD single layer
    23_652_352,         # BD dual layer
    47_305_728,         # BDXL triple layer
)


def _rs03_roots(data_sectors: int, medium_sectors: int) -> int:
    """dvdisaster's ``get_roots``: parity roots left on this medium."""
    per_layer = medium_sectors // _GF_FIELDMAX
    ndata = (data_sectors + 2 + per_layer - 1) // per_layer
    return _GF_FIELDMAX - ndata - 1


def _rs03_rung(data_sectors: int) -> int:
    """Index into RS03_MEDIUM_SECTORS of the medium dvdisaster picks."""
    for i, medium in enumerate(RS03_MEDIUM_SECTORS):
        if _rs03_roots(data_sectors, medium) >= RS03_MIN_ROOTS:
            return i
    raise ValueError(
        f"image of {data_sectors * RS03_SECTOR_BYTES:,} bytes is too large "
        f"for RS03 on the largest medium (BDXL 100 GB)"
    )


def _rs03_augmented_bytes_for_rung(rung: int) -> int:
    per_layer = RS03_MEDIUM_SECTORS[rung] // _GF_FIELDMAX
    return _GF_FIELDMAX * per_layer * RS03_SECTOR_BYTES


def smallest_fitting_medium_bytes(image_bytes: int) -> int:
    """Exact size of the RS03-augmented image of ``image_bytes`` bytes.

    Mirrors dvdisaster's ``CalcRS03Layout`` (augmented image): the image
    goes on the smallest medium of :data:`RS03_MEDIUM_SECTORS` that still
    leaves it at least 8 parity roots, and the result is rounded down to
    whole RS03 layers (255 x sectors-per-layer).  So an image just under a
    medium's size does NOT stay on that medium: past about 96.5% of it,
    dvdisaster moves up a rung.  Real output matches this to the byte
    (CD: 735,836,160; DVD: 4,700,160,000; tests/integration/
    test_ecc_repair.py).  The burn pre-flight budgets this size.

    Raises:
        ValueError: if the image is too large for any RS03 medium.
    """
    sectors = -(-image_bytes // RS03_SECTOR_BYTES)
    return _rs03_augmented_bytes_for_rung(_rs03_rung(sectors))


def rs03_roots(image_bytes: int) -> int:
    """Parity sectors in every group of 255 on the augmented image of an
    image of ``image_bytes`` bytes: how many of the 255 may be lost.

    Raises:
        ValueError: if the image is too large for any RS03 medium.
    """
    sectors = -(-image_bytes // RS03_SECTOR_BYTES)
    return _rs03_roots(sectors, RS03_MEDIUM_SECTORS[_rs03_rung(sectors)])


def rs03_redundancy_pct(image_bytes: int) -> float:
    """Effective RS03 redundancy, as logged after augmenting."""
    if image_bytes <= 0:
        raise ValueError("an empty image has no RS03 redundancy")
    padded = smallest_fitting_medium_bytes(image_bytes)
    return (padded - image_bytes) / image_bytes * 100


def rs03_pad_target_bytes(image_bytes: int, capacity_bytes: int) -> int | None:
    """Size to pad an ISO to so it gets at least the RS03 parity of a full
    Blu-ray volume (#732, #1224): :data:`RS03_PAD_BELOW_ROOTS` roots.

    A part-filled last volume can land just under a lower rung of the
    ladder (say 4.5 GB on a BD25 volume, just under the DVD rung) and get
    only 8 roots, about 4% parity.  Making the ISO a little bigger moves
    it up a rung, where the parity is large.  This returns:

    - ``image_bytes`` when the image already has the roots on a medium
      that fits ``capacity_bytes`` (no padding);
    - the smallest larger size that dvdisaster puts on the next rung up,
      when that rung's image still fits ``capacity_bytes``;
    - ``None`` when no padding helps: the image is thin on the highest
      rung that fits ``capacity_bytes``, or its rung does not fit at all.
      Padding is then not the answer; the redundancy check and the
      post-ECC size check decide.

    Padding goes to the next rung only, not straight to the medium's own
    rung: the parity there is already ample (at least 118 roots), and a
    full-medium pad would turn a tiny last volume into a 24 GB image for
    no real gain.

    Raises:
        ValueError: if the image is too large for any RS03 medium.
    """
    if image_bytes <= 0:
        return image_bytes      # nothing to pad; callers skip empty ISOs
    sectors = -(-image_bytes // RS03_SECTOR_BYTES)
    candidates = [sectors]
    rung = _rs03_rung(sectors)
    for lower in range(rung, len(RS03_MEDIUM_SECTORS) - 1):
        per_layer = RS03_MEDIUM_SECTORS[lower] // _GF_FIELDMAX
        # The fewest sectors that leave fewer than 8 roots on ``lower``,
        # so dvdisaster moves the image up to ``lower + 1``.
        candidates.append(
            (_GF_FIELDMAX - 1 - RS03_MIN_ROOTS) * per_layer - 1
        )
    for size_sectors in candidates:
        size = size_sectors * RS03_SECTOR_BYTES
        if smallest_fitting_medium_bytes(size) > capacity_bytes:
            return None
        if rs03_roots(size) >= RS03_PAD_BELOW_ROOTS:
            return image_bytes if size_sectors == sectors else size
    return None


def rs03_staged_image_bytes(iso_bytes: int, capacity_bytes: int) -> int:
    """Augmented size of a volume's ISO, after any padding (#732)."""
    target = rs03_pad_target_bytes(iso_bytes, capacity_bytes)
    return smallest_fitting_medium_bytes(target or iso_bytes)


#: #1318: the RS03 step is never stopped sooner than this (the fixed
#: limit it had).
AUGMENT_TIMEOUT_FLOOR_S = 7200
# The slowest machine the limit allows for.  Storage: the image is read
# and written to a full medium at 5 MB/s.  Encoding: every data byte
# goes into each parity root of its codeword, so the work is data bytes
# times roots, at 75 million of those a second.  Neither rate is
# measured (#1303 times a real volume): they are set so that a full
# 100 GB image gets over eight hours and the slowest part-full one over
# a day, several times what either is expected to need.
_AUGMENT_IO_BYTES_PER_S = 5_000_000
_AUGMENT_BYTE_ROOTS_PER_S = 75_000_000


def rs03_augment_timeout(image_bytes: int) -> int:
    """Seconds the RS03 step may take for an image of *image_bytes*
    before it is taken for hung and stopped (#1318).

    It was a fixed two hours.  RS03 work grows with the parity share: an
    image is padded to its medium and the padding is parity, so a
    part-full volume has many more roots than a full one, and each data
    byte is encoded into every one of them.  A volume of about 50 GB on
    a 100 GB medium (127 roots) is the slowest image there is, about
    eight times the work of a full one (8 roots).  So the limit comes
    from the layout dvdisaster will choose (:func:`_rs03_rung`,
    :func:`_rs03_roots`): the time to read and write the padded image,
    plus the time to encode data bytes times roots, both on a slow
    machine, and never less than :data:`AUGMENT_TIMEOUT_FLOOR_S`.  It is
    a guard against a hang, not an estimate: a full 100 GB image gets
    over eight hours, the worst part-full one over a day.
    """
    if image_bytes <= 0:
        return AUGMENT_TIMEOUT_FLOOR_S
    sectors = -(-image_bytes // RS03_SECTOR_BYTES)
    try:
        rung = _rs03_rung(sectors)
    except ValueError:
        return AUGMENT_TIMEOUT_FLOOR_S  # too large: the augment says so
    roots = _rs03_roots(sectors, RS03_MEDIUM_SECTORS[rung])
    seconds = (
        _rs03_augmented_bytes_for_rung(rung) / _AUGMENT_IO_BYTES_PER_S
        + image_bytes * roots / _AUGMENT_BYTE_ROOTS_PER_S
    )
    return max(AUGMENT_TIMEOUT_FLOOR_S, int(seconds))


#: A check or a repair of an image is never stopped sooner than this
#: (the fixed limit both had).
CHECK_TIMEOUT_FLOOR_S = 3600
# A repair also decodes: as slow against the read of the image as the
# slowest encode is (see the rates above).
_REPAIR_READS = 6


def rs03_check_timeout(image_bytes: int, *, repair: bool = False) -> int:
    """Seconds a check (or a *repair*) of an augmented image of
    *image_bytes* may take before it is taken for hung (#1226).

    It was a fixed hour, which a good 100 GB image can need: the whole
    image is read.  At the storage rate of :func:`rs03_augment_timeout`
    such a check gets over five hours, a repair more than a day.  A guard
    against a hang, not an estimate.
    """
    seconds = image_bytes / _AUGMENT_IO_BYTES_PER_S
    if repair:
        seconds *= _REPAIR_READS
    return max(CHECK_TIMEOUT_FLOOR_S, int(seconds))


def _duration_text(seconds: float) -> str:
    """A time span for the owner: ``3 h 05 min``, ``12 min`` or ``40 s``."""
    whole = int(seconds)
    if whole < 60:
        return f"{whole} s"
    hours, minutes = divmod(whole // 60, 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min"


def _log_augment_start(iso_path: Path, iso_size: int, timeout: int) -> float:
    """The one line before the RS03 step (#1318): nothing else is printed
    for the hours it can take.  Returns the time it started."""
    _logger.info(
        "Adding RS03 error correction to %s (%.1f GB of data): this can "
        "take hours, and nothing is printed until it is done. It is "
        "stopped as hung after %s.",
        iso_path.stem, iso_size / 1e9, _duration_text(timeout),
    )
    return time.monotonic()


def _augment_timed_out(
    iso_path: Path, exc: subprocess.TimeoutExpired,
) -> NoReturn:
    """Stop a stage whose RS03 step ran into its limit, and say what to
    do (#1318).  The limit is generous (:func:`rs03_augment_timeout`), so
    this is a hang or a machine far too slow, not a large image."""
    limit = _duration_text(float(exc.timeout))
    _logger.error(
        "dvdisaster timed out: it had not finished adding RS03 error correction "
        "to %s after %s, and was stopped. That limit is far above what an "
        "image of this size needs, so something held it up: look for "
        "another heavy job on this computer, a failing or very slow disk "
        "under the staging area, or too little memory. Then run the same "
        "'lcsas stage' again: it plans this volume again. If it stops "
        "here once more, report it with this message.",
        iso_path.stem, limit,
    )
    raise ToolError(
        f"dvdisaster timed out after {limit} during ECC augmentation of "
        f"{iso_path.stem}. The process was killed. Find what held it up "
        f"(another heavy job, a failing disk, too little memory), then "
        f"run the same 'lcsas stage' again."
    ) from exc


def _require_augment_space(iso_path: Path) -> int:
    """Pre-flight for ``augment_iso``.

    dvdisaster pads the image itself up to a full medium (#1228: no copy
    is made), so what it adds must fit, plus a 1 MiB margin.  A part-filled
    disc's image grows by far more than its own size (#485).

    Returns:
        The raw ISO size, for the caller's redundancy log line.

    Raises:
        OSError: too little free space, or the ISO fits no RS03 medium.
    """
    iso_size = iso_path.stat().st_size
    try:
        padded_size = smallest_fitting_medium_bytes(iso_size)
    except ValueError as exc:
        raise OSError(str(exc)) from exc
    needed = padded_size - iso_size + 1_048_576
    disk_free = shutil.disk_usage(iso_path.parent).free
    if disk_free < needed:
        raise OSError(
            f"Insufficient disk space to augment '{iso_path.name}': "
            f"{disk_free:,} bytes free, {needed:,} bytes needed to pad it "
            f"to the RS03 full-medium size."
        )
    return iso_size


class ECCRunner(Protocol):
    """Checks and repairs an image that carries RS03 error correction."""

    def verify_iso(self, iso_path: Path) -> bool: ...

    def repair_iso(self, iso_path: Path) -> bool: ...


class DVDisasterRunner(ECCRunner, Protocol):
    """An :class:`ECCRunner` that also adds the error correction."""

    def augment_iso(self, iso_path: Path) -> None: ...


class SubprocessDVDisasterRunner(SubprocessRunnerBase):
    """Real DVDisaster implementation using subprocess."""

    def __init__(
        self,
        dvdisaster_binary: str = "dvdisaster",
        tmpdir: Path | None = None,
    ) -> None:
        super().__init__(dvdisaster_binary, tmpdir)

    def augment_iso(
        self,
        iso_path: Path,
        timeout: int | None = None,
    ) -> None:
        """Augment an ISO image with RS03 error correction data.

        Works on *iso_path* itself: a failed or interrupted run leaves it
        half done, and the caller must throw it away.  ``stage`` gives it
        the unfinished working image, which it removes on any failure and
        gives its final name only afterwards (#665), so a copy would only
        cost the space and the writing of a whole disc (#1228).

        *timeout* defaults to :func:`rs03_augment_timeout` of the image
        (#1318).  No thread option is passed: dvdisaster runs as it does
        by default.

        RS03 augmented images take no redundancy setting: dvdisaster pads
        the image to the smallest fitting medium
        (:func:`smallest_fitting_medium_bytes`) and the padding is the
        parity.
        """
        if not iso_path.exists():
            raise FileNotFoundError(f"ISO file not found: {iso_path}")

        iso_size = _require_augment_space(iso_path)
        if timeout is None:
            timeout = rs03_augment_timeout(iso_size)

        started = _log_augment_start(iso_path, iso_size, timeout)
        # No -n: RS03 augmented images reject a redundancy setting and
        # pad to the smallest fitting medium (man dvdisaster).
        cmd = [
            self._binary,
            "-i", str(iso_path),
            "-mRS03",
            "-c",
        ]
        try:
            subprocess.run(
                cmd, capture_output=True, text=True, check=True,
                env=self._env(), timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            _augment_timed_out(iso_path, exc)
        except subprocess.CalledProcessError as exc:
            self._log_stderr("dvdisaster", exc)
            raise

        _logger.info("RS03 error correction added to %s in %s.",
                     iso_path.stem, _duration_text(time.monotonic() - started))
        padded_size = iso_path.stat().st_size
        _log_effective_redundancy(padded_size, iso_size)

    def verify_iso(
        self,
        iso_path: Path,
        timeout: int | None = None,
    ) -> bool:
        """Return True iff dvdisaster finds the image intact.

        ``dvdisaster -t`` exits 0 for an image with no error-correction
        data at all: it finds every sector readable and says "medium.ecc:
        not present".  That is no pass (#1216): EccImageError, as
        :class:`LcsasEccRunner` raises for its exit code 2.
        """
        if not iso_path.exists():
            raise FileNotFoundError(f"ISO file not found: {iso_path}")
        if timeout is None:
            timeout = rs03_check_timeout(iso_path.stat().st_size)
        cmd = [
            self._binary,
            "-i", str(iso_path),
            "-t",
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                # Its messages are translated: read them in English.
                env={**(self._env() or os.environ), "LC_ALL": "C",
                     "LANGUAGE": ""},
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            self._handle_timeout("dvdisaster", "ECC verification", exc)
        if _NO_ECC_DATA in result.stdout:
            raise EccImageError(
                f"{iso_path.name} has no error-correction data (or its "
                f"header is damaged)."
            )
        return result.returncode == 0

    def repair_iso(
        self,
        iso_path: Path,
        timeout: int | None = None,
    ) -> bool:
        """Attempt to repair a damaged ISO using its embedded ECC data.

        Returns True iff the image is intact *after* the repair attempt.

        dvdisaster's ``-f`` exits NONZERO (observed: 1) even when it
        SUCCESSFULLY corrects errors — its exit code conflates "corrected
        some errors" with "failed to correct", so it is not a reliable
        success signal (issue #305).  Rather than reverse-engineer an
        undocumented, version-specific exit-code matrix, we measure the
        outcome directly: ``-f`` fixes the image in place, then we re-run
        verification and return whether the image now passes.  This is
        version-independent and answers the only question a caller cares
        about — is the disc good now?  An image with no error-correction
        data is an EccImageError, from that verification (#1216).
        """
        if not iso_path.exists():
            raise FileNotFoundError(f"ISO file not found: {iso_path}")
        if timeout is None:
            timeout = rs03_check_timeout(
                iso_path.stat().st_size, repair=True)
        cmd = [
            self._binary,
            "-i", str(iso_path),
            "-f",
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                env=self._env(), timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            self._handle_timeout("dvdisaster", "ECC repair", exc)
        if result.returncode != 0:
            _logger.info(
                "dvdisaster -f exited %d for %s; confirming outcome via verify",
                result.returncode, iso_path.name,
            )
        # Ground truth: the repair succeeded iff the image now verifies clean.
        # (-f fixes in place, so this re-reads the same file -f just wrote.)
        return self.verify_iso(iso_path, timeout=timeout)


class LcsasEccRunner(SubprocessRunnerBase):
    """In-house RS03 verify/repair via the bundled ``lcsas-ecc`` binary.

    An :class:`ECCRunner`, so ``lcsas verify`` can check an ISO image on a
    computer with no dvdisaster: the same C89 RS03 codec that ships on the
    META disc (FMT-01).  It reads and repairs any dvdisaster RS03 image.
    ``lcsas-ecc augment`` also makes one, which dvdisaster reads and
    repairs in turn (tests/integration/test_ecc_repair.py), but no lcsas
    command uses it: staging production media needs dvdisaster (#1098).

    ``lcsas-ecc`` exit-code contract (see recovery/src/lcsas-ecc/main.c):
      0  success (verify: no damage; fix: succeeded / no repair needed)
      1  damage found (verify) / damage remains (fix: every position it
         could repair and check against the CRCs is written, the rest are
         left as they were; with none, nothing is written, #1188)
      2  no RS03 ECC header (not an augmented image)
      3  usage / I/O / structural error; fix: a repaired copy that
         does not verify where it was repaired (nothing written)
    """

    def __init__(
        self,
        ecc_binary: str = "lcsas-ecc",
        tmpdir: Path | None = None,
    ) -> None:
        super().__init__(ecc_binary, tmpdir)

    def verify_iso(
        self,
        iso_path: Path,
        timeout: int | None = None,
    ) -> bool:
        """Return True iff the image's RS03 data sectors verify clean.

        A missing ECC header (exit 2) or any structural/I/O error (exit 3)
        is surfaced as a failure with a clear exception, never silently
        reported as "intact" — silent success on an unreadable image would
        defeat the disc-integrity guard.
        """
        if not iso_path.exists():
            raise FileNotFoundError(f"ISO file not found: {iso_path}")
        if timeout is None:
            timeout = rs03_check_timeout(iso_path.stat().st_size)
        cmd = [self._binary, "verify", str(iso_path)]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                env=self._env(), timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            self._handle_timeout("lcsas-ecc", "ECC verification", exc)
        if result.returncode in (0, 1):
            return result.returncode == 0
        self._raise_for_ecc_error("verify", iso_path, result)

    def repair_iso(
        self,
        iso_path: Path,
        timeout: int | None = None,
    ) -> bool:
        """Repair the image in place using its embedded RS03 parity.

        Returns True iff the image is intact after the repair attempt.
        ``lcsas-ecc fix`` exits 0 only when every damaged codeword
        position was rebuilt and checked against the CRCs on the disc, and
        the copy verifies clean, so its exit code is an authoritative
        success signal — unlike dvdisaster ``-f`` we do not need a
        re-verify round trip.  Where it cannot repair or check some
        positions it still writes the ones it can (#1188) and exits 1: the
        image may be better than before, but is not intact, so this
        returns False.
        """
        if not iso_path.exists():
            raise FileNotFoundError(f"ISO file not found: {iso_path}")
        if timeout is None:
            timeout = rs03_check_timeout(
                iso_path.stat().st_size, repair=True)
        cmd = [self._binary, "fix", str(iso_path)]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                env=self._env(), timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            self._handle_timeout("lcsas-ecc", "ECC repair", exc)
        if result.returncode in (0, 1):
            if result.returncode != 0:
                _logger.info(
                    "lcsas-ecc fix could not fully repair %s "
                    "(damage exceeds RS03 capacity, or cannot be checked, "
                    "in places; what it could repair and check is written)",
                    iso_path.name,
                )
            return result.returncode == 0
        self._raise_for_ecc_error("fix", iso_path, result)

    @staticmethod
    def _raise_for_ecc_error(
        op: str,
        iso_path: Path,
        result: subprocess.CompletedProcess[str],
    ) -> NoReturn:
        """Translate a non-{0,1} lcsas-ecc exit into a loud RuntimeError.

        Only exit 2 blames the image.  Exit 3 is also out of memory or an
        I/O error, and a killed process ends up here too (#1221 review)."""
        # Without its progress lines ("lcsas-ecc: checking: 12 %", #1219).
        stderr = "\n".join(
            line for line in (result.stderr or "").splitlines()
            if not line.endswith(" %")
        ).strip()
        error: type[ToolError] = ToolError
        if result.returncode == 2:
            error = EccImageError
            detail = "no RS03 ECC header (not an augmented image)"
        else:
            detail = stderr or "structural or I/O error"
        raise error(
            f"lcsas-ecc {op} failed on '{iso_path.name}' "
            f"(exit {result.returncode}): {detail}"
        )


def select_ecc_runner(tmpdir: Path | None = None) -> ECCRunner | None:
    """Pick the tool that checks an owner's ISO image (FMT-01).

    1. The real ``dvdisaster`` when it is on ``PATH``: the tool that wrote
       the parity.
    2. Otherwise the in-house ``lcsas-ecc``, the C89 RS03 codec that ships
       on the META disc, so that checking a disc's parity does not depend
       on an abandoned, externally installed tool.
    3. ``None`` when neither is there: the caller says so.

    Staging does not use this selection (#1098): the stage, burn, session
    and consolidate commands always build a
    :class:`SubprocessDVDisasterRunner`, the stage's tool pre-flight
    requires dvdisaster (``DVDISASTER_MIN_VERSION``, #731), and the RS03
    data on every production disc comes from it.  ``lcsas-ecc augment`` is
    left slow for that reason: only checking and repairing must be fast on
    an heir's computer.
    """
    if shutil.which("dvdisaster") is not None:
        return SubprocessDVDisasterRunner(tmpdir=tmpdir)
    if shutil.which("lcsas-ecc") is not None:
        return LcsasEccRunner(tmpdir=tmpdir)
    return None
