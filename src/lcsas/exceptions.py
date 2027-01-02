"""LCSAS exception hierarchy.

All errors meant for the owner inherit from ``LcsasError`` so the CLI can catch them
cleanly and print a friendly message without a traceback, reserving full
tracebacks for unexpected internal errors only.
"""

from __future__ import annotations


class LcsasError(Exception):
    """Base class for all LCSAS operational errors.

    Carries an optional *recovery_hint* that the CLI prints after the
    error message to guide the owner towards resolution.
    """

    def __init__(self, message: str, recovery_hint: str = "") -> None:
        super().__init__(message)
        self.recovery_hint = recovery_hint


class ConfigError(LcsasError):
    """Configuration is invalid or incomplete."""


class BinaryError(LcsasError):
    """A required external binary is missing or too old."""


class ToolError(BinaryError, RuntimeError):
    """An external tool is missing, timed out or could not do its work.

    A RuntimeError too, as these were raised before."""


class EccImageError(ToolError):
    """An ISO image has no RS03 error-correction data: the image is at
    fault, not the tool."""


class BurnError(LcsasError):
    """An error occurred during the burn pipeline."""


class RestoreError(LcsasError):
    """An error occurred during restore planning or execution."""


class CatalogError(LcsasError):
    """Catalog validation or rebuild failed."""


class CatalogUnreadableError(CatalogError, RuntimeError):
    """The catalog file is there but is not a readable SQLite catalog
    (#968): damaged, or some other file.  A RuntimeError too, as the
    integrity check raised before."""


class InputError(LcsasError, ValueError):
    """A value the owner typed is not usable, or names nothing (#968).

    A ValueError too, so the callers that already catch ValueError keep
    doing so; ``main()`` words the rest instead of "Unexpected error".
    """


class UsageError(InputError):
    """A command line that is wrong whatever the archive holds: options
    that do not go together, one that is missing, or a value out of range
    (#1221).  ``main()`` exits 2 for it, as argparse does for an unknown
    option; every other refusal exits 1."""


class DeprecationRefusedError(LcsasError, ValueError):
    """A volume is not deprecated, with the one-line reason for the owner
    (``consolidate --deprecate``, #905, #1178, #1179).

    A ValueError too, as the status graph's refusals were, so the callers
    that catch ValueError keep doing so.
    """


class StagingError(LcsasError):
    """Error assembling a volume's tree in the staging area."""


class PasswordRefusedError(LcsasError):
    """``lcsas password`` refused to make a split or a card, with the
    reason and what to do instead: a password card whose password does
    not open the repository (#1213), or a new split that would replace
    the recorded one with no one there to confirm it (#1211).  Nothing
    was written."""


class CatalogLockTimeout(LcsasError):  # noqa: N818 - "Timeout" reads as the error
    """Timed out waiting to acquire the catalog file lock.

    The CLI maps this to exit code 75 (``EX_TEMPFAIL``) so scripts can
    retry; the message names the holder so the owner knows what to wait
    on (and not to kill it — it may be mid-burn).
    """


class MirrorsLockTimeout(CatalogLockTimeout):
    """Timed out waiting for a backup job to release the mirrors lock
    (:mod:`lcsas.packs.mirrors_lock`).  Exit code 75 too: run it again
    later."""
