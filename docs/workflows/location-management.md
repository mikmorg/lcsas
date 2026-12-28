# Location Management & Multi-Copy Sync

LCSAS treats *physical location* as a first-class catalog dimension. Every burned
disc is tagged with the location where it is kept — home safe,
bank deposit box, off-site colocation, "in transit" — and the catalog tracks
each `(volume, location)` pair as an independent **disc** (one `volume_copies`
row). This lets the same volume exist at N places, and lets LCSAS reason
about which locations are *behind* on archival relative to the mirror.

Multi-copy redundancy is built on two tables: `locations` (the registry of
named places) and `volume_copies` (the M:N join of "which volume has a disc
where", with status `ACTIVE` / `DEPRECATED` / `DESTROYED`). To bring a lagging
location up to parity, LCSAS computes the *delta* of packs missing at that
location and stages a fresh set of ISO images containing just those packs —
the `--for-location` flow. The same staging+burn pipeline is reused, so
delta burns are physically indistinguishable from initial burns once the
disc is in hand.

## Table of contents

1. [`lcsas location add`](#lcsas-location-add)
2. [`lcsas location list`](#lcsas-location-list)
3. [`lcsas location status`](#lcsas-location-status) (and `lcsas location discs`, `lcsas location copies`)
4. [`lcsas location move`](#lcsas-location-move) (and `lcsas location merge`)
5. [`lcsas disc deprecate` / `lcsas disc destroy`](#lcsas-disc-deprecate--lcsas-disc-destroy) (and `lcsas disc reinstate`)
6. [Multi-copy sync via `--for-location`](#multi-copy-sync-via---for-location)
7. [How `volume_copies` and `locations` interact](#how-volume_copies-and-locations-interact)
8. [Gaps & multi-copy edge cases](#gaps--multi-copy-edge-cases)

---

## `lcsas location add`

**Purpose:** Register a named location so disc records (`volume_copies` rows)
can reference it via foreign key.

**Choosing the name:** the name is printed on the estate card and on the
discs, so give an offsite location a neutral name (`offsite`, not the
name or address of the place) that tells whoever finds a disc nothing
about where the other discs are kept.

**Prerequisites:**
- `--config` pointing at a valid LCSAS config (the command refuses to run
  without it — the config check at the top of `cmd_location()`,
  `src/lcsas/cli/commands/location.py`).
- Writable catalog at `config.db_path` (or `--catalog` override).

**Steps:**
1. Argparse defines the `location add <name> [--description …]` subcommand
   (the `location` subparser block in `build_parser()`,
   `src/lcsas/cli/parser.py`).
2. `cmd_location()` dispatches to the `"add"` branch.
3. The name is sanitized with `sanitize_name(..., "location name")`
   (in the `"add"` branch of `cmd_location()`) to strip path-unsafe
   characters.
4. `create_location(conn, name, description)`
   (`src/lcsas/db/locations.py`) inserts a row into `locations`
   (PK = `name` — the `locations` table DDL in `src/lcsas/db/schema.py`).
5. A name already registered is not an error: it logs `Location <name>
   is already registered.` and exits 0 (#968: `lcsas init` registers the
   config's `[defaults] location`, so the documented `location add` of
   it finds it there).
6. On success, logs `Added location: <name>` (the `"add"` branch of
   `cmd_location()`).

**Expected outcome:** A new row in `locations` with `name`, default empty
`description`, and `created_at` set to the current UTC time (ISO-8601, #730). Future `volume_copies`
inserts may now reference this name (FK
`volume_copies.location → locations.name` — the `volume_copies` table DDL
in `src/lcsas/db/schema.py`).

**Variant axes that apply:**
- Multi-copy — the entire feature exists to enable >1 copy across locations.
- Multi-repository — locations are global, not per-repository; all repositories
  share the same location namespace.

**Test coverage:**
- Existing: `tests/unit/test_db_locations.py::TestLocationCRUD::test_create_and_get`,
  `test_duplicate_raises`, `test_ensure_creates_if_missing`.
- Gap: no CLI-level test covers `sanitize_name` rejecting bad input from
  `location add`.

**Source refs:**
- `build_parser()` (`location` subparser) and the `"add"` branch of
  `cmd_location()` in `src/lcsas/cli/commands/location.py` and `src/lcsas/cli/parser.py`
- `create_location()` in `src/lcsas/db/locations.py`
- the `locations` table DDL in `src/lcsas/db/schema.py`

---

## `lcsas location list`

**Purpose:** Enumerate every registered location alongside a coverage
summary (volume count, pack count, packs behind the whole archive).

**Prerequisites:**
- `--config` with a readable catalog.

**Steps:**
1. Parser registers the bare `location list` subcommand
   (the `location` subparser block in `build_parser()`).
2. `cmd_location()` enters the `"list"` branch
   (`src/lcsas/cli/commands/location.py`).
3. `list_locations(conn)` returns all rows ordered by name
   (`src/lcsas/db/locations.py`).
4. If the table is empty, logs `No locations registered.` and returns 0
   (the `"list"` branch of `cmd_location()`).
5. `get_location_summary(conn)` returns one row for every registered
   location: its in-service discs, the packs held there, and
   `missing = archived - held` (`src/lcsas/db/queries.py`). A pack is
   held at a location when an `ACTIVE` disc there belongs to a durable
   (`BURNED`/`VERIFIED`/`CONSOLIDATING`) volume that links it and the
   pack is not pruned (`HELD_AT_LOCATION` in
   `src/lcsas/db/pack_copies.py`, #680). `location status` and
   `stage --for-location` use the same rule, so all three agree.
6. The handler emits one line per location with a status of
   `all current`, `holds every burned pack` (when some packs are on no
   disc at all) or `<N> packs behind` (the `"list"` branch of
   `cmd_location()`). A location with no disc in service shows every
   archived pack as behind. Under a location that holds packs, a second
   line says how many of them are on one disc in service there, on two, and
   on three or more: `copies: 95 packs on 1 disc, 210 on 2, 0 on 3 or more`
   (#1322, `copies_histogram` in `src/lcsas/db/pack_copies.py`). When some
   packs are only on discs whose last check failed, a third line says how
   many (`failed_discs` in `src/lcsas/db/disc_failures.py`). A last line counts the packs on no disc at
   all, staged or not (#968).

   The packs of a retired repository that a location lacks are counted
   apart (#1318, `retired_packs_missing` in `src/lcsas/db/queries.py`):
   no stage burns them again, so they are not "behind". The status then
   ends `, lacks <N> of a retired set`, and a line after the list says
   `<location> lacks <N> pack(s) of the retired set '<name>': restore it
   from <location that holds all of it>.` `lcsas status` says the same
   sentence and no longer asks for a re-burn on their account, and the
   estate card prints it in WHERE THE DISCS ARE in place of "do not hold
   every backup".

**Expected outcome:** One line per registered location:
`<name>  <N> volumes, <M> packs, all current | holds every burned pack | K packs behind`,
then `<N> pack(s) are on no disc at all, ...` when there are any.

**Variant axes that apply:**
- Multi-copy — coverage "behind" only makes sense once two or more
  locations exist.
- Multi-repository — pack counts pool every repository because
  `get_location_summary` doesn't filter by repository.

**Test coverage:**
- Existing: `tests/unit/test_location_queries.py` covers
  `get_location_summary` directly; `tests/unit/test_db_locations.py::
  TestLocationCRUD::test_list_locations` covers ordering.
- `tests/unit/test_location_held.py` checks that `location list`,
  `location status` and `stage --for-location` agree after a
  consolidation, and that a location with no disc is not "all current".

**Source refs:**
- the `location` subparser in `build_parser()` and the `"list"` branch of
  `cmd_location()` in `src/lcsas/cli/commands/location.py` and `src/lcsas/cli/parser.py`
- `list_locations()` in `src/lcsas/db/locations.py`
- `get_location_summary()` in `src/lcsas/db/queries.py`

---

## `lcsas location status`

**Purpose:** Show a detailed coverage report for one location — exactly
which packs are present there, which ones are missing, grouped by repository.

**Prerequisites:**
- `--config` with a readable catalog.
- The location must exist in the registry (no explicit check; missing
  locations return empty sets rather than raising).

**Steps:**
1. Parser registers `location status <name>`
   (the `location` subparser block in `build_parser()`).
2. `cmd_location()` enters the `"status"` branch
   (`src/lcsas/cli/commands/location.py`).
3. `get_packs_at_location(conn, name)` returns the set of `pack_id` row ids
   of packs held at this location: not pruned, and linked to a durable
   volume with an `ACTIVE` disc there (`HELD_AT_LOCATION`,
   `src/lcsas/db/pack_copies.py`, #680).
4. `get_packs_missing_at_location(conn, name)` returns Pack rows that
   are archived (not pruned, on a durable volume) but **not** held at
   this location (`src/lcsas/db/queries.py`).
5. The handler logs the totals, then bins missing packs by repository
   and reports `<name>: <N> packs (<size> GB)`, then the packs on no
   disc at all, as `location list` does
   (the `"status"` branch of `cmd_location()`).

**Expected outcome:** Output of the form

```
Location: Offsite_Safe
  Packs archived here: 1245
  Packs missing: 73
    family: 52 packs (5.4 GB), the oldest recorded 2026-03-01, 45 days ago
    work: 21 packs (1.9 GB), the oldest recorded 2026-04-02, 13 days ago
```

**Variant axes that apply:**
- Multi-copy — the report is meaningless for a single-location setup
  (always "0 missing").
- Multi-repository — output is grouped per repository, so an archive with
  several repositories shows one line per repository.

**Test coverage:**
- Existing: `tests/unit/test_location_queries.py::TestLocationQueries`
  covers `get_packs_at_location` and `get_packs_missing_at_location`
  exhaustively (empty, partial, full coverage).
- `tests/integration/test_location_messages.py` (one line for each
  repository, by name) and `tests/integration/test_cli_refusals.py` (an
  unknown location is an error).

**Source refs:**
- the `location` subparser in `build_parser()` and the `"status"` branch
  of `cmd_location()` in `src/lcsas/cli/commands/location.py` and `src/lcsas/cli/parser.py`
- `get_packs_at_location()` and `get_packs_missing_at_location()` in
  `src/lcsas/db/queries.py`

---

## `lcsas location copies`

**Purpose:** Say how many discs at one location hold each pack (#1322).
`location list` gives the totals for 1, 2, and 3 or more; this command gives
them for each number, with sizes. For each repository it then gives the
fewest copies that any pack of its newest backup has there: with 2 or more,
one bad disc at that location loses nothing of that backup.

```bash
lcsas location copies Bank_Box
lcsas location copies Bank_Box --repo family
lcsas location copies Bank_Box --packs --max 1
```

- `--repo NAME`: only that repository.
- `--max N`: only packs on N discs or fewer.
- `--packs`: one line for each pack, the fewest copies first: the start of
  its pack ID, its repository, its size, the number of copies, and the
  labels of the discs there that hold it. A label with two discs there says
  `(2 discs)`.

A copy is a disc in service at the location, of a volume that is burned.
A disc whose last check failed is still counted, until you record it as
destroyed or deprecated; one line says how many packs are only on such
discs and names them, and `--packs` marks each: `(last check failed)`.
Volumes that wait to be burned are not counted.

Which packs the newest backup needs is in the mirror, behind the password.
Without the config, the mirror or the repository's `password_file`, the
command says that it cannot tell, and shows the rest.

**Prerequisites:** a readable catalog, as for `location discs`.

**Test coverage:** `tests/unit/test_extra_copies_1322.py::TestLocation`.

**Source refs:** `_log_copies_at` and `_newest_backup_copies` in
`src/lcsas/cli/commands/location.py`; `pack_discs` in
`src/lcsas/db/pack_copies.py`.

---

## `lcsas location discs`

**Purpose:** List the discs kept at one location (#1097): `location
status` gives pack counts only. Each disc in service or deprecated (a
deprecated disc is still physically there) is listed with its label, its
status word (`in service`, `deprecated`), its disc number, its burn
date, the date it was last read back (`never` when no read-back is
recorded) and its media batch (`-` when none is recorded). Two discs of one
volume at the location are two lines, told apart by the disc number
(schema v11, #969). META discs recorded there (`lcsas meta record`) are
listed after the data discs. Destroyed and lost disc records are no longer
there: they are counted on one line, not listed.

**Prerequisites:** a readable catalog (`--catalog` alone suffices; like
`list` and `status` it is a read: no config, no catalog lock, no
migration, #1096). An unknown location is refused and exits 1.

**Source refs:** `_log_discs_at` (`src/lcsas/cli/commands/location.py`),
`discs_at_location` and `disc_status_word`
(`src/lcsas/db/volume_copies.py`); tests:
`tests/unit/test_location_discs.py`.

---

## `lcsas location move`

**Purpose:** Update the catalog when a physical disc is moved between two
registered locations (e.g. quarterly rotation from `Home_Safe` to
`Bank_Vault`).

**Prerequisites:**
- Both source and destination locations must exist (FK on
  `volume_copies.location` — the `volume_copies` table DDL in
  `src/lcsas/db/schema.py`).
- An `ACTIVE` `volume_copies` row must exist for
  `(volume_id, from_location)`.
- When more than one in-service disc of the volume is at the source,
  `--disc-number N` names the one moved (`lcsas location discs <from>`
  shows the numbers); without it the command is refused and moves
  nothing. The destination may already hold discs of this volume: since
  schema v11 (#969) each disc is its own row, so it simply joins them.
- `location move LCSAS_META --from A --to B` moves a META disc record
  (`lcsas meta record`), with `--disc-number` when several are at A.

**Steps:**
1. Parser registers `location move <volume_label> [--from <a>] --to <b>`
   (the `location` subparser block in `build_parser()`).
2. `cmd_location()` enters the `"move"` branch
   (`src/lcsas/cli/commands/location.py`).
3. `get_volume_by_label(conn, args.volume_label)` resolves the label to
   a `Volume` row; missing labels log an error and return 1
   (the `"move"` branch of `cmd_location()`).
   Without `--from`, `_only_disc_location()` takes the one location
   that holds the volume's discs in service (#1009); a volume with none,
   or with discs at several places, logs an error naming them and
   returns 1, changing nothing.
4. `move_volume_copy(conn, volume_id, from_location, to_location,
   disc_number=...)` picks the one in-service disc (`select_disc`) and
   issues an `UPDATE volume_copies SET location = ?, notes = … WHERE
   id = ?` (`src/lcsas/db/volume_copies.py`).
5. The append-only audit string `Moved from <a> on <ts>\n` is
   concatenated into `notes` for trace-ability, and a `LOCATION_MOVE`
   row (from/to serialised into `detail`) is inserted into
   `volume_events` in the same transaction (issue #16,
   `move_volume_copy()`).
6. No in-service disc at `from_location`, or several and no
   `--disc-number`, raises `ValueError` (`DiscChoiceError`) naming the
   disc numbers (`select_disc()`).
7. The `LOCATION_MOVE` detail carries the `disc_number`.
8. On success, the handler logs `Moved <label>: <a> → <b>`, with
   ` (disc number N)` after the label when another disc of the volume
   is recorded at either place (`_move()` in
   `src/lcsas/cli/commands/location.py`).

**Expected outcome:** A single `volume_copies` row mutated in place —
`location = to`, `notes` extended with the move record — plus one
`LOCATION_MOVE` row in `volume_events`. No new disc row is
created; the disc retains its `burn_date` and `media_serial`. (The hash of
the ISO image is the volume's, `volumes.iso_sha256`, since schema v13.)
`volumes.location` is not changed: it is the location the volume was
staged for, not where its discs are (see
[How `volume_copies` and `locations` interact](#how-volume_copies-and-locations-interact)).

**Merging two locations: `lcsas location merge FROM INTO [--yes]`**
(#1009). Every disc, META disc and event recorded at `FROM` is moved to
`INTO`, which may already hold discs of the same volumes (each disc keeps
its own row and number), and `FROM` is removed. It asks first unless
`--yes` (without a terminal it needs `--yes`), naming the volumes with
discs at both. Each in-service disc moved gets a note and a
`LOCATION_MOVE` event (`"merged": true`); notes written before the merge
still name `FROM`. Config files naming `FROM` are listed so the owner can
edit them (`merge_location()` in `src/lcsas/db/locations.py`, `_merge` in
`src/lcsas/cli/commands/location.py`; tests:
`tests/unit/test_location_merge.py`).

**Variant axes that apply:**
- Multi-copy — the entire workflow is multi-copy-specific.
- OS — none; pure catalog mutation, no disc handling.

**Test coverage:**
- Existing: `tests/unit/test_db_volume_copies.py` covers
  `move_volume_copy` happy-path and duplicate-destination paths;
  `tests/unit/test_cli_location.py::TestCmdLocation::test_location_move_nonexistent_volume`
  covers the missing-label error path.
- Gap: no test covers the "no `ACTIVE` disc at source" branch via CLI;
  no test checks that `notes` accrues across multiple moves.

**Source refs:**
- the `location` subparser in `build_parser()` and the `"move"` branch of
  `cmd_location()` in `src/lcsas/cli/commands/location.py` and `src/lcsas/cli/parser.py`
- `move_volume_copy()` and `select_disc()` in
  `src/lcsas/db/volume_copies.py`

---

## `lcsas disc deprecate` / `lcsas disc destroy`

**Purpose:** Record the *fate* of a single disc when it is damaged, taken
out of service, destroyed, or lost. `deprecate` marks a disc as out of
service but still present (a deprecated disc); `destroy` marks it as gone.
`destroy --lost` marks a disc whose whereabouts are unknown (a lost disc):
it is recorded with the same `DESTROYED` disc status, and the volume's
events say "lost". All three mutate one `volume_copies` row (by
`(volume_label, location)`, plus `--disc-number N` when several discs of
the volume are there), leaving every other disc untouched. `destroy
--lost` asks first unless `--yes`, and says how to put the disc back in
service if it turns up. With the label `LCSAS_META` the three record a
META disc's fate (`meta_discs`).

**Prerequisites:**
- `--config` with a writable catalog.
- The volume label must resolve to a `Volume` row. `deprecate` requires
  an `ACTIVE` `volume_copies` row for `(volume, location)`; `destroy`
  accepts a disc row in any status.

**Steps:**
1. Parser registers `disc deprecate <volume_label> <location>` and
   `disc destroy [--lost] <volume_label> <location>` (both positional)
   in `build_parser()`.
2. `cmd_copy` resolves the label with `get_volume_by_label`; a missing
   label logs an error and returns 1.
3. It dispatches to `deprecate_copy(conn, volume_id, location)` or
   `destroy_copy(conn, volume_id, location, lost=...)`
   (`src/lcsas/db/volume_copies.py`), which flip the disc's `status` to
   `DEPRECATED` / `DESTROYED` and write one `NOTE` event for the disc:
   `disc at <location> recorded as deprecated (out of service)`,
   `... recorded as destroyed` or `... recorded as lost (whereabouts
   unknown)`. The disc status stays `DESTROYED` for a lost disc (Q38),
   and the row's `lost` column tells it apart (schema v11; `retired_at`,
   the date, since v13). The note is for people: no code reads it. A `ValueError` (no matching
   disc — no `ACTIVE` disc for `deprecate`, no disc row at all for
   `destroy`) is logged and returns 1.
4. **Lost disc:** with `--lost`, `cmd_copy` warns that the disc may be in
   a stranger's hands: like every data disc it carries the disc catalog in
   plain text and every repository's locked key files, so whoever has it
   can try to guess the passwords offline (see
   [`DISC_CONFIDENTIALITY.md`](../DISC_CONFIDENTIALITY.md)).
5. **Lost volume:** if that was the volume's *last* in-service disc, the
   volume is now a lost volume. The catalog records it as `DEPRECATED`
   with `deprecated_cause` `last-disc-lost`, and writes a `NOTE` event
   that says so (there is no `LOST` status, see [ADR 0003](../adr/0003-lost-volumes-are-not-a-schema-state.md)),
   and every owner display shows it as `LOST`. `cmd_copy` warns and lists,
   by repository:
   - the packs that are now on no disc in service, only in the mirror
     (`get_lost_volume_packs` in `src/lcsas/db/queries.py`, the same rule
     as the `lcsas stage` pool): the next `lcsas stage` burns them again
     onto a new volume, except those that a volume not burned yet holds
     already, which a stage leaves out while it waits; that volume is
     named (`waiting_packs_of`, #1215);
   - separately, as `DATA LOSS`, any pack that was also pruned from the
     mirror: neither the mirror nor any disc in service holds it, so an
     older snapshot that still needs it can no longer be fully restored.

   It then suggests `lcsas stage --for-location <location>` to bring that
   location back up to date.  With a collection kept there, it counts and
   stages the sets that collection lists and those the volume held; a set
   the location never had is left out (`to_catch_up` in
   `src/lcsas/config/restage.py`, #1302).  For packs on a volume staged for that
   location and not burned yet, it names that volume's own step (burn it,
   import its receipt, or abort it) instead, whether or not the volume
   that lost the disc still has another one.

**Expected outcome:** One `volume_copies` row transitions to
`DEPRECATED` / `DESTROYED` and one `NOTE` event records the disc's fate.
Losing the last in-service disc makes the volume a lost volume (recorded
`DEPRECATED`, shown `LOST`), so the redundancy report and the deprecation
guard stop counting it, and its packs re-enter the next `lcsas stage`.

**Variant axes that apply:**
- Multi-copy — the command is only meaningful once a volume has discs
  at several locations; with a single disc, `destroy` makes the volume
  a lost volume.
- Multi-repository — operates on a volume label, independent of repository.

**Undo: `lcsas disc reinstate <volume_label> <location>
[--disc-number N] [--yes]`** (#1097). A disc found again, or a mistyped
`deprecate`/`destroy`, is put back in service: the same row, the same
disc number, with `lost` cleared; its history stays in the volume's
events. It asks first unless `--yes` (without a terminal it needs
`--yes`), then `reinstate_copy` (`src/lcsas/db/volume_copies.py`) sets the
row `ACTIVE` and writes the `NOTE` `disc at <location> put back in service
(it was deprecated|destroyed|lost)`. The note does not start with `disc at
<location> recorded as`, so `get_disc_retired_at` and the receipt guard
(#666) do not read it as a fate. A lost volume comes back in service
through the lifecycle event `disc_back_in_service` (ADR 0003 §6), as
`BURNED`, not `VERIFIED`: nothing read the disc. A disc that was lost
also loses its `last_verified_at`, so `status --stale-discs` lists it
first until it is read back. A volume deprecated by consolidation stays
`DEPRECATED`. A disc in service, or none recorded there, is refused.
Tests: `tests/unit/test_reinstate_disc.py`; the #891 table row "the disc
at Home is put back in service".

**Source refs:**
- `build_parser()` (`disc` subparser), `cmd_copy`, `_reinstate`,
  `_print_lost_volume_packs` (`src/lcsas/cli/commands/copy.py` and `src/lcsas/cli/parser.py`)
- `src/lcsas/db/volume_copies.py` (`deprecate_copy`, `destroy_copy`, `reinstate_copy`)

---

## Multi-copy sync via `--for-location`

**Purpose:** Bring a lagging location up to parity with the mirror
by staging and burning *only* the packs that location is missing.

**Prerequisites:**
- The target location is already registered (`lcsas location add`). As of
  issue #19, `lcsas burn --location <name>` rejects unknown names rather
  than silently registering them; pass `--create-location` to opt into
  creation during burn.
- The catalog contains the full set of packs (i.e. `lcsas scan` has run
  against the live mirrors).
- Enough free disk space in the staging area (`config.staging_path`) to
  hold the delta ISO images plus ECC overhead (the disk-space pre-flight in
  `BurnOrchestrator.stage()`, `src/lcsas/burn/orchestrator.py`).

**Steps:**

1. **Entry point:** `lcsas stage --for-location <name>` — explicit flag
   (the `--for-location` option on the `stage` subparser in
   `build_parser()`, `src/lcsas/cli/parser.py`). `cmd_stage()` passes
   `for_location=args.for_location` into `BurnOrchestrator.stage()`.
   Burn the resulting session with
   `lcsas burn --session <id> --location <name>` to tag the burned discs
   with that location.

2. `BurnOrchestrator.stage()` receives `for_location` and routes pack
   selection through `_gather_packs_for_staging`
   (`src/lcsas/burn/orchestrator.py`).

3. `_gather_packs_for_staging()` calls
   `get_unarchived_or_missing_at_location(conn, location)`
   (`src/lcsas/db/queries.py`). This returns:
   - packs not on any volume yet, **plus**
   - packs that are on some volume but have **no** `ACTIVE`
     `volume_copies` row at the target location.

4. If `repo_ids` were also passed, the result is intersected with that
   set (the repository filter at the end of `_gather_packs_for_staging()`).

5. Raises `NothingToStageError("No packs need staging.")` (a
   `ValueError`) if the location is already up to date
   (`BurnOrchestrator.stage()`). The CLI prints the message and exits 0
   (#1221).
   If the packs the location lacks are on never-burned volumes staged
   for it (step 3 leaves those out, #642), the message says so instead:
   "No packs need staging for <location> now, but <location> is not up
   to date: ...", with the volumes, their burn sessions and, as the
   hint, the step for each: burn it, import its receipts, or abort it
   (#1318), and the CLI exits 1.

6. The remaining pipeline is identical to a fresh burn: FFD bin-pack
   (`plan_volumes()` in `src/lcsas/burn/planning.py`), staging-dir build with
   disc catalog injection, ISO image mastering via xorriso, ECC via
   DVDisaster, then `burn_session()`. One difference (#1292): the new
   discs carry only the snapshots whose packs are all on discs in
   service at this location or in this burn session, and their pack
   lists (`LCSAS_PACKS.txt`) name only those discs. A pack that only
   another location's discs hold does not count, so the discs a
   location keeps restore every snapshot they name on their own. This
   holds for each repository the stage stages, and for those
   repositories the #946 check that refuses a stage while another
   session waits counts only sessions staged for the same location.
   For the other repositories, and in a stage with no location, a disc
   at any location counts and the #946 check counts sessions waiting
   at every location, as before. Consolidation (`lcsas consolidate
   --execute`) does not apply this rule, `--location` or not: its new
   discs may name snapshots, and pack-list labels, that need another
   location's discs.

7. `burn_session(..., location=<name>)`
   (`BurnOrchestrator.burn_session()`) burns each ISO image and calls
   `add_volume_copy(conn, volume_id, location)`
   (`src/lcsas/db/volume_copies.py`). The UPSERT means re-running the
   burn at the same location is idempotent: it updates `burn_date`
   instead of failing.

8. For re-burns of a volume that is already `VERIFIED` at another
   location, `burn_session` deliberately skips the
   `VERIFIED → BURNING → VERIFIED` status churn and just records a new
   disc (the `is_reburn` path in `BurnOrchestrator.burn_session()`).

**Expected outcome:** New `volume_copies` rows linking the delta-volume(s)
to the target location, with `status = 'ACTIVE'`. The original volumes
(those satisfying other locations) are untouched in their statuses;
new discs are burned **only** for the delta, never duplicating
discs already at the target.

**Variant axes that apply:**
- Media type — delta size determines how many discs are needed; small
  deltas can fit on a single BD25 even when the original archive used
  MDISC100.
- Multi-copy — the entire feature is multi-copy.
- Multi-repository — `--repo` filters the delta to a subset of repositories;
  see step 4.
- Optical drive count — irrelevant to selection, relevant to burn-loop
  pacing (one drive = serialized burns).
- ECC — always on for production media types; implicitly skipped for TEST_*.
  Has no effect on pack selection.
- Storage stage — sync targets the discs only.

**Test coverage:**
- Existing:
  - `tests/unit/test_session_pipeline.py::test_stage_for_location_unarchived`
    — staging into a brand-new location.
  - `tests/unit/test_session_pipeline.py::test_stage_for_location_delta`
    — staging the delta when some packs already exist at the target
    location.
  - `tests/unit/test_cross_location_restore.py` — restoring with discs
    spread across locations.
  - `tests/unit/test_location_queries.py` — exhaustive coverage of
    `get_unarchived_or_missing_at_location`.
- Gap: no integration test covers an end-to-end
  `stage --for-location` → `burn --session --location` pair where the
  staging filter and the discs' location tag share a name.

**Source refs:**
- the `--for-location` flag in `build_parser()` and `cmd_stage()` in
  `src/lcsas/cli/commands/stage.py` and `src/lcsas/cli/parser.py`
- `BurnOrchestrator.stage()`, `burn_session()`, and
  `_gather_packs_for_staging()` in `src/lcsas/burn/orchestrator.py`
- `get_unarchived_or_missing_at_location()` in `src/lcsas/db/queries.py`
- `add_volume_copy()` (UPSERT) in `src/lcsas/db/volume_copies.py`

---

## How `volume_copies` and `locations` interact

The two tables form a small star schema around the physical world
(see [`docs/architecture.md`](../architecture.md) for the full catalog
schema):

```
locations                volume_copies                  volumes
---------                -------------                  -------
name (PK)  ◀─────FK──── location                       volume_id (PK)
                          volume_id     ─────FK────▶
                          status (ACTIVE|DEPRECATED|DESTROYED)
                          burn_date
                          media_serial
                          uuid, lost      (schema v11)
                          retired_at, reinstated_at
                                          (schema v13)
```

The hash of the ISO image is not here: every disc of a volume is burned
from one image, so it is `volumes.iso_sha256` since schema v13.

Key behaviours derived from the schema (the `locations` and
`volume_copies` table DDL in `src/lcsas/db/schema.py`):

- `locations.name` is the primary key, used directly as the foreign key
  in `volume_copies` and `volume_events`. `lcsas location
  rename` updates them all in one transaction.
- `volumes.location` is the location the volume was **staged for**
  (`stage --for-location`, a collection's location, or
  `[defaults] location`; the DDL default is `Home_Shelf`). Where the
  volume's discs are is `volume_copies`, one row for each disc. The two
  can differ, and that is not a contradiction: `location move` moves a
  disc (its `volume_copies` row) and leaves `volumes.location` as it was
  staged; a volume burned at a second location has one `volumes.location`
  and two `volume_copies` rows. `location rename` updates both
  (`rename_location()` in `src/lcsas/db/locations.py`). LCSAS reads
  `volumes.location` only for volumes not burned yet (STAGING/BURNING:
  "staged for" in `lcsas status`, and the `--for-location` delta); to
  find a disc, read `volume_copies` (#958, `recovery/docs/FORMAT.txt`).
- Each `volume_copies` row is one disc, with its own number (`id`)
  and `uuid` (schema v11, #969). Until v10 the table was
  `UNIQUE(volume_id, location)`, and a new disc at a location overwrote
  the row of the disc there, even a destroyed or lost one. Now
  `add_volume_copy` always inserts a row; when exactly one in-service
  disc of the volume is at that location, it is the disc replaced:
  marked deprecated, with the note `disc at <location> recorded as
  deprecated (replaced by disc number N, burned <date>)`. A destroyed or
  lost disc's row is never touched (`add_volume_copy()` in
  `src/lcsas/db/volume_copies.py`).
- Volumes can transition through their own lifecycle
  (`STAGING → BURNING → BURNED → VERIFIED → DEPRECATED`)
  independently of their discs' statuses, with one exception: when a
  volume's last in-service disc is recorded gone, the volume becomes a
  lost volume, recorded as `DEPRECATED` and shown as `LOST`
  ([ADR 0003](../adr/0003-lost-volumes-are-not-a-schema-state.md)). A `VERIFIED` volume re-burned
  to a new location stays `VERIFIED`; only the new disc starts fresh
  (the `is_reburn` path in `BurnOrchestrator.burn_session()`,
  `src/lcsas/burn/orchestrator.py`). A lost volume burned again the same
  way, or given a disc by an imported receipt or `lcsas verify <label>
  --disc --location <where>`, is back in service: `VERIFIED` when the
  disc was verified, else `BURNED` (#726). A catalog from before that
  fix may show such a volume as `DEPRECATED` with a disc in service:
  `lcsas verify <label> --disc` (with that disc in the drive) puts it
  back in service as `VERIFIED` (#752). A volume deprecated by
  consolidation stays `DEPRECATED`.
- `volume_events` (table DDL in `src/lcsas/db/schema.py`) keeps an audit
  trail including a `LOCATION_MOVE` event type, and `move_volume_copy()`
  emits one atomically with the disc row's update (issue #16) — from/to are
  serialised into the event's `detail` column.
- `get_location_summary` computes "packs behind" against the *global*
  archived pack count (packs that are not pruned and are on a durable
  volume), so all locations are compared against the union of archived
  packs across every location — not against the live mirror. Pruned packs
  and packs on never-burned volumes are neither held nor behind.
- Disc rows (`volume_copies`) cascade-delete with the parent volume
  (`ON DELETE CASCADE` on `volume_copies.volume_id`,
  `src/lcsas/db/schema.py`); location rows
  do **not** cascade — `DELETE FROM locations` with live disc rows will
  raise an FK error.  `lcsas location rename <old> <new>` therefore adds
  the new name, repoints every disc record, audit event and volume in one
  transaction, and drops the old name; `lcsas location remove <name>`
  refuses while any disc record or audit event still names the location
  (#491), or a volume staged for it is not burned yet (#1227).  The config names locations too (`[defaults] location`, each
  `[collections.<name>] location`), which the catalog cannot change: a
  rename prints each config line that still names the old location, and
  `config check` reports a `[defaults] location` that is not registered
  (#968).  `lcsas location status <unknown>` is an error, not
  "0 archived / 0 missing".

---

## Gaps & multi-copy edge cases

The following are intentional or known limitations worth noting before
operating LCSAS in a multi-location production setup:

1. **`location move` is audit-logged (fixed in #16).**
   `move_volume_copy()` inserts a `LOCATION_MOVE` row into
   `volume_events` (from/to serialised into `detail`) in the same
   transaction as the `volume_copies` update, so audit consumers see
   every physical move.

2. **`location rename` and `location remove` (resolved, #491).**
   `rename_location()` and `delete_location()`
   (`src/lcsas/db/locations.py`) back the two CLI commands. Because
   `locations.name` is the FK target with no cascade, a rename repoints
   `volume_copies`, `volume_events` and `volumes` itself, in one
   transaction; a remove refuses while any disc record or audit event
   still names the location, or a volume staged for it waits for its
   first disc (#1227).

3. **`location move` swaps need `--disc-number` (fixed in schema
   v11, #969).** Until v10 the UNIQUE `(volume_id, location)` constraint
   meant swapping disc A (`Home` → `Vault`) and disc B of the same volume
   (`Vault` → `Home`) needed a third location to park one in. Now each
   disc is its own row: after the first move two discs are at `Vault`,
   and the second move names B with `--disc-number`.

4. **`location move` operates on `ACTIVE` discs only.**
   A `DEPRECATED` or `DESTROYED` disc at the source location is invisible
   to `move_volume_copy` and the command reports
   `No in-service disc of <label> at '<from>'`
   (the zero-row check in `move_volume_copy()`,
   `src/lcsas/db/volume_copies.py`). `lcsas disc reinstate` puts such a
   disc back in service; then move it.

5. **`--for-location` always pulls `is_pruned = 0` packs.**
   `get_unarchived_or_missing_at_location` filters out pruned packs
   (the `is_pruned = 0` predicate in its query,
   `src/lcsas/db/queries.py`), so a freshly-pruned pack cannot be
   re-burned to a lagging location even if it still exists on the live
   mirror. For off-site discs on a long rotation, run `--for-location`
   *before* `rustic forget --prune`.

6. **`lcsas burn --location` rejects unknown names (fixed in #19).**
   The CLI resolves `--location` via
   `resolve_location(conn, name, create=args.create_location)`
   (`src/lcsas/db/locations.py`). Unknown names abort with a
   "did you mean …?" hint computed by `difflib.get_close_matches`, so
   a typo in `lcsas burn --location Offsite_Safre` no longer mints a
   phantom row. An owner who actually wants a new location passes
   `--create-location` (or pre-register with `lcsas location add`).
   `burn_session()` still calls `ensure_location` defensively for
   non-CLI callers, but in the CLI path the row is guaranteed to exist
   by then.

7. **Per-location counts ignore volumes that are not durable** (the
   `HELD_AT_LOCATION` rule in `src/lcsas/db/pack_copies.py`): a
   `DEPRECATED` volume (for example one superseded by consolidation) or a
   never-burned one holds nothing, even while its disc records are still
   `ACTIVE`. A location whose discs have all been taken out of service
   shows as `0 volumes, 0 packs, <N> packs behind`, where N is every
   archived pack (#680). The location row remains in the registry until
   explicitly deleted.

8. **Recording a disc's fate is supported via `lcsas disc`.**
   The catalog layer's `deprecate_copy` / `destroy_copy`
   (`src/lcsas/db/volume_copies.py`) are wired into the CLI as
   `lcsas disc deprecate` and `lcsas disc destroy` (`cmd_copy` in
   `src/lcsas/cli/commands/copy.py`). Marking a damaged, destroyed or lost disc
   (`disc destroy --lost`) no longer requires a Python REPL or direct
   SQL — see the [`lcsas disc`](#lcsas-disc-deprecate--lcsas-disc-destroy)
   section. `location move` never takes a disc out of service, so only
   `lcsas disc` can make a volume a lost volume.

9. **`media_serial` holds the disc's media batch (#1097).**
    The schema reserves `media_serial` and `last_verified_at` columns
    (the `volume_copies` DDL in `src/lcsas/db/schema.py`).
    `last_verified_at` is written at burn time — the
    `add_volume_copy()` call in `BurnOrchestrator.burn_session()`
    passes the post-burn verification timestamp — and surfaced via
    `lcsas status --stale-discs`. `media_serial` is the media batch
    (CONTEXT.md) the owner gives with `--media-batch NAME` to `lcsas
    burn` (stamped on the discs the run recorded, after the burn, by
    `stamp_media_batch_since`), `lcsas catalog import-receipts` and
    `lcsas verify --disc` / `--mark-verified` (`set_media_batch`, which
    also gives a disc recorded earlier its batch). A record that gives
    no batch never blanks one (FMA-04). `lcsas status --media-batch
    NAME` lists the discs of one batch (`discs_from_media_batch`).
