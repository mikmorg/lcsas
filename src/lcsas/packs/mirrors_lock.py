"""The mirrors lock: a backup job and LCSAS take turns at the mirrors.

LCSAS does not run backups: the owner's backup job runs rustic, often at
night and unattended.  rustic takes no lock, so a scan could register a
pack the job had not finished writing, and a prune could delete an index
file a running stage still needs.  ``flock`` on one file keeps them apart:

- the job holds it **exclusively** while rustic writes:
  ``flock <catalog>.mirrors.lock rustic backup ...``;
- ``scan``, ``stage`` and ``consolidate --execute`` hold it **shared**
  while they read the mirrors, so they never wait for each other here.

It is not the catalog lock (``<catalog>.lock``): a backup of hours must
not keep a burn or a receipt import waiting.  A command that needs both
takes this one first, and the job takes only this one, so no two can
wait for each other.

A job that takes no lock works as before: ``stage`` still refuses an
index that changes under it (#1177).
"""
from __future__ import annotations

import fcntl
import os
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from lcsas.exceptions import CatalogError, MirrorsLockTimeout


def mirrors_lock_path(catalog: Path | str) -> Path:
    """The lock file of the mirrors whose packs *catalog* records."""
    return Path(f"{catalog}.mirrors.lock")


@contextmanager
def reading_mirrors(
    catalog: Path | str, *, timeout: float | None = None,
) -> Generator[None, None, None]:
    """Hold the mirrors lock shared: no backup job that takes it writes.

    Waits while a job holds it, and says so once.  *timeout* is in
    seconds; None waits for as long as it takes.  On expiry
    :class:`~lcsas.exceptions.MirrorsLockTimeout` is raised.
    """
    path = mirrors_lock_path(catalog)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Read-only is enough for a shared flock, and opens a lock file
        # that a job running as root made first.
        fd = os.open(path, os.O_RDONLY | os.O_CREAT, 0o644)
    except PermissionError as exc:
        raise CatalogError(
            f"The mirrors lock {path} cannot be opened: {exc.strerror}.",
            recovery_hint=(
                "The backup job and LCSAS both open this file. Make it "
                f"readable for the user who runs LCSAS: chmod a+r {path}"
            ),
        ) from exc
    try:
        _wait_shared(fd, path, timeout)
        yield
    finally:
        # Closing the only descriptor of this open file drops the lock.
        os.close(fd)


def _wait_shared(fd: int, path: Path, timeout: float | None) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return
    except BlockingIOError:
        pass
    print(
        f"Waiting for the mirrors lock {path}: a backup or a prune is "
        "writing to the mirrors.\n"
        "Ctrl-C safely cancels THIS command. (A backup job that runs this "
        "command while it holds the lock itself waits for ever: let it "
        "release the lock first.)",
        file=sys.stderr,
        flush=True,
    )
    if timeout is None:
        fcntl.flock(fd, fcntl.LOCK_SH)
        return
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise MirrorsLockTimeout(
                    f"Timed out after {timeout:g}s waiting for the mirrors "
                    f"lock {path}: a backup or a prune is writing to the "
                    "mirrors. Nothing was changed."
                ) from None
            time.sleep(0.1)
