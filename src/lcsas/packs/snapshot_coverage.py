"""Which snapshots are fully on discs (#657).

Every disc carries each repository's snapshot files.  A snapshot whose
packs are not all on discs is a trap for the person restoring: "latest"
picks it, and the restore then asks for a disc that does not exist.
``lcsas stage`` therefore puts on a disc only the snapshots whose packs
are all *held*: on a durable (burned) volume, or in the session being
staged.  The rest are left off and listed, and a later disc carries them
once their packs are burned.

Working out a snapshot's packs means walking its trees, which needs the
repository password; the walk uses the tier-3 Python reader on the
mirror.  Only tree blobs are read.

The same walk answers "which packs does snapshot S need" for ``restore
plan``, ``restore exec`` and ``volume impact --snapshots``
(:func:`packs_for_snapshot`, #948).

It also records what each snapshot is a backup of (its computer and
folders), so ``stage`` can warn when the newest snapshot is not the only
recent backup of the set (:func:`latest_source_gap`, #1191).

And it says how many backups newer than the newest one a disc lists were
left off that disc, with the date of the newest (:func:`newer_left_off`,
#1317): a disc of a location that is behind states it.
"""
from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from lcsas.exceptions import RestoreError
from lcsas.restore.restic_fallback import (
    IntegrityError,
    NoKeyUnlockedError,
    PurePythonRestorer,
    SnapshotMeta,
    backup_date,
    other_sources,
    quiet_log,
    say_unless_quiet,
    snapshot_source,
    time_sort_key,
)
from lcsas.rustic.types import RestorePlan


@dataclass(frozen=True)
class LeftOutSnapshot:
    """A snapshot whose packs are not all held."""

    snapshot_id: str
    time: str
    missing_packs: int


@dataclass
class SnapshotCoverage:
    """The result for one repository.

    ``missing`` maps every snapshot ID to the pack IDs it needs that are
    not held (empty when it is complete).  ``stage`` uses it to decide,
    volume by volume, which snapshots the packs staged so far complete
    (#813).
    """

    complete: set[str] = field(default_factory=set)
    left_out: list[LeftOutSnapshot] = field(default_factory=list)
    missing: dict[str, frozenset[str]] = field(default_factory=dict)
    times: dict[str, str] = field(default_factory=dict)
    # #947: the packs (by the index) of the trees that could not be read.
    # When one of them is on a burned disc, the mirror is damaged.
    unreadable_tree_packs: set[str] = field(default_factory=set)
    # #1191: per snapshot ID, what it is a backup of: (hostname, sorted
    # paths), the reader's ``snapshot_source`` (a container ID is "").
    sources: dict[str, tuple[str, tuple[str, ...]]] = field(
        default_factory=dict)
    # #1231: every pack the index files list, so stage can leave out of a
    # disc's pack list (LCSAS_PACKS.txt) the packs a prune took out of
    # the set.  None: not known (nothing is left out).
    index_packs: frozenset[str] | None = None


def snapshot_coverage(
    mirror_path: Path, password_file: Path, held_packs: set[str],
) -> SnapshotCoverage:
    """Split the mirror's snapshots into fully held and left out.

    Args:
        mirror_path: The repository (index/, snapshots/, keys/, data/).
        password_file: The repository's password file.
        held_packs: Pack IDs that are on durable volumes or in the
            session being staged.

    #1177: a blob that the index files list in more than one pack (a
    prune that has written its new index but not yet deleted the old
    one, or two backups that stored the same blob) may be read from any
    of them: tier 3 takes the last index file in name order, tier 1
    whichever its sort finds first.  So a snapshot that needs such a
    blob needs every pack that lists it (:func:`_other_locations`).

    Raises whatever the reader raises when the repository cannot be
    opened (wrong password, unreadable index); the caller decides.
    """
    restorer = PurePythonRestorer(
        mirror_path, password_file=password_file, interactive=False,
        strict=True, prompt_out=say_unless_quiet,
    )
    result = SnapshotCoverage()
    with quiet_log():
        repo = restorer.repository
        others = _other_locations(restorer)
        # A pack the reader locates a listed-twice blob in is walked as
        # not held, so every snapshot that uses it says so; its other
        # locations are added below.
        per_snapshot = restorer.missing_packs_by_snapshot(
            set(held_packs) - others.keys())
    index = repo.index()
    result.index_packs = frozenset(
        {loc.pack_id for loc in index.values()}
        | {o for locs in others.values() for o in locs})
    for snap, walked in per_snapshot:
        missing = frozenset(
            {m for m in walked if m not in held_packs}
            | {o for m in walked for o in others.get(m, ())
               if o not in held_packs})
        for m in missing:
            if m.startswith("?tree:"):
                loc = index.get(m[len("?tree:"):])
                if loc is not None:
                    result.unreadable_tree_packs.add(loc.pack_id)
        result.missing[snap.snapshot_id] = missing
        result.times[snap.snapshot_id] = snap.time
        result.sources[snap.snapshot_id] = snapshot_source(snap)
        if missing:
            result.left_out.append(LeftOutSnapshot(
                snapshot_id=snap.snapshot_id, time=snap.time,
                missing_packs=len(missing),
            ))
        else:
            result.complete.add(snap.snapshot_id)
    return result


#: #1317: the one form a date takes in a backup set marker: the reader's
#: ``backup_date`` of a snapshot time it can read.
_MARKER_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}")


@dataclass(frozen=True)
class NewerLeftOff:
    """#1317: the backups a disc's list leaves out that are newer than
    every backup on it.  ``count`` is at least 1.  ``newest`` is the date
    of the newest of them as the readers print a backup's date
    ("YYYY-MM-DD HH:MM", the backup computer's own clock), or "" when
    its time is of another form."""

    count: int
    newest: str


def newer_left_off(
    needs: Mapping[str, frozenset[str]],
    held: Collection[str],
    times: Mapping[str, str],
) -> NewerLeftOff | None:
    """#1317: what a disc that lists only some of a set's snapshots
    leaves out, for the person who restores "latest" from it.

    *needs* is one repository's :attr:`SnapshotCoverage.missing`: per
    snapshot ID, the packs it needs that the discs counted do not hold.
    A snapshot is on the disc's list when *held* (the packs of the
    session being staged) has them all.  *times* is
    :attr:`SnapshotCoverage.times`.

    Counted: the snapshots left off the list that are newer than the
    newest one on it, by their instants (``time_sort_key``); all of
    them when the list is empty.  An older snapshot left off (its packs
    were written again by a prune, and this round did not take them)
    does not change what "latest" restores, and is not counted.  A
    snapshot whose time cannot be read sorts before every real time, as
    the readers sort it.  None when nothing newer is left off.
    """
    have = set(held)
    listed = [sid for sid, need in needs.items() if need <= have]
    left = [sid for sid, need in needs.items() if not need <= have]
    if not left:
        return None

    def when(sid: str) -> tuple[int, float]:
        return time_sort_key(times.get(sid, ""))

    if listed:
        top = max(when(sid) for sid in listed)
        left = [sid for sid in left if when(sid) > top]
        if not left:
            return None
    date = backup_date(times.get(max(left, key=when), ""))
    return NewerLeftOff(
        count=len(left),
        newest=date if _MARKER_DATE.fullmatch(date) else "",
    )


def _other_locations(restorer: PurePythonRestorer) -> dict[str, set[str]]:
    """#1177: for each pack that the reader's index locates a blob in,
    the other packs that the index files also list that blob in.

    The reader keeps one location per blob.  Every index file is read
    again (its ``packs`` list, as the readers read it), superseded or
    not, so no location a reader could pick is missed.  Empty in the
    usual case: rustic stores a blob once.
    """
    repo = restorer.repository
    index = repo.index()
    others: dict[str, set[str]] = {}
    for path in sorted((restorer.repo_path / "index").iterdir()):
        if not path.is_file():
            continue
        doc = repo.read_doc(f"index/{path.name}")
        for pack in doc.get("packs") or []:
            pack_id = pack["id"]
            for blob in pack.get("blobs") or []:
                loc = index.get(blob["id"])
                if loc is not None and loc.pack_id != pack_id:
                    others.setdefault(loc.pack_id, set()).add(pack_id)
    return others


# ── Backups the heir's "latest" leaves out (#1191) ──────────────

@dataclass(frozen=True)
class SourceSnapshot:
    """The newest snapshot of one source: what it backed up, and when.
    ``hostname`` is "" when the computer need not be named."""

    snapshot_id: str
    time: str
    hostname: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class SourceGap:
    """#1191: the snapshot "latest" picks, and the snapshots of other
    folders (or computers) made within ``SAME_RUN_SECONDS`` (the reader's constant) before
    it, newest first, which a restore of "latest" does not bring back."""

    latest: SourceSnapshot
    others: tuple[SourceSnapshot, ...]


def latest_source_gap(
    cov: SnapshotCoverage, carried: Collection[str],
) -> SourceGap | None:
    """#1191: does the newest of the snapshots *carried* (those the
    discs hold) leave out a recent backup of other folders?

    The heir's default restore takes one snapshot, the newest.  A backup
    run that made one snapshot per folder or per computer (two ``rustic
    backup`` commands, or a profile with two snapshot entries) then
    restores only the folders backed up last.  The grouping is the
    Python reader's own (``other_sources``): by folders, within
    ``SAME_RUN_SECONDS`` (the reader's constant), the computer only where two computers
    backed up the same folders, a Docker container ID as no name, and
    a snapshot of fewer of the newest snapshot's folders left out.
    None when there is no such snapshot, or when the coverage did not
    record sources.
    """
    snaps = [
        SnapshotMeta(snapshot_id=sid, time=cov.times.get(sid, ""), tree="",
                     paths=list(cov.sources[sid][1]),
                     hostname=cov.sources[sid][0])
        for sid in sorted(carried) if sid in cov.sources
    ]
    if not snaps:
        return None
    snaps.sort(key=lambda s: time_sort_key(s.time))
    latest = snaps[-1]
    others = other_sources(snaps, latest)
    if not others:
        return None

    def entry(snap: SnapshotMeta, host: str) -> SourceSnapshot:
        return SourceSnapshot(snap.snapshot_id, snap.time, host,
                              tuple(snap.paths))

    return SourceGap(latest=entry(latest, latest.hostname),
                     others=tuple(entry(s, h) for s, h in others))


# ── Which packs does one snapshot need (#948) ────────────────────


class SnapshotPacksError(RestoreError):
    """The packs of a snapshot cannot be worked out.  The message says
    why in words; ``wrong_password`` is True when a key file rejected
    the password."""

    def __init__(self, message: str, *, wrong_password: bool = False) -> None:
        super().__init__(message)
        self.wrong_password = wrong_password


@dataclass(frozen=True)
class SnapshotPacks:
    """The packs one snapshot needs.

    ``packs`` are real pack IDs.  ``unreadable`` are the trees that
    could not be read and the blobs the index does not know (the
    reader's ``?tree:``/``?blob:`` pseudo-packs): when it is not empty,
    ``packs`` may be short.
    """

    snapshot_id: str
    time: str
    packs: frozenset[str]
    unreadable: frozenset[str]


def snapshot_packs(mirror_path: Path, password_file: Path) -> list[SnapshotPacks]:
    """Every snapshot of the repository and the packs it needs, oldest
    first (by time, as "latest" is chosen).

    One walk of the snapshot trees with the tier-3 Python reader (only
    tree blobs are read); trees shared between snapshots are read once.
    ``volume impact --snapshots`` asks for every snapshot of a
    repository in one call.

    Raises:
        SnapshotPacksError: the repository cannot be read (wrong
            password, damaged key files, no index or snapshots).
    """
    try:
        restorer = PurePythonRestorer(
            mirror_path, password_file=password_file, interactive=False,
            strict=True, prompt_out=say_unless_quiet,
        )
        with quiet_log():
            walked = restorer.missing_packs_by_snapshot(set())
    except NoKeyUnlockedError as exc:
        if exc.rejected:
            raise SnapshotPacksError(
                f"The password file {password_file} does not open the "
                f"repository at {mirror_path}: {exc}",
                wrong_password=True,
            ) from exc
        raise SnapshotPacksError(
            f"No key file of the repository at {mirror_path} can be "
            f"read: {exc}"
        ) from exc
    except (IntegrityError, OSError, ValueError, KeyError) as exc:
        raise SnapshotPacksError(
            f"Cannot read the repository at {mirror_path}: {exc}"
        ) from exc
    result = []
    for snap, needed in walked:
        pseudo = frozenset(p for p in needed if p.startswith("?"))
        result.append(SnapshotPacks(
            snapshot_id=snap.snapshot_id, time=snap.time,
            packs=frozenset(needed - pseudo), unreadable=pseudo,
        ))
    return result


def select_snapshot(
    snapshots: list[SnapshotPacks], wanted: str, where: Path,
) -> SnapshotPacks:
    """The snapshot *wanted* names: ``latest`` (the newest by time), a
    full ID, or an ID prefix that only one snapshot has, as rustic
    accepts.  *snapshots* are oldest first; *where* names the
    repository in the error.

    Raises:
        SnapshotPacksError: no snapshot, or none or several match.
    """
    if not snapshots:
        raise SnapshotPacksError(f"The repository at {where} has no snapshots.")
    if wanted == "latest":
        return snapshots[-1]
    for snap in snapshots:
        if snap.snapshot_id == wanted:
            return snap
    matches = [s for s in snapshots if s.snapshot_id.startswith(wanted)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise SnapshotPacksError(
            f"Snapshot '{wanted}' is ambiguous: {len(matches)} snapshots in "
            f"{where} start with it.  Give more of the ID."
        )
    raise SnapshotPacksError(
        f"No snapshot '{wanted}' in the repository at {where}.  "
        "'rustic snapshots' lists them."
    )


def packs_for_snapshot(
    mirror_path: Path, password_file: Path, snapshot: str,
) -> RestorePlan:
    """The packs snapshot *snapshot* of the mirror needs.

    *snapshot* is ``latest``, a full ID or a unique prefix; the plan
    carries the full ID it resolved to, which is what ``rustic restore``
    must then be given.  The walk reads the mirror's tree packs, which
    the mirror always holds.

    Raises:
        SnapshotPacksError: the repository cannot be read, the snapshot
            is not there, or some of its trees cannot be read (the plan
            would be short).
    """
    snap = select_snapshot(
        snapshot_packs(mirror_path, password_file), snapshot, mirror_path,
    )
    if snap.unreadable:
        trees = sorted(p[len("?tree:"):] for p in snap.unreadable
                       if p.startswith("?tree:"))
        blobs = sorted(p[len("?blob:"):] for p in snap.unreadable
                       if p.startswith("?blob:"))
        parts = []
        if trees:
            parts.append(f"{len(trees)} tree(s) cannot be read "
                         f"(first: {trees[0][:12]})")
        if blobs:
            parts.append(f"{len(blobs)} blob(s) are in no index file "
                         f"(first: {blobs[0][:12]})")
        raise SnapshotPacksError(
            f"Cannot tell which packs snapshot {snap.snapshot_id[:12]} "
            f"needs: {'; '.join(parts)}.  The mirror at {mirror_path} may be "
            "damaged: check it with 'rustic check'."
        )
    return RestorePlan(
        snapshot_id=snap.snapshot_id,
        required_pack_hashes=sorted(snap.packs),
    )
