# Disc-Only Restore with the Python Reader (Tier 3)

> **Single source for the steps:** the heir's step-by-step procedure is `recovery/docs/RESTORE.txt` (Linux and macOS) and `recovery/docs/RESTORE_WINDOWS.txt` (Windows) on the META disc. In the repository: [RESTORE.txt](../../recovery/docs/RESTORE.txt), [RESTORE_WINDOWS.txt](../../recovery/docs/RESTORE_WINDOWS.txt). This file covers the tier-3 Python reader in depth, with its variant axes, expected outcomes, and tests. The heir's short route to tier 3 is in RESTORE.txt.

> Recovery tier 3 — the fallback of last resort. A single LCSAS data disc,
> a Python 3.10+ interpreter, the password, and **nothing else**.
> No META disc. No network. No `rustic`/`restic` binary. No installed
> `lcsas` package. No cross-disc reconstruction.

This document is the doomsday playbook that proves the project's
"zero runtime dependencies" claim
(`CLAUDE.md` — *Key design patterns / Zero runtime dependencies*). Every
LCSAS data disc carries tier 3, the self-contained Python reader
(`python_reader.py`) that reads encrypted restic packs using only
the standard library, plus its disc catalog (SQLite) that lets the
disc identify itself without the master catalog.

Sibling restore routes (more capable, prefer them when available):

- `docs/workflows/restore-host-linux.md` — full LCSAS install on Linux
- `docs/workflows/restore-live-usb.md` — no working computer: boot a
  live-Linux USB (no LCSAS disc is bootable)
- `docs/workflows/restore-windows.md` — Windows host with rustic.exe
- `docs/workflows/meta-disc.md` — how the META disc is built

---

## Table of contents

1. [When to use Tier 3](#when-to-use-tier-3)
2. [What every data disc contains](#what-every-data-disc-contains)
3. [Workflow A — Mount a single data disc anywhere Python runs](#workflow-a--mount-a-single-data-disc-anywhere-python-runs)
4. [Workflow B — Run `python_reader.py` from the disc](#workflow-b--run-python_readerpy-from-the-disc)
5. [Workflow C — `lcsas restore from-disc` (convenience wrapper)](#workflow-c--lcsas-restore-from-disc-convenience-wrapper)
6. [Workflow D — Use the disc catalog](#workflow-d--use-the-disc-catalog)
7. [Workflow E — AES-256-CTR + Poly1305 + zstd decrypt path](#workflow-e--aes-256-ctr--poly1305--zstd-decrypt-path)
8. [Workflow F — Restore a single file vs a full snapshot](#workflow-f--restore-a-single-file-vs-a-full-snapshot)
9. [Hard limits of Tier 3](#hard-limits-of-tier-3)
10. [Test coverage matrix](#test-coverage-matrix)
11. [Consolidated source refs](#consolidated-source-refs)

---

## When to use Tier 3

Use this path **only** if all higher tiers are unreachable. Tier 3
is slow: about 8 MB/s for photos and 1 MB/s for text when an OpenSSL
is on the computer, else about 2 hours per GB (`recovery/docs/TIERS.txt`,
"TIER 3: SPEED"), and it reads packs only from its
configured search paths — multi-disc snapshots need the heir's help: merge
every disc's `data/` into one cache first, pass one `--mount-point` per
disc, or answer the interactive disc-swap prompt
(`DiscSearch._find_pack_path()` in
`src/lcsas/restore/_disc_search.py`).

Pick Tier 3 when, and only when:

- No working `rustic` or `restic` binary is available for the host
  architecture.
- The META disc is lost, damaged, or its bundled binaries cannot
  execute (different CPU, glibc ABI break).
- Internet access is unavailable, so a new binary cannot be downloaded.
- You hold **at least one** data disc (and the password) whose
  contents include the snapshot you want.

If the snapshot you want spans multiple discs and rustic is unavailable,
either extract pack files from every relevant disc into a single cache
directory **before** invoking the restorer, or lean on the
restorer's own disc handling (which `lcsas restore from-disc`, Workflow C,
uses): since #234 `python_reader.py`
accepts repeatable `--mount-point` roots and, when interactive, prompts
for the next disc whenever a pack is not found in any search path
(`DiscSearch._find_pack_path()`).

---

## What every data disc contains

The `HolographicInjector` ensures every disc is self-describing
(`src/lcsas/staging/metadata.py`). After
`HolographicInjector.write_*` runs during the burn pipeline, the root
of each ISO contains:

| Path on disc | Source | Purpose for Tier 3 |
| --- | --- | --- |
| `data/` | hardlinked packs (`staging/builder.py`) | The encrypted restic pack files. Two-level `data/<prefix>/<sha256>` layout (`pack_dest_path()` in `src/lcsas/utils/pack_layout.py`); the restorer also accepts flat `data/<sha256>` (`DiscSearch._find_pack_path()`). |
| `metadata/<repo>/` | mirror copy (`HolographicInjector.inject_metadata()`) | One folder per repository, named by its id (a UUID since `repo add`; the name for older repositories). |
| `metadata/<repo>/LCSAS_BACKUP_SET.txt` | written by `inject_metadata()` | Plain `key=value` marker: the repository's `id`, `name`, `name_cmd` and `split` (whether its password is split into share cards). `grep -H '^name=' DISC/metadata/*/LCSAS_BACKUP_SET.txt` maps folders to names. |
| `metadata/RETIRED_SETS.txt` | written by `write_retired_sets()` (#992) | The retired backup sets: `#` comment lines, then one `id\|label\|date\|name` line per set (the last disc that holds its files, the day it was prepared; `-` when no disc in service holds them). The restore scripts count these ids as the archive's, so a disc that holds only retired sets is not taken for another archive's. |
| `metadata/<repo>/index/` | mirror copy (`HolographicInjector.inject_metadata()`) | Encrypted blob → pack offset map. |
| `metadata/<repo>/snapshots/` | mirror copy (`inject_metadata()`) | Encrypted snapshot pointers (root tree IDs). |
| `metadata/<repo>/keys/` | mirror copy (`inject_metadata()`) | scrypt-protected master key files. |
| `metadata/<repo>/config` | mirror copy (`inject_metadata()`) | Repository version + chunker params. |
| `catalog.db` | master catalog (`inject_catalog()`) | Disc catalog — every disc carries the catalog as of its burn. |
| `volume_info.json` | written by `write_volume_info()` | UUID, label, pack manifest. |
| `VOLUME_INFO.txt` | written by `write_volume_info()` | The same in plain text for a human: label, place in its burn session, when the volume was prepared (before the burn), LCSAS version, media type, repositories, pack count and size. |
| `python_reader.py` | written by `write_standalone_restorer()` | The Python reader, tier 3 (this document's hero). |
| `RESTORE_INSTRUCTIONS.txt` | written by `write_restore_instructions()` | Plain-text steps for a human. |
| `START_HERE.txt`, `PASSWORD_INFO.txt`, `CONFIG_SUMMARY.txt`, `DISC_CARE.txt` | survivability docs (`write_start_here()`, `write_key_info()`, `write_config_summary()`, `write_disc_care()`) | Onboarding for a non-technical finder. |
| `combine_shares.py`, `keyshare/`, `SHARE_FORMAT.md` | written by `write_share_combiner()` (#1001) | Rebuilds a split password from its share cards with Python 3.10 or newer, no META disc needed: `python3 combine_shares.py card1.txt card2.txt > ~/password.txt`. |

The password (`PASSWORD_INFO.txt` lists which one) is **never** on the
disc; the heir must supply it
(stated in the text written by
`HolographicInjector.write_restore_instructions()`).

---

## Workflow A — Mount a single data disc anywhere Python runs

**Purpose:** Make the disc's filesystem visible to a Python interpreter
on any OS so that `python_reader.py` can run against it.

**Prerequisites:**

- Python 3.10+ (stdlib only).
- The data disc, either physical (BD/DVD/M-Disc) or as an ISO image.
- Read access to the disc (no write needed).
- The password file (NOT on the disc — see the note written by
  `HolographicInjector.write_restore_instructions()`,
  `src/lcsas/staging/metadata.py`).

**Steps:**

1. Insert the optical disc, or copy the ISO to local storage.
2. Mount or extract the disc using whatever the host OS provides
   (the on-disc `RESTORE_INSTRUCTIONS.txt`, written by
   `write_restore_instructions()`, uses the folder a disc opens in, or
   `sudo mount /dev/sr0 /mnt`, and extracts a disc image with
   `xorriso`):
   - Linux: `sudo mount -o loop,ro VOLUME.iso /mnt/disc`
   - macOS: `hdiutil attach VOLUME.iso` (auto-mounts read-only).
   - Windows: right-click the `.iso` → *Mount*, or insert physical
     disc — Explorer assigns a drive letter.
   - Anywhere with `7z`: `7z x VOLUME.iso -o/tmp/vol1/`.
   - Anywhere with `xorriso`: `xorriso -osirrox on -indev VOLUME.iso
     -extract / /tmp/vol1/` (step 1 of "HOW TO RESTORE (manual)" in the
     same instructions text).
3. Confirm the mount/extract is complete by listing the root and
   checking for `python_reader.py`, `catalog.db`, and
   `metadata/` (the "DISC CONTENTS" listing in
   `RESTORE_INSTRUCTIONS.txt`).
4. Note the mount path — call it `DISC` in later steps.

**Expected outcome:** `DISC/python_reader.py`,
`DISC/catalog.db`, `DISC/data/`, and `DISC/metadata/<repo>/` are all
readable from the chosen host.

**Variant axes that apply:**

- OS: Linux, macOS, Windows, BSDs — anywhere CPython 3.10+ runs.
- Recovery tier: always 3.

**Test coverage:**

- Existing: `tests/integration/test_disc_only_restore.py::TestDiscOnlyRestore._extract_iso`
  covers the `xorriso`-based ISO extraction path used by the wider test
  suite.
- Existing: `tests/integration/test_disc_only_restore.py::TestDiscOnlyRestore::test_isos_are_self_describing`
  proves every ISO carries `volume_info.json` and a working `catalog.db`.
- Gap: no automated check that the manual `mount -o loop,ro` and `7z x`
  variants leave the same on-disc filenames intact (they should — these
  are filesystem-level extracts of the same ISO9660/Joliet image
  produced by `iso/xorriso.py`).

**Source refs:**
`HolographicInjector.write_restore_instructions()` and
`write_standalone_restorer()` in `src/lcsas/staging/metadata.py`,
`TestDiscOnlyRestore._extract_iso` in
`tests/integration/test_disc_only_restore.py`.

---

## Workflow B — Run `python_reader.py` from the disc

**Purpose:** Restore data using **only** the Python interpreter and the
disc — no LCSAS install, no rustic, no network.

**Prerequisites:**

- Disc mounted/extracted per Workflow A.
- Python ≥ 3.10
  (enforced by the generated script's version guard — `_HEADER` in
  `src/lcsas/restore/standalone_builder.py`).
- Password file holding the repository's password on its first line
  (`PurePythonRestorer.__init__()` in
  `src/lcsas/restore/restic_fallback.py`).
- Optional: `pip install zstandard` for ~100x faster zstd
  decompression. Since RST-04 a pure-Python zstd decoder
  (`src/lcsas/restore/_zstd_pure.py`) is bundled into the generated
  script, so zstd-compressed repositories restore with stdlib only
  (module-level `_decompress_zstd()` in
  `src/lcsas/restore/restic_fallback.py`).

**Steps:**

1. Build a "cache" directory the restorer can read by linking or
   copying the disc's `metadata/<repo>/` and `data/` into one tree.
   Layout expected by `PurePythonRestorer`:

   ```
   /tmp/cache/<id>/
     config
     keys/
     index/
     snapshots/
     data/<pack files>
   ```

   `<id>` is the backup set's id, the name of its folder under
   `metadata/`. Keep it as the folder's name: the reader takes the id
   from it, and without it does not use the disc catalog.

   The restorer's pack search accepts both the standard
   two-level `data/<prefix>/<hash>` layout and a flat `data/<hash>`
   (`DiscSearch._find_pack_path()` in
   `src/lcsas/restore/_disc_search.py`), so
   the on-disc tree can be linked verbatim. Linking (instead of
   copying) the on-disc `data/` keeps the cache footprint near zero.
2. Run the restorer from the disc using the host's `python3`.  (The
   "pure Python" section of the on-disc `RESTORE_INSTRUCTIONS.txt`,
   written by `write_restore_instructions()`, gives the disc-swap form
   instead, #1174: only the newest data disc's `metadata/<id>/` is
   copied, to `~/lcsas-set/<id>`, and `--mount-point /media/$USER`
   names the folder the discs open in, so the reader asks for each
   disc it needs.)

   ```
   python3 DISC/python_reader.py \
       --repo /tmp/cache/<id> \
       --password-file /path/to/password.txt \
       --restore-folder /path/to/output
   ```

   The script's command line is the module
   `src/lcsas/restore/_python_reader_cli.py` (`build_parser()` for the
   options, `main()` to run them), which `build_standalone()` in
   `src/lcsas/restore/standalone_builder.py` inlines last into the file.
3. To peek before restoring, list snapshots first
   (`--list-snapshots` in `build_parser()`;
   `PurePythonRestorer.list_snapshots()`):

   ```
   python3 DISC/python_reader.py --repo /tmp/cache/<id> \
       --password-file /path/to/password.txt --restore-folder /tmp/out \
       --list-snapshots
   ```

   (`--restore-folder` is a required flag even in list mode, but nothing is
   written to it — the CLI exits after printing the snapshot list.)

   Or print repository info (version, snapshot count, blob count, zstd
   availability)
   (`--info` in `build_parser()`; `PurePythonRestorer.repo_info()`).
4. To pick a specific snapshot rather than the latest, pass
   `--snapshot <hex_id_or_prefix>`
   (`--snapshot` in `build_parser()`;
   `PurePythonRestorer._find_snapshot()`).
5. Each restored file's SHA-256 is checked against the blob ID
   recorded in the tree
   (`Repository.read_blob()`).

**Expected outcome:** Files appear under `--restore-folder`, with permissions,
mtime/atime, xattrs and (where supported) hardlinks reconstructed best
effort (`PurePythonRestorer._restore_tree()` / `_apply_metadata()`).

**Variant axes that apply:**

- OS: any Python-capable host (Linux/macOS/Windows/BSD).
- Recovery tier: 3.
- Compression: uncompressed restic v1, zstd v2. Compression is
  discriminated by the index's `uncompressed_length` field, with a
  magic-bytes fallback for v1/legacy indexes
  (`Repository.read_blob()`); standalone repository files use a
  compression-type prefix byte (`_unpack_repo_file()`, read by
  `Repository.read_doc()`).
- Pack layout: two-level (discs and rustic mirrors alike) or flat
  (legacy) (`DiscSearch._find_pack_path()`).

**Test coverage:**

- Existing: `tests/unit/test_restic_fallback.py::TestPurePythonRestorer` —
  `PurePythonRestorer` smoke tests (verify_key, list_snapshots,
  repo_info, full restore, password-bytes path, target-dir creation,
  snapshot-by-prefix lookup) against a synthetic repository.
- Existing: `tests/unit/test_restic_fallback.py` permission, flat
  layout, symlink, hardlink, unsupported node, and xattr cases
  (`TestPermissionRestore`, `TestFlatLayout`, `TestSymlinkRestore`,
  `TestHardlinkRestore`, `TestUnsupportedNodeType`, `TestXattrRestore`).
- Existing: `tests/integration/test_pure_python_restore.py::TestPurePythonFallbackRestore::test_fallback_restore_family`
  (full family restore via `PurePythonRestorer`).
- Existing: `...::test_fallback_restore_work` (full work restore
  including modified files).
- Existing: `...::test_fallback_matches_rustic_restore`
  byte-for-byte compares fallback output against `rustic restore`.
- Existing: `...::test_fallback_restore_with_flat_layout` proves
  flat (legacy) layout works.
- Existing: `...::test_fallback_verifies_key`,
  `test_fallback_rejects_wrong_password`, and
  `test_fallback_lists_snapshots` cover `verify_key`,
  wrong-password rejection, and snapshot listing against real rustic
  repositories.
- Existing: `tests/unit/test_standalone_subprocess.py` runs the
  *generated* `python_reader.py` as a subprocess (a restore, each AES
  backend, a corrupt blob, the Python-version guard), and
  `tests/unit/test_python_reader_usage_golden.py` pins its usage
  output byte for byte.
- Existing: `tests/unit/test_python_reader_cli.py` and the `reader`
  fixture (`tests/python_reader_cli.py`) run the command line's
  `main()` in the test's own process.

**Source refs:**
`PurePythonRestorer` in `src/lcsas/restore/restic_fallback.py`,
`build_standalone()` in
`src/lcsas/restore/standalone_builder.py`,
`build_parser()` + `main()` in
`src/lcsas/restore/_python_reader_cli.py`,
`HolographicInjector.write_standalone_restorer()` in
`src/lcsas/staging/metadata.py`,
`TestPurePythonFallbackRestore` in
`tests/integration/test_pure_python_restore.py`.

---

## Workflow C — `lcsas restore from-disc` (convenience wrapper)

**Purpose:** When LCSAS *is* installed (e.g., from the META disc's
source bundle) but there is no config file or mirror, the
`lcsas restore from-disc` subcommand hands the restore to
`PurePythonRestorer` (tier 3) and its own disc loop (#948).  No `rustic`
is used: on a multi-disc archive the tree packs are spread over discs
not yet read, so the packs cannot be planned before reading.

**Prerequisites:**

- LCSAS on the host, or the META disc.  From the disc nothing is
  installed: type `PYTHONPATH=<META disc>/lcsas/src python3 -m lcsas`
  where the text below says `lcsas`.
- The **newest** data disc you have, mounted or extracted (path
  `DISC`), containing `catalog.db` and `metadata/<repo_id>/`.  Its
  snapshot list decides what can be restored: an older disc does not
  know the backups made after it.  It may be read-only (a mounted
  disc, or an `xorriso -osirrox` extract whose files are 0444); an
  ordinary user is enough.
- The password file.
- Optional: `--volume-dir` holding the other discs, one per
  sub-directory (mounted or extracted), for a restore with no disc
  prompts.

All step references below are to `restore_from_disc()` in
`src/lcsas/restore/orchestrator.py` (called by the
`cmd_restore_from_disc()` handler in `src/lcsas/cli/commands/restore.py`)
unless noted otherwise.

**Steps:**

0. **A later disc under `--volume-dir` that knows a newer backup
   stops the command (#1006)** (`_newer_disc_under()` in
   `src/lcsas/cli/commands/restore.py`, before `restore_from_disc()` is
   called).  Only when the latest backup is wanted (no `--snapshot`):
   if a disc under `--volume-dir` (the folder itself, or a sub-folder)
   has a later label than `DISC` and its
   `metadata/<repo_id>/snapshots/` holds at least one snapshot file
   that `DISC`'s does not, nothing is restored and the exit code is
   `2`:
   `<NEWER> under --volume-dir is a newer disc than <DISC's label> and
   knows a backup that <DISC's label> does not. The newest disc knows
   the latest backup: pass it as the disc. To restore an older backup
   on purpose, name it with --snapshot.`
   The label alone would be too wide a rule: the discs of one burn
   session carry the same snapshot list, so the lower label of a
   session is accepted, and so is a later disc from which a snapshot
   was only removed (a forget).  Labels are read from each disc's
   `volume_info.json` and ordered as `restore.sh` orders them: the
   year, then the number (`_label_key()`, the twin of `label_key` in
   `recovery/scripts/restore.sh`).  A later disc without the
   repository's metadata is not counted (the repository was retired
   before it), nor is one whose snapshot list cannot be read.  With
   `--snapshot ID`, or when `DISC`'s label, catalog or snapshot list
   cannot be read, the check is skipped and the steps below run as
   before.  Without `--volume-dir` the command cannot see a later
   disc: the help says to give the newest.
1. Check that the disc path is a directory and the password file
   exists (early validation in `restore_from_disc()`).
2. Locate `catalog.db` — default `DISC/catalog.db`, override with
   `--catalog`.
3. Open it read-only where it is (`open_disc_catalog()` in
   `src/lcsas/db/disc_catalog.py`: `mode=ro&immutable=1`, no WAL, no
   copy, nothing written beside it).  A catalog written by a newer
   LCSAS (a newer schema) is refused in words.
4. Read the disc catalog to pick the repository (single repository
   = auto-selected; several repositories = `--repo NAME`).
5. Locate `metadata/<repo_id>/` on the disc (the folder is named by the
   repository's id; a folder named by the repository's name is tried
   too).  A disc with no snapshot of that repository is refused in
   words: use a newer disc.
6. Run `PurePythonRestorer` with `metadata/<repo_id>/` as the
   repository, `DISC` and `--volume-dir` as its pack search paths
   (each disc found one level below `--volume-dir`), the disc's
   catalog to name the disc a missing pack is on, and `--cache-dir`
   as its pack cache (each disc's packs are copied there the first
   time the disc is read).  Without `--volume-dir` and at a terminal,
   the reader asks for each further disc, as `python_reader.py` does;
   with `--volume-dir`, or with no terminal, it does not ask.
   `--snapshot latest` (the default) restores the newest snapshot by
   time; a full ID or a unique prefix names one.  The reader
   authenticates every blob, so `from-disc` has no `--skip-verify`
   (#1210).

**Expected outcome:** Files restored to `restore_folder`, log line
identifying the snapshot ID and hostname
(the success log in `_restore_with_python_reader()`).
A partial restore — some items not restored under
tolerant traversal (a disc that was not at hand, a damaged pack) —
exits `4` (as tier 1; `2` before rc10, #875) and leaves a
`RESTORE_FAILURES.txt`
manifest under the target (special files this system cannot create
and links the target cannot hold are listed there too, with exit
`0`).  `q` (or the end of input) at the Python reader's
disc box stops the whole restore with exit code `75`, as the bundled
`python_reader.py` does.  A full disk stops it with exit code `74`.
A wrong password (a key file rejects it) stops it with exit code `77`,
as in the bundled reader; key files that cannot be read at all, an
unknown snapshot or a damaged disc catalog give `1`, with a message
that does not blame the password.

**Variant axes that apply:**

- OS: Linux/macOS/Windows wherever LCSAS imports.
- Recovery tier: 3 (the Python reader), whatever is installed.
- Mode: interactive (the reader's disc prompt) or batch
  (`--volume-dir`).
- Multi-disc: the reader finds each pack on whichever disc holds it;
  the tree packs need not be on the disc given.

**Test coverage:**

- Existing, real discs: `tests/integration/test_owner_restore_commands.py`
  — `test_from_disc_single_disc` and `test_from_disc_two_discs`
  restore byte-identically, as an ordinary user, from discs extracted
  from real staged ISOs with `xorriso -osirrox` (read-only files);
  in the two-disc test the second disc is reachable only through
  `--volume-dir` (#948).
  `test_from_disc_lower_label_of_one_session_is_accepted`: the lower
  label of two discs of one burn session is accepted (#1006).
- Existing, real discs from two burn sessions:
  `tests/integration/test_from_disc_newest.py` — the older disc first
  with the newer under `--volume-dir` exits 2 and writes nothing; the
  newest disc first restores the newest backup; the older disc with
  `--snapshot ID` restores that backup (#1006).  The rule with faked
  disc trees (label order; the same, a longer and a shorter snapshot
  list; a retired repository; a META disc; unreadable labels, catalog
  and snapshot folders) —
  `tests/unit/test_restore_from_disc.py::TestFromDiscNewerDisc`.
- Existing: argparse registration and option defaults —
  `tests/unit/test_restore_from_disc.py::TestFromDiscParser`.
- Existing: validation failures (missing disc path, missing catalog,
  no repositories, missing repository metadata, no snapshot on the
  disc) — `tests/unit/test_restore_from_disc.py::TestFromDiscValidation`.
- Existing: the read-only catalog (nothing written beside it; a newer
  schema or a damaged file refused in words) —
  `tests/unit/test_restore_from_disc.py::TestFromDiscReadOnlyCatalog`.
- Existing: what the reader is handed (search paths, catalog, pack
  cache, snapshot, prompts) —
  `tests/unit/test_restore_from_disc.py::TestFromDiscHandsTheReader`.
- Existing: exit codes (75, 77, 4, 1), with the reader faked —
  `tests/unit/test_restore_from_disc.py::TestFromDiscPythonReader`.

**Source refs:**
the `restore from-disc` subparser in `build_parser()`
(`src/lcsas/cli/parser.py`),
`cmd_restore_from_disc()` in `src/lcsas/cli/commands/restore.py`,
`restore_from_disc()` and `_restore_with_python_reader()` in
`src/lcsas/restore/orchestrator.py`,
`open_disc_catalog()` in `src/lcsas/db/disc_catalog.py`,
`dispatch()` in `src/lcsas/cli/main.py`.

---

## Workflow D — Use the disc catalog

**Purpose:** Inspect the disc catalog to discover what packs
exist, where they live (which volume), and which repositories they
belong to — all without any central server.

**Prerequisites:**

- Disc mounted/extracted per Workflow A.
- Any SQLite client (`sqlite3` CLI, DB Browser, or Python `sqlite3`
  stdlib).

**Steps:**

1. Confirm the catalog file is present
   (written by `HolographicInjector.inject_catalog()`,
   `src/lcsas/staging/metadata.py`):

   ```
   ls DISC/catalog.db
   ```

2. Open it read-only:

   ```
   sqlite3 DISC/catalog.db
   ```

3. List repositories the archive knows about
   (the same query `restore_from_disc()` runs against the
   disc catalog, opened read-only by `open_disc_catalog()`):

   ```
   SELECT repo_id, name, mirror_path FROM repositories;
   ```

4. List volumes (every volume burned in the archive up to this disc's
   burn — the catalog is cumulative, not just this disc) and check coverage:

   ```
   SELECT label, uuid, status FROM volumes ORDER BY label;
   ```

   The disc catalog on a disc of the **newest** volume (the latest year
   in the label, then the highest number) lists *every* prior volume —
   proven by
   `tests/integration/test_disc_only_restore.py::TestDiscOnlyRestore::test_latest_catalog_knows_all_volumes`.
   Go by the label, not the burn date: a disc burned later to replace a
   damaged one carries its old volume's catalog.
5. Find which volume holds a particular pack (used by
   `RestorePlanner.generate_pick_list`):

   ```
   SELECT v.label
     FROM volume_packs vp
     JOIN volumes v  ON v.volume_id = vp.volume_id
     JOIN packs   p  ON p.pack_id   = vp.pack_id
    WHERE p.sha256 = '<pack ID>';
   ```

   Demonstrated end-to-end in
   `tests/integration/test_disc_only_restore.py::TestDiscOnlyRestore::test_on_disc_catalog_enables_pick_list`.
6. Read `VOLUME_INFO.txt` (plain text) or `volume_info.json` for the
   disc's own identity:

   ```
   cat DISC/VOLUME_INFO.txt
   cat DISC/volume_info.json
   ```

   The JSON contains `uuid`, `label`, `media_type`, `pack_count`,
   `total_bytes`, `repositories`, `sha256_manifest`; the text file
   gives the label, the volume's place in its burn session, when it was
   prepared, the LCSAS version, the media type, the repositories and the
   pack count and size (both from `HolographicInjector.write_volume_info()`).

**Expected outcome:** A complete inventory of the archive as of this
disc's burn, reconstructed from the single mounted disc, including which
other volumes' discs you must fetch to complete a snapshot.

**Variant axes that apply:**

- OS: any SQLite-capable host.
- Recovery tier: 3 (also useful at tiers 1 and 2 for planning).

**Test coverage:**

- Existing: `tests/integration/test_disc_only_restore.py::TestDiscOnlyRestore::test_isos_are_self_describing`
  (catalog tables present on every ISO).
- Existing: `...::test_latest_catalog_knows_all_volumes`
  (the newest volume's disc lists all volumes).
- Existing: `...::test_on_disc_catalog_enables_pick_list`
  (pick list generated from the disc catalog).
- `tests/recovery_hardening/test_tier1_volume_label.py`: tier-1 parses
  `volume_info.json` as `write_volume_info()` writes it and names the
  mounted disc (#456).  (The Python-side parser, `verify_disc` in
  `restore_single_drive.py`, was retired with the legacy bash driver in
  #689.)

**Source refs:**
`HolographicInjector.inject_catalog()` and `write_volume_info()` in
`src/lcsas/staging/metadata.py`,
the `TestDiscOnlyRestore` catalog tests in
`tests/integration/test_disc_only_restore.py`,
`CLAUDE.md` (*Disc catalog*).

---

## Workflow E — AES-256-CTR + Poly1305 + zstd decrypt path

**Purpose:** Understand and (if needed) audit the crypto path the
Python reader takes. Every restic blob on the disc passes through
the same primitives.

All symbol references below are to
`src/lcsas/restore/restic_fallback.py` unless noted otherwise.

**Prerequisites:**

- Read access to a pack file and the repository metadata.
- Python 3.10+ stdlib (provides `hashlib.scrypt`).
- The repository password.

**Steps:**

1. **Master-key derivation (per repository, once).** Open a JSON file from
   `metadata/<repo>/keys/` and run scrypt with the params it embeds
   (`N`, `r`, `p`; rustic writes `N=131072, r=8, p=1`)
   (`_load_master_key()`).
2. **Divide the 64-byte derived key** into a 32-byte AES-256 key, a
   16-byte AES-128 key for Poly1305 nonce encryption, and a 16-byte
   Poly1305 `r` key
   (`_load_master_key()`).
3. **Decrypt the key file's `data`** — format `IV(16) || ct || MAC(16)`
   — using authenticated decryption
   (`_decrypt_authenticated()`). The MAC is
   computed as `s = AES-128-ECB(mac_k, IV); tag = Poly1305(mac_r, s,
   ct)` (`_poly1305_mac()`, applied inside
   `_decrypt_authenticated()`). Comparison is constant-time
   (`_constant_time_eq()`).
4. **Pack blob read.** Look up the blob in the merged
   `metadata/<repo>/index/` files (`pack_id`, `offset`, `length`,
   `type`, `uncompressed_length`)
   (`Repository.index()`). Superseded
   index files are skipped (`Repository.index()`).
5. **Locate the pack** under `data/<prefix>/<id>` or `data/<id>`
   (`DiscSearch._find_pack_path()` in `_disc_search.py`), seek to
   `offset`, read `length` bytes.
6. **AES-256-CTR decrypt** the blob using the master key
   (`Repository.read_blob()` → `_decrypt_authenticated()`). The pure-Python
   AES implementation is in `src/lcsas/restore/_aes_pure.py` and is
   exercised against NIST FIPS-197 / SP 800-38A vectors in
   `tests/unit/test_aes_pure.py` (`TestAESEncryptBlock`, `TestAESCTR`).
7. **zstd-decompress** when the index entry carries
   `uncompressed_length` (repository v2), with a magic-bytes
   (`\x28\xB5\x2F\xFD`) fallback for legacy/v1 indexes
   (`Repository.read_blob()`). For standalone
   files (`index/`, `snapshots/`) a leading compression-type byte is
   stripped first (`_unpack_repo_file()`). Decompression uses the
   `zstandard` package when installed, else the bundled pure-Python
   decoder (`_decompress_zstd()`; `src/lcsas/restore/_zstd_pure.py`).
8. **Check** that the decrypted blob's SHA-256 equals the blob ID
   (`Repository.read_blob()`).

**Expected outcome:** Plaintext file content or tree JSON, with
integrity proven by MAC + SHA-256.

**Variant axes that apply:**

- Repository format: v1 (no compression-type prefix) and v2 (zstd-capable)
  (`_unpack_repo_file()`).
- Compression: `zstandard` package when installed, else the bundled
  pure-Python decoder (`_decompress_zstd()` /
  `src/lcsas/restore/_zstd_pure.py`).
- Crypto primitives: all pure-Python, no `cryptography` / OpenSSL
  required.

**Test coverage:**

- Existing: `tests/unit/test_aes_pure.py::TestAESKeySchedule`,
  `TestAESEncryptBlock`, `TestAESCTR` — key schedule,
  AES-128/256 ECB NIST vectors, CTR round-trip, NIST CTR vector,
  empty, partial block, multi-block.
- Existing: `tests/unit/test_restic_fallback.py::TestPoly1305` —
  Poly1305 RFC 8439 vector, empty message, `_clamp_r` bit clearing.
- Existing: `tests/unit/test_restic_fallback.py::TestAuthenticatedEncryption` —
  authenticated encryption round-trip, wrong-key rejection,
  tampered-data rejection, too-short-data rejection, large-data
  round-trip.
- Existing: `tests/unit/test_restic_fallback.py::TestConstantTimeEq` —
  constant-time equality.
- Existing: `tests/unit/test_restic_fallback.py::TestParseTimestamp` —
  timestamp parsing (nanosecond, microsecond, no-fractional).
- Existing: `tests/unit/test_restic_fallback.py::TestKeyDerivation` —
  scrypt key derivation, wrong-password rejection (synthetic key).
- Existing: `tests/integration/test_pure_python_restore.py::TestPurePythonFallbackRestore`
  exercises the full crypto chain against real rustic-produced data
  (scrypt → master key → AES-CTR → Poly1305 → optional zstd → SHA-256).

**Source refs:**
module docstring crypto-stack table, `_poly1305_mac()`,
`_decrypt_authenticated()`, `_load_master_key()`, `try_keys()`
(KDF + AE), `Repository.read_doc()` / `Repository.index()` /
`_load_snapshots()` (file/index/snapshot decryption),
`Repository.read_blob()` (blob read + check) —
all in `src/lcsas/restore/restic_fallback.py`;
`src/lcsas/restore/_aes_pure.py`;
`tests/unit/test_aes_pure.py`.

---

## Workflow F — Restore a single file vs a full snapshot

**Purpose:** Match the restore scope to the urgency. Tier 3 supports
both, but the pure-Python tree traversal is recursive — there is no
built-in "extract one path" flag.

**Prerequisites:** Workflow B prerequisites.

### F.1 — Full snapshot restore (the default)

**Steps:**

1. Build the cache directory (Workflow B step 1).
2. Run the restorer with `--restore-folder /path/to/output` and either no
   `--snapshot` (latest) or a hex prefix
   (`PurePythonRestorer.restore()` in
   `src/lcsas/restore/restic_fallback.py`).
3. The restorer recursively walks the snapshot's root tree
   (`restore()` → `_restore_tree()`), reconstructing
   directories, files, symlinks (restored as stored; nothing is
   ever written through a link, `_make_way()`), special files and
   hardlinks.
   Metadata (mode, mtime, atime, xattrs) is restored
   best effort (`_apply_metadata()`).

**Expected outcome:** A complete tree under `--restore-folder` matching the
snapshot, byte-for-byte identical to a `rustic restore` of the same
snapshot — proven by
`tests/integration/test_pure_python_restore.py::TestPurePythonFallbackRestore::test_fallback_matches_rustic_restore`.

### F.2 — Single-file restore

There is **no** `--include` flag on the Python reader
(`build_parser()` in `src/lcsas/restore/_python_reader_cli.py`). Two
practical options:

1. **Restore the whole snapshot to scratch space**, then copy the one
   file out. Acceptable when the snapshot is small relative to free
   space. Use `--list-snapshots`
   (`--list-snapshots` in `build_parser()`) first to pick
   the right one.
2. **Drive the reader from a Python REPL or short script**:
   import it from the on-disc `python_reader.py`
   (or from `lcsas/src/lcsas/restore/restic_fallback.py` on the META
   disc). Open the
   backup set's folder `path` (a `Path`) with
   `repo = Repository(path, try_keys(path / "keys", password))`, where
   `password` is the password as bytes (`read_password_file()` reads
   it from a file). Take the snapshot's root tree ID from
   `PurePythonRestorer.list_snapshots()` (its `tree`), walk
   `tree → subtree → ... → node`, reading each tree with
   `repo.read_blob(tree_id)`, and read only the desired file's
   content blobs the same way (`Repository.read_blob()`). Each file's
   content is the concatenation of its `content` blob IDs
   (`PurePythonRestorer._restore_file()`).

**Expected outcome:** Targeted file extracted with the same integrity
guarantees as a full restore (SHA-256 checked per blob).

**Variant axes that apply:**

- OS: any Python-capable host.
- Recovery tier: 3.
- Scope: full snapshot (supported directly) or single-file (manual
  via Python API).

**Test coverage:**

- Existing: full-restore correctness —
  `tests/integration/test_pure_python_restore.py::TestPurePythonFallbackRestore::test_fallback_restore_family`,
  `test_fallback_restore_work`, `test_fallback_matches_rustic_restore`,
  `test_fallback_restore_with_flat_layout`,
  `test_fallback_incremental_files_present`.
- Existing: snapshot listing —
  `...::test_fallback_lists_snapshots`.
- Existing: snapshot lookup by ID prefix —
  `PurePythonRestorer._find_snapshot()` (covered indirectly
  by the restore tests).
- Gap: no test or CLI flag for a single-file extraction. This is
  intentional — Tier 3 is "get everything back, slowly".

**Source refs:**
`PurePythonRestorer.restore()`, `_restore_tree()`, `_restore_file()`,
`_apply_metadata()` in `src/lcsas/restore/restic_fallback.py`,
`build_parser()` + `main()` in `src/lcsas/restore/_python_reader_cli.py`,
`TestPurePythonFallbackRestore` in
`tests/integration/test_pure_python_restore.py`.

---

## Hard limits of Tier 3

This path deliberately trades capability for portability. It **cannot**:

- **Stitch packs across discs unattended.** `PurePythonRestorer` reads
  packs from its configured search paths — by default the single
  assembled cache directory (`PurePythonRestorer.__init__()`).
  Multi-disc coverage needs the heir in the loop: merge every
  disc's `data/` into the cache beforehand, pass one `--mount-point`
  per disc, or answer the interactive disc-swap prompt when a pack is
  not found (`DiscSearch._find_pack_path()`, added in #234). There is no
  automated pick-list orchestration like the rustic paths have; the
  `lcsas restore from-disc` wrapper uses the same disc loop, with the
  given disc and `--volume-dir` as its search paths (#948).
- **Locate missing packs by itself (non-interactive).** In
  non-interactive mode a required pack absent from every search path
  raises `FileNotFoundError` (`DiscSearch._find_pack_path()`); under tolerant
  traversal the affected file is recorded as failed. Interactively,
  the disc-swap prompt resolves the missing pack's ID to volume
  label(s) via a disc catalog when one is reachable
  (`_lookup_volume_labels()` / `_discover_catalog()`). Consult
  `catalog.db` (Workflow D) to discover where a missing pack lives
  and mount that disc.
- **Deduplicate or prune.** It is a *reader*, not a repository manager — no
  `forget`, `prune`, or `repair-index` equivalents exist in
  `restic_fallback.py`.
- **Re-encrypt or rotate keys.** No write path through the master key
  exists.
- **Check ECC.** Read errors on a degraded disc must be repaired with
  `dvdisaster` *before* Tier 3 starts, because the restorer reads
  pack bytes verbatim and checks SHA-256 afterwards — a flipped bit
  surfaces as an `IntegrityError` from
  `Repository.read_blob()` (recorded as a per-file failure
  under the default tolerant mode).
- **Run fast.** With an OpenSSL on the computer, expect about 8 MB/s
  for data that does not compress and 1 MB/s for text; without one,
  about 2 hours per GB (`recovery/docs/TIERS.txt`, "TIER 3: SPEED").
- **Handle a repository where the password is wrong.** Wrong password
  raises `IntegrityError` from the MAC check
  (`_decrypt_authenticated()` / `try_keys()`); use
  `--info`/`verify_key()` to test
  (`PurePythonRestorer.verify_key()`).
- **Repair a damaged blob.** A MAC/SHA-256/zstd failure on a blob
  cannot be repaired at this tier. Under the default *tolerant*
  traversal (#374) the affected file is skipped and listed in
  `RESTORE_FAILURES.txt` under the target (the CLI exits `4`; the
  rest of the data restores); `strict=True` on the Python API
  brings back the legacy abort-on-first-error contract
  (`PurePythonRestorer` `strict` parameter,
  `_write_failure_manifest()`).

If you need cross-disc reconstruction or pack repair, escalate to
Tier 1 or Tier 2 (`docs/workflows/restore-host-linux.md`,
`docs/workflows/meta-disc.md`) — both still use the same
disc catalog this tier relies on.

---

## Test coverage matrix

| Concern | Test | Status |
| --- | --- | --- |
| AES-128/256 key schedule (FIPS 197) | `tests/unit/test_aes_pure.py::TestAESKeySchedule` | Covered |
| AES-128 ECB NIST vector | `tests/unit/test_aes_pure.py::TestAESEncryptBlock` | Covered |
| AES-256 ECB NIST vector | `tests/unit/test_aes_pure.py::TestAESEncryptBlock` | Covered |
| AES-CTR round-trip + NIST | `tests/unit/test_aes_pure.py::TestAESCTR` | Covered |
| Poly1305 RFC 8439 vector | `tests/unit/test_restic_fallback.py::TestPoly1305` | Covered |
| `_clamp_r` bit clearing | `tests/unit/test_restic_fallback.py::TestPoly1305` | Covered |
| Authenticated encryption round-trip | `tests/unit/test_restic_fallback.py::TestAuthenticatedEncryption` | Covered |
| Constant-time equality | `tests/unit/test_restic_fallback.py::TestConstantTimeEq` | Covered |
| Timestamp parsing | `tests/unit/test_restic_fallback.py::TestParseTimestamp` | Covered |
| scrypt master-key derivation (synthetic) | `tests/unit/test_restic_fallback.py::TestKeyDerivation` | Covered |
| `PurePythonRestorer` core methods (synthetic) | `tests/unit/test_restic_fallback.py::TestPurePythonRestorer` | Covered |
| Permission / flat-layout / symlink / hardlink / xattr restore | `tests/unit/test_restic_fallback.py` (later classes) | Covered |
| scrypt → master key (real rustic) | `tests/integration/test_pure_python_restore.py::TestPurePythonFallbackRestore::test_fallback_verifies_key` | Covered |
| Wrong-password rejection (real rustic) | `...::test_fallback_rejects_wrong_password` | Covered |
| Snapshot listing | `...::test_fallback_lists_snapshots` | Covered |
| Repository info (version, blob count) | `...::test_fallback_repo_info` | Covered |
| Full restore (family — initial + incremental) | `...::test_fallback_restore_family` | Covered |
| Full restore (work — modified files) | `...::test_fallback_restore_work` | Covered |
| Pure-Python ≡ rustic byte-for-byte | `...::test_fallback_matches_rustic_restore` | Covered |
| Flat (legacy) pack layout | `...::test_fallback_restore_with_flat_layout` | Covered |
| Incremental file presence | `...::test_fallback_incremental_files_present` | Covered |
| `RestoreExecutor.prepare_cache` + fallback | `...::test_restore_executor_with_fallback_pipeline` | Covered |
| Every ISO is self-describing (catalog + volume_info) | `tests/integration/test_disc_only_restore.py::TestDiscOnlyRestore::test_isos_are_self_describing` | Covered |
| Repository metadata on every ISO | `...::test_every_iso_has_holographic_metadata` | Covered |
| Newest volume's catalog knows all volumes | `...::test_latest_catalog_knows_all_volumes` | Covered |
| Pick list from the disc catalog | `...::test_on_disc_catalog_enables_pick_list` | Covered |
| Packs span multiple discs | `...::test_packs_span_multiple_discs` | Covered |
| `cmd_restore_from_disc` argparser registration | `tests/unit/test_restore_from_disc.py::TestFromDiscParser` | Covered |
| `cmd_restore_from_disc` validation paths | `tests/unit/test_restore_from_disc.py::TestFromDiscValidation` | Covered |
| `cmd_restore_from_disc` hands the reader its search paths | `tests/unit/test_restore_from_disc.py::TestFromDiscHandsTheReader` | Covered |
| `cmd_restore_from_disc` E2E, read-only discs, one and two discs | `tests/integration/test_owner_restore_commands.py` | Covered |
| Generated `python_reader.py` run as a program | `tests/integration/test_tier3_heir_journey.py`, `tests/integration/test_restore_instructions_run.py` | Covered |
| `volume_info.json` shape | `tests/unit/test_staging.py`, `tests/unit/test_left_off_note_1317.py` | Covered |
| Single-file extraction API | — | **Gap** (by design — not exposed) |

---

## Consolidated source refs

Required reading (repo-relative):

- `CLAUDE.md`
- `src/lcsas/cli/parser.py` — the `restore from-disc` subparser in
  `build_parser()`; `src/lcsas/cli/commands/restore.py` — handler
  `cmd_restore_from_disc()`; `src/lcsas/restore/orchestrator.py` —
  `restore_from_disc()`, the restore itself; `src/lcsas/cli/main.py` —
  dispatch `dispatch()`.
- `src/lcsas/restore/restic_fallback.py` — pure-Python AES/zstd reader
  (full file).
- `src/lcsas/restore/_aes_pure.py` — AES primitives.
- `src/lcsas/restore/_zstd_pure.py` — pure-Python zstd decoder
  (RST-04 fallback).
- `src/lcsas/restore/standalone_builder.py` — `build_standalone()`
  builds `python_reader.py` from the modules it inlines.
- `src/lcsas/restore/_python_reader_cli.py` — the Python reader's
  command line (`build_parser()`, `main()`), inlined last.
- `src/lcsas/staging/metadata.py` — `HolographicInjector`
  (class), `write_standalone_restorer()`,
  `write_restore_instructions()`, `inject_catalog()`,
  `write_volume_info()`.
- `src/lcsas/restore/executor.py` — `prepare_cache()`,
  `ingest_volume()`, `verify_cache_completeness()`.
- `tests/unit/test_aes_pure.py` — AES-CTR NIST vectors.
- `tests/integration/test_disc_only_restore.py` — end-to-end
  rustic-path multi-disc proof.
- `tests/integration/test_pure_python_restore.py` — end-to-end
  fallback-path proof.
