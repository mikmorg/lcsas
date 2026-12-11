"""Shared pytest fixtures for unit tests."""

from __future__ import annotations

import pytest

from lcsas.db.connection import get_memory_connection
from lcsas.db.schema import create_all


@pytest.fixture
def conn():
    """In-memory SQLite connection with schema initialized."""
    c = get_memory_connection()
    create_all(c)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _no_tool_version_check(monkeypatch):
    """Unit tests need no xorriso or dvdisaster on PATH (#731).

    ``BurnOrchestrator.stage()`` checks the real tools' versions before
    staging, with the ``tool_preflight`` it was given (#969).  Several
    unit tests stage through ``main([...])`` with a real
    ``SubprocessXorrisoRunner`` whose ``create_iso`` is patched: the CLI
    makes the orchestrator, so they cannot pass a fake, and the default
    check is stubbed here.  ``test_stage_tool_versions.py`` calls the
    real one.
    """
    monkeypatch.setattr(
        "lcsas.burn.tool_versions.check_tool_versions",
        lambda xorriso, dvdisaster, *, apply_ecc: None,
    )


@pytest.fixture(autouse=True)
def _no_real_iso_checks(monkeypatch):
    """Unit tests master no real ISO (#1098).

    ``_master_volume`` reads the packs back out of the ISO with xorriso
    and checks the RS03 data dvdisaster added, for the real runner
    classes only.  Several unit tests stage with a real runner whose
    ``create_iso`` / ``augment_iso`` is patched to write a stand-in, so
    both checks are stubbed here; ``test_iso_pack_check.py`` and
    ``test_iso_ecc_check.py`` put the real ones back, and
    ``tests/integration/test_burn_pipeline_checks.py`` runs them with the
    real tools.
    """
    from lcsas.burn.orchestrator import BurnOrchestrator

    monkeypatch.setattr(BurnOrchestrator, "_iso_pack_extents",
                        lambda self, iso, vol_label, volume_id: None)
    monkeypatch.setattr(BurnOrchestrator, "_check_ecc_added",
                        lambda self, iso, data_bytes, vol_label: None)
