"""Owner text: what the owner writes in ``[survivability]`` for LCSAS to
print, and which pages refuse it.

*Owner text* is ``archive_owner``, ``archive_description``,
``technical_contact`` and the *password hint* (``password_hints``, where
the password is kept).  It is printed on every data disc, the meta
disc and the cards (a share card has only ``archive_owner`` and
``archive_description``, #1220), and a burned disc can never be
changed.  So it is printed exactly as written, or left out:
never as a *placeholder*.  A placeholder is text that still holds the
config template's ``EDIT ME`` (any case); for the password hint, the
example text of the config docs is one too (#960, #1009, #1144, #1154).

Two questions, one answer each:

* **What may a page print?**  :meth:`OwnerText.of`: each field as the
  owner wrote it, or "" when it is not set or is a placeholder.  The
  password hint is also "" when it is only blanks (#960).  Every page
  that prints owner text reads it here, never the config's fields.
* **May this page be made?**  :func:`require_owner_text`, called once by
  the command that makes it, before anything is made: it raises
  :class:`OwnerTextRefusedError` with the one problem to fix.  Which problems
  refuse which page is one row per :class:`PrintedOn` (the table at the
  end of this module).  ``config check`` reports every problem any row
  can refuse (:func:`owner_text_report`).  The share cards have no row:
  ``password split`` refuses nothing for owner text, and leaves out a
  placeholder.

The order of the checks: a placeholder in an owner field first (no flag
covers it: the way out is to replace the text, or remove the key), then
the password hint.  ``--allow-no-password-hint`` waives only a missing
or placeholder hint, and only for the data disc and the estate card;
the disc then says no hint was given.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from lcsas.exceptions import ConfigError
from lcsas.log import get_logger

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig

logger = get_logger()

# #960: the example hint of load_config's docstring; an owner who copied
# it has not written a hint of their own.
_EXAMPLE_PASSWORD_HINT = "Sealed envelope with the family attorney (see my will)"

#: The owner fields, in the order the refusals name them.
_OWNER_FIELDS = ("archive_owner", "archive_description", "technical_contact")


class PrintedOn(enum.Enum):
    """A page that prints owner text, by what makes it."""

    #: Made by ``stage`` and ``consolidate --execute``.
    DATA_DISC = "data disc"
    #: Made by ``meta build``.
    META_DISC = "meta disc"
    #: Made by ``estate card``.
    ESTATE_CARD = "estate card"
    #: Made by ``password card``.
    PASSWORD_CARD = "password card"


def _is_placeholder(text: str) -> bool:
    # The words, not the letters: "Credit me" is an owner's own text.
    return re.search(r"\bedit me\b", text, re.IGNORECASE) is not None


def _usable_hint(hint: str) -> str:
    """*hint* as written, or "" when it is no hint: blank, or a
    placeholder (``EDIT ME``, or the example text, with its blanks
    collapsed)."""
    stripped = hint.strip()
    if not stripped or _is_placeholder(stripped):
        return ""
    if " ".join(stripped.split()) == _EXAMPLE_PASSWORD_HINT:
        return ""
    return hint


@dataclass(frozen=True)
class OwnerText:
    """The owner text a page may print; "" means leave it out."""

    archive_owner: str
    archive_description: str
    technical_contact: str
    password_hints: str

    @classmethod
    def of(cls, config: LCSASConfig) -> OwnerText:
        """The owner text of *config*: each field as written, or "" when
        it is a placeholder; the password hint also "" when it is
        missing or blank.  Never raises."""
        def owner_field(value: str) -> str:
            return "" if _is_placeholder(value) else value

        return cls(
            archive_owner=owner_field(config.archive_owner),
            archive_description=owner_field(config.archive_description),
            technical_contact=owner_field(config.technical_contact),
            password_hints=_usable_hint(config.key_storage_hints or ""),
        )


class OwnerTextRefusedError(ConfigError):
    """A page cannot be made with the config's owner text.  The message
    is the whole refusal; ``main()`` prints it and returns 1."""


@dataclass(frozen=True)
class OwnerTextReport:
    """What ``config check`` says about the owner text: each error is
    one problem some page refuses; each warning a field left out."""

    errors: tuple[str, ...]
    warnings: tuple[str, ...]


class _Hint(enum.Enum):
    """What a page does with a password hint that is no hint."""

    #: Refused; ``--allow-no-password-hint`` waives it.
    REFUSE_WAIVABLE = "refuse, waivable"
    #: Refused; no flag waives it.
    REFUSE = "refuse"
    #: Made: the page leaves the hint out.
    ALLOW = "allow"


@dataclass(frozen=True)
class _Row:
    """Which problems refuse a page, and the words of its refusals."""

    owner_fields: bool
    hint_missing: _Hint
    hint_placeholder: _Hint
    #: The page, in the placeholder-hint refusal: "It is printed on ...".
    printed_on: str
    #: The sentence after every refusal ("" for none).
    tail: str
    #: The end of the missing-hint refusal: "... --allow-no-password-hint
    #: <override>."
    override: str
    #: Logged when the waiver was used ("" for none).
    override_warning: str


_ROWS: dict[PrintedOn, _Row] = {
    PrintedOn.DATA_DISC: _Row(
        owner_fields=True,
        hint_missing=_Hint.REFUSE_WAIVABLE,
        hint_placeholder=_Hint.REFUSE_WAIVABLE,
        printed_on="",
        tail="Nothing was staged.",
        override="to stage without one",
        override_warning=(
            "Staging with no password hint (--allow-no-password-hint): the "
            "discs say no hint was given."),
    ),
    PrintedOn.META_DISC: _Row(
        owner_fields=True,
        hint_missing=_Hint.ALLOW,
        hint_placeholder=_Hint.REFUSE,
        printed_on="the meta disc",
        tail="Nothing was built.",
        override="",
        override_warning="",
    ),
    PrintedOn.ESTATE_CARD: _Row(
        owner_fields=True,
        hint_missing=_Hint.REFUSE_WAIVABLE,
        hint_placeholder=_Hint.REFUSE_WAIVABLE,
        printed_on="",
        tail="",
        override="to print the card without one",
        override_warning="",
    ),
    PrintedOn.PASSWORD_CARD: _Row(
        owner_fields=False,
        hint_missing=_Hint.ALLOW,
        hint_placeholder=_Hint.REFUSE,
        printed_on="the password card",
        tail="No card was printed.",
        override="",
        override_warning="",
    ),
}

#: The row ``config check`` reports, with no flag and no tail: it
#: refuses every problem any row refuses (I6 in the tests).
_CHECK_ROW = _ROWS[PrintedOn.DATA_DISC]


def _owner_field_problem(config: LCSASConfig) -> str | None:
    """Why an owner field cannot be printed (#1009), or None."""
    keys = [key for key in _OWNER_FIELDS
            if _is_placeholder(getattr(config, key))]
    if not keys:
        return None
    named = " and ".join(
        [", ".join(keys[:-1]), keys[-1]] if len(keys) > 1 else keys)
    return (
        f"[survivability] {named} still "
        f"{'says' if len(keys) == 1 else 'say'} EDIT ME. "
        f"{'It is' if len(keys) == 1 else 'They are'} printed on every disc "
        f"and on the estate card. Replace the text in lcsas.toml, or remove "
        f"the key to leave it off."
    )


def _missing_hint(row: _Row) -> str:
    return (
        "[survivability] password_hints is not set. It is printed on every "
        "disc and is how the heir finds the password. Set it in lcsas.toml, "
        f"or pass --allow-no-password-hint {row.override}."
    )


def _placeholder_hint(row: _Row, *, waivable: bool) -> str:
    if waivable:
        return (
            "[survivability] password_hints still holds a placeholder (EDIT "
            "ME or the example text). It is printed on every disc and is "
            "how the heir finds the password. Replace it in lcsas.toml with "
            "where the password is kept, or pass --allow-no-password-hint "
            f"{row.override}."
        )
    return (
        "[survivability] password_hints still holds a placeholder (EDIT ME "
        f"or the example text). It is printed on {row.printed_on} and on "
        "every disc, and it is how the heir finds the password. Replace it "
        "in lcsas.toml with where the password is kept."
    )


def _hint_problem(
    config: LCSASConfig, row: _Row, *, waived: bool,
) -> tuple[str | None, bool]:
    """(the refusal of *config*'s password hint on *row*'s page or None,
    whether the waiver was used)."""
    hint = config.key_storage_hints or ""
    if _usable_hint(hint):
        return None, False
    rule = row.hint_missing if not hint.strip() else row.hint_placeholder
    if rule is _Hint.ALLOW:
        return None, False
    if rule is _Hint.REFUSE_WAIVABLE:
        if waived:
            return None, True
        return (_placeholder_hint(row, waivable=True) if hint.strip()
                else _missing_hint(row)), False
    return _placeholder_hint(row, waivable=False), False


def _with_tail(message: str, row: _Row) -> str:
    return f"{message} {row.tail}" if row.tail else message


def require_owner_text(
    config: LCSASConfig,
    printed_on: PrintedOn,
    *,
    allow_no_password_hint: bool = False,
) -> OwnerText:
    """The owner text to print on the page *printed_on*, or raise
    :class:`OwnerTextRefusedError` naming the one problem to fix first.

    Call it once, before anything is made.  It reads nothing but
    *config*.  When ``allow_no_password_hint`` waives a missing or
    placeholder hint, the page's warning (the data disc's) is logged.
    """
    row = _ROWS[printed_on]
    if row.owner_fields:
        problem = _owner_field_problem(config)
        if problem is not None:
            raise OwnerTextRefusedError(_with_tail(problem, row))
    problem, waived = _hint_problem(
        config, row, waived=allow_no_password_hint)
    if problem is not None:
        raise OwnerTextRefusedError(_with_tail(problem, row))
    if waived and row.override_warning:
        logger.warning("%s", row.override_warning)
    return OwnerText.of(config)


def owner_text_report(config: LCSASConfig) -> OwnerTextReport:
    """What ``config check`` reports about *config*'s owner text.

    The errors are the data disc's refusals, with no flag and no tail:
    the password hint first, then the owner fields.  With no error,
    every page can be made.  The warnings name ``archive_owner`` and
    ``technical_contact`` when they are not set.
    """
    errors = [
        problem for problem in (
            _hint_problem(config, _CHECK_ROW, waived=False)[0],
            _owner_field_problem(config),
        )
        if problem is not None
    ]
    warnings = tuple(
        f"[survivability] {key} is not set: the discs and the estate card "
        "leave it out."
        for key in ("archive_owner", "technical_contact")
        if not getattr(config, key).strip()
    )
    return OwnerTextReport(errors=tuple(errors), warnings=warnings)
