"""Pure data models for LCSAS catalog entities.

These are plain dataclasses with no catalog logic — they serve as
value objects passed between modules.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Volume:
    """A volume: a set of packs mastered together under one label.

    A volume exists as one ISO image and as zero or more discs.
    """

    volume_id: int
    label: str
    uuid: str
    media_type: str
    capacity_bytes: int
    used_bytes: int
    location: str
    status: str
    created_at: str
    closed_at: str | None
    verified_at: str | None


@dataclass(frozen=True)
class Pack:
    """One encrypted pack file from a repository."""

    pack_id: int
    sha256: str
    size_bytes: int
    repo_id: str
    is_pruned: bool
    created_at: str


@dataclass(frozen=True)
class Repository:
    """One backup repository, with its own password."""

    repo_id: str
    name: str
    mirror_path: str
    encryption_key_id: str
    created_at: str
    # 'active' | 'retired' (schema v10).  'retired' means the mirror is
    # gone for good, not merely unmounted — see lcsas.db.repos.
    # Catalogs older than v10 have no column and read back as 'active'.
    status: str = "active"
    # When a changed key file was recorded (schema v13, #1302): volumes
    # made before it may open only with the old password.  None: no change is on
    # record, or an older catalog.
    key_changed_at: str | None = None


@dataclass(frozen=True)
class Snapshot:
    """A point-in-time backup snapshot."""

    snapshot_id: str
    repo_id: str
    hostname: str
    timestamp: str
    paths: str      # JSON array
    tags: str        # JSON array
    description: str


@dataclass(frozen=True)
class Location:
    """A named place where discs are kept (e.g. Home_Shelf, Offsite_Safe)."""

    name: str
    created_at: str
    description: str


@dataclass(frozen=True)
class VolumeCopy:
    """One burned disc of a volume, kept at a specific location."""

    id: int
    volume_id: int
    location: str
    status: str
    burn_date: str
    notes: str
    iso_sha256: str | None
    last_verified_at: str | None
    media_serial: str
    # The ISO the disc was burned from: the volume's (db/volume_iso.py).
    iso_size_bytes: int | None = None
    # Schema v11 (#969): the disc's name across catalogs, and whether a
    # DESTROYED disc is lost rather than destroyed.  "" / False when read
    # from an older catalog (lost is then told by the fate NOTE).
    uuid: str = ""
    lost: bool = False

    @property
    def number(self) -> int:
        """The disc number the owner sees and types (``--disc-number``):
        the catalog row's id, unique in the archive (CONTEXT.md)."""
        return self.id


@dataclass(frozen=True)
class MetaDisc:
    """One burned meta disc and where it is kept (schema v11, #1009)."""

    id: int
    location: str
    status: str
    burn_date: str
    lcsas_version: str
    notes: str
    lost: bool = False


@dataclass(frozen=True)
class BurnSession:
    """A burn session: the volumes staged and burned together in one run."""

    session_id: str
    created_at: str
    media_type: str
    status: str
    staging_dir: str


@dataclass(frozen=True)
class SessionVolume:
    """Association between a burn session and a volume, with its ISO image path."""

    session_id: str
    volume_id: int
    iso_path: str
    iso_sha256: str | None
    # The volume's ISO (db/volume_iso.py): the hash is None while its stage
    # is not finished; the size is None when an LCSAS before schema v7
    # staged it.
    iso_size_bytes: int | None = None


@dataclass(frozen=True)
class VolumeEvent:
    """A lifecycle event for a volume (a verify, an ECC repair, etc.)."""

    event_id: int
    volume_id: int
    event_type: str
    event_date: str
    location: str | None
    detail: str
    #: The disc number of the disc the event is about (schema v12,
    #: #1183); None when no disc is named.
    disc_id: int | None = None

