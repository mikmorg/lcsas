"""CRUD for the key_escrow table — durable record of `lcsas password split` (KEY-08).

Whether burned discs print instructions for combining shares, and the K/N
they claim, used to come solely from hand-edited ``lcsas.toml`` fields.
This table records the split that was *actually* performed so disc text can
be derived from it and the burn pipeline can abort on config drift.

The table is optional on read paths: it arrived at schema v9, and v≤8 disc
catalogs (and any catalog opened before ``migrate()`` runs) may lack it.
:func:`get_split` tolerates the missing table so restore/rebuild code never
crashes on an old catalog.

A split is keyed by the catalog repo_id (the UUID ``repo add`` assigns), the
ID the packs being staged carry.  Earlier builds keyed it by the repository's
name instead (#571); :func:`get_split_for_repo` still honours such a record,
so every reader goes through it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from lcsas.db.models import KeyEscrow
from lcsas.utils.timestamps import utc_now

if TYPE_CHECKING:
    # A type only: nothing under db/ imports config at run time.
    from lcsas.config.table_join import TableJoin


def _table_exists(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='key_escrow'"
    ).fetchone()
    return row is not None


def can_record_splits(conn: sqlite3.Connection) -> bool:
    """True when the catalog has a ``key_escrow`` table (schema v9+).

    On such a catalog, no record for a repository means no split was
    recorded for it: the burn's drift guard says the cards were never
    made.  A catalog without the table (before v9) cannot tell.
    """
    return _table_exists(conn)


def _row_to_escrow(row: sqlite3.Row) -> KeyEscrow:
    return KeyEscrow(
        repo_id=row["repo_id"],
        threshold=row["threshold"],
        shares=row["shares"],
        slip39_id=row["slip39_id"],
        split_at=row["split_at"],
    )


def record_split(
    conn: sqlite3.Connection,
    repo_id: str,
    threshold: int,
    shares: int,
    slip39_id: int,
    *,
    split_at: str | None = None,
    commit: bool = True,
) -> KeyEscrow:
    """Record (or replace, on rotation) the split state for *repo_id*.

    *repo_id* is the catalog repo_id, not the repository's name.
    Replace-on-conflict means re-splitting a repository's password
    overwrites the prior record — the newest split is the one heirs should
    follow.
    """
    if split_at is None:
        split_at = utc_now()
    conn.execute(
        """INSERT INTO key_escrow
               (repo_id, threshold, shares, slip39_id, split_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(repo_id) DO UPDATE SET
               threshold = excluded.threshold,
               shares    = excluded.shares,
               slip39_id = excluded.slip39_id,
               split_at  = excluded.split_at""",
        (repo_id, threshold, shares, slip39_id, split_at),
    )
    if commit:
        conn.commit()
    got = get_split(conn, repo_id)
    assert got is not None  # just inserted  # noqa: S101
    return got


def get_split(conn: sqlite3.Connection, repo_id: str) -> KeyEscrow | None:
    """Return the recorded split for *repo_id*, or None.

    Tolerates a missing ``key_escrow`` table (v≤8 / pre-migration catalogs):
    returns None rather than raising, so read paths stay safe on old shapes.
    """
    if not _table_exists(conn):
        return None
    row = conn.execute(
        "SELECT * FROM key_escrow WHERE repo_id = ?", (repo_id,)
    ).fetchone()
    return _row_to_escrow(row) if row else None


def _repo_name(conn: sqlite3.Connection, repo_id: str) -> str | None:
    """The repository's name for *repo_id*, or None if it is not registered."""
    try:
        row = conn.execute(
            "SELECT name FROM repositories WHERE repo_id = ?", (repo_id,)
        ).fetchone()
    except sqlite3.OperationalError:  # no repositories table: not a catalog
        return None
    return row["name"] if row else None


def recorded_splits(
    conn: sqlite3.Connection, config_names: Mapping[str, str]
) -> dict[str, tuple[int, int]]:
    """``(K, N)`` of each recorded split, by table name (#587, KEY-08).

    *config_names* maps catalog ``repo_id`` to table name (the config
    join's :meth:`~lcsas.config.table_join.TableJoin.config_names`).
    Repositories with no recorded split are left out.
    """
    out: dict[str, tuple[int, int]] = {}
    for repo_id, key in config_names.items():
        record = get_split_for_repo(conn, repo_id)
        if record is not None:
            out[key] = (record.threshold, record.shares)
    return out


def recorded_splits_by_name(
    conn: sqlite3.Connection, join: TableJoin,
) -> dict[str, tuple[int, int]]:
    """``(K, N)`` of each configured repository's recorded split, by table
    name, on the config *join* of *conn*.

    For readers outside the burn (meta disc, estate card).  The record
    wins (#1160 decision 7), read by the catalog row: a retired
    repository with no table joined to it whose name a refused table has
    (``join.named_table``, decision 13) shows its record on that table's
    line, so the refusal never puts the config's K/N there.  A table
    placed on another repository is that repository's line, and never
    shows a retired one's record (#1156).  A table the join leaves
    unplaced (not refused) is still looked up by its name: splits
    recorded before #571 were keyed by name.
    """
    from lcsas.db.repos import REPO_STATUS_RETIRED

    out = recorded_splits(conn, join.config_names())
    for repo in join.repositories:
        if (repo.status != REPO_STATUS_RETIRED
                or join.table(repo.repo_id) is not None):
            continue
        named = join.named_table(repo.repo_id)
        record = (get_split_for_repo(conn, repo.repo_id)
                  if named is not None else None)
        if named is not None and record is not None:
            out[named.name] = (record.threshold, record.shares)
    for key in join.unplaced_tables():
        record = get_split(conn, key)
        if record is not None:
            out[key] = (record.threshold, record.shares)
    return out


def get_split_for_repo(
    conn: sqlite3.Connection, repo_id: str
) -> KeyEscrow | None:
    """Return the recorded split for the repository with catalog *repo_id*.

    Looks under *repo_id* first.  If nothing is there, looks under the
    repository's name: builds before #571 recorded the split under the
    name given to ``password split --repo``.  Every reader of a split uses this,
    never :func:`get_split` with a bare ID.
    """
    record = get_split(conn, repo_id)
    if record is not None:
        return record
    name = _repo_name(conn, repo_id)
    if name is None or name == repo_id:
        return None
    return get_split(conn, name)


def clear_split(
    conn: sqlite3.Connection, repo_id: str, *, commit: bool = True
) -> None:
    """Delete the recorded split for *repo_id* (no-op if none / no table)."""
    if not _table_exists(conn):
        return
    conn.execute("DELETE FROM key_escrow WHERE repo_id = ?", (repo_id,))
    if commit:
        conn.commit()


class EscrowDriftError(RuntimeError):
    """Config split/K/N disagrees with the recorded split (KEY-08).

    Burning would print share instructions that contradict the split that was
    actually performed — permanently, on discs read decades later.  The
    message names BOTH sides of the disagreement.
    """


def detect_escrow_drift(
    conn: sqlite3.Connection,
    repo_ids: list[str],
    *,
    config_split: bool,
    config_threshold: int,
    config_shares: int,
    split_for: Callable[[str], tuple[bool, int, int]] | None = None,
    config_names: Mapping[str, str] | None = None,
    commands: str | None = None,
) -> str | None:
    """Return an actionable drift message, or None if config and records agree.

    ``config_split``/``config_threshold``/``config_shares`` are the TOML's
    ``[defaults]``.  A repository's ``[repos.<name>]`` table may override
    them (#587): pass ``split_for`` (``LCSASConfig.repo_split``), which maps a
    repository's table name to its ``(split, K, N)``, and it replaces the
    three defaults for that repository.  ``config_names`` maps a catalog
    ``repo_id`` to its table name (the config join's ``config_names()``);
    a repository with no entry has no table, so the three defaults are
    its split, never the table of another repository that happens to
    share its catalog name (#1156).  ``split_for`` without
    ``config_names`` raises TypeError: it would never be read.  Splits
    are recorded per repository.  For each repository being burned:

    - config says split, no record (or K/N mismatch) → drift.
    - record exists, config says ``split=false`` → drift (the heir would
      be told to find a single password that was superseded by the split).

    A repository with neither a record nor ``split`` is consistent (no split).

    *commands*: the ``--config``/``--catalog`` the owner typed
    (``_typed_globals``).  Given, every command in the message is one the
    owner can run as printed, with ``--repo`` naming the repository's
    table (#1244 review: the estate card).  None keeps the text ``stage``
    prints, ``lcsas --config ...``, pinned by the C2 characterization.
    """
    import shlex

    if split_for is not None and config_names is None:
        raise TypeError("detect_escrow_drift: split_for needs config_names "
                        "(the config join's config_names())")
    for repo_id in sorted(set(repo_ids)):
        record = get_split_for_repo(conn, repo_id)
        # Name the repository the way ``--repo`` takes it, not by its UUID.
        name = _repo_name(conn, repo_id) or repo_id
        key = (config_names or {}).get(repo_id)
        split, threshold, shares = (
            split_for(key) if split_for is not None and key is not None
            else (config_split, config_threshold, config_shares)
        )
        where = (f"[repos.{key or name}] or [defaults]" if split_for
                 else "[defaults]")
        lcsas = "lcsas --config ..." if commands is None else f"lcsas{commands}"
        word = name if commands is None else shlex.quote(key or name)
        resplit = ("lcsas password split" if commands is None
                   else f"{lcsas} password split --repo {word}")
        if split:
            if record is None:
                return (
                    f"password split drift for repository '{name}': lcsas.toml says "
                    f"split=true {threshold}-of-{shares} but "
                    f"the catalog records no split for this repository. Discs would "
                    f"print instructions to gather share cards that were never "
                    f"made. If the cards of a split were handed out (a "
                    f"catalog rebuilt from discs has no record of a split "
                    f"made after its newest disc), record that split again "
                    f"from one card, which makes no new shares: '{lcsas} "
                    f"password split --repo {word} "
                    f"--record-existing --share-file <card>'. If no cards "
                    f"were made, run '{lcsas} password split "
                    f"--repo {word}' or set split=false under {where}."
                )
            if (record.threshold, record.shares) != (threshold, shares):
                return (
                    f"password split drift for repository '{name}': lcsas.toml says "
                    f"split=true {threshold}-of-{shares} but "
                    f"the catalog records a {record.threshold}-of-"
                    f"{record.shares} split on {record.split_at}. Discs would "
                    f"print wrong instructions. Re-run '{resplit}' or fix "
                    f"split_threshold/split_shares under {where}."
                )
        else:
            if record is not None:
                return (
                    f"password split drift for repository '{name}': lcsas.toml says "
                    f"split=false but the catalog records a "
                    f"{record.threshold}-of-{record.shares} split on "
                    f"{record.split_at}. Discs would tell the heir to find a "
                    f"single password that was superseded by that split. Set "
                    f"split=true (split_threshold={record.threshold}, "
                    f"split_shares={record.shares}) under {where}, or, if the "
                    f"split was abandoned, run '{lcsas} password "
                    f"unsplit --repo {word}' to clear the recorded split."
                )
    return None
