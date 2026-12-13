"""A command LCSAS prints repeats the ``--config``/``--catalog`` the
owner typed (``_typed_globals``), so it reads the same archive.  One
helper for the estate card and password card reminders and for
``password split``'s record-existing advice (#1087), which also names a
config to fill in when none loaded."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from lcsas.cli.commands.key import _split_not_recorded_message
from lcsas.cli.common import _typed_globals
from lcsas.config.settings import LCSASConfig


def _args(source: str | None, db: str | None = None) -> argparse.Namespace:
    return argparse.Namespace(config=Path("/my archive/lcsas.toml"),
                              config_source=source, db=db, repo="photos")


@pytest.mark.parametrize(("source", "db", "loaded", "said"), [
    ("--config", None, True, " --config '/my archive/lcsas.toml'"),
    ("LCSAS_CONFIG", None, True, ""),
    ("default", None, True, ""),
    (None, None, True, ""),
    ("--config", "/c.db", True,
     " --config '/my archive/lcsas.toml' --catalog /c.db"),
    ("default", "/c.db", True, " --catalog /c.db"),
    ("--config", None, False, " --config <your lcsas.toml>"),
    (None, "/c.db", False, " --config <your lcsas.toml> --catalog /c.db"),
])
def test_typed_globals(source, db, loaded, said):
    assert _typed_globals(_args(source, db), config_loaded=loaded) == said


@pytest.mark.parametrize(("loaded", "said"), [
    (True, "lcsas --config '/my archive/lcsas.toml' --catalog /c.db "
           "password split --repo photos --record-existing"),
    (False, "lcsas --config <your lcsas.toml> --catalog /c.db password "
            "split --repo photos --record-existing"),
])
def test_record_existing_advice_names_the_archive(loaded, said):
    config = LCSASConfig(mirror_base_path=Path("/m"), staging_path=Path("/s"),
                         db_path=Path("/d")) if loaded else None
    text = _split_not_recorded_message(
        _args("--config", "/c.db"), config, "the catalog is locked", 2, 3,
        Path("/cards/photos-share-1-card.txt"))
    assert said in text
