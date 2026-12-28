# LCSAS — Linux Cold Storage Archival Suite

## Architecture Reference

---

## 1. Mission Statement

LCSAS orchestrates the archival of **Rustic** (restic-compatible) repository data
onto cold optical storage media (Blu-ray, M-DISC) — producing self-describing,
error-corrected, verifiable volumes that can be restored independently without
access to any central server or the master catalog.

### Core Design Tenets

| Tenet | Description |
|---|---|
| **Content-addressable** | Every pack file is identified by its pack ID (the SHA-256 of its contents); deduplication and integrity checks are intrinsic |
| **Self-describing discs** | Each disc carries everything needed to restore from it alone: repository metadata (index, snapshot and key files) and a disc catalog |
| **Multi-repository** | Several Rustic repositories (family, work, etc.) share volumes; the catalog records which repository each pack belongs to |
| **Immutable media** | Write-once optical media guarantees bitrot resistance; ECC (RS03 via dvdisaster) adds a second defence layer |
| **Decentralized** | No server dependency; the SQLite catalog is burned onto every disc as its disc catalog and can be rebuilt from any set of volumes |

---

## 2. Storage Stages

```
Mirror          NAS / local disk (live Rustic copy of each repository)
Staging area    Fast SSD/HDD (temporary; ISO images assembled before burning)
Discs           Optical media (permanent archive)
```

### Supported Media Types

| Media type | Disc | Capacity | Kept free for ECC | For packs and catalog |
|---|---|---|---|---|
| `CD700` | CD-R, 700 MB (small collections and tests only) | 737 MB | 15% | ~627 MB |
| `BD25` | BD-R | 25 GB | 15% | ~21 GB |
| `BD50` | BD-R DL | 50 GB | 15% | ~42 GB |
| `BDXL100` | BD-R XL | 100 GB | 15% | ~85 GB |
| `MDISC25` | M-DISC | 25 GB | 15% | ~21 GB |
| `MDISC50` | M-DISC DL | 50 GB | 15% | ~42 GB |
| `MDISC100` | M-DISC XL | 100 GB | 15% | ~85 GB |
| `TEST_TINY` | none: tests | 2 MB | 0% | 2 MB |
| `TEST_SMALL` | none: tests | 4 MB | 0% | 4 MB |

The planner keeps the 15% free. The parity that then fills it is about 12% of
a disc planned full (see [Error Correction](#error-correction)). The list is
`MediaType` in `src/lcsas/config/media.py`.

---

## 3. Data Model

### Rustic Repository Anatomy

A Rustic repository contains:

```
repo/
├── config              # Repository ID + encryption params
├── keys/               # Locked key files (the password opens them)
├── index/              # Pack-to-blob mapping
├── snapshots/          # Snapshot manifests (JSON)
├── data/               # Pack files (content-addressed blobs)
│   ├── 00/             # Two-level hex prefix directories
│   │   ├── 00abc...    # Individual pack files
│   │   └── 00def...
│   ├── 01/
│   └── ...
└── locks/              # Advisory locks (not archived)
```

**Pack files** are the atomic unit of archival. Each pack:
- Contains one or more compressed, encrypted blobs (file data, tree nodes, etc.)
- Is identified by its pack ID: the SHA-256 of its contents
- Is immutable once written
- Ranges from ~4 MB to ~100 MB in typical configurations

The on-disc restic/rustic pack format LCSAS reads and restores is specified in
[docs/RESTIC_FORMAT_SPEC.md](RESTIC_FORMAT_SPEC.md).

### SQLite Catalog Schema

The catalog is at **schema version 12** (`CURRENT_SCHEMA_VERSION` in
`src/lcsas/db/schema.py`) and defines **13 tables**: `schema_version`,
`volumes`, `repositories`, `packs`, `volume_packs`, `snapshots`,
`locations`, `volume_copies`, `burn_sessions`, `session_volumes`,
`volume_events`, `key_escrow` and `meta_discs`.

```sql
-- Tracks schema migrations
schema_version (version INTEGER)

-- Volumes (one per label; each burned onto zero or more discs)
volumes (
    volume_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    label        TEXT UNIQUE NOT NULL,
    uuid         TEXT UNIQUE NOT NULL,
    media_type   TEXT NOT NULL,      -- BD25, MDISC100, BDXL100, etc.
    capacity_bytes INTEGER NOT NULL, -- Raw capacity in bytes
    used_bytes   INTEGER DEFAULT 0,
    location     TEXT DEFAULT 'Home_Shelf', -- staged for (#687), see below
    status       TEXT,               -- STAGING → BURNING → BURNED → VERIFIED → DEPRECATED (DESTROYED: old catalogs only, #907)
    created_at   DATETIME,
    closed_at    DATETIME,
    verified_at  DATETIME
)

-- Repositories (several share the same volumes)
repositories (
    repo_id          TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    mirror_path      TEXT NOT NULL,
    encryption_key_id TEXT DEFAULT '',
    created_at       DATETIME
)

-- Individual pack files
packs (
    pack_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256       TEXT UNIQUE NOT NULL,
    size_bytes   INTEGER NOT NULL,
    repo_id      TEXT REFERENCES repositories,
    is_pruned    INTEGER DEFAULT 0,
    created_at   DATETIME
)

-- Many-to-many: which packs are on which volumes
volume_packs (
    volume_id    INTEGER REFERENCES volumes,
    pack_id      INTEGER REFERENCES packs,
    PRIMARY KEY (volume_id, pack_id)
)

-- Snapshot records
snapshots (
    snapshot_id  TEXT PRIMARY KEY,
    repo_id      TEXT REFERENCES repositories,
    hostname     TEXT,
    timestamp    DATETIME,
    paths        TEXT,               -- JSON array
    tags         TEXT,               -- JSON array
    description  TEXT
)

-- Locations (named places where discs are kept)
locations (
    name         TEXT PRIMARY KEY,
    created_at   DATETIME,
    description  TEXT
)

-- Discs: each burned disc of a volume, one row per disc (v11; until
-- v10 at most one per volume and location)
volume_copies (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,  -- the disc number
    volume_id    INTEGER REFERENCES volumes,
    location     TEXT REFERENCES locations,
    status       TEXT,               -- ACTIVE | DEPRECATED | DESTROYED
    burn_date    TEXT,
    notes        TEXT,
    iso_sha256   TEXT,
    last_verified_at DATETIME,
    media_serial TEXT,
    uuid         TEXT UNIQUE,        -- the same disc in every catalog
    lost         INTEGER             -- 1: DESTROYED, whereabouts unknown
)

-- META discs (v11): recorded by `lcsas meta record`; not volumes
meta_discs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    location     TEXT REFERENCES locations,
    status       TEXT,               -- ACTIVE | DEPRECATED | DESTROYED
    burn_date    TEXT,
    lcsas_version TEXT,
    notes        TEXT,
    uuid         TEXT UNIQUE,
    lost         INTEGER
)

-- Burn sessions
burn_sessions (
    session_id   TEXT PRIMARY KEY,
    created_at   DATETIME,
    media_type   TEXT NOT NULL,
    status       TEXT,               -- STAGED | CLEANED (what is shown is derived)
    staging_dir  TEXT NOT NULL
)

-- Volumes within a burn session
session_volumes (
    session_id   TEXT REFERENCES burn_sessions,
    volume_id    INTEGER REFERENCES volumes,
    iso_path     TEXT NOT NULL,
    iso_sha256   TEXT,
    PRIMARY KEY (session_id, volume_id)
)

-- Lifecycle event audit trail
volume_events (
    event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id    INTEGER REFERENCES volumes,
    event_type   TEXT,               -- VERIFY_PASS, VERIFY_FAIL, CONDITION_CHECK, LOCATION_MOVE, etc.
    event_date   DATETIME,
    location     TEXT REFERENCES locations,
    detail       TEXT,
    disc_id      INTEGER             -- v12: the disc (volume_copies.id) it is about, when known
)

-- Recorded Shamir/SLIP-0039 password split per repository (KEY-08)
key_escrow (
    repo_id      TEXT PRIMARY KEY, -- no foreign key: older builds keyed it by name
    threshold    INTEGER NOT NULL, -- K in a K-of-N split
    shares       INTEGER NOT NULL, -- N total shares issued
    slip39_id    INTEGER NOT NULL, -- SLIP-0039 identifier
    split_at     DATETIME NOT NULL
)
```

> The `key_escrow` table records *that* a repository's password was split into
> a K-of-N SLIP-0039 set (and when) — it never stores the shares or the
> password itself. Share words live only on the printed share cards. See the
> share format spec ([docs/SHARE_FORMAT.md](SHARE_FORMAT.md))
> and the `keyshare/` package. `lcsas password unsplit --repo R` removes the
> record when a split is abandoned (#681).

> Timestamps (#730): new rows are written in UTC ISO-8601 with an offset
> (`2026-11-11T10:00:00.123456+00:00`), including the columns whose schema
> default is `CURRENT_TIMESTAMP`, and a receipt's burn date is stored
> converted to UTC (the BURN_RECEIPT_IMPORTED detail keeps it as written).
> Older catalogs and burned discs keep `CURRENT_TIMESTAMP` text
> (`2026-11-11 10:00:00`, UTC), which no migration rewrites. The two do
> not sort as text, so code that orders or compares timestamps reads them
> as instants (`julianday()` in SQL, `lcsas.utils.timestamps.parse_utc`
> in Python). One exception: `key_escrow.split_at` of a split recorded
> from its cards holds the card's day and when it was recorded, as an
> ISO 8601 interval (`D/R`, or `../R` for a card with no date, #1159);
> only `lcsas.db.password_state.SplitDate` reads it.

> `volumes.location` is the location a volume was **staged for** (from
> `stage --for-location`, else the configured default). It is free text,
> not checked against `locations`, and it never says where a disc is: a
> disc's place is its `volume_copies.location` row. It is used for display
> (`(for <name>)` in `lcsas status`) and to keep `stage --for-location`
> from staging the same packs twice for one place (#642). (#687)

> `repositories.name` and `mirror_path` have no UNIQUE index (schema v10
> is burned on discs); `lcsas repo add` refuses a duplicate of either
> (#685). Every command that takes a repository finds it on the config
> join (`TableJoin` in `src/lcsas/config/table_join.py`, #687, #1156):
> each `[repos.<name>]` table is placed on its catalog repository by
> mirror path, then by the catalog name of an active repository, its
> catalog ID, or the catalog name of an active repository ignoring case,
> then by key file (`scan` only). A table its name placed is refused
> when its mirror holds the key file of another repository, or of
> several, and not its own (#1217). A
> retired repository is never placed by its name: a table named after a
> retired repository, and placed by no mirror path, catalog ID or key
> file, is always refused (#1160 decision 13). It names nothing, so
> `--repo` with its name is refused too, and the retired repository is
> reached by its catalog ID. Its refusal offers every way out once, in one
> numbered list (`retired_ways_out`), each as a condition, since a moved or re-keyed mirror of the retired repository
> looks just like a new repository's: first `lcsas scan`, while the key
> files are unread and a catalog repository records one (it joins the
> table by them to whichever repository they are, of any status), `lcsas
> repo activate <catalog ID>` if the table is that retired repository,
> renaming the table to `[repos.<new name>]` and `lcsas repo add <new
> name> <mirror>` if it is a repository the catalog does not have yet (a
> table that kept the retired name would be joined to the new repository
> by its mirror path, and the discs would name two backup sets alike,
> #1186), and removing the table to keep it retired. `repo
> add` refuses a mirror holding the key file the catalog records for a
> repository, retired or active: that is the repository (or a copy of
> it), never a new one.
> Only what is said about a retired repository (its
> advice, its recorded split on the estate card) reads that table
> (`TableJoin.named_table`). A `--repo` word that is a table name means
> that table's repository (`TableJoin.find`); any other word is a
> catalog name, then a catalog ID, then a catalog name ignoring case.
> `password split`/`unsplit` and `repo activate`/`remove` given a table
> name refuse when its key files say it is another repository
> (`TableJoin.key_file_doubt`). `repo activate`, however the repository
> is typed, refuses before the status changes when the table that would
> join it by its name once active holds another repository's key file
> and not its own (`TableJoin.activation_doubt`).

### Volume Lifecycle States

```
STAGING → BURNING → BURNED → VERIFIED → (active use)
                                        → CONSOLIDATING → DEPRECATED
```

Valid transitions (`_TRANSITIONS` in `src/lcsas/db/lifecycle.py`; the
checked copy is in `docs/workflows/consolidate-and-catalog-ops.md`):
| From | To |
|------|-----|
| STAGING | BURNING |
| BURNING | BURNED, VERIFIED, STAGING (failed or stopped burn) |
| BURNED | VERIFIED |
| VERIFIED | DEPRECATED, CONSOLIDATING |
| CONSOLIDATING | DEPRECATED, VERIFIED |
| DEPRECATED | (none) |

Transitioning to DEPRECATED is blocked if the volume contains packs that
exist on no other active volume, preventing accidental data loss.  The
volume-wide DESTROYED status is not in the graph (#907); it stays a valid
schema value for old catalogs.

---

## 4. Burn Pipeline

The burn pipeline is the central workflow — transforming unarchived packs into
verified, self-describing volumes burned onto discs.

### Pipeline Stages

```
1. SCAN        Scan Rustic mirror for pack files, record pack ID + size
2. DELTA       Compare scanned packs against catalog → identify unarchived
3. BINPACK     First-fit-decreasing to fill a volume (capacity - ECC - metadata reserve)
4. STAGE       Hardlink (or copy) selected packs into the staging area
5. METADATA    Inject repository metadata (index, snapshots, keys, config) + disc catalog
6. ISO         Create ISO 9660 image (Rock Ridge + Joliet, ISO level 3) via xorriso
7. ECC         Augment ISO with RS03 error correction via dvdisaster
8. BURN        Write the ISO to a blank disc via xorriso
9. VERIFY      Read the whole disc back and compare its SHA-256 with the ISO's
10. RECORD     Record the disc and its location in the catalog; the volume was
               registered with its packs at step 4
```

### Staging Area Layout (one volume)

The staging tree is the disc's content. The files of a data disc are listed
in [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md), Appendix B; the packs are in
`data/<first two hex digits>/<pack ID>`, hardlinked from the mirror, and each
repository's metadata is in `metadata/<repository ID>/`.

### volume_info.json

```json
{
  "uuid": "550e8400-e29b-41d4-a716-446655440000",
  "label": "LCSAS_BD25_2026_0003",
  "media_type": "BD25",
  "created_at": "2026-03-15T10:30:00Z",
  "pack_count": 142,
  "total_bytes": 19832156000,
  "repositories": ["family", "work"],
  "sha256_manifest": {
    "aabbccdd...": 4194304,
    "eeff0011...": 8388608
  }
}
```

---

## 5. Restore Pipeline

### Phase 1: Plan

1. Start from a snapshot ID (or a list of pack IDs)
2. `packs_for_snapshot()` walks the snapshot's trees in the mirror with the
   Python reader to determine the required packs (rustic 0.11 has no JSON
   output for `restore --dry-run`, #948)
3. `RestorePlanner` maps pack IDs → volume labels via catalog
4. Generates a **pick list**: which volumes to load, in what order (minimize disc swaps)

### Phase 2: Execute

1. Insert a disc of each volume on the pick list
2. System reads packs from disc into a local **pack cache**
3. Once all required packs are cached, `rustic restore` runs against the reconstructed mirror
4. Cache is cleaned up after successful restore

### Restoring Without the Master Catalog

Each disc's ``catalog.db`` is its **disc catalog**, and it is cumulative —
the catalog injected onto volume N contains all records from volumes 1
through N (injected *after* the catalog commit for volume N itself).
This means:

* **The newest volume's discs carry the most complete disc catalog.**
  The newest volume has the latest year in its label, then the highest
  number. A disc burned later to replace a damaged disc of an old volume
  carries that old volume's catalog, so go by the label, not the burn date.
* An heir's restore reads the newest disc catalog directly, from the disc;
  it needs no master catalog.
* An owner who lost the master catalog rebuilds it with
  ``lcsas catalog rebuild`` from the newest disc (owner steps:
  ``docs/guides/occasional-tasks.md``, "The master catalog is lost"), and
  never copies a disc's ``catalog.db`` into place. That copy was made
  before its own volume was burned: the volume is still ``STAGING`` with
  no disc recorded, so once its staged ISO image is gone,
  ``lcsas catalog reconcile --fix`` would take it for a ghost, delete it
  and send its packs to be burned again. The rebuild marks such a volume
  burned when its own disc was read, and otherwise as burn state unknown
  (``VolumeLifecycle.burn_unknown()``), which ``reconcile --fix`` never
  deletes; it also keeps the highest label mark it reads.
* With only discs of older volumes, the rebuilt catalog lacks the volumes
  made after them, but all earlier data is fully described.

A disc catalog has its snapshots' source folders, tags and descriptions
blank (#733). The next `lcsas scan` writes paths and tags again from
rustic.

---

## 6. Volume Consolidation

Over time, volumes accumulate pruned (dead) packs as Rustic's forget/prune
cycle removes old snapshots. Consolidation reclaims space:

1. **Choose** — you name the source volumes (or `--all`)
2. **Plan** — collect all *active* packs from source volumes, estimate target volume count
3. **Re-burn** — run the standard burn pipeline with the active pack set
4. **Deprecate** — mark source volumes as DEPRECATED (do not physically destroy yet)
5. **Check** — confirm all active packs now exist on new volumes with ≥2 copies

---

## 7. Multi-Repository Encryption Model

Each repository maintains its own encryption independently:

- Rustic encrypts all data at the repository level before pack files are written
- LCSAS handles only opaque, pre-encrypted pack files
- Each repository's `keys/` directory is included in its repository metadata
- Password files are referenced in config but never stored in the catalog
- A single volume may contain packs from several repositories — each repository's keys decode only its own data

---

## 8. Redundancy & Integrity

### Error Correction

- **RS03** Reed-Solomon parity is appended to every ISO, so a single image
  carries both data and its own ECC
- Write path: `ecc/dvdisaster.py` wraps the dvdisaster binary to augment ISOs
- Bare-metal read/repair path: the in-house C89 `lcsas-ecc` tool (FMT-01,
  `recovery/src/lcsas-ecc/`) reads and repairs the same RS03 format with **no
  dvdisaster binary required** — keeping the durable restore path
  dependency-free
- Parity fills the image up to a medium size (a CD, DVD or Blu-ray size):
  about 12% of a disc planned full, more for most part-filled ones, never
  below about 4%. `lcsas-ecc info <image>` prints an image's own figure
- Repairs damage from surface scratches and partial media degradation
- Format details: [docs/DVDISASTER_RS03_FORMAT.md](DVDISASTER_RS03_FORMAT.md)

### Redundancy Strategy

- Critical packs should exist on ≥2 in-service discs
- The `redundancy_report` query identifies packs on fewer than N in-service discs
  (only discs of burned volumes count; a staged volume has no disc yet, #679)
- Consolidation naturally puts surviving packs on additional discs

### Verification

- Stage time: every selected pack is fully read and its SHA-256
  checked against its pack ID in the catalog before the ISO is mastered; a
  corrupt mirror pack aborts the stage before anything is written to
  the catalog (`CorruptPacksError`)
- Post-burn: the disc's volume ID, then a full exact-length device
  read-back hash of the burned ISO (BURN-04, implemented in
  `burn/orchestrator.py`), which reads every byte and so proves
  readability too; `xorriso -check_media` runs only for an old volume
  with no ISO hash on record (#1081). Burn and read timeouts scale with
  the image size (2x BD speed, `optical_timeout` in `iso/xorriso.py`).
  Re-run on demand with `lcsas verify <label> --disc`
- On demand: `lcsas catalog validate <mounted-disc> --content` re-reads
  every pack file on a mounted disc and checks its SHA-256 against
  the pack ID in its filename
- Periodic: read stored discs back with `lcsas verify <label> --disc`,
  on the [re-verification schedules](workflows/verify-and-audit.md#re-verification-schedules)
- Catalog cross-check: compare mirror packs against catalog records

---

## 8.5 Security Considerations

### Catalog Encryption Tradeoff

The SQLite catalog is **intentionally unencrypted** and embedded on
every disc as `catalog.db`. This is a deliberate design decision enabling
**self-describing discs** — any single disc can bootstrap the entire archive
without needing the password, external tools, or prior knowledge.

**What is exposed in the catalog:**

- Hostnames that produced each backup
- Snapshot timestamps
- Repository identifiers and mirror paths
- Volume labels, locations, and pack IDs (SHA-256 hashes)

**What remains encrypted:**

- All pack file contents (encrypted by Rustic/restic before LCSAS handles them)
- File contents, directory trees, and blob data within packs
- Keys (stored on-disc in each repository's `keys/` directory, themselves
  requiring the repository's password to unlock)
- Snapshot source folders, tags and descriptions: they are blank in the
  disc catalog and only inside rustic's encrypted snapshot files (#733).
  Discs staged by an LCSAS older than v1.0.0-rc9 still carry them in
  plaintext.

**Implication:** An attacker with physical access to a disc can learn *when*
and from which computer each repository was backed up (timestamps,
hostnames), but cannot read the backed-up folders or *any* file contents
without the repository password. The full stolen-disc threat model
is in [docs/DISC_CONFIDENTIALITY.md](DISC_CONFIDENTIALITY.md).

**For highly sensitive archives**, consider:

- Using opaque repository names (e.g., `repo_a` instead of `medical_records`)
- (A further-scrubbed disc catalog is deliberately not offered: it would
  break catalog rebuild and only protect future discs. Only the snapshots'
  source folders, tags and descriptions are blanked, which costs nothing.
  See [DISC_CONFIDENTIALITY.md](DISC_CONFIDENTIALITY.md) §8.3.)
- Physical security of stored media

---

## 8.6 Multi-Location Tracking

A volume can be burned onto several discs, each kept at a different
location. The `locations` table names the places where discs are kept, and
`volume_copies` tracks each disc with its own number, status,
verification timestamp, and ISO image checksum. Since schema v11 (#969) a
volume may have several discs at one location, and a destroyed or lost
disc keeps its row; `meta_discs` records the META discs the same way.

```
lcsas location add "Safe_Deposit_Box" --description "Bank vault, Box 42"
```

Burning the same burn session once per location (`lcsas burn --session latest
--location Home_Shelf`, then again with `--location Safe_Deposit_Box`)
records each disc separately. The `redundancy_report` query
counts each pack's in-service discs across all locations.

---

## 8.7 Session-Based Burns

Multi-volume staging is managed through **burn sessions** rather than
individual volume operations:

1. `lcsas stage` creates a `burn_sessions` row with a UUID
2. The `BurnOrchestrator` bin-packs the packs into volumes, stages them,
   creates the ISOs and adds ECC (test media have none)
3. Each generated volume is linked via `session_volumes` with its ISO path
   and SHA-256
4. Burn sessions progress through states: `STAGED → PARTIAL → COMPLETE → CLEANED`.
   The catalog stores only `STAGED` and `CLEANED`; `PARTIAL` and `COMPLETE`
   are worked out from the session's volumes each time (#1216)

This decouples ISO preparation from physical burning — ISOs can be created
on one machine and burned on another via `lcsas burn-iso`.

---

## 8.8 Resilient Restore

The restore pipeline handles degraded scenarios gracefully:

- **Multiple pack sources**: The pick list includes alternate volumes for each
  pack (`PackSource` dataclass with volume + location + priority)
- **Failure collection**: `ingest_volume()` can operate in `collect_failures`
  mode, recording which packs failed from a volume without aborting
- **Cross-location restore**: Packs can be read from a disc at any
  location; the planner minimizes disc swaps across locations
- **Python fallback**: If Rustic/restic is unavailable, a built-in
  Python implementation (`restic_fallback.py`) can decrypt and restore files
  using only stdlib (AES-CTR, scrypt, zstd decompression)

---

## 8.9 Prune Synchronization

When Rustic's `forget`/`prune` cycle removes old snapshots, pack files
disappear from the mirror. LCSAS detects this during `scan`:

1. `detect_pruned()` compares catalog packs against mirror contents
2. Any pack present in the catalog but absent from the mirror (and not
   already marked pruned) gets `is_pruned = 1`
3. This runs automatically with `lcsas scan` (disable with `--no-prune-sync`)
4. Accurate prune flags feed into consolidation analysis — identifying
   volumes where a high percentage of packs are dead

Snapshot rows follow the same listing (#824). After `rustic snapshots`
succeeds for a repository, a snapshot it no longer lists loses its row,
unless a disc may still hold its file: a volume (not DESTROYED) was
staged, burned or verified after the snapshot was taken. That row is
kept, and its `description` starts with `LCSAS: not in the mirror`.
An empty listing leaves every row as it is.

---

## 9. Source Layout

The Python source lives under `src/lcsas/` and is organised into
packages and a few top-level modules:

```
lcsas/
├── config/          # MediaType enum, TOML settings, repo definitions
├── db/              # SQLite: schema, connection, models, CRUD, queries
├── utils/           # Hashing, filesystem ops, two-level hex layout, label generation
├── binpack/         # First-fit-decreasing volume packing
├── packs/           # Mirror scanner, pack-to-snapshot delta analysis
├── rustic/          # Subprocess wrapper (Protocol), JSON parsers
├── iso/             # Xorriso wrapper (Protocol) — ISO mastering
├── ecc/             # DVDisaster RS03 wrapper (Protocol) — ECC augmentation
├── staging/         # Staging area builder, repository metadata + disc catalog injector
├── burn/            # Burn orchestrator (pipeline conductor)
├── restore/         # Pick-list planner, restore executor, Python fallback
├── consolidate/     # Volume merger, deprecation
├── meta/            # META disc builder (bundled per-target tools, source, restore.sh)
├── recovery/        # Recovery-bundle build driver for the tier-1/2/3 cascade
├── keyshare/        # SLIP-0039 share split/recombine, codec, printed share cards
├── cli/             # argparse CLI entry point
├── constants.py     # Shared constants
├── exceptions.py    # Typed exception hierarchy
└── log.py           # Logging configuration
```

> Two of these — `recovery/` and `keyshare/` — back the durability story
> beyond the burn pipeline. `recovery/` drives the build of the
> META disc's three-tier restore cascade (see §9.1); `keyshare/`
> implements the SLIP-0039 K-of-N password split whose ledger is the
> `key_escrow` table (see §3). The in-tree C89 recovery tools live
> separately under the repo-root `recovery/src/` tree (`lcsas-restore`,
> `lcsas-ecc`, `lcsas-shares`).

### Key Design Patterns

| Pattern | Usage |
|---------|-------|
| **Protocol classes** | `RusticRunner`, `XorrisoRunner`, `DVDisasterRunner` — swap real subprocess implementations for mocks |
| **Frozen dataclasses** | All catalog models are immutable value objects |
| **Pure parsers** | JSON parsing functions are separated from subprocess invocation for independent testing |
| **Hardlink staging** | Packs are hardlinked (not copied) from mirror for zero-cost staging on same filesystem |
| **WAL mode** | SQLite uses WAL journal for safe concurrent reads |
| **Locked connections** | Write operations use `locked_connection()` context manager for exclusive catalog access |
| **XDG paths** | Default catalog path follows XDG Base Directory specification (`~/.local/share/lcsas/catalog.db`) |

---

## 9.1 Design Decision: Rustic vs Restic

### Background

Rustic and restic both implement the same content-addressable backup format
(repository format v1/v2). They produce **byte-identical on-disk structures** —
the same `config`, `keys/`, `index/`, `snapshots/`, and `data/` layout with
identical pack file checksums. A repository created by one tool can be read
and restored by the other without conversion.

### Decision

**Rustic is the primary tool** for all LCSAS write-path operations (backup,
prune, forget). On the *restore* side the durable path is **not** rustic:
the META disc's cascade leads with our in-house C89 `lcsas-restore`
(tier 1), falls back to the pinned upstream `rustic-static` (tier 2), and
finally to bundled CPython + `python_reader.py` (tier 3). See
"Recovery Cascade" below.

### Rationale

| Factor | Rustic | Restic |
|--------|--------|--------|
| **Language** | Rust | Go |
| **Performance** | Faster restore, lower memory | Mature, well-tested |
| **Hot/cold repos** | `--repo-hot` flag (native) | Not supported |
| **Static binary** | Single binary, no runtime deps | Single binary, no runtime deps |
| **JSON output** | `--json` flag, structured output | `--json` flag, compatible structure |
| **Repository format** | v1/v2 (identical to restic) | v1/v2 (identical to rustic) |
| **LCSAS integration** | Primary wrapper (`RusticRunner`) | Cascade-only, no dedicated wrapper |

### Recovery Cascade Order

The `restore.sh` script (`recovery/scripts/restore.sh`) on each META disc
dispatches three recovery tiers, documented in `recovery/docs/TIERS.txt`:

| Tier | Binary | Intent |
|---|---|---|
| **1 (primary)** | in-house C89 `lcsas-restore`, built against vendored sqlite+zstd | The DURABLE path — ABI-stable, depends only on kernel + libc, **no third-party runtime dependency**. Cross-platform across all 6 approved targets. |
| 2 (fallback) | upstream `rustic-static` | Hedge if tier 1 will not run on a given host. Pinned artifact (`recovery/UPSTREAM.sha256`). |
| 3 (last resort) | bundled CPython + `python_reader.py` | Final fallback if tiers 1+2 both fail. Pinned upstream CPython. |

`python_reader.py` is a self-contained stdlib-only script (AES-CTR,
scrypt, zstd) that also rides on **every data disc**, so any single disc is
restorable with nothing but a Python 3.10+ interpreter.

**Vendoring vs runtime dependency:** sqlite + zstd ship as audited C source
in `recovery/vendored/` (pinned in `recovery/VENDORED.sha256`) and we
compile them ourselves — that is source we own, not an opaque runtime
dependency. Rustic and CPython (tiers 2/3) *are* runtime dependencies: we
ship pinned prebuilt artifacts (`recovery/UPSTREAM.sha256`).

**Disc-integrity layer (beneath the cascade):** the tiers choose *which
tool* reads the bytes; two guards keep the bytes intact. DVDisaster RS03 ECC
(wrapped around every burned image) repairs bit-rotted sectors, and tier-1
then authenticates every blob (Poly1305 MAC + SHA-256 content hash) and
*rejects* corrupt data — disc corruption is repaired-or-rejected, never
silently restored.

The companion in-house C89 tools complete the bare-metal toolchain:
`lcsas-ecc` (FMT-01 — our own RS03 read/repair, no dvdisaster binary
required) and `lcsas-shares` (SLIP-0039 share recombination). Both live
under `recovery/src/`.

> **Platform note:** tier-1 `lcsas-restore` is cross-built for all six
> approved targets (Linux x86_64/aarch64/armv7 musl, Windows x86_64-gnu,
> macOS Intel + Apple Silicon), so the durable path is available on every
> supported host rather than x86_64/glibc only. See the cross-platform meta
> RFC ([docs/history/CROSS_PLATFORM_META_RFC.md](history/CROSS_PLATFORM_META_RFC.md)).

### JSON Compatibility

Both tools produce structurally compatible JSON output. The `rustic/parser.py`
module reads the snapshot list in each form they print (rustic groups the
snapshots, restic does not) into `SnapshotInfo` dataclasses.  Which packs a
snapshot needs is not asked of either tool: the snapshot's trees are walked
with the Python reader (`packs_for_snapshot()` in
`src/lcsas/packs/snapshot_coverage.py`, #948).

### Python Reader on Every Data Disc

Every data disc also carries `python_reader.py` — a self-contained
single-file Python script (generated by `standalone_builder.py`) that combines
`_aes_pure.py` and `restic_fallback.py` with zero external dependencies.
This ensures any single data disc can be restored with only a Python 3.10+
interpreter, even without rustic, restic, or the META disc.

---

## 10. CLI Commands

These are the main commands of `lcsas` (`src/lcsas/cli/parser.py`), not
all of them: `lcsas --help` lists every one, and
[WORKFLOWS.md](WORKFLOWS.md) says which page describes it.

```
lcsas init          [--catalog PATH]               Initialize the catalog
lcsas repo add      NAME MIRROR_PATH               Register a repository
lcsas repo list                                    List registered repositories
lcsas repo remove   REPO_ID [--with-packs]         Delete a never-burned repository
lcsas repo retire   REPO_ID                        Mark a repository retired (mirror gone for good)
lcsas repo activate REPO_ID                        Mark a retired repository active again
lcsas scan          [--repo REPO] [--no-prune-sync] Discover new packs, mark pruned
lcsas status        [--redundancy] [--stale-discs] Show archive status summary
lcsas burn          --session ID                   Burn staged ISOs to disc
                    [--location LOC] [--device DEV]
                    [--dry-run]
lcsas stage         [--media-type TYPE]            Stage ISOs for deferred burning
lcsas burn-iso      ISO_PATH [--device DEV]        Burn a pre-built ISO to disc
                    [--emit-receipt PATH]           (cross-machine workflow)
                    [--label LABEL --location LOC]
lcsas restore plan  SNAPSHOT_ID --repo REPO        Generate restore pick list
lcsas restore exec  SNAPSHOT_ID RESTORE_FOLDER        Execute restore from discs
                    --repo REPO --password-file F
lcsas consolidate   VOL_IDS... --media-type TYPE Plan/execute consolidation
                    [--collection NAME]             (its location and media type)
                    [--execute] [--deprecate]       (--deprecate deprecates sources
                                                    after a successful --execute)
lcsas location add  NAME [--description DESC]      Register a location
lcsas verify        [LABEL] [--disc] [--all]       Verify volume integrity
lcsas volume show   LABEL                          Show a volume's discs and events
lcsas catalog import-receipts RECEIPT_FILES...     Import burn receipts
```

---

## 11. Testing Strategy

### Test Media Types

| Type | Capacity | ECC | Purpose |
|------|----------|-----|---------|
| `TEST_TINY` | 2 MB | 0% | Unit + integration tests — fast, fits in RAM |
| `TEST_SMALL` | 4 MB | 0% | Tests of a stage on two disc sizes |

### Test Categories

- **Unit tests** (`tests/unit/`): All modules tested in isolation with in-memory SQLite and mocked subprocesses
- **Integration tests** (`tests/integration/`): End-to-end pipeline with real filesystem operations, requires `rustic`/`xorriso`/`dvdisaster` on PATH
- **End-to-end tests** (`tests/e2e/`): whole drills, such as a burn, a read-back and a restore
- **Recovery hardening** (`tests/recovery_hardening/`): one test for each bug that once passed the levels above
- **Fixtures**: `conftest.py` provides `memory_db`, `populated_db` (20 packs across 5 volumes), `test_config`, `tmp_mirror` (fake Rustic repo layout)

### Running Tests

```bash
make test-unit          # Fast, no external tools needed
make test-integration   # Requires rustic, xorriso, dvdisaster
make test-all           # All four levels; a test whose tool is missing is skipped
make coverage           # With coverage report
```

---

## 12. Label Convention

```
{PREFIX}_{MEDIA}_{YEAR}_{SEQ}
```

`PREFIX` is `label_prefix` (default `LCSAS`). `MEDIA` is the media type,
with MDISC shortened to MD and BDXL to BX (`generate_volume_label` in
`src/lcsas/utils/labels.py`). `SEQ` has at least four digits.

Examples:
- `LCSAS_BD25_2026_0001` — the first volume, a BD25 made in 2026
- `LCSAS_MD100_2026_0003` — the third volume, an MDISC100

The sequence number is global across all media types for a given prefix,
monotonically increasing, ensuring no label collisions. A number is never
issued twice, even after `lcsas session abort` or a volume delete removes
its volume (#676). The catalog keeps the highest number ever issued in the
SQLite header field `PRAGMA user_version` (`src/lcsas/db/label_mark.py`).
This is not a schema change, and every disc catalog carries the field. A
catalog rebuilt from discs takes the highest number found in any disc
catalog, as a mark or as a label.
