# Backup & Catalog Scan

Backup and scan are the **mirror-side entry points** of the LCSAS pipeline.
Source data first lands in a managed **Rustic repository** on local/NAS disk
(the mirror) by way of `rustic backup`. LCSAS itself does not invoke
`rustic backup` for production data; it expects the owner (or an external
cron job / pre-existing backup script) to drive Rustic directly so that pack
files appear under `<mirror_path>/data/`. What such a job must do is in
[your-own-backup-job.md](../guides/your-own-backup-job.md). Once packs exist on disk,
`lcsas scan` walks the mirror, diffs the result against the SQLite catalog,
registers new packs, persists snapshot metadata, and optionally reconciles
packs that `rustic prune` has removed from the mirror.

Everything downstream — bin-packing into volumes, assembling ISO images in the
staging area, ECC augmentation, and ultimately burning onto discs — operates on
the rows scanned into the `packs` table. If `scan` does not register a pack,
that pack is invisible to the burn pipeline.

## Table of contents

1. [Running a rustic backup against a managed repository](#1-running-a-rustic-backup-against-a-managed-repository)
2. [`lcsas scan` — full scan across all configured repositories](#2-lcsas-scan--full-scan-across-all-configured-repositories)
3. [`lcsas scan --repo <name>` — single-repository filter](#3-lcsas-scan---repo-name--single-repository-filter)
4. [`lcsas scan --no-snapshots` — skip rustic snapshot listing](#4-lcsas-scan---no-snapshots--skip-rustic-snapshot-listing)
5. [`lcsas scan --no-prune-sync` / `--yes-prune` — prune reconciliation controls](#5-lcsas-scan---no-prune-sync----yes-prune--prune-reconciliation-controls)
6. [Pack registration & delta computation (internals)](#6-pack-registration--delta-computation-internals)
7. [Gaps & known issues](#7-gaps--known-issues)

---

## 1. Running a rustic backup against a managed repository

**Purpose:** Produce new pack files in the mirror so LCSAS has
something to scan and eventually burn. LCSAS does not wrap `rustic backup` from
the CLI; it expects the owner to run Rustic directly.

**Prerequisites:**
- A registered repository in the catalog (`lcsas repo add <name> <mirror_path>`)
  (`cmd_repo_add` in `src/lcsas/cli/commands/repo.py`).
- An initialized Rustic repository at `mirror_path` with a `data/`,
  `index/`, `keys/`, `snapshots/`, and `config` layout.
- A `password_file` setting naming the file that holds the repository's
  password
  (referenced by `scan` for snapshot listing — see the snapshot block in
  `cmd_scan`, `src/lcsas/cli/commands/scan.py`).
- `rustic >= 0.9.0` on PATH (enforced at scan time by
  `check_binary_version("rustic", min_version=(0, 9, 0))` in `cmd_scan`,
  `src/lcsas/cli/commands/scan.py`).

**Steps:**
1. `rustic -r <mirror_path> --password-file <pwfile> init` — one-time, only
   if the repository does not exist.
2. `rustic -r <mirror_path> --password-file <pwfile> backup <src...>` —
   produce a new snapshot and the pack files that back it.
3. (Optional) `rustic -r <mirror_path> --password-file <pwfile> prune` — drops
   unreferenced packs from the local mirror; `scan` will reconcile them
   (see workflow §5).

**Expected outcome:**
- New pack files appear under `<mirror_path>/data/`. LCSAS supports both
  layouts:
  - Flat: `data/<64-hex-sha256>` (`scan_mirror_packs`, `src/lcsas/packs/scanner.py`).
  - Two-level: `data/ab/abcdef...` (`scan_mirror_packs`, `src/lcsas/packs/scanner.py`).
- A new entry under `<mirror_path>/snapshots/` describing the snapshot, which
  `scan` will harvest via `rustic snapshots --json`
  (`SubprocessRusticRunner.snapshots`, `src/lcsas/rustic/wrapper.py`).
- File names are 64-character lowercase hex (the pack ID: the SHA-256 of the
  pack's contents); other names are skipped by the scanner regex `_PACK_NAME_RE = ^[0-9a-f]{64}$`
  (`src/lcsas/packs/scanner.py`).
- Zero-byte files are skipped with a warning — treated as an incomplete
  write rather than a real pack (`_register_pack`, `src/lcsas/packs/scanner.py`).

**Variant axes that apply:** Multi-repository (several repositories, each with its
own password file). All other axes: N/A — backup is upstream of media selection,
ECC, and burn.

**Test coverage:**
- `tests/unit/test_rustic_wrapper.py` exercises the Protocol wrapper with a
  fake subprocess runner.
- `tests/unit/test_rustic_parser.py` covers the parsing of the snapshot list.
- `tests/integration/test_rustic_runner_real.py` lists and restores real
  `rustic backup` snapshots (it needs `rustic` on PATH).

**Source refs:**
- `src/lcsas/rustic/wrapper.py`: `RusticRunner` (Protocol) ·
  `SubprocessRusticRunner` (impl) · `snapshots` · `restore`.
- `src/lcsas/rustic/types.py`: `SnapshotInfo`.
- `src/lcsas/packs/scanner.py`: `_PACK_NAME_RE` (pack-name regex).

### The mirrors lock

`lcsas scan`, `stage` (not `--clean`) and `consolidate --execute` hold a
shared `flock` on `<catalog>.mirrors.lock` while they run
(`reading_mirrors`, `src/lcsas/packs/mirrors_lock.py`). A backup job holds it
exclusively while rustic writes: `docker/lcsas-backup` does, and any other job
can with `flock <catalog>.mirrors.lock rustic ...`. A scan then never
registers a pack that is half written, and no prune deletes an index file a
stage still needs. The lock is advisory: with a job that takes none, the checks
in [stage-and-burn.md](stage-and-burn.md) remain.

It is taken before the catalog lock, and the job takes this one only, so the
two cannot wait for each other. `--lock-timeout` and `LCSAS_LOCK_TIMEOUT`
bound the wait for each; exit code 75 when one runs out.

### One snapshot per backup

Each backup run must make **one snapshot per repository**, holding every
folder of that repository: one `rustic backup` command with all the paths
(`rustic backup ... /srv/family1 /srv/family2`). With the Docker image,
`docker/lcsas-backup` does this from the `sources` in the config (#1302). The heir's default restore takes one snapshot, the newest
of the repository ("latest"; tiers 1, 2 and 3 alike), so a run that makes
two snapshots — two `rustic backup` commands, or a rustic profile with two
`[[backup.snapshots]]` entries — gives the heir only the folder backed up
last, and the restore still says it is complete.

`lcsas stage` checks this with the snapshot walk it already makes
(`latest_source_gap`, `src/lcsas/packs/snapshot_coverage.py`, using the
Python reader's `other_sources`): it groups the snapshots its discs carry
by their folders (sorted paths), and when another group has a snapshot
made within a day before the newest, it prints a `WARNING` naming that
group's paths. A group whose folders are all in the newest snapshot (an
older backup, before a folder was added) is not named. The hostname splits
a group only when two computers backed up the same folders within that
day, and a hostname that is a Docker container ID (12 hex digits) counts
as none. It warns and stages anyway: the discs carry those snapshots too,
and a restore that names one with `--snapshot` brings it back. Both disc
readers say the same after a restore of "latest", by the same rule and in
the same words, and that `--list-snapshots` lists them (#1191): the Python
reader (tier 3, `_say_other_sources`) and the C reader (tier 1,
`lcsas_snapshot_say_other_sources` in `recovery/src/lcsas-restore/repo.c`).

`docker/rustic-c` gives its container this host's name (`--hostname`,
override with `LCSAS_HOSTNAME`), so every snapshot it writes records the
same computer; without it each run recorded a new container ID.

To back up two computers, use one repository per computer, or accept that
the heir must restore each computer's snapshot by its ID.

---

## 2. `lcsas scan` — full scan across all configured repositories

**Purpose:** Walk every configured mirror, register any new pack files in the
SQLite catalog, mark mirror-absent packs as pruned, and persist the current
snapshot list per repository. This is the canonical "what is on disk that I haven't
catalogued yet?" command.

**Prerequisites:**
- A TOML config file with `[paths]` and one or more `[repos.<name>]` blocks.
  `--config` is **required** for scan (`cmd_scan` returns early if it is
  `None`).
- A catalog. Path resolution order: `--catalog` flag > `config.db_path`
  (the `locked_connection(...)` call in `cmd_scan`). Schema is ensured on
  demand by `ensure_schema(conn)`.
- Each repository in the config must already exist in the catalog (run
  `lcsas repo add <name> <mirror_path>` first); unregistered repositories are
  warned and skipped (`cmd_scan`, "not registered in the catalog" branch).
  The scan then ends with a line for each such table, naming the `repo add`
  to run, prints no `Next: stage` line and exits 1 (#1184); `scan --repo`
  naming one refuses before anything is scanned (exit 1). `lcsas config
  check` reports such a table as an error, `lcsas stage` warns of it and
  stages the other sets, and `lcsas status` names it; no disc lists it.
- For snapshot persistence: `password_file` must be set per repository and
  `rustic >= 0.9.0` must be on PATH (both checked inside the snapshot
  block of `cmd_scan`).

**Steps:**
1. `lcsas --config <conf.toml> [--catalog <path>] scan` — argparse entry
   (`scan_p` in `build_parser()`), dispatched to `cmd_scan`
   (`src/lcsas/cli/commands/scan.py` and `src/lcsas/cli/parser.py`).
2. For each repository in `config.repositories` (`cmd_scan`):
   a. Walk `mirror_path/data/` via `scan_mirror_packs`, which returns a
      `MirrorScanResult` with `.packs` and `.errors`
      (`scan_mirror_packs` in `src/lcsas/packs/scanner.py`).
   b. Diff against the catalog with `DeltaAnalyzer.register_new_packs`
      (`src/lcsas/packs/delta.py`).
   c. Un-prune: a pack an earlier scan marked pruned that this scan found
      in the mirror goes back to the active pool
      (`DeltaAnalyzer.unprune_found`, `bulk_unmark_pruned`, #667). Like
      registration this always runs, even on an incomplete scan or with
      `--no-prune-sync`.
   d. Reconcile pruned packs via `detect_pruned` + `bulk_mark_pruned`,
      but **only when the scan was complete** (`scan_result.errors` empty)
      and only if the mass-prune guard passes (see §5)
      (`cmd_scan`; `DeltaAnalyzer.detect_pruned`, `src/lcsas/packs/delta.py`;
      `bulk_mark_pruned`, `src/lcsas/db/packs.py`).  A pack gone from
      `data/` is pruned only when the mirror's index no longer lists it,
      or lists it "to delete" (rustic's two-step prune).  One the index
      still lists is **mirror damage** (#947): it is not marked pruned,
      scan prints `Mirror of '<set>' is damaged` with each lost pack's
      path and the discs that hold it, and exits 1
      (`DeltaAnalyzer.split_gone`, `src/lcsas/packs/mirror_damage.py`).
      Without a `password_file`, or when the index cannot be read, the
      check is skipped (scan says so) and the pack is recorded as pruned,
      as before.  Repair: see
      [occasional-tasks.md](../guides/occasional-tasks.md#when-a-command-stops),
      "Mirror of ... is damaged".
   e. Compute unarchived totals via `get_unarchived` /
      `get_total_unarchived_bytes` (`DeltaAnalyzer`,
      `src/lcsas/packs/delta.py`), after steps c and d, so the count is
      the one `lcsas stage` will see.
3. Persist snapshots: `rustic snapshots --json` per repository, then
   `bulk_upsert_snapshots` (snapshot block of `cmd_scan`;
   `SubprocessRusticRunner.snapshots` in `src/lcsas/rustic/wrapper.py`).
4. Refresh SQLite's planner statistics (`refresh_statistics`,
   `src/lcsas/db/connection.py`), as `stage` and `catalog rebuild` do at
   their end (#1225). They only make queries faster, and no disc catalog
   carries them.
5. Print archive summary via `get_archive_status_summary`
   (`src/lcsas/db/queries.py`).

**Expected outcome:**
- New packs appear in the `packs` table with `is_pruned = 0`, sized from
  `stat().st_size` at scan time (`bulk_register`, `src/lcsas/db/packs.py`).
- Already-known packs are not re-inserted; `INSERT OR IGNORE` makes the
  command safe to re-run (`bulk_register`, `src/lcsas/db/packs.py`).
- Packs in the catalog but missing from the mirror are flagged as pruned (unless
  `--no-prune-sync`, the scan was incomplete, the mass-prune guard
  trips — see §5 — or the mirror's index still lists them, which is
  mirror damage, #947); their `is_pruned` flag flips to 1.
- Pruned packs that are in the mirror again (a share that was briefly
  unavailable) flip back to `is_pruned = 0`, and the next `lcsas stage`
  selects them if they are not on a disc (#667).
- Snapshots are upserted into the `snapshots` table.
- stdout per repository (warnings and errors go to stderr, #1221):
  ```
  <name>:
    Packs on disk:  N
    Newly registered: M
    Un-pruned:      P (found in the mirror again)   <- only when P > 0
    Unarchived:     U (B bytes)
  ```
  and a footer:
  ```
  Total scanned: N packs across R repo(s)
  New packs registered: M
  Archive: T total, A archived, S staged, U unarchived
  ```
  (`cmd_scan`).

**Variant axes that apply:** Multi-repository (loops over all repositories in the
config).
Other axes: N/A.

**Test coverage:**
- `tests/unit/test_cli_scan.py::TestCmdScan::test_scan_discovers_new_packs`
  end-to-end with a fake mirror.
- `test_scan_idempotent` — second run registers zero new packs.
- `test_scan_empty_mirror` — graceful handling of an empty `data/`.
- `test_scan_prints_total_summary` — footer formatting.
- Scanner specifics: `tests/unit/test_scanner_delta.py::TestScanner`
  (two-level layout, flat layout, missing `data/`, permission errors).
- `tests/unit/test_cli_scan.py::TestNoSnapshots::test_control_without_flag_checks_version_and_lists_snapshots`
  covers the snapshot-persistence branch of `cmd_scan` with a configured
  `password_file`: the rustic version is checked, the runner's snapshots
  are listed for the repository and persisted (`Snapshots persisted: 1`). The
  runner and version check are patched, so no real rustic is involved.
- `tests/unit/test_cli_scan.py::TestNoSnapshots::test_rustic_version_check_failure_aborts_scan_with_rc1`
  covers the `rustic` binary-version check failure path (the
  `check_binary_version` call in `cmd_scan`): the scan exits 1, the error
  is printed, the runner is never built and no snapshot rows are written.
- `::test_repo_without_password_file_is_skipped_even_without_flag` (same
  class) pins the skip for a repository with no `password_file`.
- `tests/integration/test_scan_real_repo.py` runs `lcsas scan` against a
  real rustic repository (`rustic init` + backups, `repo add`, `scan`): every
  pack rustic wrote is registered under its pack ID and on-disk size, a
  re-scan registers nothing, a later backup adds only its new packs, and
  every snapshot rustic lists is persisted with its id, host, time, paths
  and tags (requires `rustic`; self-skips otherwise).

**Source refs:**
- CLI: `scan_p` in `build_parser()` (parser) · `cmd_scan` (handler), both
  in `src/lcsas/cli/commands/scan.py` and `src/lcsas/cli/parser.py`.
- Scanner: `scan_mirror_packs` in `src/lcsas/packs/scanner.py`.
- Delta: `DeltaAnalyzer` in `src/lcsas/packs/delta.py`.
- Catalog: `bulk_register` · `bulk_mark_pruned`, both in
  `src/lcsas/db/packs.py`.

---

## 3. `lcsas scan --repo <name>` — single-repository filter

**Purpose:** Limit a scan to one or more named repositories. Useful when one
mirror is slow, network-mounted, or has just received a big backup.

**Prerequisites:** Same as the full scan, plus the supplied repository name(s) must
exist in `config.repositories`. Unknown names trigger a warning and are
skipped (`cmd_scan`, "not found in config" branch).

**Steps:**
1. `lcsas --config <conf.toml> scan --repo family` — single repository.
2. `lcsas --config <conf.toml> scan --repo family personal work` — multiple
   repositories (`--repo` is `nargs="*"`, `scan_p` in `build_parser()`).
3. The handler builds `repo_filter = set(args.repo) if args.repo else None`
   (`cmd_scan`) and skips repositories whose name is not in the filter at both the
   pack-scan loop and the snapshot-persistence loop.

**Expected outcome:**
- Only the named repositories are walked; other repositories' packs and
  snapshots are untouched.
- The footer reports `across R repo(s)` where R is the number of repositories
  actually scanned, not the configured total (#516, `cmd_scan`).
- An unknown repository name is an error: `"repository '<name>' not found in
  config."`, then the configured names, and the command exits 1 before
  scanning anything (#516, `cmd_scan`).
- A name whose `[repos.<name>]` table no catalog repository is joined to
  (never registered with `repo add`) is an error too: the line names the
  `repo add` to run, then `Nothing was scanned.`, exit 1 (#1184).

**Variant axes that apply:** Multi-repository (this *is* the per-repository axis).
Other axes: N/A.

**Test coverage:**
- `tests/unit/test_cli_scan.py::TestCmdScan::test_scan_repo_filter`
  checks that only the named repository is scanned and only its packs are
  registered.
- `tests/unit/test_cli_scan.py::TestScanParser::test_scan_parser_with_repo_filter`
  covers argparse acceptance of multiple names.
- `tests/unit/test_cli_scan.py::TestCmdScanFromConfig::test_scan_unknown_repo_warning`
  covers the "unknown repository name" path: it is an error (#516). The
  command names the unknown repository, lists the configured ones, scans
  nothing and exits 1.

**Source refs:** `scan_p` `--repo` in `build_parser()` (flag) · `cmd_scan`
(filter application, both the pack-scan and snapshot loops).

---

## 4. `lcsas scan --no-snapshots` — skip rustic snapshot listing

**Purpose:** Skip the per-repository `rustic snapshots --json` step. Useful
when rustic is slow, the password file is not available, or the owner only
wants to refresh the pack catalog. Note the **flag name in code is
`--no-snapshots`** (not `--skip-snapshots`), and the spec doc/task description
should be read accordingly.

**Prerequisites:** Same as a full scan, minus the `password_file` and the
rustic-on-PATH requirement (both checked inside the snapshot branch only).

**Steps:**
1. `lcsas --config <conf.toml> scan --no-snapshots` — parser flag
   (`scan_p` in `build_parser()`).
2. `cmd_scan` evaluates `if not getattr(args, "no_snapshots", False)` and
   skips the entire snapshot block when the flag is set.

**Expected outcome:**
- The packs table is updated as in the full scan.
- The `snapshots` table is **not** touched. Existing snapshot rows are
  preserved as-is (they are not invalidated, since they may still describe
  packs already on discs).
- The `rustic` binary-version check (the `check_binary_version` call in
  `cmd_scan`) is bypassed — `scan --no-snapshots` works on a host with no
  rustic installed.
- No "Snapshots persisted: N" line is printed (`cmd_scan`).

**Variant axes that apply:** Multi-repository. Other axes: N/A.

**Test coverage:**
- The flag is passed explicitly by `tests/unit/test_cli_scan.py::TestPruneSyncGuards`
  (all three tests), `tests/unit/test_cli_scan.py::TestCmdScanFromConfig::test_scan_registers_new_packs`
  and `::test_scan_unknown_repo_warning`, and
  `tests/unit/test_cli_e2e.py::TestInitRepoScanPipeline`. On a host
  without rustic a regression that ignored the flag would make those
  scans return 1 at the `check_binary_version` call.
- `tests/unit/test_cli_scan.py::TestNoSnapshots` asserts the skip itself,
  with a `password_file` configured (otherwise the snapshot loop would skip
  the repository anyway and the flag would be unobservable) and a control run
  without the flag proving the patched seams are live:
  `::test_flag_never_touches_rustic` (version check not called, runner not
  even constructed, no `Snapshots persisted` line, the pack scan still
  runs), `::test_flag_leaves_existing_snapshot_rows_untouched` (a runner
  that would rewrite and add rows changes nothing), and
  `::test_flag_works_when_rustic_check_would_fail` (`scan --no-snapshots`
  exits 0 with no rustic installed).

**Source refs:** `scan_p` `--no-snapshots` in `build_parser()` (flag) ·
`cmd_scan` (`not getattr(args, "no_snapshots", False)` guard and the
snapshot block it skips).

---

## 5. `lcsas scan --no-prune-sync` / `--yes-prune` — prune reconciliation controls

**Purpose:** Two flags govern the "detect packs absent from the mirror and
mark them as pruned" step.

- `--no-prune-sync` disables prune reconciliation entirely. Use when the
  mirror is known to be incomplete (e.g., still syncing from a remote NAS)
  so as not to flip live packs to `is_pruned = 1` spuriously.
- `--yes-prune` *confirms* a mass-prune: it lets a single scan mark more
  than `max(10, 20% of a repo's active packs)` as pruned. Without it,
  `cmd_scan` refuses a mass-prune and warns instead (the usual cause is a
  partially-unavailable mirror, not a real `rustic prune`).

**Prerequisites:** Same as a full scan.

**Steps:**
1. `lcsas --config <conf.toml> scan --no-prune-sync` — parser flag
   (`scan_p` in `build_parser()`).
2. `cmd_scan` guards the prune-sync block with
   `if not getattr(args, "no_prune_sync", False)` and skips
   `DeltaAnalyzer.detect_pruned` + `bulk_mark_pruned` when set.
3. Within the prune-sync block, two further guards apply even when the flag
   is *not* set (BURN-09):
   a. If `scan_result.errors` is non-empty (any unreadable path), the scan
      is treated as INCOMPLETE and prune-sync is skipped for that repository with
      a warning — absence from a partial listing is never taken as evidence
      of pruning.
   b. If `detect_pruned` returns more than `max(10, 0.2 * active_total)`
      packs and `--yes-prune` was not passed, `cmd_scan` refuses to mark
      them and warns; re-run with `--yes-prune` to confirm.

**Expected outcome:**
- New packs are still registered.
- With `--no-prune-sync`: packs in the catalog that no longer exist on the
  mirror **keep** `is_pruned = 0`, and no `"Pruned packs: N (B bytes)"`
  line is printed.
- Without any flag, an incomplete scan (`scan_result.errors` non-empty) or
  an over-threshold prune set is skipped with a warning rather than flipping
  live packs to `is_pruned = 1`. `--yes-prune` overrides only the
  over-threshold guard, not the incomplete-scan guard.
- **Exit code 75** (`EX_TEMPFAIL`, "try again"; owner decision on #1089):
  the scan exits 75, and prints no `Next: stage` line, when
  - a mirror path could not be read (`scan_result.errors` non-empty), with
    or without `--no-prune-sync` (packs under that path were not
    registered either), or a mirror shows no pack at all while the
    catalog has active packs of it (not mounted, or a wrong path); or
  - the mass-prune guard refused to record packs as pruned (no
    `--yes-prune`).

  A retired backup set never causes 75: its mirror may be gone for good
  (stage exempts it the same way).  A closing line says which
  repositories and what to do: mount the mirror
  (or fix its permissions) and scan again, or scan again with
  `--yes-prune` when rustic really pruned them.  A finding that exits 1
  (mirror damage, a refused config table, a failed snapshot listing, a
  table never registered with `repo add`) wins over 75.  Pinned by
  `tests/unit/test_cli_scan.py::TestPruneSyncGuards`; a table never
  registered with `repo add` exits 1 and the 75 lines are still said
  (`tests/unit/test_unregistered_table_1184.py::test_an_unplaced_table_wins_over_75`).
- **A mirror made again at the same path is refused** (#1299): when the
  recorded key file, every pack and every snapshot the catalog knows of a
  repository are all gone from its mirror, the mirror holds another
  repository (`rustic init` after the old one was lost). `scan` skips that
  table and exits 1, also with `--yes-prune`; `stage` refuses, whichever
  repositories it was asked for, since every disc carries every
  repository's metadata. `password split` (and `--record-existing`)
  refuses before any share or record exists (#1302): the record names the
  key file, and would make the new repository pass for the old one. The
  message names both ways out: put the old
  mirror back, or give the new repository its own folder and name. A
  password change, a prune, a moved mirror, a mirror put together from the
  discs and a first scan are not refused
  (`src/lcsas/packs/recreated_mirror.py`,
  `tests/unit/test_recreated_mirror_1299.py`).
- Note that `DeltaAnalyzer.detect_pruned` additionally bails out with a
  warning if the scanner result is *empty* (totally unreachable mirror),
  treating it as "cannot detect pruned packs" rather than "every pack is
  pruned" (`src/lcsas/packs/delta.py`).

**Variant axes that apply:** Multi-repository. Other axes: N/A.

**Test coverage:**
- `DeltaAnalyzer.detect_pruned` itself is covered:
  `tests/unit/test_scanner_delta.py::TestDeltaAnalyzer::test_detect_pruned_finds_missing`,
  `::test_detect_pruned_empty_scanner`,
  `::test_detect_pruned_ignores_already_pruned`.
- `bulk_mark_pruned` is covered:
  `tests/unit/test_scanner_delta.py::TestBulkMarkPruned`.
- The mass-prune guard and `--yes-prune` override are covered at the CLI
  level in `tests/unit/test_cli_scan.py`.
- `tests/unit/test_cli_scan.py::TestPruneSyncGuards::test_small_prune_still_automatic`
  asserts the prune-sync block runs in a default (sub-threshold) scan and
  flips `is_pruned`; `::test_partial_scan_does_not_mark_pruned` covers the
  incomplete-scan guard.
- `tests/unit/test_cli_scan.py::TestNoPruneSync` exercises `--no-prune-sync`
  itself (the flag's skip path): packs missing from the mirror stay active,
  with a control run of the same setup that does prune
  (`::test_flag_keeps_packs_missing_from_mirror_active`,
  `::test_control_same_setup_without_flag_does_prune`);
  `DeltaAnalyzer.detect_pruned` is never consulted
  (`::test_flag_means_detect_pruned_is_never_consulted`); the mass-prune
  guard never fires and `--yes-prune` cannot resurrect the skipped block
  (`::test_flag_bypasses_the_mass_prune_guard_too`); new packs are still
  registered (`::test_flag_still_registers_new_packs`).

**Source refs:** `scan_p` `--no-prune-sync` / `--yes-prune` in
`build_parser()` (flags) · `cmd_scan` (guarded prune-sync block) ·
`DeltaAnalyzer.detect_pruned` in `src/lcsas/packs/delta.py` ·
`bulk_mark_pruned` in `src/lcsas/db/packs.py`.

---

## 6. Pack registration & delta computation (internals)

**Purpose:** Document the algorithm that turns a directory listing into
catalog rows. This is the load-bearing piece of every scan invocation; it
also runs implicitly inside `cmd_stage`, `cmd_burn`, and related pipeline
commands when they instantiate a `DeltaAnalyzer`.

**Prerequisites:** A `dict[str, int]` mapping each pack ID (its file name) to
byte size.
This is the `.packs` field of the `MirrorScanResult` returned by
`scan_mirror_packs`; `cmd_scan` passes `scan_result.packs` into the
`DeltaAnalyzer` constructor (`src/lcsas/packs/scanner.py`).

**Algorithm (`DeltaAnalyzer.register_new_packs`, `src/lcsas/packs/delta.py`):**
1. If the scanner result (dict) is empty, return `[]` immediately.
2. Reject if `repo_id` was not supplied at construction time — packs must
   be tied to a repository.
3. Build `(sha256, size_bytes, repo_id)` tuples for every scanner entry.
4. Query existing pack IDs 900 at a time (`_batch = 900`) to stay
   below SQLite's `SQLITE_MAX_VARIABLE_NUMBER` (parallels `_SQLITE_BATCH`
   in `src/lcsas/db/packs.py`).
5. Filter to "not yet in the catalog" and call `bulk_register`.
6. `bulk_register` uses `INSERT OR IGNORE … executemany` followed by a
   batched `SELECT` to return Pack rows; it logs a warning if the size in
   the catalog differs from the on-disk size for an already-present pack
   (`bulk_register`, `src/lcsas/db/packs.py`).

**Prune detection (`DeltaAnalyzer.detect_pruned`, `src/lcsas/packs/delta.py`):**
1. `list_packs(conn, repo_id, include_pruned=False)` fetches active packs
   for this repository (`list_packs`, `src/lcsas/db/packs.py`).
2. If the scanner returned nothing, *bail out* with a warning rather than
   marking every active pack as pruned — this is the "is the mirror path
   right?" guard.
3. Otherwise return active packs whose pack ID is not in the scanner result.
4. `cmd_scan` then applies the incomplete-scan and mass-prune guards (see §5)
   and runs `bulk_mark_pruned` over the surviving packs' `pack_id` row ids
   (`cmd_scan`; `bulk_mark_pruned`, `src/lcsas/db/packs.py`).

**Expected outcome:**
- A pack on disk is registered exactly once, regardless of how many times
  scan is re-run (`INSERT OR IGNORE`).
- A pack absent from disk but in the catalog is flipped to `is_pruned = 1` —
  unless `--no-prune-sync` is set, the scan was incomplete, the mass-prune
  guard tripped (see §5), or the mirror is completely empty.
- Pack size in the catalog is whatever the **first** scan recorded; subsequent
  scans only log a warning on mismatch (`bulk_register`,
  `src/lcsas/db/packs.py`). This is intentional because the pack ID is a
  hash of the contents, so size cannot legitimately change without a new hash.
  `DeltaAnalyzer.register_new_packs` (step 5) gives the same warning for
  packs already in the catalog, which never reach `bulk_register`, so a
  re-scan flags a pack truncated or altered on the mirror (#524).

**Variant axes that apply:** Multi-repository (each repository has its own
`repo_id`, and the delta is computed per repository). Other axes: N/A.

**Test coverage:**
- `tests/unit/test_scanner_delta.py::TestDeltaAnalyzer` — register-new,
  skip-existing, unarchived totals, repository filtering, pruned detection.
- `tests/unit/test_db_packs.py` — CRUD operations on the packs table.
- `tests/unit/test_cli_scan.py::TestBatchingBeyond900` exercises the
  SQLite-variable-batching path with more than 900 packs, at the boundaries
  (899, 900, 901) and over several batches (1800, 1801, 2500) for
  `DeltaAnalyzer.register_new_packs`, `bulk_register`, `bulk_mark_pruned`,
  `get_missing_packs` and `get_pick_list_with_alternates`, and end to end
  through `lcsas scan` (1000 packs registered, then 950 pruned with `--yes-prune`).
  The `sqlite_999_vars` fixture lowers each connection's variable limit to
  the classic 999 and proves the cap is live, because a modern SQLite
  accepts 32 766 variables and an unbatched query would otherwise pass.
- `tests/unit/test_cli_scan.py::TestBulkRegisterSizeMismatch` asserts the
  size-mismatch warning in `bulk_register` (`src/lcsas/db/packs.py`): it
  warns once naming the pack and both sizes, the catalog keeps the
  first-recorded size, a matching size or a brand-new pack is silent, only
  the mismatching pack is reported, and a mismatch in a later 900-pack
  batch is still detected. Through `lcsas scan`,
  `::test_rescan_after_mirror_pack_changed_size_warns` checks that a re-scan
  warns once for a pack whose size changed on the mirror (#524), and
  `::test_rescan_with_unchanged_sizes_does_not_warn` checks that an
  unchanged re-scan is silent.

**Source refs:**
- `DeltaAnalyzer` (class · `register_new_packs` · `detect_pruned`) in
  `src/lcsas/packs/delta.py`.
- `bulk_register` · `bulk_mark_pruned` · `list_packs` in
  `src/lcsas/db/packs.py`.
- `scan_mirror_packs` in `src/lcsas/packs/scanner.py`.

---

## 7. Gaps & known issues

- (Resolved, #516) The footer counts the repositories actually scanned:
  `Total scanned: N packs across M repo(s)`, plus `(K skipped, not
  registered: …)` for configured repositories that `repo add` never
  registered.  (#1184) Such a table also ends the scan with the `repo add`
  to run, and the scan exits 1 instead of 0.
  An unknown `--repo` name is an error (exit 1, configured names listed),
  no longer a silent exit 0 (`cmd_scan`;
  `tests/unit/test_cli_scan.py::TestCmdScanFromConfig::test_scan_unknown_repo_warning`).
- **Size mismatch is non-fatal (intentional: pack names are content
  hashes, so trusting the first-recorded size is the conservative choice).**
  A re-scan logs a warning for every already-registered pack whose size on
  the mirror changed, and the catalog keeps the first-recorded size
  (`DeltaAnalyzer.register_new_packs` in `src/lcsas/packs/delta.py`, #524;
  `bulk_register` in `src/lcsas/db/packs.py` warns the same way). No
  observability surface (catalog column, audit event) records that a mismatch
  was seen; the owner only sees the log line (pinned by
  `tests/unit/test_cli_scan.py::TestBulkRegisterSizeMismatch::test_rescan_after_mirror_pack_changed_size_warns`).
- **`detect_pruned` semantics when the mirror is *partly* missing
  (intentional: a scan cannot tell "pruned" from "not mounted" below the
  guards).** A partial mirror that raises read errors is now skipped for
  prune-sync (`scan_result.errors` guard), and an over-threshold prune set
  requires `--yes-prune` (BURN-09). But a mirror that reads cleanly yet is
  *silently* missing a sub-threshold set of files will still flag those as
  pruned with no further check. Use `--no-prune-sync` whenever a mirror's
  completeness is uncertain.
- **Snapshot listing failure is per-repository, and the scan exits 1.** If
  `rustic snapshots` raises for a given repository, the error is logged and the loop continues
  (snapshot block of `cmd_scan`): the other repositories are listed and
  every pack is still registered.  The closing line names the repositories
  whose listing failed and the scan exits 1 (#968; it exited 0 before,
  which masked a wrong password file).  No audit-trail event is emitted.
  `tests/integration/test_scan_packs_repos_checks.py` covers it with a
  wrong password file and real rustic.
- (Resolved, #536) Every snapshot used to be stored as one row with an
  empty `snapshot_id`: rustic 0.11 groups `snapshots --json` output by
  host/label/paths (`[{"group_key": …, "snapshots": […]}]`) and
  `parse_snapshots_output` read each group as a snapshot, so
  `restore exec --snapshot latest` resolved to `''`. The parser now
  flattens group objects (and the older `[group_key, [snapshots]]` pairs),
  skips id-less entries with a warning. The upgrade to schema v13 deletes the
  `''` rows an earlier scan left, and the catalog refuses new ones.
  Found by `tests/integration/test_scan_real_repo.py` (#517), the first
  test to run `cmd_scan`'s snapshot block against a real rustic repository.

---

*Document generated as part of the LCSAS workflow matrix — see
`docs/workflows/` for sibling docs covering bin-packing, staging, ISO
mastering, ECC, burning, restore, consolidation, and META disc
workflows. For the system-level picture (storage stages, disc catalog,
the schema), see [`docs/architecture.md`](../architecture.md); for the Rustic
on-disk pack format the scanner walks, see
[`docs/RESTIC_FORMAT_SPEC.md`](../RESTIC_FORMAT_SPEC.md).*
