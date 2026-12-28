"""#969: one module owns the burn receipt's shape, file and reading.

``lcsas burn`` and ``lcsas burn-iso`` write a :class:`BurnReceipt`, each
with its own keys, in one order; ``catalog
import-receipts`` reads both with :func:`read_receipt`, through
:class:`~lcsas.burn.receipt_import.ReceiptImport`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lcsas.burn.receipt import (
    BurnIsoCheck,
    BurnReceipt,
    InvalidReceiptError,
    durable_receipt_name,
    read_receipt,
)
from lcsas.burn.receipt_import import Imported, ReceiptImport

HASH = "ab" * 32


def _session_receipt() -> BurnReceipt:
    return BurnReceipt(
        volume_label="V-2026-0001", volume_id=7,
        session_id="2026-12-10T10:00:00.000000+00:00",
        location="Home", device="/dev/sr0",
        burn_date="2026-12-10T10:05:00.000Z", iso_sha256=HASH,
        verify_passed=True, pack_count=2,
        iso_size_bytes=4096,
    )


def test_a_session_burn_receipt_keeps_its_keys_and_order(tmp_path):
    """#1216: no row number of the catalog (volume_id, pack_ids)."""
    path = tmp_path / "r.json"
    _session_receipt().write(path)
    assert list(json.loads(path.read_text())) == [
        "volume_label", "session_id", "location", "device",
        "burn_date", "iso_sha256", "iso_size_bytes", "verify_passed",
        "pack_count",
    ]
    # indent=2, no newline at the end: as the files always were.
    assert path.read_text() == json.dumps(
        json.loads(path.read_text()), indent=2)


def test_a_burn_iso_receipt_keeps_its_keys_and_order(tmp_path):
    path = tmp_path / "sub" / "r.json"
    BurnReceipt(
        volume_label="V-2026-0001", session_id=None, location="Home",
        device="/dev/sr0", burn_date="2026-12-10T10:05:00.123456+00:00",
        iso_sha256=HASH, iso_size_bytes=4096, verify_passed=None,
        burn_iso=BurnIsoCheck(device_sha256=None, verify_only=False),
    ).write(path)
    data = json.loads(path.read_text())
    assert list(data) == [
        "volume_label", "session_id", "location", "device", "burn_date",
        "iso_sha256", "iso_size_bytes", "verify_passed", "device_sha256",
        "verify_only",
    ]
    assert data["session_id"] is None and data["verify_passed"] is None


def test_both_shapes_read_back(tmp_path):
    path = tmp_path / "r.json"
    _session_receipt().write(path)
    got = read_receipt(path)
    assert (got.volume_label, got.location, got.iso_sha256,
            got.iso_size_bytes, got.verify_passed) == (
        "V-2026-0001", "Home", HASH, 4096, True)
    provenance = got.provenance("r.json")
    assert "pack_ids" not in provenance
    assert "device_sha256" not in provenance


@pytest.mark.parametrize("content, words", [
    ("not json", "a receipt must be a UTF-8 JSON file"),
    ("[1, 2]", "is not a JSON object (got list)"),
    ('{"location": "Home"}', "missing keys: volume_label"),
    ('{"volume_label": "V", "location": "Home", "verify_passed": "false"}',
     'has invalid verify_passed (verify_passed must be JSON true, false or '
     'null; got "false")'),
    ('{"volume_label": "V", "location": "Home"}',
     "has invalid verify_passed (verify_passed must be JSON true, false or "
     "null; got nothing)"),
    ('{"volume_label": "V", "location": "Home", "verify_passed": true, '
     '"iso_size_bytes": -1}', "has invalid iso_size_bytes, skipping."),
])
def test_an_invalid_receipt_is_refused_with_its_reason(tmp_path, content,
                                                       words):
    path = tmp_path / "r.json"
    path.write_text(content)
    with pytest.raises(InvalidReceiptError, match="skipping") as exc:
        read_receipt(path)
    assert words in str(exc.value)


def test_the_kept_copy_names_the_session_and_keeps_every_key(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(json.dumps({
        "extra": 1, "volume_label": "V:1", "location": "Off site",
        "verify_passed": True, "session_id": "folder-form",
    }))
    copy = tmp_path / "kept" / durable_receipt_name("a:b", "V:1", "Off site")
    read_receipt(path).write_copy(copy, "a:b")
    assert copy.name.startswith("a-b_V:1_")
    assert json.loads(copy.read_text()) == {
        "extra": 1, "volume_label": "V:1", "location": "Off site",
        "verify_passed": True, "session_id": "a:b",
    }


def test_the_import_refuses_an_unknown_volume(conn, tmp_path: Path):
    path = tmp_path / "r.json"
    _session_receipt().write(path)
    run = ReceiptImport(conn)
    assert run.import_file(path) is Imported.REFUSED
    assert run.import_file(tmp_path / "missing.json") is Imported.REFUSED
