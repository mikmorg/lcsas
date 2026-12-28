"""The next step the owner's commands name, as a full command (#1009).

``status``, ``stage``, ``scan`` and ``burn`` end by saying what to run
next.  They share the facts here, so a command one of them prints is the
one ``burn`` itself would pick.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.config.restage import ANY_LOCATION as ANY_LOCATION
from lcsas.config.restage import (
    collections_at,
    restage_command,
    sets_by_volume,
    sets_in,
    sets_of,
    stage_command,
)
from lcsas.exceptions import BurnError

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from lcsas.db.password_state import SplitDate


@dataclass
class _Waiting:
    """A burn session with at least one volume waiting to be burned (or,
    from :func:`_kept_sessions`, keeping an ISO): what
    :attr:`BurnPlan.waiting`, :attr:`BurnPlan.kept` and
    :attr:`BurnPlan.location_unknown` are read from."""

    session_id: str
    #: The location its volumes were staged for; :data:`ANY_LOCATION`
    #: when that is not known (*location_unknown*).
    location: str
    labels: list[str] = field(default_factory=list)
    #: Staged by LCSAS v1.0.0-rc7 or older, which recorded the
    #: ``[defaults]`` location on every volume it staged, so the location
    #: its discs are for is not known (#1204).
    location_unknown: bool = False


def burn_command(
    session_id: str, location: str | None = None, *, reburn: bool = False,
    allow_other_location: bool = False, create_location: bool = False,
) -> str:
    """The full ``lcsas burn`` command for *session_id* at *location*.

    The one builder of a ``lcsas burn`` command a hint prints.  With no
    *location* it has no ``--location``: ``burn`` then takes the location
    the volumes with no disc yet were staged for.  The flags follow it in
    this order: ``--reburn``, ``--allow-other-location`` and
    ``--create-location``.
    """
    words = [f"lcsas burn --session {session_id}"]
    if location is not None:
        words.append(f"--location {location}")
    if reburn:
        words.append("--reburn")
    if allow_other_location:
        words.append("--allow-other-location")
    if create_location:
        words.append("--create-location")
    return " ".join(words)


def staged_for_unknown_head(
    conn: sqlite3.Connection, session_id: str, labels: list[str],
) -> str:
    """Why the location a burn session is for is not known (#1204): the
    first sentences of what ``burn``, ``stage`` and ``status`` say.  The
    location the volumes record is the ``[defaults]`` one at the time:
    right for a stage without ``--for-location``, so it is named."""
    from lcsas.db.first_disc import LAST_RELEASE_WITHOUT_STAGED_FOR

    marks = ",".join("?" * len(labels))
    recorded = sorted({str(r[0]) for r in conn.execute(
        f"SELECT v.location FROM volumes v WHERE v.label IN ({marks})",
        labels,
    ) if r[0]})
    plain = (f" If it was staged without --for-location, its discs are "
             f"for {' or '.join(recorded)}." if recorded else "")
    return (
        f"Burn session {session_id} ({', '.join(labels)}) was staged by "
        f"LCSAS {LAST_RELEASE_WITHOUT_STAGED_FOR} or older, which recorded "
        f"the [defaults] location on every volume it staged, even with "
        f"--for-location, so the location its discs are for is not "
        f"known.{plain}"
    )


def staged_for_unknown_burn_text(
    conn: sqlite3.Connection, session_id: str, labels: list[str],
    globals_: str = "",
) -> str:
    """What ``burn`` refuses with when it would take the location of a
    session staged by rc7 or older (#1204), and ``status`` warns of.
    *globals_* is the ``--config``/``--catalog`` the owner typed."""
    return (
        f"{staged_for_unknown_head(conn, session_id, labels)} Name the "
        f"location when you burn them: lcsas{globals_} burn --session "
        f"{session_id} --location <location>"
    )


#: The cases of a volume staged by rc7 or older that a stage refuses
#: over (#1204), in the order ``status`` tells them apart: a disc of it
#: may have been burned, its stage did not finish, its ISO is gone, or
#: it waits to be burned.
_BURNED, _UNFINISHED, _GONE, _WAITING = ("burned", "unfinished", "gone",
                                         "waiting")


def _staged_for_unknown_cases(
    conn: sqlite3.Connection, session_id: str, labels: list[str],
) -> dict[str, list[str]]:
    """The labels of a session staged by rc7 or older, by what ``status``
    says to do with each (#1204), so ``stage`` names the same step."""
    from lcsas.burn.orchestrator import unfinished_stage_refusal
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.sessions import (
        get_session,
        recorded_path,
        staged_iso_present,
        staging_incomplete,
    )

    lifecycle = VolumeLifecycle(conn)
    session = get_session(conn, session_id)
    folder = recorded_path(session.staging_dir)
    killed = (folder is not None
              and unfinished_stage_refusal(folder, session_id) is not None)
    cases: dict[str, list[str]] = {}
    for label in labels:
        row = conn.execute("SELECT volume_id FROM volumes WHERE label = ?",
                           (label,)).fetchone()
        if row is None:
            continue
        vid = int(row[0])
        if (lifecycle.burn_evidence(vid) is not None
                or lifecycle.burn_unknown(vid)):
            case = _BURNED
        elif killed or staging_incomplete(conn, vid):
            case = _UNFINISHED
        elif session.status == "CLEANED" or not staged_iso_present(conn, vid):
            case = _GONE
        else:
            case = _WAITING
        cases.setdefault(case, []).append(label)
    return cases


def _staged_for_unknown_step(
    conn: sqlite3.Connection, session_id: str, case: str,
    labels: list[str], every: bool, globals_: str,
) -> tuple[str, bool]:
    """The step ``stage`` (and ``burn``) names for *labels* of a session
    staged by rc7 or older, in *case* (#1204), and whether that step
    already says to stage again (a split's fix, #1150).

    When *every* label of the session is in *case*, the step speaks of
    the session ("it"); otherwise it starts "For LABELS:" and speaks of
    them: "it" for one volume, "they" for several."""
    g = globals_
    names = ", ".join(labels)
    one = every or len(labels) == 1
    it, its, they = ("it", "its", "it") if one else ("them", "their", "they")
    lead = "" if every else f"For {names}: "
    receipts = f"lcsas{g} catalog import-receipts <receipt files>"
    if case == _BURNED:
        label = labels[0] if len(labels) == 1 else "<label>"
        disc = "a disc of it" if one else "discs of them"
        return (
            f"{lead}{disc if lead else disc.capitalize()} may have "
            f"been burned, but none is recorded: for each disc you hold, "
            f"run lcsas{g} verify {label} --disc --location <where it is "
            f"kept>, or import its burn receipt ({receipts})."
        ), False
    if case == _UNFINISHED:
        return (
            f"{lead}{'its' if one else 'their'} stage did not finish, so do "
            f"not burn {it}: discard the session (lcsas{g} session abort "
            f"{session_id})."
            if lead else
            f"Its stage did not finish, so do not burn it: discard the "
            f"session (lcsas{g} session abort {session_id})."
        ), False
    if case == _GONE:
        head = (f"{lead}{its} ISO images are gone" if lead
                else "Its ISO images are gone")
        return (
            f"{head}, so {they} cannot be burned: if the discs were burned "
            f"on another computer, import their receipts ({receipts}); "
            f"otherwise lcsas{g} catalog reconcile --fix deletes "
            f"{'its volumes' if every else it} from the catalog and returns "
            f"the packs to the unarchived pool."
        ), False
    plan = plan_burn(conn, session_id, ANY_LOCATION)
    if plan.split_refused:
        # #1150: never a burn that 'burn' refuses after a password
        # split: the split's fix, which ends by staging again.
        return plan.next_step, True
    session = "it" if every else "the session"
    return (
        f"{lead}{'first' if lead else 'First'} burn {it}, naming the "
        f"location {its} discs are for (lcsas{g} burn --session "
        f"{session_id} --location <location>); or, if {its} discs were "
        f"burned on another computer, import their receipts ({receipts}); "
        f"or, only if no disc of {session} was burned, discard {session} "
        f"(lcsas{g} session abort {session_id})."
    ), False


#: The order ``status`` lists the cases in (#1204).
_CASE_ORDER = (_BURNED, _UNFINISHED, _WAITING, _GONE)


def on_their_way_steps(
    conn: sqlite3.Connection, sessions: dict[str, list[str]], location: str,
) -> str:
    """What to do with the never-burned volumes staged for *location*
    that hold the packs it lacks (#1318): for each burn session of
    *sessions* (session ID -> labels; "" for volumes with no session),
    the step ``status`` names for it.  A disc burned but not recorded:
    record it; a stage that did not finish: abort it; ISO images gone:
    the receipts, else ``catalog reconcile --fix``; waiting: the burn
    (or, when ``burn`` refuses it, that refusal's fix), the receipts,
    or the abort."""
    from lcsas.burn.clean import half_burned

    receipts = "lcsas catalog import-receipts <receipt files>"
    parts = []
    for session_id, labels in sorted(sessions.items()):
        names = ", ".join(labels)
        if not session_id:
            parts.append(
                f"{names}: in no burn session, so it cannot be burned; if "
                f"a disc of it was burned on another computer, import its "
                f"receipt ({receipts}); otherwise delete it (lcsas session "
                f"abort --volume <label>).")
            continue
        cases = _staged_for_unknown_cases(conn, session_id, labels)
        every = len(cases) == 1
        steps = []
        for case in _CASE_ORDER:
            if case not in cases:
                continue
            if case != _WAITING:
                steps.append(_staged_for_unknown_step(
                    conn, session_id, case, cases[case], every, "")[0])
                continue
            plan = plan_burn(conn, session_id, location)
            lead = "" if every else f"For {', '.join(cases[case])}: "
            if plan.refused:
                steps.append(lead + " ".join(
                    r.receipt_fix or r.fix for r in plan.refusals))
                continue
            again = failed_disc_labels(conn, cases[case])
            if again:
                # #1216: a stage leaves its packs out for this re-burn.
                steps.append(
                    f"The last disc of {', '.join(again)} failed its check, "
                    f"and the ISO is kept to burn it again.")
            burn = (f"{lead}{'burn' if lead else 'Burn'} it "
                    f"({plan.command}); or, if its discs were burned on "
                    f"another computer, import their receipts ({receipts})")
            marks = ",".join("?" * len(cases[case]))
            ids = [int(r[0]) for r in conn.execute(
                f"SELECT volume_id FROM volumes WHERE label IN ({marks})",
                cases[case])]
            if half_burned(conn, ids):
                # A disc of the session is in service at the location:
                # the abort is refused, so it is not offered.
                steps.append(f"{burn}.")
                continue
            unless = ("" if len(again) == len(cases[case]) else
                      ", only if no good disc of it was burned," if again
                      else ", only if no disc of it was burned,")
            steps.append(
                f"{burn}; or{unless} discard "
                f"it (lcsas session abort {session_id}) and stage again.")
        parts.append(f"Burn session {session_id} ({names}): "
                     + " ".join(steps))
    return " ".join(parts)


def staged_for_unknown_burn_refusal(
    conn: sqlite3.Connection, session_id: str, labels: list[str],
    globals_: str = "",
) -> str:
    """What ``burn`` without ``--location`` refuses with for volumes
    staged by rc7 or older (#1204): the step ``status`` and ``stage``
    name for them.  Waiting to be burned, it is to name the location;
    staged before a password split, the split's fix (#1150); a disc
    burned but not recorded, or a stage that did not finish, or ISO
    images gone, that step."""
    cases = _staged_for_unknown_cases(conn, session_id, labels)
    if set(cases) == {_WAITING} and not plan_burn(
            conn, session_id, ANY_LOCATION).split_refused:
        return staged_for_unknown_burn_text(conn, session_id, labels,
                                            globals_) + "."
    every = len(cases) == 1
    parts = [staged_for_unknown_head(conn, session_id, labels)]
    for case in _CASE_ORDER:
        if case in cases:
            parts.append(_staged_for_unknown_step(
                conn, session_id, case, cases[case], every, globals_)[0])
    return " ".join(parts)


def staged_for_unknown_stage_text(
    conn: sqlite3.Connection, sessions: dict[str, list[str]],
    location: str, globals_: str = "",
) -> str:
    """What ``stage --for-location`` (and ``--collection``) refuses with
    while a session staged by rc7 or older holds packs it would stage
    again (#1204).  *sessions* maps each such session to the labels of
    its volumes that hold them.  The step for each is the one ``status``
    names for it: record its discs, discard it, burn it, or delete the
    volumes whose ISOs are gone."""
    parts = []
    restages = False
    for session_id, labels in sorted(sessions.items()):
        parts.append(
            f"{staged_for_unknown_head(conn, session_id, labels)} Staging "
            f"for {location} now could put the same packs on a second set "
            f"of discs."
        )
        cases = _staged_for_unknown_cases(conn, session_id, labels)
        every = len(cases) == 1
        for case in _CASE_ORDER:
            if case in cases:
                text, restages = _staged_for_unknown_step(
                    conn, session_id, case, cases[case], every, globals_)
                parts.append(text)
    # A split's fix ends by staging again: not said twice.
    then = "" if restages else " Then stage again."
    return " ".join(parts) + then + " Nothing was staged."


def _waiting_sessions(
    conn: sqlite3.Connection, session_id: str | None = None,
) -> list[_Waiting]:
    """The burn sessions waiting to be burned, oldest first; with
    *session_id*, only that one.

    A session waits while one of its volumes was never burned (STAGING
    or BURNING), its stage finished (#665: the ISO's hash is recorded),
    and its ISO is still in the staging area.  A cleaned session does not
    wait, nor does one whose staging folder has no session.json (#862: a
    stage killed hard; ``burn`` refuses it).
    """
    from lcsas.burn.orchestrator import unfinished_stage_refusal
    from lcsas.db.first_disc import STAGED_FOR_UNKNOWN_SQL
    from lcsas.db.sessions import recorded_path
    from lcsas.db.volume_iso import volume_iso

    found: dict[str, _Waiting] = {}
    refused: set[str] = set()
    for row in conn.execute(
        f"""SELECT bs.session_id, bs.staging_dir, sv.iso_path, sv.volume_id,
                  v.label, v.location,
                  {STAGED_FOR_UNKNOWN_SQL} AS location_unknown
           FROM burn_sessions bs
           JOIN session_volumes sv ON sv.session_id = bs.session_id
           JOIN volumes v ON v.volume_id = sv.volume_id
           WHERE bs.status != 'CLEANED'
             AND v.status IN ('STAGING', 'BURNING'){_one_session(session_id)}
           ORDER BY julianday(bs.created_at), bs.rowid, v.label""",
        () if session_id is None else (session_id,),
    ):
        sid = str(row["session_id"])
        if sid in refused:
            continue
        if (not row["iso_path"]
                or volume_iso(conn, int(row["volume_id"])) is None):
            continue
        if not Path(row["iso_path"]).is_file():
            continue
        if sid not in found:
            folder = recorded_path(row["staging_dir"])
            if folder is not None and unfinished_stage_refusal(
                    folder, sid) is not None:
                refused.add(sid)
                continue
            found[sid] = _Waiting(sid, str(row["location"]))
        if row["location_unknown"]:
            # #1204: never the [defaults] location rc7 recorded.
            found[sid].location = ANY_LOCATION
            found[sid].location_unknown = True
        found[sid].labels.append(str(row["label"]))
    return list(found.values())


def _kept_sessions(
    conn: sqlite3.Connection, session_id: str | None = None,
) -> list[_Waiting]:
    """Burn sessions not cleaned whose ISOs are still in the staging area,
    though every volume of them was burned (BURN-06): their ISOs burn
    discs for another location.  Oldest first; *location* is the one
    they were staged for.  With *session_id*, only that one."""
    found: dict[str, _Waiting] = {}
    for row in conn.execute(
        f"""SELECT bs.session_id, sv.iso_path, v.label, v.location
           FROM burn_sessions bs
           JOIN session_volumes sv ON sv.session_id = bs.session_id
           JOIN volumes v ON v.volume_id = sv.volume_id
           WHERE bs.status != 'CLEANED' AND sv.iso_path != ''{_one_session(session_id)}
           ORDER BY julianday(bs.created_at), bs.rowid, v.label""",
        () if session_id is None else (session_id,),
    ):
        if not Path(row["iso_path"]).is_file():
            continue
        sid = str(row["session_id"])
        found.setdefault(sid, _Waiting(sid, str(row["location"])))
        found[sid].labels.append(str(row["label"]))
    return list(found.values())


def _one_session(session_id: str | None) -> str:
    """The SQL that keeps only *session_id*'s rows (none: every session)."""
    return "" if session_id is None else " AND bs.session_id = ?"


def stageable_pack_count(
    conn: sqlite3.Connection, *, failed_burns: bool = True,
) -> int:
    """How many packs the next plain ``lcsas stage`` would take.

    Packs in the mirror (not pruned) that are on no volume at all, or
    only on volumes out of service (deprecated, lost or destroyed), of a
    repository that is not retired: a stage never burns a retired
    repository again (#1020).  Also those on a never-burned volume whose
    disc failed its check and whose ISO is gone (#1216); without
    *failed_burns*, not those: ``status`` names their step on a line of
    their own.  The packs of another volume whose ISO is gone are not
    counted: both have a line for it.
    """
    from lcsas.db.pack_copies import (
        DURABLE_VOLUME_STATUSES,
        released_after_failure,
    )
    from lcsas.db.repos import REPO_STATUS_RETIRED, list_repos

    held = ", ".join(f"'{s}'" for s in (*DURABLE_VOLUME_STATUSES,
                                         "STAGING", "BURNING"))
    retired = [r.repo_id for r in list_repos(conn)
               if r.status == REPO_STATUS_RETIRED]
    released = (",".join(map(str, released_after_failure(conn)))
                if failed_burns else "")
    skip = (f" AND p.repo_id NOT IN ({','.join('?' * len(retired))})"
            if retired else "")
    return int(conn.execute(
        f"""SELECT COUNT(*) FROM packs p
            WHERE p.is_pruned = 0{skip} AND NOT EXISTS (
                SELECT 1 FROM volume_packs vp
                JOIN volumes v ON v.volume_id = vp.volume_id
                WHERE vp.pack_id = p.pack_id AND v.status IN ({held})
                  AND v.volume_id NOT IN ({released}))""",
        retired,
    ).fetchone()[0])


def _packs_on_no_disc(conn: sqlite3.Connection, labels: list[str]) -> int:
    """How many packs of the volumes *labels* are on no disc in service.

    A volume staged for one more location holds packs that discs at
    other locations already carry; only the rest are on no disc until
    it is burned.
    """
    from lcsas.db.queries import get_live_volumes_for_packs

    if not labels:
        return 0
    marks = ",".join("?" * len(labels))
    pack_ids = sorted({int(r[0]) for r in conn.execute(
        f"""SELECT vp.pack_id FROM volume_packs vp
            JOIN volumes v ON v.volume_id = vp.volume_id
            WHERE v.label IN ({marks})""",
        labels,
    )})
    live = get_live_volumes_for_packs(conn, pack_ids)
    return sum(1 for p in pack_ids if not live.get(p))


def _packs_lacking_where_staged(
    conn: sqlite3.Connection, labels: list[str],
) -> int:
    """How many packs of the never-burned volumes *labels* no disc in
    service at the location each was staged for holds (#1009).  A
    volume staged by LCSAS v1.0.0-rc7 or older is staged for no known
    location (#1204): every pack of it counts."""
    from lcsas.db.first_disc import staged_for_unknown_ids
    from lcsas.db.queries import volume_packs_missing_at

    unknown = staged_for_unknown_ids(conn)
    by_location: dict[str, list[int]] = {}
    lacking = 0
    for label in labels:
        row = conn.execute(
            "SELECT volume_id, location FROM volumes WHERE label = ?",
            (label,),
        ).fetchone()
        if row is None:
            continue
        if int(row[0]) in unknown:
            lacking += int(conn.execute(
                "SELECT COUNT(*) FROM volume_packs WHERE volume_id = ?",
                (int(row[0]),)).fetchone()[0])
            continue
        by_location.setdefault(str(row[1]), []).append(int(row[0]))
    return lacking + sum(volume_packs_missing_at(conn, vids, loc)
                         for loc, vids in by_location.items())


def off_disc_clause(conn: sqlite3.Connection, labels: list[str]) -> str:
    """The sentence a status warning ends with: whether the packs of the
    never-burned volumes *labels* are on no disc, on discs only at other
    locations, or already on discs at the location they were staged for
    (a consolidation's new volumes)."""
    missing = _packs_on_no_disc(conn, labels)
    if missing:
        return f"Until then {missing} of their pack(s) are NOT on any disc."
    if not _packs_lacking_where_staged(conn, labels):
        return ("Their packs are already on discs in service at the "
                "location they were staged for (as when consolidating).")
    return ("Their packs are already on discs at other locations; until "
            "then the location they were staged for lacks them.")


@dataclass(frozen=True)
class StagedBeforeSplit:
    """A burn session staged before a repository's password was split
    (#1009): what a split refusal (:attr:`Refusal.split`) says of it,
    and ``status --json``'s ``staged_before_split`` lists.

    Its discs' texts were written at stage time, and every disc names
    every repository's split, so they do not show this one (no share
    cards, or those of an earlier split).
    """

    session_id: str
    #: The volumes the refusal names, by label.
    labels: tuple[str, ...]
    #: The repositories split since the stage, by name.
    repositories: tuple[str, ...]
    #: When the newest of those splits was made (printed with
    #: :attr:`~lcsas.db.password_state.SplitDate.day_text`).
    split_on: SplitDate

    @property
    def head(self) -> str:
        """The sentence each split text begins with: what was split, and
        why the discs must not be burned from this session."""
        names = " and ".join(f"'{n}'" for n in self.repositories)
        return (
            f"Burn session {self.session_id} ({', '.join(self.labels)}) was "
            f"staged before the password of {names} was split "
            f"({self.split_on.day_text}): "
            f"its discs do not show that split, so an heir reading them "
            f"would not know which share cards rebuild the password."
        )


@dataclass
class _SplitAfterStage:
    """A waiting burn session staged before a password was split (#1009).

    Its discs' texts were written at stage time, and every disc names
    every repository's split, so they do not show this one (no share
    cards, or those of an earlier split).
    """

    session: _Waiting
    #: The repositories split since, by name.
    names: list[str]
    #: When the newest of those splits was made (printed with
    #: :attr:`~lcsas.db.password_state.SplitDate.day_text`).
    split_on: SplitDate
    #: #1144: the volumes were burned before, and the burn would burn
    #: their kept ISOs again (``--reburn``, or a disc for another
    #: location).  ``session.location`` is then that burn's location.
    burned: bool = False
    #: Of those, the ones with a disc in service at that location (the
    #: disc a ``--reburn`` replaces).
    replacing: list[str] = field(default_factory=list)
    #: #1147: the session also has volumes that were never burned.
    #: ``stage --clean`` refuses it until ``session abort`` deletes them.
    unburned_too: bool = False
    #: #1152: None unless said by ``catalog import-receipts``.  Then a
    #: volume with no disc recorded may have been burned with
    #: ``burn-iso``, its receipt not imported yet, and ``session abort``
    #: would delete it: its receipt comes first.  The list names those
    #: volumes whose receipt this import run refused (their messages say
    #: what to do).
    refused: list[str] | None = None
    #: #1159: at :data:`ANY_LOCATION`, ``(label, location, disc
    #: number)`` of each disc of those volumes in service that was burned
    #: after a split since the stage (as :func:`_imported_split_after_stage`
    #: counts one): its texts do not show that split either, and while it
    #: is in service 'stage --for-location' stages nothing for its
    #: location.  The disc number is None unless the volume has another
    #: disc in service there (``disc deprecate`` then needs it).
    stale: list[tuple[str, str, int | None]] = field(default_factory=list)
    #: #1318: :func:`abort_flag` of the session: what the ``session
    #: abort`` of the fix needs after the session ID to be accepted.
    abort_flag: str = ""
    #: #1302: the backup sets of each volume named, for the stage command
    #: (:func:`~lcsas.config.restage.sets_by_volume`).
    sets: dict[str, frozenset[str]] = field(default_factory=dict)

    @property
    def facts(self) -> StagedBeforeSplit:
        """The session, the volumes named, and the split."""
        return StagedBeforeSplit(self.session.session_id,
                                 tuple(self.session.labels),
                                 tuple(self.names), self.split_on)

    @property
    def text(self) -> str:
        """What ``status``, ``burn --dry-run`` and ``catalog
        import-receipts`` warn of, and ``burn`` refuses."""
        return _split_after_stage_text(self)


def _splits_since(
    conn: sqlite3.Connection, session_id: str,
    *, burned_at: str | None = None,
) -> tuple[list[str], SplitDate] | None:
    """The repositories (by name) whose password was split after
    *session_id* was created, and when the newest of those splits was
    made; None when there is none, or the catalog cannot record splits.

    The recorded splits against ``burn_sessions.created_at``
    (:meth:`lcsas.db.password_state.PasswordStates.split_since`), to the
    precision each was recorded with (#1159): a split recorded from a
    card's day (``password split --record-existing``) counts for a
    session staged on that day, in the owner's time zone, unless the
    session was staged after the record was written; one from a card
    that prints no date counts for every session staged before the
    record.

    #1152: with *burned_at* (a UTC ISO-8601 time), only the splits made
    before it: a disc burned before a split is like any disc burned
    before it, and ``burn`` would not have refused that burn.
    """
    from lcsas.db.password_state import password_states

    session = conn.execute(
        "SELECT created_at FROM burn_sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if session is None:
        return None
    since = password_states(conn).split_since(session[0], burned_at=burned_at)
    if since is None:
        return None
    return since.names, since.newest


def _split_after_stage(
    conn: sqlite3.Connection, sessions: list[_Waiting],
) -> list[_SplitAfterStage]:
    """The *sessions* staged before a repository's password was split.

    A split recorded after the session was created (:func:`_splits_since`).
    A split undone (``password unsplit``) leaves no record, so it is not
    seen here.  A catalog with no ``key_escrow`` table has no split.
    """
    if not sessions:
        return []
    found: list[_SplitAfterStage] = []
    for session in sessions:
        since = _splits_since(conn, session.session_id)
        if since is not None:
            found.append(_SplitAfterStage(
                session, *since,
                abort_flag=abort_flag(conn, session.session_id),
                sets=sets_by_volume(conn, session.labels)))
    return found


def _burned_split_after_stage(
    conn: sqlite3.Connection, session_id: str, location: str,
    *, reburn: bool,
) -> _SplitAfterStage | None:
    """The burned volumes of *session_id* that a burn at *location* would
    burn again from their kept ISOs, when the session was staged before a
    password split (#1144); else None.

    A volume burned before (BURNED or VERIFIED) whose ISO is still in the
    staging area is burned again when it has no verified disc at
    *location* (a disc for one more location), or with *reburn* (a disc
    that replaces the one there).  Its ISO was mastered at stage time, so
    the new disc would not show the split either.  The session's volumes
    never burned are :func:`_split_after_stage`'s.

    #1147: *location* :data:`ANY_LOCATION` is a burn for a location not
    named yet; no disc is recorded there, so every such volume counts.
    #1159: there, its discs in service burned after a split since the
    stage are *stale* (:func:`_stale_discs`).
    """
    from lcsas.db.pack_copies import STAYING_SQL
    from lcsas.db.volume_copies import discs_of_volume_at, has_verified_disc_at

    since = _splits_since(conn, session_id)
    if since is None:  # also a catalog that cannot record splits
        return None
    labels: list[str] = []
    replacing: list[str] = []
    stale: list[tuple[str, str, int | None]] = []
    for row in conn.execute(
        f"""SELECT v.volume_id, v.label, sv.iso_path
           FROM session_volumes sv
           JOIN volumes v ON v.volume_id = sv.volume_id
           WHERE sv.session_id = ? AND v.status IN {STAYING_SQL}
           ORDER BY v.label""",
        (session_id,),
    ):
        if not row["iso_path"] or not Path(row["iso_path"]).is_file():
            continue
        vid = int(row["volume_id"])
        if not reburn and has_verified_disc_at(conn, vid, location):
            continue  # the burn skips it (#814)
        labels.append(str(row["label"]))
        # A disc in service there holds its packs at that location, so
        # 'stage --for-location' stages them only once it is deprecated.
        if discs_of_volume_at(conn, vid, location, ("ACTIVE",)):
            replacing.append(str(row["label"]))
        if location == ANY_LOCATION:
            stale += [(str(row["label"]), where, number) for where, number
                      in _stale_discs(conn, session_id, vid)]
    if not labels:
        return None
    return _SplitAfterStage(_Waiting(session_id, location, labels),
                           *since, burned=True, replacing=replacing,
                           unburned_too=_has_unburned(conn, session_id),
                           stale=stale,
                           abort_flag=abort_flag(conn, session_id),
                           sets=sets_by_volume(conn, labels))


def _stale_discs(
    conn: sqlite3.Connection, session_id: str, volume_id: int,
) -> list[tuple[str, int | None]]:
    """``(location, disc number)`` of *volume_id*'s discs in service that
    were burned after a password split since *session_id* was staged
    (#1159), by the rule :func:`_imported_split_after_stage` warns by
    (#1152): a burn date that cannot be read counts as after every
    split.  A disc burned before the split shows it, and needs nothing.
    The disc number is None when it is the volume's one disc in service
    at its location, as ``disc deprecate`` then needs none."""
    from lcsas.db.volume_copies import get_copies_for_volume
    from lcsas.utils.timestamps import to_utc_iso

    discs = get_copies_for_volume(conn, volume_id)
    found = []
    for disc in discs:
        if _splits_since(conn, session_id,
                         burned_at=to_utc_iso(disc.burn_date)) is None:
            continue
        shared = sum(1 for d in discs if d.location == disc.location) > 1
        found.append((disc.location, disc.id if shared else None))
    return sorted(found, key=lambda f: (f[0], f[1] or 0))


def abort_flag(conn: sqlite3.Connection, session_id: str) -> str:
    """What a hint adds to ``lcsas session abort`` *session_id* so that
    the abort is not refused (#1318): " --allow-incomplete-location"
    when a never-burned volume of the session was staged for a location
    where a volume of the same session has a disc in service
    (:func:`~lcsas.burn.clean.half_burned`), else "".

    A hint gives the abort as the fix only where the session cannot be
    burned any more (staged before a password split): the volumes are
    then deleted on purpose, and the stage the hint names next completes
    the location.
    """
    from lcsas.burn.clean import ALLOW_INCOMPLETE_LOCATION, half_burned

    ids = [int(row[0]) for row in conn.execute(
        """SELECT v.volume_id FROM session_volumes sv
           JOIN volumes v ON v.volume_id = sv.volume_id
           WHERE sv.session_id = ? AND v.status IN ('STAGING', 'BURNING')
             AND NOT EXISTS (SELECT 1 FROM volume_copies vc
                             WHERE vc.volume_id = v.volume_id)""",
        (session_id,),
    )]
    return f" {ALLOW_INCOMPLETE_LOCATION}" if half_burned(conn, ids) else ""


#: #1318: what a split's fix says after an abort that needs
#: :func:`abort_flag`.
ABORT_FLAG_WHY = (
    " (--allow-incomplete-location is needed: a disc of this session is in "
    "service where its never-burned volumes were to go, and until the new "
    "volumes are burned the discs there do not restore the newest "
    "backups. Stage and burn at once.)")


def _has_unburned(conn: sqlite3.Connection, session_id: str) -> bool:
    """Whether *session_id* still has a volume that was never burned."""
    return bool(_unburned_labels(conn, session_id))


def _unburned_labels(conn: sqlite3.Connection, session_id: str) -> list[str]:
    """The labels of *session_id*'s volumes that were never burned."""
    return [str(row[0]) for row in conn.execute(
        """SELECT v.label FROM session_volumes sv
           JOIN volumes v ON v.volume_id = sv.volume_id
           WHERE sv.session_id = ? AND v.status IN ('STAGING', 'BURNING')
           ORDER BY v.label""",
        (session_id,),
    )]


def _imported_split_after_stage(
    conn: sqlite3.Connection, session_id: str, location: str,
    discs: list[tuple[str, str]], refused: set[str],
) -> _SplitAfterStage | None:
    """The discs ``catalog import-receipts`` just recorded at *location*
    from *session_id*'s ISOs that ``burn`` would have refused (#1152).

    *discs* are ``(label, burn date)`` pairs from the receipts.  A disc
    counts when a password was split after the session was staged and
    before the disc was burned (``burn-iso`` opens no catalog, so it
    could not refuse).  A burn date that cannot be read counts as after
    every split.  The fix is that of a burned volume: deprecate the disc
    (each one is in service there now), then stage the packs again.
    When the session still has a volume with no disc recorded, its
    receipt comes before ``session abort``; *refused* are the labels
    whose receipts this run refused.

    ``password split --record-existing`` knows a split only to the day
    its cards print, in the owner's time zone (#1159): a disc burned on
    that day counts, even one burned before the split.  A card that
    prints no date counts for every disc burned after the stage, when
    the session was staged before the record.  That is kept on purpose:
    a false warning costs a disc, a missed one leaves a disc whose texts
    give the wrong split.
    """
    from lcsas.utils.timestamps import to_utc_iso

    found: set[str] = set()
    names: set[str] = set()
    split_on: SplitDate | None = None
    for label, burn_date in discs:
        since = _splits_since(conn, session_id,
                              burned_at=to_utc_iso(burn_date))
        if since is None:
            continue
        found.add(label)  # a volume burned twice there is named once
        names.update(since[0])
        split_on = since[1] if split_on is None else max(split_on, since[1])
    if not found or split_on is None:
        return None
    labels = sorted(found)
    unburned = _unburned_labels(conn, session_id)
    # Each disc was just recorded in service at *location*: every label
    # is replaced there.
    return _SplitAfterStage(_Waiting(session_id, location, labels),
                           sorted(names), split_on, burned=True,
                           replacing=labels, unburned_too=bool(unburned),
                           refused=sorted(refused.intersection(unburned)),
                           abort_flag=abort_flag(conn, session_id),
                           sets=sets_by_volume(conn, labels))


def imported_split_warning(
    conn: sqlite3.Connection, session_id: str, location: str,
    discs: list[tuple[str, str]], refused: set[str],
) -> str | None:
    """What ``catalog import-receipts`` warns of, once per burn session
    and location, after it recorded *discs* at *location* from
    *session_id*'s ISOs (#1152); None when ``burn`` would not have
    refused any of those burns.

    *discs* are ``(label, burn date)`` pairs from the receipts.  A disc
    counts when a password was split after the session was staged and
    before the disc was burned (``burn-iso`` opens no catalog, so it
    could not refuse); a burn date that cannot be read counts as after
    every split, and a split known only to the day as made on that day
    (#1159).  The fix is that of a burned volume: deprecate each disc
    (it is in service there now), then stage the packs again.  When the
    session still has a volume with no disc recorded, its receipt comes
    before ``session abort``; *refused* are the labels whose receipts
    this run refused, whose own messages say what to do first.
    """
    found = _imported_split_after_stage(conn, session_id, location, discs,
                                       refused)
    return None if found is None else found.text


def _split_refusals(
    conn: sqlite3.Connection, session_id: str, location: str,
    *, reburn: bool, waiting: list[_Waiting],
) -> list[_SplitAfterStage]:
    """What ``lcsas burn --session`` *session_id* ``--location``
    *location* refuses as staged before a password split (#1009).

    Its volumes that never burned, as ``status`` sees them (``session
    abort`` removes those), and #1144 its burned volumes that a burn at
    *location* would burn again from their kept ISOs.  #1147: a hint
    that would name that burn gives these texts instead
    (:func:`plan_burn`).  *waiting* is the session as
    :func:`_waiting_sessions` finds it: empty when it does not wait.
    """
    found = _split_after_stage(conn, waiting)
    burned = _burned_split_after_stage(conn, session_id, location,
                                      reburn=reburn)
    return found + ([burned] if burned is not None else [])


def _split_after_stage_text(found: _SplitAfterStage) -> str:
    """What ``status``, ``burn --dry-run`` and ``catalog import-receipts``
    warn of, and ``burn`` refuses (:attr:`_SplitAfterStage.text`)."""
    s = found.session
    head = found.facts.head
    again = restage_command(s.location, sets_in(found.sets, s.labels))
    if not found.burned:
        return (
            f"{head} Discard it and stage again: 'lcsas session "
            f"abort {s.session_id}{found.abort_flag}', then "
            f"'{again}'."
            + (ABORT_FLAG_WHY if found.abort_flag else "")
        )
    # #1144: a burned volume is never discarded; its packs are staged
    # again on new volumes, whose discs show the split.
    one = len(s.labels) == 1
    first = ""
    if found.replacing:
        steps = ", ".join(f"'lcsas disc deprecate {label} {s.location}'"
                          for label in found.replacing)
        first = (f"record {'its disc' if one else 'their discs'} at "
                 f"{s.location} as deprecated ({steps}), then ")
    restage = (f"stage the packs again with '{again}' "
               f"and burn the new volumes.")
    if found.stale:
        # #1159: a disc burned after the split (a receipt imported, #1152)
        # is deprecated where it is, and that location staged again.
        first, restage = _stale_steps(found.stale, one, found.sets)
    burned = (
        f"{head} {'That volume was' if one else 'Those volumes were'} "
        f"burned before, so do not burn {'it' if one else 'them'} again "
        f"from this session"
    )
    if found.unburned_too:
        # #1147: 'stage --clean' refuses a session while a volume of it
        # was never burned (clean_session); 'session abort' deletes those
        # volumes and removes all the session's ISOs.
        lead, then = "First run", "Then"
        if found.refused is not None:
            # #1152: a volume with no disc recorded may be on a disc whose
            # receipt is not imported yet; 'session abort' would delete it.
            refused = ""
            if found.refused:
                refused = (f" This run refused the receipt of "
                           f"{', '.join(found.refused)}: do what its "
                           f"message says before you abort the session.")
            lead = (f"Some volumes of this session have no disc recorded "
                    f"yet. If one of them was burned with 'lcsas "
                    f"burn-iso', import its receipt first: 'lcsas session "
                    f"abort' deletes a volume that has no disc recorded."
                    f"{refused} Then run")
            then = "After that,"
        return (
            f"{burned}. {lead} 'lcsas session abort {s.session_id}"
            f"{found.abort_flag}'. "
            f"It deletes the session's volumes that were never burned and "
            f"removes all its ISOs ('lcsas stage --clean' refuses the "
            f"session while those volumes remain)."
            + (ABORT_FLAG_WHY if found.abort_flag else "")
            + f" {then} {first}{restage}"
        )
    return (
        f"{burned}: {first}{restage} 'lcsas stage --clean --session "
        f"{s.session_id}' removes this session's ISOs."
    )


def _receipts_first_text(found: _SplitAfterStage) -> str | None:
    """*found*'s text as ``catalog import-receipts`` gives it when other
    volumes of the session have no disc recorded (#1265): before its
    ``session abort``, import the receipt of any of them burned with
    ``burn-iso``.  A burned volume's text takes #1152's lead; a
    never-burned one's says it before "discard".  None when the text
    names no abort."""
    s = found.session
    if found.burned:
        if not found.unburned_too:
            return None
        return _split_after_stage_text(
            replace(found, refused=found.refused or []))
    return (
        f"{found.facts.head} If a volume of this session that has no disc "
        f"recorded was burned with 'lcsas burn-iso', import its receipt "
        f"first: 'lcsas session abort' deletes such a volume. Then discard "
        f"the session and stage again: 'lcsas session abort "
        f"{s.session_id}{found.abort_flag}', then "
        f"'{restage_command(s.location, sets_in(found.sets, s.labels))}'."
        + (ABORT_FLAG_WHY if found.abort_flag else "")
    )


def _stale_steps(
    stale: list[tuple[str, str, int | None]], one: bool,
    sets: dict[str, frozenset[str]] | None = None,
) -> tuple[str, str]:
    """The deprecate step and the stage step of a kept session's fix
    (#1159) for its discs in service burned after the split, *stale*
    ``(label, location)``: each disc deprecated where it is, then each
    of those locations staged again.  *one*: the session's text speaks
    of one volume.  *sets*: the backup sets of each volume."""
    steps = ", ".join(
        f"'lcsas disc deprecate {label} {where}"
        f"{'' if number is None else f' --disc-number {number}'}'"
        for label, where, number in stale)
    labels = sorted({label for label, _, _ in stale})
    places = sorted({where for _, where, _ in stale})
    many = "s" if len(stale) > 1 else ""
    if one:
        disc = f"its disc{many}"
    elif len(labels) == 1:
        disc = f"the disc{many} of {labels[0]}"
    else:
        disc = "their discs"
    commands = [
        restage_command(place, sets_in(
            sets or {}, [label for label, where, _ in stale
                         if where == place]))
        for place in places]
    if len(places) == 1:
        return (f"record {disc} at {places[0]} as deprecated ({steps}), "
                f"then ",
                f"stage the packs again with '{commands[0]}' "
                f"and burn the new volumes.")
    quoted = ", ".join(f"'{c}'" for c in commands[:-1])
    if any("--collection" in command for command in commands):
        # #1299: a collection's stage has no --for-location to fill in.
        return (f"record {disc} as deprecated ({steps}), then ",
                f"stage the packs again with {quoted} and "
                f"'{commands[-1]}', and burn the new volumes.")
    return (f"record {disc} as deprecated ({steps}), then ",
            f"stage the packs again with 'lcsas stage --for-location "
            f"<location>', once for each of {', '.join(places[:-1])} and "
            f"{places[-1]}, and burn "
            f"the new volumes.")


class Why(Enum):
    """Why the burn plan burns, skips or stops at one volume of a burn
    session: the first that applies, in this order.

    A volume skipped (:data:`DONE`, #814) is skipped whether or not its
    ISO is still here, as ``burn`` always did: a burn for a location
    that has its discs burns nothing, even once ``stage --clean`` has
    removed the ISOs.
    """

    #: Never burned, and its ISO has no recorded hash (#665).
    STAGE_INCOMPLETE = "stage_incomplete"
    #: A verified disc of it is in service at the location, and no
    #: ``--reburn`` (#814): skipped.
    DONE = "done"
    #: Its ISO is not in the staging area (#968), or no ISO path is
    #: recorded (a catalog rebuilt from discs, #958).
    ISO_GONE = "iso_gone"
    #: Never burned, and a disc of it failed verification (BURN-05).
    RETRY = "retry"
    #: Never burned, its stage finished, its ISO here.
    FIRST_DISC = "first_disc"
    #: A verified disc of it at the location, and ``--reburn``: a new
    #: disc replaces it.
    REPLACE = "replace"
    #: Burned, with no verified disc at the location: one more disc.
    ANOTHER_DISC = "another_disc"


class Action(Enum):
    """What ``burn`` does with a volume (:attr:`VolumeStep.action`)."""

    BURN = "burn"
    SKIP = "skip"
    #: The burn cannot take it, and refuses the session before the first
    #: disc: a stage that did not finish, or an ISO that is gone.
    STOP = "stop"


@dataclass(frozen=True)
class VolumeStep:
    """One volume of a burn plan: what ``burn`` does with it, and why."""

    volume_id: int
    label: str
    media_type: str
    why: Why
    #: The location the plan burns for (the notes name it).
    location: str
    #: Its ISO file is in the staging area.
    iso_here: bool
    #: BURNING with no disc recorded, left by a burn killed outright:
    #: ``burn`` puts it back to the status it had before that burn
    #: (#668), once nothing refuses the burn.  It goes back to STAGING
    #: or BURNED, and both may be burned, so it is not asked
    #: :meth:`~lcsas.db.lifecycle.VolumeLifecycle.may_burn`.
    resets: bool = False
    #: Never burned (STAGING or BURNING): no disc of it is recorded, and
    #: ``session abort`` deletes it.
    never_burned: bool = False
    #: Its backup sets, for the stage command (None: not known).
    sets: frozenset[str] | None = None

    @property
    def action(self) -> Action:
        """Burn it, skip it, or stop there."""
        if self.why is Why.DONE:
            return Action.SKIP
        if self.why in (Why.ISO_GONE, Why.STAGE_INCOMPLETE):
            return Action.STOP
        return Action.BURN

    @property
    def note(self) -> str:
        """What ``burn --dry-run`` says after the volume's status: why it
        is skipped (#814), or that its ISO is gone (#968); else ''."""
        if self.why is Why.DONE:
            return f"  (verified disc at {self.location}: skipped)"
        if self.why is Why.ISO_GONE:
            # A never-burned volume holds its packs until it is deleted,
            # so a stage would not take them: the refusal gives its step.
            again = ("" if self.never_burned else
                     f". Stage it again with "
                     f"'{restage_command(self.location, self.sets)}'")
            return f"  (its ISO is gone: a burn refuses this session{again})"
        return ""


class RefusalKind(Enum):
    """Why ``burn`` refuses a burn session.

    #1155: it was staged before a password split, and a volume of it
    never burned waits to be burned (:data:`SPLIT_NEVER_BURNED`), or a
    burned volume of it would be burned again from its kept ISO
    (:data:`SPLIT_BURNED`, #1144).  Else at most one of the others, in
    this order: its stage did not finish (:data:`STAGE_INCOMPLETE`, #665;
    :data:`STAGE_UNFINISHED`, #862), a volume is BURNING with a disc
    recorded (#668), a volume it would burn may not be burned
    (:data:`MAY_NOT_BURN`, #905), or the ISO of one is not on this
    computer (:data:`ISO_NOT_HERE`: no path recorded, #958, or the file
    is gone, #1221).
    """

    SPLIT_NEVER_BURNED = "split_never_burned"
    SPLIT_BURNED = "split_burned"
    STAGE_INCOMPLETE = "stage_incomplete"
    STAGE_UNFINISHED = "stage_unfinished"
    BURNING_WITH_DISC = "burning_with_disc"
    MAY_NOT_BURN = "may_not_burn"
    ISO_NOT_HERE = "iso_not_here"


#: The sentence every refusal of ``burn`` says; a fix leaves it out.
_NOTHING_BURNED = " Nothing was burned."


@dataclass(frozen=True)
class Refusal:
    """One reason ``burn`` refuses a burn plan, and what to do instead."""

    kind: RefusalKind
    #: What ``burn`` says, exactly: for a split, its text and "Nothing
    #: was burned."
    message: str
    #: What ``burn`` prints after it ("Hint: ..."); None for a split.
    hint: str | None
    #: What any other message prints in place of a burn command: for a
    #: split, its text; else the message without "Nothing was burned.",
    #: then the hint.
    fix: str
    #: For a split: the session, the volumes named, the repositories
    #: split since and when (``status --json``'s ``staged_before_split``).
    split: StagedBeforeSplit | None = None
    #: For a split whose fix says ``session abort``: the fix as ``catalog
    #: import-receipts`` gives it while other volumes of the session may
    #: have receipts still to import (#1265,
    #: :meth:`BurnPlan.receipt_step`); None: as :attr:`fix`.
    receipt_fix: str | None = None

    def error(self) -> BurnError:
        """The error ``burn`` stops with."""
        return BurnError(self.message, self.hint or "")


def _refusal(kind: RefusalKind, message: str,
             hint: str | None = None) -> Refusal:
    """A refusal that is not a split's: its fix is what it says, without
    "Nothing was burned.", then its hint (owner decision 2026-12-12: no
    hint names a burn that ``burn`` refuses)."""
    fix = message.replace(_NOTHING_BURNED, "")
    if hint:
        fix = f"{fix} {hint}"
    return Refusal(kind, message, hint, fix)


@dataclass(frozen=True)
class BurnPlan:
    """What ``lcsas burn --session`` *session_id* ``--location``
    *location* would do: for each volume, burn, skip or stop; whether it
    refuses, and the one next step the owner types (#1155).

    ``burn`` itself (:meth:`~lcsas.burn.orchestrator.BurnOrchestrator.burn_session`)
    and ``burn --dry-run`` carry it out.  A hint prints :attr:`next_step`,
    or, when it puts the command in a sentence of its own,
    :attr:`command` when the plan is not :attr:`refused`: never a burn
    that ``burn`` refuses.
    """

    session_id: str
    #: The location the burn records the discs at; :data:`ANY_LOCATION`
    #: for a location not named yet.
    location: str
    reburn: bool
    #: What ``burn`` refuses with, in its order; empty when it burns.
    refusals: tuple[Refusal, ...] = ()
    #: The session's volumes, in session order.
    volumes: tuple[VolumeStep, ...] = ()
    #: The labels of its volumes waiting to be burned, in label order:
    #: never burned (STAGING or BURNING), their stage finished (#665: the
    #: ISO's hash is recorded), their ISO in the staging area.  Empty
    #: when the session does not wait: cleaned, or its staging folder
    #: has no session.json (#862: a stage killed hard; ``burn`` refuses
    #: it).
    waiting: tuple[str, ...] = ()
    #: The labels of its volumes whose ISO is kept in the staging area,
    #: burned or not, in label order (BURN-06: a burned volume's ISO
    #: burns a disc for another location).  Empty for a cleaned session.
    kept: tuple[str, ...] = ()
    #: #1204: a volume waiting was staged by LCSAS v1.0.0-rc7 or older,
    #: which recorded the ``[defaults]`` location on every volume it
    #: staged, so the location its discs are for is not known.
    location_unknown: bool = False

    @property
    def refused(self) -> bool:
        """Whether ``burn`` refuses this burn."""
        return bool(self.refusals)

    @property
    def split_refused(self) -> bool:
        """Whether ``burn`` refuses this burn as staged before a password
        split (#1009, #1144).  Its :attr:`refusals` are then all split
        refusals, and :attr:`next_step` is their fix.

        The hints the owner's decision of 2026-12-12 (O1 fork 1) did not
        cover ask this, not :attr:`refused`: they name the burn command
        unless a split refuses it, as before the burn plan knew the
        other refusals.  ``lcsas status``'s "Burn them with:" list asks
        :attr:`refused` (owner, 2026-12-18): it names no burn that
        ``burn`` refuses, and gives the refusal's fix instead."""
        return any(r.split is not None for r in self.refusals)

    @property
    def to_burn(self) -> tuple[VolumeStep, ...]:
        """The volumes ``burn``'s loop walks, in order: every one it does
        not skip."""
        return tuple(v for v in self.volumes if v.action is not Action.SKIP)

    def blanks(self) -> dict[str, int]:
        """How many blank discs of each media type the burn needs: none
        when ``burn`` refuses it, whatever the refusal (O1 S5; before,
        a refused session still counted the volumes it would burn,
        unless they were never staged in full, #665)."""
        need: dict[str, int] = {}
        if self.refused:
            return need
        for v in self.volumes:
            if v.action is Action.BURN:
                need[v.media_type] = need.get(v.media_type, 0) + 1
        return need

    def receipt_step(self, volume_id: int) -> str:
        """:attr:`next_step` as ``catalog import-receipts`` gives it after
        a receipt of *volume_id* it refused or recorded no disc from.

        #1265: when a split refuses the burn and another volume of the
        session has no disc recorded, that volume may have been burned
        with ``burn-iso``, its receipt not imported yet, and the split's
        ``session abort`` would delete it: the fix first says to import
        its receipt (#1152's lead).  Said once, in the first refusal."""
        others = [v for v in self.volumes
                  if v.never_burned and v.volume_id != volume_id]
        if not (self.split_refused and others):
            return self.next_step
        first, *rest = self.refusals
        return " ".join([first.receipt_fix or first.fix,
                         *(r.fix for r in rest)])

    @property
    def command(self) -> str:
        """The ``lcsas burn`` command for this burn."""
        return burn_command(self.session_id, self.location,
                            reburn=self.reburn)

    @property
    def next_step(self) -> str:
        """The burn command; when ``burn`` refuses it, the fix of each
        refusal instead."""
        if self.refused:
            return " ".join(r.fix for r in self.refusals)
        return self.command


def _staged_for_location(conn: sqlite3.Connection, session_id: str) -> str:
    """The location ``lcsas burn --session`` *session_id* with no
    ``--location`` records the first discs at: the one the volumes with
    no disc yet were staged for, else :data:`ANY_LOCATION` (none, several,
    or not known, #1204)."""
    from lcsas.db.first_disc import staged_for
    from lcsas.db.sessions import get_session_volumes
    from lcsas.db.volumes import get_volume_by_id

    where = sorted({
        loc for loc in (
            staged_for(conn, get_volume_by_id(conn, sv.volume_id))
            for sv in get_session_volumes(conn, session_id))
        if loc is not None
    })
    return where[0] if len(where) == 1 else ANY_LOCATION


def plan_burn(
    conn: sqlite3.Connection, session_id: str, location: str | None = None,
    *, reburn: bool = False,
) -> BurnPlan:
    """The burn plan of *session_id* at *location*, with *reburn*.

    *location* None is the burn with no ``--location``: the location the
    volumes with no disc yet were staged for, else :data:`ANY_LOCATION`.
    Its refusals are those of a session staged before a password split
    (#1009, #1144, #1147): first its volumes never burned, then its
    burned volumes that the burn would burn again.  With none, at most
    one other (:class:`RefusalKind`).  It reads the catalog and the
    staging area, and changes nothing.  An unknown session raises
    ``ValueError``.
    """
    from lcsas.db.sessions import resolve_session_id

    session_id = resolve_session_id(conn, session_id)
    if location is None:
        location = _staged_for_location(conn, session_id)
    waiting = _waiting_sessions(conn, session_id)
    kept = _kept_sessions(conn, session_id)
    return _plan(conn, session_id, location, reburn=reburn,
                 waiting=waiting[0] if waiting else None,
                 kept=kept[0] if kept else None)


def _plan(
    conn: sqlite3.Connection, session_id: str, location: str,
    *, reburn: bool, waiting: _Waiting | None, kept: _Waiting | None,
) -> BurnPlan:
    """:func:`plan_burn` of the resolved *session_id* at *location*,
    with the session as :func:`_waiting_sessions` and
    :func:`_kept_sessions` found it (None: it does not wait, or keeps no
    ISO), so :func:`burn_plans` scans those once for every session."""
    volumes = _volume_steps(conn, session_id, location, reburn=reburn)
    refusals = tuple(
        Refusal(
            RefusalKind.SPLIT_BURNED if found.burned
            else RefusalKind.SPLIT_NEVER_BURNED,
            message=f"{found.text}{_NOTHING_BURNED}",
            hint=None,
            fix=found.text,
            split=found.facts,
            receipt_fix=_receipts_first_text(found),
        )
        for found in _split_refusals(
            conn, session_id, location, reburn=reburn,
            waiting=[] if waiting is None else [waiting])
    ) or _other_refusal(conn, session_id, location, volumes)
    return BurnPlan(
        session_id, location, reburn, refusals, volumes,
        waiting=() if waiting is None else tuple(waiting.labels),
        kept=() if kept is None else tuple(kept.labels),
        location_unknown=waiting is not None and waiting.location_unknown,
    )


def burn_plans(
    conn: sqlite3.Connection, location: str | None = None,
    *, reburn: bool = False, waiting_only: bool = False,
) -> list[BurnPlan]:
    """The burn plans of every burn session that waits to be burned or
    keeps an ISO in the staging area (:attr:`BurnPlan.waiting`,
    :attr:`BurnPlan.kept`), oldest first.

    Each is the plan of ``lcsas burn --session`` that session
    ``--location`` *location*.  With no *location*: for a session that
    waits, the location its waiting volumes were staged for
    (:data:`ANY_LOCATION` when that is not known, #1204), as ``burn``
    takes it; for one that only keeps ISOs, :data:`ANY_LOCATION`, a
    burn for a location not named yet (#1147).

    A session that waits keeps its ISOs too, so it is listed once.  With
    *waiting_only*, only the sessions that wait are planned.
    """
    waiting = {ws.session_id: ws for ws in _waiting_sessions(conn)}
    return [
        _plan(conn, ks.session_id,
              location if location is not None
              else (waiting[ks.session_id].location
                    if ks.session_id in waiting else ANY_LOCATION),
              reburn=reburn, waiting=waiting.get(ks.session_id), kept=ks)
        for ks in _kept_sessions(conn)
        if not waiting_only or ks.session_id in waiting
    ]


def _volume_steps(
    conn: sqlite3.Connection, session_id: str, location: str,
    *, reburn: bool,
) -> tuple[VolumeStep, ...]:
    """What the burn does with each volume of *session_id* at
    *location* (:class:`Why`), in session order."""
    from lcsas.db.sessions import get_session_volumes, recorded_path
    from lcsas.db.volume_copies import get_copies_for_volume, has_verified_disc_at
    from lcsas.db.volumes import get_volume_by_id

    steps = []
    for sv in get_session_volumes(conn, session_id):
        vid = sv.volume_id
        vol = get_volume_by_id(conn, vid)
        never = vol.status in ("STAGING", "BURNING")
        path = recorded_path(sv.iso_path)
        iso_here = path is not None and path.is_file()
        verified_here = has_verified_disc_at(conn, vid, location)
        if never and not sv.iso_sha256:
            why = Why.STAGE_INCOMPLETE
        elif verified_here and not reburn:
            why = Why.DONE
        elif not iso_here:
            why = Why.ISO_GONE
        elif never:
            why = Why.RETRY if _verify_failed(conn, vid) else Why.FIRST_DISC
        elif verified_here:
            why = Why.REPLACE
        else:
            why = Why.ANOTHER_DISC
        resets = vol.status == "BURNING" and not get_copies_for_volume(
            conn, vid, active_only=False)
        steps.append(VolumeStep(
            vid, vol.label, vol.media_type, why, location, iso_here, resets,
            never_burned=never,
            sets=(sets_of(conn, [vol.label]) if why is Why.ISO_GONE
                  else None)))
    return tuple(steps)


def _verify_failed(conn: sqlite3.Connection, volume_id: int) -> bool:
    """Whether a disc of *volume_id* failed verification (BURN-05; not an
    ISO check of before schema v12), its ISO kept or not."""
    from lcsas.db.pack_copies import disc_failed_sql

    return conn.execute(
        f"""SELECT 1 FROM volumes v
            WHERE v.volume_id = ? AND {disc_failed_sql("v")}""",
        (volume_id,),
    ).fetchone() is not None


def _other_refusal(
    conn: sqlite3.Connection, session_id: str, location: str,
    volumes: tuple[VolumeStep, ...],
) -> tuple[Refusal, ...]:
    """The first refusal of the burn that is not a split's, as a tuple of
    none or one.  The texts are those ``burn`` always gave.

    #665, #862 and a BURNING volume with a disc are asked of the whole
    session, a skipped volume too; #905, #958 and an ISO that is gone
    (#1221) only of the volumes the burn would burn
    (:attr:`BurnPlan.to_burn`).
    """
    from lcsas.burn.orchestrator import unfinished_stage_refusal
    from lcsas.db.lifecycle import VolumeLifecycle
    from lcsas.db.sessions import get_session, get_session_volumes, recorded_path
    from lcsas.db.volumes import get_volume_by_id

    # #665: a stage killed during mastering or ECC; its ISO may lack its
    # RS03 data, so it is never burned.
    incomplete = [v.label for v in volumes if v.why is Why.STAGE_INCOMPLETE]
    if incomplete:
        return (_refusal(
            RefusalKind.STAGE_INCOMPLETE,
            f"Staging of {', '.join(incomplete)} did not finish: the "
            f"ISO has no recorded hash and may lack its error-correction "
            f"data. Nothing was burned.",
            f"lcsas session abort {session_id}, then lcsas stage again.",
        ),)
    # #862: a stage killed hard left no session.json.  #958: a blank
    # staging folder is not on this computer; its ISOs are not here.
    folder = recorded_path(get_session(conn, session_id).staging_dir)
    unfinished = (unfinished_stage_refusal(folder, session_id)
                  if folder is not None else None)
    if unfinished is not None:
        return (_refusal(RefusalKind.STAGE_UNFINISHED, unfinished),)
    # #668: BURNING with a disc recorded is not a state the burn writes;
    # refused rather than guessed.
    for v in volumes:
        if not v.resets and get_volume_by_id(
                conn, v.volume_id).status == "BURNING":
            return (_refusal(
                RefusalKind.BURNING_WITH_DISC,
                f"Volume {v.label} is BURNING but already has a disc "
                f"recorded. Nothing was burned.",
                f"Check it with 'lcsas catalog reconcile' and "
                f"'lcsas verify {v.label} --disc'.",
            ),)
    to_burn = [v for v in volumes if v.action is not Action.SKIP]
    # #905: CONSOLIDATING, DEPRECATED or DESTROYED.
    lifecycle = VolumeLifecycle(conn)
    for v in to_burn:
        if v.resets:
            continue
        why = lifecycle.may_burn(v.volume_id)
        if why is not None:
            return (_refusal(RefusalKind.MAY_NOT_BURN,
                             f"{why}{_NOTHING_BURNED}"),)
    # #958: no ISO path recorded (a catalog rebuilt from discs, which
    # carry no paths): the ISO is not on this computer.
    blank = {sv.volume_id for sv in get_session_volumes(conn, session_id)
             if recorded_path(sv.iso_path) is None}
    not_here = [v.label for v in to_burn if v.volume_id in blank]
    if not_here:
        return (_refusal(
            RefusalKind.ISO_NOT_HERE,
            f"The ISO of {', '.join(not_here)} is not on this "
            f"computer: the catalog records no ISO path for it (a "
            f"catalog rebuilt from discs has none). Nothing was "
            f"burned.",
            f"To burn another disc of these volumes, stage them again: "
            f"{_stage_and_burn(conn, not_here, location)}.",
        ),)
    gone = [v for v in to_burn if v.why is Why.ISO_GONE]
    if gone:
        return (_iso_gone_refusal(conn, location, to_burn, gone),)
    return ()


def other_collection_text(
    conn: sqlite3.Connection, labels: Iterable[str], location: str,
    *, recorded: bool = False,
) -> str | None:
    """#1302: what to say of discs of the volumes *labels* burned for
    *location* (*recorded*: already burned) when a collection is kept
    there and the volumes were staged for the location of another one;
    None when that is so of none.

    Never a refusal: a volume may have discs anywhere (#669).  But with
    collections each location has volumes of its own, and a disc of
    another one's costs a blank that location's stage does not count on."""
    from lcsas.db.first_disc import staged_first_for
    from lcsas.db.volumes import get_volume_by_label

    if not collections_at(location):
        return None
    found: dict[str, list[str]] = {}
    for label in labels:
        vol = get_volume_by_label(conn, label)
        where = staged_first_for(conn, vol) if vol is not None else None
        if where is not None and where != location and collections_at(where):
            found.setdefault(where, []).append(label)
    if not found:
        return None
    def _names(where: str) -> str:
        names = collections_at(where)
        return (f"collection{'' if len(names) == 1 else 's'} "
                + " and ".join(f"'{n}'" for n in names))
    staged = "; ".join(
        f"{', '.join(sorted(mine))} "
        f"{'was' if len(mine) == 1 else 'were'} staged for {where} "
        f"({_names(where)})" for where, mine in sorted(found.items()))
    return (
        f"{staged}, not for {location}. {location} has volumes of its own, "
        f"with the media type and the repositories of {_names(location)}: "
        f"'{stage_command(location)}' makes them. "
        + (f"The disc is recorded at {location} all the same."
           if recorded else
           f"This burn is not refused; stop here if you did not mean a "
           f"disc of another collection for {location}.")
    )


def _stage_and_burn(
    conn: sqlite3.Connection, labels: list[str], location: str,
) -> str:
    """The commands that stage the packs of the volumes *labels* again
    for *location* and burn them; each stage is burned before the next
    (``--session latest`` is one session)."""
    burn = f"then lcsas burn --session latest --location {location}"
    stage = restage_command(location, sets_of(conn, labels),
                            between=f", {burn}, then ")
    return f"{stage}, {burn}"


def _iso_gone_refusal(
    conn: sqlite3.Connection, location: str,
    to_burn: list[VolumeStep], gone: list[VolumeStep],
) -> Refusal:
    """The refusal of a burn of *to_burn* while the ISOs of *gone*, some of
    them, are not in the staging area (#1221): said before the first
    disc, not when the burn reaches such a volume.

    A volume never burned, no disc of which failed, holds its packs until
    it is deleted, so staging again is no step for it: its receipt, or
    ``catalog reconcile --fix``, as ``status`` says.  Any other is staged
    again for the location."""
    ghosts = [v.label for v in gone
              if v.never_burned and not _verify_failed(conn, v.volume_id)]
    again = [v.label for v in gone if v.label not in ghosts]
    hints = []
    if ghosts:
        one = len(ghosts) == 1
        hints.append(
            f"If {', '.join(ghosts)} {'was' if one else 'were'} burned on "
            f"another computer, import the receipt{'' if one else 's'} "
            f"(lcsas catalog import-receipts <receipt files>). If not, "
            f"'lcsas catalog reconcile --fix' deletes "
            f"{'it' if one else 'them'} from the catalog, and the next "
            f"'lcsas stage' takes the packs again.")
        if len(gone) < len(to_burn):
            hints.append("The other volumes of this session can be burned "
                         "after that.")
    if again:
        hints.append(
            f"To burn a disc of {', '.join(again)}, stage "
            f"{'it' if len(again) == 1 else 'them'} again: "
            f"{_stage_and_burn(conn, again, location)}.")
    return _refusal(
        RefusalKind.ISO_NOT_HERE,
        f"The ISO of {', '.join(v.label for v in gone)} is not in the "
        f"staging area: 'lcsas stage --clean' removed it, or the file was "
        f"deleted.{_NOTHING_BURNED}",
        " ".join(hints),
    )


def restage_hint(
    location: str, sets: Collection[str] | None = None,
) -> str:
    """The one next step for a disc that failed verification (#671).

    It is what `lcsas stage --for-location` (or `--collection`, #1299:
    :func:`~lcsas.config.restage.restage_command`) already does: packs of a
    volume whose disc failed verification, and whose ISO is gone, count
    as missing at that location
    (``get_unarchived_or_missing_at_location``), so they are staged again
    on a new volume.  *sets*: the volume's backup sets.
    """
    return (
        f"Stage it again for that location with "
        f"'{restage_command(location, sets)}', then burn the new volume."
    )


def replacement_hint(
    conn: sqlite3.Connection, volume_id: int, location: str,
    *, receipt: bool = False,
) -> str:
    """The next step after a burn whose new disc failed verification
    while a disc of the volume stays in service at *location* (#1207).

    That disc still holds the volume, so nothing is needed.  While the
    session's ISO is in the staging area the burn can be tried again
    (:func:`reburn_hint`, but only a split's refusal replaces its burn
    command: :attr:`BurnPlan.split_refused`); once it is gone, staging again would stage
    nothing for *location*, so no step is named: a failing receipt
    imported then (``receipt_import``) says so.  ``lcsas status`` lists
    a failed replacement only while the ISO is there, so it always gets
    the step to try again.  With *receipt* (``catalog import-receipts``),
    a split's fix as it gives it there (:meth:`BurnPlan.receipt_step`,
    #1265)."""
    from lcsas.db.sessions import retained_iso_session

    if retained_iso_session(conn, volume_id) is None:
        return (f"Nothing more is needed: the disc recorded at {location} "
                f"still holds the volume.")
    return "To try again: " + _reburn_step(conn, volume_id, location,
                                           split_only=True, receipt=receipt)


def _failed_at(conn: sqlite3.Connection, label: str) -> str | None:
    """Where the last disc of the never-burned volume *label* that failed
    its check was burned for (the location the volume was staged for when
    the event names none); None when no disc of it failed."""
    from lcsas.db.pack_copies import disc_failed_sql
    from lcsas.db.volume_events import legacy_iso_check_sql

    row = conn.execute(
        f"""SELECT COALESCE((
                SELECT e.location FROM volume_events e
                WHERE e.volume_id = v.volume_id
                  AND e.event_type = 'VERIFY_FAIL'
                  AND NOT {legacy_iso_check_sql("e")}
                ORDER BY julianday(e.event_date) DESC, e.event_id DESC
                LIMIT 1), v.location)
            FROM volumes v
            WHERE v.label = ? AND v.status IN ('STAGING', 'BURNING')
              AND {disc_failed_sql("v")}""", (label,)).fetchone()
    return None if row is None else str(row[0] or ANY_LOCATION)


def failed_disc_labels(
    conn: sqlite3.Connection, labels: Iterable[str],
) -> list[str]:
    """Those of the never-burned volumes *labels* whose last disc failed
    its check (#1216), in the order given."""
    return [label for label in labels if _failed_at(conn, label) is not None]


def failed_disc_steps(conn: sqlite3.Connection, labels: list[str]) -> str:
    """For each of the waiting volumes *labels* whose last disc failed its
    check, that and :func:`reburn_hint` (#1216); "" when none did."""
    parts = []
    for label in labels:
        location = _failed_at(conn, label)
        if location is None:
            continue
        vid = int(conn.execute("SELECT volume_id FROM volumes WHERE label = ?",
                               (label,)).fetchone()[0])
        parts.append(f"The last disc of {label} failed its check. "
                     + reburn_hint(conn, vid, location))
    return " ".join(parts)


def reburn_hint(
    conn: sqlite3.Connection, volume_id: int, location: str,
    *, receipt: bool = False,
) -> str:
    """The one next step for a burn that failed verification and recorded
    no disc (#728).

    While the session's ISO is still in the staging area, burn the same
    session again: the step the burn command itself prints, and it keeps
    the volume and its label.  Once the ISO is gone, stage the packs again
    for that location (:func:`restage_hint`).  #1147: when ``burn``
    refuses that burn (the session was staged before a password split,
    or any other refusal of its plan), the refusal's fix
    (:attr:`BurnPlan.next_step`) instead.  With *receipt* (``catalog
    import-receipts``), as it gives the fix there
    (:meth:`BurnPlan.receipt_step`, #1265).
    """
    return _reburn_step(conn, volume_id, location, split_only=False,
                        receipt=receipt)


def _reburn_step(
    conn: sqlite3.Connection, volume_id: int, location: str,
    *, split_only: bool, receipt: bool = False,
) -> str:
    """:func:`reburn_hint`; with *split_only*, only a split's refusal
    replaces the burn command (:attr:`BurnPlan.split_refused`)."""
    plan = reburn_plan(conn, volume_id, location)
    if plan is None:
        from lcsas.db.volumes import get_volume_by_id

        label = get_volume_by_id(conn, volume_id).label
        return restage_hint(location, sets_of(conn, [label]))
    # #1147: never a burn that 'burn' refuses (staged before a split;
    # O1 fork 1: any refusal of its plan).
    if plan.split_refused if split_only else plan.refused:
        return (plan.receipt_step(volume_id) if receipt
                else plan.next_step)
    return (
        f"Its ISO is still in the staging area: burn it again with "
        f"'{plan.command}'."
    )


def reburn_plan(
    conn: sqlite3.Connection, volume_id: int, location: str,
) -> BurnPlan | None:
    """The burn that burns *volume_id* again at *location* from the
    session whose ISO of it is still in the staging area; None when no
    session keeps one.

    #1159: ``catalog import-receipts`` gives its next step
    (:meth:`BurnPlan.receipt_step`, #1265) in place of "re-burn" when it
    refuses a receipt whose ISO hash is not the staged one, but only
    when a split refuses that burn (:attr:`BurnPlan.split_refused`);
    another refusal leaves the sentence as it is."""
    from lcsas.db.sessions import retained_iso_session
    from lcsas.db.volume_copies import has_verified_disc_at

    session_id = retained_iso_session(conn, volume_id)
    if session_id is None:
        return None
    # #814: the burn skips a volume whose earlier disc there is still
    # recorded as verified, unless --reburn.
    again = has_verified_disc_at(conn, volume_id, location)
    return plan_burn(conn, session_id, location, reburn=again)
