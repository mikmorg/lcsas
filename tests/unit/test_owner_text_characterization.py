"""Characterization of the owner text that LCSAS prints (rc16 O2).

Owner text is what the owner writes in ``[survivability]`` for LCSAS to
print on discs and cards: ``archive_owner``, ``archive_description``,
``technical_contact`` and the password hint.  Seven commands either
refuse a config whose owner text holds a placeholder, or print it.

Two things are pinned here, so a refactor of where that text is read
and checked cannot move a byte unannounced:

* **The refusals.**  Each maker runs through ``main()`` for each kind of
  owner text, and the test compares the exact list of (level, message)
  records it logs about owner text, in order.  Records about anything
  else (an unknown media type the stage case uses to stop right after
  its gate, a stubbed build) are left out by content, so unrelated
  wording elsewhere does not break these.
* **The pages.**  For a real config, an unset one and a blank one, the
  owner text pages a disc or a card carries are compared byte for byte
  with the files in ``tests/unit/golden/owner_text/``.

If a change moves these bytes on purpose, edit the expected records in
the same commit, and regenerate the pages::

    PYTHONPATH=src python3 tests/unit/test_owner_text_characterization.py
"""

from __future__ import annotations

import dataclasses
import logging
import re
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lcsas.cli.main import main
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from tests.unit.test_consolidate_execute import (  # noqa: F401 (fixture)
    _consolidate,
    archive,
)

GOLDEN = Path(__file__).resolve().parent / "golden" / "owner_text"

# -- the kinds of owner text --------------------------------------------------

_REAL = {
    "archive_owner": "Ann Example",
    "archive_description": "Family photos",
    "technical_contact": "Bob Example, 555-0100",
    "password_hints": "Ask my sister Ann",
}
_EDIT_ME_HINT = "EDIT ME: who holds the password, for example: Ask my sister Ann"
_EXAMPLE_HINT = "Sealed envelope with the family attorney (see my will)"

#: scenario -> the [survivability] keys (a key mapped to None is left out).
SCENARIOS: dict[str, dict[str, str | None]] = {
    "real": {},
    "owner_unset": {"archive_owner": None, "technical_contact": None},
    "owner_edit_me": {"archive_owner": "EDIT ME: your full name"},
    "all_edit_me": {"archive_owner": "EDIT ME: your full name",
                    "archive_description": "edit me",
                    "technical_contact": "EDIT ME: a name"},
    "hint_missing": {"password_hints": None},
    "hint_edit_me": {"password_hints": _EDIT_ME_HINT},
    "hint_example": {"password_hints": _EXAMPLE_HINT},
    "hint_blank": {"password_hints": "   "},
    "both_bad": {"archive_owner": "EDIT ME: your full name",
                 "password_hints": _EDIT_ME_HINT},
}


def _survivability(scenario: str) -> str:
    keys = {**_REAL, **SCENARIOS[scenario]}
    return "[survivability]\n" + "".join(
        f'{key} = "{value}"\n' for key, value in keys.items()
        if value is not None)


# -- what each maker logs -------------------------------------------------------

OWNER_ONE = (
    "[survivability] archive_owner still says EDIT ME. It is printed on "
    "every disc and on the estate card. Replace the text in lcsas.toml, or "
    "remove the key to leave it off.")
OWNER_ALL = (
    "[survivability] archive_owner, archive_description and "
    "technical_contact still say EDIT ME. They are printed on every disc "
    "and on the estate card. Replace the text in lcsas.toml, or remove the "
    "key to leave it off.")
HINT_UNSET = (
    "[survivability] password_hints is not set. It is printed on every "
    "disc and is how the heir finds the password. Set it in lcsas.toml, or "
    "pass --allow-no-password-hint to stage without one.")
HINT_UNSET_CARD = (
    "[survivability] password_hints is not set. It is printed on every "
    "disc and is how the heir finds the password. Set it in lcsas.toml, or "
    "pass --allow-no-password-hint to print the card without one.")
#: #1220: a placeholder is named as one where the flag waives it too.
_HINT_EDIT = (
    "[survivability] password_hints still holds a placeholder (EDIT ME or "
    "the example text). It is printed on every disc and is how the heir "
    "finds the password. Replace it in lcsas.toml with where the password "
    "is kept, or pass --allow-no-password-hint ")
HINT_EDIT_STAGE = _HINT_EDIT + "to stage without one."
HINT_EDIT_CARD = _HINT_EDIT + "to print the card without one."
HINT_PLACEHOLDER_CARD = (
    "[survivability] password_hints still holds a placeholder (EDIT ME or "
    "the example text). It is printed on the password card and on every "
    "disc, and it is how the heir finds the password. Replace it in "
    "lcsas.toml with where the password is kept. No card was printed.")
#: #1154: meta build refuses a placeholder hint too, with no flag.
HINT_PLACEHOLDER_META = (
    "[survivability] password_hints still holds a placeholder (EDIT ME or "
    "the example text). It is printed on the meta disc and on every disc, "
    "and it is how the heir finds the password. Replace it in lcsas.toml "
    "with where the password is kept. Nothing was built.")
WAIVED = ("Staging with no password hint (--allow-no-password-hint): the "
          "discs say no hint was given.")
NOT_SET = ("[survivability] {} is not set: the discs and the estate card "
           "leave it out.")

E, W = "ERROR", "WARNING"
_HINT_BAD = ("hint_missing", "hint_edit_me", "hint_example", "hint_blank")
_HINT_PLACEHOLDER = ("hint_edit_me", "hint_example")
_OWNER_BAD = {"owner_edit_me": OWNER_ONE, "all_edit_me": OWNER_ALL,
              "both_bad": OWNER_ONE}


def expected(maker: str, scenario: str) -> list[tuple[str, str]]:
    """The owner-text records *maker* logs for *scenario*, in order."""
    owner = _OWNER_BAD.get(scenario)
    hint_bad = scenario in _HINT_BAD or scenario == "both_bad"
    placeholder = scenario in _HINT_PLACEHOLDER or scenario == "both_bad"
    if maker == "config check":
        records = []
        if hint_bad:
            records.append((E, "  " + (
                HINT_EDIT_STAGE if placeholder else HINT_UNSET)))
        if owner:
            records.append((E, "  " + owner))
        if scenario == "owner_unset":
            records += [(W, NOT_SET.format("archive_owner")),
                        (W, NOT_SET.format("technical_contact"))]
        return records
    if maker in ("stage", "stage waived", "consolidate",
                 "consolidate waived"):
        # #1160 decision 10: one wording for every data disc, whichever
        # command makes it.  Until rc16 stage's missing-hint refusal had
        # no tail, consolidate logged its tail as a record of its own,
        # and only stage warned when the flag waived the hint.
        if owner:
            return [(E, f"{owner} Nothing was staged.")]
        if hint_bad:
            return ([(W, WAIVED)] if maker.endswith("waived")
                    else [(E, (HINT_EDIT_STAGE if placeholder else
                               HINT_UNSET) + " Nothing was staged.")])
        return []
    if maker in ("estate card", "estate card waived"):
        if owner:
            return [(E, owner)]
        if hint_bad and maker == "estate card":
            return [(E, HINT_EDIT_CARD if placeholder
                     else HINT_UNSET_CARD)]
        return []
    if maker == "meta build":
        if owner:
            return [(E, f"{owner} Nothing was built.")]
        if placeholder:
            return [(E, HINT_PLACEHOLDER_META)]
        return []
    if maker == "password card":
        if placeholder:
            return [(E, HINT_PLACEHOLDER_CARD)]
        return []
    raise AssertionError(maker)


MAKERS = ["config check", "stage", "stage waived", "consolidate",
          "consolidate waived", "estate card", "estate card waived",
          "meta build", "password card"]

#: A record is about owner text when it holds one of these.
_ABOUT_OWNER_TEXT = ("[survivability]", "password hint", "Nothing was staged",
                     "Nothing was built", "No card was printed")


def _owner_records(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    return [
        (r.levelname, r.getMessage()) for r in caplog.records
        if r.levelno >= logging.WARNING
        and any(word in r.getMessage() for word in _ABOUT_OWNER_TEXT)
    ]


def _config(base: Path, scenario: str, *, repos: bool = False) -> Path:
    """An archive under *base* whose owner text is *scenario*'s."""
    for sub in ("mirror", "staging"):
        (base / sub).mkdir(exist_ok=True)
    table = ""
    if repos:
        (base / "alpha.pw").write_text("correct horse battery staple\n")
        (base / "mirror" / "alpha").mkdir(exist_ok=True)
        table = (f'[repos.alpha]\nmirror_path = "{base / "mirror" / "alpha"}"\n'
                 f'password_file = "{base / "alpha.pw"}"\n')
    cfg = base / "lcsas.toml"
    cfg.write_text(
        f'[paths]\nmirror_base = "{base / "mirror"}"\n'
        f'staging = "{base / "staging"}"\n'
        f'catalog = "{base / "catalog.db"}"\n'
        '[defaults]\nmedia_type = "TEST_TINY"\nlocation = "Home_Shelf"\n'
        "metadata_reserve_mb = 0\n"
        + _survivability(scenario) + table)
    return cfg


def _run(maker: str, tmp_path: Path, scenario: str) -> int:
    waived = ["--allow-no-password-hint"] if maker.endswith("waived") else []
    cfg = _config(tmp_path, scenario, repos=maker == "password card")
    assert main(["init", "--catalog", str(tmp_path / "catalog.db")]) == 0
    if maker.startswith("stage"):
        # An unknown media type stops the stage right after the gate.
        return main(["--config", str(cfg), "stage", "--media-type", "NO_SUCH",
                     *waived])
    if maker == "config check":
        return main(["--config", str(cfg), "config", "check"])
    if maker.startswith("estate card"):
        return main(["--config", str(cfg), "estate", "card", *waived])
    if maker == "meta build":
        from lcsas.meta.builder import MetaBuildError

        builder = MagicMock()
        builder.return_value.build.side_effect = MetaBuildError("stopped")
        with patch("lcsas.meta.builder.MetaVolumeBuilder", builder):
            return main(["--config", str(cfg), "meta", "build", "--output",
                         str(tmp_path / "META")])
    if maker == "password card":
        return main(["--config", str(cfg), "password", "card",
                     "--no-check-code"])
    raise AssertionError(maker)


@pytest.mark.parametrize("scenario", list(SCENARIOS))
@pytest.mark.parametrize("maker", [m for m in MAKERS
                                   if not m.startswith("consolidate")])
def test_what_each_maker_logs(tmp_path, caplog, maker, scenario):
    with caplog.at_level(logging.INFO):
        rc = _run(maker, tmp_path, scenario)
    want = expected(maker, scenario)
    assert _owner_records(caplog) == want
    if any(level == E for level, _ in want):
        assert rc == 1


@pytest.mark.parametrize("scenario", list(SCENARIOS))
@pytest.mark.parametrize("maker", ["consolidate", "consolidate waived"])
def test_what_consolidate_logs(archive, caplog, maker, scenario):  # noqa: F811
    cfg, _db = archive
    text = Path(cfg).read_text()
    Path(cfg).write_text(re.sub(
        r"\[survivability\]\n[^\[]*", _survivability(scenario), text))
    waived = ["--allow-no-password-hint"] if maker.endswith("waived") else []
    from lcsas.exceptions import LcsasError

    # The mirror check follows the gate: stop there.
    with (
        patch("lcsas.burn.orchestrator.BurnOrchestrator.check_active_mirrors",
              side_effect=LcsasError("stopped after the gate")),
        caplog.at_level(logging.INFO),
    ):
        rc, prompt = _consolidate(cfg, *waived)
    prompt.assert_not_called()
    assert rc == 1
    assert _owner_records(caplog) == expected(maker, scenario)


# -- the pages ----------------------------------------------------------------

_HINT = ("The password card is in the sealed envelope in the fire safe, "
         "top shelf, behind the deeds.\n"
         "   The share cards are with the people on the estate card.   \n"
         "Ask my sister Ann first.")

#: config kind -> the owner text of that kind.
PAGE_CONFIGS: dict[str, dict[str, str]] = {
    "real": {
        "archive_owner": "Example Person (the family archivist)",
        "archive_description": "Family photographs and home videos from "
                               "1998 on,\nscanned letters and papers.",
        "technical_contact": "A family friend who works in IT; their number "
                             "is in the address book under Archive help",
        "key_storage_hints": _HINT,
    },
    "unset": {"archive_owner": "", "archive_description": "",
              "technical_contact": "", "key_storage_hints": ""},
    "blank": {"archive_owner": "   ", "archive_description": "   ",
              "technical_contact": "   ", "key_storage_hints": "   "},
}


def _page_config(base: Path, kind: str) -> LCSASConfig:
    return LCSASConfig(  # type: ignore[arg-type]
        mirror_base_path=base / "mirror", staging_path=base / "staging",
        db_path=base / "catalog.db", label_prefix="FAMILY",
        repositories={"photos": RepositoryConfig(
            name="photos", mirror_path=base / "mirror" / "photos",
            password_file=base / "photos.pw")},
        **PAGE_CONFIGS[kind])


def pages(base: Path, kind: str) -> dict[str, str]:
    """Every page that prints owner text, for the *kind* of config."""
    from lcsas.cli.commands.estate import _render_card
    from lcsas.meta.builder import MetaVolumeBuilder
    from lcsas.staging.metadata import HolographicInjector

    config = _page_config(base, kind)
    data = base / "data"
    data.mkdir()
    injector = HolographicInjector(data)
    injector.write_start_here(config)
    injector.write_key_info(config)
    injector.write_config_summary(config)
    meta = base / "meta"
    meta.mkdir()
    HolographicInjector(meta).write_config_summary(
        config, restore_doc="START_HERE.txt", list_sets=False)
    builder = MetaVolumeBuilder(meta, config=config)
    return {
        "data_START_HERE.txt": (data / "START_HERE.txt").read_text(),
        "data_PASSWORD_INFO.txt": (data / "PASSWORD_INFO.txt").read_text(),
        "data_CONFIG_SUMMARY.txt": (data / "CONFIG_SUMMARY.txt").read_text(),
        "meta_START_HERE.txt": builder._render_meta_start_here(config),
        "meta_PASSWORD_INFO.txt": builder._render_meta_password_info(config),
        "meta_CONFIG_SUMMARY.txt": (meta / "CONFIG_SUMMARY.txt").read_text(),
        "estate_card.txt": _render_card(
            config, disc_count=3, retired=(),
            card_date="2026-01-01"),
    }


def password_card(base: Path, kind: str) -> str:
    """What ``lcsas password card`` prints for the *kind* of config, with
    the date it was made on as 2026-01-01."""
    import contextlib
    import io

    hint = PAGE_CONFIGS[kind]["key_storage_hints"]
    owner = {key: value for key, value in PAGE_CONFIGS[kind].items()
             if key != "key_storage_hints"}
    cfg = _config(base, "real", repos=True)
    survivability = "[survivability]\n" + "".join(
        f'{key} = """{value}"""\n'
        for key, value in {**owner, "password_hints": hint}.items())
    cfg.write_text(re.sub(r"\[survivability\]\n[^\[]*", survivability,
                          cfg.read_text()))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert main(["--config", str(cfg), "password", "card",
                     "--no-check-code"]) == 0
    return out.getvalue().replace(date.today().isoformat(), "2026-01-01")


@pytest.mark.parametrize("kind", list(PAGE_CONFIGS))
def test_the_pages_are_unchanged(tmp_path, kind):
    for name, text in pages(tmp_path, kind).items():
        golden = GOLDEN / f"{kind}_{name}"
        assert text == golden.read_text(encoding="utf-8"), golden.name


@pytest.mark.parametrize("kind", list(PAGE_CONFIGS))
def test_the_password_card_is_unchanged(tmp_path, kind):
    golden = GOLDEN / f"{kind}_password_card.txt"
    assert password_card(tmp_path, kind) == golden.read_text(encoding="utf-8")


@pytest.mark.parametrize("hint", [_EDIT_ME_HINT, _EXAMPLE_HINT])
def test_meta_start_here_never_prints_a_placeholder_hint(tmp_path, hint):
    """#1154: the meta disc's START_HERE.txt left the hint unfiltered."""
    from lcsas.meta.builder import MetaVolumeBuilder

    config = dataclasses.replace(_page_config(tmp_path, "real"),
                                 key_storage_hints=hint)
    text = MetaVolumeBuilder(tmp_path, config=config)._render_meta_start_here(
        config)
    assert "EDIT ME" not in text
    assert "Sealed envelope" not in text
    assert "Where to find the password" not in text


if __name__ == "__main__":  # regenerate the pages
    import tempfile

    GOLDEN.mkdir(parents=True, exist_ok=True)
    for page_kind in PAGE_CONFIGS:
        with tempfile.TemporaryDirectory() as tmp:
            for page_name, page in pages(Path(tmp), page_kind).items():
                (GOLDEN / f"{page_kind}_{page_name}").write_text(
                    page, encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            (GOLDEN / f"{page_kind}_password_card.txt").write_text(
                password_card(Path(tmp), page_kind), encoding="utf-8")
    sys.exit(0)
