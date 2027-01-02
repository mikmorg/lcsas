"""LCSAS configuration loading and settings."""

from __future__ import annotations

import logging
import math
import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from lcsas.config.media import MediaType, largest_media_type
from lcsas.utils.labels import generate_volume_label

_logger = logging.getLogger("lcsas")


@dataclass(frozen=True)
class LCSASConfig:
    """Central configuration for LCSAS.

    All paths are absolute. Relative paths in the TOML config file are
    resolved against the config file's parent directory.
    """

    # Core paths
    # [paths] mirror_base: the one mirror of a config with no [repos.*]
    # table; not read once there is one (#1222).
    mirror_base_path: Path
    staging_path: Path              # The staging area
    db_path: Path                   # The master catalog (catalog.db by default)

    # Defaults
    default_media_type: MediaType = MediaType.BD25
    default_location: str = "Home_Shelf"

    # Optional device paths
    optical_device: str = "/dev/sr0"

    # Volume label prefix
    label_prefix: str = "LCSAS"

    # Space kept free on each volume for the disc metadata during bin
    # packing (bytes).  A floor: stage measures the metadata and keeps
    # the larger of the two (#811).
    metadata_reserve_bytes: int = 104_857_600  # 100 MB

    # ── Password split (Shamir / SLIP-0039) defaults ─────────────
    # Default K-of-N split parameters for `lcsas password split`.  Bias toward
    # restorability (a backup's dominant risk is loss, not theft).
    key_threshold: int = 2          # K: shares needed to reconstruct
    key_shares: int = 5             # N: total shares produced
    # Whether THIS archive's password is actually split into shares.  Gates
    # the heir-facing share-combining instructions (PASSWORD_INFO / START_HERE):
    # K/N always carry defaults, so they alone don't indicate a real split.
    # All three are the archive-wide defaults: a repository's own
    # ``[repos.<name>]`` table may override each of them (#587, repo_split).
    key_split: bool = False

    # ── Format-drift gate (FMT-03) ───────────────────────────────
    # Stage refuses to master discs from a repository it cannot prove
    # restorable by the pinned recovery readers (config version 1-2 + an
    # in-process decode proof).  True stages anyway when a repository has
    # no password_file configured — strongly discouraged: such discs are
    # unproven at burn time and may be unrestorable.  Not a config key
    # (#1302): --allow-unverified-repo-format sets it for one run
    # (allow_unverified_formats).
    allow_unverified_repo_format: bool = False

    # #1322: ``lcsas stage`` fills the space left on its last volume with
    # extra copies of packs the location already has.  A collection's own
    # ``fill_last_volume`` overrides it.
    fill_last_volume: bool = True

    # Repository definitions (populated from config file)
    repositories: dict[str, RepositoryConfig] = field(default_factory=dict)

    # Collections (#701): [collections.<name>] tables, each a location +
    # media type + minimum fill + the repositories staged for it.
    collections: dict[str, CollectionConfig] = field(default_factory=dict)

    # ── Survivability / human documentation fields ───────────────
    # These appear on START_HERE.txt on every disc to help a non-
    # technical person understand the archive after the owner's death.
    archive_owner: str = ""
    archive_description: str = ""
    key_storage_hints: str = ""
    technical_contact: str = ""

    def repo_split(self, name: str) -> tuple[bool, int, int]:
        """``(split, K, N)`` in effect for repository *name* (#587).

        Each key set in the repository's ``[repos.<name>]`` table overrides
        the same key under ``[defaults]``; a name the config doesn't list
        gets the ``[defaults]`` values.
        """
        repo = self.repositories.get(name)
        if repo is None:
            return (self.key_split, self.key_threshold, self.key_shares)
        return (
            self.key_split if repo.key_split is None else repo.key_split,
            self.key_threshold if repo.key_threshold is None
            else repo.key_threshold,
            self.key_shares if repo.key_shares is None else repo.key_shares,
        )


@dataclass(frozen=True)
class RepositoryConfig:
    """Configuration for a single backup repository."""

    name: str
    mirror_path: Path               # e.g. /mnt/mirror/family
    password_file: Path | None = None
    # Per-repository password split (#587).  None = use the [defaults]
    # value; LCSASConfig.repo_split resolves the pair.
    key_split: bool | None = None
    key_threshold: int | None = None
    key_shares: int | None = None
    # Folders backed up into this repository (#701).  Descriptive only:
    # LCSAS does not run backups; it shows these so one file describes
    # the repository, and docker/lcsas-backup backs them up (#1302).  An
    # owner's own backup job does not read them, and they may be left
    # out.  They are never written to a disc.
    sources: tuple[str, ...] = ()


#: How long a disc may go unread before ``lcsas status`` says so, at a
#: location whose collection sets no ``verify_days``.
DEFAULT_VERIFY_DAYS = 365


@dataclass(frozen=True)
class CollectionConfig:
    """One ``[collections.<name>]`` table (#701).

    A collection is what one location is meant to hold: which
    repositories go there, on which media type, and how full the last
    volume of a stage must be.  ``lcsas stage --collection <name>``
    applies all four.

    #1312: ``media_types`` lists the disc types the owner has blanks
    for.  A stage plans its volumes on the largest and puts its last
    volume on the smallest listed type that holds it.
    """

    name: str
    location: str
    repos: tuple[str, ...]
    # The type its volumes are planned on: ``media_type``, or the
    # largest of ``media_types`` (of several of that size, the one
    # listed first).  None = the [defaults] media_type.
    media_type: MediaType | None = None
    # Percent of a volume's pack space (0 = no minimum).
    min_fill_pct: float = 0.0
    # Volumes staged per run (None = all of the plan, #965).
    max_volumes: int | None = None
    # #1312: the ``media_types`` list, in the order written.  Empty
    # when the table has ``media_type`` (a list of one) or neither key.
    media_types: tuple[MediaType, ...] = ()
    # #1322: fill the last volume with extra copies.  None = the
    # [defaults] fill_last_volume.
    fill_last_volume: bool | None = None
    # #1302: the most days between two read-backs of a disc kept there.
    # None = DEFAULT_VERIFY_DAYS.
    verify_days: int | None = None

    def __post_init__(self) -> None:
        if self.media_types and self.media_type is None:
            object.__setattr__(
                self, "media_type", largest_media_type(self.media_types))

    def media_for(self, default: MediaType) -> tuple[MediaType, ...]:
        """Every media type a volume of this collection may be on, in
        the order listed; *default* is the ``[defaults]`` media type."""
        if self.media_types:
            return self.media_types
        return (self.media_type or default,)


def _xdg_db_path() -> str:
    """Return the XDG-compliant default master catalog path.

    Uses ``$XDG_DATA_HOME/lcsas/catalog.db``, falling back to
    ``~/.local/share/lcsas/catalog.db``.
    """
    xdg = os.environ.get("XDG_DATA_HOME", "")
    if xdg:
        return str(Path(xdg) / "lcsas" / "catalog.db")
    return str(Path.home() / ".local" / "share" / "lcsas" / "catalog.db")


# Config keys renamed before v1.0.0 (#934): (section, old key, new key).
_RETIRED_KEYS = (
    ("paths", "database", "catalog"),
    ("defaults", "key_split", "split"),
    ("defaults", "key_threshold", "split_threshold"),
    ("defaults", "key_shares", "split_shares"),
    ("survivability", "key_storage_hints", "password_hints"),
)
_RETIRED_REPO_KEYS = (
    ("key_split", "split"),
    ("key_threshold", "split_threshold"),
    ("key_shares", "split_shares"),
)
# Config keys removed before v1.0.0, with what to do instead.
_REMOVED_KEYS = (
    # #1302: a config that has it switched the check off for good.
    ("defaults", "allow_unverified_repo_format",
     "delete the line. To stage a repository without the check, give that "
     "one 'lcsas stage' or 'lcsas consolidate --execute' "
     "--allow-unverified-repo-format"),
)
_REMOVED_REPO_KEYS = (
    # #1222: no command read it; the catalog records the key file itself.
    ("encryption_key_id", "delete the line"),
)


def retired_toml_key_errors(raw: dict[str, Any]) -> list[str]:
    """One error per retired config key, in the form ``[section] OLD was
    renamed: use NEW``, or ``[section] OLD was removed: WHAT TO DO``.  An
    old key is never ignored."""
    found: list[str] = []
    for section, old, new in _RETIRED_KEYS:
        table = raw.get(section, {})
        if isinstance(table, dict) and old in table:
            found.append(f"[{section}] {old} was renamed: use {new}")
    for section, old, instead in _REMOVED_KEYS:
        table = raw.get(section, {})
        if isinstance(table, dict) and old in table:
            found.append(f"[{section}] {old} was removed: {instead}")
    repos = raw.get("repos", {})
    if isinstance(repos, dict):
        for name, cfg in repos.items():
            if not isinstance(cfg, dict):
                continue
            for old, new in _RETIRED_REPO_KEYS:
                if old in cfg:
                    found.append(f"[repos.{name}] {old} was renamed: use {new}")
            for old, instead in _REMOVED_REPO_KEYS:
                if old in cfg:
                    found.append(f"[repos.{name}] {old} was removed: {instead}")
    return found


def unknown_toml_keys(raw: dict[str, Any]) -> list[str]:
    """Describe unknown TOML sections or keys (likely typos), one per line.

    load_config only warns about these, so a typo never blocks a command.
    `lcsas config check` treats them as errors (#515): a `[repo.x]`
    instead of `[repos.x]` otherwise reads as "valid" and `scan` quietly
    scans nothing.
    """
    found: list[str] = []

    known_sections = {
        "paths", "defaults", "repos", "survivability", "collections",
    }
    known_paths = {"mirror_base", "staging", "catalog"}
    known_defaults = {
        "media_type", "ecc_redundancy_pct", "location",
        "optical_device", "label_prefix", "metadata_reserve_mb",
        "split_threshold", "split_shares", "split",
        "fill_last_volume",
    }
    known_survive = {
        "archive_owner", "archive_description",
        "password_hints", "technical_contact",
    }
    known_repo_keys = {
        "mirror_path", "password_file", "split", "split_threshold",
        "split_shares", "sources",
    }

    unknown_sections = set(raw.keys()) - known_sections
    if unknown_sections:
        found.append(f"Unknown config sections: {sorted(unknown_sections)} (typo?)")

    unknown_paths = set(raw.get("paths", {}).keys()) - known_paths
    if unknown_paths:
        found.append(f"Unknown [paths] keys: {sorted(unknown_paths)} (typo?)")

    unknown_defaults = set(raw.get("defaults", {}).keys()) - known_defaults
    if unknown_defaults:
        found.append(f"Unknown [defaults] keys: {sorted(unknown_defaults)} (typo?)")

    unknown_survive = set(raw.get("survivability", {}).keys()) - known_survive
    if unknown_survive:
        found.append(f"Unknown [survivability] keys: {sorted(unknown_survive)} (typo?)")

    for repo_name, repo_cfg in raw.get("repos", {}).items():
        if isinstance(repo_cfg, dict):
            unknown_repo = set(repo_cfg.keys()) - known_repo_keys
            if unknown_repo:
                found.append(
                    f"Unknown [repos.{repo_name}] keys: {sorted(unknown_repo)} (typo?)"
                )
    collections = raw.get("collections", {})
    if isinstance(collections, dict):
        for coll_name, coll_cfg in collections.items():
            if isinstance(coll_cfg, dict):
                unknown_coll = set(coll_cfg.keys()) - set(_COLLECTION_TYPES)
                if unknown_coll:
                    found.append(
                        f"Unknown [collections.{coll_name}] keys: "
                        f"{sorted(unknown_coll)} (typo?)"
                    )
    return found


def _validate_toml_keys(raw: dict[str, Any]) -> None:
    """Warn about unknown TOML sections or keys (likely typos)."""
    for message in unknown_toml_keys(raw):
        _logger.warning("%s", message)


# Expected TOML type of each known key (#682), by section.  "str" keys take
# a quoted string, "int" a bare whole number, "number" a bare whole or
# decimal number, "bool" a bare true/false.
_PATHS_TYPES = {"mirror_base": "str", "staging": "str", "catalog": "str"}
_DEFAULTS_TYPES = {
    # Not ecc_redundancy_pct: it is ignored, whatever its value (#1228).
    "media_type": "str", "location": "str",
    "optical_device": "str", "label_prefix": "str",
    "metadata_reserve_mb": "number", "split_threshold": "int",
    "split_shares": "int", "split": "bool",
    "fill_last_volume": "bool",
}
_SURVIVE_TYPES = {
    "archive_owner": "str", "archive_description": "str",
    "password_hints": "str", "technical_contact": "str",
}
_REPO_TYPES = {
    "mirror_path": "str", "password_file": "str", "split": "bool",
    "split_threshold": "int", "split_shares": "int", "sources": "strlist",
}
_COLLECTION_TYPES = {
    "location": "str", "media_type": "str", "media_types": "strlist",
    "min_fill_pct": "number", "max_volumes": "int", "repos": "strlist",
    "fill_last_volume": "bool", "verify_days": "int",
}
_TYPE_WORDS = {
    "str": "a quoted string",
    "int": "a whole number without quotes",
    "number": "a number without quotes",
    "bool": "true or false without quotes",
    "strlist": 'a list of quoted strings, like ["a", "b"]',
}

# Largest share count `lcsas password split` makes (SLIP-0039 allows 16 shares).
MAX_KEY_SHARES = 16


def _type_ok(kind: str, value: object) -> bool:
    if kind == "str":
        return isinstance(value, str)
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "strlist":
        return isinstance(value, list) and all(
            isinstance(v, str) for v in value
        )
    # bool is an int subclass: `split_threshold = true` is not a number.
    if isinstance(value, bool):
        return False
    if kind == "int":
        return isinstance(value, int)
    return isinstance(value, (int, float))


def _type_errors(raw: dict[str, Any]) -> list[str]:
    """One message per known key whose value has the wrong TOML type (#682).

    Each message names the key and the type it needs, so the owner can fix
    the line instead of meeting a TypeError later (``split = "false"``
    used to read as true, ``split_threshold = "3"`` crashed `password split`).
    """
    errors: list[str] = []

    def check(where: str, table: object, types: dict[str, str]) -> None:
        if not isinstance(table, dict):
            return
        for key, kind in types.items():
            if key in table and not _type_ok(kind, table[key]):
                errors.append(
                    f"{where} {key} must be {_TYPE_WORDS[kind]}, "
                    f"not {table[key]!r}"
                )

    for section in ("paths", "defaults", "survivability", "repos",
                    "collections"):
        if section in raw and not isinstance(raw[section], dict):
            errors.append(f"[{section}] must be a table")
    check("[paths]", raw.get("paths", {}), _PATHS_TYPES)
    check("[defaults]", raw.get("defaults", {}), _DEFAULTS_TYPES)
    check("[survivability]", raw.get("survivability", {}), _SURVIVE_TYPES)
    repos = raw.get("repos", {})
    if isinstance(repos, dict):
        for name, repo_cfg in repos.items():
            check(f"[repos.{name}]", repo_cfg, _REPO_TYPES)
    collections = raw.get("collections", {})
    if isinstance(collections, dict):
        for name, coll_cfg in collections.items():
            if not isinstance(coll_cfg, dict):
                errors.append(f"[collections.{name}] must be a table")
                continue
            check(f"[collections.{name}]", coll_cfg, _COLLECTION_TYPES)
    return errors


def key_split_pair_error(threshold: int, shares: int) -> str | None:
    """Why *threshold*-of-*shares* is not a usable split, or None (#682).

    A split needs 2 <= K <= N <= 16; K = N = 1 means the password is not
    split.  ``lcsas password split`` checks its own -k/-n with the same rule.
    """
    if (threshold, shares) == (1, 1):
        return None
    if 2 <= threshold <= shares <= MAX_KEY_SHARES:
        return None
    return (
        f"{threshold}-of-{shares} is not a usable split: it needs "
        f"2 <= split_threshold <= split_shares <= {MAX_KEY_SHARES}, or "
        f"split_threshold = split_shares = 1 for no split"
    )


def load_config(config_path: Path) -> LCSASConfig:  # noqa: C901
    """Load LCSAS configuration from a TOML file.

    Example TOML structure::

        [paths]
        staging = "/mnt/staging"
        catalog = "/srv/lcsas/catalog.db"

        [defaults]
        media_type = "BD25"
        location = "Home_Shelf"
        optical_device = "/dev/sr0"
        label_prefix = "LCSAS"
        metadata_reserve_mb = 100
        fill_last_volume = true

        [survivability]
        archive_owner = "John Doe"
        archive_description = "Family photos, videos, and documents 2000-2025"
        # The hint is printed verbatim on EVERY disc, so it must point an heir
        # to the password without handing it to a disc thief — name a custodian,
        # not a findable place.  See docs/DISC_CONFIDENTIALITY.md.
        password_hints = "Sealed envelope with the family attorney (see my will)"
        technical_contact = "Jane Doe (jane@example.com) or any Linux-savvy IT professional"

        [repos.family]
        mirror_path = "/mnt/mirror/family"
        password_file = "/root/passwords/family.txt"
        # Optional, descriptive only (#701): the folders backed up into
        # this repository.  LCSAS does not run backups.
        sources = ["/srv/photos", "/srv/documents"]

        [repos.work]
        mirror_path = "/mnt/mirror/work"
        password_file = "/root/passwords/work.txt"
        # Optional: split only this repository's password (#587); each
        # key overrides the same [defaults] key for this repository.
        split = true
        split_threshold = 2
        split_shares = 3

        # Optional (#701): `lcsas stage --collection bank` stages family
        # and work for Bank_Box on MDISC100, holding back a last volume
        # that fills less than 90% of its pack space.
        [collections.bank]
        location = "Bank_Box"
        media_type = "MDISC100"
        min_fill_pct = 90
        repos = ["family", "work"]

        # Optional (#1312): the disc types there are blanks for, in place
        # of media_type.  Volumes are planned on the largest; the last
        # volume of a stage goes on the smallest listed type that holds
        # it, and min_fill_pct is measured on that type.
        [collections.shelf]
        location = "Home_Shelf"
        media_types = ["MDISC100", "MDISC50", "MDISC25"]
        repos = ["family", "work"]
        # Optional (#1302): `lcsas status` warns of a disc kept there that
        # was not read for this many days.  Default: 365.
        verify_days = 1095
    """
    config_path = config_path.resolve()
    base_dir = config_path.parent

    with open(config_path, "rb") as f:
        raw = tomllib.load(f)

    # A retired key is an error naming the new one, never ignored (#934).
    retired = retired_toml_key_errors(raw)
    if retired:
        raise ValueError("; ".join(retired))
    # Wrong value types are errors, named by key (#682).  _load_config_opt
    # turns the ValueError into a ConfigError: no traceback.
    type_errors = _type_errors(raw)
    if type_errors:
        raise ValueError("; ".join(type_errors))
    # Validate known sections and keys
    _validate_toml_keys(raw)

    paths = raw.get("paths", {})
    defaults = raw.get("defaults", {})

    def resolve(p: str) -> Path:
        """Make *p* absolute **without touching the filesystem**.

        Relative paths are joined to the config file's directory and
        normalised lexically rather than with ``Path.resolve()``:
        ``resolve()`` lstats every component, which on a stale NFS/CIFS
        mount blocks for the mount's timeout instead of returning.  Since
        every command now reads the config to find its catalog, that would
        hang commands that never touch the mirror at all (#427).  Absolute
        paths were already returned untouched, so this only makes the two
        branches consistent.
        """
        if not p.strip():
            raise ValueError("a path in lcsas.toml is empty; write the full "
                             "path, or remove the line")
        if p.startswith("~"):
            # It made a folder named "~" beside lcsas.toml, and for root
            # (cron) it would be another home folder.
            raise ValueError(f"'~' is not expanded in lcsas.toml: write the "
                             f"full path instead of '{p}'")
        path = Path(p)
        if path.is_absolute():
            return path
        return Path(os.path.normpath(base_dir / path))

    repos: dict[str, RepositoryConfig] = {}
    for repo_name, repo_cfg in raw.get("repos", {}).items():
        if not repo_name.strip():  # #1221: no command could name it
            raise ValueError(f'[repos."{repo_name}"] has no name')
        # Named errors, not a bare KeyError from repo_cfg["mirror_path"]
        # ("Unexpected error: 'mirror_path'", #515).  _load_config_opt
        # turns the ValueError into an actionable ConfigError.
        if not isinstance(repo_cfg, dict):
            raise ValueError(
                f"[repos.{repo_name}] must be a table with a mirror_path"
            )
        if "mirror_path" not in repo_cfg:
            raise ValueError(f"[repos.{repo_name}] has no mirror_path (required)")
        pw_file = repo_cfg.get("password_file")
        repo_split = repo_cfg.get("split")
        repos[repo_name] = RepositoryConfig(
            name=repo_name,
            mirror_path=resolve(repo_cfg["mirror_path"]),
            password_file=resolve(pw_file) if pw_file else None,
            key_split=None if repo_split is None else bool(repo_split),
            key_threshold=repo_cfg.get("split_threshold"),
            key_shares=repo_cfg.get("split_shares"),
            sources=tuple(repo_cfg.get("sources", ())),
        )

    collections = _load_collections(raw.get("collections", {}), repos)

    # NB: loading a config deliberately performs no I/O on the repository paths.
    # A missing mirror_path / password_file is reported by validate_config()
    # as a hard error, and every command that actually reads a mirror (scan,
    # stage, burn, restore plan/exec) gates on it via _validate_config_or_exit
    # — so probing here was pure duplication.  It was also a liability: after
    # bdcbd31 every command resolves its catalog through load_config, so a
    # stale mount turned `repo list` and `status` into a hang (#427).

    media_str = defaults.get("media_type", "BD25")
    try:
        media_type = MediaType[media_str.upper()]
    except KeyError as err:
        valid = [m.name for m in MediaType]
        raise ValueError(
            f"Unknown media type '{media_str}'. Valid: {valid}"
        ) from err

    # Survivability fields
    survive = raw.get("survivability", {})

    if "mirror_base" not in paths and not repos:
        _logger.warning(
            "Config: 'paths.mirror_base' not set in '%s'; "
            "defaulting to /mnt/mirror — set this explicitly to avoid surprises.",
            config_path,
        )
    if "staging" not in paths:
        _logger.warning(
            "Config: 'paths.staging' not set in '%s'; "
            "defaulting to /mnt/staging — set this explicitly to avoid surprises.",
            config_path,
        )
    if "ecc_redundancy_pct" in defaults:
        # Kept as a known key so old configs still load (#699), but it
        # does nothing: RS03 augmented images cannot take a redundancy
        # setting (man dvdisaster); the padding to the medium size IS the
        # redundancy.
        _logger.warning(
            "Config: '[defaults] ecc_redundancy_pct' in '%s' is ignored: "
            "the error-correction data fills the free space up to the disc "
            "size. Remove the line to silence this warning.",
            config_path,
        )

    reserve_mb = defaults.get("metadata_reserve_mb", 100)
    if not math.isfinite(reserve_mb):
        raise ValueError(f"[defaults] metadata_reserve_mb must be a number "
                         f"of megabytes, not {reserve_mb}")

    config = LCSASConfig(
        mirror_base_path=resolve(paths.get("mirror_base", "/mnt/mirror")),
        staging_path=resolve(paths.get("staging", "/mnt/staging")),
        db_path=resolve(paths.get("catalog", _xdg_db_path())),
        default_media_type=media_type,
        default_location=defaults.get("location", "Home_Shelf"),
        optical_device=defaults.get("optical_device", "/dev/sr0"),
        label_prefix=defaults.get("label_prefix", "LCSAS"),
        metadata_reserve_bytes=int(reserve_mb * 1_048_576),
        key_threshold=defaults.get("split_threshold", 2),
        key_shares=defaults.get("split_shares", 5),
        key_split=bool(defaults.get("split", False)),
        fill_last_volume=bool(defaults.get("fill_last_volume", True)),
        repositories=repos,
        collections=collections,
        archive_owner=survive.get("archive_owner", ""),
        archive_description=survive.get("archive_description", ""),
        key_storage_hints=survive.get("password_hints", ""),
        technical_contact=survive.get("technical_contact", ""),
    )
    problems = _split_and_mirror_errors(config)
    if problems:
        raise ValueError("; ".join(problems))
    return config


def _load_collections(
    raw: dict[str, Any],
    repos: dict[str, RepositoryConfig],
) -> dict[str, CollectionConfig]:
    """Build the ``[collections.<name>]`` tables (#701).

    Checked lexically, with no catalog: each collection needs a location
    and at least one repository, every repository it names must have a
    ``[repos.<name>]`` table, the media type must exist (``media_type``,
    or each of ``media_types``, #1312: never both, none twice) and the
    minimum fill must be 0 to 100.  Whether the location and the repositories are
    registered in the catalog is checked by ``lcsas config check`` and by
    ``lcsas stage --collection``.  _type_errors has already checked the
    value types.
    """
    errors: list[str] = []
    collections: dict[str, CollectionConfig] = {}
    for name, cfg in raw.items():
        where = f"[collections.{name}]"
        if not name.strip():  # #1221: no command could name it
            errors.append(f'[collections."{name}"] has no name')
            continue
        location = cfg.get("location", "")
        if not location:
            errors.append(f"{where} has no location (required)")
        names = list(dict.fromkeys(cfg.get("repos", [])))
        if not names:
            errors.append(
                f"{where} has no repos (required: a list of [repos.<name>] "
                f"names)"
            )
        unknown = [n for n in names if n not in repos]
        if unknown:
            errors.append(
                f"{where} repos names {', '.join(repr(n) for n in unknown)}, "
                f"which has no [repos.<name>] table"
            )
        media: MediaType | None = None
        media_str = cfg.get("media_type")
        if media_str is not None:
            try:
                media = MediaType[media_str.upper()]
            except KeyError:
                valid = ", ".join(m.name for m in MediaType)
                errors.append(
                    f"{where} media_type '{media_str}' is unknown. "
                    f"Valid: {valid}"
                )
        listed, list_errors = _collection_media_types(where, cfg)
        errors.extend(list_errors)
        if listed:
            media = None  # CollectionConfig takes the largest listed
        min_fill = cfg.get("min_fill_pct", 0)
        if not 0 <= min_fill <= 100:
            errors.append(
                f"{where} min_fill_pct must be between 0 and 100, "
                f"not {min_fill!r}"
            )
        max_volumes = cfg.get("max_volumes")
        if max_volumes is not None and max_volumes < 1:
            errors.append(
                f"{where} max_volumes must be 1 or more, not {max_volumes!r}"
            )
        verify_days = cfg.get("verify_days")
        if verify_days is not None and not 1 <= verify_days <= 36_500:
            errors.append(
                f"{where} verify_days must be from 1 to 36500 (days), "
                f"not {verify_days!r}"
            )
        collections[name] = CollectionConfig(
            name=name,
            location=location,
            repos=tuple(names),
            media_type=media,
            min_fill_pct=float(min_fill),
            max_volumes=max_volumes,
            media_types=listed,
            fill_last_volume=cfg.get("fill_last_volume"),
            verify_days=verify_days,
        )
    if errors:
        raise ValueError("; ".join(errors))
    return collections


def _collection_media_types(
    where: str, cfg: dict[str, Any],
) -> tuple[tuple[MediaType, ...], list[str]]:
    """The ``media_types`` list of one collection table and what is
    wrong with it (#1312).

    The disc types the owner has blanks for.  Each has its fixed size
    (:class:`MediaType`): a size cannot be set here, because every
    capacity is a rung of the error-correction layout.  ``media_type``
    in the same table, an empty list, an unknown name, a name given
    twice and a test type beside a real one are errors: a test type
    gets no error correction, and the last volume
    of a real archive must never land on one.
    """
    names = cfg.get("media_types")
    if names is None:
        return (), []
    errors: list[str] = []
    if "media_type" in cfg:
        errors.append(
            f"{where} has both media_type and media_types: keep one "
            f"(media_type = \"X\" means media_types = [\"X\"])"
        )
    if not names:
        errors.append(
            f"{where} media_types is empty (required: at least one media "
            f"type, like [\"MDISC100\", \"MDISC25\"])"
        )
    listed: list[MediaType] = []
    for name in names:
        try:
            media = MediaType[name.upper()]
        except KeyError:
            valid = ", ".join(m.name for m in MediaType)
            errors.append(
                f"{where} media_types '{name}' is unknown. Valid: {valid}"
            )
            continue
        if media in listed:
            errors.append(
                f"{where} media_types names {media.name} more than once"
            )
            continue
        listed.append(media)
    test = [m.name for m in listed if m.is_test]
    if test and len(test) < len(listed):
        errors.append(
            f"{where} media_types lists {', '.join(test)} beside real "
            f"disc types: a test type gets no error correction and is "
            f"for LCSAS's own tests only"
        )
    return tuple(listed), errors


def verify_days_at(config: LCSASConfig | None) -> dict[str, int]:
    """The most days a disc may go unread at each location a collection
    keeps discs at (#1302).  Of two collections at one location the
    shorter time counts; one without ``verify_days`` says
    :data:`DEFAULT_VERIFY_DAYS`."""
    days: dict[str, int] = {}
    for coll in config.collections.values() if config is not None else ():
        mine = coll.verify_days or DEFAULT_VERIFY_DAYS
        days[coll.location] = min(mine, days.get(coll.location, mine))
    return days


def tables_in_no_collection(config: LCSASConfig) -> list[str]:
    """The ``[repos.<name>]`` tables no collection lists in ``repos``
    (#1318), by name; empty when the config has no collections.

    ``lcsas stage --collection NAME`` stages only the repositories its
    table lists, so a repository added later and named in none reaches
    no disc: ``config check`` said "valid", ``status`` said to stage, and
    the stage said "No packs need staging."  The caller leaves out a
    repository that is retired (a collection must not list one).
    """
    if not config.collections:
        return []
    listed = {name for coll in config.collections.values()
              for name in coll.repos}
    return sorted(name for name in config.repositories if name not in listed)


def collections_listing(config: LCSASConfig, table: str) -> list[str]:
    """The names of the collections whose ``repos`` list names the
    ``[repos.<table>]`` table, sorted (#1314)."""
    return sorted(name for name, coll in config.collections.items()
                  if table in coll.repos)


def no_collection_warning(name: str) -> str:
    """What ``config check`` and ``status`` say of a table
    :func:`tables_in_no_collection` found."""
    return (
        f"repository '{name}' is in no collection: no [collections.<name>] "
        f"table lists it in repos, so 'lcsas stage --collection' never puts "
        f"its backups on a disc. Add '{name}' to the repos list of each "
        f"collection whose location is to hold it, then stage that "
        f"collection."
    )


def allow_unverified_formats(config: LCSASConfig, allow: bool) -> LCSASConfig:
    """*config* for one run of ``stage`` or ``consolidate`` (#1302):
    *allow* is its ``--allow-unverified-repo-format``."""
    return (replace(config, allow_unverified_repo_format=True) if allow
            else config)


def collection_password_errors(
    config: LCSASConfig, names: list[str] | None = None,
) -> list[str]:
    """Collection repositories without a readable password file (#701).

    A burn proves each repository restorable with its password file
    (FMT-03), so a collection repository needs one unless ``stage`` was
    given ``--allow-unverified-repo-format``.  A file that does not exist
    is already reported by validate_config.  *names* limits the check to
    those collections.
    """
    errors: list[str] = []
    for cname, coll in config.collections.items():
        if names is not None and cname not in names:
            continue
        for rname in coll.repos:
            repo = config.repositories.get(rname)
            if repo is None:
                continue  # the loader already refused this
            pw = repo.password_file
            if pw is None:
                if not config.allow_unverified_repo_format:
                    errors.append(
                        f"collection '{cname}': repository '{rname}' has no "
                        f"password_file"
                    )
            elif pw.exists() and not os.access(pw, os.R_OK):
                errors.append(
                    f"collection '{cname}': repository '{rname}': password_file "
                    f"is not readable: {pw}"
                )
    return errors


#: #1221: ``split = true`` with 1-of-1.
_ONE_SHARE = ("split = true with one share splits nothing: that share is the "
              "whole password. Set split_threshold and split_shares to 2 or more, "
              "or split = false")


def _split_and_mirror_errors(config: LCSASConfig) -> list[str]:
    """Impossible K/N pairs and shared mirror paths (#682).

    Checked in the loader, lexically (no I/O), so every command — not just
    `config check` — refuses a config that cannot work.
    """
    errors: list[str] = []
    problem = key_split_pair_error(config.key_threshold, config.key_shares)
    if problem is not None:
        errors.append(f"[defaults] split_threshold/split_shares: {problem}")
    elif config.key_split and config.key_shares == 1 and (
            not config.repositories or any(
                (r.key_split, r.key_threshold, r.key_shares)
                == (None, None, None) for r in config.repositories.values())):
        # Not when each repository's own table says otherwise.
        errors.append(f"[defaults] split_threshold/split_shares: {_ONE_SHARE}")
    for name, repo in config.repositories.items():
        if (repo.key_threshold is None and repo.key_shares is None
                and repo.key_split is None):
            continue  # uses [defaults], checked above
        split, k, n = config.repo_split(name)
        own_pair = not (repo.key_threshold is None and repo.key_shares is None)
        problem = key_split_pair_error(k, n) if own_pair else None
        if problem is None and split and n == 1:
            problem = _ONE_SHARE
        if problem is not None:
            errors.append(
                f"[repos.{name}] split_threshold/split_shares: {problem}"
            )
    # Two repositories on one mirror would make the catalog unable to tell
    # them apart (repositories are matched by mirror path first, #687).
    seen: dict[str, str] = {}
    for name, repo in config.repositories.items():
        key = os.path.normpath(str(repo.mirror_path))
        if key in seen:
            errors.append(
                f"[repos.{name}] mirror_path is the same as "
                f"[repos.{seen[key]}] mirror_path ({key}); each repository "
                f"needs its own mirror"
            )
        else:
            seen[key] = name
    return errors


def password_file_lines_warning(path: Path) -> str | None:
    """A warning when password file *path* has more than one line (#641).

    rustic, both restore tiers and ``lcsas password`` all take the first line
    as the password, so a key file of two lines (``openssl rand -base64
    64`` wraps its output) works, but its second line is ignored by every
    reader: the owner should know.  None when the file has one non-empty
    line, with or without trailing blank lines, or cannot be read (an
    unreadable file is reported elsewhere).
    """
    try:
        data = path.read_bytes()
    except OSError:
        return None
    lines = data.split(b"\n")
    if not any(line.strip() for line in lines[1:]):
        return None
    first_empty = not lines[0].rstrip(b"\r")
    return (
        f"password_file {path} has more than one line.  rustic and every "
        "LCSAS reader use only the first line as the password"
        + ("; its first line is EMPTY, so the password is empty" if first_empty
           else "")
        + ".  Put the password on one line."
    )


_BOM = b"\xef\xbb\xbf"


def password_typing_warnings(path: Path, *, multi_line: bool = False) -> list[str]:
    """One warning per thing in password file *path* that a person cannot
    type back from a card (#968).

    rustic and every LCSAS reader take the first line, less its line end,
    as the password, byte for byte: a byte-order mark, a space at either
    end and a tab are all part of it, and none shows on a card.  A letter
    outside ASCII may not be on the heir's keyboard, or may be typed as
    other bytes.  An empty password gets its own warning; *multi_line*
    says :func:`password_file_lines_warning` has already reported the
    file (with its empty first line).  Empty when the file cannot be read.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return []
    line = data.split(b"\n", 1)[0].removesuffix(b"\r")
    head = f"password_file {path}"
    notes: list[str] = []
    if line.startswith(_BOM):
        notes.append(
            f"{head} starts with a byte-order mark (an invisible mark some "
            "editors add). It is part of the password and nobody can type "
            "it. Save the file without a BOM (as plain UTF-8 or ASCII).")
        line = line[len(_BOM):]
    if not line:
        if not multi_line:
            notes.append(f"{head} is empty, so the password is empty.")
        return notes
    if line[:1].isspace() and line[:1] != b"\t":
        notes.append(
            f"{head}: the password begins with a space. The space is part of "
            "the password and does not show on a card.")
    if line[-1:].isspace() and line[-1:] != b"\t":
        notes.append(
            f"{head}: the password ends with a space. The space is part of "
            "the password and does not show on a card.")
    if b"\t" in line:
        notes.append(
            f"{head}: the password holds a tab, which is part of it and "
            "reads as spaces on a card.")
    if any(b > 0x7F for b in line):
        odd = sorted({c for c in line.decode("utf-8", "replace") if ord(c) > 0x7F})
        notes.append(
            f"{head}: the password holds a letter outside ASCII "
            f"({' '.join(odd)}), which another keyboard may not have or may "
            "type as other bytes.")
    return notes


def weak_password_warning(password: bytes) -> str | None:
    """Why *password* is easy to guess, as a warning, or None (#1220).

    Every burned disc carries the password-locked key files, so whoever
    has one can guess at the password for as long as they like (FUP-03).
    These are plain rules, not a measure of strength: they catch the
    common weak passwords, and a poor password can pass them.  Six or
    more different words make a passphrase, whatever its letters.
    """
    text = password.decode("utf-8", "replace")
    words = {w.lower() for w in re.split(r"[\s-]+", text) if len(w) >= 3}
    kinds = sum((
        any(c.islower() for c in text),
        any(c.isupper() for c in text),
        any(c.isdigit() for c in text),
        any(not c.isalnum() for c in text),
    ))
    if len(set(text)) < 6:
        why = "it repeats fewer than 6 different characters"
    elif len(words) >= 6:
        return None
    elif len(text) < 20:
        why = "it has fewer than 20 characters and is not 6 or more words"
    elif kinds == 1 and len(text) < 24:
        why = "it is short for a password of only one kind of character"
    else:
        return None
    return (
        f"Weak password: {why}. Every burned disc carries the "
        "password-locked key files, so whoever has a disc can guess at the "
        "password, offline and for ever. Use a generated passphrase of 7 or "
        "more random words. See docs/DISC_CONFIDENTIALITY.md."
    )


def validate_config(config: LCSASConfig) -> list[str]:
    """Validate an ``LCSASConfig`` and return a list of error strings.

    Returns an empty list when the configuration is valid.
    """
    errors: list[str] = []

    # mirror_base_path: only without [repos.*] tables (#1222); each
    # table's own mirror_path is checked below.
    if config.repositories:
        pass
    elif not config.mirror_base_path.exists():
        errors.append(
            f"[paths] mirror_base does not exist: {config.mirror_base_path}"
        )
    elif not config.mirror_base_path.is_dir():
        errors.append(
            f"[paths] mirror_base is not a folder: {config.mirror_base_path}"
        )

    # staging_path
    if not config.staging_path.exists():
        errors.append(
            f"[paths] staging does not exist: {config.staging_path}"
        )
    elif not config.staging_path.is_dir():
        errors.append(
            f"[paths] staging is not a folder: {config.staging_path}"
        )
    elif not _is_writable(config.staging_path):
        errors.append(
            f"[paths] staging is not writable: {config.staging_path}"
        )

    # db_path parent
    db_parent = config.db_path.parent
    if config.db_path.is_dir():
        errors.append(
            f"[paths] catalog must name the catalog file, not a folder: "
            f"{config.db_path}"
        )
    elif not db_parent.exists():
        errors.append(
            f"[paths] catalog: its folder does not exist: {db_parent}"
        )
    elif not _is_writable(db_parent):
        errors.append(
            f"[paths] catalog: its folder is not writable: {db_parent}"
        )

    # metadata_reserve_bytes (must be non-negative; zero is allowed but risky)
    # #1009: the owner wrote metadata_reserve_mb, so the error names it.
    if config.metadata_reserve_bytes < 0:
        errors.append(
            f"metadata_reserve_mb must not be negative: "
            f"{config.metadata_reserve_bytes / 1_048_576:g}"
        )
    elif config.metadata_reserve_bytes >= config.default_media_type.usable_bytes:
        errors.append(
            f"metadata_reserve_mb ({config.metadata_reserve_bytes / 1_048_576:g}, "
            f"{config.metadata_reserve_bytes:,} bytes) must be "
            f"less than the usable capacity of the configured media type "
            f"({config.default_media_type.name}: "
            f"{config.default_media_type.usable_bytes:,} bytes)"
        )

    # label_prefix must be non-empty and use only ISO 9660-safe characters.
    import re as _re
    if not config.label_prefix:
        errors.append("label_prefix must not be empty")
    elif not _re.fullmatch(r"[A-Z0-9_]+", config.label_prefix):
        errors.append(
            f"label_prefix '{config.label_prefix}' contains characters not "
            f"allowed in ISO 9660 volume identifiers. Use only A-Z, 0-9, and '_'."
        )
    else:
        # Pre-validate that the prefix won't produce labels exceeding 32 chars.
        # Ask the real generator: the media token's length varies (BD25 vs
        # CD700 / BX100 / MD100), so a fixed BD25 overhead let a prefix pass
        # here and then fail at stage time (#523).
        media = config.default_media_type
        try:
            generate_volume_label(config.label_prefix, media.label_name, 1)
        except ValueError:
            errors.append(
                f"label_prefix '{config.label_prefix}' is too long "
                f"({len(config.label_prefix)} chars) for {media.name}; generated "
                f"volume labels would exceed the ISO 9660 32-character limit. "
                f"Use a shorter prefix."
            )
        else:
            # `stage --media-type` and a collection can pick another medium, so
            # say up front which ones this prefix rules out.
            too_long = []
            for other in MediaType:
                if other.is_test:
                    continue
                try:
                    generate_volume_label(config.label_prefix, other.label_name, 1)
                except ValueError:
                    too_long.append(other.name)
            if too_long:
                _logger.warning(
                    "label_prefix '%s' is too long for --media-type %s (32-character "
                    "ISO 9660 label limit)",
                    config.label_prefix, ", ".join(too_long),
                )

    # Each collection's own disc types: 'stage --collection' uses these,
    # and failed on them after 'config check' had called the config valid.
    if config.label_prefix:
        for coll_name, coll in sorted(config.collections.items()):
            on = coll.media_types or (
                (coll.media_type,) if coll.media_type else ())
            for medium in on:
                where = f"[collections.{coll_name}] {medium.name}"
                try:
                    generate_volume_label(
                        config.label_prefix, medium.label_name, 1)
                except ValueError:
                    errors.append(
                        f"{where}: label_prefix '{config.label_prefix}' is "
                        f"too long for it; volume labels would exceed the "
                        f"ISO 9660 32-character limit. Use a shorter prefix.")
                if config.metadata_reserve_bytes >= medium.usable_bytes:
                    errors.append(
                        f"{where}: metadata_reserve_mb "
                        f"({config.metadata_reserve_bytes / 1_048_576:g}) "
                        f"leaves no space on it for backups "
                        f"({medium.usable_bytes:,} bytes)")

    # Per-repository checks
    for name, repo in config.repositories.items():
        if not repo.mirror_path.exists():
            errors.append(
                f"repository '{name}': mirror_path does not exist: {repo.mirror_path}"
            )
        elif not repo.mirror_path.is_dir():
            errors.append(
                f"repository '{name}': mirror_path is not a directory: "
                f"{repo.mirror_path}"
            )
        if repo.password_file is not None and not repo.password_file.exists():
            errors.append(
                f"repository '{name}': password_file does not exist: "
                f"{repo.password_file}"
            )
        elif repo.password_file is not None:
            note = password_file_lines_warning(repo.password_file)
            if note is not None:
                _logger.warning("repository '%s': %s", name, note)
            for typing_note in password_typing_warnings(
                    repo.password_file, multi_line=note is not None):
                _logger.warning("repository '%s': %s", name, typing_note)

    # Check for critical path overlaps that could cause data loss during cleanup.
    # The staging area must not hold, or sit inside, a repository mirror:
    # cleaning the staging area would destroy it.  #645: <base>/<repo> +
    # <base>/staging is fine (it keeps staging on the mirrors' filesystem,
    # so packs are hardlinked, not copied).  With no repositories
    # configured, mirror_base itself is the fallback mirror
    # (BurnOrchestrator._get_mirror_paths), so it is checked as one.
    mirrors = ({f"[repos.{name}] mirror_path": repo.mirror_path
                for name, repo in config.repositories.items()}
               or {"[paths] mirror_base": config.mirror_base_path})
    try:
        staging_real = config.staging_path.resolve()
        for key, path in mirrors.items():
            mirror_real = path.resolve()
            if staging_real == mirror_real:
                errors.append(
                    f"[paths] staging and {key} are the same folder: "
                    f"{staging_real} (cleaning the staging area would affect "
                    f"the mirror)"
                )
            elif (staging_real in mirror_real.parents
                    or mirror_real in staging_real.parents):
                errors.append(
                    f"[paths] staging and {key} overlap: {staging_real} vs "
                    f"{mirror_real} (cleaning the staging area would affect "
                    f"the mirror)"
                )
    except (OSError, RuntimeError):
        # Path resolution failed (e.g., due to symlink issues)
        pass

    return errors


def _mirror_holding(password_file: Path, config: LCSASConfig) -> str | None:
    """The name of the repository whose mirror holds *password_file*, or
    None.  A path that cannot be resolved is left to the other checks."""
    try:
        pw = password_file.resolve()
        for name, repo in sorted(config.repositories.items()):
            if repo.mirror_path.resolve() in pw.parents:
                return name
    except (OSError, RuntimeError):
        return None
    return None


def password_files_in_mirrors(config: LCSASConfig) -> list[str]:
    """#1200: one message per ``password_file`` kept inside a mirror.

    ``stage`` and ``meta build`` copied a mirror's metadata onto every
    disc, and a password file kept in it (``<mirror>/keys/``: the
    folder's name invites it) went on every disc in plaintext.  They now
    copy only rustic's own files, and the commands that put a mirror on
    a disc or an image refuse a password file inside any mirror, at its
    root too (:func:`refuse_password_files_in_mirrors`).  ``lcsas config
    check`` reports it as an error.  ``scan`` and ``restore`` put
    nothing on a disc and do not refuse it.
    """
    out = []
    for name, repo in sorted(config.repositories.items()):
        if repo.password_file is None or not repo.password_file.exists():
            continue
        mirror = _mirror_holding(repo.password_file, config)
        if mirror is not None:
            out.append(
                f"repository '{name}': password_file is inside the mirror "
                f"of repository '{mirror}': {repo.password_file}. 'lcsas "
                f"stage' and 'lcsas meta build' copy from every mirror onto "
                f"every disc (its config file, and rustic's files in its "
                f"keys/, index/ and snapshots/ folders), so keep the "
                f"password out of the mirrors. Move the file out of the "
                f"mirror and change password_file to its new place."
            )
    return out


def refuse_password_files_in_mirrors(config: LCSASConfig, command: str) -> None:
    """Raise :class:`~lcsas.exceptions.ConfigError` when a password file
    is inside a mirror (:func:`password_files_in_mirrors`): *command*
    (``stage``, ``consolidate``, ``meta build``) puts mirrors on discs."""
    problems = password_files_in_mirrors(config)
    if problems:
        from lcsas.exceptions import ConfigError

        raise ConfigError(
            " ".join(problems) + f" 'lcsas {command}' did nothing.",
            recovery_hint="'lcsas config check' lists every such file.",
        )


def _is_writable(path: Path) -> bool:
    """Check if a path is writable using os.access."""
    return os.access(path, os.W_OK)
