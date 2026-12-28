"""Catalog rebuild — merge disc catalogs into a new master catalog."""

from __future__ import annotations

import copy
import json
import logging
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from lcsas.constants import CAUSE_CONSOLIDATED, CAUSE_LAST_DISC_LOST
from lcsas.db.disc_catalog import (
    DiscCatalogError,
    disc_catalog_uri,
    open_disc_catalog,
    sqlite_file_uri,
)
from lcsas.db.lifecycle import VolumeLifecycle
from lcsas.db.repos import REPO_STATUSES
from lcsas.db.schema import (
    CURRENT_SCHEMA_VERSION,
    STATISTICS_TABLES,
    SchemaVersionError,
)
from lcsas.db.snapshots import DISC_BLANKED_SNAPSHOT_COLUMNS
from lcsas.db.volume_events import VALID_EVENT_TYPES
from lcsas.db.volume_iso import fill_volume_iso
from lcsas.exceptions import CatalogError

_logger = logging.getLogger(__name__)


class RebuildRefusedError(CatalogError):
    """A catalog rebuild that would give a wrong catalog, refused before
    anything is written (#1181, #1182): the output already holds a
    catalog's records, or the discs are of more than one archive."""

# Liveness rank for volume statuses.  Recency — not rank — decides which
# status wins a merge conflict (FMA-06); the rank is used only to DETECT
# the resurrection hazard (a stale catalog claiming a volume is more
# alive than the freshest one records) so it can be surfaced as a warning.
_STATUS_RANK = {
    "VERIFIED": 6,
    "BURNED": 5,
    "CONSOLIDATING": 4,
    "BURNING": 3,
    "STAGING": 2,
    "DEPRECATED": 1,
    "DESTROYED": 0,
}


# The values this LCSAS knows in each column that has a fixed set: the
# CHECK constraints in schema.py, and the two session statuses a catalog
# older than v13 may store, which its migrated copy no longer has (#963).
# A disc catalog holding any other value was written by a newer LCSAS (or
# is damaged): its disc is refused, never merged with the row silently
# dropped.
_KNOWN_VALUES: tuple[tuple[str, str, frozenset[str | None]], ...] = (
    ("volumes", "status", frozenset(_STATUS_RANK)),
    ("volumes", "deprecated_cause",
     frozenset({None, CAUSE_CONSOLIDATED, CAUSE_LAST_DISC_LOST})),
    ("volume_copies", "status", frozenset({"ACTIVE", "DEPRECATED", "DESTROYED"})),
    ("meta_discs", "status", frozenset({"ACTIVE", "DEPRECATED", "DESTROYED"})),
    ("burn_sessions", "status",
     frozenset({"STAGED", "PARTIAL", "COMPLETE", "CLEANED"})),
    ("volume_events", "event_type", VALID_EVENT_TYPES),
    ("repositories", "status", frozenset(REPO_STATUSES)),
)


# julianday() of 1970-01-01T00:00:00Z.
_UNIX_EPOCH_JULIAN_DAY = 2440587.5

# Freshness of a catalog: (newest timestamp found in its rows, file mtime).
# Tuples compare element by element, so the rows decide and the mtime only
# breaks a tie (#686).
Freshness = tuple[float, float]

# Timestamp columns that show how recent a catalog is.  Each is read with
# its own MAX(julianday()), because the columns do not share one text
# format (CURRENT_TIMESTAMP vs isoformat with an offset, #730).
_FRESHNESS_COLUMNS = (
    ("volumes", "created_at"),
    ("volumes", "closed_at"),
    ("volumes", "verified_at"),
    ("volume_copies", "burn_date"),
    ("volume_copies", "last_verified_at"),
    ("meta_discs", "burn_date"),
    ("volume_events", "event_date"),
    ("burn_sessions", "created_at"),
    ("key_escrow", "split_at"),
)


def _row_freshness(conn: sqlite3.Connection) -> float:
    """Newest timestamp in the rows of a catalog (``-inf`` when none).

    A catalog older than v10 lacks some of the tables; those are skipped.
    """
    tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    newest = float("-inf")
    for table, column in _FRESHNESS_COLUMNS:
        if table not in tables:
            continue
        # #730: the newest instant, not the greatest text: a column can
        # mix CURRENT_TIMESTAMP text, isoformat and other offsets.
        try:
            row = conn.execute(
                f"SELECT MAX(julianday({column})) FROM {table}"
            ).fetchone()
        except sqlite3.Error:
            continue  # column missing in an old catalog
        if row is None or row[0] is None:
            continue
        ts = (float(row[0]) - _UNIX_EPOCH_JULIAN_DAY) * 86400.0
        if ts > newest:
            newest = ts
    return newest


@dataclass
class RebuildResult:
    """Summary of a catalog rebuild operation."""

    discs_processed: int = 0
    discs_skipped: int = 0
    repositories_merged: int = 0
    volumes_merged: int = 0
    packs_merged: int = 0
    snapshots_merged: int = 0
    locations_merged: int = 0
    events_merged: int = 0
    sessions_merged: int = 0
    session_volumes_merged: int = 0
    splits_merged: int = 0
    # #963: the date of the newest catalog read (its newest row) and the
    # disc it came from.  The rebuilt catalog cannot know what happened
    # after that date.
    as_of: str = ""
    newest_disc: str = ""
    # Labels of volumes this rebuild moved from STAGING to BURNED because
    # their own disc was one of the inputs (#678).  No disc record says
    # where those discs are kept; ``lcsas verify <label> --disc
    # --location <where>`` records it.
    needs_verify: list[str] = field(default_factory=list)
    # Labels of volumes this rebuild brought in as STAGING/BURNING with no
    # disc record and no burn evidence (#758): no disc that was read shows
    # whether they were burned.  Each is marked (volumes.burn_unknown), so
    # session abort, stage --clean and reconcile --fix refuse
    # to delete them unless the owner confirms they were never burned.
    burn_unknown: list[str] = field(default_factory=list)
    # #957: the highest label number any disc read here knows (the label
    # mark), and the label of a volume with that number if one was read.
    # ``stage`` numbers new volumes after it.
    label_mark: int = 0
    label_mark_label: str = ""
    # The discs merged, by label (their folder when the disc has no
    # volume_info.json), in merge order: the label line names them.
    discs_read: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _fill_blanked_snapshots(target: sqlite3.Connection, alias: str) -> None:
    """Fill blanked snapshot rows from the attached disc catalog (#733).

    A disc catalog staged since #733 has no source folders, tags or
    description (``DISC_BLANKED_SNAPSHOT_COLUMNS``).  Discs merge
    newest-first, so a blanked row usually lands first; an older disc
    that still has the values fills it here.  Only a row whose every
    such column is blank is filled, and only from a source row that has
    at least one value.  The next ``lcsas scan`` writes paths and tags
    from rustic anyway.
    """
    src_cols = {
        str(r[1]) for r in target.execute(
            f"PRAGMA {alias}.table_info(snapshots)"
        ).fetchall()
    }
    cols = [c for c in DISC_BLANKED_SNAPSHOT_COLUMNS if c in src_cols]
    if not cols:
        return
    blank_values = [DISC_BLANKED_SNAPSHOT_COLUMNS[c] for c in cols]
    target_blank = " AND ".join(f"snapshots.{c} = ?" for c in cols)
    source_set = " OR ".join(f"s.{c} != ?" for c in cols)
    assignments = ", ".join(
        f"{c} = (SELECT s.{c} FROM {alias}.snapshots AS s "
        f"WHERE s.snapshot_id = snapshots.snapshot_id)"
        for c in cols
    )
    target.execute(
        f"""
        UPDATE snapshots SET {assignments}
        WHERE {target_blank}
          AND EXISTS (
            SELECT 1 FROM {alias}.snapshots AS s
            WHERE s.snapshot_id = snapshots.snapshot_id
              AND ({source_set})
          )
        """,
        [*blank_values, *blank_values],
    )


@dataclass
class _MergeState:
    """What a catalog rebuild has decided so far, beside the rows it wrote.

    Each disc is merged into a copy of the state, and the copy is kept
    only if the disc's rows are committed (#820): a disc whose merge
    fails leaves no warning, count or freshness behind, whatever is
    added here later.
    """

    result: RebuildResult = field(default_factory=RebuildResult)
    # repo_id -> freshness of the catalog that decided its split record
    # (#686).
    split_freshness: dict[str, Freshness] = field(default_factory=dict)
    # #678: the uuid in the volume_info.json of each disc merged.
    own_uuids: set[str] = field(default_factory=set)
    # Packs where a staler catalog disagreed with the kept is_pruned.
    is_pruned_conflicts: int = 0


def _merge_disc_catalogs(
    target: sqlite3.Connection, sources: Iterable[_Source],
) -> RebuildResult:
    """Merge disc catalogs into *target*, freshest first, whatever order
    they come in.

    *target* is an open catalog at the current schema, on a connection
    that reads SQLite URI file names (:func:`_open_output`), holding no
    records (:func:`_refuse_output_with_records`, #1181): every row comes
    from the discs, so no record outranks them.  *sources* are every disc
    as :func:`_read_source` read it, in any order: a missing or refused
    one is reported, never merged.

    Each disc is merged in its own transaction into a copy of the merge
    state.  A disc whose merge raises an Exception is rolled back, rows
    and state, and the next disc is merged (#820); any other exception
    is raised after the rollback, with the discs before it committed.
    Then the volumes whose own disc was read, the newest burn session,
    the volumes of unknown burn state and the label mark are settled.
    Commits what the caller left open; does not close *target*.

    The same sources in any order give the same rows, warnings, errors
    and counts (FMA-06, #686).
    """
    ordered = sorted(sources, key=lambda source: source.merge_order)
    # Commit anything the caller left open: a failed merge rolls back to
    # the last commit, and must not take the caller's work with it.
    target.commit()
    state = _MergeState()
    for source in ordered:
        if source.missing:
            _logger.warning(
                "No catalog.db found at %s — skipping.", source.disc_path
            )
            state.result.discs_skipped += 1
            state.result.errors.append(source.refusal)
            continue
        if source.refusal:
            _logger.error("%s", source.refusal)
            state.result.discs_skipped += 1
            state.result.errors.append(source.refusal)
            continue

        _logger.info("Merging catalog from: %s", source.disc_path)
        trial = copy.deepcopy(state)
        try:
            _merge_one_disc(target, source, trial)
        except Exception as exc:
            # #820: a damaged disc catalog (sqlite3.DatabaseError) or any
            # other failure.  Its merge was rolled back and its trial
            # state is dropped; the later discs are still merged, and the
            # error makes 'lcsas catalog rebuild' end with exit code 1.
            # #963: a newer disc's failure says "newer", not "damaged".
            message = source.merge_failure(exc)
            _logger.error("%s", message)
            state.result.discs_skipped += 1
            state.result.errors.append(message)
            continue
        state = trial

    _finish(target, state, ordered)
    return state.result


def _in_this_schema(
    source: _Source, folder: Path, warnings: list[str],
) -> Path:
    """The catalog to merge for *source*: the disc's own when it is of
    this schema or a newer one, else a copy of it made in *folder* and
    migrated there (#1334).

    A disc catalog is never migrated: the disc stays as it was burned.
    With the copy, one place knows what an older schema's rows mean, the
    steps of :func:`~lcsas.db.schema.migrate`, and the merge below reads
    one shape.  A rebuild and a migration then give one answer, also where
    an older catalog says something only in the text of a note.

    What the migration repairs goes to *warnings*, and so does a row it
    cannot take: that row is left out, and the rest of the disc's catalog
    is still read."""
    from lcsas.db import owner_objects
    from lcsas.db.migrate_v13 import drop_unusable_rows
    from lcsas.db.schema import migrate

    if source.version is None or source.version >= CURRENT_SCHEMA_VERSION:
        return source.catalog_db
    copied = folder / "catalog.db"
    shutil.copyfile(source.catalog_db, copied)
    conn = sqlite3.connect(copied)
    try:
        conn.execute("PRAGMA synchronous=OFF")  # thrown away after the merge
        # What an owner added is not merged, so the copy does without it
        # and nothing is said of it.
        for added in owner_objects.set_aside(conn):
            if added.kind == "index":
                conn.execute(f"DROP INDEX {owner_objects.quoted(added.name)}")
        said = drop_unusable_rows(conn)
        migrate(conn, said.append)
        warnings.extend(f"{source.name}: {line}" for line in said)
    finally:
        conn.close()
    return copied


def _merge_one_disc(
    target: sqlite3.Connection, source: _Source, state: _MergeState,
) -> None:
    """Merge one disc catalog into *target* (:func:`_merge_attached`),
    from a migrated copy beside *target* when it is of an older schema
    (:func:`_in_this_schema`)."""
    main = next((str(r[2]) for r in target.execute("PRAGMA database_list")
                 if str(r[1]) == "main"), "")
    with tempfile.TemporaryDirectory(
        prefix=".lcsas-rebuild-", dir=Path(main).parent if main else None,
    ) as folder:
        _merge_attached(
            target, source,
            _in_this_schema(source, Path(folder), state.result.warnings),
            state)


def _merge_attached(
    target: sqlite3.Connection, source: _Source, source_db: Path,
    state: _MergeState,
) -> None:
    """Attach *source_db*, *source*'s catalog or its copy in this schema,
    and merge its data into *target*, recording what it decided in *state*.

    Inserts with ON CONFLICT (natural key) DO NOTHING, so records are only added
    when they do not already exist.  Volume status and split records
    follow the freshest catalog (:func:`_merge_volumes`,
    :func:`_merge_split_records`).  Commits the disc's rows; on any
    exception rolls them back and raises, and *state* (the caller's
    trial copy) is to be dropped.
    """
    counts: dict[str, int] = {}
    freshness = source.freshness

    # Use a safe alias to avoid conflicts with other attached catalogs.
    alias = "src"
    # #963: attached read-only and immutable.  A plain ATTACH opened the
    # source read-write, and SQLite then replayed a hot -journal or
    # checkpointed a -wal beside it: the rebuild changed a source.  The
    # target connection takes URI file names (_open_output).
    target.execute(
        f"ATTACH DATABASE ? AS {alias}", (disc_catalog_uri(source_db),),
    )
    try:
        # A connection that does not read URI names would attach (and
        # create) a file literally named "file:...": merge nothing then.
        attached = {
            str(r[1]): str(r[2])
            for r in target.execute("PRAGMA database_list").fetchall()
        }
        if Path(attached.get(alias) or "/").resolve() != source_db.resolve():
            raise DiscCatalogError(
                f"could not attach {source_db} read-only: this connection "
                "does not read SQLite URI file names"
            )
        # 1. repositories — keyed on repo_id.
        #
        # `status` (schema v10) must travel with the row.  Discs are merged
        # freshest-first and a row already there is kept, so the freshest
        # catalog that mentions a repository owns its status — the same rule
        # volumes follow below.  Dropping the column instead would silently
        # resurrect every retired repository as 'active' (the table default),
        # and the next `lcsas meta build` would then hard-fail on a repository
        # the owner had already retired (#437) — right after the catalog loss
        # that made a rebuild necessary.  The disc is the record; preserve
        # what it recorded.
        #
        # A repository of a v≤9 disc catalog comes active: it pre-dates
        # retirement.
        cur = target.execute(
            f"""
            INSERT INTO repositories (repo_id, name, mirror_path,
                encryption_key_id, created_at, status, key_changed_at)
            SELECT repo_id, name, mirror_path, encryption_key_id, created_at,
                status, key_changed_at
            FROM {alias}.repositories
            WHERE true
            ON CONFLICT (repo_id) DO NOTHING
            """
        )
        counts["repositories"] = cur.rowcount

        # 2. locations — keyed on name
        cur = target.execute(
            f"""
            INSERT INTO locations (name, description, created_at)
            SELECT name, description, created_at
            FROM {alias}.locations
            WHERE true
            ON CONFLICT (name) DO NOTHING
            """
        )
        counts["locations"] = cur.rowcount

        # 3. packs — keyed on sha256.  Discs are merged newest-first, so
        #    the row already in the target was written by a fresher
        #    catalog and ON CONFLICT DO NOTHING keeps the freshest view.
        #    Count is_pruned disagreements from this (staler) source so
        #    the rebuild can emit one summary warning.
        row = target.execute(
            f"""
            SELECT COUNT(*)
            FROM {alias}.packs sp
            JOIN packs p ON p.sha256 = sp.sha256
            WHERE p.is_pruned != sp.is_pruned
            """
        ).fetchone()
        counts["is_pruned_conflicts"] = int(row[0])

        cur = target.execute(
            f"""
            INSERT INTO packs (sha256, size_bytes, repo_id,
                is_pruned, created_at)
            SELECT sha256, size_bytes, repo_id, is_pruned, created_at
            FROM {alias}.packs
            WHERE true
            ON CONFLICT (sha256) DO NOTHING
            """
        )
        counts["packs"] = cur.rowcount

        # 4. volumes — keyed on uuid, their status by recency.
        counts["volumes"] = _merge_volumes(target, alias, freshness, state)

        # 5. snapshots — keyed on snapshot_id
        cur = target.execute(
            f"""
            INSERT INTO snapshots
                (snapshot_id, repo_id, hostname, timestamp,
                 paths, tags, description)
            SELECT snapshot_id, repo_id, hostname, timestamp,
                   paths, tags, description
            FROM {alias}.snapshots
            WHERE true
            ON CONFLICT (snapshot_id) DO NOTHING
            """
        )
        counts["snapshots"] = cur.rowcount
        _fill_blanked_snapshots(target, alias)

        # 6. volume_packs — keyed on (volume_id, pack_id).
        #    We must translate IDs from the source catalog since auto-increment
        #    IDs differ between catalogs.  Join on natural keys (uuid, sha256).
        cur = target.execute(
            f"""
            INSERT INTO volume_packs (volume_id, pack_id)
            SELECT v.volume_id, p.pack_id
            FROM {alias}.volume_packs svp
            JOIN {alias}.volumes sv ON sv.volume_id = svp.volume_id
            JOIN {alias}.packs  sp ON sp.pack_id   = svp.pack_id
            JOIN volumes v ON v.uuid   = sv.uuid
            JOIN packs   p ON p.sha256 = sp.sha256
            WHERE true
            ON CONFLICT (volume_id, pack_id) DO NOTHING
            """
        )
        counts["volume_packs"] = cur.rowcount

        # 7. volume_copies — one row per disc (schema v11, #969).
        counts["volume_copies"] = _merge_discs(target, alias, source)
        counts["meta_discs"] = _merge_meta_discs(target, alias)

        # 8. Provenance/audit tables (FMA-10).  A catalog that lacks one
        #    has nothing to merge from it.
        src_tables = {
            r[0] for r in target.execute(
                f"SELECT name FROM {alias}.sqlite_master WHERE type = 'table'"
            ).fetchall()
        }

        # 8a. volume_events — keyed on (volume uuid, event_type, event_date).
        #     The event_id autoincrement differs across catalogs, so translate
        #     volume_id via uuid and dedupe on the
        #     natural triple (enforced by the unique index below at write
        #     time; here we guard with NOT EXISTS since the live schema's
        #     PK is the surrogate event_id).
        #     #1183 (schema v12): an event's disc_id is the disc's number
        #     in its own catalog; discs keep their numbers in the rebuilt
        #     one only when no other disc has it (_merge_discs), so it is
        #     carried by the disc's uuid (discs are merged before events).
        #     An event from before v12 names no disc.
        if "volume_events" in src_tables:
            cur = target.execute(
                f"""
                INSERT INTO volume_events
                    (volume_id, event_type, event_date, location, detail,
                     disc_id, from_status, to_status, from_location)
                SELECT v.volume_id, se.event_type, se.event_date,
                       se.location, se.detail, td.id,
                       se.from_status, se.to_status, se.from_location
                FROM {alias}.volume_events se
                JOIN {alias}.volumes sv ON sv.volume_id = se.volume_id
                JOIN volumes v ON v.uuid = sv.uuid
                LEFT JOIN {alias}.volume_copies sd ON sd.id = se.disc_id
                LEFT JOIN volume_copies td ON td.uuid = sd.uuid
                WHERE NOT EXISTS (
                    SELECT 1 FROM volume_events te
                    WHERE te.volume_id  = v.volume_id
                      AND te.event_type = se.event_type
                      AND te.event_date = se.event_date
                      AND te.detail     = se.detail
                )
                """
            )
            counts["volume_events"] = cur.rowcount
        else:
            counts["volume_events"] = 0

        # 8b. burn_sessions — keyed on session_id (a global UUID-ish text
        #     key, identical across catalogs).
        if "burn_sessions" in src_tables:
            cur = target.execute(
                f"""
                INSERT INTO burn_sessions
                    (session_id, created_at, media_type, status, staging_dir)
                SELECT session_id, created_at, media_type, status, staging_dir
                FROM {alias}.burn_sessions
                WHERE true
                ON CONFLICT (session_id) DO NOTHING
                """
            )
            counts["burn_sessions"] = cur.rowcount
        else:
            counts["burn_sessions"] = 0

        # 8c. session_volumes — keyed on (session_id, volume_id) with the
        #     volume_id translated via uuid.
        if "session_volumes" in src_tables:
            cur = target.execute(
                f"""
                INSERT INTO session_volumes
                    (session_id, volume_id, iso_path)
                SELECT ssv.session_id, v.volume_id, ssv.iso_path
                FROM {alias}.session_volumes ssv
                JOIN {alias}.volumes sv ON sv.volume_id = ssv.volume_id
                JOIN volumes v ON v.uuid = sv.uuid
                WHERE true
                ON CONFLICT (session_id, volume_id) DO NOTHING
                """
            )
            counts["session_volumes"] = cur.rowcount
        else:
            counts["session_volumes"] = 0

        # 9. key_escrow (KEY-08, #573) — the recorded password splits.
        counts["key_escrow"] = (
            _merge_split_records(target, alias, freshness, state)
            if source.records_splits else 0
        )

        _record_disc(source, counts, state)
        target.commit()

    except BaseException:
        # #820: undo this disc's partial merge.  An open transaction also
        # keeps the attached file locked, so DETACH below would fail and
        # every later disc would find "src" still attached.  The caller
        # drops *state*, the trial copy this disc wrote to.
        target.rollback()
        raise
    finally:
        try:
            target.execute(f"DETACH DATABASE {alias}")
        except sqlite3.Error as exc:  # pragma: no cover - defensive
            _logger.error("Could not detach %s: %s", source_db, exc)

    _logger.info(
        "  → %d repositories, %d volumes, %d packs, %d snapshots merged",
        counts.get("repositories", 0),
        counts.get("volumes", 0),
        counts.get("packs", 0),
        counts.get("snapshots", 0),
    )


def _record_disc(
    source: _Source, counts: dict[str, int], state: _MergeState,
) -> None:
    """Fold one merged disc into *state*: its counts, how recent the
    rebuilt catalog is, the newer-LCSAS warning and its own uuid."""
    freshness = source.freshness
    result = state.result
    result.discs_processed += 1
    result.discs_read.append(
        disc_label(source.disc_path) or str(source.disc_path))
    if not result.as_of:
        # Newest first: the first disc merged is the newest read.
        stamp = freshness[0] if freshness[0] != float("-inf") else freshness[1]
        result.as_of = datetime.fromtimestamp(stamp, UTC).date().isoformat()
        result.newest_disc = disc_label(source.disc_path) or str(source.disc_path)
    if source.newer:
        result.warnings.append(
            f"{source.name} was written by a newer LCSAS (schema "
            f"v{source.version}). Every value in it fits this LCSAS and "
            f"was merged, but a newer LCSAS may record more than this one "
            f"reads: rebuild with that version if you have it."
        )
    own_uuid = _own_volume_uuid(source.disc_path)
    if own_uuid is not None:
        state.own_uuids.add(own_uuid)
    result.repositories_merged += counts.get("repositories", 0)
    result.volumes_merged += counts.get("volumes", 0)
    result.packs_merged += counts.get("packs", 0)
    result.snapshots_merged += counts.get("snapshots", 0)
    result.locations_merged += counts.get("locations", 0)
    result.events_merged += counts.get("volume_events", 0)
    result.sessions_merged += counts.get("burn_sessions", 0)
    result.session_volumes_merged += counts.get("session_volumes", 0)
    result.splits_merged += counts.get("key_escrow", 0)
    state.is_pruned_conflicts += counts.get("is_pruned_conflicts", 0)


def _merge_volumes(
    target: sqlite3.Connection,
    alias: str,
    freshness: Freshness,
    state: _MergeState,
) -> int:
    """Merge the attached catalog's volumes, keyed on uuid, and their
    status.  Returns the number of volumes added.

    Status conflicts are resolved by RECENCY, not liveness rank (FMA-06):
    discs burned before a volume was deprecated/destroyed carry catalogs
    that still record it as VERIFIED, and rank-based merging silently
    resurrected such volumes.  Sources come newest first, so the first
    catalog that lists a volume owns its status, downgrades included.
    A staler catalog that ranks the volume more alive (the resurrection
    hazard) adds a warning to ``state.result``.

    Why the volume is deprecated, its consolidation and "burn state
    unknown" go with the status, from the same row.  The hash and size of
    its ISO do not change once it is made, so a staler catalog fills them
    in where the freshest has none; never for a volume not burned by then,
    whose ISO was not finished (#665).
    """
    conflicts = target.execute(
        f"""
        SELECT volumes.volume_id, volumes.uuid, volumes.label,
               volumes.status, src_v.status
        FROM volumes
        JOIN {alias}.volumes src_v ON src_v.uuid = volumes.uuid
        """
    ).fetchall()

    cur = target.execute(
        f"""
        INSERT INTO volumes
            (label, uuid, media_type, capacity_bytes, used_bytes,
             location, status, created_at, closed_at, verified_at,
             iso_sha256, iso_size_bytes, deprecated_cause, burn_unknown,
             consolidation_session)
        SELECT label, uuid, media_type, capacity_bytes, used_bytes,
               location, status, created_at, closed_at, verified_at,
               iso_sha256, iso_size_bytes, deprecated_cause, burn_unknown,
               consolidation_session
        FROM {alias}.volumes
        WHERE true
        ON CONFLICT (uuid) DO NOTHING
        """
    )
    added = int(cur.rowcount)
    for volume_id, sha256, size_bytes in target.execute(
        f"""
        SELECT v.volume_id, sv.iso_sha256, sv.iso_size_bytes
        FROM volumes v JOIN {alias}.volumes sv ON sv.uuid = v.uuid
        WHERE sv.iso_sha256 IS NOT NULL
          AND (v.iso_sha256 IS NULL OR v.iso_size_bytes IS NULL)
          AND v.status NOT IN ('STAGING', 'BURNING')
        """
    ).fetchall():
        fill_volume_iso(target, volume_id, sha256, size_bytes)

    # Sources are read newest first into an output that holds no
    # volumes (#1181), so the first source that lists a volume is the
    # freshest one and its status stays.  A later, staler catalog that
    # ranks the volume more alive is the resurrection hazard (FMA-06):
    # keep the fresh status and warn loudly.
    for _volume_id, _uuid, label, tgt_status, src_status in conflicts:
        if _STATUS_RANK.get(src_status, 0) > _STATUS_RANK.get(tgt_status, 0):
            state.result.warnings.append(
                f"volume {label}: an older disc catalog records "
                f"{src_status} but a newer one records {tgt_status} — "
                f"keeping {tgt_status}. If you physically hold a disc of "
                f"this volume, verify it with 'lcsas verify {label} --disc'."
            )
    return added


def _merge_split_records(
    target: sqlite3.Connection,
    alias: str,
    freshness: Freshness,
    state: _MergeState,
) -> int:
    """Merge the attached catalog's split records (``key_escrow``, KEY-08,
    #573), keyed on repo_id.  Returns the number of records written.

    Every disc catalog carries them; dropping them made the stage
    preflight refuse a rebuilt catalog ("the catalog records no split")
    until the owner split the password again, which supersedes the share
    cards already handed out.

    The freshest catalog that knows a repository decides its split
    record, the same rule as volume status (#686): a split that was
    recorded on an older disc and cleared before a newer disc was staged
    must stay cleared, so a newer catalog with NO row for the repository
    removes the row an older one would bring back.  A catalog "knows" a
    repository it lists or holds a split for.  The caller skips a
    disc burned before the table existed: it decides nothing.

    Every column both catalogs' ``key_escrow`` have is copied, so a
    column a later schema adds travels through a rebuild with no edit
    here; a disc without it gives the column its default.
    """
    src_cols = {
        str(r[1]) for r in target.execute(
            f"PRAGMA {alias}.table_info(key_escrow)"
        ).fetchall()
    }
    columns = ", ".join(
        str(r[1]) for r in target.execute(
            "PRAGMA main.table_info(key_escrow)"
        ).fetchall()
        if str(r[1]) in src_cols
    )
    known = {str(r[0]) for r in target.execute(
        f"SELECT repo_id FROM {alias}.repositories "
        f"UNION SELECT repo_id FROM {alias}.key_escrow").fetchall()}
    inserted = 0
    for key in sorted(known):
        last = state.split_freshness.get(key)
        if last is not None and not freshness > last:
            continue
        target.execute(
            "DELETE FROM key_escrow WHERE repo_id = ?", (key,)
        )
        cur = target.execute(
            f"""
            INSERT INTO key_escrow ({columns})
            SELECT {columns}
            FROM {alias}.key_escrow WHERE repo_id = ?
            """,
            (key,),
        )
        inserted += max(cur.rowcount, 0)
        state.split_freshness[key] = freshness
    return inserted


def _insert_keeping_ids(
    target: sqlite3.Connection,
    table: str,
    columns: str,
    select_rest: str,
    from_where: str,
    src_id: str,
) -> int:
    """``INSERT INTO table (id, columns) SELECT ... from_where`` in two
    passes: first the rows whose id (*src_id*) no row of *table* has,
    keeping it, then the rest with a new id.  One pass could give a row
    a new id that a later row of the same statement keeps.  *from_where*
    must leave out the rows already merged (its NOT EXISTS), so the
    second pass sees only the rows the first left.  Returns the rows
    added."""
    added = 0
    for id_expr, extra in (
        (src_id, f" AND NOT EXISTS (SELECT 1 FROM {table} t2 "
                 f"WHERE t2.id = {src_id})"),
        ("NULL", ""),
    ):
        cur = target.execute(
            f"INSERT INTO {table} (id, {columns}) "
            f"SELECT {id_expr}, {select_rest} {from_where}{extra} "
            f"ORDER BY {src_id}"
        )
        added += max(cur.rowcount, 0)
    return added


def _merge_discs(
    target: sqlite3.Connection, alias: str, source: _Source,
) -> int:
    """Merge the disc records of the attached disc catalog *alias*.

    A disc is carried by every disc catalog staged after it was recorded,
    so it is merged once: by its ``uuid`` when *source* has one
    (schema v11; its row in a newer catalog was merged first, discs
    being merged newest first, and holds its newest status and place).
    A source older than v11 has no ``uuid`` and one disc per (volume,
    location): its disc is merged only when no disc of that volume is
    at that location yet, as before v11 (the migrated copy gives it a
    uuid of its own, which no other catalog knows).  A disc keeps its
    disc number when no other disc has it.  Returns the number of discs
    added.
    """
    if target.execute(
        f"SELECT 1 FROM {alias}.sqlite_master WHERE type = 'table' "
        "AND name = 'volume_copies'"
    ).fetchone() is None:
        return 0
    columns = ("location", "status", "burn_date", "notes",
               "last_verified_at", "media_serial", "uuid", "lost",
               "retired_at", "reinstated_at")
    known = ("t.uuid = svc.uuid" if source.names_discs else
             "t.volume_id = v.volume_id AND t.location = svc.location")
    return _insert_keeping_ids(
        target, "volume_copies", f"volume_id, {', '.join(columns)}",
        "v.volume_id, " + ", ".join(f"svc.{c}" for c in columns),
        f"FROM {alias}.volume_copies svc "
        f"JOIN {alias}.volumes sv ON sv.volume_id = svc.volume_id "
        f"JOIN volumes v ON v.uuid = sv.uuid "
        f"WHERE NOT EXISTS (SELECT 1 FROM volume_copies t WHERE {known})",
        "svc.id",
    )


def _merge_meta_discs(target: sqlite3.Connection, alias: str) -> int:
    """Merge the meta discs a disc catalog records (schema v11, #1009),
    once each, by ``uuid``.  Returns the number added."""
    if target.execute(
        f"SELECT 1 FROM {alias}.sqlite_master WHERE type = 'table' "
        "AND name = 'meta_discs'"
    ).fetchone() is None:
        return 0
    return _insert_keeping_ids(
        target, "meta_discs",
        "location, status, burn_date, lcsas_version, notes, uuid, lost",
        "sm.location, sm.status, sm.burn_date, sm.lcsas_version, sm.notes, "
        "sm.uuid, sm.lost",
        f"FROM {alias}.meta_discs sm WHERE NOT EXISTS "
        "(SELECT 1 FROM meta_discs t WHERE t.uuid = sm.uuid)",
        "sm.id",
    )


def _own_volume_uuid(disc_path: Path) -> str | None:
    """The uuid in a disc's ``volume_info.json`` (None if absent/unreadable)."""
    try:
        info = json.loads(
            (disc_path / "volume_info.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    uuid_ = info.get("uuid") if isinstance(info, dict) else None
    return uuid_ if isinstance(uuid_, str) and uuid_ else None


def disc_label(disc_path: Path) -> str | None:
    """The label in a disc's ``volume_info.json`` (None if absent/unreadable)."""
    try:
        info = json.loads(
            (disc_path / "volume_info.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    label = info.get("label") if isinstance(info, dict) else None
    return label if isinstance(label, str) and label else None


def _disc_name(disc_path: Path) -> str:
    """How a message names a disc: its label (from ``volume_info.json``)
    and the folder it was read from, or the folder alone."""
    label = disc_label(disc_path)
    if label is not None:
        return f"disc {label} ({disc_path})"
    return f"disc at {disc_path}"


@dataclass
class _Source:
    """One disc catalog as read before anything is merged (#963)."""

    disc_path: Path
    freshness: Freshness
    version: int | None = None
    # label -> uuid of every volume the catalog lists.
    labels: dict[str, str] = field(default_factory=dict)
    # repo_id -> name of every repository the catalog lists (#1182).
    repos: dict[str, str] = field(default_factory=dict)
    # Why the disc is not merged; empty when it is.
    refusal: str = ""
    # The disc has no catalog.db (its refusal says so).
    missing: bool = False
    # Its volume_copies names each disc by a uuid (schema v11).
    names_discs: bool = False
    # It has a key_escrow table (schema v9): with none, it says nothing of
    # any split.
    records_splits: bool = False

    @property
    def catalog_db(self) -> Path:
        return self.disc_path / "catalog.db"

    @property
    def merge_order(self) -> tuple[float, float, str]:
        """Sort key: freshest first, the folder breaking a tie.  A disc
        with no catalog.db sorts last."""
        return (-self.freshness[0], -self.freshness[1], str(self.disc_path))

    @property
    def name(self) -> str:
        return _disc_name(self.disc_path)

    @property
    def newer(self) -> bool:
        return self.version is not None and self.version > CURRENT_SCHEMA_VERSION

    def merge_failure(self, exc: BaseException) -> str:
        """The error line for a merge of this disc that failed."""
        if isinstance(exc, SchemaVersionError):
            return f"{self.name}: {exc} Nothing from it was merged."
        if self.newer:
            return (
                f"{self.name}: written by a newer LCSAS (schema "
                f"v{self.version}): rebuild with that version or newer "
                f"({exc}). Nothing from it was merged."
            )
        return (
            f"{self.name}: its catalog is damaged or unreadable ({exc}). "
            f"Nothing from it was merged."
        )


def _unknown_values(conn: sqlite3.Connection) -> list[tuple[str, str, object]]:
    """``(table, column, value)`` for each value in *conn* that this LCSAS
    does not know (``_KNOWN_VALUES``).  A table or column the catalog
    lacks (an older schema) has none."""
    tables = {
        str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    unknown: list[tuple[str, str, object]] = []
    for table, column, known in _KNOWN_VALUES:
        if table not in tables:
            continue
        cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            continue
        for (value,) in conn.execute(
            f"SELECT DISTINCT {column} FROM {table} ORDER BY 1"
        ):
            if value not in known:
                unknown.append((table, column, value))
    return unknown


def _read_source(disc_path: Path) -> _Source:
    """Read one disc's catalog read-only, before any merge (#963): its
    freshness, schema version and labels, and whether it can be merged.

    A disc with no ``catalog.db`` is ``missing``.  A catalog that cannot
    be read, or that holds a value this LCSAS does not know, gets a
    ``refusal``.  The wording says "newer" for a catalog of a newer
    schema, never "damaged".
    """
    catalog_db = disc_path / "catalog.db"
    if not catalog_db.is_file():
        return _Source(
            disc_path, (float("-inf"), float("-inf")),
            refusal=f"No catalog.db at {disc_path}", missing=True,
        )
    source = _Source(disc_path, (float("-inf"), catalog_db.stat().st_mtime))
    try:
        conn = open_disc_catalog(catalog_db, allow_newer=True)
    except DiscCatalogError as exc:
        reason = exc.__cause__ if exc.__cause__ is not None else exc
        source.refusal = (
            f"{source.name}: its catalog is damaged or unreadable "
            f"({reason}). Nothing from it was merged."
        )
        return source
    try:
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        source.version = int(row[0])
        source.freshness = (_row_freshness(conn), source.freshness[1])
        unknown = _unknown_values(conn)
        source.names_discs = any(
            str(r[1]) == "uuid"
            for r in conn.execute("PRAGMA table_info(volume_copies)"))
        source.records_splits = bool(
            conn.execute("PRAGMA table_info(key_escrow)").fetchall())
        source.labels = {
            str(label): str(uuid_) for label, uuid_ in conn.execute(
                "SELECT label, uuid FROM volumes"
            )
        }
        source.repos = {
            str(repo_id): str(name) for repo_id, name in conn.execute(
                "SELECT repo_id, name FROM repositories"
            )
        }
    except sqlite3.Error as exc:
        source.refusal = source.merge_failure(exc)
        return source
    finally:
        conn.close()
    if unknown:
        values = "; ".join(f"{t}.{c} holds {v!r}" for t, c, v in unknown)
        if source.newer:
            source.refusal = (
                f"{source.name}: written by a newer LCSAS (schema "
                f"v{source.version}): rebuild with that version or newer. "
                f"Its catalog holds values this LCSAS does not know "
                f"({values}). Nothing from it was merged."
            )
        else:
            source.refusal = (
                f"{source.name}: its catalog holds values this LCSAS does "
                f"not know ({values}), though it says schema "
                f"v{source.version}: it may be damaged. Nothing from it was "
                f"merged."
            )
    return source


def _label_clashes(sources: list[_Source]) -> list[str]:
    """One message per label that names two different volumes (#957, #963).

    The catalog holds one volume per label; the merge used to keep the
    first and drop the other without a word.
    """
    seen: dict[str, dict[str, list[str]]] = {}
    for source in sources:
        for label, uuid_ in source.labels.items():
            seen.setdefault(label, {}).setdefault(uuid_, []).append(source.name)
    messages = []
    for label, by_uuid in sorted(seen.items()):
        if len(by_uuid) < 2:
            continue
        found = "; ".join(
            f"uuid {uuid_} in {', '.join(names)}"
            for uuid_, names in sorted(by_uuid.items())
        )
        messages.append(
            f"Label {label} names {len(by_uuid)} different volumes: {found}. "
            f"Two discs carry one label: either a catalog rebuilt without "
            f"its newest disc numbered a later volume the same, or a disc of "
            f"another archive is among these discs (check its backup sets). "
            f"A catalog holds one volume per label, so nothing was rebuilt. "
            f"Rebuild again without the discs that list one of them (a disc "
            f"of another archive, else the older disc of that label, which "
            f"later discs do not list) and keep that disc: the rebuilt "
            f"catalog will not know it."
        )
    return messages


def _archives(sources: list[_Source]) -> list[list[_Source]]:
    """The discs grouped by archive (#1182), in folder order, so the
    groups do not depend on the order the discs are given in.

    A catalog carries no archive id, but every disc catalog of one
    archive lists the repositories and volumes of the catalog it was
    copied from, its own volume among them; a newer one lists every
    volume an older one does.  So two discs share a repository or a
    volume exactly when they are of one archive, and a group is the
    discs joined, directly or through other discs, by a shared
    ``repo_id`` or volume uuid.  A catalog listing neither joins no
    group: it brings no record to merge.
    """
    parent: dict[str, str] = {}

    def find(key: str) -> str:
        while parent.setdefault(key, key) != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    keyed: list[tuple[str, _Source]] = []
    for source in sources:
        keys = ([f"repo {r}" for r in source.repos]
                + [f"volume {u}" for u in source.labels.values()])
        if not keys:
            continue
        for key in keys[1:]:
            parent[find(key)] = find(keys[0])
        keyed.append((keys[0], source))
    groups: dict[str, list[_Source]] = {}
    for key, source in sorted(keyed, key=lambda ks: str(ks[1].disc_path)):
        groups.setdefault(find(key), []).append(source)
    return list(groups.values())


def _refuse_duplicates(disc_paths: list[Path], output_db: Path) -> None:
    """Raise :class:`RebuildRefusedError` when one disc is named twice:
    one folder twice, or two folders holding the same disc (the uuid in
    their ``volume_info.json``).

    With one drive, the drive's folder named twice reads the disc in it
    once, whatever disc the owner meant (#1181 review): the other disc
    was never read and its volume came back of unknown burn state.
    """
    by_path: dict[Path, list[Path]] = {}
    for disc_path in disc_paths:
        by_path.setdefault(Path(disc_path).resolve(), []).append(
            Path(disc_path))
    found = [
        f"{names[0]} is named {len(names)} times (a drive's folder named "
        f"twice reads only the disc that is in the drive when the rebuild "
        f"runs, so with one drive the other discs are not read)"
        for names in by_path.values() if len(names) > 1
    ]
    by_uuid: dict[str, list[Path]] = {}
    for resolved, names in by_path.items():
        uuid_ = _own_volume_uuid(resolved)
        if uuid_ is not None:
            by_uuid.setdefault(uuid_, []).append(names[0])
    for folders in by_uuid.values():
        if len(folders) > 1:
            label = disc_label(folders[0])
            found.append(
                f"{f'disc {label}' if label else 'one disc'} is in "
                f"{' and '.join(str(f) for f in folders)} (copies of one "
                f"disc carry one catalog: name one of them)"
            )
    if not found:
        return
    raise RebuildRefusedError(
        f"One disc is named more than once: {'; '.join(found)}. Nothing "
        f"was rebuilt.",
        recovery_hint=(
            f"Name each disc once. With one drive, "
            f"{ONE_DRIVE_STEPS.format(output=output_db)}"
        ),
    )


def _refuse_other_archives(sources: list[_Source]) -> None:
    """Raise :class:`RebuildRefusedError` when the discs are of more than
    one archive (#1182), naming each archive's discs and backup sets
    (repositories: the heir may run a rebuild too, RESTORE.txt).

    The catalog has no archive identity, so a disc of another archive
    used to merge without a word: the rebuilt catalog held both
    archives' repositories and volumes, its label mark and "as of" came
    from the other archive, and the next discs staged from it carried the
    other archive's records.  Owners who need privacy from each other
    keep separate archives (CONTEXT.md), so there is no flag to merge
    two: a catalog is of one archive.
    """
    groups = _archives(sources)
    if len(groups) < 2:
        return
    described = []
    seen_names: dict[str, int] = {}
    seen_labels: dict[str, int] = {}
    for group in groups:
        names = sorted({name for s in group for name in s.repos.values()})
        for name in names:
            seen_names[name] = seen_names.get(name, 0) + 1
        for label in {label for s in group for label in s.labels}:
            seen_labels[label] = seen_labels.get(label, 0) + 1
        held = (f"backup sets: {', '.join(names)}" if names
                else "no backup set")
        described.append(
            f"{', '.join(s.name for s in group)} ({held})."
        )
    same_names = sorted(n for n, k in seen_names.items() if k > 1)
    if same_names:
        # A catalog started again ('lcsas init' after the catalog was
        # lost, then 'repo add'): the same backup sets under new ids,
        # and label numbers that start again.  One archive's two
        # catalogs, not another archive.
        same_labels = sorted(lb for lb, k in seen_labels.items() if k > 1)
        labels = (
            f", and the label(s) {', '.join(same_labels[:3])}"
            f"{' ...' if len(same_labels) > 3 else ''} name a different "
            f"volume in each" if same_labels else ""
        )
        catalogs = " ".join(
            f"Catalog {n}: {d}" for n, d in enumerate(described, 1))
        raise RebuildRefusedError(
            f"These discs are of {len(groups)} catalogs whose backup sets "
            f"have the same names ({', '.join(same_names)}) but not the "
            f"same ids{labels}: either one archive whose catalog was "
            f"started again (with 'lcsas init' after the catalog was "
            f"lost), or archives that each have a backup set of that name. "
            f"{catalogs} One catalog cannot hold them all, so nothing was "
            f"rebuilt.",
            recovery_hint=(
                "Rebuild from the discs of one of those catalogs only, and "
                "keep every disc of each: each restores on its own. The "
                "discs burned since the catalog was started again carry the "
                "newer one. LCSAS cannot join the two; the README ('The "
                "master catalog is lost') says why a catalog is never "
                "started again with 'lcsas init' once an archive has discs. "
                "If they are of different archives instead, rebuild with "
                "only the discs of the archive this catalog is for."
            ),
        )
    raise RebuildRefusedError(
        f"These discs are of {len(groups)} different archives: no backup "
        f"set and no volume is listed by discs of two of them. "
        + " ".join(f"Archive {n}: {d}" for n, d in enumerate(described, 1))
        + " A catalog is of one archive, so nothing was rebuilt.",
        recovery_hint=(
            "Rebuild again with only the discs of the archive this catalog "
            "is for: the backup sets named show which archive each disc "
            "is of. Keep a disc of another archive with that archive."
        ),
    )


#: How to rebuild with one drive, and with a drive for each disc (#1181):
#: the refusals and the label line give the same steps.  The rebuild from
#: the disc with the highest number alone is complete but for where the
#: discs of its burn session are kept, and those it lists for 'verify'.
ONE_DRIVE_STEPS = (
    "put the disc with the highest number in the drive, run 'lcsas "
    "catalog rebuild <its folder> --output {output}', and for each disc it "
    "lists as having no record of where it is kept or whether it was "
    "burned, put that disc in the drive and run 'lcsas --catalog {output} "
    "verify <label> --disc --location <where it is kept>'. With a drive "
    "for each disc, "
    "name every disc in that one command instead; or copy catalog.db and "
    "volume_info.json of each disc into a folder of its own and name those "
    "folders."
)


# Tables whose rows a disc catalog does not bring: the schema version, the
# locations 'lcsas init' registers from the config (#968), and SQLite's own.
_NOT_RECORDS = frozenset({"schema_version", "locations", "sqlite_sequence",
                          *STATISTICS_TABLES})


def _refuse_output_with_records(output_db: Path) -> None:
    """Raise :class:`RebuildRefusedError` when *output_db* already holds a
    catalog's records, or when a ``-wal`` or ``-journal`` file of a
    catalog that was moved away is beside it (#1181).  Only read, before
    any migration; a file SQLite cannot read is left to
    :func:`_open_output` to report.

    A rebuild makes a catalog from discs alone.  Merged into a catalog
    that holds records, its rows were kept beside the discs' (disc
    records by uuid, the rest by natural key) and one baseline for the
    whole file outranked every disc after any owner action, so a disc
    read in a second run gave another catalog than the same discs read
    in one run: stale discs in service, a lost volume kept VERIFIED, a
    disc recorded twice.  Refused, the stepwise way is the one-shot way:
    move the file aside and read every disc in one run.
    """
    output_db = Path(output_db)
    name, folder = output_db.name, output_db.parent
    if not output_db.exists():
        left = [f"{name}{s}" for s in ("-wal", "-journal")
                if Path(f"{output_db}{s}").exists()]
        if left:
            raise RebuildRefusedError(
                f"There is no catalog at {output_db}, but {' and '.join(left)} "
                f"is beside it, left by a catalog that was moved or deleted: "
                f"SQLite would apply it to the new catalog. Nothing was "
                f"rebuilt.",
                recovery_hint=(
                    f"Move {name}-wal, {name}-shm and {name}-journal (those "
                    f"that are there) out of {folder}, keeping them with the "
                    f"catalog they belong to, then run the rebuild again."
                ),
            )
        return
    try:
        # mode=rw, not ro: a read-only connection leaves an empty -wal and
        # -shm beside a WAL catalog when it closes; this one only reads,
        # and removes them as the last connection.  It never creates the
        # file.
        conn = sqlite3.connect(
            sqlite_file_uri(output_db.resolve(), "mode=rw"), uri=True,
        )
    except sqlite3.Error:
        return
    try:
        tables = [
            str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
            if str(r[0]) not in _NOT_RECORDS
        ]
        holding = [
            t for t in tables
            if conn.execute(f'SELECT 1 FROM "{t}" LIMIT 1').fetchone()
        ]
        volumes = repos = 0
        if "volumes" in holding:
            volumes = int(conn.execute(
                "SELECT COUNT(*) FROM volumes").fetchone()[0])
        if "repositories" in holding:
            repos = int(conn.execute(
                "SELECT COUNT(*) FROM repositories").fetchone()[0])
    except sqlite3.Error:
        return  # not a catalog this LCSAS reads: _open_output says so
    finally:
        conn.close()
    if not holding:
        return
    held = (f"{volumes} volume(s) and {repos} backup set(s)"
            if volumes or repos else "a catalog's records")
    raise RebuildRefusedError(
        f"The catalog at {output_db} already holds {held}. A rebuild makes "
        f"a new catalog from discs alone. It does not read discs into a "
        f"catalog that holds records: those records would stay beside what "
        f"the discs say, so discs read in two runs would give another "
        f"catalog than the same discs read in one. Nothing was rebuilt.",
        recovery_hint=(
            f"If this is the catalog you use, it needs no rebuild: record a "
            f"disc you found with 'lcsas --catalog {output_db} verify "
            f"<label> --disc --location <where it is kept>'. To rebuild "
            f"it, move {name}, {name}-wal and {name}-shm (those that are "
            f"there) out of {folder} into another folder and keep them. "
            f"Then {ONE_DRIVE_STEPS.format(output=output_db)} "
            f"Whatever the old catalog recorded after that disc was staged "
            f"must then be recorded again: burns recorded from receipts "
            f"('lcsas --catalog {output_db} catalog import-receipts "
            f"--allow-unhashed {folder / 'receipts'}{os.sep}*.json'), "
            f"discs destroyed, lost or moved (the rebuild's last lines give "
            f"those commands), "
            f"locations added and backup sets retired."
        ),
    )


def _open_output(output_db: Path) -> sqlite3.Connection:
    """The output catalog, created or brought to the current schema, on a
    connection that reads URI file names, so a source can be attached
    read-only and immutable (#963) whatever SQLite's build default."""
    from lcsas.db.connection import get_connection
    from lcsas.db.schema import ensure_schema

    # Source disc catalogs are attached read-only and are never migrated:
    # only the output catalog goes through ensure_schema.
    conn = get_connection(output_db)
    try:
        ensure_schema(conn)
    finally:
        conn.close()
    conn = sqlite3.connect(
        sqlite_file_uri(Path(output_db).resolve()), uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


def _promote_read_discs(
    conn: sqlite3.Connection,
    own_uuids: set[str],
    result: RebuildResult,
) -> None:
    """Mark volumes whose own disc was read as BURNED (#678).

    A disc catalog is copied onto the disc when the volume is staged, so
    the newest burn session's volumes are STAGING in every input catalog,
    with no disc record.  A disc that was just read proves its volume
    was burned, so such a volume becomes BURNED (its packs no longer
    return to the stage pool).  Where the disc is kept and whether it
    was verified are not on any disc: the volume is listed in
    ``result.needs_verify`` for ``lcsas verify --disc --location``.

    A volume with a VERIFY_FAIL event is left as it is: a newer catalog
    records that a burn of it failed its check, so the disc that was
    read may be that failed disc.
    """
    from lcsas.db.pack_copies import disc_failed_sql

    for uuid_ in sorted(own_uuids):
        row = conn.execute(
            "SELECT volume_id, label, status FROM volumes WHERE uuid = ?",
            (uuid_,),
        ).fetchone()
        if row is None or row[2] not in ("STAGING", "BURNING"):
            continue
        volume_id, label = row[0], row[1]
        failed = conn.execute(
            f"SELECT 1 FROM volumes v WHERE v.volume_id = ? "
            f"AND {disc_failed_sql('v')}",
            (volume_id,),
        ).fetchone()
        if failed is not None:
            result.warnings.append(
                f"volume {label}: its disc was read, but a catalog records "
                f"that a burn of it failed verification, so it stays "
                f"{row[2]}. Check the disc with 'lcsas verify {label} "
                f"--disc --location <where it is kept>'."
            )
            continue
        VolumeLifecycle(conn).own_disc_read_in_rebuild(volume_id)
        result.needs_verify.append(label)
    conn.commit()
    result.needs_verify.sort()


def _mark_burn_unknown(
    conn: sqlite3.Connection,
    result: RebuildResult,
) -> None:
    """Mark the volumes whose burn state no disc that was read shows (#758).

    A disc catalog lists every volume staged before its disc as it was
    then, so a volume of a newer burn session whose own disc was not read
    comes back STAGING with no disc record and no events, which is how a
    never-burned volume looks.  Each volume that is STAGING/BURNING with
    no disc record and no burn evidence is marked
    (:meth:`~lcsas.db.lifecycle.VolumeLifecycle.burn_state_not_known`) and
    listed in ``result.burn_unknown``.  One marked already (a disc staged
    from a rebuilt catalog carries the mark) is listed, not marked again.
    """
    lifecycle = VolumeLifecycle(conn)
    rows = conn.execute(
        """SELECT v.volume_id, v.label FROM volumes v
           WHERE v.status IN ('STAGING', 'BURNING')
             AND NOT EXISTS (SELECT 1 FROM volume_copies vc
                             WHERE vc.volume_id = v.volume_id)
           ORDER BY v.label"""
    ).fetchall()
    for volume_id, label in rows:
        if lifecycle.burn_evidence(volume_id) is not None:
            continue
        lifecycle.burn_state_not_known(volume_id)
        result.burn_unknown.append(label)
    conn.commit()


def _number_events_by_date(conn: sqlite3.Connection) -> None:
    """Give the merged events their numbers again in the order of their
    dates (#1334).

    The newest disc is merged first, so an event only an older disc still
    has came after every newer one.  A reader that takes the last row, or
    breaks a tie of two dates by the number, read the older one last."""
    out_of_order = conn.execute(
        """SELECT 1 FROM (
               SELECT julianday(event_date) AS day,
                      LAG(julianday(event_date)) OVER (ORDER BY event_id)
                          AS before
               FROM volume_events)
           WHERE day < before LIMIT 1""").fetchone()
    if out_of_order is None:
        return
    numbers = [(new, int(r[0])) for new, r in enumerate(conn.execute(
        "SELECT event_id FROM volume_events "
        "ORDER BY julianday(event_date), event_id").fetchall(), 1)]
    # Through negative numbers: no two rows may share one on the way.
    conn.executemany(
        "UPDATE volume_events SET event_id = -? WHERE event_id = ?", numbers)
    conn.execute("UPDATE volume_events SET event_id = -event_id")
    conn.commit()


def _finish(
    target: sqlite3.Connection,
    state: _MergeState,
    sources: list[_Source],
) -> None:
    """The steps after every disc is merged, in this order: the is_pruned
    summary, the volumes whose own disc was read (#678) and the newest
    burn session (#1009), the volumes of unknown burn state (#758), the
    order of the events, and the label mark over every catalog file that was found, refused and
    failed ones included (#676, #957)."""
    result = state.result
    if state.is_pruned_conflicts:
        result.warnings.append(
            f"{state.is_pruned_conflicts} pack record(s) in staler disc catalogs "
            "disagreed on is_pruned — kept the freshest catalog's view "
            "(discs are merged newest-first)."
        )

    _promote_read_discs(target, state.own_uuids, result)
    _mark_burn_unknown(target, result)
    _number_events_by_date(target)

    # #676: never reissue a label number that any disc carries.
    from lcsas.db.label_mark import label_seq, merge_label_high_water
    result.label_mark = merge_label_high_water(
        target, [s.catalog_db for s in sources if not s.missing])
    for (label,) in target.execute("SELECT label FROM volumes"):
        if label_seq(str(label)) == result.label_mark:
            result.label_mark_label = str(label)
    target.commit()


def rebuild_catalog(
    disc_paths: list[Path],
    output_db: Path,
    *,
    lock_timeout: float | None = None,
) -> RebuildResult:
    """Merge the disc catalogs from *disc_paths* into *output_db*.

    Each entry in *disc_paths* should be a mounted LCSAS disc directory
    containing a ``catalog.db`` file.  The output catalog is created if it
    does not exist.  An output that already holds a catalog's records (any
    row but its locations) raises :class:`RebuildRefusedError` and is not
    touched (#1181): a rebuild makes a catalog from discs alone, so the
    discs read in one run, or the same discs read again into a new file,
    give the same catalog.

    Conflict resolution (recency-aware, FMA-06):
    - Discs are merged NEWEST-first.  Freshness per disc is the newest
      timestamp in the rows of its ``catalog.db`` (volumes, discs, events,
      burn sessions, splits); the file mtime only breaks a tie (#686).
      The merge result does not depend on the order discs are listed.
    - Records with the same natural key keep the freshest catalog's view
      (newest-first ordering; a row already there is kept).  No row is
      dropped by a constraint: a value a CHECK refuses is an error for
      that disc, never an ignored row (#963).
    - Recorded password splits (``key_escrow``) follow the freshest
      catalog that knows the repository, including a split cleared since
      an older disc was staged (#573, #686).
    - Volume status follows the freshest catalog that mentions the volume,
      including downgrades to DEPRECATED/DESTROYED.  A stale disc claiming
      a volume is more alive than the freshest record (the resurrection
      hazard) is reported in :attr:`RebuildResult.warnings`.
    - A volume whose own disc is one of the inputs (its uuid is in the
      disc's ``volume_info.json``) and is still STAGING/BURNING after the
      merge becomes BURNED and is listed in
      :attr:`RebuildResult.needs_verify` (#678).
    - A volume the rebuild brought in that is still STAGING/BURNING with
      no disc record and no burn evidence gets a NOTE saying its burn
      state is unknown and is listed in
      :attr:`RebuildResult.burn_unknown` (#758).

    Sources (#963):
    - Every source is opened read-only and immutable: the rebuild never
      writes a disc catalog, nor a ``-wal``/``-journal`` file beside it.
      One of an older schema is merged from a migrated copy, made beside
      the output and removed again (:func:`_in_this_schema`, #1334).
    - Each is read before anything is merged.  One that cannot be read,
      or that holds a value this LCSAS does not know, is refused in
      words ("written by a newer LCSAS (schema vN)" for a newer schema);
      a newer one whose values all fit is merged with a warning.
    - Discs of more than one archive (no repository and no volume
      shared, :func:`_archives`) raise :class:`RebuildRefusedError`
      before the output is touched, naming each archive's discs and
      backup sets (#1182).
    - Two volumes with one label and different uuids stop the rebuild
      before the output is touched; the error names the discs of both.
    - :attr:`RebuildResult.as_of` and :attr:`RebuildResult.newest_disc`
      say how recent the rebuilt catalog is.

    The output is checked and the merge done under the output's catalog
    lock (``<output_db>.lock``, as every command that writes a catalog
    takes it), so a command writing that catalog waits for the rebuild,
    or it for them (#1093).

    Args:
        disc_paths: List of mounted disc root directories.
        output_db: Path to the new master catalog.
        lock_timeout: Seconds to wait for the catalog lock; None waits
            for as long as it takes.  On expiry CatalogLockTimeout is
            raised and nothing was merged.

    Raises:
        RebuildRefusedError: a disc is named twice, the output holds
            records, or the discs are of more than one archive.  Nothing
            was written.

    Returns:
        :class:`RebuildResult` with merge statistics, warnings, and errors.
    """
    # #963: read every source before anything is merged: its schema
    # version, whether every value fits this LCSAS, its labels and its
    # repositories.  A disc that cannot be merged is refused here, in
    # words.
    _refuse_duplicates(disc_paths, output_db)
    sources = [_read_source(disc_path) for disc_path in disc_paths]
    readable = [s for s in sources if not s.refusal]
    # #1182: discs of two archives: stop before the output is touched.
    # A foreign disc whose labels also collide gets this message, the
    # one that names its cause.
    _refuse_other_archives(readable)

    # #1093: the output may be the path of a live master catalog that a
    # cron 'scan' or 'stage' writes, so the rebuild holds the catalog
    # lock from the check that it holds no records to the last write.
    from lcsas.db.connection import catalog_lock, refresh_statistics

    with catalog_lock(output_db, timeout=lock_timeout):
        _refuse_output_with_records(output_db)
        # Two volumes with one label: stop before the output is touched.
        clashes = _label_clashes(readable)
        if clashes:
            for message in clashes:
                _logger.error("%s", message)
            return RebuildResult(
                discs_skipped=len(disc_paths), errors=list(clashes),
            )

        conn = _open_output(output_db)
        try:
            result = _merge_disc_catalogs(conn, sources)
            refresh_statistics(conn)
            return result
        finally:
            conn.close()
