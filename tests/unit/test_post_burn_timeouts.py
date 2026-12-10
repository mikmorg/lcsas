"""#1081: the post-burn check had a fixed one-hour limit.

``xorriso -check_media`` read every block of the disc under a 3600 s
timeout: a BD50 needs about 3x BD speed, a BDXL about 6x, to finish in
time.  A timeout raised, the burn rolled back, and a good closed disc was
recorded as never burned; the re-run refused the closed disc.  The
SHA-256 read-back that followed reads every byte of the image too.

Now -check_media runs only where no ISO hash is on record (the read-back
is then impossible), and every whole-disc timeout scales with the size.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.cli.main import main
from lcsas.db.connection import get_connection
from lcsas.db.volume_copies import get_copies_for_volume
from lcsas.iso.xorriso import SubprocessXorrisoRunner, optical_timeout
from tests.unit.test_burn_keeps_status import _burn, _setup

_BD25 = 25_025_314_816
_BD50 = 50_050_629_632
_BDXL = 100_103_356_416


# -- the timeouts -------------------------------------------------------------

def test_small_discs_keep_the_old_limits():
    assert optical_timeout(_BD25, 14400) == 14400
    assert optical_timeout(700_000_000, 3600) == 3600


@pytest.mark.parametrize("size", [_BD25, _BD50, _BDXL])
def test_the_limit_allows_a_whole_pass_at_2x_bd_with_room(size):
    """At 2x BD (9 MB/s) a whole pass takes size / 9 MB/s: the limit is
    at least twice that."""
    at_2x = size / 9_000_000
    assert optical_timeout(size, 3600) >= 2 * at_2x
    assert optical_timeout(size, 14400) >= 2 * at_2x


def test_an_unknown_size_is_timed_as_the_largest_disc():
    assert optical_timeout(None, 3600) == optical_timeout(_BDXL, 3600)
    assert optical_timeout(0, 3600) == optical_timeout(_BDXL, 3600)


def test_burn_iso_scales_its_timeout_with_the_image(tmp_path):
    iso = tmp_path / "big.iso"
    with open(iso, "wb") as f:  # sparse: no real 100 GB on disk
        f.truncate(_BDXL)
    with patch("lcsas.iso.xorriso._run_streaming", return_value=(0, "")) as run:
        SubprocessXorrisoRunner().burn_iso(iso, device="/dev/null")
    timeout = run.call_args.kwargs["timeout"]
    assert timeout == optical_timeout(_BDXL, 14400) > 14400


def test_check_media_scales_its_timeout_with_the_size():
    with patch("lcsas.iso.xorriso.subprocess.run",
               return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
        assert SubprocessXorrisoRunner().verify_disc("/dev/null",
                                                     size_bytes=_BD50)
    assert run.call_args.kwargs["timeout"] == optical_timeout(_BD50, 3600) > 3600


# -- the post-burn check -------------------------------------------------------

@pytest.fixture
def one(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, num_packs=3, pack_size=50)
    yield env
    env["conn"].close()


def test_a_post_burn_check_with_a_hash_runs_no_check_media(one):
    """A check_media that would time out never runs, so it cannot roll
    back the disc whose read-back matched."""
    one["xorriso"].verify_disc = MagicMock(
        side_effect=RuntimeError("xorriso timed out after 3600s"))
    [receipt] = _burn(one)
    assert receipt.verify_passed
    one["xorriso"].verify_disc.assert_not_called()
    [disc] = get_copies_for_volume(one["conn"], receipt.volume_id)
    assert disc.location == "Home"


def test_a_post_burn_check_with_no_hash_still_runs_check_media(one):
    """The pre-Phase-13 re-burn with no hash and no ISO: readability is all
    the evidence there is."""
    one["xorriso"].verify_disc = MagicMock(return_value=False)
    one["xorriso"].read_disc_volume_id = MagicMock(
        return_value=one["manifests"][0].volume_label)
    orch = one["orch"]
    sv = MagicMock(volume_id=one["manifests"][0].volume_id, iso_sha256="",
                   iso_size_bytes=None)
    assert orch._verify_burned_disc(
        sv, one["manifests"][0].volume_label, "/dev/sr0", "Home",
        Path("/nonexistent/gone.iso"),
    ) is False
    one["xorriso"].verify_disc.assert_called_once()


# -- verify --disc --------------------------------------------------------------

def _catalog(db: Path, *, iso_sha256: str | None) -> None:
    from lcsas.db.locations import ensure_location
    from lcsas.db.schema import create_all
    from lcsas.db.sessions import add_session_volume, create_session
    from lcsas.db.volume_copies import add_volume_copy
    from lcsas.db.volumes import create_volume

    conn = get_connection(db)
    create_all(conn)
    vol = create_volume(conn, "VOL_T", "uuid-t", "BD50", _BD50, "Home",
                        "BURNED")
    ensure_location(conn, "Home")
    add_volume_copy(conn, vol.volume_id, "Home", commit=False)
    if iso_sha256 is not None:
        session = create_session(conn, media_type="BD50", staging_dir="/tmp")
        add_session_volume(conn, session_id=session.session_id,
                           volume_id=vol.volume_id, iso_path="/gone.iso",
                           iso_sha256=iso_sha256, iso_size_bytes=4096)
    conn.commit()
    conn.close()


def test_verify_disc_with_a_hash_runs_no_check_media(tmp_path):
    import hashlib

    db = tmp_path / "c.db"
    _catalog(db, iso_sha256=hashlib.sha256(b"\0" * 4096).hexdigest())
    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.read_disc_volume_id",
              return_value="VOL_T"),
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.verify_disc",
              side_effect=AssertionError("-check_media ran")),
        patch("lcsas.burn.device_verify.read_device_sha256",
              return_value=hashlib.sha256(b"\0" * 4096).hexdigest()),
    ):
        assert main(["--catalog", str(db), "verify", "VOL_T", "--disc",
                     "--device", "/dev/null"]) == 0


def test_verify_disc_without_a_hash_times_check_media_for_the_medium(tmp_path):
    db = tmp_path / "c.db"
    _catalog(db, iso_sha256=None)
    with (
        patch("lcsas.iso.xorriso.SubprocessXorrisoRunner.read_disc_volume_id",
              return_value="VOL_T"),
        patch("lcsas.iso.xorriso.subprocess.run",
              return_value=subprocess.CompletedProcess([], 0, "", "")) as run,
    ):
        assert main(["--catalog", str(db), "verify", "VOL_T", "--disc",
                     "--device", "/dev/null"]) == 0
    assert run.call_args.kwargs["timeout"] == optical_timeout(_BD50, 3600)
