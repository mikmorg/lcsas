"""This LCSAS as its next schema version, v14, would be (#1356).

There is no step to migrate today: ``MIGRATION_STEPS`` is empty.  These
tests give it a made-up one, so that what every step relies on (one
transaction, the copy saved first, a read-only catalog left alone) stays
tested until a real v14 is made.  When it is, they become v15.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

import pytest

from lcsas.db.schema import CURRENT_SCHEMA_VERSION

NEXT = CURRENT_SCHEMA_VERSION + 1


def add_a_column(conn: sqlite3.Connection) -> None:
    """A step: one column more on ``volumes``."""
    conn.execute("ALTER TABLE volumes ADD COLUMN shelf TEXT")


def use_next_schema(
    monkeypatch: pytest.MonkeyPatch,
    step: Callable[[sqlite3.Connection], None] = add_a_column,
) -> None:
    """Make this LCSAS write schema :data:`NEXT`, which *step* makes of
    today's."""
    for module in ("schema", "connection", "disc_catalog", "rebuild"):
        monkeypatch.setattr(
            f"lcsas.db.{module}.CURRENT_SCHEMA_VERSION", NEXT)
    monkeypatch.setattr("lcsas.db.schema.MIGRATION_STEPS", {NEXT: step})
