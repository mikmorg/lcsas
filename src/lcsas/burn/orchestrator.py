"""Burn orchestrator — the central pipeline for archiving packs to media.

A burn session: stage() masters every volume's ISO, then burn_session()
burns them (multi-volume, multi-copy).  The single-volume
prepare()/execute()/abort() path was removed in #699.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.burn import planning, tool_versions
from lcsas.burn.device_verify import read_device_sha256
from lcsas.burn.disc_check import Found, RecordedImage, check_disc
from lcsas.burn.extra_copies import ExtraCopies, ExtraCopyChooser
from lcsas.burn.iso_checks import (
    check_pack_hashes,
    check_rs03_augmented,
    fsync_dir,
    fsync_file,
    hash_image_and_extents,
    pack_extents_in_iso,
)
from lcsas.burn.operator import (
    ConsoleOperatorPrompt,
    NullOperatorPrompt,
    OperatorPrompt,
    eject_tray,
)
from lcsas.burn.planning import (  # DiscMetadataTooLargeError: re-exported
    DiscMetadataTooLargeError as DiscMetadataTooLargeError,
)
from lcsas.burn.planning import MediaSpace, PlannedVolume, UnderfilledVolume
from lcsas.burn.receipt import BurnReceipt, durable_name_of
from lcsas.burn.tool_versions import ToolPreflight
from lcsas.config.media import (
    MediaType,
    largest_media_type,
    media_type_text,
)
from lcsas.config.restage import restage_command, stage_command
from lcsas.config.settings import LCSASConfig, RepositoryConfig
from lcsas.config.table_join import Reads, TableJoin
from lcsas.db.label_mark import (
    label_seq,
    next_label_seq,
    raise_label_high_water,
    refuse_catalog_behind_receipts,
)
from lcsas.db.lifecycle import Refusal, VolumeLifecycle
from lcsas.db.locations import ensure_location
from lcsas.db.models import Pack, SessionVolume, Volume
from lcsas.db.pack_copies import (
    DURABLE_SQL,
    holds_its_packs_sql,
    packs_released,
)
from lcsas.db.password_state import (
    KEEP_OLD_PASSWORD,
    SplitDriftError,
    password_states,
)
from lcsas.db.queries import (
    archived_pack_labels,
    get_unarchived_or_missing_at_location,
    get_unarchived_packs,
)
from lcsas.db.repos import list_repos
from lcsas.db.sessions import (
    add_session_volume,
    create_session,
    delete_empty_session,
    get_session,
    get_session_volumes,
    resolve_session_id,
    update_session_status,
    update_session_volume_iso,
)
from lcsas.db.volume_events import add_event
from lcsas.db.volume_packs import bulk_link_packs
from lcsas.db.volumes import (
    create_volume,
    get_volume_by_id,
    update_used_bytes,
)
from lcsas.ecc.dvdisaster import (
    MIN_EFFECTIVE_REDUNDANCY_PCT,
    DVDisasterRunner,
    rs03_pad_target_bytes,
    rs03_redundancy_pct,
    rs03_staged_image_bytes,
    smallest_fitting_medium_bytes,
)
from lcsas.exceptions import BurnError, InputError, StagingError
from lcsas.iso.xorriso import (
    XORRISO_DEFAULT_PADDING_BYTES,
    MediaStatus,
    SubprocessXorrisoRunner,
    XorrisoRunner,
)
from lcsas.packs.recreated_mirror import (
    RecreatedMirrorError,
    recreated_mirror_text,
)
from lcsas.packs.snapshot_coverage import (
    LeftOutSnapshot,
    NewerLeftOff,
    SourceGap,
    latest_source_gap,
    newer_left_off,
    snapshot_coverage,
)
from lcsas.staging.builder import (
    CorruptPacksError,
    MirrorUnavailableError,
    MissingPacksError,
    StagingBuilder,
)
from lcsas.staging.data_disc_contents import (
    PACK_LIST,
    missing_data_disc_contents,
)
from lcsas.staging.metadata import (
    KEYLESS_MIRROR,
    MIRROR_INDEX_CHANGED_HINT,
    DiscMetadataSize,
    HolographicInjector,
    LeftOffNote,
    MirrorIndexChangedError,
    check_index_kept,
    keep_pack_list_labels,
    measure_disc_metadata,
    metadata_file_names,
    mirror_metadata_problem,
    read_pack_list,
)
from lcsas.staging.repo_marker import read_repo_marker, repo_markers
from lcsas.utils.fs import dir_size_bytes, ensure_dir, safe_remove_tree
from lcsas.utils.hashing import sha256_file
from lcsas.utils.labels import (
    file_name_part,
    generate_session_id,
    generate_uuid,
    generate_volume_label,
)
from lcsas.utils.timestamps import utc_now

if TYPE_CHECKING:
    from lcsas.burn.next_step import BurnPlan

_logger = logging.getLogger(__name__)

#: #1317: what :meth:`BurnOrchestrator._refinalise_kept` needs to work
#: out again what a kept volume leaves out: the walk's snapshot times by
#: repo_id, and the location of each set the stage staged for one.
_LeftOffCtx = tuple[Mapping[str, Mapping[str, str]], Mapping[str, str]]



class LowRedundancyError(StagingError):
    """A volume would carry too little RS03 parity (#674)."""


class NothingToStageError(StagingError, ValueError):
    """Every unarchived pack already waits on a staged volume (#672)."""


class PasswordChangedAfterSplitError(StagingError):
    """A split password no longer opens the repository (#956).

    The key file the split password opened (recorded by ``password
    split``) is no longer in the mirror: the password was changed.  New
    discs carry only the mirror's key files, so the share cards would
    rebuild a password that does not open them.  Not overridable: split
    the new password, or clear the record (owner decision on #956).
    """


class WaitingSessionGapError(StagingError):
    """Staging now would leave snapshots off the new discs for good (#946).

    A snapshot whose packs sit only on a volume waiting to be burned
    cannot go on this session's discs.  Once both sessions are burned,
    the highest-labelled disc would lack it, and nothing would ever stage
    it again; the heir restores from that disc.
    """


class StagedForUnknownError(StagingError):
    """A ``--for-location`` stage would take packs of a volume staged by
    LCSAS v1.0.0-rc7 or older that waits to be burned (#1204).

    Those releases recorded the ``[defaults]`` location on every staged
    volume, so the location it is for is not known, and staging its packs
    for that location again would master a second set of discs.
    *sessions* maps each such burn session to its volumes' labels; the
    CLI words the refusal with the ``--config``/``--catalog`` typed.
    """

    def __init__(
        self, message: str, sessions: dict[str, list[str]], location: str,
    ) -> None:
        super().__init__(message)
        self.sessions = sessions
        self.location = location


class UncheckedSnapshotsError(StagingError):
    """A repository's snapshots cannot be checked against the discs (#994).

    Without its password file, stage cannot read which packs each
    snapshot needs, so it cannot leave off the snapshots whose packs are
    on no disc (#657) or refuse a waiting session's gap (#946).  Every
    disc carries every repository's snapshot files, so this holds for a
    repository with nothing new to stage as well.

    #1082: the same holds when the password file is there but the check
    itself fails (an index, tree or snapshot that cannot be read): see
    :func:`_check_failed_message`.
    """


def _check_failed_message(repo_name: str, exc: BaseException) -> str:
    """#1082: the refusal when the snapshot check of a repository raises."""
    return (
        f"Repository '{repo_name}': stage could not check which of its "
        f"snapshots have all their packs on discs "
        f"({type(exc).__name__}: {exc}). Every snapshot file would go on "
        f"these discs, including any whose packs are on no disc, and a "
        f"staged session waiting to be burned could leave its newest "
        f"snapshots off the new discs unnoticed. If a backup of this "
        f"repository (or the copy to its mirror) is still running, let it "
        f"finish, then stage again. Otherwise check the repository with "
        f"'rustic check' and make its mirror whole. To stage anyway, set "
        f"allow_unverified_repo_format = true in [defaults] of lcsas.toml "
        f"(NOT recommended)."
    )


def _unchecked_message(
    repo_name: str, repo_cfg: RepositoryConfig | None,
    password_file: Path | None, mirror: str = "",
) -> str:
    """#994: the refusal for a repository stage cannot read."""
    if repo_cfg is None:
        # #1009: the table to add, as 'repo add' and 'scan' print it.
        from lcsas.config.mirrors import MissingRepoTable
        return (
            f"Repository '{repo_name}' has no [repos.<name>] table in the "
            f"config, so stage cannot check which of its snapshots have "
            f"all their packs on discs. "
            f"{MissingRepoTable(repo_name, mirror, None).fix()}\n"
            f"If it is no longer backed up, retire it instead ('lcsas repo "
            f"retire {repo_name}'). To stage anyway, set "
            f"allow_unverified_repo_format = true in [defaults] of lcsas.toml "
            f"(NOT recommended)."
        )
    if password_file is None:
        why = f"has no password_file in [repos.{repo_cfg.name}]"
        fix = f"Set password_file in [repos.{repo_cfg.name}]"
    else:
        why = f"password_file {password_file} is not a file"
        fix = f"Fix password_file in [repos.{repo_cfg.name}]"
    return (
        f"Repository '{repo_name}' {why}, so stage cannot check which of "
        f"its snapshots have all their packs on discs. Every snapshot "
        f"file would go on these discs, including any whose packs are on "
        f"no disc, and a staged session waiting to be burned could leave "
        f"its newest snapshots off the new discs unnoticed. {fix}, or set "
        f"allow_unverified_repo_format = true in [defaults] of lcsas.toml "
        f"to stage anyway (NOT recommended)."
    )


class UnreadableMirrorError(StagingError):
    """An active repository's mirror cannot be read (owner decision Q6).

    Every disc carries every active repository's metadata (its index,
    snapshot and key files), so an heir can start from any one disc,
    the newest above all.  A mirror that is not mounted used to be
    skipped without a word unless the repository had packs on the
    volume: the disc then said nothing of that repository.  A retired
    repository is never staged again (#1020) and is exempt.
    """


def _unreadable_mirror_message(
    repo_name: str, mirror: Path | None, problem: str,
    repo_cfg: RepositoryConfig | None,
) -> str:
    """Q6: the refusal for an active repository whose mirror stage
    cannot read."""
    # Worded like #994 (_unchecked_message) for a repository the config
    # has no table for.
    add_table = (f"add a [repos.<name>] table for '{repo_name}' with its "
                 f"mirror_path and password_file")
    if mirror is None:
        where = (f"Repository '{repo_name}' has no mirror: neither the "
                 f"config nor the catalog says where it is")
        fix_path = add_table
    else:
        where = (f"The mirror of repository '{repo_name}' at {mirror} "
                 f"cannot be read: {problem}")
        moved = (f"set mirror_path in [repos.{repo_cfg.name}]"
                 if repo_cfg is not None else add_table)
        fix_path = (f"mount it or fix its permissions, or, if it has moved, "
                    f"{moved}")
        if problem == KEYLESS_MIRROR:
            # #1200: the folder is there, but no key rustic reads is.
            fix_path = (f"copy the repository's key files (named by a "
                        f"64-character id) into {mirror / 'keys'} from a "
                        f"good copy of the repository, or, if this is not "
                        f"its mirror, {moved}")
    return (
        f"{where}. Every disc carries the index, snapshot and key files of "
        f"every active repository, so stage cannot make discs without "
        f"them. Nothing was staged. To fix: {fix_path}, then run 'lcsas "
        f"stage' again. If '{repo_name}' will never be backed up again, "
        f"run 'lcsas repo retire {repo_name}' instead: its discs are "
        f"kept, and a stage no longer needs its mirror."
    )


def _device_of(path: Path) -> int:
    """The file system *path* is on (``st_dev``); raises OSError (#965)."""
    return os.stat(path).st_dev


def _can_link(src: Path, folder: Path) -> bool:
    """#1091: whether *src* can be hardlinked into *folder*.

    Links it into a new temporary folder there and removes both.  Raises
    OSError when that folder cannot be made.
    """
    tmp = Path(tempfile.mkdtemp(prefix=".lcsas-linktest-", dir=folder))
    try:
        try:
            os.link(src, tmp / "pack")
        except OSError:
            return False
        os.unlink(tmp / "pack")
        return True
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(tmp)


def _size_text(n: int) -> str:
    """A byte count for the owner: GB, MB, KB or bytes (#965)."""
    for unit, size in (("GB", 10**9), ("MB", 10**6), ("KB", 10**3)):
        if n >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n:,} bytes"


def _nearest_existing(path: Path) -> Path:
    """*path*, or its nearest ancestor that exists (#965: a dry run may
    plan before the staging folder is made)."""
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def _with_extras(
    volume_plans: list[tuple[list[Pack], int]], extras: Sequence[Pack],
) -> list[tuple[list[Pack], int]]:
    """*volume_plans* with the extra copies on the last volume (#1322)."""
    if not extras:
        return volume_plans
    packs, size = volume_plans[-1]
    return [*volume_plans[:-1],
            ([*packs, *extras], size + sum(p.size_bytes for p in extras))]


def _describe_waiting(held: dict[str, list[str]]) -> str:
    """``LABEL, LABEL in session S; ...`` for the waiting-volume messages."""
    return "; ".join(
        f"{', '.join(labels)} in session {sid}"
        for sid, labels in sorted(held.items())
    )


def _and_names(items: list[str]) -> str:
    """"a", "a and b", "a, b and c"."""
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _tail_left_out_text(location: str | None, again: str) -> str:
    """What a stage says after naming the last volume it left out for
    its fill (#701): how to stage it.  #1312: for a stage with a
    *location*, also that the location's discs do not restore the
    newest backup until then, and both ways on; *again* is the command
    that runs the stage again."""
    if location is None:
        return ("Its packs wait for a later stage; pass --partial to stage "
                "it now.")
    return (
        f"Its packs wait for a later stage. Until it is staged and burned, "
        f"the discs at {location} do not restore the newest backup. "
        f"Either wait for more data and run '{again}' again, or pass "
        f"--partial to stage it now: {again} --partial"
    )


def _unrecorded_burn_refusal(
    what: str, volumes: list[tuple[str, str]],
) -> str:
    """The clean/abort refusal for burned volumes with no disc record.

    *volumes* is (label, why) per volume, as from
    ``BurnOrchestrator._unrecorded_burned_session_volumes``.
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


def _complete_snapshots(
    snapshot_needs: dict[str, dict[str, frozenset[str]]], held: set[str],
) -> dict[str, set[str]]:
    """Per repo_id, the snapshots whose needed packs are all in *held*."""
    return {
        repo_id: {sid for sid, need in needs.items() if need <= held}
        for repo_id, needs in snapshot_needs.items()
    }


def _snapshot_files(staging_root: Path, repo_id: str) -> list[Path]:
    """The snapshot files of a repository in a volume's staging tree."""
    snaps = staging_root / "metadata" / repo_id / "snapshots"
    if not snaps.is_dir():
        return []
    return sorted(p for p in snaps.iterdir() if p.is_file())


def unfinished_iso_path(iso_path: Path) -> Path:
    """Working name of an ISO that is still being mastered or augmented (#665).

    ``<label>.iso`` becomes ``<label>.unfinished``.  Nothing looks for this
    name: it is renamed to ``<label>.iso`` only once the ISO is finished.
    """
    return iso_path.with_suffix(".unfinished")


def write_on_disc_text(label: str, location: str | None) -> str:
    """What to write by hand on a disc just burned (FUP-01), as ``burn``
    and ``burn-iso`` (#1299) say it: the label is the only link from the
    disc back to the catalog, and an heir picks the disc with the highest
    number by it."""
    where = f"        (location: {location})" if location else ""
    return ("Remove the disc and write on it now, with a soft felt-tip "
            f"marker:\n    {label}{where}")


#: Written into a burn session's staging folder when ``lcsas stage``
#: finished it: every volume staged, or the kept volumes of a stage that
#: stopped part-way made consistent (#813).  Its absence marks a stage
#: that was killed (#862).
SESSION_MANIFEST = "session.json"


def unfinished_stage_refusal(
    session_dir: Path, session_id: str | None,
) -> str | None:
    """Why a burn session's staging folder must not be burned, or None.

    A stage killed hard (SIGKILL, power loss) runs no clean-up.  Killed
    while it hard-linked the packs of a volume, it leaves the volumes
    before it with snapshot files whose packs are on no disc, so
    "latest" on those discs could not be restored (#862).  Such a folder
    has no :data:`SESSION_MANIFEST`: the stage writes it last.  A folder
    that does not exist is not refused here (its ISOs are missing, which
    the burn reports).  *session_id* None (``burn-iso``, which reads no
    catalog) names the session by its folder.
    """
    if not session_dir.is_dir() or (session_dir / SESSION_MANIFEST).is_file():
        return None
    if session_id is None:
        which = f"the burn session in {session_dir}"
        ref = "<session-id>"
        find = " ('lcsas session list' shows its id)"
    else:
        which = f"burn session {session_id}"
        ref = session_id
        find = ""
    return (
        f"The stage of {which} did not finish: its staging folder has no "
        f"{SESSION_MANIFEST}. Its discs could name a snapshot whose packs "
        f"are on no disc. Nothing was burned. Remove the session with "
        f"'lcsas session abort {ref}'{find}, then run 'lcsas stage' "
        f"again."
    )


def unfinished_stage_refusal_for_iso(iso_path: Path) -> str | None:
    """:func:`unfinished_stage_refusal` for an ISO burned on its own
    (``lcsas burn-iso``).

    Only an ISO still in its staging folder can be checked: that folder
    holds the volume's tree (``<label>/volume_info.json``) beside
    ``<label>.iso``.  An ISO copied elsewhere (the portable workflow
    ships ISOs alone) is not refused.
    """
    session_dir = iso_path.resolve().parent
    if not (session_dir / iso_path.stem / "volume_info.json").is_file():
        return None
    return unfinished_stage_refusal(session_dir, None)


@dataclass
class BurnManifest:
    """Describes a prepared burn operation (single volume)."""

    volume_label: str
    volume_uuid: str
    volume_id: int
    media_type: MediaType
    selected_packs: list[Pack]
    total_data_bytes: int
    staging_path: Path
    iso_path: Path | None = None
    # #1322: those of selected_packs that are extra copies: the location
    # has them on another disc too.  total_data_bytes counts them.
    extra_copies: list[Pack] = field(default_factory=list)
    # SHA-256 and byte length of the finished (post-ECC) ISO, recorded on
    # the session volume before the ISO gets its final name (#665).
    iso_sha256: str = ""
    iso_size_bytes: int | None = None


@dataclass
class StageResult:
    """Result of a multi-volume staging operation."""

    session_id: str
    # The media type the volumes were planned on, which the burn session
    # records.  #1312: the last volume may be on a smaller one; each
    # manifest has its volume's own.
    media_type: MediaType
    staging_dir: Path
    manifests: list[BurnManifest] = field(default_factory=list)
    iso_paths: list[Path] = field(default_factory=list)
    # #657: per repository name, the snapshots left off these discs
    # because their packs are not all on discs yet.
    snapshots_left_out: dict[str, list[LeftOutSnapshot]] = field(
        default_factory=dict)
    # #1292: per repository name of snapshots_left_out, the location
    # whose discs alone counted (a stage with a location, for a set it
    # stages): their packs may be on discs elsewhere.
    snapshots_left_out_at: dict[str, str] = field(default_factory=dict)
    # #657: repositories whose snapshots could not be checked (no
    # password_file, or the walk failed); every snapshot was copied.
    # Only with allow_unverified_repo_format, or a retired repository:
    # otherwise stage refuses (#994, #1082).
    snapshots_unchecked: dict[str, str] = field(default_factory=dict)
    # #1191: per repository name, the newest snapshot on these discs and
    # the other sources (folders, computers) backed up within a day of
    # it, which the heir's default restore ("latest") leaves out.
    snapshot_source_gaps: dict[str, SourceGap] = field(default_factory=dict)
    # #701: the last planned volume, left out because it filled less of
    # its pack space than the minimum fill.  When it was the only
    # volume, nothing is staged: session_id is "" and manifests is empty.
    underfilled: UnderfilledVolume | None = None
    # #1322: the extra copies on the last volume, None when it has none.
    extra_copies: ExtraCopies | None = None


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
    """What an abort of a burn session would do (:meth:`BurnOrchestrator.abort_plan`)."""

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
    from lcsas.burn.next_step import plan_burn
    from lcsas.config.restage import restage_command

    parts = []
    for case in half_burned(conn, volume_ids):
        waiting, burned = ", ".join(case.waiting), ", ".join(case.burned)
        one = len(case.waiting) == 1
        have = ("has a disc" if len(case.burned) == 1 else "have discs")
        if plan_burn(conn, case.session_id, case.location).refused:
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
                f"'{restage_command(case.location)}' and burn the volume "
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
            f"'{restage_command(case.location)}' and burn the volume it "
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
    from lcsas.config.restage import next_stage_command, restage_command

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
    stage = (" and ".join(f"'{restage_command(place)}'" for place in places)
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


class BurnOrchestrator:
    """Orchestrates the full burn pipeline: delta → binpack → stage → ISO → burn.

    All external dependencies are injected via the constructor, enabling
    complete mock-based testing.
    """

    def __init__(
        self,
        config: LCSASConfig,
        conn: sqlite3.Connection,
        xorriso: XorrisoRunner,
        dvdisaster: DVDisasterRunner,
        device_reader: Callable[[str, int], str] = read_device_sha256,
        allow_escrow_drift: bool = False,
        prompt: OperatorPrompt | None = None,
        allow_low_redundancy: bool = False,
        allow_no_password_hint: bool = False,
        tool_preflight: ToolPreflight | None = None,
    ) -> None:
        self._config = config
        self._conn = conn
        # #657: set by stage() for the session being staged.
        self._snapshot_allow: dict[str, set[str]] | None = None
        # #1317: set by the #657 walk: each walked repository's snapshot
        # times, by snapshot ID; and, for a stage with a location, what
        # the list on this session's discs leaves out of each backup set
        # staged for it (newer than every backup listed), with that
        # location.  Every disc of the session says so.
        self._snapshot_times: dict[str, dict[str, str]] = {}
        self._left_off: dict[str, tuple[NewerLeftOff, str]] = {}
        # #1177: set by stage(): each mirror's index file names, taken
        # just before the snapshot check.  Only these index files are
        # copied onto the discs, and all of them must be.  None: the
        # whole index/ is copied (a volume staged outside stage()).
        self._checked_index: dict[str, frozenset[str]] | None = None
        # #1231: set by stage(): the pack IDs each repository's index
        # lists (from the #657 walk; a repository it did not walk has
        # none), and each pack of the burn session with its planned
        # labels.  Each disc's LCSAS_PACKS.txt is made from them
        # (_pack_lists).
        self._index_packs: dict[str, frozenset[str]] = {}
        self._session_packs: dict[str, tuple[Pack, list[str]]] | None = None
        # #1292: set by stage() for a stage with a location
        # (--collection, --for-location): for the backup sets it stages
        # (_located_repos), the #657 snapshot filter, the #946 gap check
        # and the pack lists count only the packs held at that location.
        # None: held anywhere, as before.  See _location_of.
        self._held_location: str | None = None
        self._located_repos: frozenset[str] = frozenset()
        self._xorriso = xorriso
        self._dvdisaster = dvdisaster
        # FUP-01: injectable owner-interaction seam.  Defaults to the
        # TTY-backed console prompt; unit tests pass a recording fake and
        # `burn_session(interactive=False)` swaps in a no-op.
        self._prompt = prompt or ConsoleOperatorPrompt()
        # Injected for testability (BURN-04), matching the protocol-
        # injection pattern used for xorriso/dvdisaster: reads N bytes
        # from a device and returns the hex SHA-256.
        self._device_reader = device_reader
        # The VERIFY_PASS the last post-burn read-back wrote, which the
        # disc it recorded then names (#1183; _verify_burned_disc).
        self._check_event_id: int | None = None
        # KEY-08 escape hatch: skip the split drift abort (logged as a
        # volume event on each staged volume).  For multi-config edge cases.
        self._allow_escrow_drift = allow_escrow_drift
        # #674 escape hatch: stage a volume whose RS03 redundancy is below
        # MIN_EFFECTIVE_REDUNDANCY_PCT (recorded as a volume event).
        self._allow_low_redundancy = allow_low_redundancy
        # #960: the owner staged with no password hint on purpose; each
        # volume records it (the CLI refuses otherwise).
        self._allow_no_password_hint = allow_no_password_hint
        # #731/#969: the tool version check stage() runs first.  Looked
        # up when the orchestrator is made, not bound as a default value,
        # so the check the module holds then is the one used.
        self._tool_preflight: ToolPreflight = (
            tool_preflight if tool_preflight is not None
            else tool_versions.check_tool_versions
        )

    def _stage_single_volume(
        self,
        selected_packs: list[Pack],
        total_bytes: int,
        media_type: MediaType,
        vol_label: str,
        vol_uuid: str,
        staging_root: Path,
        iso_output: Path,
        session_id: str,
        burn_session_position: tuple[int, int],
        location: str | None = None,
        reserve_through: int = 0,
        extra_copies: Sequence[Pack] = (),
    ) -> BurnManifest:
        """Build staging dir, register volume, inject metadata, create the ISO.

        One volume of :meth:`stage`.  Returns a :class:`BurnManifest`
        describing the result.

        ECC is applied automatically whenever the media type carries
        non-zero ECC overhead (i.e. all production media).
        Test media (``TEST_TINY``, 0% overhead) is implicitly skipped — see
        ``MediaType.ecc_overhead_pct`` in ``src/lcsas/config/media.py``.

        Args:
            selected_packs: Packs to include on this volume.
            total_bytes: Sum of pack sizes.
            media_type: Target media.
            vol_label: Generated volume label.
            vol_uuid: Generated volume UUID.
            staging_root: Directory to stage files into.
            iso_output: Create the ISO at this path (+ ECC for production
                media).
            session_id: Link the volume into session_volumes in the SAME
                transaction that creates it, so no crash can leave a
                volume row invisible to ``burn_session``.
            burn_session_position: ``(N, M)``: this is volume N of the M
                volumes ``stage`` builds in one burn session; printed in
                the disc's VOLUME_INFO.txt.
            reserve_through: The last label number of the burn session
                (#957); the label mark is raised to it with this volume.
            extra_copies: #1322: packs that fill the volume, which the
                location has on another disc too.  One that cannot be
                staged is left out with a warning, never a failure; the
                others are packs of the volume like any other.

        Returns:
            BurnManifest describing the staged volume.
        """
        # 1. Build staging directory
        builder = StagingBuilder(staging_root)
        builder.initialize()

        join = self._join()
        mirror_paths = self._get_mirror_paths(join)
        # Group packs by repository so we look for each pack only in its own
        # mirror.  This avoids MissingPacksError when multiple repositories
        # share a volume.
        packs_by_repo: dict[str, list[Pack]] = {}
        for p in selected_packs:
            packs_by_repo.setdefault(p.repo_id, []).append(p)

        # KEY-08: refuse to stage if disc share-instructions would drift from
        # the recorded split.  Runs BEFORE any catalog write or card render so
        # an abort leaves no wrong-instruction disc behind.  Every active
        # repository, packs on this volume or not (#1157): every disc
        # carries each one's marker and pages.
        drift_msg = self._escrow_preflight()

        done = 0
        for repo_id, repo_packs in packs_by_repo.items():
            mirror_path = mirror_paths.get(repo_id)
            data_dir = mirror_path / "data" if mirror_path is not None else None
            if data_dir is None or not data_dir.is_dir():
                # Fail loud BEFORE any catalog write: a silent skip here
                # would link packs to a volume that physically lacks them.
                raise MirrorUnavailableError(
                    repo_id, mirror_path, [p.sha256[:12] for p in repo_packs],
                )
            try:
                builder.stage_packs(
                    repo_packs, data_dir, done_before=done,
                    volume_total=len(selected_packs) + len(extra_copies))
            except CorruptPacksError as exc:
                # #1299: name the discs that hold a good copy.
                from lcsas.db.repos import get_repo
                from lcsas.packs.mirror_damage import (
                    CorruptMirrorPacksError,
                    discs_holding,
                )
                raise CorruptMirrorPacksError(
                    get_repo(self._conn, repo_id).name, exc.corrupt,
                    discs_holding(self._conn, [sha for sha, _ in exc.corrupt]),
                ) from exc
            done += len(repo_packs)

        # #1322: the extra copies, then on the volume like its new packs.
        extras = self._stage_extra_copies(
            builder, extra_copies, mirror_paths, done, vol_label)
        if extras:
            selected_packs = [*selected_packs, *extras]
            total_bytes += sum(p.size_bytes for p in extras)

        # Post-stage invariant: every selected pack must be present in the
        # staging tree before anything is written to the catalog.
        builder.assert_staged_complete(selected_packs)

        # KEY-08, #1160 fork 1: the disc text states each set's stated
        # split (the record, on a catalog that can record splits), so it
        # reflects the split that was actually performed and says what
        # the backup set markers (rc6 C1) say.  #587: each repository's
        # own split, so a mixed archive (split + single passwords) prints
        # both right.
        config_names = join.config_names()
        states = password_states(self._conn, self._config, join)
        markers = repo_markers(
            self._conn, mirror_paths,
            config=self._config, config_names=config_names,
        )
        # #1317: a set whose list on this disc leaves out newer backups
        # says so in its marker, where the restore scripts read it with
        # no password.  No entry (the usual case): the marker is byte
        # for byte what it was.
        for repo_id, (note, _location) in self._left_off.items():
            if repo_id in markers:
                markers[repo_id] = dataclasses.replace(
                    markers[repo_id], left_off=note.count,
                    left_off_newest=note.newest)

        # 2. Inject repository metadata — strict for every active
        #    repository (Q6: every disc describes each one; stage()
        #    refused an unreadable mirror before any side effect) and for
        #    those with packs on this volume — and each repository's
        #    metadata/<repo_id>/LCSAS_BACKUP_SET.txt.
        injector = HolographicInjector(staging_root)
        required_repos = set(packs_by_repo) | self._active_repo_ids()
        injector.inject_metadata(
            mirror_paths,
            required_repos=required_repos,
            markers=markers,
            snapshot_allow=self._snapshot_allow,
            index_allow=self._checked_index,
        )
        # #1177: the copy must hold every index file the snapshot check
        # read.  One that is gone was deleted by a prune, which wrote
        # the index again for packs that may be on no disc.  Before any
        # catalog write, as the mirror checks above.
        if self._checked_index is not None:
            check_index_kept(
                staging_root, self._checked_index,
                {r.repo_id: r.name for r in list_repos(self._conn)},
                vol_label,
            )
        # #1231: each set's pack list, which the data disc check below
        # requires.  Written before the volume is registered: the labels
        # of this session's volumes are the planned ones.  complete=yes
        # for the sets whose index the #657 walk read: their snapshots
        # on this disc need only listed packs.
        injector.write_pack_lists(
            self._pack_lists(mirror_paths, selected_packs, vol_label),
            complete=set(self._index_packs),
        )

        # 3. Register volume in the catalog (atomic transaction)
        volume = create_volume(
            self._conn,
            label=vol_label,
            uuid=vol_uuid,
            media_type=media_type.name,
            capacity_bytes=media_type.capacity_bytes,
            # #642/#643: the location the volume is staged FOR (stage
            # --for-location), else the configured default.  It is the
            # volume's intended first location; where its discs really
            # are lives in volume_copies.
            location=location or self._config.default_location,
            status="STAGING",
            commit=False,
        )
        # #676: remember the label number in the same transaction, so it
        # is never issued again even if this volume is later deleted.
        # #957: with the session's last number, before this volume's disc
        # catalog is copied.
        issued = label_seq(vol_label)
        if issued is not None:
            raise_label_high_water(self._conn, max(issued, reserve_through))

        pack_ids = [p.pack_id for p in selected_packs]
        bulk_link_packs(self._conn, volume.volume_id, pack_ids, commit=False)
        update_used_bytes(self._conn, volume.volume_id, total_bytes, commit=False)
        if drift_msg is not None:
            # Escape hatch was used: audit that this disc was staged despite
            # split drift, in the same transaction as the volume row.
            add_event(
                self._conn,
                volume.volume_id,
                "NOTE",
                detail=f"split drift override: {drift_msg}",
                commit=False,
            )
        if self._allow_no_password_hint:
            from lcsas.config.owner_text import OwnerText
            if not OwnerText.of(self._config).password_hints:
                add_event(
                    self._conn,
                    volume.volume_id,
                    "NOTE",
                    detail=("#960 no password hint: staged with "
                            "--allow-no-password-hint; the disc says no "
                            "hint was given"),
                    commit=False,
                )
        # Same transaction as the volume row: a volume can never exist
        # outside session_volumes (the ISO hash is filled in later via
        # update_session_volume_iso once the ISO has been mastered).
        add_session_volume(
            self._conn,
            session_id=session_id,
            volume_id=volume.volume_id,
            iso_path=str(iso_output),
            iso_sha256="",
            commit=False,
        )
        self._conn.commit()

        # Steps 4-7 run AFTER the volume + volume_packs commit.  Any failure
        # past this point (catalog injection, xorriso, dvdisaster, size
        # checks, Ctrl-C) must compensate by deleting the committed volume:
        # otherwise its packs stay falsely "archived" on a phantom STAGING
        # volume that will never become a disc, and `lcsas stage` skips
        # them forever.  BaseException so KeyboardInterrupt during a
        # multi-minute dvdisaster run also compensates.  The staging tree
        # is left on disk for diagnosis (abort/clean removes it).
        try:
            # 4. Inject the disc catalog AFTER the catalog commit: an
            #    online backup of this connection's catalog (#812), so it
            #    holds this volume even while another process reads the
            #    master catalog.
            try:
                injector.inject_catalog(self._conn)
            except Exception as exc:
                _logger.error(
                    "Catalog injection into the staging area failed; rolling "
                    "back volume registration for %s: %s",
                    vol_label, exc,
                )
                raise RuntimeError(
                    f"Failed to inject catalog into the staging area for volume "
                    f"{vol_label}. Volume registration has been rolled back."
                ) from exc

            # 5. Write volume info files
            vol = get_volume_by_id(self._conn, volume.volume_id)
            # #959: name each retired backup set and its last disc.
            # #1020: this volume is still STAGING, but the location it
            # is staged for counts among the locations that keep discs.
            from lcsas.db.repos import retired_backup_sets
            retired = retired_backup_sets(
                self._conn, also_locations=(location,) if location else ())
            injector.write_volume_info(
                vol, packs=selected_packs,
                burn_session_position=burn_session_position,
                repo_names={rid: m.name for rid, m in markers.items()},
                retired=retired,
                # #1317: and in the disc's own pages, for a person.
                left_off=[
                    LeftOffNote(
                        repo_id=rid, name=markers[rid].name,
                        count=note.count, newest=note.newest,
                        location=where)
                    for rid, (note, where) in self._left_off.items()
                    if rid in markers
                ],
            )
            # #992: the same sets by id, for the restore scripts.
            injector.write_retired_sets(retired)
            injector.write_restore_instructions()
            injector.write_standalone_restorer()
            # #1001: the share combiner, on every disc (test media too:
            # the disc's pages name it).
            injector.write_share_combiner()
            if not media_type.is_test:
                injector.write_lcsas_source()
            # #1184, #1185: the backup sets these pages list are the
            # config join's (a table placed on an active catalog
            # repository), never the raw lcsas.toml tables: a table never
            # registered with 'repo add' is on no disc, and a retired
            # repository's kept table is named only among the retired.
            sets_config = join.heir_config(self._config)
            injector.write_start_here(sets_config, states, retired=retired)
            injector.write_key_info(sets_config, states)
            # #1293: this volume's own media type (a collection's may
            # differ from [defaults]'s), as VOLUME_INFO.txt says it.
            injector.write_config_summary(sets_config, states=states,
                                          media_type=media_type)
            injector.write_disc_care(media_type=media_type)
            # #969: the staged tree is checked against the stated list
            # of what a data disc carries before it is mastered.
            incomplete = missing_data_disc_contents(
                staging_root, required_repos, test_media=media_type.is_test)
            if incomplete:
                raise StagingError(
                    f"The staged tree of {vol_label} is not a whole data "
                    "disc: " + "; ".join(incomplete) + ". Nothing was "
                    "mastered; the volume was not created.")

            # 6-8. Master the ISO, apply ECC, record its hash, give it
            # its final name.
            iso_sha256, iso_size_bytes = self._master_volume(
                staging_root, iso_output, vol_label, volume.volume_id,
                media_type, session_id,
            )
        except BaseException:
            self._conn.rollback()  # drop any uncommitted partial state
            # Removes volume_packs links and the session_volumes row too,
            # so the packs reappear in get_unarchived_packs().
            VolumeLifecycle(self._conn).stage_failed(volume.volume_id)
            # The unfinished ISO is never burnable; free its space.
            with contextlib.suppress(OSError):
                unfinished_iso_path(iso_output).unlink(missing_ok=True)
            raise

        return BurnManifest(
            volume_label=vol_label,
            volume_uuid=vol_uuid,
            volume_id=volume.volume_id,
            media_type=media_type,
            selected_packs=selected_packs,
            total_data_bytes=total_bytes,
            staging_path=staging_root,
            iso_path=iso_output,
            extra_copies=extras,
            iso_sha256=iso_sha256,
            iso_size_bytes=iso_size_bytes,
        )

    def _stage_extra_copies(
        self,
        builder: StagingBuilder,
        extras: Sequence[Pack],
        mirror_paths: Mapping[str, Path],
        done: int,
        vol_label: str,
    ) -> list[Pack]:
        """#1322: put the extra copies *extras* into the staging tree of
        *vol_label*, after its *done* new packs, and return those that
        are there.

        An extra copy never fails the stage: the location has the pack on
        a disc already.  One whose file is damaged (its content is read
        and checked here, as every pack's is), gone or unreadable is left
        off the volume, and the warning names it with the discs that hold
        a good copy.
        """
        from lcsas.packs.mirror_damage import discs_holding

        total = done + len(extras)
        staged: list[Pack] = []
        failed: list[Pack] = []
        for i, pack in enumerate(extras):
            data_dir = mirror_paths[pack.repo_id] / "data"
            try:
                builder.stage_packs([pack], data_dir, done_before=done + i,
                                    volume_total=total)
            except (CorruptPacksError, MissingPacksError, OSError) as exc:
                _logger.debug("Extra copy of %s not staged: %s",
                              pack.sha256, exc)
                # A copy cut short must not stay in the tree.
                builder.discard_pack(pack)
                failed.append(pack)
            else:
                staged.append(pack)
        if failed:
            holding = discs_holding(self._conn, [p.sha256 for p in failed])
            _logger.warning(
                "WARNING: %d pack file(s) in the mirror are damaged or "
                "could not be copied, so %s gets no extra copy of them. Its new "
                "packs are not affected, and the stage goes on. Check the "
                "mirror with 'rustic check --read-data', and copy each file "
                "back from a disc that holds the pack:\n%s",
                len(failed), vol_label,
                "\n".join(
                    f"  {mirror_paths[p.repo_id]}/data/{p.sha256[:2]}/"
                    f"{p.sha256} (on "
                    f"{', '.join(holding[p.sha256]) or 'the discs of this stage'})"
                    for p in failed),
            )
        return staged

    def _master_volume(
        self,
        staging_root: Path,
        iso_output: Path,
        vol_label: str,
        volume_id: int,
        media_type: MediaType,
        session_id: str,
    ) -> tuple[str, int]:
        """Master a volume's staging tree into its ISO (steps 6-8 of
        :meth:`_stage_single_volume`; also :meth:`_refinalise_kept`).

        Checks the tree's size, masters it under the working name, pads a
        thin part-filled ISO up an RS03 rung (#732) and applies RS03 on ECC
        media (checking it is there, #1098), checks the ISO's size,
        checks that every pack inside it still hashes to its ID (#1098),
        records its hash and length on the session volume, then gives it
        its final name.
        Returns ``(sha256, size)``.  The caller cleans up on failure.
        """
        # 6. Create ISO + ECC
        # Pre-flight: verify staging dir fits in the target media.
        estimated_bytes = dir_size_bytes(staging_root)
        # #674: the content must leave the medium's ECC share free.
        # Packs are planned against usable_bytes minus the measured
        # metadata reserve (#811), so this is a last check.  Checked
        # before mastering.
        if (estimated_bytes > media_type.usable_bytes
                and not self._allow_low_redundancy):
            raise LowRedundancyError(
                f"Staging directory for {vol_label} is "
                f"{estimated_bytes:,} bytes, more than the "
                f"{media_type.usable_bytes:,} usable bytes of "
                f"{media_type.name} (its capacity less the "
                f"{media_type.ecc_overhead_pct}% kept for error "
                f"correction). The disc metadata is larger than "
                f"measured.",
                recovery_hint=(
                    "Raise metadata_reserve_mb in lcsas.toml and "
                    "stage again, or pass --allow-low-redundancy "
                    "to stage it anyway (NOT recommended)."
                ),
            )
        if estimated_bytes > media_type.capacity_bytes:
            raise InputError(
                f"Staging directory for {vol_label} is too large: "
                f"{estimated_bytes:,} bytes > {media_type.capacity_bytes:,} bytes "
                f"capacity ({media_type.name}). Reduce pack count or use larger media."
            )
        # #665: master and augment under a working name.  The ISO
        # gets its final name <label>.iso only once ECC and the
        # size check have passed and its hash is recorded, so a
        # stage killed part-way (SIGTERM, power loss) never leaves
        # a finished-looking ISO without RS03 data.
        work_iso = unfinished_iso_path(iso_output)
        self._xorriso.create_iso(
            staging_root, work_iso, vol_label,
            expected_bytes=estimated_bytes,
        )

        if media_type.ecc_overhead_pct > 0:
            self._pad_for_rs03(
                staging_root, work_iso, vol_label, volume_id, media_type,
            )
            self._check_redundancy(
                work_iso, vol_label, volume_id,
            )
            # After any #732 padding: the image dvdisaster augments.
            data_bytes = work_iso.stat().st_size
            self._dvdisaster.augment_iso(
                work_iso, self._config.default_ecc_redundancy_pct,
            )
            self._check_ecc_added(work_iso, data_bytes, vol_label)

        # 7. Validate ISO size against media capacity  [O4]
        if not work_iso.exists():
            raise FileNotFoundError(
                f"ISO not created by xorriso: {work_iso}. "
                f"Check xorriso output for errors."
            )
        iso_size = work_iso.stat().st_size
        if iso_size > media_type.capacity_bytes:
            raise InputError(
                f"ISO {iso_output.name} is {iso_size:,} bytes, exceeds "
                f"{media_type.name} capacity of "
                f"{media_type.capacity_bytes:,} bytes"
            )

        # 8. Record the hash and length, THEN give the ISO its
        # final name: a <label>.iso on disk always has its hash
        # on record (an empty hash means staging never finished).
        # The length is what device read-back verification hashes
        # against once the ISO itself is cleaned up (BURN-04).
        # #1098: the same read hashes every pack file inside the
        # image, which must still hash to its pack ID.  First the image
        # and its name go to the disk, as session.json does: after a
        # power cut a session must never look ready to burn with an ISO
        # whose recorded hash its bytes do not have.
        fsync_file(work_iso)
        fsync_dir(work_iso.parent)
        pack_extents = self._iso_pack_extents(work_iso, vol_label, volume_id)
        iso_sha256, pack_hashes = hash_image_and_extents(
            work_iso, pack_extents or {},
        )
        if pack_extents is not None:
            check_pack_hashes(vol_label, pack_hashes)
        update_session_volume_iso(
            self._conn,
            session_id=session_id,
            volume_id=volume_id,
            iso_path=str(iso_output),
            iso_sha256=iso_sha256,
            iso_size_bytes=iso_size,
        )
        os.replace(work_iso, iso_output)
        fsync_dir(iso_output.parent)
        return iso_sha256, iso_size

    def _check_ecc_added(
        self, iso: Path, data_bytes: int, vol_label: str,
    ) -> None:
        """Refuse an ISO the ECC runner did not really augment (#1098).

        :func:`~lcsas.burn.iso_checks.check_rs03_augmented`: the exact
        RS03 size and the ECC header after the data.  Real runners only:
        an injected fake writes no RS03 data.
        """
        from lcsas.utils.subprocess import SubprocessRunnerBase

        if isinstance(self._dvdisaster, SubprocessRunnerBase):
            check_rs03_augmented(iso, data_bytes, vol_label)

    def _iso_pack_extents(
        self, iso: Path, vol_label: str, volume_id: int,
    ) -> dict[str, Sequence[tuple[int, int]]] | None:
        """Where each of the volume's packs lies inside its ISO (#1098).

        Staged packs are hardlinks to the live mirror, so a pack can
        change between ``stage_packs``' hash and xorriso's read; the
        caller hashes these extents out of the finished image.  Every
        pack linked to the volume must be in the image
        (:class:`~lcsas.burn.iso_checks.IsoPackError` otherwise).  None
        for an injected fake runner, which masters no real ISO (as
        :func:`~lcsas.burn.tool_versions.check_tool_versions` checks only
        real runners).
        """
        if not isinstance(self._xorriso, SubprocessXorrisoRunner):
            return None
        pack_ids = [
            str(r[0]) for r in self._conn.execute(
                "SELECT p.sha256 FROM volume_packs vp JOIN packs p "
                "USING (pack_id) WHERE vp.volume_id = ?", (volume_id,),
            )
        ]
        return pack_extents_in_iso(
            self._xorriso.file_extents(iso, "/data"), pack_ids, vol_label,
        )

    def _pad_for_rs03(
        self, staging_root: Path, iso: Path, vol_label: str,
        volume_id: int, media_type: MediaType,
    ) -> None:
        """Pad a part-filled ISO so its RS03 parity clears the floor (#732).

        An ISO just under a lower rung of dvdisaster's ladder (say 4.5 GB
        on a BD25 volume) would get only a few percent of parity.  Master
        it again with enough zero padding inside the ISO volume that
        dvdisaster moves it up a rung, where the parity is large.  Nothing
        changes when the ISO already clears the floor, or when no rung
        that fits the medium would (then _check_redundancy decides).
        """
        iso_size = iso.stat().st_size
        if iso_size <= 0:
            return
        try:
            target = rs03_pad_target_bytes(iso_size, media_type.capacity_bytes)
        except ValueError:
            return  # too large for any medium: augment_iso reports it
        if target is None or target <= iso_size:
            return
        self._xorriso.create_iso(
            staging_root, iso, vol_label, expected_bytes=target,
            padding_bytes=target - iso_size + XORRISO_DEFAULT_PADDING_BYTES,
        )
        padded = iso.stat().st_size
        if padded < target:
            raise RuntimeError(
                f"Padding the ISO of {vol_label} for RS03 left it at "
                f"{padded:,} bytes, short of the {target:,} needed."
            )
        detail = (
            f"ISO padded from {iso_size:,} to {padded:,} bytes so RS03 "
            f"parity is {rs03_redundancy_pct(padded):.0f}%, not "
            f"{rs03_redundancy_pct(iso_size):.1f}% (#732)"
        )
        _logger.info("Volume %s: %s.", vol_label, detail)
        add_event(self._conn, volume_id, "NOTE", detail=detail)

    def _check_redundancy(
        self, iso: Path, vol_label: str, volume_id: int,
    ) -> None:
        """Refuse an ISO whose RS03 redundancy would be thin (#674).

        RS03 pads the image to the smallest fitting medium and the padding
        is the parity, so the redundancy is known before dvdisaster runs.
        Below MIN_EFFECTIVE_REDUNDANCY_PCT the stage fails, unless
        ``allow_low_redundancy`` is set: then the percentage is recorded
        as a NOTE event on the volume.
        """
        iso_size = iso.stat().st_size
        if iso_size <= 0:
            return
        try:
            padded = smallest_fitting_medium_bytes(iso_size)
        except ValueError:
            return  # too large for any medium: augment_iso reports it
        pct = (padded - iso_size) / iso_size * 100
        if pct >= MIN_EFFECTIVE_REDUNDANCY_PCT:
            return
        detail = (
            f"RS03 effective redundancy {pct:.1f}% is below the "
            f"{MIN_EFFECTIVE_REDUNDANCY_PCT:.0f}% floor (ISO {iso_size:,} "
            f"bytes, padded to {padded:,})"
        )
        if not self._allow_low_redundancy:
            raise LowRedundancyError(
                f"Volume {vol_label}: {detail}. This disc would have thin "
                f"protection against bit-rot.",
                recovery_hint=(
                    "Stage fewer packs per volume or use a larger medium. "
                    "Pass --allow-low-redundancy to stage it anyway (NOT "
                    "recommended); the percentage is recorded on the volume."
                ),
            )
        _logger.warning("Volume %s: %s. Staging anyway "
                        "(--allow-low-redundancy).", vol_label, detail)
        add_event(
            self._conn, volume_id, "NOTE",
            detail=f"{detail}; staged with --allow-low-redundancy",
        )

    def _format_preflight(self, repo_ids: list[str]) -> None:
        """Prove every participating repository is readable by the pinned readers.

        FMT-03: before any ISO is mastered, decode-prove each repository with
        the tier-3 Python reader's :class:`Repository` (config version
        1-2 + index + one blob).  A repository whose live rustic has outrun
        the pinned recovery readers (e.g. a future v3 format) is refused here,
        so no disc that no shipped reader can open is ever burned.

        A repository with no ``password_file`` configured cannot be
        decode-proven; it is refused unless ``allow_unverified_repo_format``
        is set.  The catalog's repository is matched to its
        ``RepositoryConfig`` by the config join (:meth:`_join`): the
        catalog ``name`` may be title-cased / differ from the config key.
        """
        from lcsas.burn.format_preflight import (
            FormatDriftError,
            check_repo_recoverable,
        )
        from lcsas.db.repos import get_repo

        join = self._join()
        for repo_id in sorted(set(repo_ids)):
            repo = get_repo(self._conn, repo_id)
            repo_cfg = join.table(repo_id)
            password_file = repo_cfg.password_file if repo_cfg else None

            if password_file is None:
                from lcsas.config.mirrors import missing_repo_table
                gap = missing_repo_table(join, repo)
                msg = (
                    f"Repository '{repo.name}': no password_file configured — cannot "
                    f"prove discs will be restorable by the pinned recovery "
                    f"readers."
                )
                if self._config.allow_unverified_repo_format:
                    _logger.warning(
                        "%s Burning anyway (allow_unverified_repo_format=true) "
                        "— NOT recommended.", msg,
                    )
                    continue
                assert gap is not None
                raise FormatDriftError(
                    f"{msg} {gap.what()}. {gap.fix()}\nNothing was staged."
                )

            from lcsas.config.mirrors import mirror_path
            mirror = mirror_path(join, repo)
            if mirror is None:
                raise MirrorUnavailableError(
                    repo_id, None, [],
                    detail="neither the config nor the catalog places it",
                )
            check_repo_recoverable(mirror, password_file)

    def _join(self, *, name_key_files: bool = False) -> TableJoin:
        """The config join of this config and catalog, as they are now
        (:class:`lcsas.config.table_join.TableJoin`): the one answer to
        which ``[repos.<name>]`` table each catalog repository has.  It
        may resolve mirror paths (``Reads.PATHS``).

        With *name_key_files* it also lists ``keys/`` of each table
        placed by its name, within one time bound (#427), and refuses a
        table whose mirror holds another repository's key file (rule (b)
        of the join, #1167): :meth:`check_active_mirrors` only, the
        stage's first check.  Each such join lists every one of those
        ``keys/`` once, within its own bound; ``lcsas stage`` makes it
        twice (before its pack sync, which makes its own, and in
        :meth:`stage`), the other joins of a stage none."""
        if not name_key_files:
            return TableJoin.of(self._conn, self._config, reads=Reads.PATHS)
        from lcsas.utils.fs import MIRROR_PROBE_TIMEOUT_S

        return TableJoin.of(self._conn, self._config, reads=Reads.PATHS,
                            name_key_files=MIRROR_PROBE_TIMEOUT_S)

    def _get_mirror_paths(
        self, join: TableJoin | None = None,
    ) -> dict[str, Path]:
        """Every catalog repository's mirror, by repo_id (#958): its
        table's ``mirror_path`` first, then the catalog's
        (:func:`lcsas.config.mirrors.mirror_paths`), on *join* (a new
        :meth:`_join` when None)."""
        from lcsas.config.mirrors import mirror_paths

        join = join if join is not None else self._join()
        paths = mirror_paths(join)

        # Fallback: if no repositories in the catalog, use mirror_base_path
        # as "default"
        if not paths and not join.repositories:
            paths["default"] = self._config.mirror_base_path

        return paths

    def _active_repo_ids(self) -> set[str]:
        """Every catalog repository that is not retired (Q6)."""
        from lcsas.db.repos import REPO_STATUS_RETIRED

        return {r.repo_id for r in list_repos(self._conn)
                if r.status != REPO_STATUS_RETIRED}

    def receipts_dir(self) -> Path:
        """``<catalog folder>/receipts``: where a burn keeps its durable
        receipts and ``stage`` reads them (#1180).  The folder of the
        catalog file this orchestrator has open, as ``catalog
        import-receipts`` keeps its copies beside the catalog it opened
        (``--catalog`` wins over the config); the config's catalog path
        for a catalog that is not a file."""
        from lcsas.db.backup import catalog_file

        db_file = catalog_file(self._conn) or Path(self._config.db_path)
        return db_file.parent / "receipts"

    def refuse_catalog_behind_receipts(self) -> None:
        """Refuse a stage on a catalog older than discs burned from it
        (:func:`lcsas.db.label_mark.refuse_catalog_behind_receipts`,
        #1180).  :meth:`stage` runs it first; ``lcsas stage`` and
        ``consolidate --execute`` run it before they scan or ask."""
        refuse_catalog_behind_receipts(self._conn, self.receipts_dir())

    def check_active_mirrors(self, command: str = "stage") -> None:
        """Owner decision Q6 (rc14): refuse the stage when the mirror of
        an active repository cannot be read.

        #1200: it also refuses a ``password_file`` kept inside a mirror
        (:func:`lcsas.config.settings.refuse_password_files_in_mirrors`,
        a :class:`~lcsas.exceptions.ConfigError` naming *command*): the
        stage copies from every mirror onto every disc.

        Every disc carries every active repository's metadata, whatever
        ``--repo``, ``--for-location`` or the collection selects, so every
        active repository is checked, not only those with packs to stage.
        A retired repository is exempt: a stage never burns it again
        (#1020), and its mirror may be gone.  Raises
        :class:`UnreadableMirrorError` before any side effect.

        First, owner decision 4 (#1160): a ``[repos.<name>]`` table the
        config join refuses stops the stage, naming every refused table
        (:class:`lcsas.config.table_join.RefusedTablesError`): which
        repository's metadata its mirror holds would be a guess.  That
        join applies rule (b) too (#1167): a table placed by its name
        whose mirror holds another repository's key file is refused, as
        ``lcsas scan`` refuses it, before the stage registers that
        repository's packs, records its key id or writes its metadata
        as the table's.  The later joins of the stage then place every
        table as this one does.  It also refuses a table whose name is
        another catalog repository's, as ``config check`` reports it
        (#1186, #1287): the discs would name two backup sets alike.

        #1299: a mirror made again at the same path, so that it holds
        another repository, is refused too
        (:mod:`lcsas.packs.recreated_mirror`).
        """
        from lcsas.config.mirrors import mirror_path
        from lcsas.config.settings import refuse_password_files_in_mirrors
        from lcsas.db.repos import REPO_STATUS_RETIRED

        refuse_password_files_in_mirrors(self._config, command)
        join = self._join(name_key_files=True)
        join.refuse_any("Nothing was staged.")
        for repo in sorted(join.repositories, key=lambda r: r.name):
            if repo.status == REPO_STATUS_RETIRED:
                continue
            mirror = mirror_path(join, repo)
            problem = (None if mirror is None
                       else mirror_metadata_problem(mirror))
            if mirror is None or problem is not None:
                raise UnreadableMirrorError(_unreadable_mirror_message(
                    repo.name, mirror, problem or "",
                    join.table(repo.repo_id),
                ))
            # #1299: a new repository at the same path is not this one.
            cfg = join.table(repo.repo_id)
            from lcsas.config.settings import collections_listing

            recreated = recreated_mirror_text(
                self._conn, repo, mirror, cfg.name if cfg else None,
                join.ref(repo.repo_id),
                collections_listing(self._config, cfg.name) if cfg else ())
            if recreated is not None:
                raise RecreatedMirrorError(f"{recreated} Nothing was staged.")

    def _escrow_preflight(self) -> str | None:
        """Abort the burn if config split/K/N drifts from the record.

        Returns the drift message when ``allow_escrow_drift`` suppresses the
        abort (so callers can log it as a volume event), else None.  Raises
        :class:`SplitDriftError` on drift unless the escape hatch is set.
        Checks every active catalog repository, whether or not the stage
        has packs of it (#1157): every disc carries each active
        repository's marker and pages, so a quiet repository's drift
        would reach the disc too.  A retired repository never refuses.
        """
        drift = password_states(
            self._conn, self._config, self._join(),
        ).first_drift()
        if drift is None:
            return None
        message = drift.text
        if self._allow_escrow_drift:
            _logger.warning("%s (proceeding: --allow-split-drift)", message)
            return message
        raise SplitDriftError(message)

    def _password_change_preflight(self) -> dict[str, str]:
        """#956: notice a repository password changed since it was recorded.

        Every repository whose ``keys/`` go on the discs is checked
        (every disc carries every repository's metadata, so a password
        change needs no new packs to matter), with
        :meth:`lcsas.db.password_state.PasswordStates.password_changes`.
        For each one it lists:

        - a split is recorded: raise :class:`PasswordChangedAfterSplitError`
          (the cards rebuild a password that does not open new discs);
        - no split: warn, and return ``{repo_id: current key file}`` for
          :meth:`stage` to record once the stage passes its checks.
        """
        changes = password_states(
            self._conn, self._config, self._join(), keys="carried",
        ).password_changes()
        refusals = [c.split_text() for c in changes if c.split_on is not None]
        updates: dict[str, str] = {}
        for change in changes:
            if change.split_on is not None:
                continue
            _logger.warning(
                "The password of '%s' changed since it was registered: "
                "password cards and hints made before the change name the "
                "old one. If you have not made new ones since the change, "
                "make them now (lcsas password card --repo %s). %s",
                change.name, change.name, KEEP_OLD_PASSWORD,
            )
            updates[change.repo_id] = change.key
        if refusals:
            raise PasswordChangedAfterSplitError(
                " ".join(refusals) + f" {KEEP_OLD_PASSWORD} Nothing was staged."
            )
        return updates

    # =================================================================
    # Burn sessions: staging and burning (multi-volume, multi-copy)
    # =================================================================

    def stage(
        self,
        media_type: MediaType | None = None,
        for_location: str | None = None,
        repo_ids: list[str] | None = None,
        pack_sha256s: list[str] | None = None,
        dry_run: bool = False,
        min_fill_pct: float = 0.0,
        partial: bool = False,
        max_volumes: int | None = None,
        media_types: Sequence[MediaType] | None = None,
        again: str | None = None,
        collection: str | None = None,
        fill_last_volume: bool = False,
    ) -> StageResult:
        """Stage all unarchived packs into ISOs, creating a burn session.

        Handles multi-volume scenarios: if data exceeds one disc, multiple
        volumes and ISOs are created within a single burn session.

        ECC is applied automatically for production media (any ``MediaType``
        with ``ecc_overhead_pct > 0``). Test media (``TEST_TINY``, 0%
        overhead) is implicitly skipped because RS03 has a minimum image
        size — see ``MediaType.ecc_overhead_pct`` in
        ``src/lcsas/config/media.py``.

        Args:
            media_type: Target media type (defaults to config).
            for_location: If set, stage only packs missing at this location.
                It is recorded as the new volumes' location.
            repo_ids: Optional filter to specific repositories.
            pack_sha256s: If set, stage exactly the packs with these
                SHA-256s (consolidation), whether or not they are already
                on a disc; ``for_location`` and ``repo_ids`` then do not
                select packs.
            dry_run: If True, compute the plan but skip all side effects.

            min_fill_pct: If above 0, the last planned volume is not staged
                when its packs fill less than this percent of its pack
                space (#701); the volumes before it are.  Its packs wait
                for a later stage.  Measured on the media type that
                volume would go on (see ``media_types``).
            partial: Stage the last volume even below ``min_fill_pct``.
            max_volumes: If set, stage only the first this many volumes
                of the plan (made after ``min_fill_pct``); the packs of
                the rest stay unarchived for the next stage (#965).
            media_types: The disc types there are blanks for (#1312), in
                place of ``media_type``.  The volumes are planned on the
                largest (of several of that size, the one listed first);
                the last volume of the plan goes on the smallest listed
                type that holds it.  Each volume's label, catalog row,
                ECC layout and pages follow its own type; the burn
                session records the largest.
            again: The command that runs this stage again, for the
                messages that name it (a tail left out by
                ``min_fill_pct``, the next round of ``max_volumes``).
                Default: the stage of ``for_location``'s collection
                (:func:`~lcsas.config.restage.stage_command`), or
                ``lcsas stage``.
            fill_last_volume: #1322: fill the space left on the last
                volume staged with extra copies of packs the location
                has already (:mod:`lcsas.burn.extra_copies`).  They are
                no new data: the plan, ``min_fill_pct`` and the snapshots
                on the discs are those of a stage without them.  Never
                for ``pack_sha256s``: the discs a consolidation replaces
                would be counted as copies.  ``lcsas stage`` passes the
                config's ``fill_last_volume`` (default true).

        Returns:
            StageResult with burn session ID, manifests, and ISO paths.
        """
        from lcsas.log import get_logger
        logger = get_logger()

        mt, smaller_types = self._stage_media_types(media_type, media_types)
        if again is None:
            again = (stage_command(for_location) if for_location is not None
                     else "lcsas stage")
        # #1292: a stage for one location (--collection, --for-location)
        # makes discs that location restores alone: a pack counts as on
        # discs only when a disc in service there holds it.  Not for
        # consolidation (pack_sha256s), whose location is where the new
        # volumes go, often [defaults]'s, not a copy the owner chose.
        self._held_location = (for_location if pack_sha256s is None
                               else None)
        self._located_repos = (
            self._staged_sets(repo_ids) if self._held_location is not None
            else frozenset())
        if max_volumes is not None and max_volumes < 1:
            raise InputError(f"max_volumes must be 1 or more, not {max_volumes}")

        # #1180: a catalog copied back from a backup older than a disc
        # burned since would number new volumes as discs already burned.
        # The burn receipts beside the catalog say so; refuse first (a
        # dry run too, as the real run would).
        self.refuse_catalog_behind_receipts()

        # Q6 (rc14): every disc carries every active repository's
        # metadata, so an active mirror that cannot be read stops the
        # stage first: before the plan (a dry run refuses too, as the real
        # run would), and before "No packs need staging", which an
        # unmounted mirror's unseen packs would make untrue.
        self.check_active_mirrors()

        # 1. Gather packs to stage
        if pack_sha256s is not None:
            # consolidate --execute: exactly these packs, archived or not
            # (they sit on VERIFIED volumes, so the unarchived pool never
            # holds them — #677).  for_location is then only recorded as
            # the new volumes' location.
            packs_to_stage = self._packs_by_sha256(pack_sha256s)
        else:
            packs_to_stage = self._gather_packs_for_staging(
                for_location=for_location,
                repo_ids=repo_ids,
            )
        # #1020: a stage never burns a retired repository again.  Before
        # the dry-run return, so the dry run plans what the real run does.
        retired_left_out: list[str] = []
        if pack_sha256s is None and collection is not None and for_location:
            # #1318: a collection's stage takes its own repositories
            # only, so the check saw none of a retired repository's packs
            # and said nothing of them: the stage ended "No packs need
            # staging." while the location lacked packs of a retired set.
            # The check reads what the location lacks, before that filter.
            _live, retired_left_out = self._leave_out_retired(
                self._gather_packs_for_staging(for_location=for_location),
                for_location, None, collection=collection)
        elif pack_sha256s is None:
            packs_to_stage, retired_left_out = self._leave_out_retired(
                packs_to_stage, for_location, repo_ids)

        # #1204: --for-location leaves out the packs of volumes waiting to
        # be burned for that location (#642), but a volume staged by rc7
        # or older records the [defaults] location whatever location it
        # was staged for.  Before the dry-run return: the plan would be
        # wrong too.
        if for_location is not None and pack_sha256s is None:
            self._refuse_staged_for_unknown(packs_to_stage, for_location)

        # #672: plain stage leaves out packs whose disc is on its way: a
        # never-burned volume whose finished ISO waits in the staging area.
        held: dict[str, list[str]] = {}
        killed: dict[str, list[str]] = {}
        if for_location is None:
            packs_to_stage, held = self._hold_back_waiting(packs_to_stage)
            # #968: a session whose stage was killed hard is not waiting
            # to be burned: 'status' says do not burn it, and so does this.
            killed = self._killed_stage_sessions(held)
            if killed:
                logger.warning(
                    "Not staging packs that are on volumes of a burn session "
                    "whose stage did not finish: %s. Do not burn %s. Remove "
                    "%s with %s, then run 'lcsas stage' again.",
                    _describe_waiting(killed),
                    "it" if len(killed) == 1 else "them",
                    "it" if len(killed) == 1 else "each",
                    " and ".join(f"'lcsas session abort {sid}'"
                                 for sid in sorted(killed)),
                )
                held = {s: v for s, v in held.items() if s not in killed}
            if held and packs_to_stage:
                # #1155: a session 'burn' refuses as staged before a
                # password split is said apart, with its fix, never a burn.
                # Another refusal leaves the line as it is (only the six
                # hints of O1 fork 1 give any refusal's fix).
                refused = self._refused_burns(held)
                burnable = {s: v for s, v in held.items()
                            if s not in refused}
                if burnable:
                    logger.warning(
                        "Not staging packs that are already on volumes "
                        "waiting to be burned: %s. Burn them with 'lcsas "
                        "burn --session <id>', or 'lcsas session abort "
                        "<id>' to stage their packs again.%s%s",
                        _describe_waiting(burnable),
                        self._no_abort_note(burnable),
                        self._failed_disc_note(burnable),
                    )
                if refused:
                    logger.warning(
                        "Not staging packs that are already on volumes "
                        "waiting to be burned: %s. %s",
                        _describe_waiting({s: held[s] for s in refused}),
                        " ".join(p.next_step for p in refused.values()),
                    )

        if not packs_to_stage:
            # #1003: a changed password is reported (split: refused) on a
            # stage with nothing to stage too.  Nothing is recorded, so
            # it is said again each time, until a stage that stages.
            self._password_change_preflight()
            if killed and not held:
                raise NothingToStageError(
                    "No packs need staging: every unarchived pack is on a "
                    "volume of a burn session whose stage did not finish "
                    f"({_describe_waiting(killed)}).",
                )
            if held:
                # #1155: never a burn that 'burn' refuses after a password
                # split: the fix of each session a split refuses, then,
                # for the others, the burn.
                refused = self._refused_burns(held)
                hint = ("lcsas burn --session <id> --location <name>, or "
                        "lcsas session abort <id> to discard the waiting ISOs."
                        + self._no_abort_note(held)
                        + self._failed_disc_note(
                            {s: v for s, v in held.items()
                             if s not in refused}))
                if refused:
                    fixes = " ".join(p.next_step for p in refused.values())
                    hint = (fixes if len(refused) == len(held)
                            else f"{fixes} {hint}")
                raise NothingToStageError(
                    "No packs need staging: every unarchived pack is on a "
                    f"volume waiting to be burned ({_describe_waiting(held)}).",
                    recovery_hint=hint,
                )
            if for_location is not None and pack_sha256s is None:
                # #1318: "No packs need staging." was all a location
                # stage said while the packs the location lacks sat on
                # volumes staged for it with no disc recorded.
                self._refuse_while_on_their_way(for_location, repo_ids)
            if retired_left_out:
                names = _and_names([f"'{n}'" for n in retired_left_out])
                what = (f"retired repositor{'ies' if len(retired_left_out) > 1 else 'y'} "
                        f"{names}, which a stage never burns again.")
                raise NothingToStageError(
                    f"No packs need staging for {for_location}: the only "
                    f"packs it lacks are those of {what}" if for_location
                    else "No packs need staging: the only unarchived packs "
                    f"are those of {what}",
                )
            # A StagingError, so the CLI prints it as it is, not as an
            # "Unexpected error" (#701: a scheduled collection stage
            # meets this whenever nothing new came in).
            raise NothingToStageError("No packs need staging.")

        # 2. Measure the metadata every disc carries (#811), then
        #    bin-pack into multiple volumes.  Both before any side effect.
        reserve, measured = planning.metadata_reserve(
            packs_to_stage, mt,
            configured_bytes=self._config.metadata_reserve_bytes,
            measure=self._measure(mt),
        )
        logger.debug(
            "%sDisc metadata: about %s bytes measured (%s); reserving "
            "%s bytes on each %s disc (metadata_reserve_mb: %s bytes).",
            "[DRY RUN] " if dry_run else "", f"{measured.total:,}",
            measured.describe(), f"{reserve:,}", mt.name,
            f"{self._config.metadata_reserve_bytes:,}",
        )
        # #1312: the other disc types there are blanks for, each with the
        # reserve a stage on it would keep (never less than this stage
        # needs: a stage wholly on a smaller type makes more volumes).
        smaller = [
            MediaSpace(other, planning.metadata_reserve(
                packs_to_stage, other,
                configured_bytes=self._config.metadata_reserve_bytes,
                measure=self._measure(other),
            )[0])
            for other in smaller_types
        ]
        # #701: a last volume below the minimum fill waits for more data.
        # Decided on the plan, before any side effect.  #1312: the last
        # volume goes on the smallest listed type that holds it, and its
        # fill is measured there.
        plan = planning.plan_volumes(
            packs_to_stage, mt, reserve=reserve, measured=measured,
            configured_bytes=self._config.metadata_reserve_bytes,
            min_fill_pct=min_fill_pct, partial=partial, smaller=smaller,
        )
        volume_plans, underfilled = plan.volumes, plan.underfilled
        # #1312: each volume's own media type, and the reserve kept on it.
        media = plan.media(MediaSpace(mt, reserve))
        # #1312: a stage for a location that leaves packs out (a tail
        # below the minimum fill, a --max-volumes round) makes discs
        # that do not restore the newest backup; said with each message
        # below, and the sets left with no backup at all named after.
        located = self._held_location
        if not volume_plans:
            self._password_change_preflight()  # #1003, as above
            logger.info(
                "%sNothing staged: the only volume would hold %s. %s",
                "[DRY RUN] " if dry_run else "",
                underfilled.describe() if underfilled else "",
                _tail_left_out_text(located, again),
            )
            self._warn_sets_without_backup(set(), dry_run=dry_run)
            return StageResult(
                session_id="", media_type=mt, staging_dir=Path("/dev/null"),
                underfilled=underfilled,
            )
        if underfilled is not None:
            logger.warning(
                "%sNot staging the last volume: it would hold %s. %s",
                "[DRY RUN] " if dry_run else "",
                underfilled.describe(), _tail_left_out_text(located, again),
            )

        # #965: only the first max_volumes volumes are staged.  The rest
        # of the packs stay unarchived; the next stage plans them again.
        # A snapshot that needs them is left off these discs and carried
        # by a later one (#657), and #946 refuses a later stage that would
        # leave it off for good while these volumes wait to be burned.
        trimmed = max_volumes is not None and len(volume_plans) > max_volumes
        if max_volumes is not None and trimmed:
            logger.info(
                "%sStaging %d of the %d planned volumes (--max-volumes %d). "
                "The packs of %d more volume(s) stay unarchived. Until "
                "every round is staged and burned, %s not restore the "
                "newest backup: burn these discs, then run '%s' again "
                "for the next ones.",
                "[DRY RUN] " if dry_run else "", max_volumes,
                len(volume_plans), max_volumes,
                len(volume_plans) - max_volumes,
                f"the discs at {located} do" if located is not None
                else "the discs do", again,
            )
            volume_plans = volume_plans[:max_volumes]
            media = media[:max_volumes]

        participating_repos = {p.repo_id for _packs, _b in volume_plans
                               for p in _packs}

        # #1322: the last volume staged is filled with extra copies.
        # They stay apart from volume_plans, which every check below
        # reads: only the space the stage needs counts them.
        chooser: ExtraCopyChooser | None = None
        extras: list[Pack] = []
        if fill_last_volume and pack_sha256s is None:
            chooser = ExtraCopyChooser(
                self._conn, volume_plans, location=for_location,
                repo_ids=self._staged_sets(repo_ids) & self._active_repo_ids(),
                mirrors=self._get_mirror_paths(),
            )
            extras = self._extra_copies_with_space(
                chooser, volume_plans, media, dry_run=dry_run)

        # KEY-08: refuse password split drift in any active repository,
        # packs in the plan or not (#1157), BEFORE any side effect, so a
        # refused stage leaves no burn session, staging directory or
        # half-built session behind (#747).  With --allow-split-drift a
        # real stage warns in _stage_single_volume, which also records the
        # override NOTE on each volume; a dry run warns here.
        if dry_run or not self._allow_escrow_drift:
            self._escrow_preflight()
        # #956: a split password that no longer opens the repository is
        # refused whatever --allow-split-drift says; with no split, a
        # changed password is only reported.
        key_updates = self._password_change_preflight()

        # --- Dry-run: report the plan without side effects ---
        if dry_run:
            total_bytes = sum(b for _, b in volume_plans)
            # #1312: the last volume may be on a smaller type than the
            # others; each line names its volume's own.
            last = media[-1].media_type
            logger.info(f"[DRY RUN] {len(volume_plans)} volume(s) planned "
                        f"on {mt.name}"
                        + (f", the last on {last.name}" if last is not mt
                           else ""))
            for i, ((packs, vol_bytes), on) in enumerate(
                    zip(volume_plans, media, strict=True), 1):
                fill_pct = (vol_bytes / on.media_type.capacity_bytes) * 100
                space_pct = vol_bytes / on.pack_space_bytes * 100
                logger.info(f"  Volume {i}: {len(packs)} packs, "
                            f"{vol_bytes:,} bytes on {on.media_type.name} "
                            f"({fill_pct:.1f}% fill, "
                            f"{space_pct:.1f}% of its pack space)")
            logger.info(f"  Total data: {total_bytes:,} bytes")
            summary = (chooser.summary(extras)
                       if chooser is not None and extras else None)
            if summary is not None:
                logger.info("[DRY RUN] Extra copies on volume %d: %s",
                            len(volume_plans), summary.describe())
            # #965: the space the real run needs, and what is free now.
            required, copied = self._staging_space_needed(
                _with_extras(volume_plans, extras), media)
            where = _nearest_existing(self._config.staging_path)
            try:
                free = f"{_size_text(shutil.disk_usage(where).free)}"
            except OSError as exc:
                free = f"unknown ({exc})"
            logger.info(
                "[DRY RUN] Free space the stage needs in the staging area: "
                "%s (%s bytes); free now: %s at %s.%s",
                _size_text(required), f"{required:,}", free,
                self._config.staging_path,
                " The packs count in full: they are copied, not hardlinked, "
                "because a test link from a mirror into the staging area "
                "failed (another file system, another mount of it, or a "
                "link the system refuses)." if copied else "",
            )
            planned = {p.sha256 for _packs, _b in volume_plans
                       for p in _packs}
            # #1221: the walk of a real stage, so that a waiting session
            # refuses the dry run too.  Where the walk cannot be made (a
            # set it cannot read) the real stage has its own message.
            # Only when it can matter: it reads every snapshot.
            needs: dict[str, dict[str, frozenset[str]]] | None = None
            if (underfilled is not None or trimmed
                    or self._waiting_pack_holders(None)):
                try:
                    needs = self._snapshot_coverage(planned)[0]
                except (StagingError, OSError):
                    pass
                finally:
                    self._index_packs = {}
                    self._snapshot_times = {}
            if needs is not None:
                if underfilled is not None or trimmed:
                    self._warn_sets_without_backup(
                        planned, snapshot_needs=needs, dry_run=True)
                self._refuse_waiting_gap(needs, planned)
            return StageResult(
                session_id="dry-run", media_type=mt,
                staging_dir=Path("/dev/null"), underfilled=underfilled,
                extra_copies=summary,
            )

        # #731: the tools must be new enough, checked before any side
        # effect (a dry run never runs them, so it does not need them).
        self._tool_preflight(
            self._xorriso, self._dvdisaster,
            apply_ecc=any(m.media_type.ecc_overhead_pct > 0 for m in media))

        # FMT-03: prove every participating repository decodes with the pinned
        # recovery readers BEFORE any burn-session/staging/ISO side effect.  A
        # repository whose live rustic has outrun the readers (e.g. a v3
        # format) is refused here, never burned.
        self._format_preflight(sorted(participating_repos))
        # #1322: a set with only extra copies on the disc is held to the
        # same proof, but never fails the stage.
        if chooser is not None:
            extras = self._extra_copies_proven(
                chooser, extras, volume_plans, media, participating_repos)

        # #657: only snapshots whose packs are all on discs (durable
        # volumes, or this session's volumes) go onto this session's
        # discs.  Walked once, before any side effect; each volume then
        # takes the snapshots that the packs staged up to it complete
        # (#813).
        session_packs = {p.sha256 for _packs, _b in volume_plans
                         for p in _packs}
        # #1177: every volume carries exactly the index files the walk
        # reads, so their names are taken first (the snapshot names
        # before them, for a repository the walk does not filter).
        checked_index, recorded_snaps = self._metadata_names()
        # #1225: a large repository's walk is long and silent.
        _logger.info("Checking which snapshots are fully on discs ...")
        snapshot_needs, left_out, unchecked, source_gaps = (
            self._snapshot_coverage(session_packs))
        left_out_at = self._left_out_at(snapshot_needs, left_out)
        self._refuse_index_changed(checked_index, snapshot_needs)
        if underfilled is not None or trimmed:
            self._warn_sets_without_backup(
                session_packs, snapshot_needs=snapshot_needs)

        # #946: refuse a stage whose discs would lack, for good, a
        # snapshot that only a waiting volume's packs keep off them.
        self._refuse_waiting_gap(snapshot_needs, session_packs)

        # #753: every repository of the plan has its mirror data, checked
        # before the burn session exists (a missing mirror used to fail
        # inside the first volume, leaving the session behind).
        self._mirror_preflight(volume_plans)

        # 3. Disk space pre-flight check [BURN-07]
        required_bytes, _copied = self._staging_space_needed(
            _with_extras(volume_plans, extras), media)
        staging_usage = shutil.disk_usage(self._config.staging_path)
        if staging_usage.free < required_bytes:
            avail_gb = staging_usage.free / 1e9
            need_gb = required_bytes / 1e9
            raise OSError(
                f"Insufficient disk space in the staging area: "
                f"{avail_gb:.1f} GB available, ~{need_gb:.1f} GB needed "
                f"including RS03 medium padding "
                f"(at {self._config.staging_path}). Stage a few volumes at "
                f"a time with 'lcsas stage --max-volumes N' (burn them, "
                f"then stage the next N), or free space."
            )

        # #947: after the space check, which tests drive with packs that
        # are not in the mirror; still before any side effect.
        self._lost_pack_preflight(volume_plans)

        # #956: every check passed, so the changed password reported above
        # is recorded now (once: the next stage does not report it again).
        # Pre-tag D4-1: the key files it replaces are kept, and put back
        # if no volume of this stage is made (_after_failed_stage), so the
        # change is still reported until a disc staged after it exists.
        key_before: dict[str, str] = {}
        if key_updates:
            from lcsas.db.repos import get_repo, set_encryption_key_id
            for repo_id, key_id in key_updates.items():
                key_before[repo_id] = get_repo(
                    self._conn, repo_id).encryption_key_id
                set_encryption_key_id(self._conn, repo_id, key_id,
                                      commit=False)
            self._conn.commit()

        # 4. Create the burn session.  FUP-02: commit the burn_sessions row
        # BEFORE the directory exists on disk.  Invariant: any session-named dir on disk
        # has a non-CLEANED row (never flagged orphan by staging-clean); the
        # only other window is a row with no dir (a crash between commit and
        # mkdir), which detect_orphaned_staging already ignores and
        # clean_session tolerates.  This closes the in-flight-dir-orphaned race.
        session_id = generate_session_id()
        session_dir = self._config.staging_path / session_id.replace(":", "-")

        create_session(
            self._conn,
            media_type=mt.name,
            staging_dir=str(session_dir),
            session_id=session_id,
        )

        # 5. Build staging dirs, create ISOs, apply ECC for each volume
        manifests: list[BurnManifest] = []
        iso_paths: list[Path] = []

        # #753: a failure from here on (a refusal, xorriso, dvdisaster,
        # Ctrl-C) removes the session when no volume of it was finished,
        # and names the kept volumes otherwise.  _stage_single_volume has
        # already removed the volume that failed.
        try:
            ensure_dir(session_dir)
            self._stage_volumes(
                volume_plans, [m.media_type for m in media], session_id,
                session_dir, for_location, snapshot_needs, manifests,
                iso_paths, checked_index, recorded_snaps, extras,
            )
        except BaseException:
            # #1317: the kept volumes' lists are cut to what they
            # complete (_refinalise_kept), so what they say they leave
            # out is worked out again, from the walk's snapshot times
            # and each set's location in this stage: taken before the
            # session's state goes.
            set_locations: dict[str, str] = {}
            for repo_id in snapshot_needs:
                set_location = self._location_of(repo_id)
                if set_location is not None:
                    set_locations[repo_id] = set_location
            left_off_ctx: _LeftOffCtx = (self._snapshot_times, set_locations)
            self._snapshot_allow = None
            self._checked_index = None
            self._session_packs = None
            self._held_location = None
            self._index_packs = {}
            self._snapshot_times = {}
            self._left_off = {}
            self._after_failed_stage(
                session_id, session_dir, manifests, len(volume_plans),
                snapshot_needs, key_before, left_off_ctx=left_off_ctx,
                all_or_nothing=pack_sha256s is not None,
            )
            raise

        # Write session manifest JSON
        self._write_session_manifest(session_id, session_dir, manifests)
        from lcsas.db.connection import refresh_statistics
        refresh_statistics(self._conn)

        return StageResult(
            session_id=session_id,
            media_type=mt,
            staging_dir=session_dir,
            manifests=manifests,
            iso_paths=iso_paths,
            snapshots_left_out=left_out,
            snapshots_left_out_at=left_out_at,
            snapshots_unchecked=unchecked,
            snapshot_source_gaps=source_gaps,
            underfilled=underfilled,
            extra_copies=(
                chooser.summary(manifests[-1].extra_copies)
                if chooser is not None and manifests[-1].extra_copies
                else None),
        )

    def _extra_copies_proven(
        self,
        chooser: ExtraCopyChooser,
        extras: list[Pack],
        volume_plans: list[tuple[list[Pack], int]],
        media: Sequence[MediaSpace],
        proven: Collection[str],
    ) -> list[Pack]:
        """#1322: *extras* without those of a repository that does not
        pass :meth:`_format_preflight`, others in their place; a line
        names each repository left out.  *proven* are the repositories
        that passed (those with new packs).  Only a repository with extra
        copies on the volume is checked: the check unlocks it."""
        from lcsas.db.repos import get_repo

        checked = set(proven)
        while True:
            unproven: list[str] = []
            for repo_id in sorted({p.repo_id for p in extras} - checked):
                checked.add(repo_id)
                try:
                    self._format_preflight([repo_id])
                except Exception as exc:  # whatever it is, not the stage's
                    unproven.append(repo_id)
                    _logger.warning(
                        "WARNING: no extra copies of repository '%s' on the "
                        "last volume: %s",
                        get_repo(self._conn, repo_id).name,
                        str(exc).partition("\n")[0])
            if not unproven:
                return extras
            chooser.leave_out(unproven)
            extras = self._extra_copies_with_space(
                chooser, volume_plans, media, dry_run=False)

    def _extra_copies_with_space(
        self,
        chooser: ExtraCopyChooser,
        volume_plans: list[tuple[list[Pack], int]],
        media: Sequence[MediaSpace],
        *,
        dry_run: bool,
    ) -> list[Pack]:
        """#1322: the extra copies for the last volume, or none, with a
        line that says so, when the staging area has room for the stage
        only without them: a filled disc's ISO is as large as a full
        disc's.  When it has no room without them either, the stage's own
        space check says that."""
        extras = chooser.choose(media[-1])
        if not extras:
            return []
        try:
            free = shutil.disk_usage(
                _nearest_existing(self._config.staging_path)).free
        except OSError:
            return extras
        need, _copied = self._staging_space_needed(
            _with_extras(volume_plans, extras), media)
        if free >= need:
            return extras
        without, _copied = self._staging_space_needed(volume_plans, media)
        if free >= without:
            _logger.warning(
                "%sNo extra copies on the last volume: with them the stage "
                "needs %s free in the staging area, and %s is free. Its new "
                "packs are staged all the same.",
                "[DRY RUN] " if dry_run else "", _size_text(need),
                _size_text(free),
            )
        return []

    def _stage_media_types(
        self,
        media_type: MediaType | None,
        media_types: Sequence[MediaType] | None,
    ) -> tuple[MediaType, list[MediaType]]:
        """#1312: the media type a stage plans its volumes on, and the
        other listed types its last volume may go on, in the order
        listed.  With no list: *media_type*, else the ``[defaults]``
        one, and no other."""
        if media_types is None:
            return media_type or self._config.default_media_type, []
        if media_type is not None:
            raise ValueError("pass media_type or media_types, not both")
        if not media_types:
            raise ValueError("media_types must name at least one media type")
        main = largest_media_type(media_types)
        return main, [m for m in dict.fromkeys(media_types) if m is not main]

    def _warn_sets_without_backup(
        self,
        session_packs: set[str],
        *,
        snapshot_needs: Mapping[str, Mapping[str, frozenset[str]]] | None = None,
        dry_run: bool = False,
    ) -> None:
        """#1312: name the backup sets that have no backup at all on the
        discs of the stage's location, after a stage that left packs out
        (a tail below the minimum fill, a ``--max-volumes`` round).

        A set this stage stages for its location (:meth:`_location_of`)
        with snapshots, none of which the location's discs and
        *session_packs* (the packs staged now) hold in full: the first
        backup of a new set, mostly.  Says nothing for a stage with no
        location, or when every set has a snapshot there.

        *snapshot_needs* is the #657 walk of a real stage.  A dry run,
        and a stage that stages nothing, have none: the walk is made
        here, and when it cannot be made (a set it cannot read, which a
        real stage refuses with its own message) nothing is said.
        """
        from lcsas.db.repos import get_repo

        location = self._held_location
        if location is None:
            return
        if snapshot_needs is None:
            try:
                snapshot_needs = self._snapshot_coverage(session_packs)[0]
            except (StagingError, OSError):
                return
            finally:
                self._index_packs = {}
                self._snapshot_times = {}
        without = sorted(
            get_repo(self._conn, repo_id).name
            for repo_id, needs in snapshot_needs.items()
            if needs and self._location_of(repo_id) is not None
            and not any(need <= session_packs for need in needs.values())
        )
        if not without:
            return
        _logger.warning(
            "%sWARNING: until those packs are staged and burned too, the "
            "discs at %s hold no backup at all of %s %s.",
            "[DRY RUN] " if dry_run else "", location,
            "backup set" if len(without) == 1 else "backup sets",
            _and_names([f"'{n}'" for n in without]),
        )

    def _stage_volumes(
        self,
        volume_plans: list[tuple[list[Pack], int]],
        media: Sequence[MediaType],
        session_id: str,
        session_dir: Path,
        for_location: str | None,
        snapshot_needs: dict[str, dict[str, frozenset[str]]],
        manifests: list[BurnManifest],
        iso_paths: list[Path],
        checked_index: dict[str, frozenset[str]],
        recorded_snaps: dict[str, frozenset[str]],
        extras: Sequence[Pack] = (),
    ) -> None:
        """Stage each planned volume of a burn session (one :meth:`stage`).

        Appends each finished volume to *manifests* and *iso_paths* as it
        is done, so a caller that catches a failure knows which volumes
        were kept.

        *media* is each volume's own media type (#1312: the last may be
        on a smaller one than the others): its label, its catalog row,
        its ECC layout and its pages follow it.

        *snapshot_needs* is, per repo_id, each snapshot's packs that are
        on no durable volume (:meth:`_snapshot_coverage`).  Every volume
        carries the snapshots whose needed packs are all in this session
        (#657), so any disc of the session is a starting point.  When the
        stage stops part-way, :meth:`_after_failed_stage` takes off the
        kept volumes the snapshots that need a volume that was never
        staged (#813).

        *checked_index* is each mirror's index file names, taken before
        the walk: every volume carries exactly these index files (#1177,
        :func:`~lcsas.staging.metadata.check_index_kept`).  A repository
        the walk did not filter (no entry in *snapshot_needs*) carries
        the snapshot files of *recorded_snaps*, taken just before, so no
        disc carries a snapshot made later without its index files.

        *extras* are the extra copies that fill the last volume (#1322).
        Its own pack list and catalog name it for them; the lists on the
        discs before it do not, as one that cannot be read is left out
        when that volume is staged, after theirs are written.
        """
        # #676: above every label number ever issued, not only those of
        # the volumes still in the catalog.
        seq = next_label_seq(self._conn, self._config.label_prefix)
        # #957: the session's numbers are reserved with its first volume,
        # so every disc of the session carries the session's last number
        # and a catalog rebuilt from any one of them continues after it.
        # Numbers of an interrupted session are not reused (as for an
        # aborted one, #676): a gap never means a missing disc.
        reserve_through = seq + len(volume_plans) - 1

        # #657: _stage_single_volume reads this for the whole session.
        session_packs = {p.sha256 for packs, _b in volume_plans for p in packs}
        self._snapshot_allow = _complete_snapshots(snapshot_needs,
                                                   session_packs)
        # #1317: what that leaves out, for the sets staged for a location.
        self._left_off = self._newer_left_off(snapshot_needs, session_packs)
        # #1177: and these, the names taken before the walk.
        for repo_id, names in recorded_snaps.items():
            if repo_id not in snapshot_needs:
                self._snapshot_allow[repo_id] = set(names)
        self._checked_index = checked_index

        # #1231: every volume's label, planned now, so the pack list on
        # each disc of the session names the discs staged after it too.
        # #1312: each with its own volume's media token.
        labels = [
            generate_volume_label(
                self._config.label_prefix, on.label_name, seq + i)
            for i, on in enumerate(media)
        ]
        self._session_packs = {}
        for (packs, _b), label in zip(volume_plans, labels, strict=True):
            for p in packs:
                _p, on = self._session_packs.setdefault(p.sha256, (p, []))
                on.append(label)

        for i, (selected_packs, total_bytes) in enumerate(volume_plans):
            vol_label = labels[i]
            vol_uuid = generate_uuid()

            staging_root = session_dir / vol_label
            iso_path = session_dir / f"{vol_label}.iso"

            # Stage, register, inject metadata, create ISO + ECC.  The
            # session_volumes row is committed atomically with the volume
            # row inside _stage_single_volume (iso_sha256='' until the
            # finished ISO is hashed, just before it gets its final name).
            manifest = self._stage_single_volume(
                selected_packs=selected_packs,
                total_bytes=total_bytes,
                media_type=media[i],
                vol_label=vol_label,
                vol_uuid=vol_uuid,
                staging_root=staging_root,
                iso_output=iso_path,
                session_id=session_id,
                burn_session_position=(i + 1, len(volume_plans)),
                location=for_location,
                reserve_through=reserve_through,
                extra_copies=(extras if i == len(volume_plans) - 1 else ()),
            )

            # The ISO hash + byte length are already on the session
            # volume: _stage_single_volume records them before the ISO
            # gets its final name (#665).
            manifests.append(manifest)
            if manifest.iso_path:
                iso_paths.append(manifest.iso_path)
        self._snapshot_allow = None
        self._checked_index = None
        self._session_packs = None
        self._held_location = None
        self._index_packs = {}
        self._snapshot_times = {}
        self._left_off = {}

    def _newer_left_off(
        self,
        snapshot_needs: Mapping[str, Mapping[str, frozenset[str]]],
        session_packs: set[str],
    ) -> dict[str, tuple[NewerLeftOff, str]]:
        """#1317: by repo_id, the backups this session's discs leave off
        their list that are newer than every backup they list, and the
        location whose discs alone counted (:meth:`_location_of`).

        Only for a backup set staged for a location (#1292): its discs
        there list what they restore alone, so "latest" on them can be
        older than the newest backup on discs elsewhere, and nothing on
        the disc said so.  A stage with no location, and a set the
        stage did not check against the location, get no entry: those
        discs stay as they were.  So does a set with nothing newer left
        off (:func:`~lcsas.packs.snapshot_coverage.newer_left_off`).
        """
        found: dict[str, tuple[NewerLeftOff, str]] = {}
        for repo_id, needs in snapshot_needs.items():
            location = self._location_of(repo_id)
            if location is None:
                continue
            note = newer_left_off(
                needs, session_packs, self._snapshot_times.get(repo_id, {}))
            if note is not None:
                found[repo_id] = (note, location)
        return found

    def _staged_sets(self, repo_ids: list[str] | None) -> frozenset[str]:
        """#1292: the backup sets a stage with a location stages: those
        of *repo_ids* (a collection's, or --repo), else every active one
        (a retired set is never staged again, #1020)."""
        if repo_ids:
            return frozenset(repo_ids)
        from lcsas.db.repos import REPO_STATUS_RETIRED, list_repos
        return frozenset(r.repo_id for r in list_repos(self._conn)
                         if r.status != REPO_STATUS_RETIRED)

    def _left_out_at(
        self, snapshot_needs: Mapping[str, object],
        left_out: Mapping[str, object],
    ) -> dict[str, str]:
        """#1292: :attr:`StageResult.snapshots_left_out_at`: by repository
        name, the location whose discs alone counted for each set with
        snapshots left out."""
        from lcsas.db.repos import get_repo

        found: dict[str, str] = {}
        for repo_id in snapshot_needs:
            location = self._location_of(repo_id)
            name = get_repo(self._conn, repo_id).name
            if location is not None and name in left_out:
                found[name] = location
        return found

    def _location_of(self, repo_id: str) -> str | None:
        """#1292: the location whose discs alone count as holding the
        packs of *repo_id* in this stage, or None (a disc anywhere).

        The location of a stage with one (--collection, --for-location)
        for each backup set it stages: the discs kept there are then a
        full copy of that set on their own.  None for the other sets
        (every disc carries every set's metadata): a collection that
        does not hold a set cannot restore it alone whatever its discs
        carry, and its newest disc keeps carrying the set's newest
        snapshot that discs anywhere hold, as before.  The same goes
        for a set the location keeps but this stage did not name
        (``--repo``): the stage did not check it against that
        location's discs (#1313: FORMAT.txt says both)."""
        if self._held_location is not None and repo_id in self._located_repos:
            return self._held_location
        return None

    def _pack_lists(
        self,
        mirror_paths: Mapping[str, Path],
        selected_packs: list[Pack],
        vol_label: str,
    ) -> dict[str, dict[str, tuple[int, list[str]]]]:
        """#1231: what each repository's LCSAS_PACKS.txt on this disc
        lists, by repo_id: ``{sha256: (size_bytes, labels)}``.

        The packs on durable volumes (:func:`archived_pack_labels`: the
        packs #657 counts as on discs, by the labels of those volumes)
        and the packs of this burn session, by their planned labels
        (``_session_packs``; this volume's own packs at least, by
        *vol_label*).  So the list on each disc of a session names the
        discs staged after it too, which its disc catalog does not know.

        A repository whose index the #657 walk read (its list says
        complete=yes) gets exactly the packs that index lists among
        those, whichever repository the catalog files each under: a
        pack two repositories share is filed under the first, and its
        snapshots in the other need it all the same.  A pack a prune
        took out of the set is on a disc, but no snapshot needs it, and
        a restore that waited for it could wait for a disc that is
        gone.  A repository not walked gets its own packs.

        #1292: in a stage with a location, only the discs in service at
        that location (and this session's) are named, as the #657 walk
        counted them: tiers 2 and 2b of restore.sh gather every pack a
        list names, so a pack only another location holds would make
        them ask the heir for a disc kept there.
        """
        in_stage = self._session_packs is not None
        session: dict[str, tuple[Pack, list[str]]] = {
            sha: (pack, list(labels))
            for sha, (pack, labels) in (self._session_packs or {}).items()
        }
        for p in selected_packs:
            _p, labels = session.setdefault(p.sha256, (p, []))
            if vol_label not in labels:
                labels.append(vol_label)

        every: dict[str | None, dict[str, tuple[int, list[str]]]] = {}
        lists: dict[str, dict[str, tuple[int, list[str]]]] = {}
        for repo_id in mirror_paths:
            index = self._index_packs.get(repo_id)
            location = self._location_of(repo_id) if in_stage else None
            if index is None:
                found = archived_pack_labels(self._conn, repo_id, location)
                mine = {sha: v for sha, v in session.items()
                        if v[0].repo_id == repo_id}
            else:
                if location not in every:
                    every[location] = archived_pack_labels(
                        self._conn, None, location)
                found = {sha: (size, list(labels))
                         for sha, (size, labels) in every[location].items()
                         if sha in index}
                mine = {sha: v for sha, v in session.items() if sha in index}
            for sha, (pack, labels) in mine.items():
                _size, have = found.setdefault(sha, (pack.size_bytes, []))
                have.extend(lab for lab in labels if lab not in have)
            lists[repo_id] = found
        return lists

    def _packs_copied(
        self, volume_plans: list[tuple[list[Pack], int]],
    ) -> bool:
        """Whether staging copies the packs rather than hardlinking (#965).

        The staged tree hardlinks each pack when it can; then the packs
        take no new space.  True when any mirror of the plan is on
        another file system, or when a test link of one of its packs
        into the staging area is refused (#1091: two mounts of one file
        system, a bind mount or a Docker volume, share ``st_dev`` but
        refuse a link with EXDEV; ``fs.protected_hardlinks`` refuses a
        pack another user owns with EPERM), or when that cannot be told
        (a stat fails, no pack file): count them.  The test link goes in
        a temporary folder that is removed at once, so a dry run leaves
        nothing behind.
        """
        from lcsas.utils.pack_layout import find_pack_file

        mirrors = self._get_mirror_paths()
        first: dict[str, Pack] = {}
        for packs, _b in volume_plans:
            for p in packs:
                first.setdefault(p.repo_id, p)
        try:
            where = _nearest_existing(self._config.staging_path)
            staging = _device_of(where)
            for repo_id, pack in sorted(first.items()):
                mirror = mirrors.get(repo_id)
                if mirror is None or _device_of(mirror / "data") != staging:
                    return True
                src = find_pack_file(mirror / "data", pack.sha256)
                if src is None or not _can_link(src, where):
                    return True
        except OSError:
            return True
        return False

    def _staging_space_needed(
        self,
        volume_plans: list[tuple[list[Pack], int]],
        media: Sequence[MediaSpace],
    ) -> tuple[int, bool]:
        """Free bytes :meth:`stage` needs in the staging area [BURN-07].

        Per volume we hold the staging tree (packs + disc catalog +
        repository metadata) AND its ISO — ISOs persist for the whole
        burn session (BURN-06), so the padded ISO sizes are SUMMED, not
        maxed.  On ECC media (ecc_overhead_pct > 0) dvdisaster's RS03
        augmented mode pads each ISO up to a full medium (a 1 GB ISO
        becomes a 4.7 GB DVD image; #732 padding may move a thin one up
        a rung, which rs03_staged_image_bytes counts), and augment_iso
        additionally duplicates the ISO while augmenting — budget one
        extra copy of the largest padded ISO.  The packs themselves count
        only when they are copied, not hardlinked (#965).  Returns the
        bytes and whether the packs are copied.  No side effect.

        *media* is each volume's own media type and reserve (#1312): a
        last volume on a smaller type pads up to that type's rungs.
        """
        copied = self._packs_copied(volume_plans)
        required = 0
        max_padded_iso = 0  # of the volumes dvdisaster augments
        for (_packs, vol_bytes), on in zip(volume_plans, media, strict=True):
            mt, reserve = on.media_type, on.reserve
            apply_ecc = mt.ecc_overhead_pct > 0
            # ~5% ISO 9660 filesystem overhead on top of the staged tree.
            est_iso = int(vol_bytes * 1.05) + reserve
            padded_iso = (
                rs03_staged_image_bytes(est_iso, mt.capacity_bytes)
                if apply_ecc else est_iso
            )
            required += (vol_bytes if copied else 0) + reserve + padded_iso
            if apply_ecc:
                max_padded_iso = max(max_padded_iso, padded_iso)
        required += max_padded_iso  # augment_iso temp copy
        return required, copied

    def _mirror_preflight(
        self, volume_plans: list[tuple[list[Pack], int]],
    ) -> None:
        """Refuse the stage when a repository of the plan has no mirror
        data directory, before any side effect (#753).

        :meth:`_stage_single_volume` checks again for each volume.
        """
        mirror_paths = self._get_mirror_paths()
        by_repo: dict[str, list[str]] = {}
        for packs, _bytes in volume_plans:
            for p in packs:
                by_repo.setdefault(p.repo_id, []).append(p.sha256[:12])
        for repo_id, shas in sorted(by_repo.items()):
            mirror_path = mirror_paths.get(repo_id)
            if mirror_path is None or not (mirror_path / "data").is_dir():
                raise MirrorUnavailableError(repo_id, mirror_path, shas)

    def _lost_pack_preflight(
        self, volume_plans: list[tuple[list[Pack], int]],
    ) -> None:
        """#947: refuse when a pack to stage has no file in the mirror.

        A consolidation of a volume whose pack the mirror lost, or an
        unarchived pack lost after scan.  Named with the discs that hold
        it, before the burn session exists.
        """
        from lcsas.db.repos import get_repo
        from lcsas.packs.mirror_damage import (
            MirrorDamageError,
            damage_message,
            discs_holding,
        )

        mirror_paths = self._get_mirror_paths()
        lost: dict[str, list[str]] = {}
        for packs, _bytes in volume_plans:
            for p in packs:
                data = mirror_paths[p.repo_id] / "data"
                if not ((data / p.sha256[:2] / p.sha256).is_file()
                        or (data / p.sha256).is_file()):
                    lost.setdefault(p.repo_id, []).append(p.sha256)
        if lost:
            raise MirrorDamageError("\n".join(
                damage_message(get_repo(self._conn, rid).name,
                               discs_holding(self._conn, shas),
                               to_stage=True)
                for rid, shas in sorted(lost.items())
            ))

    def _after_failed_stage(
        self,
        session_id: str,
        session_dir: Path,
        manifests: list[BurnManifest],
        planned: int,
        snapshot_needs: dict[str, dict[str, frozenset[str]]],
        key_before: Mapping[str, str] | None = None,
        left_off_ctx: _LeftOffCtx | None = None,
        *,
        all_or_nothing: bool = False,
    ) -> None:
        """Clean up after :meth:`stage` failed inside its session (#753).

        *all_or_nothing* (a consolidation, #1215): the finished volumes are
        removed too.  Their sources are not tied to them yet, and every
        pack is still on the sources' discs, so nothing is lost and the
        same command can be run again.

        Each kept volume carries the snapshots the whole planned session
        would complete (#657).  It is re-finalised first (#813,
        :meth:`_refinalise_kept`) so it carries only those its kept
        volumes and the durable ones complete.

        With no finished volume the session is removed: its staging
        directory first, then its row (a row with no directory is the
        harmless order, FUP-02).  Otherwise the finished volumes stay
        staged, as before, and the log names them.  The catalog decides
        which volumes were finished (the failed one is already deleted),
        not *manifests*, which an interrupt can catch one volume behind.
        Never raises: the stage's own error is what the caller sees.

        *key_before* (repo_id -> key file) is what the stage's password
        record replaced (#956).  With no finished volume it is written
        back, so ``status`` and the next ``stage`` still report the change
        (pre-tag D4-1): no disc staged after the change exists.
        """
        try:
            self._conn.rollback()
            if all_or_nothing:
                lifecycle = VolumeLifecycle(self._conn)
                for (vid,) in self._conn.execute(
                    "SELECT volume_id FROM session_volumes "
                    "WHERE session_id = ?", (session_id,),
                ).fetchall():
                    lifecycle.never_burned_deleted(int(vid))
            else:
                self._refinalise_kept(session_id, session_dir,
                                      snapshot_needs, left_off_ctx)
            kept = [
                str(r[0]) for r in self._conn.execute(
                    "SELECT v.label FROM session_volumes sv "
                    "JOIN volumes v USING (volume_id) "
                    "WHERE sv.session_id = ? ORDER BY v.label",
                    (session_id,),
                )
            ]
            if not kept:
                self._restore_key_ids(key_before)
                if session_dir.exists():
                    safe_remove_tree(session_dir)
                delete_empty_session(self._conn, session_id)
                _logger.error(
                    "Staging failed; no volume was staged, so burn session "
                    "%s and its staging directory were removed.", session_id,
                )
                return
            with contextlib.suppress(OSError):
                self._write_session_manifest(
                    session_id, session_dir,
                    [m for m in manifests if m.volume_label in kept],
                )
            _logger.error(
                "Staging stopped after %d of %d volume(s). Burn session %s "
                "keeps the volume(s) staged before the failure: %s. Burn "
                "them with 'lcsas burn --session %s --location <name>', or "
                "remove them with 'lcsas session abort %s'.",
                len(kept), planned, session_id, ", ".join(kept), session_id,
                session_id,
            )
        except Exception as exc:  # never hide the stage's own error
            _logger.error(
                "Could not clean up burn session %s after the failed stage: "
                "%s. See 'lcsas session list'.", session_id, exc,
            )

    def _restore_key_ids(self, key_before: Mapping[str, str] | None) -> None:
        """Put back the key files a failed stage recorded (pre-tag D4-1).

        Committed on its own, before the session is removed, so a later
        cleanup failure cannot lose it.  Never raises.
        """
        if not key_before:
            return
        from lcsas.db.repos import set_encryption_key_id
        try:
            for repo_id, key_id in key_before.items():
                set_encryption_key_id(self._conn, repo_id, key_id,
                                      commit=False)
            self._conn.commit()
        except Exception as exc:  # never hide the stage's own error
            _logger.error(
                "Could not put back the recorded key file of %s after the "
                "failed stage: %s. 'lcsas status' may not report the "
                "password change.", ", ".join(sorted(key_before)), exc,
            )

    def _refinalise_kept(
        self,
        session_id: str,
        session_dir: Path,
        snapshot_needs: dict[str, dict[str, frozenset[str]]],
        left_off_ctx: _LeftOffCtx | None = None,
    ) -> None:
        """Take off the kept volumes of a stopped stage the snapshots they
        cannot restore (#813), and the discs never made from their pack
        lists (#1231).

        The volumes were staged with every snapshot the whole planned
        session completes (#657).  When the stage stops part-way, a
        snapshot that needs a volume that was never staged would be
        "latest" on those discs and could not be restored.  Their pack
        lists (LCSAS_PACKS.txt) name the planned volumes too, and a
        restore would wait for a disc that does not exist: they keep only
        the labels of durable volumes and of the kept ones, and a pack
        left with none is dropped.  For each kept volume that changes:
        its recorded ISO hash is blanked first (an interrupted re-master
        is then refused by the burn, #665), the snapshot files are
        removed from its staging tree and its pack lists rewritten, and
        the ISO is mastered again (ECC included), for the media type its
        catalog row records (#1312: its own, not the session's).  A volume that cannot
        be mastered again is deleted, as a failed volume is; the kept
        set is then smaller, so the others are checked again against it
        (and mastered again if they change), until no volume is deleted.
        That ends: each round but the last deletes a volume.  A
        repository that was not filtered (no entry in *snapshot_needs*)
        keeps its snapshots.

        #1317: a kept volume staged for a location says how many newer
        backups its lists leave out (the set's marker, VOLUME_INFO.txt,
        volume_info.json).  Those were written for the whole planned
        session's list; with the list cut, the count is too low or
        missing.  *left_off_ctx* (the walk's snapshot times by repo_id,
        and each set's location in the stage) lets each round work the
        notes out again for what the kept volumes complete, and a volume
        whose three files say something else is rewritten and mastered
        again like the others.  So is one whose VOLUME_INFO.txt gives it
        a place in a session of another size ("Volume: 1 of 3 in its
        burn session"): the line is made true for the volumes kept.
        """
        while self._refinalise_round(session_id, session_dir,
                                     snapshot_needs, left_off_ctx):
            pass

    def _refinalise_round(
        self,
        session_id: str,
        session_dir: Path,
        snapshot_needs: dict[str, dict[str, frozenset[str]]],
        left_off_ctx: _LeftOffCtx | None = None,
    ) -> bool:
        """One round of :meth:`_refinalise_kept` over the volumes kept
        now.  True when a volume could not be mastered again and was
        deleted (stopping the round): the caller runs another."""
        rows = self._conn.execute(
            "SELECT sv.volume_id, sv.iso_path, v.label, v.media_type "
            "FROM session_volumes sv "
            "JOIN volumes v USING (volume_id) "
            "WHERE sv.session_id = ? ORDER BY v.label",
            (session_id,),
        ).fetchall()
        if not rows:
            return False
        allow: dict[str, set[str]] = {}
        kept_packs: set[str] = set()
        if snapshot_needs:
            placeholders = ",".join("?" * len(rows))
            kept_packs = {
                str(r[0]) for r in self._conn.execute(
                    f"SELECT p.sha256 FROM volume_packs vp JOIN packs p "
                    f"USING (pack_id) WHERE vp.volume_id IN ({placeholders})",
                    [r[0] for r in rows],
                )
            }
            allow = _complete_snapshots(snapshot_needs, kept_packs)
        discs = {str(r[2]) for r in rows} | {
            str(r[0]) for r in self._conn.execute(
                f"SELECT label FROM volumes WHERE status IN {DURABLE_SQL}",
            )
        }
        for place, (volume_id, iso_path, label, media_name) in enumerate(
                rows, start=1):
            staging_root = session_dir / str(label)
            iso_output = Path(iso_path)
            # #1317: the volume's place in the session as it now is (the
            # volumes kept, in label order): VOLUME_INFO.txt still says
            # "1 of 3" for a session that ended with fewer.
            position = (place, len(rows))
            try:
                extra = [
                    snap
                    for repo_id, keep in allow.items()
                    for snap in _snapshot_files(staging_root, repo_id)
                    if snap.name not in keep
                ]
                lists = [
                    path for path in sorted(
                        (staging_root / "metadata").glob(f"*/{PACK_LIST}"))
                    if any(lab not in discs
                           for _size, labels
                           in read_pack_list(path).packs.values()
                           for lab in labels)
                ]
                # #1317: what the volume should say its lists leave
                # out, when it says something else.
                notes = self._kept_left_off(
                    staging_root, snapshot_needs, kept_packs, left_off_ctx)
                injector = HolographicInjector(staging_root)
                moved = injector.session_position() not in (None, position)
                if not extra and not lists and notes is None and not moved:
                    continue
                # #1216: it looks hung otherwise, and a second Ctrl-C
                # here gives up the volumes that were finished.
                _logger.warning(
                    "Making the disc image of %s again, to fit the volumes "
                    "that were staged. This takes about as long as the "
                    "first time; do not interrupt it.", label,
                )
                update_session_volume_iso(
                    self._conn, session_id=session_id, volume_id=volume_id,
                    iso_path=str(iso_output), iso_sha256="",
                    iso_size_bytes=None,
                )
                iso_output.unlink(missing_ok=True)
                for snap in extra:
                    snap.unlink()
                for path in lists:
                    keep_pack_list_labels(path, discs)
                if notes is not None:
                    injector.rewrite_left_off(notes)
                if moved:
                    injector.rewrite_session_position(position)
                self._master_volume(
                    staging_root, iso_output, str(label), volume_id,
                    MediaType[str(media_name)], session_id,
                )
            except Exception as exc:
                self._conn.rollback()
                VolumeLifecycle(self._conn).stage_failed(volume_id)
                with contextlib.suppress(OSError):
                    unfinished_iso_path(iso_output).unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    iso_output.unlink(missing_ok=True)
                _logger.error(
                    "Volume %s could not be mastered again without the "
                    "snapshots whose packs are not all on the kept volumes "
                    "and the volumes never staged in its pack lists (%s); "
                    "it was removed.", label, exc,
                )
                return True
            _logger.warning(
                "Volume %s was mastered again without %d snapshot(s) whose "
                "packs are not all on the kept volumes%s.", label, len(extra),
                ", and without the volumes never staged in its pack lists"
                if lists else "",
            )
        return False

    def _kept_left_off(
        self,
        staging_root: Path,
        snapshot_needs: Mapping[str, Mapping[str, frozenset[str]]],
        kept_packs: set[str],
        left_off_ctx: _LeftOffCtx | None,
    ) -> list[LeftOffNote] | None:
        """#1317: the notes a kept volume's tree should carry now that
        its lists hold what *kept_packs* complete, or None when it
        carries exactly those already (also: a stage with no location,
        whose discs say nothing).

        The same rule as :meth:`_newer_left_off`, for the kept volumes'
        packs in place of the planned session's.  The set's name is the
        one the tree's note has for it, else the one in its marker in
        the tree, as the stage wrote it.
        """
        if left_off_ctx is None:
            return None
        times, located = left_off_ctx
        if not located:
            return None
        injector = HolographicInjector(staging_root)
        have = {n.repo_id: n for n in injector.left_off_notes()}
        want: list[LeftOffNote] = []
        for repo_id, location in sorted(located.items()):
            needs = snapshot_needs.get(repo_id)
            marker = read_repo_marker(staging_root / "metadata" / repo_id)
            if needs is None or marker is None:
                continue
            note = newer_left_off(needs, kept_packs, times.get(repo_id, {}))
            if note is not None:
                name = (have[repo_id].name if repo_id in have
                        else marker.get("name", repo_id))
                want.append(LeftOffNote(
                    repo_id=repo_id, name=name,
                    count=note.count, newest=note.newest, location=location))
        if {n.repo_id: n for n in want} == have:
            return None
        return want

    def _metadata_names(
        self,
    ) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]:
        """#1177: each mirror's index file names and snapshot file names,
        by repo_id.

        Taken just before :meth:`_snapshot_coverage` walks the mirrors,
        for every mirror (also one the walk cannot read: its metadata is
        copied onto the discs all the same).  The snapshot names are
        taken first: a backup writes its index files before its
        snapshot file, so every snapshot named has its index files
        named.  A mirror whose folders cannot be listed is left out,
        with a warning (its metadata is then copied whole); the mirror
        checks refuse an active repository's unreadable mirror.
        """
        index: dict[str, frozenset[str]] = {}
        snaps: dict[str, frozenset[str]] = {}
        for repo_id, mirror in sorted(self._get_mirror_paths().items()):
            try:
                snaps[repo_id] = metadata_file_names(mirror, "snapshots")
                index[repo_id] = metadata_file_names(mirror, "index")
            except OSError as exc:
                snaps.pop(repo_id, None)
                _logger.warning(
                    "Could not list the index and snapshot files in the "
                    "mirror %s (%s); its repository metadata is copied "
                    "whole, unchecked for a prune during the stage.",
                    mirror, exc,
                )
        return index, snaps

    def _refuse_index_changed(
        self,
        checked_index: Mapping[str, frozenset[str]],
        snapshot_needs: Mapping[str, object],
    ) -> None:
        """#1177: refuse the stage when the index of a mirror the walk
        read changed while it was read.

        The discs carry exactly the index files named before the walk,
        so the walk must have read exactly those: a file added (a
        backup, or a prune's new index) may hold what a snapshot it
        judged complete needs; one deleted, what it read.  Before any
        side effect.
        """
        from lcsas.db.repos import get_repo

        after, _snaps = self._metadata_names()
        changed = sorted(
            get_repo(self._conn, repo_id).name
            for repo_id in snapshot_needs
            if repo_id in checked_index
            and after.get(repo_id) != checked_index[repo_id]
        )
        if changed:
            raise MirrorIndexChangedError(
                "The mirror's index changed while stage chose the "
                "snapshots for the discs (a backup or prune ran): "
                + ", ".join(f"'{n}'" for n in changed)
                + ". Nothing was staged.",
                recovery_hint=MIRROR_INDEX_CHANGED_HINT,
            )

    def _snapshot_coverage(
        self, session_packs: set[str],
    ) -> tuple[dict[str, dict[str, frozenset[str]]],
               dict[str, list[LeftOutSnapshot]], dict[str, str],
               dict[str, SourceGap]]:
        """#657: which snapshot files may go on this session's discs.

        For every repository with a mirror, walk its snapshots once with
        the tier-3 reader and find, per snapshot, the packs it needs that
        are on no durable volume (#1292: in a stage with a location, on
        no durable volume with a disc in service there).  Returns ``(needs by repo_id: snapshot
        id -> those packs, left out by repo name, unchecked by repo name
        with the reason)``.  A snapshot is left out when *session_packs*
        do not hold all its needed packs; :meth:`_stage_volumes` decides
        per volume (#813).  Fourth, by repo name: #1191, the newest
        snapshot these discs carry and the other sources backed up
        within a day of it (:func:`latest_source_gap`), from the same
        walk.  A repository that cannot be checked (no
        password_file, or the walk fails) would not be filtered — every
        snapshot copied — so it is refused (#994 no password_file, #1082
        the walk raised; :class:`UncheckedSnapshotsError`) unless
        ``allow_unverified_repo_format`` is set or the repository is
        retired; then it is copied unfiltered and reported as unchecked.
        """
        from lcsas.db.queries import get_archived_pack_ids
        from lcsas.db.repos import REPO_STATUS_RETIRED, get_repo
        from lcsas.restore.restic_fallback import IntegrityError

        needs: dict[str, dict[str, frozenset[str]]] = {}
        left_out: dict[str, list[LeftOutSnapshot]] = {}
        unchecked: dict[str, str] = {}
        source_gaps: dict[str, SourceGap] = {}
        # #1231: the pack lists leave out what the walked index does not
        # list (a prune took it out of the set).
        self._index_packs = {}
        # #1317: each walked repository's snapshot times.
        self._snapshot_times = {}
        join = self._join()
        for repo_id, mirror in sorted(self._get_mirror_paths(join).items()):
            repo = get_repo(self._conn, repo_id)
            if not (mirror / "snapshots").is_dir():
                continue
            repo_cfg = join.table(repo_id)
            password_file = repo_cfg.password_file if repo_cfg else None
            if password_file is None or not password_file.is_file():
                # #994: unreadable, so unfiltered: every snapshot file
                # would go on these discs, some perhaps with packs on no
                # disc (#657), and the #946 gap check could not run.
                # Refused like an unproven format (FMT-03), unless the
                # owner chose allow_unverified_repo_format.  A retired
                # repository is never staged again (#1020) and may have
                # lost its table: its snapshot files are copied as before.
                if (not self._config.allow_unverified_repo_format
                        and repo.status != REPO_STATUS_RETIRED):
                    raise UncheckedSnapshotsError(_unchecked_message(
                        repo.name, repo_cfg, password_file,
                        repo.mirror_path))
                unchecked[repo.name] = "no password_file configured"
                continue
            on_discs = get_archived_pack_ids(self._conn, repo_id)
            # #1292: a stage with a location counts only the packs held
            # there, so its discs name only snapshots they restore alone.
            location = self._location_of(repo_id)
            held = (on_discs if location is None
                    else get_archived_pack_ids(self._conn, repo_id,
                                               location))
            try:
                cov = snapshot_coverage(mirror, password_file, held)
            except (IntegrityError, OSError, ValueError, KeyError) as exc:
                # #1082: fail closed, as #994 does for a missing
                # password_file: an unfiltered repository puts every
                # snapshot file on the discs (#657) and skips the #946
                # gap check.  Same override, same retired exemption.
                if (not self._config.allow_unverified_repo_format
                        and repo.status != REPO_STATUS_RETIRED):
                    raise UncheckedSnapshotsError(
                        _check_failed_message(repo.name, exc)) from exc
                unchecked[repo.name] = (
                    f"snapshot check failed: {type(exc).__name__}: {exc}")
                _logger.warning(
                    "Repository '%s': could not check which snapshots are fully "
                    "on discs (%s); every snapshot file is copied.",
                    repo.name, exc,
                )
                continue
            # #947: a tree that cannot be read although its pack is on a
            # burned disc: the mirror lost (or broke) that pack.  Never
            # report it as "packs not on any disc yet".  On a disc at any
            # location (#1292).
            damaged = cov.unreadable_tree_packs & on_discs
            if damaged:
                from lcsas.packs.mirror_damage import (
                    MirrorDamageError,
                    damage_message,
                    discs_holding,
                )
                raise MirrorDamageError(damage_message(
                    repo.name, discs_holding(self._conn, damaged),
                    unreadable=True,
                ))
            needs[repo_id] = dict(cov.missing)
            self._snapshot_times[repo_id] = dict(cov.times)
            if cov.index_packs is not None:
                self._index_packs[repo_id] = cov.index_packs
            rest = [
                LeftOutSnapshot(snapshot_id=sid, time=cov.times.get(sid, ""),
                                missing_packs=len(need - session_packs))
                for sid, need in cov.missing.items()
                if not need <= session_packs
            ]
            if rest:
                left_out[repo.name] = rest
            gap = latest_source_gap(cov, [
                sid for sid, need in cov.missing.items()
                if need <= session_packs])
            if gap is not None:
                source_gaps[repo.name] = gap
        return needs, left_out, unchecked, source_gaps

    def _refuse_waiting_gap(
        self,
        snapshot_needs: dict[str, dict[str, frozenset[str]]],
        session_packs: set[str],
    ) -> None:
        """#946: refuse the stage when a waiting session makes a gap.

        A snapshot is left off this session's discs when it needs packs
        that are neither on a durable volume nor in this session.  When
        every such pack sits on a volume that waits to be burned (never
        burned, or its disc failed its check and the ISO is kept to burn
        it again, #1216), burning both sessions would leave
        the highest-labelled disc without that snapshot, and no later
        ``stage`` would carry it: every pack is then archived.  So stop
        before anything is created and name the waiting session.

        Checked on every path (plain, ``--for-location``, consolidation).
        A snapshot that is also missing a pack held back by ``--min-fill``
        (or unreadable, ``?tree:``) is not refused here: a later stage
        carries it once those packs are staged.

        #1292: in a stage with a location, for the sets it stages
        (:meth:`_location_of`), only the volumes waiting to be burned
        for that location count.  A pack that waits only for
        another location is in this location's pool (#642 holds back
        only its own), so when it is missing here a ``--min-fill`` or
        ``--max-volumes`` trim kept it off, and the next stage for this
        location takes it: no gap for good.
        """
        waiting_by: dict[str | None, dict[str, tuple[str, str, str]]] = {}

        def waiting_for(location: str | None) -> dict[str, tuple[str, str, str]]:
            if location not in waiting_by:
                waiting_by[location] = self._waiting_pack_holders(location)
            return waiting_by[location]

        if not waiting_for(None):
            return
        from lcsas.db.repos import get_repo

        # waiting session -> repository name -> snapshot IDs it keeps off
        gaps: dict[str, dict[str, set[str]]] = {}
        for repo_id, needs in sorted(snapshot_needs.items()):
            waiting = waiting_for(self._location_of(repo_id))
            for snap_id, need in needs.items():
                missing = need - session_packs
                if not missing or not all(m in waiting for m in missing):
                    continue
                name = get_repo(self._conn, repo_id).name
                for m in missing:
                    session_id = waiting[m][1]
                    gaps.setdefault(session_id, {}).setdefault(
                        name, set()).add(snap_id)
        if not gaps:
            return
        from lcsas.burn.next_step import plan_burn

        labels: dict[str, set[str]] = {}
        locations: dict[str, set[str]] = {}
        for holders in waiting_by.values():
            for label, session_id, location in holders.values():
                labels.setdefault(session_id, set()).add(label)
                locations.setdefault(session_id, set()).add(location)
        # #1299: with a location, a later stage for it that has new packs
        # carries these snapshots too, so not "for good".
        off = ("off the new discs" if self._held_location is not None
               else "off the new discs for good")
        parts: list[str] = []
        for session_id, per_repo in sorted(gaps.items()):
            sets = ", ".join(f"{len(snaps)} snapshot(s) of '{name}'"
                             for name, snaps in sorted(per_repo.items()))
            location = (sorted(locations[session_id])[0]
                        if len(locations[session_id]) == 1 else "<location>")
            if self._killed_stage_sessions({session_id: []}):
                # #968: as 'status' says, a session whose stage was killed
                # hard must not be burned.
                parts.append(
                    f"The stage of burn session {session_id} "
                    f"({', '.join(sorted(labels[session_id]))}) did not "
                    f"finish, so it must not be burned. Staging now would "
                    f"leave {sets} {off}. Remove it "
                    f"(lcsas session abort {session_id}) and stage again."
                )
                continue
            # #1150: never a burn that 'burn' refuses: the fix of its
            # refusal instead, a split's or (O1 fork 1) any other.  At the
            # location its waiting volumes were staged for, as before the
            # burn plan: plan_burn's own (no location) differs when a
            # BURNED volume of the session was staged for another one.
            plan = plan_burn(self._conn, session_id, location)
            # #1299: its discs may have been burned with burn-iso, their
            # receipts not imported yet; 'session abort' would then delete
            # volumes that are on discs.
            failed, step = (
                ("", " ".join(r.receipt_fix or r.fix for r in plan.refusals))
                if plan.refused else self._waiting_gap_steps(
                    session_id, labels[session_id], plan.command))
            parts.append(
                f"Session {session_id} "
                f"({', '.join(sorted(labels[session_id]))}) is staged and "
                f"waits to be burned. {failed}Staging now would leave {sets} "
                f"{off}. {step}"
            )
        raise WaitingSessionGapError(" ".join(parts))

    def _waiting_gap_steps(
        self, session_id: str, waiting: Iterable[str], command: str,
    ) -> tuple[str, str]:
        """What :meth:`_refuse_waiting_gap` says of a session that
        ``burn`` takes (*command*): which of its *waiting* volumes had a
        disc that failed its check (#1216; "" when none did), and what to
        do.  The abort is offered as
        :func:`~lcsas.burn.next_step.on_their_way_steps` words it: not
        when it would be refused (:func:`half_burned`), and with no
        condition when every volume of the session without a disc had a
        failed one."""
        from lcsas.burn.next_step import failed_disc_labels

        no_disc = self._session_volumes_without_disc(session_id)
        names = [label for _vid, label, _status in no_disc]
        failed = failed_disc_labels(self._conn, sorted(waiting))
        note = (f"The last disc of {', '.join(failed)} failed its check, and "
                f"the ISO is kept to burn it again. " if failed else "")
        discard = f"discard it (lcsas session abort {session_id}). "
        if half_burned(self._conn, [vid for vid, _label, _status in no_disc]):
            discard = ""
        elif not failed:
            discard = (f"Only if none of its discs was burned, you can "
                       f"{discard}")
        elif len(failed_disc_labels(self._conn, names)) == len(names):
            discard = f"Or {discard}"
        else:
            discard = f"Only if no good disc of it was burned, you can {discard}"
        return note, (
            f"Burn it first ({command}). If its discs were burned on another "
            f"computer, import their receipts instead (lcsas catalog "
            f"import-receipts <receipt files>). {discard}Then stage again.")

    def _refuse_while_on_their_way(
        self, for_location: str, repo_ids: Sequence[str] | None,
    ) -> None:
        """Raise :class:`NothingToStageError` naming the never-burned
        volumes staged for *for_location* that hold packs it lacks, and
        the step for each (#1318); return when there is none.

        A stage for a location leaves those packs out (#642), so with
        nothing else to stage it said "No packs need staging." while
        ``location list`` showed the location behind: a session waiting
        to be burned, a receipt not imported or refused, a killed stage,
        a volume whose ISO is gone.  The plain stage names its waiting
        volumes the same way."""
        from lcsas.burn.next_step import on_their_way_steps
        from lcsas.db.queries import (
            waiting_pack_count,
            waiting_volumes_for_location,
        )

        found = waiting_volumes_for_location(
            self._conn, for_location, repo_ids or None)
        if not found:
            return
        sessions: dict[str, list[str]] = {}
        for label, session_id, _packs in found:
            sessions.setdefault(session_id, []).append(label)
        packs = waiting_pack_count(self._conn, for_location, repo_ids or None)
        where = "; ".join(
            f"{', '.join(labels)} in session {sid}" if sid
            else f"{', '.join(labels)} in no session"
            for sid, labels in sorted(sessions.items()))
        raise NothingToStageError(
            f"No packs need staging for {for_location} now, but "
            f"{for_location} is not up to date: {packs} pack(s) it lacks "
            f"are on volume(s) staged for it that have no disc recorded "
            f"yet ({where}). A stage does not take those packs again while "
            f"their volumes may still get a disc.",
            recovery_hint=on_their_way_steps(
                self._conn, sessions, for_location),
        )

    def _refuse_staged_for_unknown(
        self, packs: Sequence[Pack], for_location: str,
    ) -> None:
        """Refuse a ``--for-location`` stage that would take packs of a
        volume staged by LCSAS v1.0.0-rc7 or older and still waiting to be
        burned (#1204).

        Such a volume records the ``[defaults]`` location even when it
        was staged with ``--for-location``, so nothing says whether it is
        for *for_location*: if it is, staging its packs again masters a
        second set of discs of the same data.  The owner burns it, naming
        the location, imports its receipts, or discards it, first.  A
        volume whose disc failed verification counts while its ISO is
        kept to burn it again, as in
        ``get_unarchived_or_missing_at_location``.  No override.
        """
        from lcsas.db.first_disc import STAGED_FOR_UNKNOWN_SQL

        wanted = {p.sha256 for p in packs}
        if not wanted:
            return
        sessions: dict[str, set[str]] = {}
        for r in self._conn.execute(
            f"""SELECT p.sha256, v.label, sv.session_id
               FROM volumes v
               JOIN volume_packs vp ON vp.volume_id = v.volume_id
               JOIN packs p ON p.pack_id = vp.pack_id
               JOIN session_volumes sv ON sv.volume_id = v.volume_id
               WHERE {STAGED_FOR_UNKNOWN_SQL}
                 AND {holds_its_packs_sql(self._conn, "v")}"""
        ):
            if str(r["sha256"]) in wanted:
                sessions.setdefault(str(r["session_id"]), set()).add(
                    str(r["label"]))
        if sessions:
            from lcsas.burn.next_step import staged_for_unknown_stage_text

            found = {sid: sorted(labels) for sid, labels in sessions.items()}
            raise StagedForUnknownError(
                staged_for_unknown_stage_text(self._conn, found, for_location),
                found, for_location,
            )

    def _waiting_pack_holders(
        self, location: str | None = None,
    ) -> dict[str, tuple[str, str, str]]:
        """#946: packs on volumes that wait to be burned.

        #1292: with *location*, only the volumes staged for it (and those
        staged by rc7 or older, for no known location), the volumes
        whose packs ``--for-location`` holds back (#642).

        Pack SHA-256 -> (label, burn session, location) for every pack
        on a never-burned volume (STAGING/BURNING) of a burn session;
        not one whose disc failed verification and whose ISO is gone
        (:func:`~lcsas.db.pack_copies.released_after_failure`).
        Broader than
        :meth:`_hold_back_waiting` on purpose: a pack this stage does not
        take only matters when it is on such a volume, whichever path
        left it out (plain stage holds back the finished ones,
        ``--for-location`` every one staged for that location).

        Not the burn plan's :class:`~lcsas.burn.next_step.Why`, on
        purpose: ``Why`` says what one burn of one session does with
        each of its volumes at one location; this asks, of every pack,
        whether a volume that may still be burned holds it, whatever its
        ISO, its hash or its stage (#665, #862, #968 all still hold it
        until the session is aborted), and it names the volume's newest
        session.  A volume whose disc failed verification
        (:data:`~lcsas.burn.next_step.Why.RETRY`) is among them while its
        ISO is kept: its re-burn is still to come (#1216).
        """
        from lcsas.burn.next_step import ANY_LOCATION
        from lcsas.db.first_disc import STAGED_FOR_UNKNOWN_SQL

        # #1204: a volume staged by rc7 or older is for no known location,
        # never the [defaults] location it records.
        rows = self._conn.execute(
            f"""SELECT p.sha256, v.label,
                      CASE WHEN {STAGED_FOR_UNKNOWN_SQL} THEN '{ANY_LOCATION}'
                           ELSE v.location END AS location,
                      (SELECT sv.session_id FROM session_volumes sv
                       JOIN burn_sessions bs USING (session_id)
                       WHERE sv.volume_id = v.volume_id
                       ORDER BY julianday(bs.created_at) DESC, sv.rowid DESC
                       LIMIT 1) AS session_id
               FROM volumes v
               JOIN volume_packs vp ON vp.volume_id = v.volume_id
               JOIN packs p ON p.pack_id = vp.pack_id
               WHERE {holds_its_packs_sql(self._conn, "v")}
                 AND (? IS NULL OR v.location = ?
                      OR {STAGED_FOR_UNKNOWN_SQL})
               ORDER BY v.volume_id DESC""",
            (location, location),
        ).fetchall()
        return {
            str(r["sha256"]): (str(r["label"]), str(r["session_id"]),
                               str(r["location"] or ""))
            for r in rows if r["session_id"] is not None
        }

    def burn_session(
        self,
        session_ref: str = "latest",
        location: str = "Home_Shelf",
        device: str | None = None,
        skip_burn: bool = False,
        interactive: bool = True,
        reburn: bool = False,
    ) -> list[BurnReceipt]:
        """Burn the ISOs of a burn session to disc, tagged with a location.

        A volume that already has a verified disc in service at *location*
        is skipped (#814): re-running a PARTIAL burn session burns only
        the volumes that still need a disc there.  *reburn* burns those
        volumes again too (a new disc replaces the one recorded there).

        It carries out :func:`~lcsas.burn.next_step.plan_burn`: it raises
        ``BurnError`` before any catalog write when that plan is refused
        (with *skip_burn*, an ISO not on this computer is not refused).
        A volume whose ISO file is gone stops the burn when it is reached
        (``FileNotFoundError``, #968): the file is looked for then.

        Args:
            session_ref: Burn session ID or 'latest'.
            location: The location where the discs burned now will be kept.
            device: Optical device (overrides config).
            skip_burn: If True, skip physical burn (for testing).
            interactive: If True (default), pause before each physical
                burn so the owner can load a blank disc, and after each
                verified burn eject the tray and print the label to write.
                Forced off when ``skip_burn`` is set (no disc is touched).

        Returns:
            List of BurnReceipt objects.
        """
        session_id = resolve_session_id(self._conn, session_ref)
        device = device or self._config.optical_device

        # skip_burn never touches a disc, so it implies non-interactive
        # (protects cdemu/CI flows that pass skip_burn=True).  [FUP-01]
        prompt: OperatorPrompt = (
            self._prompt if interactive and not skip_burn
            else NullOperatorPrompt()
        )

        # The burn plan (#1155) is what this burn does, and what 'burn
        # --dry-run' and every hint that names this burn say.  Its
        # refusals come before any write and before the first prompt for
        # a blank disc: a session staged before a password split (#1009),
        # a stage that did not finish (#665, #862), a volume BURNING with
        # a disc recorded (#668), one that may not be burned (#905), an
        # ISO not on this computer (#958; skip_burn reads no ISO).
        from lcsas.burn.next_step import RefusalKind, Why, burn_command, plan_burn
        from lcsas.db.first_disc import staged_elsewhere

        plan = plan_burn(self._conn, session_id, location, reburn=reburn)
        refusals = [r for r in plan.refusals
                    if not (skip_burn and r.kind is RefusalKind.ISO_NOT_HERE)]
        split = [r for r in refusals if r.split is not None]
        if split:
            raise BurnError(" ".join(r.message for r in split))
        if refusals:
            raise refusals[0].error()

        # #668: a burn interrupted hard (killed, power loss) leaves its
        # volume in BURNING.  With no disc recorded it goes back to the
        # status it had before that burn, so this run burns it: STAGING,
        # or BURNED when an older LCSAS moved a BURNED volume to BURNING
        # (#810).  Only a burn that is not refused does that.
        for planned in plan.volumes:
            if planned.resets:
                recovered = VolumeLifecycle(
                    self._conn).burn_interrupted_recovered(planned.volume_id)
                _logger.warning(
                    "Volume %s was left BURNING by an interrupted burn; "
                    "resetting it to %s and burning it again.", planned.label,
                    recovered.status,
                )

        # #814: a volume with a verified disc at this location is done.
        if not reburn:
            for planned in plan.volumes:
                if planned.why is Why.DONE:
                    _logger.info(
                        "Volume %s already has a verified disc at %s; not "
                        "burning it again (use --reburn to replace that "
                        "disc).", planned.label, location,
                    )
            if not plan.to_burn:
                _logger.info(
                    "Every volume of burn session %s already has a verified "
                    "disc at %s. Nothing to burn.", session_id, location,
                )
                return []

        # The location is created (--create-location) only once every
        # check above has passed (#1086).
        ensure_location(self._conn, location)

        recorded_sv = {sv.volume_id: sv
                       for sv in get_session_volumes(self._conn, session_id)}
        session_vols = [recorded_sv[planned.volume_id] for planned in plan.to_burn]

        receipts: list[BurnReceipt] = []
        total = len(session_vols)

        for idx, sv in enumerate(session_vols, start=1):
            # Not blank unless skip_burn, which does not read it (above).
            iso_path = Path(sv.iso_path)
            vol = get_volume_by_id(self._conn, sv.volume_id)

            # FUP-01: owner checkpoint + blank-media pre-check BEFORE
            # the physical burn.  Both are no-ops under skip_burn.
            if not skip_burn:
                # #1312: the volumes of one session may be on different
                # disc sizes, so the blank is named with each.
                try:
                    self._ask_for_blank(
                        prompt, device, vol.label,
                        f"=== Disc {idx} of {total} — volume {vol.label} "
                        f"===\nInsert a BLANK disc into {device}: "
                        f"{media_type_text(vol.media_type)}.")
                except KeyboardInterrupt:
                    _logger.info(
                        "Stopped before volume %s: %d of %d disc(s) of this "
                        "run are burned and recorded. To go on: %s%s",
                        vol.label,
                        sum(r.verify_passed is not False for r in receipts),
                        total,
                        burn_command(
                            session_id, location, reburn=reburn,
                            allow_other_location=any(
                                staged_elsewhere(
                                    self._conn,
                                    get_volume_by_id(self._conn, v.volume_id),
                                    location)
                                for v in session_vols[idx - 1:])),
                        " (with --reburn it burns every volume of the "
                        "session again)" if reburn else "")
                    raise

            if not skip_burn and not iso_path.exists():
                raise FileNotFoundError(
                    f"ISO file missing for volume {vol.label}: {iso_path}. "
                    f"The session's staging area was cleaned "
                    f"('lcsas stage --clean') or the file was removed "
                    f"manually. To burn another disc, re-stage for the "
                    f"target location: "
                    f"{restage_command(location)} && "
                    f"lcsas burn --session latest --location {location}"
                )

            # A never-burned (STAGING) volume enters BURNING, committed,
            # and only it goes back to STAGING when the burn fails.  A
            # VERIFIED or lost volume gets another disc (#726); a BURNED
            # one stays BURNED for the whole burn (#810).  The lifecycle
            # decides; its Burn record carries that to the outcome.
            lifecycle = VolumeLifecycle(self._conn)
            burn = lifecycle.burn_started(sv.volume_id)
            # #1115: once the burn's outcome is committed, a later failure
            # must leave the volume as recorded; *step* names what failed.
            recorded = False
            step = "burning"
            disc_kept = False

            try:
                # Burn
                if not skip_burn:
                    self._xorriso.burn_iso(iso_path, device)
                # #727: one burn date for this disc.  The disc record, the
                # verify events and the burn receipt all carry it, so
                # 'catalog import-receipts' of this receipt on this
                # catalog sees it was already recorded.
                burn_date = utc_now()

                # Post-burn verification  [S1][BURN-04][FMA-03]
                # Step 1: PVD Volume ID must match the volume label
                # (wrong-disc guard).
                # Step 2: exact-length device read-back hashed against
                # the ISO SHA-256 recorded at stage time (it reads every
                # byte, so -check_media runs only with no hash, #1081)
                # — a readable
                # disc that doesn't carry the mastered image (wrong
                # disc, silent mis-burn, truncation) must never reach
                # VERIFIED.
                verify_passed = True
                verified_at: str | None = None
                self._check_event_id = None
                if not skip_burn:
                    verify_passed = self._verify_burned_disc(
                        sv, vol.label, device, location, iso_path,
                        event_date=burn_date,
                    )
                    if verify_passed:
                        verified_at = utc_now()

                if verify_passed:
                    # VERIFIED (a re-burn already is) in the same
                    # transaction as the disc row, with the verification
                    # evidence (BURN-04).
                    lifecycle.burn_succeeded(
                        burn, location=location, burn_date=burn_date,
                        iso_sha256=sv.iso_sha256 or None,
                        iso_size_bytes=sv.iso_size_bytes,
                        verified_at=verified_at,
                        check_event_id=self._check_event_id,
                    )
                else:
                    # A never-burned volume goes back to STAGING (#483):
                    # BURNED would count its packs as archived (FMA-01's
                    # DURABLE_VOLUME_STATUSES) with no verified disc behind
                    # them.  A re-burned volume keeps its status, a BURNED
                    # one stays BURNED (#810).
                    # BURN-05: a failed disc is not recorded. Recording one
                    # would satisfy the ACTIVE-disc location queries and
                    # `stage --for-location` would never re-stage these
                    # packs — a phantom disc in the catalog forever. The
                    # VERIFY_FAIL event carries the location for the
                    # audit trail.  #1207: a disc already in service
                    # there stays as it was, and the failure is recorded
                    # as the new disc's (VERIFY_FAIL_REBURN).
                    disc_kept = self._disc_kept_after_failed_burn(
                        sv.volume_id, vol.label, session_id, location)
                    lifecycle.burn_failed(
                        burn, location=location, burn_date=burn_date,
                        disc_kept=disc_kept,
                    )
                self._conn.commit()
                recorded = True

                # Build the burn receipt
                step = "building its burn receipt"
                from lcsas.db.volume_packs import get_pack_ids_for_volume
                pack_ids = get_pack_ids_for_volume(self._conn, sv.volume_id)

                receipt = BurnReceipt(
                    volume_label=vol.label,
                    volume_id=sv.volume_id,
                    session_id=session_id,
                    location=location,
                    device=device,
                    burn_date=burn_date,
                    iso_sha256=sv.iso_sha256 or "",
                    verify_passed=verify_passed,
                    pack_count=len(pack_ids),
                    pack_ids=pack_ids,
                    iso_size_bytes=sv.iso_size_bytes,
                    disc_kept=not verify_passed and disc_kept,
                )
                receipts.append(receipt)

                # FUP-01: persist this disc's burn receipt NOW (durable,
                # beside the master catalog), not only in the end-of-session
                # sweep — a mid-session crash then still leaves a burn receipt
                # for every disc actually burned.  The end-of-session writes below
                # are idempotent re-writes of the same files.
                step = "writing its burn receipt"
                self._write_durable_receipts([receipt], location)

            except BaseException as original_exc:
                if recorded:
                    # #1115: the disc (or its failed verification) is in
                    # the catalog; VERIFIED -> STAGING here would be
                    # refused and bury the real error.
                    stopped = self._stopped_after_record(
                        session_id=session_id, label=vol.label,
                        location=location, device=device, iso_path=iso_path,
                        verified=verify_passed, step=step, exc=original_exc,
                        more_to_burn=idx < total, receipts=receipts,
                        disc_kept=disc_kept,
                    )
                    if isinstance(original_exc, Exception):
                        raise stopped from original_exc
                    _logger.error("%s", stopped)
                    raise
                # BaseException: Ctrl-C during a burn must also return the
                # volume to STAGING, or the next run finds it BURNING (#668).
                # Only a volume this run moved to BURNING goes back; a
                # BURNED one never left BURNED (#810).
                try:
                    self._conn.rollback()
                    lifecycle.burn_stopped(burn)
                except Exception as cleanup_exc:
                    _logger.error(
                        "Error during exception cleanup: %s",
                        cleanup_exc,
                        exc_info=True,
                    )
                    raise original_exc from cleanup_exc
                # If at least one volume was burned, mark the burn session PARTIAL
                if receipts:
                    update_session_status(self._conn, session_id, "PARTIAL")
                raise original_exc

            # FUP-01: after a verified burn, eject the tray (best-effort)
            # and tell the owner exactly what to write on the disc — the
            # hand-written label is the only link from a physical disc back
            # to the catalog decades later.  Skipped on a failed verify
            # (the disc is suspect) and under skip_burn (no disc).
            if not skip_burn and receipt.verify_passed:
                if interactive and not eject_tray(device):
                    _logger.warning(
                        "Could not eject %s — remove the disc by hand.",
                        device,
                    )
                self._prompt_labeling(prompt, vol.label, location)

            # BURN-06: the ISO is deliberately NOT deleted here. The
            # documented multi-copy flow re-burns the same burn session at a
            # second location, which needs the ISO intact. Deletion is
            # the explicit `clean_session` / `abort_session` step.

        # Update burn session status — any failed verify leaves the burn
        # session PARTIAL so it can never masquerade as a completed set of
        # discs; re-running the burn at the same location is the way to
        # retry.  [BURN-05]  A failed re-burn that left the disc already
        # recorded there in service does not (#1207): the location still
        # has its disc of that volume.
        any_failed = any(not r.verify_passed and not r.disc_kept
                         for r in receipts)
        update_session_status(
            self._conn, session_id, "PARTIAL" if any_failed else "COMPLETE",
        )

        # Write burn receipts JSON — once into the session staging tree (a
        # convenience duplicate that dies with `stage --clean`) and once
        # durably beside the master catalog.  The disc catalog of this
        # burn session was mastered BEFORE this burn, so the durable file is
        # the only record of where this burn session's discs went that
        # survives both clean_session and the loss of the master catalog.
        # [BURN-08]
        session_vols_info = get_session_volumes(self._conn, session_id)
        try:
            if session_vols_info:
                from lcsas.db.sessions import recorded_path

                # A blank ISO path (#958): no staging tree here to copy into.
                first_iso = recorded_path(session_vols_info[0].iso_path)
                if first_iso is not None:
                    self._write_receipts(receipts, first_iso.parent, location)
            self._write_durable_receipts(receipts, location)
        except Exception as exc:
            # #1115: every disc of this run is already recorded, and its
            # receipt beside the catalog was written disc by disc above.
            raise BurnError(
                f"Every disc of this burn is recorded in the catalog and "
                f"its burn receipt was written beside the catalog; then "
                f"writing the burn receipts again at the end failed: {exc}",
                recovery_hint="Nothing needs burning again. Fix the cause "
                              "(free space?) if you want the copies in the "
                              "staging folder.",
            ) from exc

        return receipts

    def _stopped_after_record(
        self,
        *,
        session_id: str,
        label: str,
        location: str,
        device: str,
        iso_path: Path,
        verified: bool,
        step: str,
        exc: BaseException,
        more_to_burn: bool,
        receipts: list[BurnReceipt],
        disc_kept: bool = False,
    ) -> BurnError:
        """A burn stopped after its outcome was committed (#1115).

        The volume stays as recorded (VERIFIED with its disc, or as a
        failed verification left it): no cleanup.  The session's status
        is set as the end of :meth:`burn_session` would for the discs
        burned so far: PARTIAL if one failed verification and left its
        location with no disc of the volume (*disc_kept* false, #1207)
        or volumes are left to burn, else COMPLETE (a re-run that finds
        nothing to burn does not set it).  Returns the error to raise:
        what is recorded, which step failed and with what, and what to
        run.
        """
        failed = (not verified and not disc_kept) or any(
            not r.verify_passed and not r.disc_kept for r in receipts)
        status = "PARTIAL" if failed or more_to_burn else "COMPLETE"
        try:
            self._conn.rollback()
            update_session_status(self._conn, session_id, status)
        except Exception as status_exc:  # the catalog may be what failed
            _logger.warning("Could not set burn session %s to %s: %s",
                            session_id, status, status_exc)
        reason = str(exc) or exc.__class__.__name__
        if verified:
            done = (f"The disc of {label} was burned and verified, and is "
                    f"recorded at {location} in the catalog")
            receipt_dir = self.receipts_dir()
            # #1299: burn-iso refuses a location other than the staged-for
            # one, which a disc for one more location has.
            from lcsas.db.volumes import get_volume_by_label

            vol = get_volume_by_label(self._conn, label)
            other = (" --allow-other-location" if vol is not None
                     and vol.location and vol.location != location else "")
            hints = [
                "This disc does not need burning again.",
                f"Its burn receipt (the copy of this record that survives "
                f"losing the catalog) may be missing. Fix the cause, put "
                f"the disc back in the drive and write it: lcsas burn-iso "
                f"{iso_path} --verify-only --device {device} --emit-receipt "
                f"{receipt_dir}{os.sep} --location {location} --session "
                f"{session_id}{other}",
            ]
        elif disc_kept:
            done = (f"The new disc of {label} failed verification and is "
                    f"not recorded; the disc of it recorded at {location} "
                    f"is unchanged")
            hints = []
        else:
            done = (f"The disc of {label} failed verification; as "
                    f"recorded, no disc of it is at {location}")
            hints = []
        if more_to_burn:
            hints.append(
                f"Then burn the rest of the session: lcsas burn --session "
                f"{session_id} --location {location} (a volume that already "
                f"has a disc there is skipped).")
        return BurnError(
            f"{done}. Then {step} failed: {reason}",
            recovery_hint=" ".join(hints),
        )

    def _disc_kept_after_failed_burn(
        self, volume_id: int, label: str, session_id: str, location: str,
    ) -> bool:
        """Say that the disc burned for *location* failed its read-back,
        and what to run; True when a disc of the volume is still in
        service there (a re-burn failed, #1207).

        No disc was recorded for the new disc (BURN-05).  A disc already
        recorded at *location* is unchanged, so the location does not
        need the volume; the command to try again then needs ``--reburn``
        when that disc passed its check (``burn --session`` skips the
        volume otherwise, #814)."""
        from lcsas.db.volume_copies import (
            discs_of_volume_at,
            has_verified_disc_at,
        )

        retry = f"lcsas burn --session {session_id} --location {location}"
        if not discs_of_volume_at(self._conn, volume_id, location,
                                  ("ACTIVE",)):
            _logger.error(
                "Burn at %s FAILED verification for %s. NO disc "
                "was recorded — this location still needs this "
                "volume. Inspect the disc/drive and re-run: %s",
                location, label, retry,
            )
            return False
        if has_verified_disc_at(self._conn, volume_id, location):
            retry += " --reburn"
        _logger.error(
            "Burn at %s FAILED verification for %s. The new disc was not "
            "recorded; the disc of it already recorded at %s is "
            "unchanged and still in service. Inspect the disc/drive and, "
            "to try again: %s",
            location, label, location, retry,
        )
        return True

    def _ask_for_blank(
        self, prompt: OperatorPrompt, device: str, label: str, ask: str,
    ) -> None:
        """Ask for a blank disc and check that it is one.  A disc that is
        not blank (the one just burned, still in the drive) is asked for
        again, twice, before the burn stops; with ``--no-prompt`` nobody
        can change it, so it stops at once."""
        tries = 1 if isinstance(prompt, NullOperatorPrompt) else 3
        for left in range(tries - 1, -1, -1):
            prompt.checkpoint(ask)
            try:
                self._assert_blank_media(device, label)
                return
            except InputError as exc:
                if not left:
                    raise
                ask = f"{exc}"

    def _assert_blank_media(self, device: str, label: str) -> None:
        """Refuse to burn onto a disc that already carries data (FUP-01).

        Converts the "forgot to swap the just-burned disc" mistake from a
        raw CalledProcessError + PARTIAL burn session into a clean, retryable
        error BEFORE any burn or status transition.  ``unknown`` (an odd
        drive we cannot classify) warns and proceeds rather than bricking
        the burn; ``no_media`` is left to ``burn_iso``'s own diagnostics.
        """
        status = self._xorriso.media_status(device)
        if status is MediaStatus.CLOSED:
            raise InputError(
                f"Disc in {device} is not blank (it already contains data) "
                f"— cannot burn {label}. Remove it and insert a blank disc."
            )
        if status is MediaStatus.UNKNOWN:
            _logger.warning(
                "Could not determine the media status of %s before burning "
                "%s — proceeding anyway.", device, label,
            )

    def _prompt_labeling(
        self, prompt: OperatorPrompt, label: str, location: str,
    ) -> None:
        """Tell the owner what to hand-write on the disc just burned."""
        prompt.checkpoint(f"Burn VERIFIED. {write_on_disc_text(label, location)}")

    def _verify_burned_disc(
        self,
        sv: SessionVolume,
        label: str,
        device: str,
        location: str,
        iso_path: Path,
        event_date: str | None = None,
    ) -> bool:
        """Post-burn verification of the disc in *device* (BURN-04 +
        FMA-03).

        Step 1 — PVD Volume ID must equal the volume label (wrong-disc
        guard).
        Step 2 — read back exactly the recorded ISO byte length from the
        device and compare its SHA-256 to the hash recorded at stage
        time.  That reads every byte of the image, so it proves
        readability too; ``xorriso -check_media`` runs only for a volume
        with no hash on record and no ISO to hash (#1081).
        ``-check_media`` alone never grants a pass when a hash is on
        record: any readable disc sitting in the tray would pass it.
        The steps are :func:`~lcsas.burn.disc_check.check_disc`, as
        ``burn-iso`` and ``verify`` run them.

        Records VERIFY_PASS/VERIFY_FAIL events with ``commit=False``
        (the caller owns the transaction; the pass's event id is kept in
        ``_check_event_id`` for the disc it records, #1183), dated
        *event_date* when given:
        the burn passes the disc's burn date, the ``burn_date`` of its
        receipt, so a replayed receipt is seen as imported (#727).  Returns True only when every
        applicable step passed.
        """
        def fail(detail: str) -> bool:
            add_event(
                self._conn, sv.volume_id, "VERIFY_FAIL",
                location=location, event_date=event_date, detail=detail,
                commit=False,
            )
            return False

        def image() -> RecordedImage:
            expected_hash = sv.iso_sha256
            if not expected_hash:
                if iso_path.exists():
                    # Only a re-burn reaches this: the burn plan refuses
                    # a never-burned volume with no hash (#665), so the
                    # #370 crash case never burns.  A VERIFIED volume from
                    # a pre-Phase-13 session has no hash but may still
                    # have its ISO: re-hash it for a full read-back
                    # comparison instead of downgrading to
                    # readability-only (#699 kept this).
                    expected_hash = sha256_file(iso_path)
                else:
                    # Genuine pre-Phase-13 row (no hash ever recorded) AND
                    # the ISO is gone: readability is all the evidence
                    # available — preserve old semantics.  Only here does
                    # -check_media run: the hash read-back reads every
                    # byte of the image, so a second full pass would only
                    # add hours and a timeout that rolled back a good
                    # disc (#1081).
                    return RecordedImage(
                        None, None,
                        check_media=lambda: self._xorriso.verify_disc(device),
                    )
            iso_size = sv.iso_size_bytes
            if iso_size is None and iso_path.exists():
                # Pre-v7 session row: the ISO file is still around — take
                # the authoritative length from it.
                iso_size = iso_path.stat().st_size
            return RecordedImage(expected_hash, iso_size)

        check = check_disc(self._xorriso, device, label, image,
                           read_device=self._device_reader)
        found = check.found
        if found is Found.WRONG_DISC:
            # Disc identity: the PVD Volume ID was written from the volume
            # label at mastering time, so a mismatch means the disc in the
            # drive is not this volume at all (wrong disc never swapped,
            # or a silently failed burn left an old disc behind).  [FMA-03]
            return fail(
                f"Disc in {device} identifies as '{check.disc_id}' — "
                f"expected '{label}'. Wrong disc?"
            )
        if found is Found.NO_HASH_READ_FAILED:
            return fail("Post-burn read-back failed")
        if found is Found.NO_HASH_READ_OK:
            self._check_event_id = add_event(
                self._conn, sv.volume_id, "VERIFY_PASS",
                location=location,
                event_date=event_date,
                detail="Post-burn read-back (no hash on record)",
                commit=False,
            ).event_id
            return True
        if found is Found.NO_SIZE:
            _logger.warning(
                "cannot device-verify %s: no recorded ISO size "
                "(pre-upgrade session) and the ISO file is gone — "
                "-check_media alone never grants VERIFIED when a hash "
                "is on record",
                label,
            )
            return fail(
                "device hash check impossible: no recorded ISO size "
                "(pre-upgrade session); -check_media alone is "
                "insufficient evidence"
            )
        if found is Found.READ_ERROR:
            return fail(f"device read-back failed: {check.error}")
        device_hash = check.device_sha256 or ""
        if found is not Found.MATCH:
            expected_hash = check.image.sha256 if check.image else ""
            return fail(
                f"device hash mismatch: expected {(expected_hash or '')[:8]}.., "
                f"got {device_hash[:8]}.."
            )

        self._check_event_id = add_event(
            self._conn, sv.volume_id, "VERIFY_PASS",
            location=location,
            event_date=event_date,
            detail=("Post-burn read-back + device hash match "
                    f"({device_hash[:8]}..)"),
            commit=False,
        ).event_id
        return True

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

        The burn receipts inside the staging tree die here too — that is
        fine: they are duplicates of the durable files under
        ``<db dir>/receipts/`` (:meth:`_write_durable_receipts`), which
        this method never touches.  [BURN-08]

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
        # only STAGED/PARTIAL/COMPLETE/CLEANED (no table rebuild for an
        # ABORTED value); the log carries the distinction.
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

    def _no_abort_note(self, sessions: Iterable[str]) -> str:
        """#1318: what a hint that offers ``session abort`` for waiting
        *sessions* adds for those whose abort is refused
        (:func:`half_burned`): burn them; "" when there is none."""
        from lcsas.burn.next_step import abort_flag

        half = sorted(s for s in sessions if abort_flag(self._conn, s))
        if not half:
            return ""
        return (
            f" Burn {', '.join(half)}, do not abort it: a volume of "
            f"{'that session' if len(half) == 1 else 'each of those sessions'}"
            f" has a disc in service at the location its waiting volumes "
            f"were staged for, and that disc lists backups whose packs are "
            f"on them ('lcsas session abort' refuses and says more)."
        )

    def _failed_disc_note(self, held: Mapping[str, list[str]]) -> str:
        """#1216: what a hint about the waiting volumes *held* adds for
        those whose last disc failed its check: the re-burn, as
        ``status`` names it; "" when there is none."""
        from lcsas.burn.next_step import failed_disc_steps

        steps = failed_disc_steps(
            self._conn, [v for labels in held.values() for v in labels])
        return f" {steps}" if steps else ""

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
        statuses = {
            int(r[0]): str(r[1]) for r in self._conn.execute(
                "SELECT v.volume_id, v.status FROM session_volumes sv "
                "JOIN volumes v USING (volume_id) WHERE sv.session_id = ?",
                (session_id,),
            )
        }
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
        from lcsas.log import get_logger
        logger = get_logger()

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
            logger.warning(lists_warning)

        summary.sources_released = self.clean_session(
            session_id, force=True, never_burned=never_burned,
            allow_incomplete_location=allow_incomplete_location,
        )

        if not strandable:
            # #968: no volume of it was left unburned, so the abort
            # deleted nothing from the catalog; it only cleaned the session.
            logger.info(
                "Cleaned session %s: it has no volume that was never burned, "
                "so nothing was deleted from the catalog and no pack "
                "returned to the unarchived pool. Its ISOs and staging "
                "folder were removed ('lcsas stage --clean' does the same).",
                session_id,
            )
            return summary

        logger.info(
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
        from lcsas.log import get_logger
        logger = get_logger()

        vol = self.abortable_volume(
            label, never_burned=never_burned,
            allow_incomplete_location=allow_incomplete_location)
        summary = self._reclaim_summary([vol.volume_id])
        summary.labels = [label]
        lists_warning = self.burned_siblings_warning([vol.volume_id])
        if lists_warning and not warned:
            logger.warning("%s%s", "[DRY RUN] " if dry_run else "",
                           lists_warning)
        if dry_run:
            logger.info(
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
            logger.info(
                "Returned %d consolidation source volume(s) to VERIFIED: %s",
                len(released), ", ".join(released),
            )

        logger.info(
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
            for vid, label, _status in self._session_volumes_without_disc(
                session_id)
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
            for vid, label, _status in self._session_volumes_without_disc(
                session_id)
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
        for vid, label, _status in self._session_volumes_without_disc(
                session_id):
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

    def _session_volumes_without_disc(
        self, session_id: str
    ) -> list[tuple[int, str, str]]:
        """(volume_id, label, status) of a burn session's STAGING, BURNING
        and BURNED volumes that have no ``volume_copies`` row."""
        rows = self._conn.execute(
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

    # -----------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------

    def _packs_by_sha256(self, pack_sha256s: list[str]) -> list[Pack]:
        """The catalog's packs with these SHA-256s, in the order given.

        Raises ValueError naming any SHA-256 the catalog does not know.
        """
        from lcsas.db.packs import get_pack_by_sha256

        packs: list[Pack] = []
        unknown: list[str] = []
        for sha in dict.fromkeys(pack_sha256s):
            pack = get_pack_by_sha256(self._conn, sha)
            if pack is None:
                unknown.append(sha)
            else:
                packs.append(pack)
        if unknown:
            raise InputError(
                f"{len(unknown)} pack(s) are not in the catalog: "
                + ", ".join(unknown[:5])
                + (" …" if len(unknown) > 5 else "")
            )
        return packs

    def _leave_out_retired(
        self,
        packs: list[Pack],
        for_location: str | None,
        repo_ids: list[str] | None,
        *,
        collection: str | None = None,
    ) -> tuple[list[Pack], list[str]]:
        """#1020: a stage never burns a retired repository again.

        #1318: for a stage of *collection*, *packs* is everything its
        location lacks, whatever repository, and nothing is refused: a
        collection never lists a retired repository, so its stage cannot
        burn those packs and has no way round a refusal.  Packs on no
        disc in service whose mirror is still there get a WARNING with
        the way to burn them.

        Its packs on a disc in service (a durable volume: the stage
        pool's own rule) are left out with a line saying where its discs
        are.  Its packs on no disc in service are refused while its
        mirror can still burn them (they would be lost with it), and left
        out with a WARNING once it is gone.  ``--repo`` naming a retired
        repository is refused.  Returns the packs left and the names of
        the retired repositories whose packs were left out.  Raises
        :class:`StagingError` before any side effect.
        """
        from lcsas.config.mirrors import (
            retired_mirror,
            retired_mirror_line,
            retired_table_step,
        )
        from lcsas.db.repos import REPO_STATUS_RETIRED, retired_backup_sets
        from lcsas.log import get_logger
        logger = get_logger()

        join = self._join()
        repos = list(join.repositories)
        retired = {r.repo_id: r for r in repos
                   if r.status == REPO_STATUS_RETIRED}
        if not retired:
            return packs, []
        where_to = for_location or "a location"
        again = "run this stage again and burn it"
        for rid in repo_ids or ():
            if rid in retired:
                repo = retired[rid]
                raise StagingError(
                    f"Repository '{repo.name}' is retired: a stage never "
                    "burns a retired repository again. "
                    + retired_mirror_line(join, repo,
                                          where=where_to, again=again))
        mine = [p for p in packs if p.repo_id in retired]
        if not mine:
            return packs, []

        held_ids: set[int] = set()
        ids = [p.pack_id for p in mine]
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            held_ids.update(int(r[0]) for r in self._conn.execute(
                f"""SELECT DISTINCT vp.pack_id FROM volume_packs vp
                   JOIN volumes v ON v.volume_id = vp.volume_id
                   WHERE v.status IN {DURABLE_SQL}
                     AND vp.pack_id IN ({",".join("?" * len(chunk))})""",
                chunk,
            ))
        flag = f" --for-location {for_location}" if for_location else ""
        live = sorted(r.name for r in repos if r.repo_id not in retired)
        order = sorted({p.repo_id for p in mine},
                       key=lambda rid: retired[rid].name)
        # Refusals first: nothing is said about the rest of a refused stage.
        for rid in order:
            repo = retired[rid]
            unheld = [p for p in mine
                      if p.repo_id == rid and p.pack_id not in held_ids]
            path = retired_mirror(join, repo) if unheld else None
            if path is None:
                continue
            if collection is not None:
                logger.warning(
                    "WARNING: %d pack(s) of retired repository '%s' are on "
                    "no disc in service, and a stage of collection '%s' "
                    "does not take them: a stage never burns a retired "
                    "repository. Its mirror is still at %s. To burn them, "
                    "%s, run 'lcsas repo activate %s', run 'lcsas stage%s "
                    "--repo %s --media <media type>' and burn, then run "
                    "'lcsas repo retire %s' and remove the table.",
                    len(unheld), repo.name, collection, path,
                    retired_table_step(join, repo), join.ref(rid), flag,
                    join.ref(rid), join.ref(rid),
                )
                continue
            other = (f" To stage your other repositories now, run: lcsas "
                     f"stage{flag} --repo {' '.join(live)}" if live else "")
            raise StagingError(
                f"Repository '{repo.name}' is retired, and {len(unheld)} of "
                "its pack(s) are on no disc in service. A stage never burns "
                "a retired repository, so they are not staged. Its mirror "
                f"is still at {path}. To burn them, "
                f"{retired_table_step(join, repo)}, run 'lcsas repo "
                f"activate {join.ref(rid)}', run 'lcsas stage{flag}' and "
                f"burn, then run 'lcsas repo retire {join.ref(rid)}' and "
                f"remove the table.{other}")
        sets = {rs.repo_id: rs for rs in retired_backup_sets(self._conn)}
        for rid in order:
            repo = retired[rid]
            unheld = [p for p in mine
                      if p.repo_id == rid and p.pack_id not in held_ids]
            held = [p for p in mine
                    if p.repo_id == rid and p.pack_id in held_ids]
            if unheld and (collection is None
                           or retired_mirror(join, repo) is None):
                logger.warning(
                    "WARNING: %d pack(s) of retired repository '%s' are on "
                    "no disc in service, and its mirror is gone, so they "
                    "cannot be burned again. Backups that need them cannot "
                    "be fully restored.", len(unheld), repo.name,
                )
            if held:
                rs = sets.get(rid)
                where = (f" {rs.where()}" if rs is not None
                         and rs.last_label is not None else "")
                logger.info(
                    "Not staging %d pack(s) of retired repository '%s'%s: a "
                    "stage never burns a retired repository again. Its packs "
                    "stay on the discs%s. %s",
                    len(held), repo.name,
                    f" for {for_location}" if for_location else "", where,
                    retired_mirror_line(
                        join, repo, where=where_to,
                        # #1318: a collection's stage never takes them,
                        # active or not: the stage that does is named.
                        again=again if collection is None else (
                            f"run 'lcsas stage{flag} --repo "
                            f"{join.ref(rid)} --media <media type>' and "
                            f"burn it")),
                )
        return ([p for p in packs if p.repo_id not in retired],
                [retired[rid].name for rid in order])

    def _gather_packs_for_staging(
        self,
        for_location: str | None = None,
        repo_ids: list[str] | None = None,
    ) -> list[Pack]:
        """Gather packs that need to be staged.

        If for_location is set, returns packs missing at that location.
        Otherwise, returns globally unarchived packs.
        """
        if for_location:
            packs = get_unarchived_or_missing_at_location(
                self._conn, for_location,
            )
            if repo_ids:
                packs = [p for p in packs if p.repo_id in repo_ids]
            return packs
        if repo_ids:
            return [p for rid in repo_ids
                    for p in get_unarchived_packs(self._conn, rid)]
        return get_unarchived_packs(self._conn)

    def _killed_stage_sessions(
        self, held: dict[str, list[str]],
    ) -> dict[str, list[str]]:
        """The sessions of *held* whose stage was killed hard (#862):
        :func:`unfinished_stage_refusal` refuses to burn them.

        The same check as the burn plan's
        :data:`~lcsas.burn.next_step.RefusalKind.STAGE_UNFINISHED`, made
        apart on purpose: a stage needs only this fact of each session
        it holds back, and says it in its own words (do not burn it,
        abort it), not as a burn's refusal; the plan would also ask a
        killed session's other refusals and each volume's
        :class:`~lcsas.burn.next_step.Why`, which a stage does not
        need."""
        from lcsas.db.sessions import get_session, recorded_path

        killed: dict[str, list[str]] = {}
        for sid, labels in held.items():
            session_dir = recorded_path(get_session(self._conn, sid).staging_dir)
            if (session_dir is not None
                    and unfinished_stage_refusal(session_dir, sid) is not None):
                killed[sid] = labels
        return killed

    def _refused_burns(
        self, held: Mapping[str, list[str]],
    ) -> dict[str, BurnPlan]:
        """The burn plans of the waiting sessions in *held* that ``burn``
        refuses as staged before a password split (#1155), by session ID
        in order: each as ``lcsas burn --session <id>`` would burn it.  A
        plan refused for another reason is not among them
        (:attr:`~lcsas.burn.next_step.BurnPlan.split_refused`)."""
        from lcsas.burn.next_step import plan_burn

        plans = {sid: plan_burn(self._conn, sid) for sid in sorted(held)}
        return {sid: plan for sid, plan in plans.items()
                if plan.split_refused}

    def _hold_back_waiting(
        self, packs: list[Pack],
    ) -> tuple[list[Pack], dict[str, list[str]]]:
        """Drop the packs that sit on a volume waiting to be burned (#672).

        A volume is waiting when it was never burned (STAGING/BURNING),
        its staging finished (the ISO hash is recorded, #665) and its ISO
        is still in the staging area: one whose disc failed verification
        too, for it is to be burned again (#728, #1216).  Returns the
        remaining packs and the waiting volumes'
        labels per burn session.

        Not the burn plan's :class:`~lcsas.burn.next_step.Why`, on
        purpose: this asks, of each pack, whether a volume on its way to
        a disc holds it, across every session (the volume's newest one),
        for any location.  ``Why`` asks what one burn at one location
        does with each volume of one session.  A session whose stage was
        killed (#862) is
        held here and said apart (:meth:`_killed_stage_sessions`).
        """
        from lcsas.db.sessions import staged_iso_present, staging_incomplete

        rows = self._conn.execute(
            f"""SELECT v.volume_id, v.label,
                      (SELECT sv.session_id FROM session_volumes sv
                       JOIN burn_sessions bs USING (session_id)
                       WHERE sv.volume_id = v.volume_id
                       ORDER BY julianday(bs.created_at) DESC, sv.rowid DESC
                       LIMIT 1) AS session_id
               FROM volumes v
               WHERE {holds_its_packs_sql(self._conn, "v")}
               ORDER BY v.label"""
        ).fetchall()
        waiting: dict[int, tuple[str, str]] = {}
        for r in rows:
            vid = int(r["volume_id"])
            if r["session_id"] is None:
                continue
            if staging_incomplete(self._conn, vid):
                continue
            if not staged_iso_present(self._conn, vid):
                continue
            waiting[vid] = (str(r["label"]), str(r["session_id"]))
        if not waiting:
            return packs, {}

        placeholders = ",".join("?" * len(waiting))
        held_rows = self._conn.execute(
            # Of two that hold a pack, the older is named: the other
            # has an extra copy of it (#1322).
            f"SELECT pack_id, volume_id FROM volume_packs "
            f"WHERE volume_id IN ({placeholders}) "
            f"ORDER BY volume_id DESC",
            list(waiting),
        ).fetchall()
        holder = {int(r["pack_id"]): int(r["volume_id"]) for r in held_rows}
        remaining: list[Pack] = []
        held: dict[str, list[str]] = {}
        for p in packs:
            on_volume = holder.get(p.pack_id)
            if on_volume is None:
                remaining.append(p)
                continue
            label, session_id = waiting[on_volume]
            labels = held.setdefault(session_id, [])
            if label not in labels:
                labels.append(label)
        return remaining, held

    def plan_volumes(
        self, packs: list[Pack], media_type: MediaType,
    ) -> list[PlannedVolume]:
        """The volumes :meth:`stage` makes of exactly *packs*, with no
        side effect: the measured reserve (#811) and the same bin-packing
        (:mod:`lcsas.burn.planning`).

        ``lcsas consolidate`` previews with it, so the volume count it
        shows is the one ``consolidate --execute`` stages (#862).  Raises
        as :meth:`stage` does when the packs cannot fit.
        """
        reserve, measured = planning.metadata_reserve(
            packs, media_type,
            configured_bytes=self._config.metadata_reserve_bytes,
            measure=self._measure(media_type),
        )
        return planning.plan_volumes(
            packs, media_type, reserve=reserve, measured=measured,
            configured_bytes=self._config.metadata_reserve_bytes,
        ).volumes

    def _measure(self, media_type: MediaType) -> planning.Measure:
        """Measures the disc metadata of a stage on *media_type* (#811):
        :func:`~lcsas.staging.metadata.measure_disc_metadata` on this
        catalog and its mirrors, the LCSAS source only on production
        media."""
        def measure(pack_count: int, volume_count: int) -> DiscMetadataSize:
            return measure_disc_metadata(
                self._conn, self._get_mirror_paths(),
                pack_count=pack_count, volume_count=volume_count,
                with_source=not media_type.is_test,
            )
        return measure

    def _write_session_manifest(
        self,
        session_id: str,
        session_dir: Path,
        manifests: list[BurnManifest],
    ) -> Path:
        """Write session.json manifest to the burn session directory.

        Written last by :meth:`stage` (and by :meth:`_after_failed_stage`
        for the volumes it keeps), it marks the session's stage finished
        (:func:`unfinished_stage_refusal`).

        Its ``media_type`` is the burn session's: the type the volumes
        were planned on.  #1312: each volume has its own beside it, as
        the last one may be on a smaller type.
        """
        manifest_data = {
            "session_id": session_id,
            "created_at": datetime.now(UTC).isoformat(),
            "media_type": get_session(self._conn, session_id).media_type,
            "status": "STAGED",
            "volumes": [
                {
                    "volume_id": m.volume_id,
                    "label": m.volume_label,
                    "uuid": m.volume_uuid,
                    "media_type": m.media_type.name,
                    "iso_path": str(m.iso_path) if m.iso_path else "",
                    "staging_path": str(m.staging_path),
                    "total_data_bytes": m.total_data_bytes,
                    "pack_count": len(m.selected_packs),
                    "pack_ids": [p.pack_id for p in m.selected_packs],
                }
                for m in manifests
            ],
        }
        # #1299: before session.json, which marks the stage finished: each
        # ISO's hash and staged-for location, for a burn on another
        # computer (burn-iso opens no catalog).
        self._write_iso_sidecars(session_id, manifests)
        # Written under another name and renamed: the file marks a
        # finished stage (#862), so a half-written one must never exist.
        manifest_path = session_dir / SESSION_MANIFEST
        work = manifest_path.with_suffix(".json.tmp")
        with open(work, "w", encoding="utf-8") as f:
            json.dump(manifest_data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(work, manifest_path)
        return manifest_path

    def _write_iso_sidecars(
        self, session_id: str, manifests: list[BurnManifest],
    ) -> None:
        """#1299: the ``.iso.staged`` file beside each finished ISO, from
        what the catalog records of it (:mod:`lcsas.burn.iso_sidecar`).

        The location is the one ``catalog import-receipts`` asks of the
        volume's first disc."""
        from lcsas.burn.iso_sidecar import IsoSidecar

        recorded = {sv.volume_id: sv
                    for sv in get_session_volumes(self._conn, session_id)}
        for m in manifests:
            sv = recorded.get(m.volume_id)
            if m.iso_path is None or sv is None or not sv.iso_sha256:
                continue
            IsoSidecar(
                volume_label=m.volume_label,
                session_id=session_id,
                location=get_volume_by_id(self._conn, m.volume_id).location or "",
                iso_sha256=sv.iso_sha256,
                iso_size_bytes=sv.iso_size_bytes,
                media_type=m.media_type.name,
            ).write(m.iso_path)

    def _write_receipts(
        self,
        receipts: list[BurnReceipt],
        session_dir: Path,
        location: str,
    ) -> list[Path]:
        """Write burn receipt JSON files into the burn session's staging tree.

        These are convenience duplicates only: ``clean_session`` removes
        them along with the staging tree.  The permanent record is the
        file under ``<db dir>/receipts/`` written by
        :meth:`_write_durable_receipts`.  [BURN-08]
        """
        receipts_dir = session_dir / "receipts"
        ensure_dir(receipts_dir)

        paths: list[Path] = []
        for receipt in receipts:
            receipt_path = receipts_dir / (
                f"{receipt.volume_label}_{file_name_part(location)}.json"
            )
            receipt.write(receipt_path)
            paths.append(receipt_path)

        return paths

    def _write_durable_receipts(
        self,
        receipts: list[BurnReceipt],
        location: str,
    ) -> list[Path]:
        """Persist burn receipts beside the master catalog.  [BURN-08]

        Every disc of a burn session carries a disc catalog mastered BEFORE
        the burn session's burns, so the disc catalog can never say where
        the newest discs are kept.  These files — on the (backed-up)
        drive that holds the master catalog, outside the staging area — are
        the durable record of that provenance, and are what
        ``lcsas catalog import-receipts <db dir>/receipts/*.json``
        replays onto a rebuilt master catalog.
        """
        receipts_dir = self.receipts_dir()
        ensure_dir(receipts_dir)

        paths: list[Path] = []
        for receipt in receipts:
            # Same ':' sanitization as the session staging dir name.  A
            # failed disc's receipt is named with its burn date, so it
            # never replaces a good disc's (#1207).
            receipt_path = receipts_dir / durable_name_of(
                receipt.session_id or "", receipt.volume_label, location,
                receipt.verify_passed, receipt.burn_date,
            )
            receipt.write(receipt_path)
            # #1318: a receipt is kept as a file, not printed (CONTEXT.md).
            _logger.info(
                "Burn receipt: %s — kept beside the catalog; keep a copy of "
                "this file on another computer too: it records the disc if "
                "the catalog is lost.",
                receipt_path,
            )
            paths.append(receipt_path)

        return paths
