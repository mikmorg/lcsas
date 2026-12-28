"""#1094: label numbers run on across the archive, on old catalogs too.

A catalog from before #676 has volumes but no label mark
(``PRAGMA user_version`` 0).  Numbering used to match the prefix by the
first ``_`` field of each label, so a prefix that holds ``_``
(``MY_ARCH``) matched nothing and the next label was 0001 again: the
same number as a disc already burned, or, in a later year, a lower
number than an older disc, so the heir's "highest number is newest"
pointed at the wrong disc.  A changed ``label_prefix`` did the same.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

from lcsas.burn.operator import NullOperatorPrompt
from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.db.connection import get_connection
from lcsas.db.label_mark import label_high_water, label_seq, next_label_seq
from lcsas.db.repos import register_repo
from lcsas.db.schema import create_all, ensure_schema
from lcsas.db.volumes import create_volume
from tests.unit.test_session_pipeline import (
    _make_config,
    _seed_packs,
    _wire_drive_identity,
    _zeros_device_reader,
)
from tests.unit.tiny_media import tiny_pack_size

OLD_LABEL = "MY_ARCH_BD25_2025_0007"


def _old_catalog(path: Path) -> Path:
    """A catalog as a pre-#676 build left it: a burned volume, mark 0."""
    conn = get_connection(path)
    create_all(conn)
    create_volume(conn, OLD_LABEL, "old-1", "BD25", 25, "Home_Shelf",
                  "VERIFIED")
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    assert label_high_water(conn) == 0
    conn.close()
    return path


def test_prefix_with_underscore_numbers_on_from_old_labels(tmp_path):
    conn = get_connection(_old_catalog(tmp_path / "catalog.db"))
    try:
        assert next_label_seq(conn, "MY_ARCH") == 8
    finally:
        conn.close()


def test_changed_prefix_does_not_restart_the_numbers(tmp_path):
    conn = get_connection(_old_catalog(tmp_path / "catalog.db"))
    try:
        assert next_label_seq(conn, "LCSAS") == 8
        assert next_label_seq(conn, "NEW_NAME") == 8
    finally:
        conn.close()


def test_writable_open_seeds_the_mark_from_old_labels(tmp_path):
    db = _old_catalog(tmp_path / "catalog.db")
    conn = get_connection(db)
    try:
        ensure_schema(conn)
        assert label_high_water(conn) == 7
        # The mark now outlives the volume: an aborted or deleted volume
        # does not free its number.
        conn.execute("DELETE FROM volumes WHERE label = ?", (OLD_LABEL,))
        conn.commit()
        assert next_label_seq(conn, "MY_ARCH") == 8
    finally:
        conn.close()


def test_seed_never_lowers_the_mark(tmp_path):
    db = _old_catalog(tmp_path / "catalog.db")
    conn = get_connection(db)
    try:
        conn.execute("PRAGMA user_version = 30")
        conn.commit()
        ensure_schema(conn)
        assert label_high_water(conn) == 30
    finally:
        conn.close()


def test_read_only_catalog_is_not_seeded(tmp_path):
    db = _old_catalog(tmp_path / "catalog.db")
    db.chmod(0o444)
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        ensure_schema(conn)
        assert label_high_water(conn) == 0
    finally:
        conn.close()


def test_labels_with_no_number_are_passed_over(tmp_path):
    """A label whose last field is no number, or with fewer than four
    fields, takes no part; the numbered ones count whatever their prefix
    or media type."""
    conn = get_connection(_old_catalog(tmp_path / "catalog.db"))
    try:
        for i, label in enumerate((
            "LCSAS_BD25_2026_abc", "SHORT_LABEL_0099", "AB",
            "LCSAS_MD100_2026_0009", "OTHER_BD25_2026_0011",
        )):
            create_volume(conn, label, f"u{i}", "BD25", 25, "Home_Shelf",
                          "VERIFIED")
        assert next_label_seq(conn, "LCSAS") == 12
    finally:
        conn.close()


def test_stage_on_an_old_catalog_issues_labels_above_its_discs(tmp_path):
    """The whole path: stage with ``label_prefix = "MY_ARCH"`` on a
    catalog with no mark issues 0008 and on, not 0001."""
    config = dataclasses.replace(
        _make_config(tmp_path, num_repos=1), label_prefix="MY_ARCH")
    conn = get_connection(_old_catalog(tmp_path / "catalog.db"))
    try:
        for name in config.repositories:
            register_repo(conn, name, name.title(),
                          str(config.repositories[name].mirror_path))
        _seed_packs(conn, config, num_packs=1, pack_size=tiny_pack_size(1))
        xorriso = MagicMock()

        def _create_iso(source_dir, output_iso, volume_label, **kwargs):
            Path(output_iso).write_bytes(b"\x00" * 1024)
            return Path(output_iso)

        xorriso.create_iso.side_effect = _create_iso
        _wire_drive_identity(xorriso)
        orch = BurnOrchestrator(config, conn, xorriso, MagicMock(),
                                device_reader=_zeros_device_reader,
                                prompt=NullOperatorPrompt())
        result = orch.stage()
        seqs = [label_seq(m.volume_label) or 0 for m in result.manifests]
        assert seqs and min(seqs) == 8
        assert all(m.volume_label.startswith("MY_ARCH_")
                   for m in result.manifests)
    finally:
        conn.close()
