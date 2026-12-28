# LCSAS — Linux Cold Storage Archival Suite

Durable, offline-first cold archival for Linux — built so data stays restorable for decades, by a non-specialist, with no cloud provider and no central server. Orchestrates **Rustic** (content-defined chunking), **Xorriso** (ISO mastering), and **DVDisaster** (error correction) to write deduplicated, encrypted data packs onto optical discs (BD-R, M-Disc). Scales to archives of hundreds of discs across multiple repositories.

> **🚨 In an emergency and need to restore data?**
> Start at **[docs/RECOVERY_GUIDE.md](docs/RECOVERY_GUIDE.md)** — it
> routes you to the right OS-specific walkthrough (Linux, macOS,
> Windows, live USB, or disc-only Python reader) in one click.

## Key Capabilities

- **Infinite Incrementalism** — CDC ensures file moves/renames consume zero additional storage payload
- **Per-Repository Isolation** — repositories, each encrypted under its own password, share the same discs
- **A Catalog on Every Disc** — every disc carries a disc catalog: a SQLite copy of the catalog, current as of that disc's burn
- **Local Mirror Strategy** — the mirror stays on local disk, so consolidation needs no offsite discs
- **Bit-Rot Immunity** — DVDisaster RS03 error correction wraps every ISO image
- **Self-Contained Restore** — the meta disc bundles portable tools + source so the discs plus the password are enough to restore, with no system dependencies

## Quick Start

To run an archive of your own, follow the two owner pages. Every step in
them is a command you can paste:

- **[docs/guides/getting-started.md](docs/guides/getting-started.md)** —
  from nothing to the first burned and checked discs: install, the config,
  the cards, the burn cycle, the META disc.
- **[docs/guides/occasional-tasks.md](docs/guides/occasional-tasks.md)** —
  the monthly and yearly checks, and what to do when something changes or
  goes wrong: a new repository or location, a damaged or lost disc, a
  password change, a lost master catalog.

To work on LCSAS itself, see [Development](#development).

## Documentation

Start at the **[documentation index](docs/README.md)** — it routes to the
architecture reference, on-disc formats, owner and heir guides, the workflow
matrix, and the on-disc recovery manuals.

The full synthesized architecture reference lives at
[docs/architecture.md](docs/architecture.md).

## No Independent Security Review

LCSAS v1.0 ships without an independent security review. No outside person
has reviewed LCSAS's own code, including the code that handles the crypto:
the tier-1 C reader's decryption and authentication (scrypt, AES, Poly1305),
the tier-3 Python reader's decryption and authentication, and the SLIP-0039
share code (in Python and in the `lcsas-shares` C binary). The 2026-06
audit was self-graded. The encryption format itself is not LCSAS's: it is
restic's repository format, which rustic also uses.

Why this is acceptable:

- **A reader bug fails loudly.** Every blob is authenticated (a Poly1305
  MAC and a SHA-256 hash), so a bug in a reader's decryption or
  authentication makes the restore reject data instead of restoring wrong
  data. Tier 2 (rustic) and tier 2b (stock restic) share none of the
  readers' code.
- **Tier 2b is the hedge.** It restores with no LCSAS code at all. The steps
  are in [`recovery/docs/RESTORE_STANDARD_TOOLS.txt`](recovery/docs/RESTORE_STANDARD_TOOLS.txt).
- **The silent risk is the share code.** A bug there could write share cards
  that do not rebuild the password. The yearly `lcsas password verify` in the
  [owner schedule](docs/workflows/verify-and-audit.md#owner-schedule) tests
  exactly that: it rebuilds the password from the cards and checks that it
  unlocks the repository.

## Project Structure

```
src/lcsas/
├── cli/          # argparse CLI interface
├── config/       # Settings, media types, TOML config loading
├── db/           # SQLite schema, connection, CRUD, queries
├── rustic/       # Rustic subprocess wrapper (Protocol-based)
├── packs/        # Pack scanner and delta analysis
├── binpack/      # First-fit-decreasing bin packing algorithm
├── staging/      # Staging-area builder, disc catalog + repository metadata
├── iso/          # Xorriso ISO creation wrapper
├── ecc/          # DVDisaster ECC wrapper
├── burn/         # Burn orchestrator (full pipeline)
├── restore/      # Restore planner, executor, Python reader (tier 3)
├── consolidate/  # Volume merger / consolidation
├── meta/         # Meta disc builder (recovery tools)
├── recovery/     # C89 recovery-binary cross-compilation harness (tier-1)
├── keyshare/     # Pure-Python SLIP-0039 Shamir password splitting
└── utils/        # Hashing, filesystem helpers, label generation
```

## Usage Guide

This walkthrough covers a realistic home archival scenario: two family members and two personal directories, backed up onto M-Disc with two copies of every volume (one disc at home, one offsite), with monthly incrementals.

### Scenario

| Directory | Repository | Password File |
|-----------|-----------|----------------|
| `/srv/family1` | `family` | `/root/passwords/family.txt` |
| `/srv/family2` | `family` | `/root/passwords/family.txt` |
| `/srv/personal1` | `personal` | `/root/passwords/personal.txt` |
| `/srv/personal2` | `personal` | `/root/passwords/personal.txt` |

Both repositories write to 100 GB M-Discs. Each burn cycle produces two discs of every volume — one for the home shelf, one for an offsite safe.

### 1. Install

```bash
# Install LCSAS
pip install -e .
```

The master catalog is created in step 5, after the config is written:
`lcsas init` reads the config.

### 2. Create Password Files

Each repository gets its own password so that compromise of one password does not expose the other repository.

```bash
# Make a separate password file for each repository: seven random words
# on ONE line (rustic and every LCSAS reader use only the first line).
# Seven words picked at random are what docs/ESTATE_PLANNING.md asks for,
# and they can be written on a card by hand.  The word list is the package
# `wamerican` on Debian and Ubuntu; without it the files come out empty.
mkdir -p /root/passwords
grep -E '^[a-z]{3,8}$' /usr/share/dict/words | shuf --random-source=/dev/urandom -n 7 | paste -sd ' ' > /root/passwords/family.txt
grep -E '^[a-z]{3,8}$' /usr/share/dict/words | shuf --random-source=/dev/urandom -n 7 | paste -sd ' ' > /root/passwords/personal.txt
chmod 600 /root/passwords/*.txt
wc -w /root/passwords/*.txt        # must show 7 words for each file
```

### Password Backup (Critical)

**Your passwords are the single point of total failure.** If the passwords are
lost, all archived data can never be restored — no matter how many discs
exist. Put each password on paper with one of these, once the repository
is registered (step 6) and before the first `lcsas stage`:

- **A password card** — `lcsas password card --repo family --output family-card.txt`
  prints a card with a box for the password, which you write in by hand, and
  a check code that shows a copied password is right
  (`lcsas password card --check FILE --code CODE`).
- **Share cards** — `lcsas password split --repo family` splits the password
  into five cards, any two of which rebuild it; one card alone
  does not reveal it. Give each card to a different person, and set
  `split = true` for the repository in the config.

Check either one with `lcsas password verify --repo family`
(`--password-file FILE`, or `--share-file CARD` twice), and print the estate
card, which goes with the discs: `lcsas estate card --output estate-card.txt`.
Step 10 of [docs/guides/getting-started.md](docs/guides/getting-started.md)
has these commands in order, and
[docs/ESTATE_PLANNING.md](docs/ESTATE_PLANNING.md) says where each card is
kept.

Passwords must **never** be stored on the same discs as the archive data. The
meta disc intentionally excludes password files.

### 3. Initialize Rustic Repositories (Local Mirrors)

LCSAS uses Rustic to create deduplicated, encrypted local mirrors. Each mirror is your permanent live copy of a repository and stays on your server.

```bash
# Family mirror — one repository backing up two source directories
rustic init \
  --repo /mnt/mirror/family \
  --password-file /root/passwords/family.txt

# Personal mirror — separate password file
rustic init \
  --repo /mnt/mirror/personal \
  --password-file /root/passwords/personal.txt
```

### 4. Write the LCSAS Config

Create `~/.config/lcsas/lcsas.toml`. LCSAS finds the config there by itself,
so no command below names it:

```toml
[paths]
staging = "/mnt/staging"
catalog = "/var/lib/lcsas/catalog.db"

[defaults]
media_type         = "MDISC100"
location           = "Home_Shelf"
optical_device     = "/dev/sr0"
label_prefix       = "ARCHIVE"
metadata_reserve_mb = 100

# Printed on every disc and on the estate card.  Replace each EDIT ME with
# your own text.  password_hints says where the heir finds the password:
# name a person, not a findable place (docs/DISC_CONFIDENTIALITY.md).
# It is free text for all repositories: when different people hold the
# passwords, say who holds which ("family: ask Ann; personal: ask Bob").
# `lcsas stage` refuses any of the three that still says EDIT ME (#960,
# #1009).
[survivability]
archive_owner     = "EDIT ME: your full name"
technical_contact = "EDIT ME: a name and how to reach them"
password_hints    = "EDIT ME: who holds the password, for example: Ask my sister Ann"

[repos.family]
mirror_path   = "/mnt/mirror/family"
password_file = "/root/passwords/family.txt"
# Optional, descriptive only: the folders backed up into this repository.
sources       = ["/srv/family1", "/srv/family2"]

[repos.personal]
mirror_path   = "/mnt/mirror/personal"
password_file = "/root/passwords/personal.txt"

# Optional: the discs kept at one location. `lcsas stage --collection
# bank` stages these repositories for Bank_Box on MDISC100, and holds
# back a last volume that fills less than 90% of its pack space.
# Without min_fill_pct the last volume is staged however full.
# Register the location first: lcsas location add Bank_Box
[collections.bank]
location     = "Bank_Box"
media_type   = "MDISC100"
min_fill_pct = 90
repos        = ["family", "personal"]
# In place of media_type, the disc sizes you have blanks for: the last
# volume of a stage then goes on the smallest that holds it.
# media_types = ["MDISC100", "MDISC50", "MDISC25"]
```

See [docs/workflows/collections.md](docs/workflows/collections.md) for
collections and `lcsas status --json`.

Give a real archive its own `label_prefix` (above, `ARCHIVE`), and a
drill or test archive another, so that a person can tell their discs
apart by the label printed on them.  A disc carries no archive id: the
restore scripts refuse a data disc none of whose repositories is the
archive's, but two archives made with the same prefix have discs whose
labels look alike.

#### How LCSAS Passes Passwords to Rustic

Each `[repos.<name>]` block declares a `password_file` path. LCSAS reads
this path once per operation and forwards it to `rustic` via the
`--password-file` flag for every subprocess invocation (backup, scan,
restore, etc.). The archival CLI honors **no** `$LCSAS_PASSWORD` or
`$RESTIC_PASSWORD` environment variable: where each password file lives
is set in the config, so the same `lcsas.toml` is reproducible across
machines and the CLI never accepts secret material on the command line
or via the environment. (The restore script on the meta disc is the
one exception — `restore.sh` accepts `LCSAS_PASSWORD` to skip its
interactive prompt; see `recovery/docs/ENV_VARS.txt`.)

The `password_file` value is the only supported way to tell LCSAS where
a repository's password file lives. The file itself must already exist
on disk and be readable by the user running `lcsas` — see step 2 and
[Password Backup (Critical)](#password-backup-critical) above for how
to make the password files this field points to and put the passwords
on paper. Password files are deliberately excluded from the meta disc, so a
separate backup is mandatory.

**Where `lcsas` finds the config.** `--config PATH` if given, else the
`LCSAS_CONFIG` environment variable, else `~/.config/lcsas/lcsas.toml`
(`$XDG_CONFIG_HOME/lcsas/lcsas.toml`) when that file is there. With
the config at that default path no command needs `--config`; a config
kept somewhere else is named with `export LCSAS_CONFIG=PATH`. The catalog is
`--catalog`, else the config's `[paths] catalog`; there is no
current-folder default, and only `lcsas init` creates a catalog (any
other command at a path with none says `No catalog at X`, and says to run
`lcsas init` only for a new archive and `lcsas catalog rebuild` for one
that already has discs; see [The master catalog is
lost](docs/guides/occasional-tasks.md#the-master-catalog-is-lost)).

### 5. Check the Config and Create the Master Catalog

```bash
# Must say "Configuration is valid."
lcsas config check

# Create the master catalog, once.  It registers the config's default
# location (Home_Shelf).  Never run it again on an archive that has discs.
lcsas init
```

### 6. Register Repositories and Locations

```bash
lcsas repo add family /mnt/mirror/family

lcsas repo add personal /mnt/mirror/personal

# Check
lcsas repo list

# The second place discs are kept.  `lcsas burn --location` refuses a
# location that is not registered.
lcsas location add Offsite_Safe
```

Make the cards now, before the first `lcsas stage`: see
[Password Backup (Critical)](#password-backup-critical) above.

### 7. Monthly Backup Cycle

Run this each month. Rustic's CDC (content-defined chunking) means only changed data produces new packs — even if files were moved or renamed.

**One snapshot per backup.** Back up all the folders of a repository with one `rustic backup` command, as below, so each run makes one snapshot. The heir's default restore takes the newest snapshot only: two commands (or a rustic profile with two `[[backup.snapshots]]` entries) would leave every folder but the last one out, and `lcsas stage` warns when it sees that. See [One snapshot per backup](docs/workflows/backup-and-scan.md#one-snapshot-per-backup).

```bash
# ── Step 1: Back up source directories into their Rustic mirrors ──

# Family: two directories, one encrypted repository, ONE command (one
# snapshot): never one command per directory
rustic backup \
  --repo /mnt/mirror/family \
  --password-file /root/passwords/family.txt \
  /srv/family1 /srv/family2

# Personal: two directories, separate password file
rustic backup \
  --repo /mnt/mirror/personal \
  --password-file /root/passwords/personal.txt \
  /srv/personal1 /srv/personal2

# ── Step 2: Scan mirrors for new packs ──
#
# LCSAS detects new packs created by the backup and registers them
# in the master catalog. Only genuinely new data is flagged for archival.

lcsas scan

lcsas status
# Output shows unarchived pack count per repository

# ── Step 3: Stage volumes ──
#
# Bin-packs all unarchived packs across both repositories into ISO images
# sized for M-Disc. If data exceeds one disc, multiple volumes are created.
# Each ISO image includes the disc catalog and RS03 ECC.
#
# Staging decouples ISO creation from burning — the machine holding
# the data need not have an optical drive.

lcsas stage --media MDISC100

# Output:
#   Session: 2026-02-14T19:30:00+00:00
#   Staged 2 volumes:
#     /mnt/staging/.../ARCHIVE_MD100_2026_0001.iso  (94.2 GB, 47 packs) on MDISC100
#     /mnt/staging/.../ARCHIVE_MD100_2026_0002.iso  (31.8 GB, 16 packs) on MDISC100
#   Manifest: /mnt/staging/.../session.json

# ── Optional: Remote / Deferred Burning ──
#
# If the archival machine lacks an optical drive, copy the burn session
# to a machine that has one:
#
#   rsync -avP /mnt/staging/<session>/ burner:/tmp/session/
#
#   # On the burner machine (no catalog needed). --emit-receipt
#   # writes a burn-receipt JSON. The .iso.staged file beside each ISO
#   # says which copy and location to expect; burn-iso refuses a data
#   # ISO without it:
#   lcsas burn-iso /tmp/session/ARCHIVE_MD100_2026_0001.iso \
#     --device /dev/sr0 \
#     --emit-receipt /tmp/session/receipts/ --location Home_Shelf
#   lcsas burn-iso /tmp/session/ARCHIVE_MD100_2026_0002.iso \
#     --device /dev/sr0 \
#     --emit-receipt /tmp/session/receipts/ --location Home_Shelf
#
#   # Sync burn receipts back to the archival machine:
#   rsync -avP burner:/tmp/session/receipts/ archiver:/tmp/receipts/
#   lcsas catalog import-receipts /tmp/receipts/*.json

# ── Step 4: Burn the Home Shelf discs ──
#
# Burns all ISO images in the current burn session. LCSAS prompts for
# disc insertion between volumes. The --location tag records where
# these discs are kept. The staged ISO images persist after burning —
# they are kept until Step 6 so more discs can be burned without
# re-staging.

lcsas burn --session latest --location Home_Shelf

# Burns ARCHIVE_MD100_2026_0001.iso → [insert blank disc] → burning → done
# Burns ARCHIVE_MD100_2026_0002.iso → [insert blank disc] → burning → done
# Catalog updated: each pack now has 1 archived copy @ Home_Shelf.

# ── Step 5: Burn the Offsite Safe discs ──
#
# Burns the same staged ISO images again. No re-staging, no re-scan.
# Same burn session, different location tag.

lcsas burn --session latest --location Offsite_Safe

# Catalog updated: each pack now has 2 archived copies.

# ── Step 6: Clean up the staging area ──
#
# Remove staged ISO images after all discs are burned.

lcsas stage --clean --session latest

# ── Step 7: Check status ──

lcsas status
# All packs archived, 0 unarchived. Each pack shows 2 copies.
```

After burning, each disc contains:
- **`data/`** — encrypted pack files from both repositories
- **`metadata/`** — repository metadata: Rustic index, keys, snapshots (per repository)
- **`catalog.db`** — the disc catalog: a SQLite copy of the catalog, current as of this disc's burn
- **`volume_info.json`** — volume identity (label, UUID, media type)
- **`VOLUME_INFO.txt`** — the same in plain text for an heir: label, place in its burn session, when it was prepared, LCSAS version, repositories, pack count and size
- **RS03 ECC layer** — DVDisaster error correction protecting the full ISO image

### Location Management

LCSAS tracks where each disc is kept. Discs can be moved between
locations, and you can sync a location to make sure its discs hold
every archived pack.

```bash
# ── List all known locations and their volume counts ──

lcsas location list
# Output:
#   Home_Shelf    12 volumes, 847 packs, all current
#   Offsite_Safe  10 volumes, 803 packs, 44 packs behind

# ── Record that a disc has moved between locations ──

lcsas location move ARCHIVE_MD100_2026_0003 --from Home_Shelf --to Offsite_Safe

# ── Show which packs a location is missing ──

lcsas location status Offsite_Safe
# Output:
#   Location: Offsite_Safe
#   Packs archived here: 803
#   Packs missing: 44
#     family: 20 packs (2.1 GB)
#     personal: 24 packs (1.8 GB)

# ── Stage & burn only the packs missing from a location ──

lcsas stage --media MDISC100 --for-location Offsite_Safe

lcsas burn --session latest --location Offsite_Safe

# ── Add a new location and bring it up to date ──

lcsas location add Bank_Vault

lcsas stage --media MDISC100 --for-location Bank_Vault

lcsas burn --session latest --location Bank_Vault
```

### 8. Restoring All of Family

To restore the `family` repository (both `/srv/family1` and `/srv/family2`), you need:
1. The password file (`/root/passwords/family.txt`)
2. Any subset of discs that collectively contain all the family packs

LCSAS generates a **pick list** telling you exactly which discs to retrieve.

```bash
# ── Step 1: List available family snapshots ──

rustic snapshots \
  --repo /mnt/mirror/family \
  --password-file /root/passwords/family.txt

# Pick the snapshot you want (e.g., the latest: "abc123def456")

# ── Step 2: Generate a restore pick list ──
#
# This queries the master catalog to map the snapshot's required
# packs to disc labels.

lcsas restore plan abc123def456 --repo family

# Output:
#   Restore Pick List for snapshot abc123def456
#   ─────────────────────────────────────────────
#   ARCHIVE_MD100_2026_0001  12 packs  (2.3 GB)
#   ARCHIVE_MD100_2026_0003   8 packs  (1.7 GB)
#   ARCHIVE_MD100_2026_0005   3 packs  (0.4 GB)
#   ─────────────────────────────────────────────
#   Total: 23 packs across 3 volumes
#   Missing packs: 0
#
# Either disc (Home Shelf or Offsite Safe) works — the catalog
# tracks every disc of each volume. If a disc is damaged,
# LCSAS routes to a surviving disc.

# ── Step 3: Mount the discs and execute restore ──
#
# Insert each disc listed in the pick list. LCSAS extracts the
# needed packs into a restore cache, then runs Rustic restore
# against the assembled cache.

lcsas restore exec abc123def456 /srv/restored \
  --repo family --password-file /root/passwords/family.txt

# LCSAS will:
#   1. Prepare a restore cache with the repository metadata
#   2. Prompt you to insert each disc from the pick list
#   3. Ingest required packs from each disc (skips packs already cached)
#   4. Run `rustic restore` against the assembled cache
#
# Result: /srv/restored/ contains the full family1 + family2 tree
# exactly as it was at snapshot abc123def456.
```

#### Restoring from Offsite Discs

If your home shelf discs are lost or damaged, the offsite discs work identically. LCSAS pick lists know about every disc of each volume — if the home disc of `ARCHIVE_MD100_2026_0001` is destroyed, the offsite disc is automatically used instead.

```bash
# Check the damaged home disc
lcsas verify ARCHIVE_MD100_2026_0001 --location Home_Shelf
# → If verification fails, a VERIFY_FAIL event is recorded in the
#   volume's audit trail. Taking the disc out of service is a
#   separate, explicit step:
lcsas disc deprecate ARCHIVE_MD100_2026_0001 Home_Shelf

# Re-plan — LCSAS routes to surviving offsite discs
lcsas restore plan abc123def456 --repo family
# Pick list now points to offsite discs instead
```

Record a disc you destroyed with `disc destroy`, and one you cannot find with `disc destroy --lost`: both get the disc status `DESTROYED`, and the volume's events say which. A lost disc may be in a stranger's hands, so the command reminds you that it carries the disc catalog and the locked key files (see [docs/DISC_CONFIDENTIALITY.md](docs/DISC_CONFIDENTIALITY.md)). When the last in-service disc of a volume goes, the volume is lost: `lcsas status` shows it as `LOST` (the catalog records `DEPRECATED`), and the command lists the packs now only in the mirror, which the next `lcsas stage` burns again, and, loudly, any pack that was also pruned from the mirror, which neither the mirror nor any disc in service holds any more.

```bash
lcsas disc destroy --lost ARCHIVE_MD100_2026_0001 Offsite_Safe
```

#### Restoring a Single Directory

Restore the snapshot as above, but name a folder that keeps the pack cache. Then rustic restores a folder of it from that cache, written `SNAPSHOT:FOLDER`:

```bash
lcsas restore exec abc123def456 /srv/restored --repo family --cache-dir /srv/restore-cache
rustic restore abc123def456:/srv/family2 /srv/family2-restored \
  --repo /srv/restore-cache \
  --password-file /root/passwords/family.txt
```

### The master catalog is lost

If the master catalog is gone (a dead disk, a deleted file) and the archive already has burned discs, do **not** run `lcsas init`. An empty catalog gives every repository a new id, `scan` then reports every pack as unarchived, and the next `stage` would burn everything again beside the discs that carry the old ids.

Every disc carries a disc catalog, so rebuild the master catalog from the discs. Mount or extract the disc with the highest number at any location, since the newest disc may be kept at another location than the one nearest to you (with a drive for each disc, you may name every disc you hold, each once), and name the catalog path from your config as `--output`:

```bash
lcsas catalog rebuild /mnt/disc1 /mnt/disc2 \
  --output /var/lib/lcsas/catalog.db
```

The rebuild makes a new catalog: it refuses a file at `--output` that already holds records (move it aside first, with its `-wal` and `-shm`), and it refuses discs of two archives. The rebuilt catalog knows what the newest disc read knew. The command lists what it could not know and the commands that record it again, such as where the discs of the newest burn session are kept (`lcsas verify LABEL --disc --location NAME`, for each disc it lists). Then run `lcsas scan` and `lcsas status` as usual. Details: [`lcsas catalog rebuild`](docs/workflows/consolidate-and-catalog-ops.md#lcsas-catalog-rebuild).

### Summary

| Step | Frequency | What Happens |
|------|-----------|-------------|
| Rustic backup | Monthly | CDC dedup, encrypt, write to local mirror |
| LCSAS scan | Monthly | Detect new packs, update catalog |
| LCSAS stage | Monthly | Bin-pack → stage → ISO → ECC |
| LCSAS burn (×N) | Monthly | Burn staged ISOs, once per location |
| Location sync | As needed | Stage + burn delta for a location that's fallen behind |
| Location move | As needed | Record that a disc moved between locations |
| Store offsite discs | Monthly | Carry discs to safe deposit / relative's house |
| LCSAS status | Anytime | Check all packs archived, check redundancy per location |
| Disc checks | See the [owner schedule](docs/workflows/verify-and-audit.md#owner-schedule) | Read discs back, re-burn on any read error, test restore, yearly drill |
| Restore | When needed | Pick list → mount discs → cache assembly → Rustic restore |

## Restoring After a Disaster (Meta Disc)

LCSAS archive discs are encrypted and deduplicated — restoring from them needs a program that can read them. If your archival machine is lost, the machine you restore on may have none.

The **meta disc** solves this by bundling *everything* needed for a restore onto a single extra disc, burned alongside your data volumes and kept at each location. The **only** thing not included is your password, which must be stored separately.

### What's on a Meta Disc

| Path | Contents |
|------|----------|
| `recovery/bin/<triple>/` | Per-platform tier-1 (`lcsas-restore`), share combiner (`lcsas-shares`), disc repair (`lcsas-ecc`) and tier-2 (`rustic-static`) binaries for six targets: Linux x86_64/aarch64/armv7 musl, macOS Intel + Apple Silicon, Windows x86_64-gnu.  See [`docs/history/CROSS_PLATFORM_META_RFC.md`](docs/history/CROSS_PLATFORM_META_RFC.md). |
| `metadata/<id>/` | Every backup set's keys, index and snapshots as of the meta disc's build, with its `LCSAS_BACKUP_SET.txt` (the set's name).  The newest data disc carries newer copies. |
| `tools/` | Portable Linux x86_64 tools (rustic, Python 3) and shared libraries for the bundled CPython interpreter (tier-3 fallback) |
| `lcsas/src/` | Complete LCSAS source code (zero pip dependencies) |
| `recovery/docs/` | On-disc recovery manual (`RESTORE.txt`, `TIERS.txt`, `ENV_VARS.txt`, …) |
| `restore.sh` | Interactive restore script — start here |
| `restore.bat` | Windows entry point |
| `recovery/scripts/restore_auto.sh` | Automation only: runs `restore.sh` for every backup set with one password file; it asks nothing while that file opens every set (off the disc root, so heirs see one restore script) |
| `python_reader.py` | Tier-3 Python reader (requires only Python 3.10+) |
| `source/` | The developer files: this `README.md`, `pyproject.toml` and the project documentation (`docs/`) |
| `VOLUME_INFO.txt` | Plain-text note: this is the meta disc, when it was built, the LCSAS version |
| `volume_info.json` | Machine-readable details of this disc |
| `MANIFEST.sha256` | SHA-256 of every file outside `recovery/` (`recovery/MANIFEST.sha256` lists the files inside it): `sha256sum -c MANIFEST.sha256` at the disc root checks them |

### Building a Meta Disc

```bash
# Build the meta disc contents into a directory in the staging area
lcsas meta build --output /mnt/staging/meta

# Or build from another source checkout (/opt/lcsas here): run that
# checkout's own code, so the whole disc comes from one source tree
PYTHONPATH=/opt/lcsas/src python3 -m lcsas meta build --output /mnt/staging/meta --project-root /opt/lcsas
```

The output directory can then be mastered to an ISO image and burned alongside your data volumes, with one meta disc kept at each location. The commands that master and burn it are in step 12 of [docs/guides/getting-started.md](docs/guides/getting-started.md).

### Restoring from Discs Only

In a disaster scenario, you have:
1. The data discs (or their ISO images)
2. The meta disc (or its ISO image)
3. Your password (stored separately, e.g. in a safe)

No system-installed `rustic`, `xorriso`, or LCSAS is required — everything is
on the meta disc.

#### Physical Disc Swap (the normal path)

Insert the meta disc, mount it, and run `restore.sh` from it. The script
asks which backup set to restore and for its password, and pauses whenever it
needs the next data disc.

The heir's step-by-step procedure is not repeated here. It lives in one
place: [`recovery/docs/RESTORE.txt`](recovery/docs/RESTORE.txt) (Linux and
macOS) and [`recovery/docs/RESTORE_WINDOWS.txt`](recovery/docs/RESTORE_WINDOWS.txt)
(Windows), both on the meta disc. They cover the exact commands, the
questions the script asks, the disc swap steps, resuming a stopped restore,
restoring from ISO images when you have no optical drive, and all
environment variables.

### Supported recovery platforms

The meta disc can carry prebuilt recovery binaries for six target
platforms.  The supported matrix (cross-platform meta disc work
landed across Phase 21.1–21.12 — see the original design RFC (historical) [`docs/history/CROSS_PLATFORM_META_RFC.md`](docs/history/CROSS_PLATFORM_META_RFC.md)):

| Target | OS | Notes |
|---|---|---|
| `x86_64-unknown-linux-musl` | Linux x86_64 | static (musl), no host glibc dependency |
| `aarch64-unknown-linux-musl` | Linux ARM64 | static; covers Apple Silicon-via-Asahi, Raspberry Pi 4/5, AWS Graviton |
| `armv7-unknown-linux-gnueabihf` | Linux 32-bit ARM | ARMv7 and newer: Raspberry Pi 2/3 (not the ARMv6 Pi 1 or Zero: see TIERS.txt "ARMV6") |
| `aarch64-apple-darwin` | macOS Apple Silicon | native |
| `x86_64-apple-darwin` | macOS Intel | native |
| `x86_64-pc-windows-gnu` | Windows x86_64 | restore via `restore.bat` |

For each target the meta disc bundles upstream-pinned binaries:

- **Tier 2 — `rustic`** (from the
  [upstream release matrix](https://github.com/rustic-rs/rustic/releases))
- **Tier 3 — stripped CPython 3.12 interpreter** (from
  [python-build-standalone](https://github.com/astral-sh/python-build-standalone/releases))
  for the Python reader

Both are pinned by SHA-256 in [`recovery/UPSTREAM.sha256`](recovery/UPSTREAM.sha256)
and downloaded with `make fetch-recovery` before building a meta disc.
The cache lives at `~/.cache/lcsas/recovery-binaries/` (override with
`$LCSAS_RECOVERY_CACHE`) and is reused across rebuilds — the first build
is the only one that needs network.

```bash
make fetch-recovery   # one-time: ~600 MB download (6 targets × rustic + python)
lcsas meta build --output /mnt/staging/meta
```

If you skip `make fetch-recovery`, the build stops and lists what is
missing.

### Tier 1 (`lcsas-restore`) cross-platform coverage

The recovery cascade declares three tiers (see
[`recovery/docs/TIERS.txt`](recovery/docs/TIERS.txt)):

| Tier | Binary | Cross-platform today? |
|---|---|---|
| **1** (primary) | our C89 `lcsas-restore` against vendored sqlite/zstd | **All 6 approved targets** (Phase 21.10.b/.11/.12) |
| 2 (fallback) | upstream `rustic-static` | All 6 targets bundled |
| 3 (last resort) | bundled CPython + `python_reader.py` | All 6 targets bundled |

The intent (see PR #30 and `recovery/docs/TIERS.txt`): tier 1 is
the **primary** recovery tool because C89 has been ABI-stable for
35 years and our binary depends only on a working libc.  Tier 2
exists as a hedge in case our binary won't run for some reason.

**Building tier-1 binaries for your meta disc.**  The bundler
copies cross-built `lcsas-restore` binaries from
`recovery/bin/<short-arch>/` into the meta disc's per-target
directories.  Trigger the cross-builds yourself with:

```bash
make build-recovery   # all reachable targets via `lcsas recovery build`
# or just one:
lcsas recovery build --arch x86_64           # Linux musl, native
lcsas recovery build --arch aarch64          # Linux musl, ARM64
lcsas recovery build --arch armv7            # Linux musl, 32-bit ARM (musleabihf)
lcsas recovery build --arch x86_64-windows   # Windows, via zig cc
lcsas recovery build --arch x86_64-macos     # macOS Intel,    via zig cc
lcsas recovery build --arch aarch64-macos    # macOS Apple Silicon, via zig cc
```

Then `lcsas meta build` picks them up automatically (no flags
needed — the bundler maps short-arch → rust-triple at copy time).

The default cross-compiler per Linux target is the canonical
musl-cross-make prefix (`<arch>-linux-musl-gcc` for most;
`armv7-linux-musleabihf-gcc` for the hardfloat 32-bit ARM
variant).  Override with `--cc` if your toolchain ships a
different name, or to use `zig cc`:

```bash
lcsas recovery build --arch armv7 \
    --cc "zig cc -target armv7-linux-musleabihf"
```

The Windows and macOS targets always use `zig cc` (via the
`python3 -m ziglang cc` Python wheel — `pip install ziglang` if it
isn't present).  Notably, the macOS targets do **not** require
the Apple SDK: zig bundles enough libSystem definitions to link
Mach-O executables for both Apple Silicon and Intel.  The owner
must still notarize or codesign the binary themselves if they
want macOS Gatekeeper to bless it; unsigned binaries still run
via Finder's "Open anyway" path.

All six approved targets now ship a tier-1 `lcsas-restore` binary
(Phase 21.12), so the C89 durability layer is present on each.  For a
target that is **not** bundled (the coverage gaps below), the cascade
falls through tier 1 (missing) → tier 2 (works) so restore still
succeeds; you just lose the "C89 binary depends only on libc + kernel"
durability layer.

### Decisions about coverage gaps

Targets **not** currently bundled, and the rationale (full discussion
in the original design RFC (historical) [`docs/history/CROSS_PLATFORM_META_RFC.md`](docs/history/CROSS_PLATFORM_META_RFC.md) §6 Q1):

- **RISC-V** — upstream rustic (tier 2) does not yet ship a release
  artifact for `riscv64gc-unknown-linux-gnu`, and we don't cross-compile
  rustic ourselves; will be added when upstream ships. `lcsas recovery
  build` builds tier 1 only for the six approved targets, so riscv64
  has no tier-1 build target either.
- **i686** (32-bit x86) — upstream ships it but the number of heirs
  restoring on 32-bit x86 in 2026+ is vanishingly small.
- **FreeBSD / OpenBSD** — no upstream rustic.  The heir must install
  `rustic` from ports.
- **Windows ARM64** — no binaries of its own.  `restore.bat` runs the
  x86-64 programs there: Windows 11 on ARM runs them itself, Windows 10
  on ARM does not.  Not tested on a real ARM computer.

The restore driver (`recovery/scripts/restore.sh`) auto-detects the
restoring host's `(uname -s, uname -m)` and selects the right
`bin/<target>/` subtree.  Override with `$LCSAS_PLATFORM=<target-triple>`
if auto-detection misfires (e.g. when running under QEMU or chroot).

### Operational Recommendation

Rebuild and burn an updated meta disc whenever you upgrade LCSAS or system tools. Keep one meta disc at **every** location so that any single location's discs plus the password are enough for a full restore.

```bash
# Typical burn cycle: data volumes + meta disc
lcsas stage --media MDISC100
lcsas meta build --output /mnt/staging/meta
# Master meta/ to ISO, then burn both data and meta ISOs
lcsas burn --session latest --location Home_Shelf
lcsas burn --session latest --location Offsite_Safe
```

## Testing

Uses the `TEST_TINY` (2 MB) media type for fast pipeline tests without optical hardware. Integration tests auto-skip when external tools are not installed.

```bash
make test-unit         # Pure Python, no external deps
make test-integration  # Requires rustic, xorriso, dvdisaster
make coverage          # HTML coverage report
```

## Development

```bash
# Install in development mode
make dev

# Run unit tests (no external tools required)
make test-unit

# Run all tests (requires rustic, xorriso, dvdisaster)
make test-all
```

LCSAS shells out to three external binaries: **rustic**, **xorriso**, and **dvdisaster**. The integration test suite exercises real subprocess calls against these tools (no Protocol mocks), so you need them on your `PATH` before running `make test-integration`. CI runs the same versions documented here.

### Pinned tool versions

| Tool        | Version pinned in CI | Notes |
|-------------|----------------------|-------|
| rustic      | **v0.11.2**          | matches `.github/actions/install-rustic/action.yml` |
| xorriso     | distro-provided      | any recent version is fine |
| dvdisaster  | 0.79.6 or newer      | RS03 encoder must be present |
| cdemu       | distro-provided      | optional, only for the e2e blind-restore suite |

### Install rustic

The CI workflow downloads the official release tarball from `rustic-rs/rustic` and drops the binary into `$HOME/.local/bin`. Mirror that locally:

```bash
# Linux x86_64 — same artifact CI uses
VERSION=0.11.2
ASSET="rustic-v${VERSION}-x86_64-unknown-linux-gnu.tar.gz"
SHA256="fb7b74a14418b2dd070360c9abb22607f8559bdd344a0adf1b33bc2e31f83f5f"
curl -fsSL -O "https://github.com/rustic-rs/rustic/releases/download/v${VERSION}/${ASSET}"
echo "${SHA256}  ${ASSET}" | sha256sum -c -
tar -xzf "${ASSET}"
install -m 0755 rustic "$HOME/.local/bin/rustic"
rustic --version
```

Alternatively, build from source with Cargo (adds a ~5 minute Rust toolchain step but works on any architecture):

```bash
cargo install --locked --version 0.11.2 rustic-backup
```

The Cargo crate is named `rustic-backup` (the `rustic` crate name is taken). It installs an executable called `rustic`.

### Install xorriso

```bash
# Debian / Ubuntu
sudo apt-get install -y xorriso

# Fedora / RHEL
sudo dnf install -y xorriso

# macOS (Homebrew)
brew install xorriso
```

### Install dvdisaster

```bash
# Debian 13 / Ubuntu 24.04 or newer
sudo apt-get install -y dvdisaster
dvdisaster --version        # LCSAS needs 0.79.6 or newer

# Debian 12 / Ubuntu 22.04 package 0.79.5, which cannot make 100 GB media;
# `lcsas stage` refuses it. Build from source, or use the Docker image below.

# Fedora / RHEL — not in default repos; build from source:
#   https://dvdisaster.jcea.es/

# macOS — no official Homebrew formula. Build from source or run inside a
# Linux container/VM. The integration suite auto-skips when dvdisaster is
# missing.
```

### Install cdemu (optional — e2e blind-restore only)

The `make blind-restore` target uses cdemu to expose ISO files as virtual optical drives. It requires the **vhba** kernel module, which is not available on most CI runners (including GitHub Actions) — that's why the CI workflow does **not** run the e2e suite. To run it locally on Linux:

```bash
sudo apt-get install -y cdemu-client cdemu-daemon vhba-dkms
sudo modprobe vhba
sudo make blind-restore
```

On macOS / non-Linux hosts the blind-restore suite is unsupported; rely on `make test-integration` instead.

### Running on a host without Python 3.11+ (Docker)

The owner's page, with the install, upgrade and rollback steps in order, is
[docs/guides/docker-install.md](docs/guides/docker-install.md). This section
is the background.

LCSAS requires Python ≥ 3.11 (`tomllib`, `StrEnum`), which rules out older
distributions — Debian 10 ships Python 3.7. `docker/Dockerfile.host-a` packages
the assembly half of the pipeline so such a host can still scan, bin-pack,
stage, master ISOs, and apply ECC. Debian 12 supplies python 3.11.2 and xorriso
1.5.4. Its dvdisaster 0.79.5 predates 100 GB media, so the build compiles
dvdisaster 0.79.10-pl6 (command line only) from the source tarball pinned in
`recovery/UPSTREAM.sha256`. rustic is the v0.11.2 musl artifact pinned there as
the tier-2 recovery reader.

The image is **host A only** — it never touches optical hardware, so it needs no
device passthrough and runs unprivileged. Burning happens on the host with the
drive via `lcsas burn-iso`, which requires no catalog and no mirror. See
[docs/workflows/burn-iso-portable.md](docs/workflows/burn-iso-portable.md).

```bash
docker build -t lcsas:host-a -f docker/Dockerfile.host-a .
docker/smoke-test
```

`docker/smoke-test` checks the new image before you use it: the tool versions,
the error correction layout for 100 GB media, a small stage as your own user,
and a CD-size stage whose error correction repairs a damaged copy. It needs
about 3 GB under `$TMPDIR` (default `/tmp`), touches nothing in `LCSAS_ROOT`,
and ends with `PASSED`.

The base image is pinned by digest, and dvdisaster and rustic by SHA-256. The
apt packages (python3, xorriso and the libraries) are whatever Debian 12 has on
the day: the build prints their versions, and so does `docker/smoke-test`. To
be able to go back to one exact image, keep a copy of it:

```bash
docker save lcsas:host-a | gzip > lcsas-host-a.tar.gz
```

Two wrappers ship alongside it — symlink them onto `PATH`:

| Script | Runs |
|---|---|
| `docker/lcsas` | LCSAS itself; auto-injects `--config` (the container sees neither the host's `LCSAS_CONFIG` nor its `~/.config/lcsas`) |
| `docker/rustic-c` | the image's pinned rustic, so the mirror is written by the same build the recovery cascade reads |

A third script, `docker/lcsas-stage-all`, runs `lcsas stage --collection NAME`
for each collection named in `LCSAS_STAGE_ORDER`, in that order: the one whose
location takes everything last, so that the highest-numbered disc lists every
backup ([why](docs/guides/two-media-routine.md#3-stage-each-collection-on-the-server)).

```bash
ln -s "$PWD/docker/lcsas"    ~/bin/lcsas
ln -s "$PWD/docker/rustic-c" ~/bin/rustic-c

lcsas scan
lcsas stage --media CD700
rustic-c -r /srv/lcsas/mirror/personal \
    --password-file /srv/lcsas/passwords/personal.txt backup /srv/data/personal
```

Both mount `LCSAS_ROOT` (default `/srv/lcsas`) as a **single** bind mount, because
staging hardlinks packs out of the mirror and falls back to a full copy on
`EXDEV` — two separate mounts read as two devices and silently copy every
volume in full. They also run as the invoking user, with that user's other
groups (`--group-add`), so nothing is left root-owned and a file readable only
through a group is not left out of a backup, and pin the container cwd to `LCSAS_ROOT` so relative paths
resolve somewhere predictable. Override with `LCSAS_IMAGE`, `LCSAS_ROOT`,
`LCSAS_CONFIG`, `LCSAS_SRC` (rustic-c source mounts, read-only) and
`LCSAS_EXTRA` (lcsas restore targets, and any other folder outside
`LCSAS_ROOT`: `docker/lcsas` refuses a path in neither, since a file written
there would be lost with the container). `rustic-c` also gives its container
this host's name (`--hostname`; override with `LCSAS_HOSTNAME`), so each
snapshot records the same computer rather than a new container ID per run.
Back up every folder of a repository in one `rustic-c ... backup` command,
as in the example: see [One snapshot per backup](docs/workflows/backup-and-scan.md#one-snapshot-per-backup).

`[paths].catalog` may point anywhere under `LCSAS_ROOT`; every command
honours it, and `LCSAS_CONFIG` is injected automatically.

The image bakes in `src/`, so rebuild it after changing LCSAS source.

On a pre-bullseye Docker host, bookworm's glibc can trip an old `libseccomp2`
under Docker's default seccomp profile; install `libseccomp2` ≥ 2.4.4 from
backports on the host if containers fail in unexplained ways.

### Continuous integration

`.github/workflows/test.yml` runs once on every pull request commit and on every
push to master (a tag push starts no workflow):

1. Installs rustic from the pinned release tarball above
2. `apt-get install`s xorriso + dvdisaster
3. `make dev` → `make -C recovery all test` (C smoke: build every recovery
   binary + run the C unit tests) → `make test-unit` →
   `make test-integration` → `make test-e2e` → `make typecheck` →
   `make lint`
4. A second `recovery-hardening` job runs the recovery-hardening suite,
   including `make shell-coverage`

`.github/workflows/weekly.yml` is the only scheduled workflow. Every
Monday it calls the slow canaries (bin-parity, the ECC repair proof, the
macOS and Windows restore journeys, the upstream and format canaries, the
live-USB drill, the Docker image smoke test and the opt-in hardening gates in
`opt-in-gates.yml`) and files an issue for each one that goes red.

The e2e blind-restore suite is intentionally excluded from CI (cdemu/vhba unavailable on GitHub runners). Run it locally before cutting a release.
