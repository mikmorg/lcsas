"""``config check`` covers every page that prints owner text (rc16 O2).

For any owner text: when ``config check`` reports no owner-text error,
every page can be made with no flag; and the data disc is refused
exactly when it reports one.  So an owner who fixes what ``config
check`` says is never refused later by ``stage``, ``meta build``,
``estate card`` or ``password card``.
"""

from __future__ import annotations

from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

from lcsas.config.owner_text import (
    OwnerText,
    OwnerTextRefusedError,
    PrintedOn,
    owner_text_report,
    require_owner_text,
)
from lcsas.config.settings import LCSASConfig

from .hypothesis_profile import examples

_EXAMPLE = "Sealed envelope with the family attorney (see my will)"

#: Owner text near every edge: unset, blanks, placeholders in any case
#: and place, the example hint re-spaced, and real text.
_TEXT = st.one_of(
    st.sampled_from([
        "", " ", "\n\t ", "EDIT ME", "edit me", "Edit Me: a name",
        "a name - eDiT mE", "editme", "edit  me", _EXAMPLE,
        "  " + _EXAMPLE.replace(" ", "\n", 2) + " ",
        _EXAMPLE + " and a key", "Ann Example", "  Ask my sister\n  Ann  ",
    ]),
    st.text(max_size=40),
)


def _config(owner: str, description: str, contact: str,
            hint: str) -> LCSASConfig:
    return LCSASConfig(
        mirror_base_path=Path("/m"), staging_path=Path("/s"),
        db_path=Path("/d"), archive_owner=owner,
        archive_description=description, technical_contact=contact,
        key_storage_hints=hint)


def _made(config: LCSASConfig, printed_on: PrintedOn) -> bool:
    try:
        require_owner_text(config, printed_on)
    except OwnerTextRefusedError:
        return False
    return True


@examples(200)
@given(_TEXT, _TEXT, _TEXT, _TEXT)
def test_config_check_covers_every_page(owner, description, contact, hint):
    config = _config(owner, description, contact, hint)
    errors = owner_text_report(config).errors
    if not errors:
        assert all(_made(config, p) for p in PrintedOn)
    assert bool(errors) == (not _made(config, PrintedOn.DATA_DISC))


@examples(200)
@given(_TEXT, _TEXT, _TEXT, _TEXT)
def test_nothing_made_prints_a_placeholder(owner, description, contact,
                                           hint):
    text = OwnerText.of(_config(owner, description, contact, hint))
    for value in (text.archive_owner, text.archive_description,
                  text.technical_contact, text.password_hints):
        assert "edit me" not in value.lower()
    assert " ".join(text.password_hints.split()) != _EXAMPLE
    assert text.password_hints in ("", hint)
