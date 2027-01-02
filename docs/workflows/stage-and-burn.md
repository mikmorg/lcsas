# Stage & Burn Pipeline (Session-Based)

The Stage & Burn pipeline is the heart of LCSAS: the workflow that turns
unarchived pack files in the Rustic mirror into permanent, self-describing
volumes on optical discs. It is also the highest-traffic surface of the tool —
every routine archival cycle runs through these two commands, and almost every
"variant axis" (media type, multi-repository, multi-copy, ECC on/off, etc.)
crosses through them.

The pipeline is implemented as a single orchestrator
(`src/lcsas/burn/orchestrator.py::BurnOrchestrator`) with two entry points.
`stage()` plans volumes via First-Fit-Decreasing bin-packing
(`fill_volumes` in `src/lcsas/binpack/algorithm.py`), builds a
hardlinked staging tree (`StagingBuilder.stage_packs` in
`src/lcsas/staging/builder.py`), injects the **disc catalog** (a copy of
the SQLite catalog) and the repository metadata of each repository onto every disc
(`HolographicInjector.inject_metadata` in `src/lcsas/staging/metadata.py`),
masters an ISO via xorriso
(`SubprocessXorrisoRunner.create_iso` in `src/lcsas/iso/xorriso.py`), and
augments it with DVDisaster RS03 ECC (`SubprocessDVDisasterRunner.augment_iso`
in `src/lcsas/ecc/dvdisaster.py`). `burn_session()` then
streams each ISO to the optical device, reads the disc back to verify, and
records the disc in the catalog.

A burn **session** is the unit of resumability. Staging writes a row to the
`burn_sessions` table with status `STAGED`, plus one `session_volumes` row per
volume with the volume in `STAGING` state. Burning advances each volume
`STAGING → BURNING → BURNED → VERIFIED` (or rolls back to `STAGING` on
failure); the session is shown as `PARTIAL` or `COMPLETE` by what its
volumes are then. Sessions live
until `clean_session()` is invoked, which deletes the staged ISOs but leaves
the catalog records intact so the volumes remain referenceable.

## Table of contents

- [Pipeline overview](#pipeline-overview)
- [`lcsas stage` — plan and stage volumes only](#lcsas-stage--plan-and-stage-volumes-only)
- [`lcsas burn --session <id>` — burn a previously staged session](#lcsas-burn---session-id--burn-a-previously-staged-session)
- [`lcsas burn --dry-run` — plan + ISO build without burning](#lcsas-burn---dry-run--plan--iso-build-without-burning)
- [`lcsas stage --dry-run` — plan-only (no side effects)](#lcsas-stage---dry-run--plan-only-no-side-effects)
- [`lcsas stage --for-location <name>` — delta burn for a specific location](#lcsas-stage---for-location-name--delta-burn-for-a-specific-location)
- [Per-media-type variants](#per-media-type-variants)
- [Session lifecycle and resuming an interrupted burn](#session-lifecycle-and-resuming-an-interrupted-burn)
- [Variant-axis matrix](#variant-axis-matrix)
- [Test coverage summary](#test-coverage-summary)

## Pipeline overview

The end-to-end flow inside a single session:

0. **The catalog is not older than a burned disc** (#1180) — `stage()`
   first reads the burn receipts in `<catalog folder>/receipts` (the
   folder of the catalog file it has open, `BurnOrchestrator.receipts_dir`,
   where `burn` writes them) and refuses (`CatalogBehindDiscsError`, a dry
   run too) while one names a label numbered above every label the
   catalog knows (its labels and its label mark), or a disc read back
   good whose volume the catalog still has `STAGING` or `BURNING` with no
   disc recorded.  The first means the catalog was copied back from a
   backup made before that volume was staged: new volumes would get
   numbers already burned, and the hint is the lost-catalog rebuild from
   the newest disc, whose catalog carries the session's mark (#957).  The
   second means a backup taken between a stage and its burn, and the hint
   is `catalog import-receipts`.  Both hints say to move the receipts out
   only when they are another archive's (a receipt carries no mark of its
   archive).  `lcsas stage` runs it before it scans, and `consolidate
   --execute` before its prompt.  `refuse_catalog_behind_receipts` in
   `src/lcsas/db/label_mark.py`.

   **Every active mirror readable** (owner decision Q6, rc14) — every
   disc carries every active repository's index, snapshot and key files,
   so `BurnOrchestrator.check_active_mirrors` refuses the stage
   (`UnreadableMirrorError`) when the mirror of any repository that is
   not retired cannot be read: missing, an empty mount point, no
   `config`, an `index/`, `snapshots/` or `keys/` folder that is missing
   or cannot be listed, or no key file (`mirror_metadata_problem` in
   `src/lcsas/staging/metadata.py`).  Whatever `--repo`, `--for-location`
   or `--collection` selects, a dry run too, and before "No packs need
   staging".  `lcsas stage` runs it before it registers unscanned packs;
   `stage()` runs it again (for `consolidate --execute`).  A retired
   repository is exempt.  A repository made with `rustic init` and never
   backed up is readable (its `index/` and `snapshots/` are empty).
1. **Gather packs** — `BurnOrchestrator._gather_packs_for_staging`
   queries the catalog for unarchived packs, optionally filtered by repository
   and/or "missing at location".
2. **Measure the disc metadata, then bin-pack** (#811) — every disc
   carries the disc catalog, each repository's index, snapshot and key
   files, the tier-3 reader and the text files.  `measure_disc_metadata`
   (`src/lcsas/staging/metadata.py`) sizes them as they will be on the
   ISO: the catalog's used pages plus the rows this stage adds, each file
   rounded up to whole sectors with its directory records, and xorriso's
   fixed overhead.  The reserve kept free on each volume is
   `max(metadata_reserve_mb, measured + 10 %)`; `lcsas --verbose stage`
   prints it.  When the metadata takes more than 2% of a disc's space,
   every stage says how much (#1302).
   When one disc cannot hold the reserve and the smallest pack, the
   stage stops with `DiscMetadataTooLargeError` before anything is
   staged, naming the size and the media type.  The planner
   (`plan_volumes` in `src/lcsas/burn/planning.py`, pure: it reads and
   writes nothing, the reserve is measured by the orchestrator) then
   wraps `fill_volumes` (`src/lcsas/binpack/algorithm.py`),
   producing one volume plan per disc until all packs are placed; each
   pack counts with its own ISO overhead (`pack_disc_bytes`).  The packs
   of one repository are kept together, the repository with the fewest
   bytes first, so that a restore of one needs few discs (#1302).  That
   never costs a disc: when it would, the packs are placed by size alone,
   which fills the discs best but mixes the repositories.  Oversize
   packs (larger than `usable_bytes` less the reserve) raise `ValueError`
   because they can never fit on the chosen media.
3. **Disk-space pre-flight** — `stage()` refuses when `staging_path`
   has less free space than the session needs: per volume its metadata
   reserve and its image (on ECC media padded to a full medium), plus the
   packs themselves when the staging area is not on the file system of
   every mirror (then they are copied, not hardlinked; #965)
   (`BurnOrchestrator._staging_space_needed`). See
   [Staging space and `--max-volumes`](#staging-space-and---max-volumes).
4. **Create session** — `create_session` writes a `burn_sessions` row with
   status `STAGED` and a per-session staging directory under `staging_path`
   (`BurnOrchestrator.stage`).
5. **For each volume plan** (`BurnOrchestrator._stage_single_volume`):
   - `StagingBuilder.initialize` + `stage_packs` hardlinks pack files from
     the Rustic mirror into `staging_root/data/<aa>/<aabbcc…>`
     (`src/lcsas/staging/builder.py`).
   - `HolographicInjector.inject_metadata` copies each repository's `index/`,
     `snapshots/`, `keys/`, and `config` into `metadata/<repo_id>/`
     (`src/lcsas/staging/metadata.py`).  Every active repository, and
     every repository with packs on the volume, is required: a mirror
     that cannot be read here (it went away after step 0) raises
     `MirrorUnavailableError` before anything is copied.  Only the snapshots whose packs
     are all on discs go into `snapshots/` (see "Snapshots on a disc"
     below).
   - Only the index files the mirror held when `stage` chose the
     snapshots for its discs are copied into `index/` (see "A backup or
     prune during a stage" below). When one of them is no longer in the
     mirror (a prune deleted it), the volume is refused with
     `MirrorIndexChangedError` before its catalog row is written, and
     removed as any refused volume is (`check_index_kept`,
     `src/lcsas/staging/metadata.py`; #1177).
   - `create_volume` + `bulk_link_packs` + `update_used_bytes` register the
     volume in catalog with status `STAGING`.
   - `wal_checkpoint(TRUNCATE)` + `inject_catalog` flush the SQLite catalog
     and copy it into `staging_root/catalog.db` — the catalog is **always
     injected after volume registration is committed** so the disc reflects
     its own existence. The copy is switched from WAL to a rollback journal
     (`PRAGMA journal_mode=DELETE`), because SQLite cannot open a WAL-mode
     file on read-only media (#534).
   - `write_volume_info`, `write_restore_instructions`,
     `write_standalone_restorer`, `write_start_here`, `write_key_info`,
     `write_config_summary`, `write_disc_care`.
   - `xorriso create_iso` masters the staging tree → ISO
     (`SubprocessXorrisoRunner.create_iso`). The ISO is built under the
     working name `<label>.unfinished` and keeps it until the last step
     below (#665).
   - If the media type carries non-zero `ecc_overhead_pct` (i.e. all
     production media), `dvdisaster -mRS03 -c` augments that
     unfinished ISO in place
     (`SubprocessDVDisasterRunner.augment_iso`; dvdisaster is required:
     no command stages with `lcsas-ecc`, #1098). Test media
     (`TEST_TINY`) is implicitly skipped — see
     `MediaType.ecc_overhead_pct`. After augmenting, the ISO must be
     exactly the size RS03 gives its pre-ECC image
     (`smallest_fitting_medium_bytes`) and carry dvdisaster's ECC header
     right after the ISO data, or the stage fails (#1098). A full
     `dvdisaster -t` is not run: about 3 min per CD image, over an hour
     for a BD25.
     One line is printed before this step (`Adding RS03 error correction
     to <label> ...: this can take hours`) and one after it with the time
     it took; nothing in between. The step is stopped as hung only after
     a limit computed from the image (#1318, `rs03_augment_timeout`): the
     time to read and write the padded image plus the time to encode it,
     which grows with the parity share, both on a slow computer, and
     never less than two hours. A full 100 GB image gets over eight
     hours; a volume of about 50 GB on a 100 GB disc, the slowest there
     is, over a day. When the limit is reached the message says to look
     for what held dvdisaster up and to stage again.
   - Before the hash is taken, the finished ISO and its folder are
     fsynced (#1098). The one read that hashes the whole ISO also
     hashes every pack file inside it, located with one
     `xorriso -exec report_lba` run: each must hash to its pack ID. A
     staged pack is a hardlink to the mirror's file, so a backup or prune
     writing to the mirror while staging fails the stage here instead of
     reaching a disc.
   - Before mastering, the staging tree (packs + disc metadata) must fit
     in `media_type.usable_bytes`, the capacity less the ECC share. Since
     the reserve is measured (#811) this is a last check: it fails only
     when the disc metadata is larger than measured (#674).
   - Before ECC, the RS03 redundancy is computed from the ISO size: RS03
     pads the image up to a medium on dvdisaster's ladder, and the
     padding is the parity. dvdisaster moves an image up a rung once the
     smaller medium would leave it fewer than 8 parity roots (about
     96.5 % full), so the parity on a rung never drops below about 3.7 %.
   - A full Blu-ray volume gets 30 parity roots of 255: at most 30 of
     every 255 sectors (about 12 %) may be lost. A part-filled last volume
     can land just under a smaller rung and get fewer (a 4.5 GB ISO on a
     BD25 volume gets 9 on the DVD rung). When it would get fewer than 30
     (`RS03_PAD_BELOW_ROOTS`, #1224), stage masters the ISO again with
     zero padding inside the ISO volume (xorriso `-padding`), just enough
     that dvdisaster moves it up one rung (4.5 GB becomes 4.53 GB and
     lands on DVD9 with 118 roots), as long as that rung still fits the
     medium. The padding is recorded as a `NOTE` event on the volume, with
     the roots before and after (#732). ISOs of about 0.65-0.71, 4.13-4.53
     and 7.50-8.24 GB are padded, and on larger discs also those of
     21.3-23.4 and 42.6-46.7 GB. It pads to the next rung only, not to the
     medium's own rung: the parity there is already ample, and a full pad
     would turn a tiny last volume into a 24 GB image.
   - When the parity is still below 5 %
     (`MIN_EFFECTIVE_REDUNDANCY_PCT`), the stage fails and names the
     volume and the percentage (#674). That happens only on the medium's
     own rung (an over-full volume).
     `lcsas stage --allow-low-ecc` stages it anyway and records
     the percentage as a `NOTE` event on the volume. Not recommended.
   - Post-ECC validation: rejects an ISO larger than
     `media_type.capacity_bytes`.
   - `sha256_file(iso)` and the ISO's length are stored on the
     session-volume row. Only then is the ISO renamed to `<label>.iso`.
     A stage killed before this point (during ECC, say) leaves no
     `<label>.iso`, and the volume's hash stays empty. Such a volume is
     *incomplete*: `lcsas status` says so, and `lcsas burn --session`
     refuses it. Run `lcsas session abort <id>`, then `lcsas stage` again.
6. **Write session manifest** — `session.json` lists volume ids, labels,
   uuids, ISO paths, and pack row numbers (`pack_ids`)
   (`BurnOrchestrator.stage`). Its `media_type` is the burn session's:
   the type the volumes were planned on. Each volume has its own
   `media_type` beside it (#1312: with a collection's `media_types`,
   the last volume may be on a smaller disc). It is written last, so it also marks a
   finished stage (#862). A stage killed hard (SIGKILL, power loss)
   while it hard-linked the packs of a later volume leaves the earlier
   volumes with snapshot files whose packs are on no disc, and no
   `session.json`. `lcsas burn` refuses such a session, and
   `lcsas burn-iso` refuses an ISO still in its staging folder. Run
   `lcsas session abort <id>`, then `lcsas stage` again.
7. **Burn (separate phase, `burn_session`)** — for each session-volume:
   - Transition `STAGING → BURNING` (`BurnOrchestrator.burn_session`).
   - `xorriso burn_iso` writes the ISO to `/dev/srN`
     (`SubprocessXorrisoRunner.burn_iso`). xorriso's output is shown as
     it comes, its "N of M MB written" progress every 30 seconds
     (#1098) and its "Closing track/session. Working since N seconds"
     at most every ten seconds (#1303).
   - The disc's volume ID is compared with the volume's label, then
     exactly the ISO's length is read back and its SHA-256 compared with
     the recorded one (`src/lcsas/burn/device_verify.py`); on pass, transition `BURNING →
     VERIFIED`; on fail, emit a `VERIFY_FAIL` event and return the volume
     to `STAGING` (#483).  Its ISO is kept: burn the session again.  A
     stage leaves its packs out until the ISO is gone (#1216).  A failed disc is not recorded
     (BURN-05) and the session is `PARTIAL`.  A burn whose new disc
     fails where a disc of the volume is already in service at that
     location (a `--reburn`, or a disc recorded there before) leaves
     that disc as it is: the failure is recorded as the new disc's
     (`VERIFY_FAIL_REBURN`), so neither `lcsas status` nor `consolidate
     --deprecate` counts it against that disc, the session's status
     does not change for it, and the message says `The new disc was not
     recorded; the disc of it already recorded at <location> is
     unchanged and still in service` with the command to try again
     (`--reburn` when that disc is verified) (#1207).
   - `add_volume_copy` records the location + burn timestamp.
   - Emit a `BurnReceipt` JSON (`src/lcsas/burn/receipt.py`) beside the
     catalog, `<catalog dir>/receipts/<session>_<label>_<location>.json`; a
     receipt of a failed burn is named
     `<session>_<label>_<location>_FAILED_<burn date>.json`, so it never
     replaces the receipt of a good disc of the volume there (#1207).
   - The ISO stays in the staging area, for the discs of other
     locations, until `lcsas stage --clean`.

Nothing is written at the end of the burn (#1216): each receipt is
written once, right after its disc, and the session's status is worked
out from its volumes when it is read (`src/lcsas/db/sessions.py`).

The catalog volume lifecycle is `STAGING → BURNING → BURNED → VERIFIED →
DEPRECATED`. The session lifecycle is `STAGED → PARTIAL/COMPLETE
→ CLEANED`.

---

## `lcsas stage` — plan and stage volumes only

**Purpose:** Run the full plan + staging + ISO + ECC pipeline, but do **not**
burn anything to physical media. Produces a session that can be burned later
(possibly on a different machine) via `lcsas burn --session <id>` or
`lcsas burn-iso`. Useful when ISO creation and burning are split across
machines, or when staging in advance for an unattended burn.

**Prerequisites:**

- `--config <path>` pointing at a validated TOML config; `cmd_stage` exits
  early if config is missing or fails `validate_config`. Global flags
  (`--config`, `--catalog`, `--lock-timeout`, `--verbose`) come **before** the
  subcommand, e.g. `lcsas --config <path> stage ...`.
- Initialised catalog (`lcsas init`).
- Registered repositories (`lcsas repo add`). A `[repos.<name>]` table no
  catalog repository is joined to (never registered with `repo add`) is
  staged on no disc: stage (and `--dry-run`) stages the registered sets
  all the same, and ends with a `WARNING:` line for each, naming the
  `repo add` to run (#1184); a `--repo` stage names only its own tables.
  A `--collection` that names one is refused; a collection's table at a
  symlink of a registered mirror is that repository (the mirror paths
  are resolved). A recent `lcsas scan` is
  good practice, but stage no longer depends on it: before planning, it
  lists each mirror's pack files and registers any the catalog does not
  know yet, as `lcsas scan` does (#656). A disc carries each mirror's
  snapshot files as they are at staging time, so their packs must be in
  the plan. Stage does not mark pruned packs; it names `lcsas scan` for
  that. If a mirror cannot be read completely, stage stops and names
  `lcsas scan`. `--dry-run` only reports the unscanned pack files.
- `xorriso ≥ 1.4.0` on `PATH`. For production media (any `MediaType`
  with `ecc_overhead_pct > 0`), `dvdisaster ≥ 0.79.6` is also required
  (0.79.5, in Debian 12 and Ubuntu 22.04, cannot make 100 GB media).
  `stage` invokes them for ISO + ECC. Before it writes anything it
  checks their versions and stops with an error naming the tool when
  one is missing or too old (#731). dvdisaster is checked only when
  the media gets ECC. `--dry-run` runs neither tool and checks neither.
- `staging_path` filesystem with enough free space for the volumes
  staged in one run: about two disc images per volume on ECC media (see
  [Staging space and `--max-volumes`](#staging-space-and---max-volumes)).
  `--dry-run` prints the number and the free space.

**Steps:**

1. `lcsas --config <path> stage` — invokes `cmd_stage`.
2. `--media-type <type>` — optional override of `default_media_type`; validated
   against the `MediaType` enum (unknown values are rejected with a list of
   valid types in `cmd_stage`).
3. `--repo <name>...` — optional restriction to specific repositories
   (repository *names*, mapped to repo_ids by `_resolve_repo_names_to_ids`).
4. `--for-location <name>` — stage packs missing at that location only;
   routes through `get_unarchived_or_missing_at_location`
   (`BurnOrchestrator._gather_packs_for_staging`). The location must be
   registered: an unknown name is refused with the registered ones listed,
   dry run or not (`_for_location_check` in `cmd_stage`).
   `--collection <name>` sets `--repo`, `--for-location` and `--media-type`
   from a `[collections.<name>]` table instead, plus its minimum fill
   (#701, [collections.md](collections.md)). A collection may list
   several disc types (`media_types`, #1312): the volumes are planned
   on the largest, and the last volume of the stage goes on the
   smallest listed type that holds it
   ([collections.md](collections.md#several-disc-sizes-media_types);
   `tail_media` in `src/lcsas/burn/planning.py`). `--media-type` and
   `[defaults]` take one type.
   By default the last volume of a stage is staged however full it is.
   `--min-fill <pct>` leaves it out when its packs fill
   less than that percent of its pack space; the volumes before it are
   staged. `--partial` stages it anyway. If it is the only volume,
   nothing is staged and the exit code is 0
   (`trim_underfilled` in `src/lcsas/burn/planning.py`). The fill is
   measured on the media type the last volume would go on. A stage for
   a location that leaves it out says that the location's discs do not
   restore the newest backup until it is staged, names the backup sets
   with no backup at all there, and names the command to run
   ([collections.md](collections.md#minimum-fill---min-fill-and---partial)).
   `--max-volumes N` stages only the first N volumes of the plan (made
   after `--min-fill`); the packs of the others stay unarchived for the
   next stage (#965). A collection may set it as `max_volumes`; the flag
   overrides it. See
   [Staging space and `--max-volumes`](#staging-space-and---max-volumes).
   The space left on the last volume staged is then filled with extra
   copies of packs the location already has (#1322), unless
   `fill_last_volume = false` or `--no-fill` says otherwise. They change
   nothing in the plan. See
   [Extra copies on the last disc](collections.md#extra-copies-on-the-last-disc).
5. `--dry-run` / `-n` — compute the bin-pack plan and report it, with
   the free space the real run needs in the staging area and the space
   free now, then exit without touching the staging area, the catalog,
   or the disc (`BurnOrchestrator.stage`). It checks for password split drift like a
   real run: on drift it refuses with exit code 1, unless
   `--allow-split-drift`. After the plan it refuses where a session that
   waits to be burned would keep snapshots off the new discs (#946), as
   the real run does.
6. `--allow-split-drift` — proceed even when `lcsas.toml`'s `split`/K/N
   disagrees with the recorded split (KEY-08); the override is logged
   as a volume event. Without it, a `SplitDriftError` aborts the stage so a
   disc never prints share instructions that contradict the real split
   (`cmd_stage`). When there is anything to stage, every active
   repository is checked, whether or not it has packs to stage (every
   disc carries each active repository's marker and pages, #1157); a
   retired repository is never checked. `lcsas consolidate` stages too,
   so it refuses the same way. With the override, every page of the
   disc (START_HERE.txt, PASSWORD_INFO.txt) states the split the
   catalog records, as the backup set marker the restore scripts read
   does, and so does the estate card (#1160): fix `lcsas.toml` rather
   than rely on it. `lcsas status` warns of drift before a stage
   refuses (`split_drift` in `status --json`). The
   check runs before the burn session is created, so a refused stage
   leaves no burn session and nothing in the staging area (#747). With
   the override, every volume of the session logs it. It does not
   override the password-change refusal (#956): when the key file a recorded split
   was made against is no longer in a mirror (the password was changed
   with `rustic key add` and `key remove`), stage refuses until the new
   password is split (`lcsas password split --repo R`) or the record is
   cleared (`lcsas password unsplit --repo R`). Cards made after the
   change (a split recorded by an earlier release keeps the key file of
   `repo add`) are shown to open the repository with `lcsas password
   split --repo R --record-existing --share-file CARD ...` and K cards,
   which lifts the refusal. Without a recorded
   split it only warns, once, that the password changed since the
   repository was registered.
7. `--allow-low-ecc` — stage a volume even when its RS03
   error correction would be below 5 %, or its content exceeds the medium's
   usable bytes (#674). The percentage is recorded as a `NOTE` event on
   the volume. Not recommended.
   `--allow-unverified-repo-format` — stage although a repository cannot
   be checked: it has no `password_file`, or its snapshots cannot be read
   (#994, #1082). It holds for this one run; there is no config key for it
   (#1302). `lcsas consolidate --execute` takes it too. Not recommended.
8. `--clean --session <id|latest>` — clean up a staged session rather than
   staging anything new (see "Cleaning a session" below).
9. Internally: `orch.stage(...)` → `_gather_packs_for_staging` →
   `planning.plan_volumes` → per-volume `_stage_single_volume`
   (`cmd_stage`, `BurnOrchestrator.stage`).

**Expected outcome:** A new burn session in `STAGED` state, with one volume
per disc in `STAGING` state, an ISO file per volume in the session staging
directory, ECC applied for production media (TEST_TINY implicitly skipped),
a `session.json` manifest, and
log output listing each ISO path and size. Volumes are reserved with unique
labels (`<prefix>_<media_label>_<seq>`) generated via
`generate_volume_label` (`BurnOrchestrator.stage`).

**Variant axes that apply:**

- **Media type** — all production and TEST_* media supported.
- **Multi-repository** — packs from several repositories co-mingle on one
  volume; repository metadata is injected per repository under
  `metadata/<repo_id>/`.
- **Optical drive count** — not relevant (no burn here).
- **Multi-copy** — irrelevant for `stage`; the resulting session can later
  be burned to multiple locations.
- **ECC** — always applied for production media; implicitly skipped for
  TEST_* media (no owner-facing toggle).
- **Storage stage** — staging only writes to the staging area.

**Test coverage:**

- `tests/unit/test_session_pipeline.py::TestStage*` — happy path,
  multi-volume, repository filter, `for_location`, pack ID filter,
  repository metadata injection.
- `tests/unit/test_binpack.py` — FFD algorithm correctness and oversize
  detection.
- `tests/unit/test_staging.py` — `StagingBuilder` hardlink + missing-pack
  paths.
- `tests/unit/test_burn_orchestrator.py::TestStage*` —
  `orch.stage()` direct API.
- Gaps: no test exercises a real `xorriso`/`dvdisaster` binary failure
  during `stage` (only the burn-time integration tests use real binaries).

**Source refs:** `build_parser()` (`stage` subparser) and `cmd_stage` in
`src/lcsas/cli/commands/stage.py` and `src/lcsas/cli/parser.py`; `BurnOrchestrator.stage` and
`BurnOrchestrator._stage_single_volume` in `src/lcsas/burn/orchestrator.py`;
`fill_volumes` in `src/lcsas/binpack/algorithm.py`;
`StagingBuilder` in `src/lcsas/staging/builder.py`;
`HolographicInjector` in `src/lcsas/staging/metadata.py`;
`SubprocessXorrisoRunner.create_iso` in `src/lcsas/iso/xorriso.py`;
`SubprocessDVDisasterRunner.augment_iso` in `src/lcsas/ecc/dvdisaster.py`.

See also [`docs/architecture.md`](../architecture.md) for the storage-stage
and disc-catalog model.

---

### Staging space and `--max-volumes`

`lcsas stage` builds every disc image of its session before any is
burned, and the images stay in the staging area until they are burned.
For each volume staged in one run it needs free space for the volume's
image (on BD and M-DISC media padded by the error correction to a whole
disc) and its copy of the disc metadata. When the staging area is on the same file system as
the mirrors, the packs are hardlinked and take no new space; on another
file system they are copied and count in full.

Roughly, with full discs:

| Volumes staged in one run | BD25, same file system | BD25, other file system | MDISC100, same file system | MDISC100, other file system |
|---|---|---|---|---|
| 1 | 24 GB | 46 GB | 97 GB | 182 GB |
| 2 | 49 GB | 91 GB | 194 GB | 364 GB |
| 5 | 122 GB | 228 GB | 485 GB | 910 GB |

A first backup of 500 GB is about 24 BD25 discs, and staging all of
them at once needs about 0.6 TB free (1.1 TB on another file system).
With `--max-volumes N` it does not have to:

```bash
lcsas --config lcsas.toml stage --dry-run --max-volumes 2   # what it needs, what is free
lcsas --config lcsas.toml stage --max-volumes 2
lcsas --config lcsas.toml burn --session latest --location Home_Shelf
lcsas --config lcsas.toml stage --max-volumes 2              # the next two
```

The plan is made for all the packs; only its first N volumes are
staged, and the stage says how many more the plan had, that the discs
(of the stage's location, when it has one) do not restore the newest
backup until every round is staged and burned, and the command for the
next round: `lcsas stage --collection NAME` for a collection, with the
`--max-volumes` you typed (#1312). For a location it also names the
backup sets that have no backup at all there yet. Their packs stay
unarchived, and the next `stage` plans them again. A snapshot whose
packs are not all staged yet is left off a batch's discs and carried by
a later batch, as with `--min-fill`. A first backup that is one snapshot
over many discs is therefore on none of them until the last batch:
until that batch is burned, the discs cannot restore that backup.

Burn each batch before staging the next. A batch staged while an
earlier one waits is allowed as long as it completes no snapshot; the
batch that would complete one is refused until the earlier batches are
burned, because its discs would lack that snapshot for good (see "A
waiting session" below). A collection can set the batch size as
`max_volumes` ([collections.md](collections.md)).

Expect about 0.4 h of ISO mastering and error correction per BD25 disc
(one measurement: 3.9 GB of packs to a 4.7 GB image in 242 s), burning
not included.

**Source refs:** `BurnOrchestrator.stage`, `_staging_space_needed`,
`_packs_copied` (`src/lcsas/burn/orchestrator.py`); `_stage_max_volumes`
(`src/lcsas/cli/commands/stage.py`).

---

### Snapshots on a disc

A disc carries a snapshot only when every pack the snapshot needs is on
a burned disc or on one of the discs of the session being staged.
Before it builds the discs, `lcsas stage` reads each repository's
snapshot trees with the repository's `password_file` (tree data only,
never file content) and leaves out every other snapshot (#657).  Every
disc of a session carries the same snapshots, so any of them is a
starting point.

When a stage stops part-way (an error, Ctrl-C), the volumes it keeps
are mastered again without the snapshots whose packs were only on the
volumes it never staged; a kept volume that cannot be mastered again is
removed (#813).

Why: someone restoring "latest" from the discs gets the newest snapshot
on the discs.  If that snapshot needed a pack that is on no disc, the
restore would ask, again and again, for a disc that does not exist.

`lcsas stage` then lists, per repository, the snapshots it left out and
how many of their packs are not on a disc.  This happens when a backup
ran after the last `lcsas scan`, or when packs are left over for a later
disc.  A later session carries those snapshots once their packs are
staged.

**A waiting session (#946).**  A snapshot whose packs are on volumes that
wait to be burned (staged, never burned) cannot go on a new session's
discs.  Burning both sessions would leave the newest disc without it,
and no later stage would carry it, because by then every pack is
archived; the heir, who starts from the newest disc, would restore an
older backup.  So `lcsas stage` refuses that stage before anything is
created (`BurnOrchestrator._refuse_waiting_gap`, on every path: plain,
`--for-location`, `--collection` and consolidation), exit 1:

    Session S1 (LCSAS_..._0002) is staged and waits to be burned. Staging
    now would leave 1 snapshot(s) of 'alpha' off the new discs for good.
    Burn it first (lcsas burn --session S1 --location Home_Shelf). If its
    discs were burned on another computer, import their receipts instead
    (lcsas catalog import-receipts <receipt files>). Only if none of its
    discs was burned, you can discard it (lcsas session abort S1). Then
    stage again.

When the last disc of a waiting volume failed its check and its ISO is
kept, the refusal says so, and that the ISO is there to burn it again
(#1216).  If that is so of every volume of the session that has no disc,
the abort is offered with no condition.  The abort is not offered while
another volume of the session has a disc in service at that location: it
would be refused (#1318).

A stage for one location does not say "for good": the next stage for it
that has new packs carries the snapshot too.

There is no override.  Staging a second location while the first
location's session waits is not refused: that session holds every pack
itself.  The same holds for collections that each hold every repository.

**A backup or prune during a stage (#1177).**  rustic takes no lock. A
backup job that holds the
[mirrors lock](backup-and-scan.md#the-mirrors-lock) waits for the stage. For
one that does not, nothing stops a scheduled `rustic backup` or `rustic
forget --prune` while `lcsas stage` runs, and a stage of several BD volumes runs for
hours. A prune writes the index again (new index files, the old ones
deleted, in two steps), and a disc whose index does not match the
snapshot check could point a snapshot it carries at packs on no disc.
So:

- Just before the check, `stage` takes the names of each mirror's index
  files (and, for a repository it cannot check, its snapshot files,
  first). Every disc of the session carries exactly those index files,
  copied when its volume is staged, and none added later. A backup's
  later snapshots are not on these discs (the check never saw them), so
  its later index files are not needed.
- When the index of a repository the check reads changes while it reads
  it, the stage is refused before anything is created.
- When a volume is staged after a prune deleted one of those index
  files, that volume is refused; volumes staged before it are kept and
  named, as after any failure.
- A blob that the index files list in more than one pack (a prune that
  has written its new index but not yet deleted the old one; two backups
  that stored the same blob) may be read from any of them: the Python
  reader takes the last index file in name order, tier 1 whichever its
  sort finds. A snapshot that needs such a blob counts as complete only
  when every pack that lists it is on a disc or in the session
  (`_other_locations`, `src/lcsas/packs/snapshot_coverage.py`).

The next step of both refusals is `lcsas scan` (it records the packs the
prune deleted, which `stage` would otherwise refuse as lost), then
`lcsas stage`. Run a prune under the mirrors lock, so that it never runs
during a stage.

A repository with no `password_file` cannot be checked, so the stage is
refused. With `--allow-unverified-repo-format` every snapshot file the
mirror held when the stage began is copied, and `lcsas stage` says so.
The check is fast
when the Python `zstandard` module is installed (the
`docker/Dockerfile.host-a` image has it); without it LCSAS uses its own
slower decoder, and `stage` warns of that. Before it reads the snapshots
of a repository, `stage` names it and how many there are.

## `lcsas burn --session <id>` — burn a previously staged session

**Purpose:** Burn the ISOs from an existing `STAGED` (or `PARTIAL`) session
to a disc. The split staging/burning model is essential for the
recommended workflow: stage on the catalog host, then burn on a faster
machine with a different drive. Also the path used to add a second copy of
the same volumes to a different location.

**Prerequisites:**

- `--config <path>` (`cmd_burn_session`).
- `--session <id|latest>` names the session; the ref is resolved by
  `resolve_session_id` (UUID or `latest`). Without it, `burn` takes the
  one session waiting to be burned (`burn_plans` in
  `src/lcsas/burn/next_step.py`, `BurnPlan.waiting`); with none or several waiting it burns
  nothing and prints the full command for each. Stage first to create one.
- The ISO file of every volume the burn would write must still be in the
  staging area. When one is gone the burn refuses the session before the
  first disc (`plan_burn`, #1221) and says, for each such volume, whether
  to import its receipt, delete it with `lcsas catalog reconcile --fix`,
  or stage it again.
- A writable disc in the device; `cmd_burn_session` validates the device
  exists before calling the orchestrator.
- The session was staged after every recorded password split (#1009).
  A session waiting to be burned that was staged before a repository's
  password was split is refused, exit 1, with no override: its discs'
  texts predate the split, so they would not tell an heir which share
  cards rebuild the password. The error names the remedy: `lcsas session
  abort <id>`, then `lcsas stage --for-location <name>`. `lcsas status`
  and `lcsas burn --dry-run` warn of the same session
  (a `SPLIT_NEVER_BURNED` refusal of `plan_burn` in
  `src/lcsas/burn/next_step.py`).
  `BurnOrchestrator.burn_session` refuses it itself too, before any
  catalog write, also with `skip_burn` (O1 S4: its burn plan refuses
  it); before, only `lcsas burn` checked, and a direct call went on to
  the drive, or with `skip_burn` returned a receipt. `lcsas
  burn-iso` opens no catalog, so it cannot tell. `lcsas catalog
  import-receipts` records a disc that `burn-iso` burned from such a
  session after the split, and then warns with the burned-volume fix
  below (#1152, `imported_split_warning`; see
  `burn-iso-portable.md`).
  A volume of such a session that was already burned is refused the
  same way when the burn would burn its kept ISO again: with `--reburn`,
  or for a location where it has no verified disc (#1144, a
  `SPLIT_BURNED` refusal of `plan_burn`). A burned volume cannot be aborted, so the
  error says to stage its packs again with `lcsas stage --for-location
  <name>` (after `lcsas disc deprecate <label> <name>` when a disc of it
  is in service there, since that disc holds the packs at that
  location), and that `lcsas stage --clean --session <id>` removes the
  old ISOs. Where no location is named yet (`lcsas status`'s warning
  and the list of kept sessions `lcsas burn`
  prints without `--session`, and what `lcsas burn` and `lcsas stage`
  say of a session staged by rc7 or older, #1204), the text says
  `<location>`. A disc of such a volume burned after the split (from a
  receipt `catalog import-receipts` recorded, #1152) does not show the
  split either, and while it is in service a stage for its location
  stages nothing. So for each such disc in service the text says to
  deprecate it where it is
  (`lcsas disc deprecate <label> <its location>`, with
  `--disc-number N` when the volume has two discs in service there)
  and to stage that location again; with discs at several locations, it says to stage
  `--for-location <location>` once for each of them (#1159). A disc
  burned before the split shows it and gets no step. When the session
  also has a volume that was never burned, `stage --clean` refuses it,
  so the error says to run `lcsas session abort <id>` first: the abort
  deletes the never-burned volumes and removes all the session's ISOs
  (#1147).
  The hints that would name such a burn give this fix instead (#1147,
  #1150, #1155; each asks the burn plan, `plan_burn`, as `lcsas burn`
  does): the needs-re-burn lines of `lcsas status` and `lcsas catalog
  import-receipts` (`reburn_hint`), the lists of waiting and kept
  sessions `lcsas burn` prints without `--session`, the refusals of `lcsas stage --clean` and of
  `lcsas stage` while a session waits, plain `lcsas stage`'s warning
  that it leaves out the packs of a waiting session and its "No packs
  need staging" hint, `lcsas burn`'s refusal of a `--location` the
  volumes were not staged for, and `lcsas catalog import-receipts`'s
  refusal of a receipt whose ISO hash is not the staged one, which
  otherwise ends "Copy the ISO again, check it with sha256sum, and
  re-burn." (#1159, `reburn_plan`).
  When `lcsas burn` refuses that burn for another reason (a stage that
  did not finish, a volume `BURNING` with a disc recorded, a volume that
  may not be burned such as a `CONSOLIDATING` one, an ISO not on this
  computer), five of these hints give that refusal's fix: its message
  without "Nothing was burned.", then its hint (owner decision
  2026-12-12, O1 S4). They are the lists `lcsas burn` prints without
  `--session`, the refusal of
  `lcsas stage --clean` (which says "Re-burning the session is
  refused.", the fix, and "Or abort it (...)" unless the fix already
  names the abort, or a disc of the session is in service at the
  location its other volumes were staged for, #1318: then it names the
  receipts and says not to abort), the refusal of `lcsas stage` while a session
  waits, the needs-re-burn lines (`reburn_hint`; `consolidate
  --deprecate`'s refusal when the new volumes have no disc at a
  location yet asks the burn plan the same way), and `lcsas burn`'s
  refusal of a `--location` the volumes were not staged for. The others name the burn as before
  for any refusal but a split's (`BurnPlan.split_refused`; whether they
  should give any refusal's fix is an owner question): `lcsas stage`'s warning and "No packs need staging"
  hint, the "To try again:" of a failed replacement disc
  (`replacement_hint`), `catalog import-receipts`'s hash-mismatch
  sentence (`reburn_plan`), the texts for a session staged by
  rc7 or older (#1204: they name the location the burn needs), and
  `lcsas status`'s single-disc line. `lcsas status`'s "Burn them with:"
  list (owner, 2026-12-18) names no burn that `burn` refuses: it leaves
  out such a session and prints the refusal's fix, unless another
  line of `status` already gives it (a needs-re-burn line, or the INCOMPLETE and killed-stage warnings).
  `lcsas burn --dry-run` warns of the
  refusal and then names no burn ("[DRY RUN] Nothing was burned.");
  otherwise its "To burn:" command carries the `--reburn` and
  `--allow-other-location` it was given, and `--create-location` for a
  location not registered yet. `lcsas
  status` leaves such a session out of its "Burn them with:" list (its
  own warning gives the fix), and its single-disc line leaves out the
  burn when every kept session that holds those packs is refused.
  `lcsas status` (and
  `status --json`'s `staged_before_split`) also warns of every session
  not cleaned whose burned volumes' kept ISOs predate a split
  (the `SPLIT_BURNED` refusals of `burn_plans` at `<location>`).

**Steps:**

1. `lcsas --config <path> burn --session <id|latest> --location <name>`
   — dispatched to `cmd_burn_session`.
2. `--location <name>` — physical-location tag for the recorded disc. Unknown
   location names are **rejected** (typo guard) unless you also pass
   `--create-location`, or pre-register with `lcsas location add`
   (`resolve_location` in `cmd_burn_session`). Defaults to
   `config.default_location` when omitted.
3. `--create-location` — create the `--location` row if it does not yet exist.
4. `--device <path>` — override the optical device (else `config.optical_device`).
5. `--no-prompt` — do not pause between discs (scripted/cdemu runs). Without
   it, a multi-disc burn pauses before each disc to load a blank and after
   each to write the label.
6. `--reburn` — also burn the volumes that already have a verified disc at
   `--location`. Without it they are skipped (#814).
7. Internally: `orch.burn_session(session_ref=..., location=..., device=...,
   interactive=not --no-prompt, reburn=--reburn)` (`cmd_burn_session`,
   `BurnOrchestrator.burn_session`).

**Expected outcome:** Each volume in the session that has no verified disc
at the requested location is burned + verified + recorded as a disc there.
A volume that already has one is skipped unless `--reburn` (#814). Re-burns
(a volume already `VERIFIED`, here at another location or with `--reburn`)
skip the status transitions and record the disc at this location: a new
`volume_copies` row, its own disc number (schema v11, #969). At a location
that already has one in-service disc of the volume, that disc is the one
replaced and is marked deprecated; a destroyed or lost disc's row is kept
as it was (`BurnOrchestrator.burn_session`, `add_volume_copy`). Verify failures on re-burns emit `VERIFY_FAIL_REBURN`
events without rolling the volume backward (`BurnOrchestrator.burn_session`).

**Variant axes that apply:**

- **Media type** — inherited from the session; no override.
- **Multi-copy** — primary use case. Invoke once per location with the
  same `--session`.
- **Optical drive count** — `--device` lets multiple physical drives
  share work; one process per drive.
- **ECC** — already baked into the staged ISOs; nothing to do at burn time.
- **Storage stage** — produces discs.

**Test coverage:**

- `tests/unit/test_session_pipeline.py::TestBurnSession::test_burn_session_multi_location`
  — explicit multi-copy coverage.
- `tests/unit/test_session_pipeline.py::TestBurnSession::test_burn_session_latest`
  — `latest` resolution.
- `tests/unit/test_session_pipeline.py` covers verify-pass, verify-fail,
  receipt generation, session status updates, auto-location-creation.
- Gaps: no automated test of `--device` selection across multiple physical
  drives in parallel (would need fixtures with two fake `XorrisoRunner`
  instances).

**Source refs:** `build_parser()` (`burn` subparser) and `cmd_burn_session`
in `src/lcsas/cli/commands/burn.py` and `src/lcsas/cli/parser.py`; `BurnOrchestrator.burn_session` in
`src/lcsas/burn/orchestrator.py`; `resolve_session_id` /
`get_session_volumes` in `src/lcsas/db/sessions.py` (the `burn_sessions` and
`session_volumes` tables); `add_volume_copy` in
`src/lcsas/db/volume_copies.py`.

---

## `lcsas burn --dry-run` — plan + ISO build without burning

**Purpose:** Validate the plan and current device state without writing to
physical media. The session is chosen as for any `lcsas burn` invocation;
the dry-run prints the location the discs would be recorded at, the device
(and whether that path exists), each volume label with its status, size
and media type and whether it would be skipped, and the number of blank
discs of each media type the burn needs, with no I/O performed
(`_burn_dry_run`).

To preview the plan for a *new* set of unarchived packs before staging,
use `lcsas stage --dry-run` instead (next section).

**Prerequisites:**

- An existing session id.

**Steps:**

1. `lcsas --config <path> burn --session <id> --dry-run`
   (`cmd_burn_session`).

**Expected outcome:**

- Log lines like `[DRY RUN] Session <sid>: N volume(s)` followed by
  per-volume status. No catalog mutation, no device I/O.
- The dry run renders the burn plan the burn itself carries out
  (`plan_burn`): for every refusal of the burn it prints `WARNING:`, the
  refusal's fix and "A burn refuses this session.", then "[DRY RUN]
  Nothing was burned." with no "To burn:" command. It exits 0 either
  way (owner decision 2026-12-12). A burn it refuses needs no blank
  disc: "Blank discs needed: none", whatever the refusal (O1 S5).

**Variant axes that apply:**

- **Media type** — inherited from the staged session.
- **ECC** — not exercised in dry-run (no ISOs are mastered).
- **Storage stage** — none; planning only.

**Test coverage:**

- Argparse: `tests/unit/test_cli.py` covers `--dry-run` parsing.
- `tests/unit/test_burn_plan_characterization.py` pins the exact
  dry-run lines per scenario: a session burn refuses after a password
  split gets a `WARNING:` line with the fix and no "To burn:" command
  (#1155); otherwise "To burn:" carries `--allow-other-location` when
  it was given and `--create-location` when the location is new.
- `tests/unit/test_burn_plan_execution.py` pins that the dry run warns
  of exactly what the burn refuses with (a killed or incomplete stage, a
  `CONSOLIDATING` volume, a blank ISO path, a volume `BURNING` with a
  disc), and that `burn_session` refuses, before any catalog write, if
  and only if its burn plan does.

**Source refs:** `cmd_burn_session` (dry-run branch) in
`src/lcsas/cli/commands/burn.py`.

---

## `lcsas stage --dry-run` — plan-only (no side effects)

**Purpose:** Identical to Mode B of `burn --dry-run` but never tries to
burn. Use this on the catalog host to estimate volume counts before
committing to a full stage.

**Prerequisites:** Same as `lcsas stage`.

**Steps:**

1. `lcsas --config <path> stage --dry-run --media-type <type>` — handler
   `cmd_stage` returns immediately after `orch.stage(dry_run=True)`,
   skipping the result-logging block.

**Expected outcome:** Per-volume plan printed, then the free space the
real run needs in the staging area and what is free now (#965), no
session created, no staging directories, no catalog mutation. A dry run refuses (exit 1) where
the real run would refuse for password split drift or an unregistered
`--for-location`. When nothing needs staging it prints the same "No packs
need staging." as the real run and exits 0 like it; when the packs it
lacks wait on volumes staged earlier, it names them and exits 1, as the
real run does (#1221).

**Variant axes that apply:** Media type (all), repository filter (`--repo`),
location filter (`--for-location`). No ISO is produced.

**Test coverage:** `tests/unit/test_session_pipeline.py` exercises the
`stage(dry_run=True)` branch; argparse tested in `tests/unit/test_cli.py`.

**Source refs:** `cmd_stage` (dry-run branch) in `src/lcsas/cli/commands/stage.py`;
`BurnOrchestrator.stage` in `src/lcsas/burn/orchestrator.py`.

---

## `lcsas stage --for-location <name>` — delta burn for a specific location

**Purpose:** Stage only the packs that are **not yet present at a specific
physical location**, then burn them. The classic "Offsite_Safe is six
months out of date — catch it up" workflow. Note: in the CLI the flag is
`--for-location` on `stage`; the corresponding `lcsas burn --location`
tags the burned discs for that physical location but does not influence
pack selection (selection is fixed at stage time).

**Prerequisites:**

- The target location must be registered (`lcsas location add <name>`).
  `stage --for-location` refuses an unregistered name and lists the
  registered ones. At burn time, an unregistered `--location` is rejected
  unless you pass `--create-location` (`resolve_location` in
  `cmd_burn_session`).
- Catalog must reflect which packs already live at each location — this is
  populated by previous burns via `add_volume_copy` and by
  `lcsas catalog import-receipts` for split-machine burns.
- All other `stage`/`burn` prerequisites.

**Steps:**

1. `lcsas --config <path> stage --for-location <name>`, then
   `lcsas --config <path> burn --session <id> --location <name>`.
2. Internally: `_gather_packs_for_staging(for_location=<name>)` calls
   `get_unarchived_or_missing_at_location` which returns the union of
   `unarchived` and `archived-but-not-at-this-location` packs
   (`BurnOrchestrator._gather_packs_for_staging`).  Packs already on a
   never-burned (`STAGING`/`BURNING`) volume staged **for this same
   location** are left out, so staging again before the receipts of a
   split-machine burn are imported does not master the same data twice
   (#642).  A volume whose disc failed verification (`VERIFY_FAIL`
   event) holds its packs back too while its ISO is in the staging area:
   burn it again with `lcsas burn --session <id> --location <name>`,
   which `stage` names when it finds nothing else to stage (#1216).
   Once the ISO is gone, the next stage takes its packs.  `lcsas session
   abort <id>` releases the packs of any waiting volume, and `lcsas
   catalog reconcile --fix` those of one whose ISO is gone.
3. Bin-pack, stage, ISO, ECC, burn — same as the normal pipeline.  Each
   new volume records `<name>` as its location (`volumes.location`, the
   location it was staged for; the configured default when
   `--for-location` is not given).  `lcsas status` shows the locations
   of a volume's in-service discs, or `(for <name>)` while it is not
   yet burned (#643).
4. **Volumes staged by v1.0.0-rc7 or older (#1204).** Up to rc7 every
   staged volume recorded the configured default, `--for-location` or
   not, and the location named was kept nowhere. A volume of such a
   stage that still waits for its first disc is found by the form of its
   timestamps (`STAGED_FOR_UNKNOWN_SQL` in `src/lcsas/db/first_disc.py`:
   the volume and its burn session both have SQLite's
   `CURRENT_TIMESTAMP` text, which no release since rc8 writes, #730).
   Its location is not known, and nothing is guessed:
   - `lcsas status` shows `(for a location not known)` and a warning
     naming `lcsas burn --session ID --location <location>`; in `--json`
     its `staged_for` is null and it is listed in `staged_for_unknown`.
   - `lcsas burn` without `--location` refuses it, naming the step
     `status` names (`staged_for_unknown_burn_refusal`): the location
     when it waits, else the split's fix, the disc to record, the abort
     or the reconcile.  With `--location` it records the discs there
     (a session staged before a split is still refused by #1150; one
     with a disc burned but not recorded is burned as for any volume),
     as does a receipt (`catalog import-receipts`) or
     `verify --disc --location`: the location
     check of #669/#1090 (`staged_elsewhere`) has nothing to compare,
     also for such a volume `BURNED` with no verified disc yet.
   - It holds no packs back for any location
     (`get_unarchived_or_missing_at_location`), not even the one it
     records, and `lcsas stage --for-location` and `--collection` refuse
     while such a volume holds packs the stage would take
     (`BurnOrchestrator._refuse_staged_for_unknown`, a dry run too),
     since staging them for the location they are for masters a second
     set of discs. There is no override. The refusal names the step
     `lcsas status` names for each volume, told apart in the order
     status uses (`_staged_for_unknown_cases` in
     `src/lcsas/burn/next_step.py`): a disc was burned but is not
     recorded (`verify --disc --location`, or its receipt); its stage
     did not finish (`session abort`); its ISO is gone (its receipts,
     else `catalog reconcile --fix`); else it waits (burn it with
     `--location <location>`, its receipts, or, only when no disc of
     it was burned, `session abort`). A session `burn` refuses because
     it was staged before a password split gets the split's fix instead
     (#1150), and so does `status`.
   - Every text names the location the volumes record: right when the
     session was staged without `--for-location`.

**Expected outcome:** New volumes containing only the packs that needed to
land at the target location. Packs already on disc elsewhere become
candidates for **re-burns** on identical volumes if the planner ends up
including them on a fresh volume — the orchestrator handles this case
transparently (re-burning a `VERIFIED` volume only adds a new
`volume_copies` row; see "Re-burn" semantics in
`BurnOrchestrator.burn_session`).

**Variant axes that apply:**

- **Multi-copy** — primary use case.
- **Media type** — all.
- **Multi-repository** — combine `--for-location` with `--repo` to restrict
  further (`BurnOrchestrator._gather_packs_for_staging`). See also
  [`docs/workflows/repositories.md`](repositories.md).

**Test coverage:**

- `tests/unit/test_session_pipeline.py` —
  `test_stage_for_location_*`.
- `tests/unit/test_location_queries.py` —
  `get_unarchived_or_missing_at_location` logic.
- `tests/unit/test_rc7_staged_for_1204.py` — a session staged by
  v1.0.0-rc7 or older after an upgrade: `status`, `burn` and
  `stage --for-location` (#1204).
- `tests/unit/test_stage_full_copy_1292.py` — a stage for one location and
  one repository, and which snapshots its discs carry (#1292).
- Gaps: no test exercises a multi-location plan where the same volume
  appears as a re-burn on one location and a fresh burn on another in the
  same session.

**Source refs:** `cmd_stage` (`--for-location`) and `cmd_burn_session`
(`--location`) in `src/lcsas/cli/commands/burn.py` and `src/lcsas/cli/commands/stage.py`; `BurnOrchestrator.stage` and
`BurnOrchestrator._gather_packs_for_staging` in
`src/lcsas/burn/orchestrator.py`; `get_unarchived_or_missing_at_location`
in `src/lcsas/db/queries.py`.

---

## Per-media-type variants

Media is selected by `--media-type <NAME>` (or `default_media_type` in config).
The CLI maps the flag string to `MediaType[name]` and rejects unknown values
with a list of valid types (`cmd_stage` / `cmd_burn_session`). All values
come from the `MediaType` enum in `src/lcsas/config/media.py`.

The orchestrator's media handling rules:

- **The same files on every media type** — a test disc carries what a
  production disc carries (`src/lcsas/staging/data_disc_contents.py`).
- **Label suffix** — `MediaType.label_name` (`src/lcsas/config/media.py`)
  is what appears in the disc label. It defaults to the enum member name.
- **Bin-pack capacity** — `usable_bytes` is `capacity_bytes × (100 −
  ecc_overhead_pct) / 100` (`MediaType.usable_bytes`).
- **Hard reject on oversize packs** — A pack larger than `usable_bytes`
  less the metadata reserve raises `ValueError` from the planner before
  any side effects (`plan_volumes` in `src/lcsas/burn/planning.py`).
- **Hard reject on oversized metadata** — When the measured disc
  metadata leaves no room for the smallest pack, `stage()` raises
  `DiscMetadataTooLargeError` before any side effects (#811).
- **Hard reject on oversized ISO** — Post-ECC ISO larger than
  `capacity_bytes` aborts the burn with a clear error
  (`BurnOrchestrator._stage_single_volume`).

### Production media

| Media   | `capacity_bytes` | `ecc_overhead_pct` | `usable_bytes` | ECC step | Notes |
|---------|------------------|--------------------|----------------|----------|-------|
| `CD700`    | 737,280,000       | 15 | ~626.7 MB | RS03 augment | 80-min CD-R. Bounded collections and realistic-size testing only — the disc catalog grows with the archive and eventually will not fit; CD-R dye also rots far sooner than BD-R HTL or M-Disc. |
| `BD25`     | 25,025,314,816    | 15 | ~21.27 GB | RS03 augment | Single-layer BD-R. |
| `BD50`     | 50,050,629,632    | 15 | ~42.54 GB | RS03 augment | Dual-layer BD-R. |
| `BDXL100`  | 100,103,356,416   | 15 | ~85.09 GB | RS03 augment | Triple-layer BDXL. |
| `MDISC25`  | 25,025,314,816    | 15 | ~21.27 GB | RS03 augment | Same geometry as `BD25`; longevity-rated. |
| `MDISC50`  | 50,050,629,632    | 15 | ~42.54 GB | RS03 augment | Same geometry as `BD50`; longevity-rated. |
| `MDISC100` | 100,103,356,416   | 15 | ~85.09 GB | RS03 augment | Same geometry as `BDXL100`; longevity-rated. |

Every production capacity above is a rung on dvdisaster's RS03 medium ladder
(`RS03_MEDIUM_LADDER_BYTES`, the nominal capacities). Media types must not be
added off the ladder: an off-rung capacity pads up to the next rung, burning a
disc mostly full of padding. dvdisaster's own medium sizes
(`RS03_MEDIUM_SECTORS`) are a little smaller: a BD image is 24,219,924,480
bytes, because dvdisaster uses the BD-R size with defect management. Same-capacity media types (M-Disc vs BD-R) must also differ in the enum's
`family` field, or `Enum` collapses them into aliases.

### Test media

| Media        | `capacity_bytes` | `ecc_overhead_pct` | ECC step | Source bundle | Notes |
|--------------|------------------|--------------------|----------|---------------|-------|
| `TEST_TINY`  | 2,097,152        | 0  | Skipped (implicit — `ecc_overhead_pct == 0`) | **Skipped** (`is_test`) | 2 MB; canonical test media — fastest unit tests, multi-volume pipeline smoke tests, blind-restore acceptance. |
| `TEST_SMALL` | 4,194,304        | 0  | Skipped (implicit — `ecc_overhead_pct == 0`) | **Skipped** (`is_test`) | 4 MB; beside `TEST_TINY` in the tests that stage one collection on two disc sizes (`media_types`, #1312). |

### ECC behaviour, explicitly

The DVDisaster step is **always applied** to production media (any
`MediaType` whose `ecc_overhead_pct > 0`). There is no flag
to bypass it — production archives without ECC cannot survive a single
read error and were judged a vestigial misfeature (see GH-36).

`dvdisaster -mRS03 -c` is run on the unfinished ISO itself, with no copy
(`SubprocessDVDisasterRunner.augment_iso`). dvdisaster is required to
stage production media: the stage, burn, session and consolidate
commands always use it, and the stage's tool pre-flight refuses a missing
or too-old dvdisaster (#731). The in-house `lcsas-ecc` binary can also
write a bidirectionally dvdisaster-compatible RS03 image
(`lcsas-ecc augment`, FMT-01), but no command stages with it (#1098). See
[`docs/DVDISASTER_RS03_FORMAT.md`](../DVDISASTER_RS03_FORMAT.md) for the
on-disc RS03 layout. No `-n` is passed (BURN-07): RS03
augmented images cannot take a redundancy setting — dvdisaster pads the
image to the smallest medium (CD → DVD → DVD9 → BD25 → BD50 →
BDXL100) that leaves it at least 8 parity roots, and the padding *is*
the error correction (its share of the size of the data is logged per
volume after augmentation).
dvdisaster 0.79.10 does take `--debug -n <sectors>` to force a medium
size, but `lcsas-ecc augment` has no such option, and dvdisaster warns
that a forced size can make a damaged image harder to recover; so
LCSAS pads the ISO instead (#732, above). The `[defaults]
ecc_redundancy_pct` config key is ignored, and the staging disk-space pre-flight
budgets the augmented size per volume, after any #732 padding
(`rs03_staged_image_bytes`, which follows dvdisaster's own rule).

Test media (`TEST_TINY`, `ecc_overhead_pct == 0`) is **implicitly
skipped**: `_stage_single_volume` only
invokes `DVDisasterRunner.augment_iso` when
`media_type.ecc_overhead_pct > 0`. RS03 has a minimum image size that
the 1 MB test ISO cannot meet, so the implicit skip prevents test runs
from hitting a `dvdisaster` failure.

### Per-media test coverage gaps

| Media       | Has dedicated test? | Notes |
|-------------|---------------------|-------|
| `BD25`      | No automated unit test exercises this path with media-specific assertions. Indirectly covered via shared orchestrator tests that use generic capacity. |
| `BD50`      | No automated coverage. |
| `BDXL100`   | No automated coverage. |
| `MDISC25`   | No automated coverage. |
| `MDISC100`  | No automated coverage. |
| `TEST_TINY` | Heavy coverage in `test_session_pipeline.py` (including multi-volume, multi-repository), `test_burn_orchestrator.py`, `test_staging.py`, `test_binpack.py`, `test_config.py`; end-to-end coverage via `tests/integration/test_disc_only_restore.py`. |

---

## Session lifecycle and resuming an interrupted burn

Session statuses. The catalog stores only `STAGED` (`create_session`) and
`CLEANED` (`update_session_status`). The other two are worked out from the
session's volumes each time a session is read (`src/lcsas/db/sessions.py`,
#1216), so an imported receipt, a second burn or a `catalog rebuild`
changes the word by itself. A `PARTIAL` or `COMPLETE` that v1.0.0-rc17 or
older stored counts as `STAGED`.

- **`STAGED`** — no volume of it was burned yet, and no disc of one
  failed.
- **`COMPLETE`** — every volume of it was burned (none is `STAGING` or
  `BURNING`). A later burn at a second location that fails does not
  change it: `lcsas status` lists that failure as "needs re-burn".
- **`PARTIAL`** — a volume of it was never burned, and another one was, or
  a disc of one of those failed its check. `lcsas status` names each such
  volume with its step; the session itself gets no line.
- **`CLEANED`** — `clean_session` removed ISOs and the staging directory
  (`SessionCleaner.clean_session`).

Volume statuses (set by the `VolumeLifecycle` events in
`src/lcsas/db/lifecycle.py`):

- **`STAGING`** — set by `create_volume` during `_stage_single_volume`.
  Also where a never-burned volume falls back if its burn fails its
  post-burn verification or raises (`BurnOrchestrator._stage_single_volume`,
  `BurnOrchestrator.burn_session`, #483).
- **`BURNING`** — set on a `STAGING` volume immediately before `xorriso
  burn_iso`. A burn killed outright (power loss, `kill -9`) leaves the
  volume here. The next `lcsas burn --session` puts a BURNING volume with
  no disc recorded back to the status it had before that burn (`STAGING`,
  or `BURNED` when an older LCSAS moved a `BURNED` volume to `BURNING`)
  and burns it, and it checks this before it asks for a blank disc (#668,
  #810). A burn that is refused (for any reason in its burn plan) puts
  nothing back: the next burn that is not refused does (O1 S4).
- **`BURNED`** — a disc of the volume exists, but no verified disc is
  recorded: a catalog rebuilt from discs records the newest discs like
  this (no disc record), and `catalog import-receipts` records a disc
  burned with `burn-iso --no-verify` like this. `burn --session` burns a `BURNED` volume without
  changing its status: a disc that passes makes it `VERIFIED`; a failed or
  interrupted burn leaves it `BURNED`. A `BURNED` volume never goes back
  to `STAGING` (#810).
- **`VERIFIED`** — burn + verify passed; volume is closed via `mark_closed`
  (`BurnOrchestrator.burn_session`).
- **`DEPRECATED`** / **`DESTROYED`** — not reached by the burn pipeline;
  set by retention/consolidate workflows.

### Resuming an interrupted burn

The pipeline is interrupt-safe in three places:

1. **Inside `stage()`** — if the process dies after some volumes are
   staged, those volumes stay in `STAGING` with their finished ISOs in
   the staging area. The volume being built when it died is rolled back
   on Ctrl-C or any error. If no volume of the session was finished, the
   burn session and its staging directory are removed too; otherwise the
   error names the volumes the session keeps (#753). If the process was
   killed outright, that volume stays
   behind with an empty ISO hash, and `lcsas status` lists it as
   INCOMPLETE (#665). A second `lcsas stage` does **not** pick the packs
   of a volume whose finished ISO is waiting; it names the waiting
   session and stages only the other packs (#672). If every unarchived
   pack is waiting, it stops with "No packs need staging", names the
   session and exits 1. There is no "resume this session" command. Either burn the
   waiting volumes with `lcsas burn --session <id>`, or discard the
   session with `lcsas session abort <id>` (`cmd_session_abort`,
   `SessionCleaner.abort_session`) and stage again. An INCOMPLETE
   volume must always be discarded this way, and so must a session whose
   stage was killed hard (no `session.json`, #862): `stage` then names
   it as a session whose stage did not finish and gives only the abort
   step, as `status` does (#968). While a stage runs, `status` from
   another terminal says "A stage is running" (it sees the stage hold
   the catalog lock) instead of calling its volumes INCOMPLETE.
2. **Inside `burn_session()` between volumes** — if volume 3 of 5 fails,
   volumes 1-2 are `VERIFIED`, volume 3 is back to `STAGING`, volumes 4-5
   are still `STAGING`, session is `PARTIAL`. **Resume** by re-running
   `lcsas burn --session <id> --location <name>`. It skips every volume
   that already has a verified disc at that location (here volumes 1-2;
   the log names each) and burns only 3-5 (#814). When all of them pass,
   the session is `COMPLETE`. Until then `stage` does not take the
   packs of volume 3 (a second volume of the same data, #1216): it says
   which disc failed and names this burn. To give the volume up instead,
   run `lcsas session abort <id>` (refused while another volume of the
   session has a disc in service at that location, see below) and stage
   again. If every volume already has a verified disc
   there, it burns nothing and says so. To burn a volume there again
   anyway (to replace a disc), add `--reburn`. The catalog keeps one disc
   record per volume and location, so the new disc's burn date and
   verification replace the old record; no second disc is recorded at
   that location. A different `--location` is a new disc record (the
   multi-copy flow), and nothing is skipped there until it has discs.
3. **Inside a single volume's burn** — if `xorriso burn_iso` or
   `verify_disc` raises, or the owner presses Ctrl-C, a never-burned
   volume transitions back to `STAGING` (a `BURNED` one stays `BURNED`)
   and the exception propagates (`BurnOrchestrator.burn_session`, #668,
   #810). The
   ISO file is **not** deleted unless verify passed
   (`BurnOrchestrator.burn_session`), so re-running
   `lcsas burn --session <id>` will retry that volume with the same ISO.

### Listing and inspecting sessions

`lcsas session list [--status <STAGED|PARTIAL|COMPLETE|CLEANED>]`
(`cmd_session_list`) prints the session table — useful to find a session id
to resume against. To discard a never-burned session entirely (deleting its
volumes and returning their packs to the unarchived pool), use
`lcsas session abort [<id|latest>]` (`cmd_session_abort`); the aborted
burn session is recorded as `CLEANED`. It first runs the checks that
would refuse it, then names the session, the volumes it deletes (those
never burned) with their status, and the volumes a consolidation session
returns to `VERIFIED`, and asks for `yes` (#1096): a disc burned from
one of its ISO images on another computer could no longer be recorded.
`lcsas session abort <id> --dry-run` runs the same checks and says what
the abort would delete (volumes, their pack counts, ISO images, staging
folder) and return to `VERIFIED`, then deletes nothing and asks nothing.
Without a terminal it needs `--yes`, and `--yes` needs the session ID
(not `latest`, which may be a session being burned). A session with no volume left
that was never burned has nothing to abort: the command cleans it, as
`stage --clean` would, and says "Cleaned session <id>" (#968).

A half-burned session is not aborted without a flag (#1318). When a
volume of the session has a disc in service at the location the
never-burned volumes were staged for, that disc lists the backups the
session staged and names the never-burned volumes for some of their
packs. With those volumes deleted, a restore of those backups from that
location's discs fails with every restore tier, until a later stage for
the location is burned. So `session abort` (the session, `--volume`,
`--dry-run`) refuses with "Not deleting <labels>: staged for <location>
in burn session <id> together with <labels>, which has a disc in service
there. ...", and `catalog reconcile` keeps such a ghost and exits 1
(`half_burned`, `half_burned_refusal` in `src/lcsas/burn/clean.py`).
The refusal says to burn the volume if its ISO is still there, or to
import the receipt of a disc burned on another computer. Only when it
cannot be burned any more: `--allow-incomplete-location` on the same
command deletes it, and the owner then stages what the location lacks
(`lcsas stage --collection NAME --partial`, or `--for-location`) and
burns that volume at once. That stage takes the packs only after the
volume is deleted: until then they count as on their way to the location
(#642). A disc of the sibling that is out of service, or kept at another
location, does not hold the volume. Whenever a deleted volume has a
burned sibling, the warning before the deletion says that the backups
needing its packs cannot be restored from those discs by any restore
tier until a later stage is burned (it named tiers 2 and 2b only).

No hint names an abort that is refused. The fix of a session staged
before a password split is the abort: for a half-burned session it names
`lcsas session abort <id> --allow-incomplete-location` and says why
(`abort_flag`, `ABORT_FLAG_WHY` in `src/lcsas/burn/next_step.py`). When
`burn` refuses the session (a split, an unfinished stage), the abort's
refusal does not name the burn: it names `lcsas burn --session <id>
--dry-run`, the receipts, then the flag. The lines of `stage` that offer
"burn it, or `lcsas session abort <id>`" for waiting sessions add "Burn
<id>, do not abort it" for a half-burned one (`_no_abort_note`).

### Cleaning a session

`lcsas stage --clean --session <id|latest>` deletes the staged ISOs and
the staging directory, marks the session `CLEANED` and prints its id
(`cmd_stage`, `SessionCleaner.clean_session`). `lcsas burn --session
<id> --dry-run` of a cleaned session marks each volume a real burn would
stop on because its ISO is gone (#968). `stage --clean` refuses a session
with a volume that has no verified disc. The refusal names the burn,
then the receipts ("if its discs were burned on another computer, import
their receipts", #1318: a server with no drive can follow no other step),
then, only for a session none of whose discs was burned, the abort: `lcsas
session abort <id>` deletes such volumes and returns their packs to the
unarchived pool; it asks first (#1096); add `--dry-run` to see what it would
delete. When a disc of the session is in service at the location the
volumes were staged for, the refusal does not offer the abort (above). `stage --clean --force` did the same without asking; it was removed
(#1208) and now fails, naming `lcsas session abort`. Volumes that already reached `VERIFIED` keep their catalog
rows; the disc remains the source of truth. On a consolidation session,
`lcsas session abort` also returns the source volumes from `CONSOLIDATING`
to `VERIFIED` (#817); `--clean` leaves them `CONSOLIDATING` for
`lcsas consolidate --deprecate`.

A volume that was burned but has no disc recorded is never deleted, by a
clean or an abort. A catalog rebuilt from discs records the newest discs like this
(`BURNED`, no disc). A `STAGING` volume counts too when its events record a
good disc (a passed disc check at a location, a passed burn receipt, a disc
move), and so does a `STAGING` or `BURNING` volume whose last burn, by an
LCSAS older than rc10, started from `BURNED`: its status note "Status
changed: BURNED → BURNING" is its only record of the disc (#904). Any
other status note out of `BURNED` or `VERIFIED`, however old, counts too
(#912): rc1 to rc9 set a `BURNED` volume back to `STAGING` when its burn
failed, and rc8 and rc9 did so when they imported a failing burn receipt
for it. Such a volume is kept even if its only disc failed verification;
if no good disc of it exists, burn it again (`lcsas burn` makes a new disc
of a `STAGING` volume, and resets a `BURNING` one first). Then `stage --clean` and `session abort`
refuse the whole burn session, name the volume, and delete nothing. Record
each disc first with `lcsas verify <label> --disc --location <where it is
kept>` (or import its burn receipt), then run the command again.

A `STAGING` volume that a catalog rebuild brought in with no record of
whether it was burned is refused the same way (#758): a disc of it may
exist. Record its disc, or, if you are sure none was burned, run
`lcsas session abort <id> --never-burned`.

---

## Variant-axis matrix

| Axis | `stage` | `burn --session` | `burn --dry-run` | `stage --for-location` |
|------|---------|------------------|------------------|------------------------|
| Media type | All supported | Inherited from session | Inherited from session | All |
| Multi-repository | `--repo` filter; per-repo metadata injection | n/a (session already includes repo selection) | n/a (no-op) | `--repo` + `--for-location` combined |
| OS | Linux | Linux | Linux | Linux |
| Optical drive count | n/a (no burn) | 1 (`--device`) | n/a | n/a (stage only) |
| Multi-copy | n/a | **Primary mechanism** — call once per location with same `--session` | n/a | Stage once; burn per location |
| ECC | Always on for production media; implicit skip for TEST_* | Already baked into staged ISOs | n/a (no-op) | Always on for production media; implicit skip for TEST_* |
| Storage stage | Staging area only | Staging area → discs | None | Staging area only |

---

## Test coverage summary

Primary unit tests for this pipeline:

- `tests/unit/test_binpack.py` — FFD correctness, oversize-item handling,
  capacity edge cases, multi-volume layout (1 reference to `TEST_TINY`).
- `tests/unit/test_sets_kept_together_1302.py` — each repository's packs
  on few volumes, never at the cost of a disc.
- `tests/unit/test_burn_orchestrator.py` — one-volume `stage()`,
  oversize-pack rejection, post-burn verify, burn failure rollback,
  key-split drift, and the operator burn protocol.
- `tests/unit/test_stage_unreadable_mirror.py` and
  `tests/integration/test_stage_unreadable_mirror.py` — Q6: the refusal
  for an active repository's unreadable mirror, the retired-repository
  exemption, a never-backed-up repository, and every active repository's
  metadata on a disc that holds none of its packs.
- `tests/unit/test_session_pipeline.py` — the broadest coverage: stage
  (single & multi-volume, multi-repository, `for_location`,
  pack ID filter, implicit ECC skip on TEST_TINY), burn_session (happy path, latest resolution,
  multi-location, verify-pass/fail event recording, receipt JSON shape,
  session status transitions, ISO cleanup), clean_session, repeated
  re-burn semantics (12+ references to `TEST_TINY`).
- `tests/unit/test_staging.py` — `StagingBuilder.stage_packs` hardlink +
  copy fallback paths, missing-pack detection, partial-stage retry, hash
  verification of staged packs.
- `tests/unit/test_xorriso.py` — `SubprocessXorrisoRunner` command
  construction and error translation.
- `tests/unit/test_dvdisaster.py` — `SubprocessDVDisasterRunner` command
  construction and atomic-replace semantics.
- `tests/unit/test_db_sessions.py` — `burn_sessions` and `session_volumes` CRUD.
- `tests/unit/test_db_volume_copies.py` — multi-location disc tracking.
- `tests/unit/test_db_volume_events.py` — `VERIFY_PASS` / `VERIFY_FAIL`
  audit trail.
- `tests/unit/test_parser_staging_labels.py` — disc label generation.
- `tests/integration/test_disc_only_restore.py` — real `xorriso` +
  `dvdisaster` + restore round-trip on `TEST_TINY`.

### Coverage gaps

1. **BD25 / BD50 / BDXL100 / MDISC25 / MDISC100** — no test asserts the
   media-specific capacity is honoured; coverage is implicit via the
   generic `usable_bytes` math.
2. **`stage --dry-run` exact log lines** — the dry-run branch returns the
   sentinel `StageResult` but no CLI-level test captures the human-facing
   output.
3. **Cross-drive parallel burn** — no test fixture instantiates two
   `XorrisoRunner` fakes binding to different `/dev/srN` paths.
4. **Re-stage of a `PARTIAL` session** — no test asserts the "discard then
   re-stage" fix is correct when the partial session contains
   already-`VERIFIED` volumes.
5. **Test media + real DVDisaster** — `TEST_TINY` carries
   `ecc_overhead_pct == 0`, which the orchestrator interprets as
   "implicitly skip ECC", so `dvdisaster` is never invoked for it.
   Production media always invoke `dvdisaster`; there is no longer a
   bypass flag.

### Consolidated source refs

Refs are by symbol name (line numbers drift); grep the file for the symbol.

| Concern | File | Symbol |
|---------|------|--------|
| Argparse: `stage` / `burn` / `session list` subparsers | `src/lcsas/cli/parser.py` | `build_parser()` |
| Handler: `cmd_stage` | `src/lcsas/cli/commands/stage.py` | `cmd_stage` |
| Handler: `cmd_burn_session` | `src/lcsas/cli/commands/burn.py` | `cmd_burn_session` |
| Handler: `cmd_burn_iso` | `src/lcsas/cli/commands/burn.py` | `cmd_burn_iso` |
| Handler: `session list` / `session abort` | `src/lcsas/cli/commands/session.py` | `cmd_session_list` / `cmd_session_abort` |
| Dispatch: `burn` → `cmd_burn_session` | `src/lcsas/cli/commands/burn.py` | `args.command == "burn"` branch |
| `BurnOrchestrator._stage_single_volume` | `src/lcsas/burn/orchestrator.py` | `_stage_single_volume` |
| `BurnOrchestrator.stage` | `src/lcsas/burn/orchestrator.py` | `stage` |
| `BurnOrchestrator.burn_session` | `src/lcsas/burn/orchestrator.py` | `burn_session` |
| `SessionCleaner.clean_session` | `src/lcsas/burn/clean.py` | `clean_session` |
| `BurnOrchestrator._gather_packs_for_staging` | `src/lcsas/burn/orchestrator.py` | `_gather_packs_for_staging` |
| Planning: metadata reserve, bin-packing, minimum fill | `src/lcsas/burn/planning.py` | `metadata_reserve` / `plan_volumes` |
| Tool version check (injected, #731) | `src/lcsas/burn/tool_versions.py` | `check_tool_versions` |
| Disc check after a burn (shared with `burn-iso` and `verify`) | `src/lcsas/burn/disc_check.py` | `check_disc` |
| Burn receipt: shape, file, reading | `src/lcsas/burn/receipt.py` | `BurnReceipt` / `read_receipt` |
| `fill_volumes` / `estimate_volumes_needed` | `src/lcsas/binpack/algorithm.py` | `fill_volumes` |
| `StagingBuilder` | `src/lcsas/staging/builder.py` | `StagingBuilder` |
| `HolographicInjector.inject_metadata` / `inject_catalog` | `src/lcsas/staging/metadata.py` | `HolographicInjector` |
| `SubprocessXorrisoRunner.create_iso` / `burn_iso` / `verify_disc` | `src/lcsas/iso/xorriso.py` | `SubprocessXorrisoRunner` |
| `SubprocessDVDisasterRunner.augment_iso` | `src/lcsas/ecc/dvdisaster.py` | `augment_iso` |
| `MediaType` enum / `usable_bytes` | `src/lcsas/config/media.py` | `MediaType` |
| Re-burn (`VERIFIED`) + ISO cleanup | `src/lcsas/burn/orchestrator.py` | `burn_session` |
| PARTIAL/COMPLETE of a burn session | `src/lcsas/db/sessions.py` | `get_session` / `list_sessions` |
| Session tables `burn_sessions` / `session_volumes` | `src/lcsas/db/sessions.py`, `src/lcsas/db/schema.py` | `create_session` / `CREATE TABLE` |
