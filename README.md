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
- **Self-Contained Restore** — the meta disc bundles restore programs + source so the discs plus the password are enough to restore, with no system dependencies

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
  [owner schedule](docs/guides/occasional-tasks.md#the-monthly-and-yearly-checks) tests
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

LCSAS is a layer on top of rustic: rustic makes the backups, run by you or by
a job of your own, and LCSAS puts them on discs. An archive is run with one
cycle, usually once a month: `rustic backup`
writes the changed data to a mirror on local disk, `lcsas scan` records it,
`lcsas stage` makes ISO images with error correction, `lcsas burn` writes them
once for each location, and `lcsas status` says what is on which disc and what
to do next. The commands, in order, are in the owner's guides:

| You want to | Read |
|---|---|
| set up an archive: install, passwords, config, cards, first discs, META disc | [getting-started.md](docs/guides/getting-started.md) |
| run it from the Docker image, or upgrade | [docker-install.md](docs/guides/docker-install.md) |
| install it from Debian packages | [debian-packages.md](docs/guides/debian-packages.md) |
| keep two collections on two disc types, burned on another computer | [two-media-routine.md](docs/guides/two-media-routine.md) |
| let your own job run rustic, every night for example, and copy the mirror elsewhere | [your-own-backup-job.md](docs/guides/your-own-backup-job.md) |
| check discs, restore files, add a location, replace a disc, change a password | [occasional-tasks.md](docs/guides/occasional-tasks.md) |
| prepare your heirs, and decide who keeps the password | [ESTATE_PLANNING.md](docs/ESTATE_PLANNING.md) |

**The password is the single point of total failure.** Without it nobody can
restore anything, however many discs there are. Put it on paper before the
first `lcsas stage`, and never on or with the discs.

### The master catalog is lost

Do **not** run `lcsas init` on an archive that has discs: an empty catalog
gives every repository a new id, and the next `stage` burns everything again.
Every data disc carries a copy of the catalog: rebuild it from the newest one,
with the steps in
[occasional-tasks.md](docs/guides/occasional-tasks.md#the-master-catalog-is-lost).

## Restoring After a Disaster (Meta Disc)

LCSAS archive discs are encrypted and deduplicated — restoring from them needs a program that can read them. If your archival machine is lost, the machine you restore on may have none.

The **meta disc** solves this by bundling *everything* needed for a restore onto a single extra disc, burned alongside your data volumes and kept at each location. The **only** thing not included is your password, which must be stored separately.

### What's on a Meta Disc

| Path | Contents |
|------|----------|
| `recovery/bin/<triple>/` | Per-platform tier-1 (`lcsas-restore`), share combiner (`lcsas-shares`), disc repair (`lcsas-ecc`) and tier-2 (`rustic-static`) binaries, and a Python for tier 3, for six targets: Linux x86_64/aarch64/armv7 musl, macOS Intel + Apple Silicon, Windows x86_64-gnu.  See [`docs/history/CROSS_PLATFORM_META_RFC.md`](docs/history/CROSS_PLATFORM_META_RFC.md). |
| `metadata/<id>/` | Every backup set's keys, index and snapshots as of the meta disc's build, with its `LCSAS_BACKUP_SET.txt` (the set's name).  The newest data disc carries newer copies. |
| `combine_shares.py`, `keyshare/` | Rebuilds a split password from its share cards (Python 3.10+), and the code it uses |
| `tools/src/` | dvdisaster's source code, the reference for the error correction format |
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

The meta disc carries restore programs for Linux (x86_64, ARM64, ARMv7), macOS
(Apple Silicon and Intel) and Windows (x86_64). The programs of tier 1 are in
`recovery/bin/` and `lcsas meta build` copies them, so there is nothing to
compile. The pinned programs of tiers 2 and 3 are downloaded once, about
600 MB, with `make fetch-recovery`; without them the build stops and lists what
is missing. The targets, the gaps and how the programs are built are in
[docs/workflows/meta-disc.md](docs/workflows/meta-disc.md#cross-platform-recovery-tools-the-six-approved_targets).

### Operational Recommendation

Rebuild and burn an updated meta disc whenever you upgrade LCSAS or system tools. Keep one meta disc at **every** location so that any single location's discs plus the password are enough for a full restore.

```bash
# Typical burn cycle: data volumes + meta disc
lcsas stage --media-type MDISC100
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

A third script, `docker/lcsas-backup`, makes one snapshot of each repository
from the `sources` in the config, then scans; it stops when a folder is
missing and exits 1 when rustic left a file out. It is a convenience: a
[backup job of your own](docs/guides/your-own-backup-job.md) that runs rustic
with other options does as well. A fourth,
`docker/lcsas-stage-all`, runs `lcsas stage --collection NAME`
for each collection named in `LCSAS_STAGE_ORDER`, in that order: the one whose
location takes everything last, so that the highest-numbered disc lists every
backup ([why](docs/guides/two-media-routine.md#3-stage-each-collection-on-the-server)).

```bash
ln -s "$PWD/docker/lcsas"    ~/bin/lcsas
ln -s "$PWD/docker/rustic-c" ~/bin/rustic-c
ln -s "$PWD/docker/lcsas-backup" ~/bin/lcsas-backup

lcsas-backup
lcsas stage --media-type CD700
```

Both mount `LCSAS_ROOT` (default `/srv/lcsas`) as a **single** bind mount, because
staging hardlinks packs out of the mirror and falls back to a full copy on
`EXDEV` — two separate mounts read as two devices and copy every
volume in full (`stage` warns of it). They also run as the invoking user, with that user's other
groups (`--group-add`), so nothing is left root-owned and a file readable only
through a group is not left out of a backup, and pin the container cwd to `LCSAS_ROOT` so relative paths
resolve somewhere predictable. Override with `LCSAS_IMAGE`, `LCSAS_ROOT`,
`LCSAS_CONFIG`, `LCSAS_SRC` (rustic-c source mounts, read-only) and
`LCSAS_EXTRA` (lcsas restore targets, and any other folder outside
`LCSAS_ROOT`: `docker/lcsas` refuses a path in neither, since a file written
there would be lost with the container). `rustic-c` also gives its container
this host's name (`--hostname`; override with `LCSAS_HOSTNAME`), so each
snapshot records the same computer rather than a new container ID per run.
Typed by hand, back up every folder of a repository in one
`rustic-c ... backup` command: see [One snapshot per backup](docs/workflows/backup-and-scan.md#one-snapshot-per-backup).

`[paths].catalog` may point anywhere under `LCSAS_ROOT` or `LCSAS_EXTRA`; every command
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

`.github/workflows/packages.yml` runs on a pull request that touches the
Debian packages (`packaging/`, in the source repository): it builds them and
installs them in clean Debian 12 and Ubuntu 24.04 containers. It publishes
nothing.

The e2e blind-restore suite is intentionally excluded from CI (cdemu/vhba unavailable on GitHub runners). Run it locally before cutting a release.
