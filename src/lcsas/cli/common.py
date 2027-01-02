"""Helpers the command handlers share: config, catalog path, catalog
connection, confirmation prompts.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from lcsas.exceptions import InputError
from lcsas.log import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from lcsas.config.settings import LCSASConfig
    from lcsas.db.locations import UnknownLocationError
    from lcsas.db.models import Pack

logger = get_logger()


def _validate_config_or_exit(config: object, skip_staging: bool = False) -> bool:
    """Run validate_config() and log all errors.  Returns False if invalid.

    Pass ``skip_staging=True`` for commands (scan, restore) that do not
    write to the staging area and therefore do not need it to exist.
    """
    from lcsas.config.settings import LCSASConfig, validate_config

    if not isinstance(config, LCSASConfig):
        return True  # callers that pass non-config objects skip validation

    errors = validate_config(config)
    if skip_staging:
        errors = [e for e in errors if not e.startswith("[paths] staging ")]
    if errors:
        logger.error(
            "Configuration has %d error(s) — fix before running this command:",
            len(errors),
        )
        for err in errors:
            logger.error("  %s", err)
        return False
    return True


# ---------------------------------------------------------------------------
# Helpers — resolving the context a command runs in (config, catalog, device)
#
# Every command resolves these through the helpers below rather than reaching
# into args or the config directly, so a handler cannot end up addressing a
# different catalog or drive than the rest of the CLI.
# ---------------------------------------------------------------------------

def _default_config_path() -> Path:
    """``$XDG_CONFIG_HOME/lcsas/lcsas.toml``, else
    ``~/.config/lcsas/lcsas.toml`` (#964).  Read at call time."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and os.path.isabs(xdg):
        base = Path(xdg)
    else:
        try:
            base = Path.home() / ".config"
        except (RuntimeError, KeyError):
            # No HOME and no passwd entry (a container run as a bare
            # uid): there is no default path, only the name of one.
            base = Path("~/.config")
    return base / "lcsas" / "lcsas.toml"


def _look_up_config(args: argparse.Namespace) -> None:
    """Fill ``args.config`` when ``--config`` was not given (#964).

    The order is ``--config``, then ``$LCSAS_CONFIG``, then
    :func:`_default_config_path` when a file is there.  ``main`` calls
    this once, before the handler runs, so every handler (and every one
    that reads ``args.config`` itself) sees the same config.
    ``args.config_source`` records where it came from, for the messages:
    ``--config``, ``LCSAS_CONFIG``, ``default`` or None (no config).
    """
    if getattr(args, "config", None):
        args.config_source = "--config"
        return
    env = os.environ.get("LCSAS_CONFIG")
    if env:
        args.config = Path(env)
        args.config_source = "LCSAS_CONFIG"
        return
    default = _default_config_path()
    if default.exists():
        args.config = default
        args.config_source = "default"
        return
    args.config = None
    args.config_source = None


def _no_config_hint() -> str:
    """The three ways to say where the config is (#964)."""
    return (
        "Name the config with --config PATH or the LCSAS_CONFIG "
        f"variable, or put it at {_default_config_path()}."
    )


def _log_no_config(what: str) -> None:
    """The refusal of a command that needs a config and found none."""
    logger.error(f"A config is required for {what}, and none was found.")
    logger.error(f"Hint: {_no_config_hint()}")


def _load_config_opt(args: argparse.Namespace) -> LCSASConfig | None:
    """Load the config ``args.config`` names, else ``None``.

    ``args.config`` is ``--config``, or what :func:`_look_up_config`
    found.  Every handler that accepts an optional config funnels through
    here so config failures — a path that is not there, a file that will
    not parse, a value the loader rejects — surface as an actionable
    ConfigError instead of a bare traceback or a silent fallback to a
    different catalog.
    """
    from lcsas.config.restage import use_collections

    cfg = getattr(args, "config", None)
    if not cfg:
        use_collections(None)
        return None

    import tomllib

    from lcsas.config.settings import load_config
    from lcsas.exceptions import ConfigError

    cfg_path = Path(cfg)
    # Let load_config do the opening — a stat() first would only add a
    # TOCTOU gap for the same answer.
    try:
        config = load_config(cfg_path)
        # #1299: the hints name the collection kept at a location.
        use_collections(config)
        return config
    except FileNotFoundError as e:
        if getattr(args, "config_source", None) == "LCSAS_CONFIG":
            raise ConfigError(
                f"LCSAS_CONFIG names {cfg_path}, which does not exist.",
                recovery_hint="Correct the variable, or unset it.",
            ) from e
        raise ConfigError(
            f"--config path does not exist: {cfg_path}",
            recovery_hint="Check the path.",
        ) from e
    except tomllib.TOMLDecodeError as e:
        # MUST precede the ValueError arm below — TOMLDecodeError is a
        # ValueError subclass, so the order here is load-bearing.
        raise ConfigError(f"Malformed TOML in {cfg_path}: {e}") from e
    except OSError as e:
        raise ConfigError(f"Cannot read config {cfg_path}: {e}") from e
    except ValueError as e:
        # load_config rejects bad *values* with ValueError — today only an
        # unknown [defaults].media_type, which already names the valid set
        # in its message.  Without this arm a plain typo in the owner's
        # TOML reaches main()'s generic handler and is reported as
        # "Unexpected error:", which reads like an internal crash rather
        # than the one-word fix it is (#429).
        raise ConfigError(
            f"Invalid value in {cfg_path}: {e}",
            recovery_hint="Correct the offending key in the config file.",
        ) from e


def _resolve_db_path(
    args: argparse.Namespace,
    config: object | None = None,
) -> Path:
    """Resolve the catalog path from CLI args or config.

    Priority: ``--catalog`` flag > config ``[paths].catalog``.  With
    neither, a :class:`ConfigError` that names the ways to give one
    (#964): there is no current-folder fallback, which made a forgotten
    ``--config`` create ``./catalog.db`` wherever the owner stood.

    *config* is an optimisation, not a switch: handlers that already
    loaded it pass it in to avoid a second parse.  When it is omitted this
    still honours the config, because a handler that forgets to load one
    must not end up addressing a *different* catalog than the rest of the
    CLI.
    """
    if getattr(args, "db", None):
        return Path(args.db)
    if config is None:
        config = _load_config_opt(args)
    if config is not None and hasattr(config, "db_path"):
        return Path(config.db_path)
    from lcsas.exceptions import ConfigError

    raise ConfigError(
        "No config found, so no catalog is named.",
        recovery_hint=(
            f"{_no_config_hint()}  Or name the catalog with --catalog PATH."
        ),
    )


def _resolve_device(
    args: argparse.Namespace,
    config: object | None = None,
) -> str:
    """Resolve the optical device from CLI args, config, or default.

    Priority: ``--device`` flag > config ``optical_device`` > ``/dev/sr0``.

    Commands that resolve a device must leave ``--device`` defaulting to
    ``None`` in the parser; a hard-coded parser default is indistinguishable
    from an owner's choice here and would shadow the configured drive.
    """
    device = getattr(args, "device", None)
    if device:
        return str(device)
    if config is None:
        config = _load_config_opt(args)
    configured = getattr(config, "optical_device", None)
    if configured:
        return str(configured)
    return "/dev/sr0"


def _resolve_lock_timeout(args: argparse.Namespace) -> float | None:
    """Resolve the catalog-lock wait timeout in seconds.

    Priority: ``--lock-timeout`` flag > ``LCSAS_LOCK_TIMEOUT`` env >
    ``None`` (wait forever, the interactive default).
    """
    val: float | None = getattr(args, "lock_timeout", None)
    if val is not None:
        return float(val)
    env = os.environ.get("LCSAS_LOCK_TIMEOUT")
    if env:
        try:
            return float(env)
        except ValueError:
            logger.warning(
                "Ignoring invalid LCSAS_LOCK_TIMEOUT=%r (not a number).", env
            )
    return None


def _old_catalog_beside(db_path: Path) -> Path | None:
    """An ``archive.db`` beside a missing catalog path, or None.

    The master catalog's default name was ``archive.db`` until rc11
    (#934).  An install that renamed ``[paths] catalog`` but not the file
    has one there.
    """
    old = db_path.with_name("archive.db")
    if db_path.name != "archive.db" and old.exists():
        return old
    return None


def _no_catalog_hint(db_path: Path | str) -> str:
    """The two ways out of "No catalog at X" (#1004).

    An owner whose master catalog is lost must not be sent to ``lcsas
    init``: an empty catalog gives every repository a new id, and the
    next ``stage`` burns everything again beside the discs that carry
    the old ids.
    """
    return (
        "for a NEW archive, run `lcsas init`.\n"
        "If this archive already has burned discs, do NOT run init: "
        "rebuild the catalog\n"
        "from the discs with `lcsas catalog rebuild <disc folder>... "
        f"--output {db_path}`."
    )


#: What ``lcsas init`` says before it creates a catalog (#1004).
_EMPTY_CATALOG_NOTE = (
    "This creates an EMPTY catalog. If this archive already has burned "
    "discs, stop and run `lcsas catalog rebuild` instead."
)


def _missing_catalog_hint(db_path: Path) -> str:
    """The hint for a catalog path that does not exist."""
    old = _old_catalog_beside(db_path)
    if old is None:
        return _no_catalog_hint(db_path)
    return (
        f"{old} is there: the master catalog's default name changed "
        "from archive.db to catalog.db (#934).  Rename that file to "
        f"{db_path.name}, or point [paths] catalog at it.  Do not run "
        "`lcsas init`, which starts an empty catalog."
    )


def _refuse_beside_old_catalog(db_path: Path | str) -> None:
    """Refuse to create *db_path* while an old ``archive.db`` is beside it.

    A new, empty catalog there would hide every volume of the real one.
    """
    from lcsas.exceptions import CatalogError

    db_str = str(db_path)
    if db_str == ":memory:" or Path(db_str).exists():
        return
    if _old_catalog_beside(Path(db_str)) is not None:
        raise CatalogError(
            f"No catalog at {db_path}.",
            recovery_hint=_missing_catalog_hint(Path(db_str)),
        )


def _open_existing_catalog(
    db_path: Path | str, *, reading: bool = False,
) -> sqlite3.Connection:
    """Open a catalog read-only-ish, failing if it does not yet exist.

    Read-only commands must NOT create the catalog as a side effect (that
    masks a missing/mistyped path and writes outside the lock).  This opens
    an existing catalog and verifies its schema without migrating it; an
    uninitialized path raises :class:`CatalogError` with the two ways
    out: ``lcsas init`` for a new archive, ``lcsas catalog rebuild`` for
    one that has burned discs (:func:`_no_catalog_hint`).  *reading* also
    opens a file that cannot be written, as on a mounted disc (#1222).
    """
    from lcsas.db.connection import get_connection
    from lcsas.db.schema import get_schema_version
    from lcsas.exceptions import CatalogError

    db_str = str(db_path)
    if db_str != ":memory:" and not Path(db_str).exists():
        raise CatalogError(
            f"No catalog at {db_path}.",
            recovery_hint=_missing_catalog_hint(Path(db_str)),
        )
    conn = get_connection(db_path, reading=reading)
    if get_schema_version(conn) == 0:
        conn.close()
        raise CatalogError(
            f"No catalog at {db_path}.",
            recovery_hint=_no_catalog_hint(db_path),
        )
    _refuse_too_old_or_close(conn)
    return conn


def _note_newer_catalog(conn: sqlite3.Connection, db_path: Path | str) -> None:
    """One line when a command that does not migrate reads a catalog newer
    than this code (#968): writing commands refuse it, and what a read
    shows may leave out what the newer version records."""
    from lcsas.db.schema import CURRENT_SCHEMA_VERSION, get_schema_version

    version = get_schema_version(conn)
    if version > CURRENT_SCHEMA_VERSION:
        logger.warning(
            "Note: the catalog at %s is schema v%d, newer than this LCSAS "
            "(v%d). What this command shows may be incomplete; use a newer "
            "LCSAS.", db_path, version, CURRENT_SCHEMA_VERSION,
        )


def _refuse_too_old_or_close(conn: sqlite3.Connection) -> None:
    """Refuse a catalog older than this build migrates (#822), as
    ``ensure_schema`` does for a write.  A command that reads without
    migrating met it as "no such column" instead (#968)."""
    from lcsas.db.schema import refuse_too_old

    try:
        refuse_too_old(conn)
    except Exception:
        conn.close()
        raise


_CatalogMode = Literal[
    "create", "write", "write-existing", "read", "unlocked",
]


@contextmanager
def _open_catalog(
    args: argparse.Namespace,
    config: object | None = None,
    *,
    mode: _CatalogMode = "write",
    db_path: Path | None = None,
    reads_mirrors: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Open the catalog a command addresses; close it (and the lock) on exit.

    *reads_mirrors*: hold the mirrors lock too (shared), taken before the
    catalog lock, so that no backup job that takes it writes meanwhile
    (:mod:`lcsas.packs.mirrors_lock`).  For the modes that take the
    catalog lock; ``--lock-timeout`` bounds each wait.

    The path is *db_path* when the handler already has it, else
    :func:`_resolve_db_path` of *args* and *config*.  Only ``create``
    makes a catalog that is not there (#941, #964): for every other mode
    a missing or uninitialised catalog is a :class:`CatalogError` ("No
    catalog at X." with :func:`_no_catalog_hint`), so a mistyped path is
    an error and not a new, empty catalog.  *mode*:

    ``create``
        ``lcsas init`` alone.  Take the catalog lock, create the catalog
        when it is not there, and bring its schema up to date.  Before
        it creates one it says so (``_EMPTY_CATALOG_NOTE``, #1004); it
        asks nothing, so ``init`` stays non-interactive.
    ``write`` (the default), ``write-existing``
        Take the catalog lock (waiting up to ``--lock-timeout``) and bring
        the schema up to date.  The two are the same since #964.
    ``read``
        No lock.  The catalog is not migrated, and may be a file that
        cannot be written, as on a mounted disc
        (:func:`_open_existing_catalog`).
    ``unlocked``
        As ``read``.  Only ``session list`` opens it this way, as it did
        before this helper existed.  No command migrates the catalog
        without the lock: ``volume impact`` did, and now reads (#1214),
        since an upgrade first copies the catalog under the lock (#1203).

    ``create`` refuses too while an ``archive.db`` (the catalog's default
    name before rc11, #934) sits beside the missing path: that is an
    install whose config was renamed but not its catalog file, and a new,
    empty catalog beside the real one would hide every volume
    (:func:`_refuse_beside_old_catalog`).
    """
    from lcsas.db.connection import locked_connection
    from lcsas.db.schema import ensure_schema

    if db_path is None:
        db_path = _resolve_db_path(args, config)
    _refuse_beside_old_catalog(db_path)
    if mode in ("create", "write", "write-existing"):
        if mode != "create":
            _open_existing_catalog(db_path).close()
        elif str(db_path) != ":memory:" and not Path(db_path).exists():
            logger.warning(_EMPTY_CATALOG_NOTE)
        timeout = _resolve_lock_timeout(args)
        from lcsas.packs.mirrors_lock import reading_mirrors
        with (
            reading_mirrors(db_path, timeout=timeout) if reads_mirrors
            else nullcontext(),
            locked_connection(db_path, timeout=timeout) as conn,
        ):
            ensure_schema(conn)
            yield conn
        return
    # _open_existing_catalog refuses a catalog too old to read (#968).
    conn = _open_existing_catalog(db_path, reading=True)
    try:
        _note_newer_catalog(conn, db_path)
        yield conn
    finally:
        conn.close()


def _confirm(prompt: str, answer: str = "yes") -> bool:
    """Ask *prompt* on the terminal: True when the reply is *answer*.

    The reply is compared stripped and in any case.  EOFError (no terminal:
    input is redirected) reaches the caller, which words that refusal and
    its exit code.
    """
    return input(prompt).strip().lower() == answer


def _unresolved_repo_warning(
    conn: sqlite3.Connection, name: str, config: LCSASConfig | None,
) -> str:
    """The warning for a ``--repo`` *name* no catalog repository answers to.

    #997: a ``[repos.<name>]`` table whose key differs from the catalog
    name joins its repository by the key file in its mirror (the config
    join at ``Reads.KEY_FILES``, #982) until ``scan`` records the mirror
    path.  Before that first ``scan`` (a catalog rebuilt from discs has
    no mirror paths) it is registered all the same: say to run ``scan``,
    not that it is unknown.  Every table's ``keys/`` is probed with a
    time bound first, so a stale mount of another table cannot hang the
    command (#427).
    """
    if config is not None and name in config.repositories:
        from lcsas.config.table_join import Reads, TableJoin
        from lcsas.utils.fs import MIRROR_PROBE_TIMEOUT_S

        join = TableJoin.of(conn, config, reads=Reads.KEY_FILES,
                            probe_timeout=MIRROR_PROBE_TIMEOUT_S)
        if name in join.refused:
            return f"{join.refused[name]} Skipping '{name}'."
        placed = join.repository(name)
        if placed is not None:
            return (
                f"repository '{name}' is the catalog repository "
                f"'{placed.name}' (its mirror holds the key file the catalog "
                f"recorded for it), but 'lcsas scan' has not joined "
                f"[repos.{name}] to it yet: run 'lcsas scan' first. "
                f"Skipping '{name}'."
            )
        if name in join.unanswered:
            return (
                f"repository '{name}': the mirror "
                f"{config.repositories[name].mirror_path} of [repos.{name}] "
                f"did not answer, so its key files could not tell which "
                f"catalog repository it is. Mount it, or wait for it, and "
                f"run the command again. Skipping '{name}'."
            )
        reason = join.unknown_reason(name)
        if reason is not None:
            # A table left open by another mirror, or by the time bound.
            return (
                f"repository '{name}': which catalog repository "
                f"[repos.{name}] is could not be told: {reason}. Mount the "
                f"mirrors, or wait for them, and run the command again. "
                f"Skipping '{name}'."
            )
        pathless = [r.name for r in join.repositories if not r.mirror_path]
        if pathless:
            return (
                f"repository '{name}' is not in the catalog by that name, "
                f"and the catalog has no mirror path for "
                f"{', '.join(repr(n) for n in pathless)} (a catalog rebuilt "
                f"from discs): run 'lcsas scan' first; it joins "
                f"[repos.{name}] to its catalog repository or says what to "
                f"do. Skipping '{name}'."
            )
    return f"repository '{name}' not registered in the catalog, skipping."


def _resolve_repo_names_to_ids(
    conn: sqlite3.Connection,
    names: list[str] | None,
    config: LCSASConfig | None = None,
) -> list[str] | None:
    """Map owner-facing repository *names* to catalog repo_ids (UUIDs).

    Each name is found on the config join (:meth:`TableJoin.find`, #687,
    #1156): a ``[repos.<name>]`` table name means its table's repository,
    any other word a catalog name or ID.  Nothing but the catalog and
    lcsas.toml is read (#427).  Returns ``None`` when *names* is ``None``
    (no filter).  Raises InputError when a name maps to no registered
    repository, with a warning for each such name; when one matches more
    than one repository (#685); or when it names a refused table.
    """
    if names is None:
        return None
    from lcsas.config.table_join import Reads, TableJoin

    join = TableJoin.of(conn, config, reads=Reads.NONE)
    ids: list[str] = []
    bad: list[str] = []
    for n in names:
        repo = join.find(n)
        if repo is None:
            bad.append(n)
            logger.warning("%s", _unresolved_repo_warning(conn, n, config))
        else:
            if repo.repo_id not in ids:
                ids.append(repo.repo_id)
    if bad:
        # As 'scan --repo' (#516): a stage without the mistyped one made
        # discs that lack a repository the owner asked for.  #1009: the
        # warnings above say why for each (#997: one may be registered and
        # wait for 'lcsas scan'), so not "none exist".
        raise InputError(
            f"These repositories cannot be used: "
            f"{', '.join(bad)} (see above). Nothing was done."
        )
    return ids


def _oldest_pack_text(packs: Iterable[Pack]) -> str:
    """How long the oldest of *packs* has been in the catalog (#1299), as
    :func:`_oldest_text` says it: how far a location lags."""
    return _oldest_text(p.created_at for p in packs)


def _oldest_text(dates_recorded: Iterable[str]) -> str:
    """The oldest of *dates_recorded*, as "recorded 2026-03-01, 120 days
    ago"; "" when no date can be read."""
    from datetime import UTC, datetime

    from lcsas.utils.timestamps import parse_utc

    dates = [d for text in dates_recorded
             if (d := parse_utc(text)) is not None]
    if not dates:
        return ""
    oldest = min(dates)
    days = max(0, (datetime.now(UTC) - oldest).days)
    return (f"recorded {oldest.date().isoformat()}, {days} "
            f"day{'' if days == 1 else 's'} ago")


def _config_if_loadable(args: argparse.Namespace) -> LCSASConfig | None:
    """``--config`` when it loads, else None: for commands that only use it
    as a hint (the mirror path of ``[repos.<name>]``) and work with ``--catalog``
    alone, so a broken config must not stop them."""
    try:
        return _load_config_opt(args)
    except Exception:  # noqa: BLE001 - advisory only
        return None


def estate_card_reminder(args: argparse.Namespace, tail: str) -> str:
    """The line that follows a change the estate card shows (#1032 Q7/Q11).

    ``repo add``, ``password split`` and ``repo retire`` print it last, on
    stdout, after they succeed.  The lead is the same for all three; *tail*
    says what the new card shows ("so it names repository photos").  The
    command repeats the ``--config``/``--catalog`` the owner typed, so it
    reads the same archive, and writes to the file the last card went to
    (#1227).
    """
    import shlex

    last = _last_estate_card(args)
    output = (shlex.quote(str(last)) if last is not None
              else f"{_CARDS_FOLDER}/estate-card.txt")
    return (
        f"Next: print the estate card again (lcsas{_typed_globals(args)} "
        f"estate card --output {output}) {tail}."
    )


#: For the owner to fill in when no card was written to a file yet
#: (#1227): never the folder the command happens to be typed in.
_CARDS_FOLDER = "<your cards folder>"


def _last_estate_card(args: argparse.Namespace) -> Path | None:
    """The file the owner's last estate card was written to, or None."""
    from lcsas.cli.commands.estate import printed_card_path

    try:
        db_path = _resolve_db_path(args)
    except Exception:  # noqa: BLE001 - advisory only, as _config_if_loadable
        return None
    return printed_card_path(db_path)


def password_card_reminder(
    args: argparse.Namespace, name: str, split: bool,
) -> str:
    """The line ``repo add`` prints before the estate card's (#1009): the
    new repository's password needs its own card, or its share cards
    when lcsas.toml says its password is split.  *name* is its
    ``[repos.<name>]`` key, as ``--repo`` takes it."""
    import shlex

    repo = shlex.quote(name)
    if split:
        return (
            f"Next: split its password into share cards (lcsas"
            f"{_typed_globals(args)} password split --repo {repo}): "
            f"lcsas.toml says it is split."
        )
    # Beside the estate card, when that was written to a file (#1227).
    file = f"password-card-{name}.txt"
    last = _last_estate_card(args)
    output = (shlex.quote(str(last.with_name(file))) if last is not None
              else f"{_CARDS_FOLDER}/{shlex.quote(file)}")
    return (
        f"Next: make its password card (lcsas{_typed_globals(args)} password "
        f"card --repo {repo} --output {output}) and write "
        f"the password on it by hand."
    )


def _typed_globals(
    args: argparse.Namespace, *, config_loaded: bool = True,
) -> str:
    """The ``--config``/``--catalog`` the owner typed, for a printed
    command that must read the same archive.  When the config did not
    load (*config_loaded* false), ``--config <your lcsas.toml>`` for the
    owner to fill in."""
    import shlex

    globals_ = ""
    if not config_loaded:
        globals_ = " --config <your lcsas.toml>"
    elif getattr(args, "config_source", None) == "--config":
        globals_ = f" --config {shlex.quote(str(args.config))}"
    if getattr(args, "db", None):
        globals_ += f" --catalog {shlex.quote(str(args.db))}"
    return globals_


def _no_drive_message(device: str) -> str:
    """What to say when the optical drive path does not exist (#1009).

    A missing path means no drive there, not a missing disc: name the
    ways to point at the right drive, and the drives this computer has.
    """
    import glob

    found = sorted(glob.glob("/dev/sr[0-9]*"))
    drives = (f" Optical drives found here: {', '.join(found)}." if found
              else " No optical drive (/dev/sr*) was found on this computer.")
    return (
        f"No optical drive at {device}: that path does not exist.{drives} "
        f"Connect the drive, or name it with --device (or optical_device "
        f"in [defaults] of lcsas.toml). Nothing was burned."
    )


def unknown_location_message(
    exc: UnknownLocationError, registered: Sequence[str] | None = None,
) -> str:
    """The one text for a location that is not in the catalog, for a
    command that does not create it (#1216): the close matches, and the
    *registered* names when given.  The caller says before it where the
    name came from, and after it what to do or what was not done."""
    hint = (f" (did you mean: {', '.join(exc.suggestions)}?)"
            if exc.suggestions else "")
    text = f"location '{exc.name}' is not registered{hint}."
    if registered is None:
        return text
    if not registered:
        return f"{text} No location is registered yet."
    return f"{text} Registered locations: {', '.join(registered)}."
