"""#1299: a staged ISO's hash and location travel with it to ``burn-iso``.

``stage`` writes ``<label>.iso.staged`` beside each ISO; ``burn-iso``
refuses a copy with another hash before it burns, takes ``--location``
from the file, and ends with what to write on the disc.

The "drive" is a plain file (as in ``test_burn_iso_readback.py``); only the
xorriso calls are mocked.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.burn.iso_sidecar import (
    IsoSidecar,
    IsoSidecarError,
    read_sidecar,
    sidecar_path,
)
from lcsas.cli.main import main
from lcsas.iso.xorriso import MediaStatus
from lcsas.utils.hashing import sha256_file

_RUNNER = "lcsas.iso.xorriso.SubprocessXorrisoRunner"
_LABEL = "LCSAS_BD25_2026_0007"
_SESSION = "2026-12-01T10:00:00.000+00:00-abcd1234"


@contextlib.contextmanager
def _drive(disc_id: str = _LABEL) -> Iterator[MagicMock]:
    with contextlib.ExitStack() as stack:
        burn = stack.enter_context(patch(f"{_RUNNER}.burn_iso"))
        stack.enter_context(patch(f"{_RUNNER}.media_status",
                                  return_value=MediaStatus.BLANK))
        stack.enter_context(patch(f"{_RUNNER}.read_disc_volume_id",
                                  return_value=disc_id))
        yield burn


@pytest.fixture
def iso(tmp_path: Path) -> Path:
    path = tmp_path / "carried" / f"{_LABEL}.iso"
    path.parent.mkdir()
    path.write_bytes(bytes(i % 251 for i in range(64 * 2048)))
    return path


def _staged(iso: Path, location: str = "Bank_Box") -> None:
    IsoSidecar(_LABEL, _SESSION, location, sha256_file(iso),
               iso.stat().st_size).write(iso)


def _run(iso: Path, tmp_path: Path, *extra: str, disc: bytes | None = None) -> int:
    device = tmp_path / "drive.img"
    device.write_bytes(iso.read_bytes() if disc is None else disc)
    return main(["burn-iso", str(iso), "--device", str(device),
                 "--label", _LABEL, *extra])


def test_the_file_round_trips(iso: Path) -> None:
    assert read_sidecar(iso) is None
    _staged(iso)
    assert sidecar_path(iso).name == f"{_LABEL}.iso.staged"
    assert read_sidecar(iso) == IsoSidecar(
        _LABEL, _SESSION, "Bank_Box", sha256_file(iso), 64 * 2048)


@pytest.mark.parametrize("text", [
    "", "[]", "{}", '{"iso_sha256": 5}', '{"iso_sha256": "abc"}',
    json.dumps({"iso_sha256": "0" * 64, "iso_size_bytes": "9"}),
])
def test_a_damaged_file_is_an_error(iso: Path, text: str) -> None:
    sidecar_path(iso).write_text(text)
    with pytest.raises(IsoSidecarError):
        read_sidecar(iso)


def test_a_damaged_copy_is_refused_before_the_burn(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _staged(iso)
    data = bytearray(iso.read_bytes())
    data[5000] ^= 1
    iso.write_bytes(bytes(data))
    with _drive() as burn:
        assert _run(iso, tmp_path, "--no-verify") == 1
    burn.assert_not_called()
    err = capsys.readouterr().err
    assert "is not the ISO that was staged" in err
    assert "Nothing was burned" in err


def test_an_unreadable_file_is_refused_before_the_burn(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    sidecar_path(iso).write_text("{")
    with _drive() as burn:
        assert _run(iso, tmp_path) == 1
    burn.assert_not_called()
    assert "copy both files again" in capsys.readouterr().err


def test_the_location_and_session_come_from_the_file(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _staged(iso)
    out = tmp_path / "receipts"
    with _drive() as burn:
        assert _run(iso, tmp_path, "--emit-receipt", f"{out}/") == 0
    burn.assert_called_once()
    receipt = json.loads((out / f"{_LABEL}_Bank_Box.json").read_text())
    assert receipt["location"] == "Bank_Box"
    assert receipt["session_id"] == _SESSION
    text = capsys.readouterr().out
    assert "write on it now" in text
    assert f"{_LABEL}        (location: Bank_Box)" in text
    assert "no LCSAS_BD25" not in text


def test_another_location_is_an_error_naming_both(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _staged(iso)
    out = tmp_path / "receipts"
    args = ("--emit-receipt", f"{out}/", "--location", "Bankbox")
    with _drive() as burn:
        assert _run(iso, tmp_path, *args) == 1
    burn.assert_not_called()
    text = capsys.readouterr().err
    assert "Bankbox" in text and "Bank_Box" in text
    # A disc for one more location is asked for by name.
    with _drive() as burn:
        assert _run(iso, tmp_path, *args, "--allow-other-location") == 0
    burn.assert_called_once()
    receipt = json.loads((out / f"{_LABEL}_Bankbox.json").read_text())
    assert receipt["location"] == "Bankbox"


def test_the_same_location_is_no_conflict(iso: Path, tmp_path: Path) -> None:
    _staged(iso)
    with _drive():
        assert _run(iso, tmp_path, "--location", "Bank_Box") == 0


def test_an_iso_with_no_file_is_refused_before_the_burn(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1318: 'stage' writes the file when the whole stage has finished, so
    a data ISO without it may be one of a stage that was killed; the
    routine's copy takes the file along (#1314)."""
    out = tmp_path / "receipts"
    with _drive() as burn, patch(
        "lcsas.utils.hashing.sha256_file",
    ) as hashed:
        assert _run(iso, tmp_path, "--emit-receipt", f"{out}/",
                    "--location", "Home_Shelf") == 1
    burn.assert_not_called()
    hashed.assert_not_called()  # refused before the ISO is read
    assert not out.exists()
    text = " ".join(capsys.readouterr().err.split())
    assert (
        f"There is no {_LABEL}.iso.staged beside the ISO. 'lcsas stage' "
        "writes that file when the stage has finished, so without it this "
        "copy cannot be checked against the ISO that was staged, and its "
        "stage may not have finished. Copy the ISO again together with "
        "that file. If the computer that staged it has no such file "
        "either, run 'lcsas status' there: it says what to do with that "
        "burn session. Nothing was burned. To burn the ISO as it is (one "
        "staged by a release that wrote no such file, or not staged by "
        "LCSAS), run again with --allow-no-staged-file."
    ) in text


def test_an_iso_with_no_file_burns_with_the_flag_and_warns(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "receipts"
    flag = "--allow-no-staged-file"
    with _drive() as burn:
        assert _run(iso, tmp_path, flag, "--emit-receipt", f"{out}/") == 1
        burn.assert_not_called()  # no location known: --location needed
        assert "--location is required" in capsys.readouterr().err
        assert _run(iso, tmp_path, flag, "--emit-receipt", f"{out}/",
                    "--location", "Home_Shelf") == 0
    burn.assert_called_once()
    got = capsys.readouterr()
    assert f"there is no {_LABEL}.iso.staged beside the ISO" in got.err
    assert f"{_LABEL}        (location: Home_Shelf)" in got.out


def test_a_check_of_a_burned_disc_needs_no_file(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """--verify-only burns nothing; the yearly read-back checks a disc
    against an image made from it, which has no file beside it."""
    with _drive() as burn:
        assert _run(iso, tmp_path, "--verify-only") == 0
    burn.assert_not_called()
    assert f"there is no {_LABEL}.iso.staged beside the ISO" in (
        capsys.readouterr().err)


def test_a_meta_disc_iso_says_how_to_record_the_disc(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A META ISO is not staged, so nothing is said about its .iso.staged
    file.  #1223: burn-iso said nothing at all after a META disc, and the
    catalog never learned of it."""
    with _drive("LCSAS_META"):
        assert _run(iso, tmp_path, "--label", "LCSAS_META") == 0
    got = capsys.readouterr()
    assert ".staged" not in got.err
    assert "write on it now" in got.out
    assert "\n    LCSAS_META\n" in got.out
    assert ("\n    lcsas meta record --location <where it is kept>\n"
            in got.out)

    with _drive("LCSAS_META"):
        assert _run(iso, tmp_path, "--label", "LCSAS_META",
                    "--location", "Home Shelf") == 0
    text = capsys.readouterr().out
    assert "\n    lcsas meta record --location 'Home Shelf'\n" in text


def test_a_meta_disc_read_again_is_not_recorded_again(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """``meta record`` adds a disc each time, burned today unless told
    otherwise: after --verify-only it would add one that does not exist."""
    with _drive("LCSAS_META") as burn:
        assert _run(iso, tmp_path, "--label", "LCSAS_META",
                    "--verify-only") == 0
    burn.assert_not_called()
    text = capsys.readouterr().out
    assert "already in the catalog, there is nothing to record" in text
    assert "today's date" not in text
    assert ("\n    lcsas meta record --location <where it is kept> "
            "--burn-date <YYYY-MM-DD>\n") in text


def test_a_data_disc_gets_no_meta_record_line(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _staged(iso)
    with _drive():
        assert _run(iso, tmp_path) == 0
    text = capsys.readouterr().out
    assert "write on it now" in text
    assert "meta record" not in text


def test_a_failed_disc_is_not_to_be_labelled(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _staged(iso)
    with _drive():
        assert _run(iso, tmp_path, disc=bytes(iso.stat().st_size)) == 1
    got = capsys.readouterr()
    assert "write on it now" not in got.out
    assert "Do not write a label on this disc" in got.err


# -- #1312: the volume's media type travels with the ISO ---------------------

def test_the_media_type_round_trips_and_an_older_file_has_none(iso: Path) -> None:
    IsoSidecar(_LABEL, _SESSION, "Bank_Box", sha256_file(iso),
               iso.stat().st_size, media_type="MDISC25").write(iso)
    staged = read_sidecar(iso)
    assert staged is not None and staged.media_type == "MDISC25"

    # A file an older LCSAS wrote has no such key: it still reads.
    path = sidecar_path(iso)
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["media_type"]
    path.write_text(json.dumps(data), encoding="utf-8")
    older = read_sidecar(iso)
    assert older is not None and older.media_type == ""

    data["media_type"] = 25
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(IsoSidecarError, match="invalid media_type"):
        read_sidecar(iso)


def test_burn_iso_names_the_blank_the_iso_was_staged_for(
    iso: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """One session's volumes may be on different disc sizes: the writer
    computer has no catalog, so the file beside the ISO says which."""
    line = "This ISO was staged for the media type MDISC25 (25.0 GB M-DISC)."
    IsoSidecar(_LABEL, _SESSION, "Bank_Box", sha256_file(iso),
               iso.stat().st_size, media_type="MDISC25").write(iso)
    with caplog.at_level("INFO"), _drive():
        assert _run(iso, tmp_path) == 0
    assert line in caplog.text

    # No line from a file with no media type, and none for a check that
    # burns nothing.
    caplog.clear()
    _staged(iso)
    with caplog.at_level("INFO"), _drive():
        assert _run(iso, tmp_path) == 0
    assert "was staged for the media type" not in caplog.text


# ---------------------------------------------------------------------------
# #1216: a disc is checked from its receipt or .iso.staged file, without the
# ISO.  Before, burn-iso took the small file itself for the ISO, or stopped
# with "ISO file not found".
# ---------------------------------------------------------------------------


def _burned_receipt(iso: Path, out: Path, **changes: object) -> Path:
    """The receipt of a burn at Bank_Box; the ISO is then deleted."""
    receipt = {
        "volume_label": _LABEL, "session_id": _SESSION,
        "location": "Bank_Box", "device": "/dev/sr0",
        "burn_date": "2026-12-01T11:00:00.000000+00:00",
        "iso_sha256": sha256_file(iso), "iso_size_bytes": iso.stat().st_size,
        "verify_passed": True, **changes,
    }
    out.mkdir(exist_ok=True)
    path = out / f"{_LABEL}_Bank_Box.json"
    path.write_text(json.dumps(receipt, indent=2))
    iso.unlink()
    return path


def _check(record: Path, disc: bytes, tmp_path: Path, *extra: str) -> int:
    device = tmp_path / "drive.img"
    device.write_bytes(disc)
    return main(["burn-iso", str(record), "--device", str(device), *extra])


@pytest.mark.parametrize("given", ["receipt", "staged file", "iso path"])
@pytest.mark.parametrize("good", [True, False])
def test_a_disc_is_checked_without_its_iso(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    given: str, good: bool,
) -> None:
    disc = bytearray(iso.read_bytes())
    want = sha256_file(iso)
    size = len(disc)
    if not good:
        disc[5000] ^= 1
    out = tmp_path / "receipts"
    if given == "receipt":
        record = kept = _burned_receipt(iso, out)
    else:
        _staged(iso)
        iso.unlink()
        kept = sidecar_path(iso)
        record = kept if given == "staged file" else iso
    before = kept.read_bytes()

    with _drive() as burn:
        rc = _check(record, bytes(disc), tmp_path, "--verify-only",
                    "--emit-receipt", f"{out}/")

    assert rc == (0 if good else 1)
    burn.assert_not_called()
    assert kept.read_bytes() == before
    (new,) = out.glob(f"{_LABEL}_Bank_Box_CHECKED_*.json")
    receipt = json.loads(new.read_text())
    assert receipt["volume_label"] == _LABEL
    assert receipt["location"] == "Bank_Box"
    assert receipt["session_id"] == _SESSION
    assert receipt["iso_sha256"] == want
    assert receipt["iso_size_bytes"] == size
    assert receipt["verify_only"] is True
    assert receipt["verify_passed"] is good
    got = capsys.readouterr()
    if good:
        assert "matches the recorded checksum" in got.out
    else:
        assert "does not match the recorded checksum" in got.err


@pytest.mark.parametrize("changes", [
    {"iso_sha256": ""}, {"iso_size_bytes": None}, {"volume_label": ""},
])
def test_a_receipt_that_does_not_say_what_to_check_is_refused(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    changes: dict[str, object],
) -> None:
    disc = iso.read_bytes()
    record = _burned_receipt(iso, tmp_path / "receipts", **changes)
    with _drive():
        assert _check(record, disc, tmp_path, "--verify-only") == 1
    got = capsys.readouterr()
    assert "cannot be checked against it" in got.err
    assert "Verify:" not in got.out + got.err


def test_a_receipt_is_not_burned(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """With --allow-no-staged-file the JSON file itself went to the disc."""
    disc = iso.read_bytes()
    record = _burned_receipt(iso, tmp_path / "receipts")
    with _drive() as burn:
        assert _check(record, disc, tmp_path, "--allow-no-staged-file") == 1
    burn.assert_not_called()
    text = capsys.readouterr().err
    assert "is not an ISO image" in text
    assert "Nothing was burned" in text


def test_the_receipt_checked_against_is_never_overwritten(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    disc = iso.read_bytes()
    record = _burned_receipt(iso, tmp_path / "receipts")
    before = record.read_bytes()
    with _drive():
        assert _check(record, disc, tmp_path, "--verify-only",
                      "--emit-receipt", str(record)) == 1
    assert record.read_bytes() == before
    assert "it is kept as it is" in capsys.readouterr().err


def test_another_location_than_the_receipts_is_refused(
    iso: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    disc = iso.read_bytes()
    record = _burned_receipt(iso, tmp_path / "receipts")
    with _drive():
        assert _check(record, disc, tmp_path, "--verify-only",
                      "--location", "Home_Shelf") == 1
    assert "this disc is for location Bank_Box" in capsys.readouterr().err
