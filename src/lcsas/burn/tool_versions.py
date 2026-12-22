"""The xorriso and dvdisaster version check a stage runs first (#731).

:class:`~lcsas.burn.orchestrator.BurnOrchestrator` takes the check as a
dependency (``tool_preflight``, #969): by default
:func:`check_tool_versions`, which runs the real binaries.  A test passes
a fake instead of patching the orchestrator.
"""

from __future__ import annotations

from typing import Protocol

from lcsas.ecc.dvdisaster import DVDisasterRunner
from lcsas.iso.xorriso import XorrisoRunner

# The oldest tool versions stage() accepts (docs/workflows/
# stage-and-burn.md).  xorriso 1.4.0 for reliable ISO 9660 level 3;
# dvdisaster 0.79 for RS03 augmented images, and 0.79.6 for the 100 GB
# media (BDXL triple layer, #1300): 0.79.5, in Debian 12 and Ubuntu 22.04,
# has no medium above 50 GB (only checked on ECC media).
XORRISO_MIN_VERSION: tuple[int, ...] = (1, 4, 0)
DVDISASTER_MIN_VERSION: tuple[int, ...] = (0, 79, 6)


class ToolPreflight(Protocol):
    """Refuse a stage whose tools cannot do the job, before any side
    effect: raises :class:`~lcsas.exceptions.BinaryError`."""

    def __call__(
        self,
        xorriso: XorrisoRunner,
        dvdisaster: DVDisasterRunner,
        *,
        apply_ecc: bool,
    ) -> None: ...


def check_tool_versions(
    xorriso: XorrisoRunner,
    dvdisaster: DVDisasterRunner,
    *,
    apply_ecc: bool,
) -> None:
    """Refuse a stage whose xorriso or dvdisaster is too old (#731).

    Raises :class:`~lcsas.exceptions.BinaryError` (missing, or below
    :data:`XORRISO_MIN_VERSION` / :data:`DVDISASTER_MIN_VERSION`).
    dvdisaster is checked only when this stage applies ECC.  Only real
    subprocess runners are checked: an injected fake runs no binary.
    """
    from lcsas.utils.subprocess import (
        SubprocessRunnerBase,
        check_binary_version,
    )

    if isinstance(xorriso, SubprocessRunnerBase):
        check_binary_version(xorriso._binary, XORRISO_MIN_VERSION)
    if apply_ecc and isinstance(dvdisaster, SubprocessRunnerBase):
        check_binary_version(dvdisaster._binary, DVDISASTER_MIN_VERSION)
