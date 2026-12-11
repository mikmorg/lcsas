"""#969: one disc check for burn, burn-iso and verify.

``lcsas.burn.disc_check.check_disc`` runs the identity gate, then the
read-back of the image's bytes against its hash, and only with no hash
on record the caller's readability check.  Each command words and
records the result itself (tests/unit/test_burn_device_verify.py,
test_burn_iso_readback.py and test_cli_verify.py cover those).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from lcsas.burn.disc_check import (
    DiscCheck,
    Found,
    RecordedImage,
    check_disc,
    recorded_image,
)
from lcsas.db.locations import create_location
from lcsas.db.volume_copies import add_volume_copy
from lcsas.db.volumes import create_volume

HASH = "ab" * 32


def _runner(disc_id: str) -> MagicMock:
    runner = MagicMock()
    runner.read_disc_volume_id.return_value = disc_id
    return runner


def _never() -> RecordedImage:
    raise AssertionError("the image is looked up only for the right disc")


def test_wrong_disc_reads_nothing_more():
    reader = MagicMock()
    check = check_disc(_runner("OTHER"), "/dev/sr0", "VOL", _never,
                       read_device=reader)
    assert check == DiscCheck(Found.WRONG_DISC, disc_id="OTHER")
    assert not check.passed
    reader.assert_not_called()


def test_no_volume_id_is_a_wrong_disc():
    check = check_disc(_runner(""), "/dev/sr0", "VOL", _never)
    assert check.found is Found.WRONG_DISC and check.disc_id == ""


def test_hash_match_and_mismatch():
    image = RecordedImage(HASH, 4096)
    reads: list[tuple[str, int]] = []

    def reader(device: str, n: int) -> str:
        reads.append((device, n))
        return HASH

    check = check_disc(_runner("VOL"), "/dev/sr1", "VOL", lambda: image,
                       read_device=reader)
    assert check.found is Found.MATCH and check.passed
    assert check.device_sha256 == HASH and check.image == image
    assert reads == [("/dev/sr1", 4096)]

    check = check_disc(_runner("VOL"), "/dev/sr1", "VOL", lambda: image,
                       read_device=lambda d, n: "cd" * 32)
    assert check.found is Found.MISMATCH and not check.passed
    assert check.device_sha256 == "cd" * 32


def test_read_error_and_no_size():
    def broken(device: str, n: int) -> str:
        raise OSError("short read")

    check = check_disc(_runner("VOL"), "/dev/sr0", "VOL",
                       lambda: RecordedImage(HASH, 4096), read_device=broken)
    assert check.found is Found.READ_ERROR
    assert str(check.error) == "short read"

    reader = MagicMock()
    check = check_disc(_runner("VOL"), "/dev/sr0", "VOL",
                       lambda: RecordedImage(HASH, None), read_device=reader)
    assert check.found is Found.NO_SIZE and not check.passed
    reader.assert_not_called()


def test_no_hash_runs_only_the_readability_check_given():
    reader = MagicMock()
    for ok, found in ((True, Found.NO_HASH_READ_OK),
                      (False, Found.NO_HASH_READ_FAILED)):
        check = check_disc(
            _runner("VOL"), "/dev/sr0", "VOL",
            lambda ok=ok: RecordedImage(None, None, check_media=lambda: ok),
            read_device=reader,
        )
        assert check.found is found and check.passed is ok
    check = check_disc(_runner("VOL"), "/dev/sr0", "VOL",
                       lambda: RecordedImage(None, 4096), read_device=reader)
    assert check.found is Found.NO_HASH and not check.passed
    reader.assert_not_called()


def test_default_reader_is_looked_up_when_the_check_runs():
    with patch("lcsas.burn.device_verify.read_device_sha256",
               lambda device, n: HASH):
        check = check_disc(_runner("VOL"), "/dev/sr0", "VOL",
                           lambda: RecordedImage(HASH, 2048))
    assert check.found is Found.MATCH


def test_recorded_image_falls_back_to_the_disc_record(conn):
    create_location(conn, "Home")
    vid = create_volume(conn, "VOL", "u-1", "BD25", 25_000_000_000).volume_id
    sizes: list[int] = []

    def check_media(size: int) -> bool:
        sizes.append(size)
        return True

    # Nothing on record: the readability check, of the volume's capacity.
    image = recorded_image(conn, vid, check_media)
    assert image.sha256 is None and image.check_media is not None
    assert image.check_media() and sizes == [25_000_000_000]

    add_volume_copy(conn, vid, "Home", iso_sha256=HASH, iso_size_bytes=8192)
    image = recorded_image(conn, vid, check_media)
    assert (image.sha256, image.size_bytes) == (HASH, 8192)
