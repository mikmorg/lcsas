"""Protocol and implementation for Xorriso ISO creation and burning."""

from __future__ import annotations

import collections
import logging
import os
import re
import subprocess
import threading
import time
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from lcsas.config.media import ISO_MAX_FILE_BYTES
from lcsas.exceptions import StagingError, ToolError
from lcsas.utils.subprocess import SubprocessRunnerBase

_logger = logging.getLogger(__name__)


class MediaStatus(StrEnum):
    """State of the optical medium loaded in a drive (FUP-01).

    Distinguishes "safe to burn onto" (``blank``/``appendable``) from
    "already carries data" (``closed``) so a multi-disc burn session refuses
    to overwrite the disc just burned instead of failing mid-burn.
    ``unknown`` covers drives whose -toc output we cannot classify — the
    caller warns and proceeds rather than bricking an odd drive.
    """

    BLANK = "blank"
    APPENDABLE = "appendable"
    CLOSED = "closed"
    NO_MEDIA = "no_media"
    UNKNOWN = "unknown"


class OversizeFileError(StagingError):
    """A file in the staging tree is too large to store single-extent in ISO 9660.

    ISO 9660 Level 3 splits a >4 GiB file across multiple extents, which
    Windows' built-in CDFS mount silently truncates.  Rather than burn a disc
    that the statistically most-likely heir platform cannot read, mastering is
    refused.
    """


def _translate_burn_error(stderr: str, device: str) -> None:
    """Log a human-readable explanation for common xorriso burn failures.

    Called when ``burn_iso`` raises CalledProcessError so the owner gets
    an actionable message before the raw exception propagates.
    """
    low = stderr.lower()
    if "no medium found" in low or "no disc" in low:
        _logger.error(
            "No disc found in drive %s. Insert a blank writable disc and retry.",
            device,
        )
    elif "permission denied" in low or "no read access" in low or "cannot open" in low:
        _logger.error(
            "Permission denied accessing %s. "
            "Add your user to the 'cdrom' group or run with elevated privileges.",
            device,
        )
    elif "device or resource busy" in low or "busy" in low:
        _logger.error(
            "Device %s is busy. Close any other applications using the drive.",
            device,
        )
    elif "input/output error" in low or "i/o error" in low:
        _logger.error(
            "I/O error on %s. The disc may be defective — try a different disc.",
            device,
        )
    elif "medium not present" in low or "not inserted" in low:
        _logger.error(
            "Drive %s reports no disc present. Insert a disc and retry.",
            device,
        )


# xorriso's default padding under ``-as mkisofs`` (its ``-pad`` option):
# 300 KiB of zeros, counted as part of the ISO volume.
XORRISO_DEFAULT_PADDING_BYTES = 300 * 1024


#: The slowest drive the burn and read-back timeouts allow for: 2x BD,
#: 9 MB/s (#1081).
SLOWEST_DRIVE_BYTES_PER_S = 9_000_000

#: A disc of unknown size is timed as the largest supported medium
#: (BDXL / M-DISC 100 GB), never as a small one.
_LARGEST_DISC_BYTES = 100_103_356_416


def optical_timeout(size_bytes: int | None, floor: int) -> int:
    """Seconds one whole-disc pass (a burn, or a full read) may take (#1081).

    A fixed limit failed good discs: one hour of ``-check_media`` needs
    about 6x BD speed for a BDXL disc, and a timeout there rolled a good,
    closed disc back to "never burned".  Twice the time at 2x BD speed
    (9 MB/s), plus 15 minutes for spin-up, lead-in and closing, and never
    less than *floor*.  An unknown size is timed as the largest medium.
    """
    size = size_bytes if size_bytes and size_bytes > 0 else _LARGEST_DISC_BYTES
    return max(floor, int(2 * size / SLOWEST_DRIVE_BYTES_PER_S) + 900)


#: The shortest time limit for mastering one ISO.
ISO_TIMEOUT_FLOOR_S = 7200

ISO_SECTOR_BYTES = 2048

# One line of ``-exec report_lba``:
#   File data lba:  0 ,       33 ,        3 ,     5000 , '/data/ab/ab12...'
# extent index, start sector, sectors, bytes, path (single-quoted).
_REPORT_LBA_LINE = re.compile(
    r"^File data lba:\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,"
    r"\s*'(.*)'\s*$"
)


def parse_report_lba(output: str) -> dict[str, list[tuple[int, int]]]:
    """Parse ``xorriso -exec report_lba`` output (#1098).

    Returns ``{iso path: [(byte offset, byte length), ...]}`` with each
    file's extents in extent-index order.  Lines in any other shape (the
    ``Report layout`` header, notes) are skipped: a caller that expects a
    file and does not find it treats it as missing, so a format change
    fails loudly rather than passing.
    """
    found: dict[str, list[tuple[int, int, int]]] = {}
    for line in output.splitlines():
        m = _REPORT_LBA_LINE.match(line.strip())
        if m is None:
            continue
        xt, lba, _blocks, size = (int(m.group(i)) for i in range(1, 5))
        found.setdefault(m.group(5), []).append(
            (xt, lba * ISO_SECTOR_BYTES, size))
    return {
        path: [(offset, size) for _, offset, size in sorted(extents)]
        for path, extents in found.items()
    }


# "N of M MB written": xorriso's own UPDATE lines and cdrecord's
# "Track 01: N of M MB written" pacifier.
_BURN_PROGRESS = re.compile(r"(\d+)\s+of\s+(\d+)\s+MB written")
# xorriso's line for a step it cannot measure, once a second: "xorriso :
# UPDATE : Closing track/session. Working since 12 seconds".
_WAITING_LINE = re.compile(r"^(.*?)\s*Working since \d+ seconds?")
#: The least time between two such lines of one step (#1303).
_WAITING_INTERVAL_S = 10.0
# Lines of output kept for the error message of a failed run.
_KEEP_LINES = 200


def _run_streaming(
    cmd: list[str],
    *,
    env: dict[str, str] | None,
    timeout: float,
    label: str,
    progress_interval: float,
) -> tuple[int, str]:
    """Run *cmd*, logging its output while it runs (#1098).

    stderr goes into stdout, read as text lines (a pacifier ending in
    ``\r`` is a line too).  A progress line ("N of M MB written") is
    logged at most every *progress_interval* seconds, the first at once.
    A "Working since N seconds" line is logged at most every
    :data:`_WAITING_INTERVAL_S` seconds, the first of each step at once
    (#1303: closing a disc printed hundreds).  Any other line is logged
    as it comes.  Returns ``(exit status, the
    last lines)``.  On a timeout the process is killed and
    ``subprocess.TimeoutExpired`` raised; on any other exception
    (Ctrl-C) it is killed too, as ``subprocess.run`` does.
    """
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace", env=env,
    )
    tail: collections.deque[str] = collections.deque(maxlen=_KEEP_LINES)
    start = time.monotonic()
    last_progress = [float("-inf")]
    last_waiting: dict[str, float] = {}

    def _pump() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            tail.append(line)
            waiting = _WAITING_LINE.match(line)
            if waiting is not None:
                now = time.monotonic()
                step = waiting.group(1)
                if (now - last_waiting.get(step, float("-inf"))
                        >= _WAITING_INTERVAL_S):
                    last_waiting[step] = now
                    _logger.info("  xorriso: %s", line)
                continue
            m = _BURN_PROGRESS.search(line)
            if m is None:
                _logger.info("  xorriso: %s", line)
                continue
            now = time.monotonic()
            if now - last_progress[0] < progress_interval:
                continue
            last_progress[0] = now
            done, total = int(m.group(1)), int(m.group(2))
            pct = done * 100 // total if total else 0
            _logger.info("%s: %d of %d MB written (%d%%), %ds elapsed",
                         label, done, total, pct, int(now - start))

    reader = threading.Thread(target=_pump, daemon=True)
    reader.start()
    try:
        returncode = proc.wait(timeout=timeout)
    except BaseException:
        proc.kill()
        proc.wait()
        reader.join(timeout=5)
        raise
    reader.join(timeout=5)
    return returncode, "\n".join(tail)


class XorrisoRunner(Protocol):
    """Abstract interface for ISO mastering and burning."""

    def create_iso(
        self,
        source_dir: Path,
        output_iso: Path,
        volume_label: str,
        timeout: int | None = None,
        expected_bytes: int = 0,
        progress_interval: int = 30,
        padding_bytes: int | None = None,
    ) -> Path: ...

    def burn_iso(
        self,
        iso_path: Path,
        device: str = "/dev/sr0",
    ) -> None: ...

    def verify_disc(
        self,
        device: str = "/dev/sr0",
    ) -> bool: ...

    def read_disc_volume_id(
        self,
        device: str = "/dev/sr0",
    ) -> str: ...

    def media_status(
        self,
        device: str = "/dev/sr0",
    ) -> MediaStatus: ...


class SubprocessXorrisoRunner(SubprocessRunnerBase):
    """Real Xorriso implementation using subprocess."""

    def __init__(
        self,
        xorriso_binary: str = "xorriso",
        tmpdir: Path | None = None,
    ) -> None:
        super().__init__(xorriso_binary, tmpdir)

    def _assert_no_multiextent_files(self, source_dir: Path) -> None:
        """Refuse to master a tree containing a >4 GiB file.

        Such a file becomes multi-extent under ISO 9660 Level 3 and is
        silently truncated by Windows' native CDFS mount.  Called before any
        xorriso process is spawned so the failure is loud and local.
        """
        offenders = [
            (p, size)
            for p in source_dir.rglob("*")
            if p.is_file() and (size := p.stat().st_size) > ISO_MAX_FILE_BYTES
        ]
        if offenders:
            detail = "; ".join(
                f"'{p.relative_to(source_dir)}' is {size:,} bytes"
                for p, size in offenders
            )
            raise OversizeFileError(
                f"{detail} (> 4 GiB - 2 KiB). ISO 9660 would store it "
                f"multi-extent, which Windows' native mount silently truncates. "
                f"Refusing to master. Split the file or reduce rustic pack size."
            )

    def create_iso(
        self,
        source_dir: Path,
        output_iso: Path,
        volume_label: str,
        timeout: int | None = None,
        expected_bytes: int = 0,
        progress_interval: int = 30,
        padding_bytes: int | None = None,
    ) -> Path:
        """Create an ISO 9660 image with Rock Ridge and Joliet extensions.

        ``padding_bytes`` sets the zero padding at the end of the image
        (xorriso ``-padding``), in place of the default
        :data:`XORRISO_DEFAULT_PADDING_BYTES`.  Under ``-as mkisofs`` the
        padding is part of the ISO volume, so the volume size in the
        primary volume descriptor grows with it.  That matters for RS03:
        dvdisaster looks for its ECC header right after the volume, so
        zeros simply appended to the file would hide the header (#732).

        Writes to a temporary ``.iso.tmp`` file first, then renames to
        the final path on success.  If the subprocess fails the partial
        temp file is removed.

        Logs progress every *progress_interval* seconds by monitoring the
        growing temp-file size against *expected_bytes* (if provided).
        """
        if not source_dir.is_dir():
            raise FileNotFoundError(f"Source directory not found: {source_dir}")
        self._assert_no_multiextent_files(source_dir)
        tmp_iso = output_iso.with_suffix(".iso.tmp")
        cmd = [
            self._binary,
            "-as", "mkisofs",
            "-r",                    # Rock Ridge (POSIX permissions)
            "-J",                    # Joliet (Windows compat)
            "-joliet-long",          # Long Joliet names
            "-iso-level", "3",       # Support files > 4 GB
            "-V", volume_label,      # Volume label
            "-o", str(tmp_iso),      # Temp output ISO file
            str(source_dir),         # Source directory
        ]
        if padding_bytes is not None:
            # After "--" (end of mkisofs emulation); placed before
            # "-as mkisofs" it is overridden by the emulation's -pad.
            cmd += ["--", "-padding", str(padding_bytes)]

        # A fixed two hours needed 14 MB/s for a 100 GB image.
        limit = timeout if timeout is not None else (
            optical_timeout(expected_bytes, ISO_TIMEOUT_FLOOR_S)
            if expected_bytes > 0 else ISO_TIMEOUT_FLOOR_S)
        stop_event = threading.Event()

        def _log_progress() -> None:
            start = time.monotonic()
            while not stop_event.wait(timeout=progress_interval):
                elapsed = int(time.monotonic() - start)
                written = tmp_iso.stat().st_size if tmp_iso.exists() else 0
                written_mb = written // (1024 * 1024)
                if expected_bytes > 0:
                    pct = min(100, written * 100 // expected_bytes)
                    expected_mb = expected_bytes // (1024 * 1024)
                    _logger.info(
                        "xorriso ISO creation: %d MB / %d MB (%d%%) — %ds elapsed",
                        written_mb, expected_mb, pct, elapsed,
                    )
                else:
                    _logger.info(
                        "xorriso ISO creation: %d MB written — %ds elapsed",
                        written_mb, elapsed,
                    )

        progress_thread = threading.Thread(target=_log_progress, daemon=True)
        progress_thread.start()

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=self._env(),
            )
            try:
                stdout, stderr = proc.communicate(timeout=limit)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                proc.communicate()
                raise subprocess.TimeoutExpired(cmd, limit) from exc
            finally:
                stop_event.set()
                progress_thread.join(timeout=2)

            if proc.returncode != 0:
                for line in stderr.strip().splitlines():
                    _logger.error("  xorriso: %s", line)
                if tmp_iso.exists():
                    tmp_iso.unlink()
                raise subprocess.CalledProcessError(proc.returncode, cmd, stdout, stderr)

            os.rename(tmp_iso, output_iso)
        except subprocess.TimeoutExpired as exc:
            if tmp_iso.exists():
                tmp_iso.unlink()
            self._handle_timeout("xorriso", "ISO creation", exc)
        except subprocess.CalledProcessError:
            if tmp_iso.exists():
                tmp_iso.unlink()
            raise
        except Exception:
            stop_event.set()
            if tmp_iso.exists():
                tmp_iso.unlink()
            raise
        return output_iso

    def file_extents(
        self,
        iso_path: Path,
        iso_dir: str = "/data",
        timeout: int = 600,
    ) -> dict[str, list[tuple[int, int]]]:
        """Where each file under *iso_dir* lies inside the image (#1098).

        One ``xorriso -find <iso_dir> -type f -exec report_lba`` run: it
        reads only the image's directory tree, not file data.  Returns
        ``{iso path: [(byte offset, byte length), ...]}``, the extents in
        order (a single one for every file LCSAS masters: larger files
        are refused, :class:`OversizeFileError`).  The caller reads the
        bytes out of the image itself.

        Raises:
            RuntimeError: xorriso failed, timed out or is missing.
        """
        cmd = [
            self._binary,
            "-indev", str(iso_path),
            "-find", iso_dir, "-type", "f",
            "-exec", "report_lba", "--",
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                env=self._env(), timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            self._handle_timeout("xorriso", "listing the ISO's files", exc)
        except FileNotFoundError:
            raise ToolError(
                f"Required tool '{self._binary}' not found on PATH."
            ) from None
        if result.returncode != 0:
            tail = " ".join((result.stderr or "").strip().splitlines()[-3:])
            raise ToolError(
                f"xorriso could not list the files of {iso_path.name} "
                f"(exit {result.returncode}): {tail}"
            )
        return parse_report_lba(result.stdout or "")

    def burn_iso(
        self,
        iso_path: Path,
        device: str = "/dev/sr0",
        timeout: int | None = None,
        progress_interval: int = 30,
    ) -> None:
        """Burn an ISO image to optical media using DAO mode.

        *timeout* defaults to :func:`optical_timeout` of the image's size,
        at least the four hours it used to be (#1081).

        xorriso's output is shown as it comes (#1098), not captured
        silently for the hours a burn takes: its "N of M MB written"
        lines every *progress_interval* seconds, other lines as they come
        (:func:`_run_streaming`).  On failure the last lines are the
        error's ``stderr``.
        """
        if not iso_path.is_file():
            raise FileNotFoundError(f"ISO file not found: {iso_path}")
        if timeout is None:
            timeout = optical_timeout(iso_path.stat().st_size, 14400)
        cmd = [
            self._binary,
            "-as", "cdrecord",
            "-v",
            f"dev={device}",
            "-dao",
            "fs=64m",
            str(iso_path),
        ]
        try:
            returncode, tail = _run_streaming(
                cmd, env=self._env(), timeout=timeout,
                label=f"Burning {iso_path.name} to {device}",
                progress_interval=progress_interval,
            )
            if returncode != 0:
                raise subprocess.CalledProcessError(
                    returncode, cmd, output=tail, stderr=tail)
        except subprocess.TimeoutExpired as exc:
            self._handle_timeout("xorriso", f"burning to {device}", exc)
        except subprocess.CalledProcessError as exc:
            self._log_stderr("xorriso", exc)
            _translate_burn_error(exc.stderr or "", device)
            raise
        except FileNotFoundError:
            raise ToolError(
                f"Required tool '{self._binary}' not found on PATH. "
                f"Install xorriso before burning."
            ) from None

    def verify_disc(
        self,
        device: str = "/dev/sr0",
        timeout: int | None = None,
        size_bytes: int | None = None,
    ) -> bool:
        """Check that every block of the disc in *device* reads
        (``xorriso -check_media``).

        Only a disc with no recorded ISO hash relies on this: where a hash
        is on record, the SHA-256 read-back of every byte of the image
        (``read_device_sha256``) proves readability and more, and the
        callers skip this second full pass (#1081).  *timeout* defaults to
        :func:`optical_timeout` of *size_bytes* (the largest medium when
        unknown), at least an hour.
        """
        if timeout is None:
            timeout = optical_timeout(size_bytes, 3600)
        cmd = [
            self._binary,
            "-indev", device,
            "-check_media",
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                env=self._env(), timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            self._handle_timeout("xorriso", f"disc verification of {device}", exc)
        return result.returncode == 0

    def read_disc_volume_id(
        self,
        device: str = "/dev/sr0",
        timeout: int = 300,
    ) -> str:
        """Read the ISO 9660 PVD Volume ID from the disc in *device*.

        The Volume ID is written at mastering time (``-V <label>`` in
        :meth:`create_iso`), so it is the disc's machine-readable
        identity — verification compares it against the catalog label
        to catch the wrong-disc-in-drive case (FMA-03).

        Returns ``''`` on any failure (no disc, unreadable PVD, missing
        binary, timeout): an unknown identity must never match a label.
        """
        cmd = [
            self._binary,
            "-indev", device,
            "-pvd_info",
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                env=self._env(), timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError):
            return ""
        if result.returncode != 0:
            return ""
        for line in result.stdout.splitlines():
            # xorriso -pvd_info format: "Volume id    : 'LABEL'"
            stripped = line.strip()
            if stripped.lower().startswith("volume id") and ":" in stripped:
                value = stripped.split(":", 1)[1].strip()
                if value.startswith("'") and value.endswith("'") and len(value) >= 2:
                    return value[1:-1]
                return value
        return ""

    def media_status(
        self,
        device: str = "/dev/sr0",
        timeout: int = 300,
    ) -> MediaStatus:
        """Classify the medium in *device* before a burn (FUP-01).

        Parses ``xorriso -outdev <device> -toc``.  A ``closed`` disc
        already carries finalized data and must not be burned onto; a
        ``blank`` or ``appendable`` disc is safe.  Anything we cannot
        classify returns :attr:`MediaStatus.UNKNOWN` — the caller warns
        and proceeds rather than bricking an odd drive.

        Returns :attr:`MediaStatus.UNKNOWN` on any failure to spawn the
        binary or on timeout: an unrecognised drive must never block a
        burn outright.
        """
        cmd = [
            self._binary,
            "-outdev", device,
            "-toc",
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                env=self._env(), timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError):
            return MediaStatus.UNKNOWN
        return self._classify_toc(
            (result.stdout or "") + "\n" + (result.stderr or "")
        )

    @staticmethod
    def _classify_toc(output: str) -> MediaStatus:
        """Map xorriso -toc output to a :class:`MediaStatus`.

        xorriso reports the medium state on a ``Media status :`` line
        (``is blank`` / ``is written`` / ``is closed`` / ``is
        appendable``) and the absence of media as ``No media present`` or
        ``Media current: is not present``.
        """
        low = output.lower()
        if (
            "no media" in low
            or "is not present" in low
            or "no medium" in low
            or "medium not present" in low
        ):
            return MediaStatus.NO_MEDIA
        if "is blank" in low:
            return MediaStatus.BLANK
        if "is appendable" in low:
            return MediaStatus.APPENDABLE
        if "is closed" in low or "is written" in low:
            return MediaStatus.CLOSED
        return MediaStatus.UNKNOWN
