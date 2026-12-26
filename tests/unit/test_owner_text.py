"""The owner text module (rc16 O2, #1154): what a page may print, and
which pages refuse which owner text.

The interface is the test surface: :meth:`OwnerText.of`,
:func:`require_owner_text` and :func:`owner_text_report`.  The matrix
below gives, for every kind of owner text, every page and the waiver,
the exact refusal or the page made.  ``test_owner_text_characterization``
drives the same through each command; ``test_property_owner_text`` checks
that ``config check`` covers every page.
"""

from __future__ import annotations

import ast
import dataclasses
import logging
from pathlib import Path

import pytest

from lcsas.config.owner_text import (
    OwnerText,
    OwnerTextRefusedError,
    PrintedOn,
    owner_text_report,
    require_owner_text,
)
from lcsas.config.settings import LCSASConfig
from lcsas.exceptions import ConfigError

SRC = Path(__file__).resolve().parents[2] / "src" / "lcsas"

_REAL = {
    "archive_owner": "Ann Example",
    "archive_description": "Family photos,\n  scanned letters.  ",
    "technical_contact": "Bob Example, 555-0100",
    "key_storage_hints": "  Ask my sister Ann\n  (she has the envelope)  ",
}
_EXAMPLE = "Sealed envelope with the family attorney (see my will)"

#: scenario -> the owner text that differs from _REAL.
SCENARIOS: dict[str, dict[str, str]] = {
    "real": {},
    "owner_unset": {"archive_owner": "", "archive_description": "",
                    "technical_contact": ""},
    "owner_edit_me": {"archive_owner": "EDIT ME: your full name"},
    "contact_edit_me_lower": {"technical_contact": "a name — edit me"},
    "all_edit_me": {"archive_owner": "EDIT ME", "archive_description":
                    "Edit Me", "technical_contact": "EDIT ME: a name"},
    "hint_missing": {"key_storage_hints": ""},
    "hint_blank": {"key_storage_hints": "  \n\t "},
    "hint_edit_me": {"key_storage_hints": "EDIT ME: who holds it"},
    "hint_edit_me_lower": {"key_storage_hints": "edit me"},
    "hint_example": {"key_storage_hints": _EXAMPLE},
    "hint_example_spaced": {"key_storage_hints":
                            "  Sealed envelope with the family\n"
                            "attorney   (see my will) "},
    "both_bad": {"archive_owner": "EDIT ME: your full name",
                 "key_storage_hints": "EDIT ME: who holds it"},
}

OWNER = {
    "owner_edit_me": (
        "[survivability] archive_owner still says EDIT ME. It is printed on "
        "every disc and on the estate card. Replace the text in lcsas.toml, "
        "or remove the key to leave it off."),
    "contact_edit_me_lower": (
        "[survivability] technical_contact still says EDIT ME. It is "
        "printed on every disc and on the estate card. Replace the text in "
        "lcsas.toml, or remove the key to leave it off."),
    "all_edit_me": (
        "[survivability] archive_owner, archive_description and "
        "technical_contact still say EDIT ME. They are printed on every "
        "disc and on the estate card. Replace the text in lcsas.toml, or "
        "remove the key to leave it off."),
}
OWNER["both_bad"] = OWNER["owner_edit_me"]
HINT_UNSET = (
    "[survivability] password_hints is not set. It is printed on every "
    "disc and is how the heir finds the password. Set it in lcsas.toml, or "
    "pass --allow-no-password-hint {}.")
HINT_PLACEHOLDER_WAIVABLE = (
    "[survivability] password_hints still holds a placeholder (EDIT ME or "
    "the example text). It is printed on every disc and is how the heir "
    "finds the password. Replace it in lcsas.toml with where the password "
    "is kept, or pass --allow-no-password-hint {}.")
HINT_PLACEHOLDER = (
    "[survivability] password_hints still holds a placeholder (EDIT ME or "
    "the example text). It is printed on {} and on every disc, and it is "
    "how the heir finds the password. Replace it in lcsas.toml with where "
    "the password is kept.")
WAIVED = ("Staging with no password hint (--allow-no-password-hint): the "
          "discs say no hint was given.")

_HINT_NONE = ("hint_missing", "hint_blank")
_HINT_PLACEHOLDER = ("hint_edit_me", "hint_edit_me_lower", "hint_example",
                     "hint_example_spaced", "both_bad")


def config_of(scenario: str) -> LCSASConfig:
    return LCSASConfig(  # type: ignore[arg-type]
        mirror_base_path=Path("/m"), staging_path=Path("/s"),
        db_path=Path("/d"), **{**_REAL, **SCENARIOS[scenario]})


def outcome(printed_on: PrintedOn, scenario: str,
            waived: bool) -> tuple[str, str | None]:
    """("refused", the message) or ("made", the warning logged or None):
    the rule table written out by hand, one page at a time."""
    owner = OWNER.get(scenario)
    no_hint = scenario in _HINT_NONE
    placeholder = scenario in _HINT_PLACEHOLDER
    if printed_on is PrintedOn.DATA_DISC:
        if owner:
            return "refused", f"{owner} Nothing was staged."
        if no_hint or placeholder:
            if waived:
                return "made", WAIVED
            said = HINT_PLACEHOLDER_WAIVABLE if placeholder else HINT_UNSET
            return ("refused", said.format("to stage without one")
                    + " Nothing was staged.")
        return "made", None
    if printed_on is PrintedOn.ESTATE_CARD:
        if owner:
            return "refused", owner
        if (no_hint or placeholder) and not waived:
            said = HINT_PLACEHOLDER_WAIVABLE if placeholder else HINT_UNSET
            return "refused", said.format("to print the card without one")
        return "made", None
    if printed_on is PrintedOn.META_DISC:
        if owner:
            return "refused", f"{owner} Nothing was built."
        if placeholder:  # no flag waives it (#1154)
            return ("refused", HINT_PLACEHOLDER.format("the meta disc")
                    + " Nothing was built.")
        return "made", None
    if printed_on is PrintedOn.PASSWORD_CARD:
        # It prints no owner field (#1144): only the hint is checked.
        if placeholder:
            return ("refused", HINT_PLACEHOLDER.format("the password card")
                    + " No card was printed.")
        return "made", None
    raise AssertionError(printed_on)


@pytest.mark.parametrize("waived", [False, True])
@pytest.mark.parametrize("printed_on", list(PrintedOn))
@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_each_page_refuses_or_makes(caplog, scenario, printed_on, waived):
    config = config_of(scenario)
    kind, said = outcome(printed_on, scenario, waived)
    with caplog.at_level(logging.DEBUG, logger="lcsas"):
        if kind == "refused":
            with pytest.raises(OwnerTextRefusedError) as exc:
                require_owner_text(config, printed_on,
                                   allow_no_password_hint=waived)
            assert str(exc.value) == said
            assert exc.value.recovery_hint == ""
            assert isinstance(exc.value, ConfigError)
            logged: list[tuple[str, str]] = []
        else:
            made = require_owner_text(config, printed_on,
                                      allow_no_password_hint=waived)
            assert made == OwnerText.of(config)
            logged = [("WARNING", said)] if said else []
    # Its one side effect is the waiver's warning (I2).
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == logged


def test_every_page_has_a_row():
    for printed_on in PrintedOn:
        require_owner_text(config_of("real"), printed_on)


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_no_placeholder_is_ever_printed(scenario):
    """I1: a field is as written, or "" when it is a placeholder; the
    hint is "" too when it is not set or only blanks."""
    config = config_of(scenario)
    text = OwnerText.of(config)
    for field, value in dataclasses.asdict(text).items():
        assert "edit me" not in value.lower(), field
        assert " ".join(value.split()) != _EXAMPLE, field
    if scenario in _HINT_NONE or scenario in _HINT_PLACEHOLDER:
        assert text.password_hints == ""
    else:
        # Unchanged, not stripped: the pages wrap it themselves.
        assert text.password_hints is config.key_storage_hints
    for field in ("archive_owner", "archive_description",
                  "technical_contact"):
        raw = getattr(config, field)
        assert getattr(text, field) == ("" if "edit me" in raw.lower()
                                        else raw)


def test_a_blank_owner_field_is_printed_as_written():
    """Only the password hint is left out when it is blanks.  An owner
    field of blanks is printed as written, as before rc16: changing it
    would move what a data disc says (``by    .``), which no decision
    covers.  ``config check`` warns that it is not set."""
    config = dataclasses.replace(config_of("real"), archive_owner="   ")
    assert OwnerText.of(config).archive_owner == "   "
    assert owner_text_report(config).warnings == (
        "[survivability] archive_owner is not set: the discs and the "
        "estate card leave it out.",)


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_config_check_reports_the_data_disc_refusals(scenario):
    """I6: hint first, then the owner fields; no flag and no tail."""
    report = owner_text_report(config_of(scenario))
    want = []
    if scenario in _HINT_NONE:
        want.append(HINT_UNSET.format("to stage without one"))
    if scenario in _HINT_PLACEHOLDER:
        want.append(HINT_PLACEHOLDER_WAIVABLE.format("to stage without one"))
    if scenario in OWNER:
        want.append(OWNER[scenario])
    assert report.errors == tuple(want)


@pytest.mark.parametrize(("owner", "contact", "warned"), [
    ("Ann", "Bob", []),
    ("", "Bob", ["archive_owner"]),
    ("Ann", " ", ["technical_contact"]),
    ("", "", ["archive_owner", "technical_contact"]),
])
def test_config_check_warns_of_a_field_not_set(owner, contact, warned):
    config = dataclasses.replace(config_of("real"), archive_owner=owner,
                                 technical_contact=contact)
    assert owner_text_report(config).warnings == tuple(
        f"[survivability] {key} is not set: the discs and the estate card "
        "leave it out." for key in warned)


# -- the pages: no placeholder reaches one ----------------------------------

def test_no_page_prints_a_placeholder(tmp_path, monkeypatch):
    """Every page that prints owner text, made from a config whose every
    field is a placeholder: none of them shows it.  (The makers refuse
    such a config; this is the pages' own guard, as on the meta disc's
    START_HERE.txt before #1154.)"""
    from tests.unit import test_owner_text_characterization as pages_of

    monkeypatch.setitem(pages_of.PAGE_CONFIGS, "sentinel", {
        "archive_owner": "EDIT ME SENTINEL owner",
        "archive_description": "edit me SENTINEL description",
        "technical_contact": "Edit Me SENTINEL contact",
        "key_storage_hints": "EDIT ME SENTINEL hint",
    })
    for name, page in pages_of.pages(tmp_path, "sentinel").items():
        assert "SENTINEL" not in page, name
    example = tmp_path / "example"
    example.mkdir()
    monkeypatch.setitem(pages_of.PAGE_CONFIGS, "example", {
        **pages_of.PAGE_CONFIGS["real"], "key_storage_hints": _EXAMPLE})
    for name, page in pages_of.pages(example, "example").items():
        assert "Sealed envelope" not in page, name


# -- locality: only the owner text module reads the config's fields --------

_FIELDS = {"archive_owner", "archive_description", "technical_contact",
           "key_storage_hints"}
#: The files that may read them off the config: the loader and the module.
_READERS = {SRC / "config" / "settings.py", SRC / "config" / "owner_text.py"}
#: Outside those, an owner field is read only off an OwnerText, which the
#: pages name owner_text (the hint never: OwnerText calls it password_hints).
_OWNER_TEXT_NAME = "owner_text"


def _reads(path: Path) -> list[tuple[int, str, str]]:
    """(line, field, what it is read off) for each read of a field."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Attribute) and node.attr in _FIELDS:
            found.append((node.lineno, node.attr, ast.unparse(node.value)))
    return found


def test_only_the_owner_text_module_reads_the_fields():
    """The #1154 class of bug: a page that reads the config's field
    itself prints what the module would have left out."""
    stray = [
        f"{path.relative_to(SRC)}:{line}: {off}.{field}"
        for path in sorted(SRC.rglob("*.py")) if path not in _READERS
        for line, field, off in _reads(path)
        if field == "key_storage_hints" or off != _OWNER_TEXT_NAME
    ]
    assert stray == []


def test_the_locality_guard_is_not_vacuous():
    module = {field for _, field, off in
              _reads(SRC / "config" / "owner_text.py") if off == "config"}
    assert module == _FIELDS
    pages = {field for path in SRC.rglob("*.py") if path not in _READERS
             for _, field, off in _reads(path) if off == _OWNER_TEXT_NAME}
    assert pages == _FIELDS - {"key_storage_hints"}
