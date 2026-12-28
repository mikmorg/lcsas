"""Volume consolidation — merge multiple small volumes into a larger one."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from lcsas.config.media import MediaType
from lcsas.db.lifecycle import VolumeLifecycle
from lcsas.db.models import Pack
from lcsas.db.queries import get_packs_on_volumes
from lcsas.db.sessions import update_session_status
from lcsas.db.volumes import get_volume_by_id

#: Plans the volumes a stage makes of some packs on a media type
#: (``BurnOrchestrator.plan_volumes``): one ``(packs, bytes)`` per volume.
VolumePlanner = Callable[[list[Pack], MediaType], list[tuple[list[Pack], int]]]


def consolidation_note(session_id: str) -> str:
    """Detail of the NOTE event that ties a source volume to the burn
    session its packs were staged into (#677).  ``session abort`` of that
    session finds the sources by it (no schema change: volume_events)."""
    return f"consolidation: packs staged into burn session {session_id}"


def release_consolidation_sources(
    conn: sqlite3.Connection,
    session_id: str,
) -> list[str]:
    """Return the CONSOLIDATING sources of *session_id* to VERIFIED.

    Called when that burn session is aborted, so its sources do not stay
    CONSOLIDATING with nothing left to finish.  Returns their labels.
    """
    rows = consolidation_sources(conn, session_id)
    lifecycle = VolumeLifecycle(conn)
    for volume_id, _label in rows:
        lifecycle.consolidation_abandoned(volume_id)
    conn.commit()
    return [label for _vid, label in rows]


def consolidation_sources(
    conn: sqlite3.Connection,
    session_id: str,
) -> list[tuple[int, str]]:
    """The CONSOLIDATING sources of *session_id*, as (volume_id, label).

    Read only: what :func:`release_consolidation_sources` would release
    (``session abort --dry-run`` names them, #1085, #1208).  Only a
    volume whose newest consolidation is this one: after an undone one it
    may be a source of another session (#1215 review).
    """
    rows = conn.execute(
        """SELECT DISTINCT v.volume_id, v.label FROM volumes v
           JOIN volume_events e ON e.volume_id = v.volume_id
           WHERE v.status = 'CONSOLIDATING'
             AND e.event_type = 'NOTE'
             AND e.detail = ?
             AND NOT EXISTS (
                 SELECT 1 FROM volume_events newer
                 WHERE newer.volume_id = e.volume_id
                   AND newer.event_type = 'NOTE'
                   AND (julianday(newer.event_date), newer.event_id)
                       > (julianday(e.event_date), e.event_id)
                   AND newer.detail LIKE ?)
           ORDER BY v.label""",
        (consolidation_note(session_id), consolidation_note("%")),
    ).fetchall()
    return [(int(r[0]), str(r[1])) for r in rows]


def sources_consolidated_for(
    conn: sqlite3.Connection, location: str,
) -> set[int]:
    """The CONSOLIDATING volumes whose packs were staged on new volumes
    for *location* (#1302)."""
    return {
        volume_id
        for (session_id,) in conn.execute(
            """SELECT DISTINCT sv.session_id FROM session_volumes sv
               JOIN volumes v USING (volume_id) WHERE v.location = ?""",
            (location,)).fetchall()
        for volume_id, _label in consolidation_sources(conn, str(session_id))
    }


def sessions_of(
    conn: sqlite3.Connection, volume_ids: Iterable[int],
) -> list[str]:
    """The burn sessions *volume_ids* belong to."""
    found: set[str] = set()
    for volume_id in volume_ids:
        found.update(str(r[0]) for r in conn.execute(
            "SELECT session_id FROM session_volumes WHERE volume_id = ?",
            (volume_id,),
        ))
    return sorted(found)


def stranded_consolidations(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """The burn sessions with no volume left whose sources are still
    CONSOLIDATING (session -> the sources' labels): nothing will finish
    them.  An LCSAS before v1.0.0-rc17 left them so (#1215);
    :func:`release_emptied_sessions` releases them.

    Not a source whose session the catalog does not know (a catalog
    rebuilt from discs may lack it): its new volumes may have discs.
    """
    found: dict[str, list[str]] = {}
    for (session_id,) in conn.execute(
        """SELECT bs.session_id FROM burn_sessions bs
           WHERE NOT EXISTS (SELECT 1 FROM session_volumes sv
                             WHERE sv.session_id = bs.session_id)
           ORDER BY bs.session_id""",
    ).fetchall():
        sources = consolidation_sources(conn, str(session_id))
        if sources:
            found[str(session_id)] = [label for _vid, label in sources]
    return found


def release_emptied_sessions(
    conn: sqlite3.Connection, session_ids: Iterable[str],
) -> list[str]:
    """Release the sources of each of *session_ids* that has no volume
    left (#1215): its new volumes were deleted one by one (``session abort
    --volume``, ``catalog reconcile --fix``), so nothing will finish the
    consolidation.  Returns their labels."""
    released: list[str] = []
    for session_id in session_ids:
        if conn.execute(
            "SELECT 1 FROM session_volumes WHERE session_id = ? LIMIT 1",
            (session_id,),
        ).fetchone() is None:
            sources = release_consolidation_sources(conn, session_id)
            if sources:
                # Done with: a later 'session abort' of it must not release
                # these volumes from another consolidation.
                update_session_status(conn, session_id, "CLEANED")
            released.extend(sources)
    return released


@dataclass
class ConsolidationPlan:
    """Plan for merging source volumes into a target volume."""

    source_volume_ids: list[int]
    source_labels: list[str]
    active_packs: list[Pack]
    total_active_bytes: int
    target_media_type: MediaType
    volumes_needed: int
    # Pruned packs on the source volumes that will NOT migrate — surfaced
    # so a mis-pruned pack is caught before its discs are deprecated (BURN-09).
    pruned_left_behind: list[Pack] = field(default_factory=list)


class VolumeMerger:
    """Plans and executes volume consolidation.

    Consolidation reads active (non-pruned) packs from the local mirror
    (no disc insertion needed) and burns them to new, larger volumes.
    Source volumes are then marked as DEPRECATED.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        metadata_reserve_bytes: int = 104_857_600,
        plan_volumes: VolumePlanner | None = None,
    ) -> None:
        """*plan_volumes*, when given, counts the volumes the way
        ``consolidate --execute`` stages them: the measured disc metadata
        (#811) and the stage's bin-packing (#862).  Without it (no
        config) the count is an estimate from *metadata_reserve_bytes*.
        """
        self._conn = conn
        self._metadata_reserve_bytes = metadata_reserve_bytes
        self._plan_volumes = plan_volumes

    def plan_consolidation(
        self,
        source_volume_ids: list[int],
        target_media_type: MediaType,
    ) -> ConsolidationPlan:
        """Create a consolidation plan.

        Args:
            source_volume_ids: IDs of volumes to merge.
            target_media_type: Media type for the target volume(s).

        Returns:
            ConsolidationPlan with the list of active packs to migrate.
        """
        # Validate source volumes exist
        source_labels: list[str] = []
        for vid in source_volume_ids:
            vol = get_volume_by_id(self._conn, vid)
            source_labels.append(vol.label)

        # Get active packs from source volumes
        active_packs = get_packs_on_volumes(self._conn, source_volume_ids)
        total_bytes = sum(p.size_bytes for p in active_packs)

        # Pruned packs stay behind — list them rather than silently exclude.
        pruned_left_behind = get_packs_on_volumes(
            self._conn, source_volume_ids, pruned=True,
        )

        if self._plan_volumes is not None and active_packs:
            volumes_needed = len(
                self._plan_volumes(active_packs, target_media_type))
        else:
            from lcsas.binpack.algorithm import estimate_volumes_needed
            volumes_needed = estimate_volumes_needed(
                total_bytes,
                target_media_type.capacity_bytes,
                reserved=self._metadata_reserve_bytes,
                ecc_overhead_pct=target_media_type.ecc_overhead_pct,
            )

        return ConsolidationPlan(
            source_volume_ids=source_volume_ids,
            source_labels=source_labels,
            active_packs=active_packs,
            total_active_bytes=total_bytes,
            target_media_type=target_media_type,
            volumes_needed=volumes_needed,
            pruned_left_behind=pruned_left_behind,
        )

    def deprecate_sources(
        self,
        source_volume_ids: list[int],
        *,
        allow_fewer_locations: bool = False,
    ) -> None:
        """Mark source volumes as DEPRECATED after successful consolidation.

        This is the second step of a two-phase consolidation.  Call
        :meth:`mark_sources_consolidating` *before* starting the burn so
        that a crash leaves volumes in a recognisable interrupted state rather
        than silently ACTIVE.

        All or nothing: when one volume is refused (``ValueError``, its
        one-line reason), none is deprecated (#905).
        *allow_fewer_locations* is ``consolidate --deprecate
        --allow-fewer-locations`` (#1178).
        """
        lifecycle = VolumeLifecycle(self._conn)
        try:
            for vid in source_volume_ids:
                lifecycle.consolidation_finished(
                    vid, allow_fewer_locations=allow_fewer_locations)
        except ValueError:
            self._conn.rollback()
            raise
        self._conn.commit()

    def mark_sources_consolidating(
        self,
        source_volume_ids: list[int],
        session_id: str | None = None,
    ) -> None:
        """Transition source volumes to CONSOLIDATING before the burn starts.

        Marking volumes CONSOLIDATING before the burn provides a crash
        marker: if the process crashes, the owner can inspect the catalog
        and either re-run the burn (transition back to VERIFIED) or
        complete the deprecation manually, rather than finding volumes
        silently stuck as ACTIVE with no indication of intent.

        With *session_id* (the burn session the packs were staged into),
        each source also gets a :func:`consolidation_note` event, so
        aborting that session returns the sources to VERIFIED (#677).
        """
        lifecycle = VolumeLifecycle(self._conn)
        note = consolidation_note(session_id) if session_id is not None else None
        for vid in source_volume_ids:
            lifecycle.consolidation_started(vid, note=note)
        self._conn.commit()
