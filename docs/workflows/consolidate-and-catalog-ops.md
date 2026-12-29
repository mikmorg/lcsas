# Consolidate & Catalog Operations Workflows

This document covers the long-running maintenance workflows that keep an
LCSAS archive healthy across years (or decades) of operation.  The burn
pipeline is responsible for getting data *onto* discs; these workflows
are responsible for keeping that on-disc fleet coherent with the
catalog, reducing slot count as data is pruned, and walking volumes
through their controlled path to deprecation and destruction.

## The maintenance lifecycle

A healthy LCSAS archive evolves through three overlapping phases:

1. **Growth.**  New snapshots add new packs.  `lcsas scan` registers
   them; `lcsas burn` packs them onto fresh volumes.  At first the
   archive grows essentially monotonically — every disc is at or near
   capacity, every pack is referenced by an unpruned snapshot.
2. **Erosion.**  Old snapshots expire, `rustic prune` removes their
   pack files from the mirror, and the catalog marks those packs
   `is_pruned=1`.  Over months and years discs become "swiss cheese":
   they still occupy a slot but only a small fraction of their bytes
   are still live data.  `consolidate` is the response — it migrates
   the surviving packs onto a smaller number of fresh volumes so the
   sparsely-populated originals can be deprecated.
3. **Deprecation.**  Each volume walks through a strict status
   ladder.  `STAGING → BURNING → BURNED → VERIFIED → DEPRECATED`
   (the status graph `_TRANSITIONS` in
   `src/lcsas/db/lifecycle.py`, written only through `VolumeLifecycle` events).  Each step is its own catalog
   transition with its own audit-trail entry in `volume_events`;
   nothing is implicit.  In a multi-copy archive, a volume's disc can
   be DEPRECATED at one location while its disc at another is still
   ACTIVE (the `volume_copies.status` column tracks per-location lifecycle —
   `src/lcsas/db/schema.py`).

Catalog integrity is the connective tissue.  The disc catalog
design (`src/lcsas/staging/metadata.py`) means every disc carries a
full copy of the catalog as of its burn, so the master catalog can always be
rebuilt from any reasonably recent set of discs (`lcsas catalog rebuild`).
`lcsas catalog reconcile` reports catalog/physical-state drift (ghost
volumes that were never burned; durable volumes with no ACTIVE disc),
and periodic `lcsas catalog validate` against random discs detects
silent rot — pack files lost to media decay, content that no longer
hashes to its filename (`--content`), or catalog entries that have
drifted out of sync.

A repository keeps one catalog ID for its life, because that ID is on
every disc (`metadata/<repo_id>/`, `packs.repo_id` in the disc catalog).
So the catalog never forgets a repository whose packs are on burned
volumes (#962): `lcsas repo remove` refuses it, with or without
`--with-packs`, and `lcsas repo retire` is the verb for one whose mirror is
gone for good: it keeps every pack, snapshot and `volume_packs` row, so
consolidation and `volume impact` still see them. `lcsas repo add` of a
retired repository's mirror offers `lcsas repo activate` instead of
minting a second ID that would burn every pack again. See
[repositories.md](repositories.md#remove-a-repository-lcsas-repo-remove).

The broader system design lives in [`docs/architecture.md`](../architecture.md).

## Table of contents

1. [`lcsas consolidate` (dry-run / plan)](#lcsas-consolidate-dry-run--plan)
2. [`lcsas consolidate --execute`](#lcsas-consolidate---execute)
3. [`lcsas consolidate --deprecate`](#lcsas-consolidate---deprecate)
4. [`lcsas catalog validate`](#lcsas-catalog-validate)
5. [`lcsas catalog reconcile`](#lcsas-catalog-reconcile)
6. [`lcsas catalog rebuild`](#lcsas-catalog-rebuild)
7. [`lcsas volume impact`](#lcsas-volume-impact)
8. [Volume lifecycle state transitions](#volume-lifecycle-state-transitions)
9. [Audit trail: `volume_events`](#audit-trail-volume_events)

---

## `lcsas consolidate` (dry-run / plan)

**Purpose:**  Preview the FFD repack of one or more eroded source
volumes — show how many fresh target volumes their surviving (non-pruned)
packs will require, without touching any state.

**Prerequisites:**
- Master catalog reachable (`--catalog` / config `db_path`).
- Source volumes exist in the catalog and contain packs.
- Pack rows for sources have `is_pruned` correctly set by a prior
  `lcsas scan` or pack-pruning workflow (pruned packs are *excluded*
  from the consolidation plan — `tests/unit/test_consolidate.py:46-62`).

**Steps:**
1. Parse `volume_ids` (positional labels or IDs) or `--all`, and
   `--media-type` (default: the config's `media_type`; `MDISC100` with
   no config, #1009) from the CLI (`build_parser()`).
   Exactly one of labels and `--all` is given. `--all` (#1097) takes
   every `VERIFIED` volume, oldest first, to re-burn the whole archive
   onto fresh discs; it leaves out, and names, every volume holding a
   pack of a retired repository, which a stage never burns again
   (#1020). With `--deprecate`, `--all` takes every `CONSOLIDATING`
   volume instead. The next-step lines then say `--all`, not every label
   (`_all_volume_ids` in `src/lcsas/cli/commands/consolidate.py`).
   `--collection NAME` (#1302) takes the location and the media type
   from the collection (the largest type of a `media_types` list), and
   is refused beside `--location` or `--media-type`. With it, `--all`
   takes only the volumes whose discs in service are all at that
   location and names the ones that also have a disc elsewhere
   (`_all_volume_ids_at`); with `--deprecate`, the `CONSOLIDATING`
   volumes that were staged again for that location
   (`sources_consolidated_for` in `src/lcsas/consolidate/merger.py`). A
   volume named by its label must have a disc in service there.
2. Open a locked catalog connection and ensure schema is current
   (`cmd_consolidate`).
3. Resolve `--media-type` to a `MediaType`; reject unknown names
   with the list of valid types (`cmd_consolidate`).
4. Construct `VolumeMerger` with the configured metadata reserve
   (default 100 MiB — `cmd_consolidate`,
   `src/lcsas/consolidate/merger.py`).
5. Call `merger.plan_consolidation(volume_ids, media_type)`
   (`cmd_consolidate`).  Internally:
   1. Validate every source volume exists; collect labels
      (`src/lcsas/consolidate/merger.py`).
   2. Pull active (non-pruned) packs from those volumes via
      `get_packs_on_volumes` — a `DISTINCT` join across
      `packs` ↔ `volume_packs` filtering `is_pruned = 0`.  The same
      query with `pruned=True` lists the pruned packs left behind
      (`src/lcsas/consolidate/merger.py`,
      `src/lcsas/db/queries.py`).
   3. Sum `size_bytes`.  With a config, count the volumes with the
      stage's own bin-packing (`plan_volumes` of the `BurnOrchestrator`,
      #862); without one, call `estimate_volumes_needed` with target
      capacity, the metadata reserve, and the target media's ECC
      overhead percentage
      (`src/lcsas/consolidate/merger.py`).
   4. Return a `ConsolidationPlan` dataclass with labels, active
      packs, total bytes, target media, `volumes_needed`, and any
      `pruned_left_behind` packs
      (`src/lcsas/consolidate/merger.py`).
6. Log the plan summary (source labels, pack count, total GB, target
   media, volumes needed) at INFO level.  If any packs on the source
   volumes are marked pruned, warn that they will NOT migrate (and
   hint at `lcsas pack unprune <sha256>`) (`cmd_consolidate`).
7. Without `--execute` and without `--deprecate`, print the
   next-step hint and exit 0 (`cmd_consolidate`).

**Expected outcome:**
- No catalog mutations.  No status transitions.  No staging.
- The owner sees pack count, total bytes, and target-volume count to
  decide whether the consolidation is worth running.
- Exit code 0 on success, 1 only on argument errors (bad media type
  or missing volume).

**Variant axes that apply:**
- **Media type** — `--media-type` accepts any `MediaType` enum
  member (`BD25`, `MDISC100`, `BDXL100`, `TEST_TINY` —
  `src/lcsas/config/media.py`).  Bigger targets mean fewer
  output volumes; ECC overhead is media-specific.
- **Multi-repository** — packs from several repositories can be in the
  same plan; `get_packs_on_volumes` does not filter by `repo_id`
  (`src/lcsas/db/queries.py`).  Every repository's active packs
  flow through together.
- **Optical-drive count** — irrelevant for the plan-only step
  (no I/O).
- **Multi-copy** — the plan looks at *catalog* membership, not at
  which discs exist.  `--deprecate` checks the discs: it refuses while
  a location where a source volume has a disc has no disc of the new
  volumes holding its packs (#1178; see below).
- **Storage stage** — the master catalog and the mirror only (reads
  the master catalog + Rustic mirror — no disc access).

**Test coverage:**
- `tests/unit/test_consolidate.py::TestVolumeMerger::test_plan_consolidation`
  — 3 source volumes, 15 active packs, MDISC100 target.
- `tests/unit/test_consolidate.py::TestVolumeMerger::test_pruned_packs_excluded`
  — confirms `is_pruned=1` packs are dropped from the plan.

**Source refs:**
- `cmd_consolidate` (plan path) in `src/lcsas/cli/commands/consolidate.py`
- `src/lcsas/consolidate/merger.py` — `ConsolidationPlan`,
  `plan_consolidation`
- `src/lcsas/db/queries.py` — `get_packs_on_volumes`
- `src/lcsas/binpack/algorithm.py` — `estimate_volumes_needed`

---

## `lcsas consolidate --execute`

**Purpose:**  Stage the surviving packs of the source volumes into a
fresh burn session (one or more new volumes on the target media), mark
the sources `CONSOLIDATING`, and hand the owner the session ID to burn.
Does **not** deprecate the sources — that is a separate,
post-verification step.

**Prerequisites:**
- All dry-run / plan prerequisites above.
- `--config` is required (`cmd_consolidate`).
- Every source volume is `VERIFIED` (the only legal source for
  `CONSOLIDATING` — `_TRANSITIONS` in `src/lcsas/db/lifecycle.py`).
- The packs are still on the mirror: staging copies them from there.
- Interactive terminal (stdin is `tty`) for the irreversible-change
  confirmation prompt (`cmd_consolidate`).
- xorriso and dvdisaster runners available on `PATH` (the
  orchestrator uses `SubprocessXorrisoRunner` / `SubprocessDVDisasterRunner`
  — `cmd_consolidate`).

**Steps:**
1. The plan-path steps execute identically — the
   `ConsolidationPlan` is built first (`cmd_consolidate`).
2. `--dry-run`, `--execute` and `--deprecate` are mutually exclusive;
   argparse rejects two of them (`build_parser()`). `--dry-run` shows the
   plan and changes nothing, the same as with none of the three (#1222).
3. Confirm config is loaded; abort otherwise (`cmd_consolidate`).
4. Refuse, before the prompt, any source that is not `VERIFIED`, with
   its status and what to do: a `BURNED` source needs
   `lcsas verify <label> --disc` first; a `CONSOLIDATING` one is already
   in a consolidation (#677).  Nothing is changed.
5. `--location` names the location the new volumes are staged for; it
   must already exist.  Without it, the configured default location is
   used.
6. Prompt the owner for `yes` confirmation, unless `--yes`; abort on
   anything else, error on `EOFError` (non-interactive stdin with no
   `--yes` — `cmd_consolidate`).
7. Build a `BurnOrchestrator` with the xorriso/dvdisaster runners and
   call `orch.stage(media_type, for_location=<location>,
   pack_sha256s=...)` with the plan's active packs.  With
   `pack_sha256s`, `stage()` stages exactly those packs, although they
   are already on discs (#677: it used to intersect them with the
   unarchived pool, which never holds them, so it always ended with
   "No packs need staging.").  Each new volume records the location.
   With `--collection`, `held_location` and `held_repos` (the
   collection's repositories) are passed too: for those repositories only
   the discs in service at that location count as holding packs, so the new discs
   name what that location restores on its own (#1292, #1302). A plain
   `--location` does not do that.
8. **On staging failure** (or Ctrl-C): log the error and exit 1.  A
   consolidation's stage keeps all of its new volumes or none (#1215):
   the volumes it had finished are removed with their burn session, and
   every pack is still on the sources.  The sources were not changed
   yet, so they stay `VERIFIED`, and the same command can be run again.
9. **On success:** `merger.mark_sources_consolidating(volume_ids,
   session_id=...)` flips every source `VERIFIED → CONSOLIDATING` and
   records the new burn session in its `consolidation_session` column
   (schema v13), with a `NOTE` event that says the same for people to
   read (`src/lcsas/consolidate/merger.py`).  Then log the staged session ID
   and the remaining manual steps (`burn`, verify,
   `consolidate --deprecate`), and how to cancel.  When the sources also
   have discs in service at other locations than the one staged for,
   name those locations and the `lcsas burn --session <id> --location
   <loc>` for each: `--deprecate` refuses until the new volumes have a
   disc there, or is given `--allow-fewer-locations` (#1178).  With
   `--collection`, say the way on for those locations instead:
   `--deprecate --allow-fewer-locations`, then the stage of each one's own
   collection (`_other_locations_text`, #1302).  The refusal of a
   `CONSOLIDATING` source (step 4) says the same.

**Cancelling:** `lcsas session abort <session>` on the consolidation's
burn session deletes its never-burned volumes as for any session, then
returns the sources whose `consolidation_session` names it to `VERIFIED`
(`release_consolidation_sources` in `src/lcsas/consolidate/merger.py`,
called from `cmd_session_abort`).

**Expected outcome:**
- Every source volume is in `CONSOLIDATING` status.
- A new burn session exists with one or more `STAGING` volumes
  containing exactly the source set's active packs, staged for the
  chosen location.
- The owner gets a printed next-step list ending in
  `lcsas consolidate --deprecate <labels>`, naming the source volumes and
  the new volumes by label.
- Source `volume_copies` rows are untouched (deprecation happens
  later).
- Exit code 0 on success.  1 on a refused source, an unknown
  location, or a staging failure (sources unchanged).

**Variant axes that apply:**
- **Media type** — bigger targets → fewer volumes_needed but a
  single failed disc loses more data; consider redundancy.
- **Multi-repository** — staged volumes carry packs from any number of
  repositories; `HolographicInjector` embeds the disc catalog and the
  repository metadata of every repository on every disc
  (`src/lcsas/staging/metadata.py`).
- **Optical-drive count** — affects only the downstream `burn`
  step.
- **Multi-copy** — staging produces new volumes that need their
  own multi-copy schedule.  The existing discs of the source
  volumes are not touched here.
- **Storage stage** — the staging area (plus the master catalog).
  No optical I/O until the next `burn`.

**Test coverage:**
- `tests/unit/test_consolidate.py::TestVolumeMerger::test_mark_sources_consolidating`
- `tests/unit/test_consolidate.py::TestVolumeMerger::test_mark_consolidating_multiple_volumes`
- `tests/unit/test_consolidate_execute.py` — drives the real
  `BurnOrchestrator.stage()` through the CLI (only xorriso's ISO writer
  is faked): two `VERIFIED` volumes become one new volume holding their
  packs at the chosen location; non-`VERIFIED` sources and unknown
  locations are refused before the prompt; `session abort` returns the
  sources to `VERIFIED`.
- `tests/unit/test_consolidate_collection_1302.py` and
  `tests/integration/test_consolidate_collections_1302.py` cover
  `--collection` and the volume of two locations.

**Source refs:**
- `cmd_consolidate` in `src/lcsas/cli/commands/consolidate.py`
- `src/lcsas/consolidate/merger.py` — state-transition helpers
- `src/lcsas/burn/orchestrator.py` — `stage()`

---

## `lcsas consolidate --deprecate`

**Purpose:**  After the consolidated target volumes are burned **and
verified**, deprecate the original source volumes by transitioning them
`CONSOLIDATING → DEPRECATED` (or, if `--execute` was never used,
`VERIFIED → DEPRECATED`).  This is the final, safe step of the
two-phase consolidation: it retires the sources' discs only onto discs
that were read back and did not fail since, at every location where a
source has a disc (#1178, #1179).

**Prerequisites:**
- `--deprecate`, `--execute` and `--dry-run` are mutually exclusive
  (`build_parser()`).
- `--deprecate --all` names every `CONSOLIDATING` volume: the sources
  of every consolidation staged so far. The safety check below refuses
  the whole command while any of them has a pack on no new disc yet
  (#1097).
- For each source volume, every active pack must already exist on at
  least one other `BURNED`/`VERIFIED` volume — otherwise the
  deprecation safety check refuses
  (`check_deprecation_safe` in `src/lcsas/db/volumes.py`).
- Every active pack must be on a disc of such a volume that has
  **passed** its check: read back after its burn (`last_verified_at`
  set, by the burn's own read-back, a passing receipt or `verify
  --disc`) with no `VERIFY_FAIL`/`VERIFY_FAIL_REBURN` since that could
  be about it (one at its location, or at a location it was moved from
  by `lcsas location move` before that move, or one with no location
  that is not an ISO image check), nor put back in service by `lcsas
  disc reinstate` since (#1233).  A failing receipt's event is dated at
  its burn date, as the direct burn's (#727, #1233).  A disc from a `burn-iso --no-verify` receipt, a
  disc whose last check failed (the disc `lcsas status` says needs a
  re-burn), a reinstated disc not read since, and a volume with no disc
  recorded do not count
  (`why_disc_not_passed` in `src/lcsas/db/volume_copies.py`, #1178,
  #1179).  The refusal names each such disc and the `lcsas verify
  <label> --disc --location <loc>` to run (with `--disc-number <n>`
  when another disc of that volume is in service there); a passing check
  stamps the disc again and clears it.  For a disc whose last check
  failed it also names `lcsas disc deprecate <label> <loc>`, for when it
  fails again, then a re-burn.
- At each location where a source has a disc in service, every active
  pack must be on such a disc kept **there** too.  Otherwise that
  location would no longer hold those packs: refused, naming the
  `lcsas burn --session <id> --location <loc>` that burns the new
  volume there while its ISO is still in the staging area (or the
  password-split fix `burn` would ask for first, #1147), unless
  `--allow-fewer-locations` is given (#1178).  That can be undone:
  once the sources are deprecated, `lcsas stage --for-location <loc>`
  counts those packs as missing there and stages them, and a burn puts
  them back.  Before, it stages nothing: the `CONSOLIDATING` sources
  still count as holding them.  The refusal, the question and the
  `NOTE` name this follow-up and say to keep the old discs at that
  location until it is burned.
- Sources are in `VERIFIED` or `CONSOLIDATING` — the only legal
  predecessors of `DEPRECATED`
  (`_TRANSITIONS` in `src/lcsas/db/lifecycle.py`).  A never-burned
  (`STAGING`) volume is deleted (`lcsas session abort --volume <label>`)
  or staged again, never deprecated (#905).

**Steps:**
1. Parse args; resolve the catalog path; build a `VolumeMerger`
   (`cmd_consolidate`).
2. Build the plan as in the dry-run path (the plan is constructed
   before the `--deprecate` branch — `cmd_consolidate`).
3. Enter the `--deprecate` branch (`_deprecate` in
   `cmd_consolidate`).  It first sends the events below and rolls them
   back, so a refusal comes before the question (#677), then says which
   volumes and which discs in service it deprecates, that it cannot be
   undone, and asks for `yes` unless `--yes` (#1009).
4. Call `merger.deprecate_sources(volume_ids)`
   (`src/lcsas/consolidate/merger.py`).  For each ID this sends the
   lifecycle event `VolumeLifecycle.consolidation_finished(vid)`
   (`src/lcsas/db/lifecycle.py`), which:
   1. Validates the transition (`VERIFIED` or `CONSOLIDATING` →
      `DEPRECATED` are the only legal ones — `_TRANSITIONS`); any other
      status raises `DeprecationRefusedError` (a `ValueError`) with a
      one-line reason for the owner (#905).
   2. Reads `deprecation_shortfall` (`src/lcsas/db/lifecycle.py`) and
      refuses, in this order: packs on no other in-service volume
      (`check_deprecation_safe`); packs that rely on discs that have not
      passed their check; a location where the volume has a disc that
      would no longer hold some of its packs, unless
      `--allow-fewer-locations` (#1178, #1179).  Nothing is written.
   3. Runs `check_deprecation_safe` (`src/lcsas/db/volumes.py`) again
      inside a SAVEPOINT to find packs that would become unreplicated; if
      any exist, ROLLBACK and raise.
   4. Writes the status change and inserts a `NOTE` event into
      `volume_events` with detail `"Status changed: <prev> → DEPRECATED"`.
      With `--allow-fewer-locations`, a `NOTE` per location left without
      some of its packs, at that location: `"Deprecated with
      --allow-fewer-locations: no other disc in service at <loc> holds
      <n> of its pack(s); 'lcsas stage --for-location <loc>' and a burn
      put them back"`.
   5. Marks every `ACTIVE` disc of the volume `DEPRECATED` (a deprecated
      disc: "taken out of service ... because its volume has been
      deprecated", `CONTEXT.md`), with a `NOTE` per disc, `"disc at <loc>
      recorded as deprecated (its volume was deprecated by
      consolidation)"` (#1009).  Not through `deprecate_copy`, whose
      auto-deprecation note would make the volume a lost one.
5. After the loop, commit (`src/lcsas/consolidate/merger.py`).  If any
   source was refused, roll back instead: no source changes.
6. Log the deprecated count and return 0 (`cmd_consolidate`).

**Expected outcome:**
- All source volumes are `DEPRECATED`.
- `volume_events` contains a `NOTE` row per source recording the
  transition.
- Their discs in service are deprecated discs (`volume_copies.status =
  'DEPRECATED'`), at every location (#1009).  A disc you then destroy is
  recorded with `lcsas disc destroy <volume_label> <location>`.
- The volume stays a deprecated volume, shown as `DEPRECATED`, with no
  disc in service: its `"Status changed: … → DEPRECATED"` note marks it
  as superseded, not lost.  Only a volume
  whose last in-service disc goes *before* it is deprecated becomes a lost
  volume (shown `LOST`; see
  [ADR 0003](../adr/0003-lost-volumes-are-not-a-schema-state.md)).
- Restore planners now de-prefer these volumes
  (`v.status NOT IN ('DEPRECATED', 'DESTROYED')` —
  `src/lcsas/db/queries.py`).
- Exit code 0 on success.  Exit 1 with a one-line reason ending
  "Nothing was deprecated." if the status check or a safety check
  refuses one of the sources (#905, #1178, #1179), before the question;
  no source changes.  With `--allow-fewer-locations`, the question also
  says how many of their packs each location will no longer hold on any
  disc in service, and that `lcsas stage --for-location <loc>` and a
  burn put them back; keep the old discs there until then.

**Variant axes that apply:**
- **Media type** — irrelevant.
- **Multi-repository** — the safety check spans repositories; a pack only
  on this volume and another repository's volume still counts as replicated.
- **Optical-drive count** — irrelevant.
- **Multi-copy** — `consolidation_finished` deprecates the volume's
  discs at every location in the same transaction (#1009), so the new
  volumes must have a disc that passed at each of those locations first,
  or `--allow-fewer-locations` is given (#1178).  Volumes
  deprecated by an older LCSAS may still have `ACTIVE` discs; `lcsas
  disc deprecate <volume_label> <location>` records each one.
- **Storage stage** — none (master catalog only).

**Test coverage:**
- `tests/unit/test_consolidate.py::TestVolumeMerger::test_deprecate_sources`
- `tests/unit/test_consolidate.py::TestVolumeMerger::test_mark_consolidating_then_deprecate`
  (full VERIFIED → CONSOLIDATING → DEPRECATED happy path).
- `tests/unit/test_consolidate_deprecate_discs.py` — the CLI's
  question, `--yes`, the refusal before the question, and the discs
  at two locations deprecated with the volume (#1009).
- `tests/unit/test_consolidate_deprecate_unread.py` — a new disc never
  read back, one whose last check failed, one put back in service, a
  volume with no disc recorded, and a location left without the packs,
  each refused before the question; `--allow-fewer-locations` and the
  `stage --for-location` that undoes it; a failed or reinstated disc
  moved to another location; a failing receipt dated at its burn; two
  discs of a volume at one location (#1178, #1179, #1233).

**Source refs:**
- `cmd_consolidate` (`--deprecate` branch) in `src/lcsas/cli/commands/consolidate.py`
- `src/lcsas/consolidate/merger.py` — `deprecate_sources`
- `src/lcsas/db/lifecycle.py` (status update with audit + safety,
  `deprecation_shortfall`); `check_deprecation_safe` in
  `src/lcsas/db/volumes.py`; `why_disc_not_passed` in
  `src/lcsas/db/volume_copies.py`
- `src/lcsas/db/volume_copies.py` (per-location lifecycle)

---

## `lcsas catalog validate`

**Purpose:**  Check that a mounted (or extracted) LCSAS disc agrees
with itself: the disc catalog (`catalog.db`), the manifest in
`volume_info.json` and the pack files under `data/` must list the same
packs for this disc's volume (#963).  Detects a catalog that cannot be
read (zero-length, truncated, not a database), missing pack files
(media decay, accidental deletion), orphaned pack files, and a catalog
or manifest that disagrees with the rest.  With `--content`,
additionally reads every pack on disc and flags any whose content no
longer hashes to its filename (CORRUPT).

**Prerequisites:**
- Disc is mounted or extracted to a directory containing `catalog.db`,
  `volume_info.json` and a `data/` subdirectory
  (`src/lcsas/db/verify.py`).
- Read access to `catalog.db`.  It is opened read-only and immutable
  by `open_disc_catalog` (`src/lcsas/db/disc_catalog.py`), the one
  opener every reader of a disc catalog uses: nothing is written on or
  beside the disc.

**Steps:**
1. Argparse routes `lcsas catalog validate <disc> [--content]` to
   `cmd_catalog_validate` (`build_parser()`).
2. Reject if `disc` is not a directory (`cmd_catalog_validate`).
3. Call `validate_disc(disc_path, content=args.content)`
   (`cmd_catalog_validate`).  Internally:
   1. Confirm `catalog.db` exists at the disc root; raise
      `FileNotFoundError` otherwise (`src/lcsas/db/verify.py`).
   2. Confirm `data/` exists; raise `ValueError` otherwise
      (`src/lcsas/db/verify.py`).
   3. Read `volume_info.json`; it must name the disc's volume uuid
      (`ValueError` otherwise: without it the catalog cannot be
      checked).
   4. Open `catalog.db` with `open_disc_catalog`: read-only and
      immutable, `PRAGMA quick_check`, schema version by its highest
      row.  A file that cannot be read, has no schema version or is of
      a newer schema is a `DiscCatalogError` with the reason, and the
      command fails ("the disc catalog was not checked").
   5. Find the volume by that uuid and take its packs from
      `volume_packs`.  A catalog that does not list the volume fails.
   6. Walk `data/**` collecting every 64-char-hex filename into a
      set (`disc_hashes`).  Handles both flat (`data/HASH`) and
      two-level (`data/ab/abcdef…`) layouts (`src/lcsas/db/verify.py`).
   7. Compare the three lists: packs listed (by the catalog or the
      manifest) but not in `data/` are missing; files in `data/`
      listed by neither are orphaned; manifest packs the catalog does
      not place on the volume, and catalog packs the manifest lacks,
      are reported apart.  When `content=True`, also read each on-disc
      pack and record any whose content does not hash to its filename
      in `corrupt_on_disc` (`src/lcsas/db/verify.py`).
4. Log per-category results (volume label, catalog schema, the three
   pack counts, then each pack ID that disagrees)
   (`cmd_catalog_validate`).
5. Return 0 if `result.ok` (catalog, manifest and data agree), 1
   otherwise (`cmd_catalog_validate`).

**Expected outcome:**
- Exit 0 + "Catalog validation PASSED" log when all three agree.
- Exit 1 + the reason when the catalog cannot be read.
- Exit 1 + per-pack `MISSING:`/`ORPHAN:`/`NOT IN CATALOG`/`NOT IN
  MANIFEST`/`CORRUPT:` log lines when they disagree (CORRUPT only
  appears under `--content`).
- No mutations to the master catalog or to the disc itself.
- No automatic `volume_events` recording — if a `VERIFY_FAIL` should
  be logged, the owner must run `lcsas verify --mark-failed` as a
  follow-up.

**Variant axes that apply:**
- **Media type** — works on any disc; the two-level pack layout is
  the convention for large media (MDISC100, BDXL100).
- **Multi-repository** — the disc catalog (`catalog.db`) contains every
  repository the disc carries; the check takes the packs of this disc's
  volume, whatever repository each belongs to.
- **Optical-drive count** — one drive at a time; the command takes a
  filesystem path, not a device — mounting/extraction is upstream.
- **Multi-copy** — validates exactly one disc at a time.
  Each location's disc of the same volume must be validated
  independently.
- **Storage stage** — the discs only (reads the disc and its
  own disc catalog).  Does not touch the master catalog.

**Test coverage:**
- `tests/integration/test_catalog_validate_rebuild.py` — a staged disc
  passes; a zero-length, truncated or wrong-magic catalog fails; a
  catalog that lost one of the volume's packs fails (#963).
- `tests/unit/test_db_verify.py::TestCollectDiscPacks` (flat +
  two-level layouts).
- Additional unit cases in `tests/unit/test_db_verify.py` cover
  `validate_disc` happy/error paths and the `--content` corruption
  detection.
- **Gap:** no test verifies that a `VERIFY_FAIL`/`VERIFY_PASS`
  event is *automatically* written to `volume_events` on
  validate — because the command does not write one.  The owner
  must couple this with `lcsas verify --mark-verified|--mark-failed`.

**Source refs:**
- `build_parser()` (argparse) in `src/lcsas/cli/parser.py`
- `cmd_catalog_validate` in `src/lcsas/cli/commands/catalog.py`
- `validate_disc` in `src/lcsas/db/verify.py`

---

## `lcsas catalog reconcile`

**Purpose:**  Report (and optionally repair) disagreements between the
catalog and physical reality (FMA-01).  Three independent checks:

1. **Ghost volumes** — `STAGING`/`BURNING` volumes with **zero**
   `volume_copies` rows, older than the cutoff.  These claim packs but
   correspond to no physical disc; a restore pick list would offer them
   by label and an heir would hunt for a disc that never existed.
   `--fix` deletes them and returns their packs to the unarchived pool.
   A volume whose staged ISO still exists (its latest `session_volumes`
   `iso_path` is a file) is **waiting to be burned**, not a ghost: in
   the split-machine workflow it may already be burned elsewhere, with
   its receipt still to be imported, which a deleted volume could no
   longer take.  It is listed separately and `--fix` leaves it alone
   unless `--include-waiting` is given (#647).
   A volume whose events show a good disc of it was burned (the check
   `session abort` and `stage --clean` use, `VolumeLifecycle.burn_evidence()`
   in `src/lcsas/db/lifecycle.py`, #737) is not a ghost either: its
   disc is just not recorded yet. It is listed with the reason and the
   way to record the disc, and `--fix` never deletes it, even with
   `--include-waiting` (#746).
   A volume a catalog rebuild left with no record of whether it was
   burned (`VolumeLifecycle.burn_unknown()`, see `lcsas catalog rebuild`
   below, #758) is not a ghost either. It is listed with the way to
   record its disc, and `--fix` never deletes it. If no disc of it was
   ever burned, `lcsas session abort --volume <label> --never-burned`
   deletes it.
2. **Durable volumes without an ACTIVE disc** — status says a disc
   exists but no disc record backs it (status/`volume_copies` drift).
   Report-only; never auto-fixed.
3. **Stranded consolidation sources** — volumes still `CONSOLIDATING`
   although their consolidation's burn session has no volume left
   (#1215; an LCSAS before v1.0.0-rc17 left them so).  `--fix` returns
   them to `VERIFIED`.  Nothing is deleted, so it asks only when there are
   ghosts to delete too (`stranded_consolidations` in `src/lcsas/consolidate/merger.py`).

**Prerequisites:**
- Master catalog reachable (`--catalog` / config `db_path`).
- For `--fix`: an interactive terminal for the confirmation prompt,
  or `--yes` to skip it (`cmd_catalog_reconcile`).

**Steps:**
1. Argparse routes `lcsas catalog reconcile [--dry-run | --fix] [--yes]
   [--include-waiting] [--older-than-hours N]` to `cmd_catalog_reconcile`
   (`build_parser()`).  `--older-than-hours` defaults to **24**.
2. Open a locked catalog connection and ensure schema is current
   (`cmd_catalog_reconcile`).
3. Query `get_durable_volumes_without_active_copies` and warn for each
   drifted volume (report-only) (`src/lcsas/db/queries.py`).
4. Query `get_ghost_volumes(conn, older_than_hours)`, set aside (and
   list) those with burn evidence (`burn_evidence`, always), then those
   a rebuild left with an unknown burn state (`burn_unknown`,
   always), then those whose staged ISO still exists (`staged_iso_present`,
   `src/lcsas/db/sessions.py`) unless `--include-waiting`.  Name the
   stranded consolidation sources (with `--fix`, release them).  If no
   ghost is left, return 0, or 1 when stranded sources were only named
   (`src/lcsas/db/queries.py`).
5. For each ghost, tally per-repository pack/byte stats via
   `get_volume_pack_stats_by_repo` and warn
   (`src/lcsas/db/queries.py`).
6. Without `--fix` (`--dry-run` only says so): print the `--fix` hint and
   return **1** (ghosts
   are a non-clean state).
7. With `--fix`: unless `--yes` is given, prompt for `yes`
   confirmation, which warns that a receipt for a deleted volume can no
   longer be imported and that its ISOs are orphaned (abort on
   `EOFError` or any other answer); then
   delete each ghost (`VolumeLifecycle.never_burned_deleted`, `src/lcsas/db/lifecycle.py`)
   and report the reclaimed pack count.

**Expected outcome:**
- Report-only run: exit 0 if no ghosts and no stranded consolidation
  source; exit 1 if there is any
  (drifted-but-durable volumes are warnings, not a failure on their
  own).
- `--fix` run: ghost volumes deleted, their packs returned to the
  unarchived pool (re-selectable by a later `lcsas stage`).
- The drift check (durable-without-ACTIVE-disc) is never auto-fixed —
  it always requires the owner to investigate.  A drifted volume that
  has disc records but none in service is a lost volume, so its line
  reads `status=LOST (recorded as <status>)`; one with no disc records
  at all keeps its recorded status.

**Variant axes that apply:**
- **Multi-repository** — ghost pack stats are reported per repository.
- **Multi-copy** — the durable-without-ACTIVE-disc check is exactly
  the multi-copy drift detector: a volume whose `volume_copies` rows
  are all DEPRECATED/DESTROYED (or absent) despite a durable status.
- **Storage stage** — none (master catalog only).

**Source refs:**
- `build_parser()` (argparse) in `src/lcsas/cli/parser.py`
- `cmd_catalog_reconcile` in `src/lcsas/cli/commands/catalog.py`
- `get_ghost_volumes`, `get_durable_volumes_without_active_copies`,
  `get_volume_pack_stats_by_repo` in `src/lcsas/db/queries.py`
- `staged_iso_present` in `src/lcsas/db/sessions.py`

---

## `lcsas catalog rebuild`

**Purpose:**  Reconstruct the master catalog from the disc catalogs of
one or more mounted discs.  This is the rebuild path for when the
master catalog is lost or corrupted — every disc carries its own
disc catalog, so reading any sufficiently recent set of them, in one
run into a new file, rebuilds the master.

`--output` is **required**.

**Prerequisites:**
- One or more disc directories mounted/extracted; each contains a
  readable `catalog.db` at its root (`src/lcsas/db/rebuild.py`).  The
  discs are never written: every source is opened read-only and
  immutable (`disc_catalog_uri` in `src/lcsas/db/disc_catalog.py`), so
  a `-wal` or hot `-journal` file a copy left beside a catalog is
  neither replayed nor removed (#963).
- `--config` is optional.  With it, the rebuild also names each
  repository that lcsas.toml says is split but that no disc read
  records a split for (see step 4).
- Write access to the `--output` catalog path, which holds no
  catalog's records yet: a new file, or a catalog holding nothing but
  the locations `lcsas init` registers (#1181, step 3.2).
- SQLite ≥ 3.33.0 is *not* strictly required (the implementation
  uses explicit loops instead of `UPDATE...FROM` —
  `src/lcsas/db/rebuild.py`).

**Steps:**
1. Argparse routes `lcsas catalog rebuild <disc_dirs…> --output PATH`
   to `cmd_catalog_rebuild` (`build_parser()`).
2. Sanity-check that every supplied path is a directory; error if
   any is not (`cmd_catalog_rebuild`).
3. Call `rebuild_catalog(disc_dirs, output_db)`
   (`cmd_catalog_rebuild`).  Internally:
   1. **Read every source first (#963)**, read-only, before anything
      is merged (`_read_source`): `quick_check`, the schema version
      (its highest row), the row freshness, the labels, and every value
      of a column with a fixed set (`volumes.status`,
      `volume_copies.status`, `burn_sessions.status`,
      `volume_events.event_type`, `repositories.status`:
      `_KNOWN_VALUES`).  A catalog that cannot be read is refused as
      "damaged or unreadable".  One holding a value this LCSAS does not
      know is refused: for a newer schema the error says "written by a
      newer LCSAS (schema vN): rebuild with that version or newer" and
      names the table and value, never "damaged".  A newer catalog
      whose values all fit is merged, with a warning.
   2. **Four checks stop the rebuild before the output is written.**
      - **One disc named twice** raises `RebuildRefusedError`
        (`_refuse_duplicates`, before any source is read): one folder
        twice, or two folders whose `volume_info.json` holds one uuid.
        See *Optical-drive count* below.
      - **Discs of two archives (#1182)** raise `RebuildRefusedError`
        (`_refuse_other_archives`).  A catalog has no archive id, but
        every disc catalog of one archive lists the repositories and
        volumes of the catalog it was copied from, its own volume
        among them, so discs of one archive share a `repo_id` or a
        volume uuid; `_archives` groups the readable discs by them, in
        folder order.  More than one group names each group's discs
        and backup sets (the heir's word, as the heir may run a
        rebuild too).  When two groups have backup sets of one name,
        the message says instead that the discs are of two catalogs:
        either one archive whose catalog was started again (`lcsas
        init` after a lost catalog: new ids, label numbers starting
        again) or two archives with a backup set of that name.  It
        names the labels that clash, and says to rebuild from one
        catalog's discs and keep every disc.  A disc of another archive used to merge
        without a word: its repositories and volumes, its label mark
        and "as of" in the rebuilt catalog, and its records on the
        next discs staged from it.  There is no flag to merge two
        archives: owners who need privacy from each other keep
        separate archives (`CONTEXT.md`), and a catalog is of one.
      - **An output that already holds records (#1181)** raises
        `RebuildRefusedError` under the catalog lock
        (`_refuse_output_with_records`, which only reads the catalog,
        before any migration, so a refused catalog is not migrated);
        so does a `-wal` or `-journal` left
        beside an output that is not there, which SQLite would apply
        to the new catalog.  Merged into a catalog that holds records,
        the rows already there were kept (discs by uuid, the rest by
        natural key) and one freshness baseline for the whole file
        outranked every disc once the owner had recorded anything, so
        a disc read in a second run gave another catalog than the same
        discs read in one: stale discs in service, a lost volume kept
        `VERIFIED`, one disc recorded twice.  Refused, the two ways
        are one way: move the file aside, read every disc in one run.
        Re-reading the discs a catalog was rebuilt from is not
        possible: the catalog does not record them, and their folders
        change as discs go in and out of the drive.
      - **Two volumes with one label (#957, #963).**  If one label
        belongs to two uuids across the sources, nothing is merged:
        the error names the discs that list each uuid.  This happens
        when a catalog rebuilt without its newest disc numbered a later
        volume the same; the merge used to keep one and drop the other
        without a word.
   3. Open (or create) `output_db` and run `ensure_schema` to install
      the current (v13) schema; it is then reopened on a connection
      that reads URI file names, so sources attach read-only.
      The output holds no records (step 2), so every row comes from
      the discs (`src/lcsas/db/rebuild.py`).
   4. `_merge_disc_catalogs` merges the discs.  It **sorts them
      newest-first** by the source catalog's freshness
      (FMA-06).  Freshness is the newest timestamp in the catalog's
      rows (volume created/closed/verified, disc burn and verify dates,
      event dates, burn sessions, password splits); the `catalog.db`
      file mtime only breaks a tie, so a catalog copied without keeping
      its mtime cannot outrank one with newer rows (#686).  Discs
      lacking `catalog.db` sort last and only emit a skip error
      (`src/lcsas/db/rebuild.py`).
   5. For each disc (newest first):
      1. Skip discs lacking `catalog.db` and discs refused in step 1;
         record the skip in `RebuildResult.errors` and bump
         `discs_skipped`.
      2. Bring a catalog older than the current schema to it first, in a
         private copy (a folder `.lcsas-rebuild-*` beside the output,
         deleted at the end): what the upgrade reads from old notes is
         then in the columns of every source alike (schema v13, #1334).
         The disc is never changed.  A row that would stop the upgrade is
         left out and said; a catalog older than schema v5 is refused for
         that disc.  Then call `_merge_one_disc(...)`
         (`src/lcsas/db/rebuild.py`) on a copy of the merge state, kept
         only if the disc commits.  This
         ATTACHes the source catalog read-only and immutable and runs
         `INSERT … ON CONFLICT (natural key) DO NOTHING` passes over
         `repositories` (keyed on `repo_id`), `locations` (`name`),
         `packs` (`sha256`), `volumes` (`uuid`), `snapshots`
         (`snapshot_id`), `volume_packs` and `volume_copies` (both
         **ID-translated** via `uuid`/`sha256` joins because
         auto-increment IDs differ between catalogs), plus the audit tables
         `volume_events`, `burn_sessions`, and `session_volumes`.
         A disc (`volume_copies`, and `meta_discs`) from a v11 disc
         catalog is one disc by its own `uuid`, and keeps its disc
         number when the number is free; one from a v10 catalog is
         keyed on `(volume, location)` as v10 kept it (#969).
         Because discs are merged newest-first, the row already there
         is the freshest catalog's for each natural key.  No row is
         dropped by a constraint (the old `INSERT OR IGNORE` dropped a
         row whose value failed a CHECK, without a word): a failure is
         an error for that disc, and its merge is rolled back.
      3. **Recency-aware volume-status resolution (FMA-06).**  For
         every volume the disc shares with the target, the *freshest*
         catalog that mentions it owns its status — **including
         downgrades to DEPRECATED/DESTROYED**.  A `_STATUS_RANK` ladder
         (`VERIFIED > BURNED > CONSOLIDATING > BURNING > STAGING >
         DEPRECATED > DESTROYED`) is used **only to detect the
         resurrection hazard**: if a staler disc claims a volume is
         *more* alive than the freshest record, the fresh status is
         kept and a warning is appended to `RebuildResult.warnings`.
         A destroyed volume is therefore **never resurrected** by an
         older disc that predates its destruction.
      4. **Password splits (`key_escrow`).**  The freshest catalog that
         knows a repository decides its split record, so a split that
         was cleared before a newer disc was staged stays cleared
         (#686).  A disc from before the table existed decides nothing.
         Every column both catalogs' `key_escrow` have is copied, so a
         column a later schema adds survives a rebuild
         (`_merge_split_records`).
      5. Tally per-table insert counts.
   6. Append a summary warning if staler discs disagreed on
      `is_pruned`.
   7. **The newest burn session (#678).**  A disc catalog is copied
      onto its disc at staging time, so in every input the newest burn
      session's volumes are `STAGING` with no disc record.  A volume
      whose own disc was an input (its uuid is in that disc's
      `volume_info.json`) and that is still `STAGING`/`BURNING` after
      the merge becomes `BURNED`, so the next `lcsas stage` does not
      select its packs again.  It is listed in
      `RebuildResult.needs_verify`.  A volume with a `VERIFY_FAIL` event
      is left as it is, with a warning.
   8. A volume that is still `STAGING`/`BURNING` with no disc record
      and no burn evidence gets a `NOTE` starting "Catalog rebuild: burn
      state unknown" and is listed in `RebuildResult.burn_unknown` (#758).
      A disc catalog lists the volumes staged before its disc, so such
      a volume's own disc may exist; it was just not read.  Then return
      a `RebuildResult` (`src/lcsas/db/rebuild.py`).
4. Log a per-table summary (discs processed/skipped; repositories,
   volumes, packs, snapshots merged), where label numbers continue, and
   any `RebuildResult.warnings` (`cmd_catalog_rebuild`).  The label
   line names the discs read by label (`RebuildResult.discs_read`) and
   says how to read a disc with a higher number: move the rebuilt
   catalog aside and rebuild again from it, with the one-drive steps
   (`ONE_DRIVE_STEPS`), never the folders read (#1181).  List the
   volumes in `needs_verify`, with `lcsas --catalog <output> verify
   <label> --disc --location <where it is kept>` for each (`--catalog`
   is a top-level option, before the subcommand).  That command checks the disc in the drive, records it at that
   location (an ACTIVE disc record) and marks the volume `VERIFIED`.
   List the volumes in `burn_unknown` with the same command.
   `session abort`, `stage --clean` and `catalog reconcile --fix`
   never delete them; `lcsas session abort --volume <label>
   --never-burned` does, once the owner is sure no disc of it was
   burned.
5. **A split on no disc (#963, L8).**  With `--config`: a repository
   lcsas.toml says is split, with no split record in the rebuilt
   catalog, is named with the command that records the existing split
   again from one of its cards:
   `lcsas --config … password split --repo <name> --record-existing
   --share-file <card>`.  It reads K and the split ID from the card's
   share words and N from its "Share : i of N" line, checks them
   against each other and against lcsas.toml, and with K cards also
   checks that the password they rebuild unlocks the repository.  It
   makes no new shares, so the cards handed out stay valid.  A split
   is on no disc when it was made after the newest disc read was
   staged; `stage` refuses until it is recorded, and its refusal
   names the same command.
6. **What the rebuilt catalog cannot know (#963).**  The closing
   paragraph gives the date of the newest disc read (the newest row
   of its catalog) and its label: "This catalog is as of …".  Discs
   destroyed, lost, moved, or burned later for another location after
   that date are not in it.  Record them again (`lcsas disc destroy`,
   with `--lost` for a lost disc; `lcsas location move`; `lcsas verify
   <label> --disc --location <where>`).  Until then `lcsas location
   list` can show a location behind by discs it already holds.
7. Log each error if any occurred; return 1 in that case, 0
   otherwise (`cmd_catalog_rebuild`).

**Expected outcome:**
- A populated SQLite catalog at `--output` containing every
  natural-key-unique repository, volume, pack, snapshot, `volume_pack`,
  and `volume_copy` from every successfully-merged disc.
- Volume statuses converge to the **freshest** observed view, not the
  most-alive one — downgrades stick and destroyed volumes are never
  resurrected (FMA-06).  Resurrection-hazard disagreements surface as
  `RebuildResult.warnings`.
- No volume whose disc was read is left `STAGING`; the newest burn
  session's volumes are `BURNED` with no disc record until the owner
  runs `lcsas verify <label> --disc --location <where>` for each.
  Until then, `lcsas session abort` and `lcsas stage --clean` refuse
  their burn session (a burned volume is never deleted), so it keeps
  its ISOs.
- Exit 0 if all discs merged; 1 if any disc was skipped or errored
  (master catalog still contains successfully-merged data), or if one
  label belongs to two volumes, the discs are of two archives, or the
  output already holds records (nothing written).
- Every source folder is byte-identical afterwards, sidecars included.

**Variant axes that apply:**
- **Media type** — irrelevant.
- **Multi-repository** — repositories are merged on `repo_id`;
  multi-repository archives reconstruct cleanly even when individual
  discs carry only a subset of the repositories.
- **Optical-drive count** — the rebuild reads every disc in one run
  (#1181), so it decides how the discs are read.  With one drive, the
  owner (or heir) rebuilds from the disc with the highest number alone:
  its catalog lists every older disc, so the catalog is complete but
  for the discs of its burn session that it lists in `needs_verify`
  and `burn_unknown`, each recorded afterwards with `lcsas --catalog
  <output> verify <label> --disc --location <where it is kept>` (the
  rebuilt catalog need not be the config's; a burn-unknown
  volume then becomes `VERIFIED` and leaves the list, #758).  With a
  drive for each disc, every disc may be named in the one command; a
  copy of each disc's `catalog.db` and `volume_info.json` in a folder
  of its own does the same with one drive (without `volume_info.json`
  the disc's own volume is not promoted, #678).  One folder named
  twice, or two folders holding one disc (the same `volume_info.json`
  uuid), is refused (`_refuse_duplicates`): with one drive the second
  name read the same disc, and the disc meant was never read.  The
  label line, the refusals' hints and RESTORE.txt give these steps
  (`ONE_DRIVE_STEPS`).  The rebuild itself is single-threaded
  (`src/lcsas/db/rebuild.py`).
- **Multi-copy** — each disc is merged by its `uuid` (schema v11;
  `(volume_id, location)` for a v10 disc catalog), so merging discs
  from multiple locations coalesces all known discs of each volume,
  two discs at one location included.  A volume event's disc
  (`volume_events.disc_id`, schema v12) follows its disc by that
  `uuid`, as a disc may get another number in the rebuilt catalog; an
  event from a catalog older than v12 names no disc (#1183).
- **Storage stage** — the discs → the master catalog.  The output is a
  fresh master catalog usable to drive future scan/burn/restore.

**Test coverage:**
- `tests/integration/test_catalog_validate_rebuild.py` (#963), on
  staged discs of a scratch install: a newer disc with an unknown
  volume status or event type is refused as newer; a newer disc whose
  values fit is merged; a source with `-wal`/`-shm` or a hot
  `-journal` stays byte-identical; the closing paragraph names the
  date and the newest disc; one label with two uuids stops the
  rebuild and names both discs; a split lost by a rebuild is recorded
  again from a card and `stage` goes on, its discs naming the cards'
  split ID.
- `tests/unit/test_db_rebuild.py::test_known_values_are_the_schema_checks`
  (the accepted values are the schema's CHECK lists).
- `tests/unit/test_db_rebuild.py::TestRebuildMerge::test_merge_simple_volumes`
- `…::test_merge_packs_deduplicates_by_sha256`
- `…::test_rebuild_catalog_skip_missing_disc`
- `…::test_rebuild_catalog_processes_multiple_discs`
- `…::test_rebuild_handles_corrupt_source` (truncated SQLite file).
- `…::test_merge_snapshots`
- `…::test_merge_volume_packs_with_id_translation`
- `…::test_merge_volume_copies_preserves_all_fields`
- `…::TestRecencyAwareRebuild::test_newer_rows_beat_a_newer_file_mtime`
  and `…::TestRebuildKeepsPasswordSplits::test_cleared_split_stays_cleared`
  (#686).
- `tests/unit/test_rebuild_newest_session.py` — rebuild from the
  staging trees of two burn sessions; the newest session's volumes come
  back `BURNED` and listed, `verify --disc --location` records the disc
  and verifies them, and `stage` selects none of their packs (#678).
- The `DESTROYED → VERIFIED` resurrection hazard — an older disc that
  predates a volume's destruction — is handled by the recency-aware
  merge (FMA-06): the fresh DESTROYED status is kept and a warning is
  emitted.  This replaces the old liveness-rank behavior that could
  silently resurrect destroyed records.
- `tests/unit/test_rebuild_one_run.py` (#1181, #1182): an output
  holding records (and no WAL waiting) is refused and left
  byte-identical (not migrated);
  one holding only `init`'s location is used; a leftover `-wal` is
  refused; the stepwise way the refusal and the label line give (move
  aside, every disc in one run) gives the one-shot catalog, where the
  old merge into the first output kept a lost volume `VERIFIED`; a
  disc of another archive is refused as the freshest disc and as the
  stalest, in every order; a disc staged before a repository was added
  still merges through its shared volumes; a catalog started again is
  named as that; one folder named twice, or one disc in two folders,
  is refused; a copy of a disc's `catalog.db` and `volume_info.json`
  reads as the disc; the label line names the discs read and the
  one-drive steps; a failed disc's partial output says to move it.
- `tests/unit/test_cli_catalog.py::TestCmdCatalogRebuild` — the
  command end to end: two discs, a second rebuild into the same output
  (refused, the file unchanged), two archives (refused, nothing
  written), a disc without `catalog.db`.
- **Gap:** no test covers discs that disagree on *non-status* columns
  (e.g. `repositories.name` drift) — `ON CONFLICT DO NOTHING` keeps
  the freshest disc's value without a word.

**Source refs:**
- `build_parser()` (argparse) in `src/lcsas/cli/parser.py`
- `cmd_catalog_rebuild` in `src/lcsas/cli/commands/catalog.py`
- `rebuild_catalog` / `_read_source` / `_refuse_other_archives` /
  `_refuse_output_with_records` / `_merge_disc_catalogs` in
  `src/lcsas/db/rebuild.py`
- `open_disc_catalog` / `disc_catalog_uri` in
  `src/lcsas/db/disc_catalog.py`
- `_record_existing_split` (`password split --record-existing`) in
  `src/lcsas/cli/commands/key.py`
- `ensure_schema` in `src/lcsas/db/schema.py`

---

## `lcsas volume impact`

**Purpose:**  Blast-radius report for a single volume (FMA-08): if
**every** disc of this volume failed, what becomes unrestorable?
Answers "is it safe to lose these discs?" before taking them out of
service or destroying them.

**Prerequisites:**
- Master catalog reachable (`--catalog` / config `db_path`).
- The volume exists in the catalog (looked up by **label**, not ID).
- `--snapshots` additionally needs the live Rustic mirror reachable
  to map at-risk packs to the snapshots they break.

**Steps:**
1. Argparse routes `lcsas volume impact <volume_label> [--snapshots]`
   to `cmd_volume_impact` (`build_parser()`).
2. Resolve the volume by label; error 1 if not found
   (`cmd_volume_impact`).
3. List all `volume_copies` (active and not).  A lost volume (no disc
   left in service, see
   [ADR 0003](../adr/0003-lost-volumes-are-not-a-schema-state.md)) is
   shown as `LOST` with a warning naming its recorded status.  Print each
   disc's location, status, and last-verified age (`cmd_volume_impact`).
   For a lost volume recorded `DEPRECATED` there is no blast radius left
   to predict: the command lists, by repository, the packs it left on no
   disc in service (now only in the mirror, so the next `lcsas stage`
   burns them again) and, as `DATA LOSS`, any that were also pruned from
   the mirror, then returns 0 (`_print_lost_volume_packs`).
4. Compute the at-risk packs — packs on this volume that no live disc
   of **any other volume** holds — via `get_at_risk_packs_for_volume`
   (`src/lcsas/db/queries.py`).
5. If nothing is at risk, log "Blast radius: NONE" ("every live pack"
   when the volume also holds pruned packs) or, when every pack on the
   volume was pruned from the mirror, "Blast radius: no live pack".
   Pruned packs that no other volume in service holds are counted apart
   with a warning (#968): no snapshot in the mirror needs them, but an
   older one kept only in older disc catalogs may, and `disc destroy` of
   the last disc calls losing them `DATA LOSS`.
   Otherwise warn with the total pack count / GB, broken down per
   repository (`cmd_volume_impact`).
6. With `--snapshots`, additionally print which snapshots each
   repository's at-risk packs would break (`_print_snapshot_impact`).

**Expected outcome:**
- Pack-level (catalog-only) report always prints; exit 0.
- "Blast radius: NONE" when every pack is also on a live disc of
  another volume.
- Otherwise a per-repository at-risk pack/byte report, plus the
  snapshot-level view when `--snapshots` is given and the mirror is
  reachable.
- No catalog mutations.

**Variant axes that apply:**
- **Multi-repository** — at-risk packs are grouped and reported per
  repository.
- **Multi-copy** — *central to this command*: "at risk" means no
  ACTIVE disc of any **other** volume holds the pack; redundancy on
  other volumes shrinks the blast radius to zero.
- **Storage stage** — the master catalog always; the mirror is also
  read when `--snapshots` is requested.

**Source refs:**
- `build_parser()` (argparse) in `src/lcsas/cli/parser.py`
- `cmd_volume_impact` in `src/lcsas/cli/commands/volume.py`
- `get_at_risk_packs_for_volume` in `src/lcsas/db/queries.py`

See also `lcsas status --redundancy` for fleet-wide blast-radius
reporting (FMA-08).

---

## Volume lifecycle state transitions

LCSAS encodes the volume lifecycle as a finite-state machine, enforced
at the catalog layer.  The full transition table is the private
`_TRANSITIONS` dict in `src/lcsas/db/lifecycle.py`; callers change a
status only by sending a `VolumeLifecycle` event
([ADR 0004](../adr/0004-status-changes-go-through-volume-lifecycle-events.md)).
`tests/unit/test_lifecycle_docs_table.py` checks this block against
`_TRANSITIONS`, and the event table below against the event list:

```text
STAGING       → BURNING
BURNING       → BURNED, VERIFIED, STAGING
BURNED        → VERIFIED
VERIFIED      → DEPRECATED, CONSOLIDATING
CONSOLIDATING → DEPRECATED, VERIFIED
DEPRECATED    → (terminal)
```

(A `BURNED` volume never goes back to `BURNING` or `STAGING` (#810): a
disc of it exists, and `STAGING` would let `session abort` or `catalog
reconcile --fix` delete it.  `burn --session` burns a `BURNED` volume
without changing its status, then makes it `VERIFIED` when the new disc
passes.  A failed verify returns a never-burned volume to `STAGING`
(#483).)  The CHECK constraint in the schema enumerates
the legal statuses (`src/lcsas/db/schema.py`).  The `CONSOLIDATING`
status was added by the v4→v5 migration in the same module.  The
volume-wide `DESTROYED` status left the graph (#907): no command wrote
it.  It stays in the CHECK constraint, with no migration, because the
tier-1 reader filters on it (`TIER1_REQUIRED_VOLUME_STATUS`) and an old
catalog, or one rebuilt from an old disc catalog, may hold it; readers still treat such a
volume as out of service, and no status change of it is allowed.

**Which event makes each change.**  Every `VolumeLifecycle` event, the
commands that send it, and what it does to the volume's status.  What
each event does from every start state is pinned by
`tests/unit/test_volume_lifecycle_table.py` (#891).

| Event (`VolumeLifecycle.`)    | Sent by                                            | Status change                                   |
| ----------------------------- | -------------------------------------------------- | ----------------------------------------------- |
| `stage_failed`                | `lcsas stage`, when mastering, ECC or re-mastering a volume fails | the volume is deleted (nothing checked: the stage made it) |
| `burn_started`                | `lcsas burn --session`                             | `STAGING → BURNING`, committed; a `VERIFIED`, lost or `BURNED` volume keeps its status (#726, #810); a `CONSOLIDATING`, `DEPRECATED` or `DESTROYED` one is refused before the first disc prompt (`may_burn`, #905) |
| `burn_succeeded`              | `lcsas burn`, the disc reads back right            | `BURNING`/`BURNED → VERIFIED`, disc recorded; a re-burn keeps its status (a lost volume comes back through `disc_back_in_service`) |
| `burn_failed`                 | `lcsas burn`, the read-back fails                  | `BURNING → STAGING` (#483); a re-burn keeps its status and gets `VERIFY_FAIL_REBURN`; `BURNED` stays |
| `burn_stopped`                | `lcsas burn`, stopped by an error or Ctrl-C        | `BURNING → STAGING` (#668)                      |
| `burn_interrupted_recovered`  | the next `lcsas burn` after a burn was killed      | `BURNING → STAGING`, or `→ BURNED` when it was `BURNED` before that burn (#810) |
| `verified_by_hand`            | `lcsas verify --mark-verified`                     | `STAGING`/`BURNED → VERIFIED` (a `STAGING` one through `BURNING`) |
| `disc_check_passed`           | `lcsas verify --disc`, `lcsas verify --all --disc` | `BURNED → VERIFIED`; `STAGING`/`BURNING → VERIFIED` when the check recorded the disc (#678; a `STAGING` one through `BURNING`); `verify --disc` of a volume with no disc recorded needs `--location` (#906) |
| `passing_receipt_imported`    | `catalog import-receipts`, `verify_passed=true` (#669, #670) | first disc: `STAGING`/`BURNING`/`BURNED → VERIFIED`; disc recorded |
| `unverified_receipt_imported` | `catalog import-receipts`, `verify_passed=null` (`burn-iso --no-verify`) | `STAGING`/`BURNING → BURNED`; disc recorded |
| `failing_receipt_imported`    | `catalog import-receipts`, `verify_passed=false`   | first disc: `BURNING →` the status before its burn (#483, #810); no disc recorded |
| `last_disc_lost`              | `lcsas disc deprecate`/`destroy [--lost]` of the last in-service disc | `→ DEPRECATED` with the cause `last-disc-lost` and an `auto-deprecated:` note, outside the graph (ADR 0003) |
| `disc_back_in_service`        | a disc of a lost volume recorded or read again, or put back in service by `lcsas disc reinstate` (always `BURNED`: nothing read it, #1097) | `DEPRECATED → VERIFIED`/`BURNED`, outside the graph (#726, #752) |
| `consolidation_started`       | `lcsas consolidate --execute`, just after staging succeeds | `VERIFIED → CONSOLIDATING`               |
| `consolidation_finished`      | `lcsas consolidate --deprecate`                    | `VERIFIED`/`CONSOLIDATING → DEPRECATED`, and its discs in service deprecated (#1009); any other status, a pack relying on a disc that has not passed its check, or a location left without some of its packs (unless `--allow-fewer-locations`) is refused with a one-line reason, and no volume of the command changes (#905, #1178, #1179) |
| `consolidation_abandoned`     | `lcsas session abort` of the consolidation's burn session (#817) | `CONSOLIDATING → VERIFIED` |
| `never_burned_deleted`        | `lcsas session abort [--volume]`, `catalog reconcile --fix` | the volume is deleted when `may_delete` allows it |
| `burn_state_not_known`        | `lcsas catalog rebuild`, when no disc read shows whether the volume was burned (#758) | none; sets `volumes.burn_unknown`, with a note |
| `own_disc_read_in_rebuild`    | `lcsas catalog rebuild`, reading the volume's own disc | `STAGING`/`BURNING → BURNED` (#678), no note |

A check of the ISO image (`lcsas verify <label> --iso`, `lcsas verify --all --iso`)
changes no status: `VERIFIED` means a disc of the volume was read back
(#906).  No event writes the volume-wide `DESTROYED` status, which is
not in the graph (#907).

The lifecycle's private `_update_status` (`src/lcsas/db/lifecycle.py`) enforces the
table and, on the `* → DEPRECATED` edge, additionally runs
`check_deprecation_safe` inside a SAVEPOINT to refuse the transition if
any pack would become unreplicated.  Only the `verify --disc` event for
a disc it just recorded (#678) bypasses the table (logged at WARNING).

**Per-location lifecycle (`volume_copies`):** independently from the
volume-wide status above, each disc has its own status of
`ACTIVE`/`DEPRECATED`/`DESTROYED` (`src/lcsas/db/schema.py`).  Helpers
`deprecate_copy(conn, volume_id, location)` and
`destroy_copy(conn, volume_id, location, lost=False)` toggle these
(`src/lcsas/db/volume_copies.py`), surfaced by the CLI as
`lcsas disc deprecate <volume_label> <location>` /
`lcsas disc destroy [--lost] <volume_label> <location>`.  A lost disc is
recorded `DESTROYED` like a destroyed one, with `lost` 1.  Recording a volume's last in-service disc gone makes it a lost
volume: the lifecycle event `last_disc_lost` writes `DEPRECATED` directly
(outside the status graph) with `deprecated_cause` `last-disc-lost`, and
an `auto-deprecated:` `NOTE` for people to read, and owner displays show it as `LOST`
([ADR 0003](../adr/0003-lost-volumes-are-not-a-schema-state.md)).  The
deprecation triggered by `consolidate --deprecate` cascades into
`volume_copies` (#1009): `consolidation_finished` marks every `ACTIVE`
disc of the volume `DEPRECATED`, and the volume's cause is `consolidated`.

**Gaps for this section:**
- There is no volume-wide destroy: the graph has no `DESTROYED`
  status (#907).  Destroying one disc is recorded via `lcsas disc
  destroy`.
- The #891 table (`tests/unit/test_volume_lifecycle_table.py`) pins
  what every event does to a `DESTROYED` volume an old catalog holds.

---

## Audit trail: `volume_events`

Every consolidate/deprecate transition leaves a row in
`volume_events` (`src/lcsas/db/schema.py`).  The table
enforces a CHECK on `event_type`:
`VERIFY_PASS`, `VERIFY_FAIL`, `VERIFY_FAIL_REBURN`, `ECC_REPAIR`,
`LOCATION_MOVE`, `CONDITION_CHECK`, `NOTE`, `BURN_RECEIPT_IMPORTED`
(`src/lcsas/db/schema.py`).  These constants are mirrored in the
Python layer as `VALID_EVENT_TYPES` (`src/lcsas/db/volume_events.py`).

**Which workflow writes which event:**

| Workflow                                      | Event                          | Detail field                                |
| --------------------------------------------- | ------------------------------ | ------------------------------------------- |
| `consolidate --execute`                       | `NOTE` ×2 (per source volume)  | `"Status changed: VERIFIED → CONSOLIDATING"` and `"consolidation: packs staged into burn session <id>"` |
| `session abort` of that burn session          | `NOTE` (per source volume)     | `"Status changed: CONSOLIDATING → VERIFIED"` |
| `consolidate --deprecate` (success)           | `NOTE` (per source volume), then `NOTE` (per disc in service) | `"Status changed: <prev> → DEPRECATED"`, then `"disc at <loc> recorded as deprecated (its volume was deprecated by consolidation)"`; with `--allow-fewer-locations`, between them a `NOTE` per location left without some of its packs: `"Deprecated with --allow-fewer-locations: no other disc in service at <loc> holds <n> of its pack(s); 'lcsas stage --for-location <loc>' and a burn put them back"` |
| `disc deprecate` / `disc destroy [--lost]`    | `NOTE` (per disc)              | `"disc at <loc> recorded as deprecated (out of service)"` / `"… as destroyed"` / `"… as lost (whereabouts unknown)"` |
| last in-service disc recorded gone            | `NOTE` (lost volume)           | `"auto-deprecated: last in-service disc <deprecated\|destroyed\|lost> at <loc>"` |
| `catalog import-receipts` (verify pass/fail)  | `VERIFY_PASS` / `VERIFY_FAIL` / `VERIFY_FAIL_REBURN` + `BURN_RECEIPT_IMPORTED` | receipt filename; JSON provenance (iso_sha256, burn_date, session_id, device, verify_passed) |
| `catalog validate` (PASS/FAIL)                | **none** — see *Gaps*          | n/a                                         |
| `catalog rebuild`                             | merges `volume_events` rows from the disc catalogs (no synthetic "rebuilt" event) | n/a |
| `loc move` (`cmd_location`, out of category)  | `LOCATION_MOVE` (record-keeping precedent) | `<free text>`                  |

Events are inserted by `add_event` (`src/lcsas/db/volume_events.py`),
called by the `VolumeLifecycle` events (`src/lcsas/db/lifecycle.py`) among others.  Queries:
`get_events_for_volume`, `get_event`
(`src/lcsas/db/volume_events.py`).

**Gaps:**
- `lcsas catalog validate` does **not** automatically record a
  `VERIFY_PASS`/`VERIFY_FAIL` against the validated volume.  An
  owner running it as a periodic media-rot check must follow up
  with `lcsas verify --mark-verified`/`--mark-failed` to leave an
  audit trail.
- `lcsas catalog rebuild` does not record a synthetic event marking
  "catalog reconstructed from discs" — there is no first-class
  way to query when the master catalog was last rebuilt other than its
  filesystem mtime.

**Source refs:**
- `src/lcsas/db/schema.py` — `volume_events` DDL
- `src/lcsas/db/volume_events.py` — CRUD + `VALID_EVENT_TYPES`
- `src/lcsas/db/lifecycle.py` — automatic `NOTE` insertion on
  status transitions