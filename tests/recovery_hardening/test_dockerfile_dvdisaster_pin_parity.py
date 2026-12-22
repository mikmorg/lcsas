"""The host-A image builds the pinned dvdisaster, from pinned inputs (#1300).

``docker/Dockerfile.host-a`` installed Debian 12's dvdisaster 0.79.5, which
has no 100 GB medium, so every stage on 100 GB media failed in the image.
It now compiles the source tarball ``recovery/UPSTREAM.sha256`` pins, and
hand-copies its version, name and SHA-256, as it does for rustic
(``test_dockerfile_rustic_pin_parity.py``).  These tests hold the copies
together, and hold the base image to a digest.  They read the files only:
``docker/smoke-test``, run by docker-image.yml, checks the built image.
"""

from __future__ import annotations

import re
from pathlib import Path

from lcsas.burn.tool_versions import DVDISASTER_MIN_VERSION
from lcsas.utils.subprocess import parse_version

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "docker" / "Dockerfile.host-a"
UPSTREAM = REPO_ROOT / "recovery" / "UPSTREAM.sha256"


def _code() -> str:
    """The Dockerfile without comments, continuation lines joined."""
    lines = [
        ln for ln in DOCKERFILE.read_text(encoding="utf-8").splitlines()
        if not ln.lstrip().startswith("#")
    ]
    return "\n".join(lines).replace("\\\n", " ")


def _arg(name: str) -> str:
    found = re.findall(rf"^ARG\s+{name}=(\S+)\s*$", _code(), re.MULTILINE)
    assert len(found) == 1, f"expected one ARG {name} in {DOCKERFILE}, got {found}"
    return str(found[0])


def _upstream_row() -> tuple[str, str]:
    """``(sha256, tarball name)`` of the dvdisaster source in UPSTREAM."""
    rows = re.findall(
        r"^([0-9a-f]{64})\s+dvdisaster/src/(\S+)$",
        UPSTREAM.read_text(encoding="utf-8"), re.MULTILINE,
    )
    assert len(rows) == 1, f"expected one dvdisaster row in {UPSTREAM}, got {rows}"
    return rows[0]


def test_pin_matches_upstream() -> None:
    sha, tarball = _upstream_row()
    assert (_arg("DVDISASTER_SHA256"), _arg("DVDISASTER_TARBALL")) == (sha, tarball)


def test_version_matches_the_tarball() -> None:
    """The version makes the download URL and the smoke test's banner."""
    _sha, tarball = _upstream_row()
    assert f"dvdisaster-{_arg('DVDISASTER_VERSION')}.tar.gz" == tarball


def test_download_is_checked_before_it_is_unpacked() -> None:
    code = _code()
    check = code.find('echo "${DVDISASTER_SHA256}  /tmp/${DVDISASTER_TARBALL}" | sha256sum -c -')
    unpack = code.find('tar -xzf "/tmp/${DVDISASTER_TARBALL}"')
    assert 0 <= check < unpack


def test_built_version_meets_the_stage_floor() -> None:
    assert parse_version(_arg("DVDISASTER_VERSION")) >= DVDISASTER_MIN_VERSION


def test_no_apt_dvdisaster() -> None:
    """Debian 12's package is 0.79.5, below the floor."""
    installs = re.findall(r"apt-get install([^&]*)", _code())
    assert installs, "no apt-get install found -- parser broken?"
    assert not [i for i in installs if "dvdisaster" in i.split()]


def test_base_image_is_pinned_by_digest() -> None:
    """Every FROM is the one digest-pinned base, so both stages have the
    same glib and libc and a rebuild starts from the same files."""
    base = _arg("DEBIAN_BASE")
    assert re.fullmatch(r"debian:12-slim@sha256:[0-9a-f]{64}", base), base
    froms = re.findall(r"^FROM\s+(\S+)", _code(), re.MULTILINE)
    assert froms and set(froms) == {"${DEBIAN_BASE}"}, froms
