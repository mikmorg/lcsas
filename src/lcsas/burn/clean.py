"""Cleaning a burn session, and aborting one that was never burned.

``lcsas stage --clean`` removes the ISOs and the staging folder of a
session that was burned; ``lcsas session abort`` also deletes its volumes
that were never burned, so that the next stage takes their packs again.
Both refuse to delete a volume that a disc may exist of, or that a burned
disc names (#1318).
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field

from lcsas.db.lifecycle import Refusal, VolumeLifecycle
from lcsas.db.models import Volume
from lcsas.db.pack_copies import DURABLE_SQL, packs_released
from lcsas.db.sessions import (
    get_session_volumes,
    resolve_session_id,
    update_session_status,
)
from lcsas.exceptions import InputError
from lcsas.utils.fs import safe_remove_tree

_logger = logging.getLogger(__name__)


def _unrecorded_burn_refusal(
    what: str, volumes: list[tuple[str, str]],
) -> str:
    """The clean/abort refusal for burned volumes with no disc record.

    *volumes* is (label, why) per volume, as from
    ``SessionCleaner._unrecorded_burned_session_volumes``.
    """
    listed = "; ".join(f"{label} is {why}" for label, why in volumes)
    one = len(volumes) == 1
    label = volumes[0][0] if one else "<label>"
    return (
        f"Refusing to clean or abort {what}: {listed}. A disc of "
        f"{'it' if one else 'each'} may exist (a catalog rebuilt from "
        f"discs records the newest discs like this), so "
        f"{'it is' if one else 'they are'} never deleted. Nothing was "
        f"deleted. For each disc you hold, put it "
        f"in the drive and run 'lcsas verify {label} --disc --location "
        f"<where it is kept>', or import its burn receipt with 'lcsas "
        f"catalog import-receipts'. That records the disc; then run this "
        f"command again."
    )


def _burn_unknown_refusal(
    what: str, labels: list[str], abort_cmd: str,
) -> str:
    """The clean/abort refusal for volumes a catalog rebuild brought in
    with no record of whether they were burned (#758)."""
    one = len(labels) == 1
    return (
        f"Refusing to clean or abort {what}: {', '.join(labels)} "
        f"{'comes' if one else 'come'} from a catalog rebuilt from discs, "
        f"and no disc it read shows whether {'it was' if one else 'they were'}"
        f" burned. A disc of {'it' if one else 'each'} may exist. Nothing "
        f"was deleted. For each disc you hold, put it in the drive and run "
        f"'lcsas verify <label> --disc --location <where it is kept>', or "
        f"import its burn receipt with 'lcsas catalog import-receipts'. If "
        f"you are sure no disc of {'it' if one else 'them'} was ever "
        f"burned, run '{abort_cmd} --never-burned'."
    )


def _abort_volume_refusal(label: str, refusal: Refusal) -> str:
    """Why ``session abort --volume`` refuses *label*
    (:meth:`~lcsas.db.lifecycle.VolumeLifecycle.may_delete`)."""
    if refusal.kind == "status":
        return (
            f"Volume {label} has status {refusal.status} — only never-burned "
            f"(STAGING/BURNING) volumes can be aborted."
        )
    if refusal.kind == "disc":
        return (
            f"Volume {label} has a recorded disc — a burned disc "
            f"exists, refusing to abort it."
        )
    if refusal.kind == "burned":
        return _unrecorded_burn_refusal(
            f"volume {label}",
            [(label, f"{refusal.status}, but {refusal.evidence}")],
        )
    return _burn_unknown_refusal(
        f"volume {label}", [label], f"lcsas session abort --volume {label}",
    )


@dataclass
class AbortSummary:
    """What an abort returned to the unarchived pool."""

    volumes_deleted: int
    packs_reclaimed: int
    bytes_reclaimed: int
    labels: list[str] = field(default_factory=list)
    # Consolidation sources returned to VERIFIED (#677, #817).
    sources_released: list[str] = field(default_factory=list)


@dataclass
class AbortPlan:
    """What an abort of a burn session would do (:meth:`SessionCleaner.abort_plan`)."""

    session_id: str
    #: The session's status and when it was staged.
    status: str
    staged_at: str
    #: (label, status) of each volume it would delete: never burned.
    volumes: list[tuple[str, str]]
    #: Consolidation sources it would return to VERIFIED (#817).
    sources: list[str]
    #: #1231: :func:`burned_siblings_warning` for the volumes it deletes.
    lists_warning: str = ""
    #: (label, status) of each volume it keeps but whose ISO image, still
    #: there, it removes (#1216).
    kept: list[tuple[str, str]] = field(default_factory=list)


#: #1318: the flag that lets ``session abort`` and ``catalog reconcile
#: --fix`` delete a volume a burned disc of the same location names.
ALLOW_INCOMPLETE_LOCATION = "--allow-incomplete-location"


@dataclass(frozen=True)
class HalfBurned:
    """#1318: never-burned volumes of a burn session staged for a
    location where a volume of the same session has a disc in service."""

    location: str
    session_id: str
    #: The never-burned volumes (the ones a deletion would take).
    waiting: tuple[str, ...]
    #: The session's volumes with a disc in service at the location.
    burned: tuple[str, ...]


def half_burned(
    conn: sqlite3.Connection, volume_ids: Sequence[int],
) -> list[HalfBurned]:
    """#1318: which of *volume_ids* (never-burned volumes) were staged
    for a location where a volume of the same burn session has a disc in
    service; one entry for each location and session, in that order.

    The discs of a burn session list the backups that stage took (the
    catalog and each set's snapshots on them) and name every volume of
    the session by its planned label.  Deleting one of those volumes
    while its sibling's disc is in service leaves the location with a
    newest disc that lists backups it cannot restore, by any tier, until
    a later stage for the location is burned.  A volume staged by rc7 or
    older is for no known location (#1204): any location with a
    sibling's disc counts.

    Not a volume whose every pack a disc in service at the location
    holds by now: its first disc failed, say, and a later stage put its
    packs on another volume.  The location restores those backups then,
    and its deletion takes nothing away.
    """
    if not volume_ids:
        return []
    from lcsas.db.first_disc import STAGED_FOR_UNKNOWN_SQL
    from lcsas.db.queries import volume_packs_missing_at

    ids = ",".join("?" * len(volume_ids))
    rows = conn.execute(
        f"""SELECT DISTINCT vc.location, sv.session_id, v.label, b.label,
                   v.volume_id
            FROM volumes v
            JOIN session_volumes sv ON sv.volume_id = v.volume_id
            JOIN session_volumes bsv ON bsv.session_id = sv.session_id
            JOIN volumes b ON b.volume_id = bsv.volume_id
            JOIN volume_copies vc ON vc.volume_id = b.volume_id
            WHERE v.volume_id IN ({ids})
              AND b.volume_id NOT IN ({ids})
              AND vc.status = 'ACTIVE'
              AND (vc.location = v.location OR {STAGED_FOR_UNKNOWN_SQL})
            ORDER BY vc.location, sv.session_id, v.label, b.label""",
        [*volume_ids, *volume_ids]).fetchall()
    found: dict[tuple[str, str], tuple[list[str], list[str]]] = {}
    lacks: dict[tuple[int, str], bool] = {}
    for location, session_id, waiting, burned, volume_id in rows:
        key = (int(volume_id), str(location))
        if key not in lacks:
            lacks[key] = volume_packs_missing_at(conn, [key[0]], key[1]) > 0
        if not lacks[key]:
            continue
        mine = found.setdefault((str(location), str(session_id)), ([], []))
        if waiting not in mine[0]:
            mine[0].append(str(waiting))
        if burned not in mine[1]:
            mine[1].append(str(burned))
    return [HalfBurned(location, session_id, tuple(w), tuple(b))
            for (location, session_id), (w, b) in found.items()]


def half_burned_refusal(
    conn: sqlite3.Connection, volume_ids: Sequence[int],
) -> str:
    """#1318: why *volume_ids* are not deleted without
    :data:`ALLOW_INCOMPLETE_LOCATION`, and what to do; "" when
    :func:`half_burned` finds none."""
    from lcsas.burn.next_step import RefusalKind, plan_burn
    from lcsas.config.restage import restage_command, sets_of

    parts = []
    for case in half_burned(conn, volume_ids):
        waiting, burned = ", ".join(case.waiting), ", ".join(case.burned)
        again = restage_command(case.location, sets_of(conn, case.waiting))
        one = len(case.waiting) == 1
        have = ("has a disc" if len(case.burned) == 1 else "have discs")
        # An ISO that is gone (#1221) is what the text further down is for.
        if any(r.kind is not RefusalKind.ISO_NOT_HERE for r in plan_burn(
                conn, case.session_id, case.location).refusals):
            # 'burn' refuses the session (staged before a password
            # split, its stage unfinished, an ISO changed...): its fix
            # may be this abort, so the burn is not the step named.
            parts.append(
                f"Not deleting {waiting}: staged for {case.location} in "
                f"burn session {case.session_id} together with {burned}, "
                f"which {have} in service there. The discs of that "
                f"session list the backups it staged and name {waiting} "
                f"for some of their packs. Without {waiting}, those "
                f"backups cannot be restored from the discs at "
                f"{case.location}, by any restore tier, until a new volume "
                f"with those packs is burned for {case.location}. 'lcsas "
                f"burn' refuses that session as it is ('lcsas burn "
                f"--session {case.session_id} --dry-run' says why). "
                + ("If a disc of it was burned on another computer, import "
                   "its receipt" if one else
                   "If discs of them were burned on another computer, "
                   "import their receipts")
                + " ('lcsas catalog import-receipts <receipt files>'). "
                f"Otherwise run the same command again with "
                f"{ALLOW_INCOMPLETE_LOCATION}, then at once "
                f"'{again}' and burn the volume "
                f"it stages: its disc completes {case.location}. (That "
                f"stage takes these packs only once {waiting} "
                + ("is" if one else "are") + " deleted.)"
            )
            continue
        parts.append(
            f"Not deleting {waiting}: staged for {case.location} in burn "
            f"session {case.session_id} together with {burned}, which "
            f"{have} in service there. The discs of that session list the "
            f"backups it staged and name {waiting} for some of their "
            f"packs. Without {waiting}, those backups cannot be restored "
            f"from the discs at {case.location}, by any restore tier, "
            f"until a new volume with those packs is burned for "
            f"{case.location}. "
            + (f"If the ISO of {waiting} is still there, burn it"
               if one else
               f"If the ISOs of {waiting} are still there, burn them")
            + f" ('lcsas burn --session {case.session_id}', or 'lcsas "
            f"burn-iso' on the computer with the drive); "
            + ("if a disc of it was burned on another computer, import "
               "its receipt" if one else
               "if discs of them were burned on another computer, import "
               "their receipts")
            + " ('lcsas catalog import-receipts <receipt files>'). Only if "
            + ("it" if one else "they")
            + f" cannot be burned any more: run the same command again "
            f"with {ALLOW_INCOMPLETE_LOCATION}, then at once "
            f"'{again}' and burn the volume it "
            f"stages: its disc completes {case.location}. (That stage "
            f"takes these packs only once {waiting} "
            + ("is" if one else "are") + " deleted.)"
        )
    return " ".join(parts)


def burned_siblings_warning(
    conn: sqlite3.Connection, volume_ids: Sequence[int],
) -> str:
    """#1231: what to tell the owner before *volume_ids* are deleted while
    volumes staged in the same burn session were burned; "" when none
    were.

    Each disc of a burn session carries the catalog and the snapshots of
    the backups that stage took, and pack lists (LCSAS_PACKS.txt) that
    name every volume of the session by its planned label.  The deleted
    volumes' labels are never issued again (#676), so the burned discs
    list backups whose packs they place on discs that will never exist.
    Every restore tier is affected (#1318; it was said of tiers 2 and 2b
    only): a restore of such a backup from those discs ends with its
    files not restored.  That lasts until a later stage is burned: its
    discs name the discs that hold those packs then.  Read before the
    volumes are deleted.  When a burned sibling's disc is in service at
    the location the volumes were staged for, the deletion is refused
    without :data:`ALLOW_INCOMPLETE_LOCATION`
    (:func:`half_burned_refusal`)."""
    if not volume_ids:
        return ""
    from lcsas.config.restage import (
        next_stage_command,
        restage_command,
        sets_of,
    )

    ids = ",".join("?" * len(volume_ids))
    deleted = [str(r[0]) for r in conn.execute(
        f"SELECT label FROM volumes WHERE volume_id IN ({ids}) "
        "ORDER BY label", list(volume_ids))]
    burned = [str(r[0]) for r in conn.execute(
        f"""SELECT DISTINCT v.label FROM session_volumes sv
            JOIN volumes v USING (volume_id)
            WHERE sv.session_id IN (
                  SELECT session_id FROM session_volumes
                  WHERE volume_id IN ({ids}))
              AND sv.volume_id NOT IN ({ids})
              AND (v.status IN {DURABLE_SQL}
                   OR EXISTS (SELECT 1 FROM volume_copies vc
                              WHERE vc.volume_id = v.volume_id))
            ORDER BY v.label""",
        [*volume_ids, *volume_ids])]
    if not burned:
        return ""
    # The stage that takes the packs again: the one for the location the
    # deleted volumes were staged for (#1318; not known for a volume
    # staged by rc7 or older, #1204).
    from lcsas.db.first_disc import STAGED_FOR_UNKNOWN_SQL

    places = [str(r[0]) for r in conn.execute(
        f"SELECT DISTINCT v.location FROM volumes v "
        f"WHERE v.volume_id IN ({ids}) AND v.location != '' "
        f"AND NOT {STAGED_FOR_UNKNOWN_SQL} ORDER BY 1", list(volume_ids))]
    sets = sets_of(conn, deleted)
    stage = (" and ".join(f"'{restage_command(place, sets)}'"
                          for place in places)
             if places else f"'{next_stage_command()}'")
    return (
        f"Burned volume(s) of the same burn session: {', '.join(burned)}. "
        f"Their discs list the backups that session staged, and their "
        f"pack lists (LCSAS_PACKS.txt) name {', '.join(deleted)}, which "
        f"will then never exist (a label is never used twice). Until a "
        f"later stage is burned, the backups that need a pack of "
        f"{', '.join(deleted)} cannot be restored from those discs, by "
        f"any restore tier: the restore lists them and then cannot find "
        f"their packs. Older backups are not affected. Stage and burn "
        f"again at once ({stage}, then burn it): the newest disc then "
        f"names where those packs went."
    )


def session_volumes_without_disc(
    conn: sqlite3.Connection, session_id: str,
) -> list[tuple[int, str, str]]:
    """(volume_id, label, status) of a burn session's STAGING, BURNING
    and BURNED volumes that have no ``volume_copies`` row."""
    rows = conn.execute(
        """SELECT v.volume_id, v.label, v.status FROM volumes v
           JOIN session_volumes sv ON sv.volume_id = v.volume_id
           WHERE sv.session_id = ?
             AND v.status IN ('STAGING', 'BURNING', 'BURNED')
             AND NOT EXISTS (
                 SELECT 1 FROM volume_copies vc
                 WHERE vc.volume_id = v.volume_id
             )
           ORDER BY v.label""",
        (session_id,),
    ).fetchall()
    return [(row["volume_id"], row["label"], row["status"])
            for row in rows]


class SessionCleaner:
    """Cleans and aborts the burn sessions of a catalog.

    It needs the catalog alone: no config, no xorriso and no dvdisaster.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def clean_session(
        self,
        session_ref: str = "latest",
        *,
        force: bool = False,
        never_burned: bool = False,
        dry_run: bool = False,
        allow_incomplete_location: bool = False,
    ) -> list[str]:
        """Remove staged ISOs and staging directories for a burn session.

        Refuses to clean a burn session whose volumes were never burned: the
        ISOs/staging tree are the only burnable artifacts, while the catalog
        would keep claiming the packs "archived" on phantom STAGING volumes.
        With ``force=True`` those volumes are deleted first, returning their
        packs to the unarchived pool, then cleaning proceeds.

        A volume that was burned but has no disc record (BURNED with no
        ``volume_copies`` row, as a catalog rebuilt from discs records the
        newest burn session, or STAGING/BURNING with an event that records
        a good disc) is never deleted: the whole clean is refused, with or
        without ``force``, before anything is removed.

        A volume a catalog rebuild brought in with no record of whether it
        was burned (:meth:`lcsas.db.lifecycle.VolumeLifecycle.burn_unknown`,
        #758) is refused the same way, unless *never_burned*: the owner
        confirms no disc of it was burned, and it is then deleted like a
        never-burned volume.

        With ``force=True`` the burn session is aborted, so when it is a
        consolidation session its CONSOLIDATING sources go back to
        VERIFIED, as ``session abort`` always did (#677, #817).  Returns
        their labels (empty for any other session, and without *force*:
        a plain clean after the burn keeps them CONSOLIDATING for
        ``consolidate --deprecate``).

        The burn receipts are under ``<db dir>/receipts/``
        (``BurnOrchestrator._write_durable_receipt``), which this method
        never touches.  [BURN-08]

        With *dry_run* (#1085) every refusal above is still checked and
        raised, then what a real clean would delete is logged and nothing
        is changed (no catalog row, no file).  Returns the consolidation
        sources that *force* would return to VERIFIED.
        """
        session_id = resolve_session_id(self._conn, session_ref)
        session_vols = get_session_volumes(self._conn, session_id)

        strandable = self._delete_checks(session_id,
                                         never_burned=never_burned)
        if strandable and not force:
            labels = ", ".join(label for _vid, label in strandable)
            raise InputError(
                f"Session {session_id} has {len(strandable)} volume(s) with "
                f"no verified disc ({labels}) — never burned, or burned "
                f"but post-burn verification failed. Cleaning now would "
                f"permanently strand their packs as falsely 'archived'. "
                f"{self._clean_refusal_step(session_id, strandable)}"
            )
        # #1318: not while a disc in service at the same location names
        # them, unless the owner says so.
        self._refuse_half_burned([vid for vid, _label in strandable],
                                 allow=allow_incomplete_location)

        if dry_run:
            return self._clean_preview(session_id, strandable, force=force)

        lifecycle = VolumeLifecycle(self._conn)
        for vid, label in strandable:
            reclaim = self._reclaim_summary([vid])
            _logger.info(
                "Volume %s has no verified disc — deleting; %d pack(s) "
                "return to the unarchived pool",
                label, reclaim.packs_reclaimed,
            )
            lifecycle.never_burned_deleted(vid, never_burned=never_burned)

        # #958: a blank path (a catalog rebuilt from discs) is not on
        # this computer: nothing to remove.  Never Path(''), the cwd.
        from lcsas.db.sessions import get_session, recorded_path

        for sv in session_vols:
            iso_path = recorded_path(sv.iso_path)
            if iso_path is not None and iso_path.is_file():
                iso_path.unlink()

        session = get_session(self._conn, session_id)
        staging_dir = recorded_path(session.staging_dir)
        if staging_dir is None:
            _logger.info(
                "The catalog records no staging folder for session %s (a "
                "catalog rebuilt from discs): nothing to remove. 'lcsas "
                "staging clean' removes a folder of it left in the staging "
                "area.", session_id,
            )
        elif staging_dir.exists():
            safe_remove_tree(staging_dir)

        # Aborted sessions reuse CLEANED: the sessions.status CHECK allows
        # no ABORTED value (no table rebuild for one); the log carries the
        # distinction.
        update_session_status(self._conn, session_id, "CLEANED")

        if not force:
            return []
        # #817: an abort ('session abort') returns a consolidation's
        # sources to VERIFIED; nothing is left to finish them.
        from lcsas.consolidate.merger import release_consolidation_sources

        released = release_consolidation_sources(self._conn, session_id)
        if released:
            _logger.info(
                "Returned %d consolidation source volume(s) to VERIFIED: %s",
                len(released), ", ".join(released),
            )
        return released

    def _delete_checks(
        self, session_id: str, *, never_burned: bool,
    ) -> list[tuple[int, str]]:
        """The refusals before a clean or an abort deletes anything; then
        the session's volumes an abort deletes
        (:meth:`_strandable_session_volumes`)."""
        # A volume that was burned but whose disc is not recorded yet
        # (a catalog rebuilt from discs) is never deleted, aborting or
        # not.  Checked first: nothing is deleted when any is found.
        unrecorded = self._unrecorded_burned_session_volumes(session_id)
        if unrecorded:
            raise InputError(
                _unrecorded_burn_refusal(f"session {session_id}", unrecorded)
            )
        # #758: checked next, also before anything is deleted.
        unknown = self._burn_unknown_session_volumes(session_id)
        if unknown and not never_burned:
            raise InputError(_burn_unknown_refusal(
                f"session {session_id}", unknown,
                f"lcsas session abort {session_id}",
            ))
        return self._strandable_session_volumes(
            session_id, never_burned=never_burned,
        )

    def _refuse_half_burned(
        self, volume_ids: Sequence[int], *, allow: bool,
    ) -> None:
        """Raise :func:`half_burned_refusal` for *volume_ids* (ValueError)
        unless *allow* (#1318)."""
        if allow:
            return
        refusal = half_burned_refusal(self._conn, volume_ids)
        if refusal:
            raise InputError(f"{refusal} Nothing was deleted.")

    def abort_plan(
        self, session_ref: str = "latest", *, never_burned: bool = False,
        allow_incomplete_location: bool = False,
    ) -> AbortPlan:
        """What :meth:`abort_session` would delete, after the refusals it
        would raise (ValueError), changing nothing: for the question
        ``session abort`` asks."""
        from lcsas.consolidate.merger import consolidation_sources
        from lcsas.db.sessions import get_session

        session_id = resolve_session_id(self._conn, session_ref)
        session = get_session(self._conn, session_id)
        strandable = self._delete_checks(session_id,
                                         never_burned=never_burned)
        self._refuse_half_burned([vid for vid, _label in strandable],
                                 allow=allow_incomplete_location)
        from lcsas.db.sessions import recorded_path

        rows = self._conn.execute(
            "SELECT v.volume_id, v.label, v.status, sv.iso_path "
            "FROM session_volumes sv JOIN volumes v USING (volume_id) "
            "WHERE sv.session_id = ? ORDER BY v.label", (session_id,),
        ).fetchall()
        statuses = {int(r[0]): str(r[2]) for r in rows}
        deleted = {vid for vid, _label in strandable}
        kept = []
        for vid, label, status, recorded in rows:
            iso_path = recorded_path(str(recorded or ""))
            if (int(vid) not in deleted and iso_path is not None
                    and iso_path.is_file()):
                kept.append((str(label), str(status)))
        return AbortPlan(
            session_id=session_id,
            status=session.status,
            staged_at=session.created_at[:19] if session.created_at else "",
            volumes=[(label, statuses.get(vid, "")) for vid, label
                     in sorted(strandable, key=lambda v: v[1])],
            sources=[label for _vid, label in
                     consolidation_sources(self._conn, session_id)],
            lists_warning=self.burned_siblings_warning(
                [vid for vid, _label in strandable]),
            kept=kept,
        )

    def _clean_preview(
        self,
        session_id: str,
        strandable: list[tuple[int, str]],
        *,
        force: bool,
    ) -> list[str]:
        """Log what :meth:`clean_session` would delete; change nothing
        (#1085).  Returns the consolidation sources *force* would return
        to VERIFIED."""
        from lcsas.consolidate.merger import consolidation_sources
        from lcsas.db.sessions import get_session, recorded_path

        before = 0
        for i, (_vid, label) in enumerate(strandable, 1):
            # A pack on two of them goes back with the last one, as when
            # they are deleted one by one (#1322).
            total = self._reclaim_summary(
                [vid for vid, _label in strandable[:i]]).packs_reclaimed
            returned, before = total - before, total
            _logger.info(
                "[DRY RUN] Would delete volume %s (no verified disc); %d "
                "pack(s) would return to the unarchived pool.",
                label, returned,
            )
        lists_warning = self.burned_siblings_warning(
            [vid for vid, _label in strandable])
        if lists_warning:
            _logger.warning("[DRY RUN] %s", lists_warning)
        for sv in get_session_volumes(self._conn, session_id):
            iso_path = recorded_path(sv.iso_path)
            if iso_path is not None and iso_path.is_file():
                _logger.info("[DRY RUN] Would delete %s", iso_path)
        staging_dir = recorded_path(
            get_session(self._conn, session_id).staging_dir)
        if staging_dir is not None and staging_dir.exists():
            _logger.info("[DRY RUN] Would remove the staging folder %s",
                         staging_dir)
        released = ([label for _vid, label in
                     consolidation_sources(self._conn, session_id)]
                    if force else [])
        if released:
            _logger.info(
                "[DRY RUN] Would return %d consolidation source volume(s) "
                "to VERIFIED: %s", len(released), ", ".join(released),
            )
        _logger.info(
            "[DRY RUN] Would mark session %s cleaned. Nothing was deleted.",
            session_id,
        )
        return released

    def abort_session(
        self, session_ref: str = "latest", *, never_burned: bool = False,
        warned: bool = False, allow_incomplete_location: bool = False,
    ) -> AbortSummary:
        """Abort a never-burned burn session: reclaim its packs, then clean it.

        Deletes the burn session's STAGING/BURNING volumes (returning their packs
        to the unarchived pool so the next `lcsas stage` picks them up),
        removes the ISOs and staging tree, and marks the burn session CLEANED.
        Refused, before anything is deleted, when the burn session has a
        volume that was burned but has no disc record, or one a catalog
        rebuild left with no record of whether it was burned unless
        *never_burned* (see :meth:`clean_session`).  Refused too, unless
        *allow_incomplete_location*, when a volume of the session has a
        disc in service at the location the volumes to delete were staged
        for (#1318, :func:`half_burned_refusal`).  Before deleting, it
        logs :func:`burned_siblings_warning`, unless *warned*: the
        question ``session abort`` asked showed it already.
        """
        session_id = resolve_session_id(self._conn, session_ref)
        # The refusals first, so that nothing is said of a deletion
        # that does not happen.
        strandable = self._delete_checks(session_id,
                                         never_burned=never_burned)
        self._refuse_half_burned([vid for vid, _label in strandable],
                                 allow=allow_incomplete_location)
        summary = self._reclaim_summary([vid for vid, _label in strandable])
        summary.labels = [label for _vid, label in strandable]
        lists_warning = self.burned_siblings_warning(
            [vid for vid, _label in strandable])
        if lists_warning and not warned:
            _logger.warning(lists_warning)

        summary.sources_released = self.clean_session(
            session_id, force=True, never_burned=never_burned,
            allow_incomplete_location=allow_incomplete_location,
        )

        if not strandable:
            # #968: no volume of it was left unburned, so the abort
            # deleted nothing from the catalog; it only cleaned the session.
            _logger.info(
                "Cleaned session %s: it has no volume that was never burned, "
                "so nothing was deleted from the catalog and no pack "
                "returned to the unarchived pool. Its ISOs and staging "
                "folder were removed ('lcsas stage --clean' does the same).",
                session_id,
            )
            return summary

        _logger.info(
            "Aborted session %s: deleted %d volume(s)%s, reclaimed %d "
            "pack(s), %s bytes returned to the unarchived pool.",
            session_id,
            summary.volumes_deleted,
            f" ({', '.join(summary.labels)})" if summary.labels else "",
            summary.packs_reclaimed,
            f"{summary.bytes_reclaimed:,}",
        )
        return summary

    def burned_siblings_warning(self, volume_ids: Sequence[int]) -> str:
        """:func:`burned_siblings_warning` in this catalog."""
        return burned_siblings_warning(self._conn, volume_ids)

    def abortable_volume(
        self, label: str, *, never_burned: bool = False,
        allow_incomplete_location: bool = False,
    ) -> Volume:
        """The volume :meth:`abort_volume` would delete, or the ValueError
        it would refuse with; changes nothing."""
        from lcsas.db.volumes import get_volume_by_label

        vol = get_volume_by_label(self._conn, label)
        if vol is None:
            raise InputError(f"Volume '{label}' not found in catalog.")
        refusal = VolumeLifecycle(self._conn).may_delete(
            vol.volume_id, never_burned=never_burned)
        if refusal is not None:
            raise InputError(_abort_volume_refusal(label, refusal))
        self._refuse_half_burned([vol.volume_id],
                                 allow=allow_incomplete_location)
        return vol

    def abort_volume(
        self, label: str, *, never_burned: bool = False,
        dry_run: bool = False, warned: bool = False,
        allow_incomplete_location: bool = False,
    ) -> AbortSummary:
        """Delete a single stranded never-burned volume by label.

        Covers volumes with no burn session (crash-window strandings from old
        catalogs).  Refuses anything not in STAGING/BURNING, a volume
        with burn evidence, and one a catalog rebuild left with no record
        of whether it was burned unless *never_burned* (#758).  With
        *dry_run*, says what it would delete and changes nothing.  Both
        log :func:`burned_siblings_warning` first, unless *warned* (the
        question ``session abort`` asked showed it already).  Refused,
        unless *allow_incomplete_location*, as :meth:`abort_session` is
        (#1318).
        """
        vol = self.abortable_volume(
            label, never_burned=never_burned,
            allow_incomplete_location=allow_incomplete_location)
        summary = self._reclaim_summary([vol.volume_id])
        summary.labels = [label]
        lists_warning = self.burned_siblings_warning([vol.volume_id])
        if lists_warning and not warned:
            _logger.warning("%s%s", "[DRY RUN] " if dry_run else "",
                           lists_warning)
        if dry_run:
            _logger.info(
                "[DRY RUN] Would delete volume %s (%s); %d pack(s) would "
                "return to the unarchived pool. Nothing was deleted.",
                label, vol.status, summary.packs_reclaimed,
            )
            return summary
        from lcsas.consolidate.merger import (
            release_emptied_sessions,
            sessions_of,
        )

        sessions = sessions_of(self._conn, [vol.volume_id])
        VolumeLifecycle(self._conn).never_burned_deleted(
            vol.volume_id, never_burned=never_burned)
        released = release_emptied_sessions(self._conn, sessions)
        if released:
            _logger.info(
                "Returned %d consolidation source volume(s) to VERIFIED: %s",
                len(released), ", ".join(released),
            )

        _logger.info(
            "Aborted volume %s: reclaimed %d pack(s), %s bytes returned "
            "to the unarchived pool.",
            label, summary.packs_reclaimed, f"{summary.bytes_reclaimed:,}",
        )
        return summary

    def _clean_refusal_step(
        self, session_id: str, strandable: Sequence[tuple[int, str]] = (),
    ) -> str:
        """What ``clean_session`` refuses with, after the reason: burn the
        session again, import its receipts, or abort it.

        #1318: the discs may have been burned on another computer, their
        receipts not imported yet (a server with no drive can follow no
        other step), so the receipts are named, and the abort only for a
        session none of whose discs was burned.  When a volume of the
        session has a disc in service at the location the *strandable*
        ones were staged for (:func:`half_burned`), the abort is not
        offered: it would leave that disc listing backups the location
        cannot restore.

        When ``burn`` refuses that burn: staged before a password split
        (#1150), the split's fix, which says what to abort or stage; for
        any other refusal (O1 fork 1), that the re-burn is refused, the
        refusal's fix, and the abort, unless the fix already names it.

        The burn named has no ``--location``: ``burn`` then takes the
        location the volumes with no disc yet were staged for, which is
        where its plan is made (#1204: none known, a location not named
        yet).
        """
        from lcsas.burn.next_step import burn_command, plan_burn

        plan = plan_burn(self._conn, session_id)
        abort = (f"abort it ('lcsas session abort {session_id}') to return "
                 f"the packs to the unarchived pool.")
        receipts = ("if its discs were burned on another computer, import "
                    "their receipts ('lcsas catalog import-receipts "
                    "<receipt files>')")
        half = half_burned(self._conn, [vid for vid, _label in strandable])
        keep = ""
        if half:
            burned = ", ".join(sorted({b for c in half for b in c.burned}))
            places = ", ".join(sorted({c.location for c in half}))
            keep = (f" Do not abort it: {burned} of this session has a "
                    f"disc at {places}, and that disc lists backups whose "
                    f"packs are on the volumes not burned yet.")
        if plan.split_refused:
            return plan.next_step
        if plan.refused:
            fix = plan.next_step
            if f"lcsas session abort {session_id}" in fix:
                return f"Re-burning the session is refused. {fix}"
            if half:
                return (f"Re-burning the session is refused. {fix} Or, "
                        f"{receipts}.{keep}")
            return f"Re-burning the session is refused. {fix} Or {abort}"
        if half:
            return (f"Re-burn the session ('{burn_command(session_id)}'), "
                    f"or, {receipts}.{keep}")
        return (
            f"Re-burn the session ('{burn_command(session_id)}'); or, "
            f"{receipts}; or, only if none of its discs was burned, {abort}"
        )

    def _strandable_session_volumes(
        self, session_id: str, *, never_burned: bool = False,
    ) -> list[tuple[int, str]]:
        """Return (volume_id, label) for a burn session's never-burned
        volumes — cleaning them would strand their packs as falsely
        'archived', so clean refuses them and abort deletes them.

        That is a STAGING/BURNING volume (never burned, or burned but
        failed its post-burn verification, #483) with no ``volume_copies``
        row and no event that records a good disc
        (:meth:`~lcsas.db.lifecycle.VolumeLifecycle.burn_evidence`).
        A volume with any ``volume_copies`` row corresponds to a disc
        (however stale its status) and is never deleted by clean/abort
        (FMA-01); nor is a BURNED volume with no disc row, or a
        STAGING/BURNING one with burn evidence: those are
        :meth:`_unrecorded_burned_session_volumes`.  Nor, unless
        *never_burned*, is one a catalog rebuild left with no record of
        whether it was burned (:meth:`_burn_unknown_session_volumes`).
        """
        lifecycle = VolumeLifecycle(self._conn)
        return [
            (vid, label)
            for vid, label, _status in session_volumes_without_disc(
                self._conn, session_id)
            if lifecycle.may_delete(vid, never_burned=never_burned) is None
        ]

    def _burn_unknown_session_volumes(self, session_id: str) -> list[str]:
        """Labels of a burn session's volumes that a catalog rebuild left
        with no record of whether they were burned (#758): the ones
        :meth:`~lcsas.db.lifecycle.VolumeLifecycle.may_delete` refuses for
        that reason."""
        lifecycle = VolumeLifecycle(self._conn)
        return [
            label
            for vid, label, _status in session_volumes_without_disc(
                self._conn, session_id)
            if (refusal := lifecycle.may_delete(vid)) is not None
            and refusal.kind == "burn unknown"
        ]

    def _unrecorded_burned_session_volumes(
        self, session_id: str
    ) -> list[tuple[str, str]]:
        """Return (label, why) for a burn session's volumes that were burned
        but have no ``volume_copies`` row, which clean/abort never delete.

        A catalog rebuilt from discs records the newest burn session's
        volumes like this: BURNED, with no disc row (#678).  A BURNED
        volume with no disc row from before #483 (a failed post-burn
        verification) looks the same, so it is kept too.  A STAGING/BURNING
        volume counts when an event records a good disc of it.  Both are
        what :meth:`~lcsas.db.lifecycle.VolumeLifecycle.may_delete` refuses
        for their status or their burn evidence.
        """
        lifecycle = VolumeLifecycle(self._conn)
        found: list[tuple[str, str]] = []
        for vid, label, _status in session_volumes_without_disc(
                self._conn, session_id):
            refusal = lifecycle.may_delete(vid)
            if refusal is None:
                continue
            if refusal.kind == "status":
                found.append((label, f"{refusal.status}, but no disc of it "
                                     f"is recorded"))
            elif refusal.kind == "burned":
                found.append((label, f"{refusal.status}, but "
                                     f"{refusal.evidence}"))
        return found

    def _reclaim_summary(self, volume_ids: list[int]) -> AbortSummary:
        """The packs and bytes that go back to the unarchived pool when
        the volumes *volume_ids* are deleted together
        (:func:`~lcsas.db.pack_copies.packs_released`: not their extra
        copies, #1322)."""
        packs, size = packs_released(self._conn, volume_ids)
        return AbortSummary(
            volumes_deleted=len(volume_ids),
            packs_reclaimed=packs,
            bytes_reclaimed=size,
        )
