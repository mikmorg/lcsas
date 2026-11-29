"""A lost master catalog is not answered with "run init" (#1004).

``No catalog at X.`` used to carry the one hint ``Run `lcsas init`
first.``.  An owner whose master catalog was lost followed it: ``init``,
``repo add`` and ``scan`` gave every repository a new id and reported
every pack as unarchived, so the next ``stage`` would have burned
everything again beside discs that carry the old ids.  The hint now
names ``lcsas catalog rebuild`` for an archive that has burned discs,
and ``init`` says what it is about to create.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lcsas.cli.main import main

_INIT_LINE = (
    "This creates an EMPTY catalog. If this archive already has burned "
    "discs, stop and run `lcsas catalog rebuild` instead."
)


def test_missing_catalog_hint_names_catalog_rebuild(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    gone = tmp_path / "gone.db"
    assert main(["--catalog", str(gone), "status"]) == 1
    assert f"No catalog at {gone}." in caplog.text
    assert "Hint: for a NEW archive, run `lcsas init`." in caplog.text
    assert (
        "If this archive already has burned discs, do NOT run init: "
        "rebuild the catalog\n"
        "from the discs with `lcsas catalog rebuild <disc folder>... "
        f"--output {gone}`."
    ) in caplog.text
    assert "Run `lcsas init` first" not in caplog.text
    assert not gone.exists()


def test_a_file_that_is_no_catalog_gets_the_same_hint(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """An empty file where the catalog should be: the same two ways out."""
    empty = tmp_path / "empty.db"
    empty.touch()
    assert main(["--catalog", str(empty), "status"]) == 1
    assert f"No catalog at {empty}." in caplog.text
    assert f"lcsas catalog rebuild <disc folder>... --output {empty}" in (
        caplog.text
    )
    assert "Run `lcsas init` first" not in caplog.text


def test_init_says_it_creates_an_empty_catalog(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    db = tmp_path / "db" / "catalog.db"
    assert main(["--catalog", str(db), "init"]) == 0
    assert db.is_file()
    messages = [r.getMessage() for r in caplog.records]
    assert _INIT_LINE in messages
    # Before the catalog is announced as made.
    assert messages.index(_INIT_LINE) < messages.index(
        f"Initialized the LCSAS catalog at {db}"
    )


def test_init_on_an_existing_catalog_says_nothing_of_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Running ``init`` again creates nothing, so it warns of nothing."""
    db = tmp_path / "catalog.db"
    assert main(["--catalog", str(db), "init"]) == 0
    caplog.clear()
    assert main(["--catalog", str(db), "init"]) == 0
    assert "EMPTY catalog" not in caplog.text


def test_only_init_prints_the_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """No other command creates a catalog, so none prints it."""
    gone = tmp_path / "gone.db"
    assert main(["--catalog", str(gone), "scan"]) != 0
    assert "EMPTY catalog" not in caplog.text
