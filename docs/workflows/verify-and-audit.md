# Verify & Audit Workflows

A disc is only as trustworthy as the last time someone looked. Once a disc leaves the burner, slides into a sleeve, and gets locked in a safe-deposit box, the laws of media physics start working against it: organic dyes oxidize, M-Disc inorganic layers flake at microscopic scale, sleeves get bent, and humidity creeps in. The **Verify & Audit** layer of LCSAS is how the owner, and later the heirs, re-establish trust over time — pulling discs out of their boxes on a periodic cadence, reading them back, comparing the bits against the disc catalog burned alongside the data, and recording the result in a tamper-evident audit trail.

This document covers the observability/integrity commands and the policies that bind them:

- `lcsas verify <volume>` — read one disc back (or with `--iso` check its ISO image) and update its volume's status
- `lcsas verify --all` — re-read the disc of every `BURNED`/`VERIFIED` volume, one at a time (`--iso` to check their ISO images instead)
- `lcsas catalog validate <disc>` — disc/catalog filesystem cross-check
- `lcsas status` — at-a-glance archive inventory (`--stale-discs`, `--redundancy`)
- `lcsas session list` — list burn sessions
- `lcsas session abort` — abort a never-burned session and reclaim its packs
- Re-verification schedules — the owner schedule and the long-term schedule: how often to read discs back, and when to re-burn
- Reading the `volume_events` audit trail — the immutable lifecycle log

The integrity model has three layers that this doc threads together: the
**RS03 ECC** layer (repair bit-rotted sectors — with dvdisaster, else the
in-house `lcsas-ecc`, FMT-01), the **SHA-256** content layer (`verify`
compares a disc read back, or an ISO image, with the hash recorded when
it was staged), and the **`volume_events`** audit trail (record
the result immutably). See [`docs/architecture.md`](../architecture.md) and
[`docs/workflows/recovery-toolchain.md`](recovery-toolchain.md) for the full
disc-integrity / tier story.

For the meaning of status strings (`STAGING`, `BURNING`, `BURNED`,
`VERIFIED`, `DEPRECATED`, `DESTROYED`) and event types (`VERIFY_PASS`,
`VERIFY_FAIL`, `VERIFY_FAIL_REBURN`, `ECC_REPAIR`, `LOCATION_MOVE`,
`CONDITION_CHECK`, `BURN_RECEIPT_IMPORTED`, `NOTE`), see
`src/lcsas/db/volume_events.py` (`VALID_EVENT_TYPES`) and the schema in
`src/lcsas/db/schema.py` (schema v12).  Owner displays also show
`LOST`, which is never stored: a lost volume (a burned volume with no disc
left in service) is recorded as `DEPRECATED` plus an `auto-deprecated:`
`NOTE` event, and `get_lost_volume_ids` in `src/lcsas/db/queries.py` is the
one place that decides it
([ADR 0003](../adr/0003-lost-volumes-are-not-a-schema-state.md)).

## Table of contents

1. [`lcsas verify <volume>` — single-volume verification](#lcsas-verify-volume--single-volume-verification)
2. [`lcsas verify --all` — batch re-verification](#lcsas-verify---all--batch-re-verification)
3. [`lcsas catalog validate` — disc/catalog cross-check (companion command)](#lcsas-catalog-validate--disccatalog-cross-check-companion-command)
4. [`lcsas status` — inventory dashboard](#lcsas-status--inventory-dashboard)
5. [`lcsas session list` — list sessions](#lcsas-session-list--list-sessions)
6. [`lcsas session abort` — abort a never-burned session](#lcsas-session-abort--abort-a-never-burned-session)
7. [Re-verification schedules](#re-verification-schedules)
8. [Reading the `volume_events` audit trail](#reading-the-volume_events-audit-trail)

---

## `lcsas verify <volume>` — single-volume verification

**Purpose:** Re-confirm that one specific volume (identified by its label) still reads back cleanly from a disc (the default) or, with `--iso`, from its ISO image, then record the result on the volume's permanent event log. This is the per-disc workhorse: it is what you run when you pull a single disc out of the safe and want to know "is this still good?"

**Prerequisites:**
- Catalog initialized (`lcsas init`); `catalog.db` (or `--catalog` / `config.db_path`) exists.
- Volume label is registered in the catalog (`volumes.label`).
- Either:
  - A burned disc in an optical drive at `--device` (default `/dev/sr0`): the default (#1009; before rc15 plain `verify` checked the ISO image), **or**
  - With `--iso`: a reachable ISO image (`--iso PATH`, or a bare `--iso` for the one recorded in the latest `session_volumes` row), **or**
  - A `--mark-verified` / `--mark-failed` flag for the split-machine / remote workflow where the verification was performed on a different host.
- `xorriso` binary on `$PATH` to read a disc; `dvdisaster` binary on `$PATH` if performing ECC verification of an ISO image (`--iso`).

**Steps:**
1. Argparse registers `verify` with optional positional `volume_label` plus `--iso [PATH]`, `--disc` (the default, accepted for scripts; not with `--iso`), `--device`, `--mark-verified`, `--mark-failed`, `--detail`, `--all`, `--location`, `--disc-number` (`build_parser()`, `src/lcsas/cli/parser.py`).
2. Dispatch routes `args.command == "verify"` to `cmd_verify` (`src/lcsas/cli/commands/verify.py`).
3. `cmd_verify` loads config and acquires a `locked_connection` against the resolved catalog path, then runs `ensure_schema` (schema v12) (`cmd_verify`, `src/lcsas/cli/commands/verify.py`).
4. If `--all` is set, control hands off to `_verify_all_disc`, or with `--iso` to `_verify_all` — see the next workflow.
5. Otherwise, look up the volume by label; bail if missing.
6. **Manual-marking branch (`--mark-verified`, `_mark_verified`):** only a `BURNED` or `STAGING` volume (not a lost one). A volume with no ACTIVE disc needs `--location` (#673): the disc is recorded there (ACTIVE, with the staged ISO's hash; `last_verified_at` stays empty, as nothing read the disc) and `closed_at` is set. Then `BURNED → VERIFIED` (or `STAGING → BURNING → VERIFIED`) and a `VERIFY_PASS` event at that location. A `--location` where the volume has no disc, while it has discs elsewhere, is refused. The owner's word stands in for a burn receipt, so the checks of `catalog import-receipts` apply (#1080): the location must be registered (it is never created), the disc belongs at the location the volume was staged for (`--allow-other-location`), the volume's stage finished (`--allow-incomplete-staging`), and an ISO hash is on record (`--allow-unhashed`). To check the disc itself instead, see `burn-iso --verify-only` in `burn-iso-portable.md`.
7. **Manual-marking branch (`--mark-failed`):** append a `VERIFY_FAIL` event with `detail` text; do not change status. The event names the disc that failed, as a disc check does (#1183): at `--location`, or at the one location where the volume has discs in service (several such locations and no `--location` is refused, and nothing is recorded); with several discs in service there, `--disc-number N` says which. A volume with no disc in service gets an event with no location, as before.
8. **ISO path:** with a bare `--iso`, look up the most-recent `session_volumes.iso_path` for the volume; bail, naming `--iso PATH` and the disc check, if none is recorded.  `lcsas verify --iso LABEL` (the label after the flag, so `--iso` took it as its PATH) is refused with the order to use: `lcsas verify LABEL --iso`.
9. Without `--iso` (the disc check): resolve which disc is in the drive (`--location`, or the volume's sole ACTIVE disc; a volume with no disc recorded needs `--location`, as `--mark-verified` does (#673, #906), and is refused before the drive is read; the refusal names `lcsas verify <label> --iso`), then run `_check_disc_for_volume` (`src/lcsas/cli/commands/verify.py`, through `check_disc` in `src/lcsas/burn/disc_check.py`, the check `lcsas burn` and `burn-iso` run too): an **identity gate** first (read the disc's ISO 9660 Volume ID; another label, or no written disc in the drive, records *nothing* — FMA-03; a written disc whose Volume ID cannot be read is `UNREADABLE` and records a `VERIFY_FAIL`, #1084), then a **device read-back SHA-256** compared against the hash recorded at stage time (BURN-04). The read-back reads every byte of the image, so it proves readability too; `verify_disc` (`-check_media`, timed for the volume's medium) runs only for a volume with no hash on record (#1081). A volume with no verified disc whose stage did not finish is refused before the drive is read, unless `--allow-incomplete-staging` (#1080). A PASS stamps `last_verified_at` on the disc (FMA-05). When two in-service discs of the volume are at that location (schema v11, #969), `--disc-number N` names the one in the drive (`lcsas location discs` lists the numbers); without it the run is refused before the drive is read, and says `Nothing was read.`  No written disc in the drive (no Volume ID read: an empty drive, a blank, no drive at all) records nothing and ends `No disc was read.  Put the disc of <label> in <device> and run it again, or check its ISO image instead: 'lcsas verify <label> --iso'.` (#1009).
10. Else (ISO mode, `--iso`): confirm the ISO image exists, then compare its **SHA-256** with the one recorded when it was staged; that is the verdict (`_check_iso_image`, the same check for one volume and for `--all`, #1216). A mismatch says that the image is damaged, not to burn it, and that staging the packs again makes a new one. Only a volume with no hash on record (staged by an early version) is checked with an ECC tool instead (`select_ecc_runner()`: `dvdisaster`, else the in-house `lcsas-ecc`); an image with no RS03 data then fails, although `dvdisaster -t` exits 0 for it. With no hash and no working tool nothing is recorded and the exit code is `1`.
11. A disc check appends a `VERIFY_PASS` or `VERIFY_FAIL` event at the disc's location that names the disc read (`volume_events.disc_id`, schema v12, #1183). An ISO check appends a `CONDITION_CHECK` instead, never a disc's verify result: its detail is `ISO image check passed (SHA-256): <ISO file name>; no disc was read` (or `FAILED`, or `ECC`), the ISO named by its file name only, as the events go onto every later disc (#1202). The valid event types come from `VALID_EVENT_TYPES` (`src/lcsas/db/volume_events.py`) and the underlying insert is `add_event`.
12. If a disc check passed *and* the volume was `BURNED`, promote it to `VERIFIED`: the `VolumeLifecycle` event `disc_check_passed` (`src/lcsas/db/lifecycle.py`) decides; a disc check that just recorded the disc of a `STAGING`/`BURNING` volume promotes it too (#678).  The disc record, the event and the status are one commit (#1216).  An ISO check changes no status: `VERIFIED` means a disc was read back (#906), so a `BURNED` volume whose ISO passes stays `BURNED` and the command says so.
13. **An ISO-mode run says that it read no disc (#1005).** Pass or fail, its last line is `Checked the ISO image in the staging area. No disc was read. To read a disc back: lcsas verify <label> [--location NAME]` (with `--iso PATH`: `Checked the ISO image at PATH. ...`). When the ISO is gone (`ISO file not found: ...`, the normal state after `stage --clean`), the next line is `No disc was read. To read a disc back: ...`: a missing ISO says nothing about the disc (`_no_disc_read`, `src/lcsas/cli/commands/verify.py`).
14. Return `0` on pass, `1` on fail.

**Expected outcome:**
- Stdout shows `Verifying ISO: <path>` (or `Verifying disc on <device> ...`) and, when the check passes, a `PASS` line. A `FAIL` line and its reason go to stderr, as every warning and error does (#1221).
- For a previously-`BURNED` volume whose disc passes, log line `Volume <label>: promoted BURNED → VERIFIED`.  An ISO check leaves it `BURNED` (#906).
- A new row appears in `volume_events` with `event_type` set to `VERIFY_PASS` or `VERIFY_FAIL`, today's UTC `event_date`, and the path or device in `detail`.
- Exit code `0` on pass, `1` on fail or argument error.

**Variant axes that apply:**
- **Media type:** ISO-mode verification is media-agnostic (it just reads the ISO image file). The disc check reads physical media and is therefore sensitive to drive capability — Blu-ray media (BD25, MDISC100) needs a BD-capable drive at `--device`. DVDisaster RS03 ECC applies to any ISO image regardless of target media, so the same verification machinery is exercised for TEST_TINY images during development.
- **Multi-repository:** This command operates on a single disc (or ISO image); the disc may carry packs from several repositories. Verification works on the image's bytes (the ECC and SHA-256 layers), not on repositories, so it is repository-blind by design — a single `VERIFY_PASS` covers every repository's packs on the disc.
- **Optical drive count:** Single-drive setups must serialize disc checks (one drive, one disc at a time). Multi-drive setups can run several `lcsas verify` processes in parallel as long as each names a distinct `--device`; the catalog write path uses `locked_connection` so concurrent event writes are serialized at the SQLite level (`cmd_verify`, `src/lcsas/cli/commands/verify.py`).
- **Multi-copy:** This command verifies *one* disc at a time. To re-verify every disc of one volume you must run it once per disc with the appropriate `--device` and `--detail` describing which disc was checked. Discs are tracked in `volume_copies`; `verify` does not iterate them automatically. (See "Gaps" below.)
- **ECC:** ISO mode runs the FMT-01 chain — real `dvdisaster` RS03 (detect + repair) if installed, else the bundled in-house `lcsas-ecc` (decode-only), else a portable SHA-256 compare against the recorded hash. The disc check does the identity gate + device read-back SHA-256 (`-check_media` only where no hash is on record, #1081). Either way the repair margin comes from the RS03 parity wrapped around the burned image at stage time.
- **Storage stage:** This checks the discs (or, in ISO mode, their ISO images); it does not touch the mirrors. A pass here only guarantees the disc is readable — it does not guarantee `rustic restore` will succeed (that's covered by the restore workflows).

**Test coverage:**
- Existing: `tests/unit/test_db_verify.py` exhaustively covers `_collect_disc_pack_paths` (`TestCollectDiscPacks`) and `validate_disc` (`TestValidateDisc`) — the catalog/disc cross-check used by `lcsas catalog validate`. Event insertion paths used by `cmd_verify` are covered by `tests/unit/test_db_volume_events.py::TestAddEvent` (`tests/unit/test_db_volume_events.py:19-68`).
- Gaps:
  - No unit test exercises `cmd_verify` end-to-end (the CLI handler is uncovered) — the `BURNED → VERIFIED` promotion and the `STAGING → VERIFIED` split-machine path (`cmd_verify`, `src/lcsas/cli/commands/verify.py`) are tested only manually.
  - No test for the auto-resolution of `iso_path` from `session_volumes` (`cmd_verify`, `src/lcsas/cli/commands/verify.py`).
  - No injection point: `SubprocessXorrisoRunner` / `SubprocessDVDisasterRunner` are instantiated inline rather than passed as a `Protocol` — verification of `--disc` and ISO-mode in tests requires monkey-patching.

**Source refs:**
- `build_parser()` (`verify` subparser) + `cmd_verify` + `_check_disc_for_volume` (`src/lcsas/cli/commands/verify.py` and `src/lcsas/cli/parser.py`)
- `check_disc` + `recorded_image` (`src/lcsas/burn/disc_check.py`): the identity gate and the read-back against the hash on record
- `first_disc_refusal` (`src/lcsas/db/first_disc.py`): what a disc check or `--mark-verified` refuses for a volume's first disc
- `select_ecc_runner` (`src/lcsas/ecc/dvdisaster.py`) — FMT-01 dvdisaster → lcsas-ecc selection
- `add_event` / `VALID_EVENT_TYPES` (`src/lcsas/db/volume_events.py`)
- `touch_last_verified` (`src/lcsas/db/volume_copies.py`)
- `tests/unit/test_db_verify.py`, `tests/unit/test_db_volume_events.py`

---

## `lcsas verify --all` — batch re-verification

**Purpose:** Sweep every volume in `BURNED` or `VERIFIED` status (optionally filtered to one location) and re-verify each. Two modes:

- **Disc mode** (default, `_verify_all_disc`): re-verify the *discs* one by one (FMA-05), prompting the owner to insert each. A PASS stamps `last_verified_at` on that disc. This is what `lcsas status --stale-discs` points you to.  Without a terminal to answer the prompts nothing is read, and the run exits `1` naming `lcsas verify --all --iso` (#1009).
- **ISO mode** (`--all --iso`, `_verify_all`): verify each volume's ISO image. The cron-friendly form — it asks nothing: run overnight, get a summary plus a fresh `VERIFY_PASS` / `VERIFY_FAIL` event per volume.  Before rc15 this was the default (#1009): a cron job that ran plain `verify --all` needs `--iso` now.

**Prerequisites:**
- Same catalog prerequisites as the single-volume form.
- ISO mode: a reachable ISO image recorded in `session_volumes.iso_path`. `lcsas stage --clean` removes the ISO images after the burn, so for burned volumes the *normal* state is "ISO gone" — those are reported and you're pointed at `lcsas verify --all` (not silently failed).
- ISO mode: the recorded SHA-256 is the check, so no ECC tool is needed. A volume with no recorded hash needs `dvdisaster` or `lcsas-ecc`; without one it is skipped, never silently passed (#1216).
- Disc mode: an optical drive at `--device`; `xorriso` on `$PATH`.

**Steps (ISO mode):**
1. `cmd_verify` checks `args.verify_all`; `--mark-verified` or `--mark-failed` with it is refused (exit `2`, #1222); with `--iso` it calls `_verify_all`, else `_verify_all_disc` (`src/lcsas/cli/commands/verify.py`).
2. `_verify_all` pulls all `BURNED` + `VERIFIED` volumes (optionally filtered by `--location` via `volume_copies`).
3. Pick the ECC tool once with `select_ecc_runner()`, for the volumes with no recorded hash.
4. For each candidate, look up the ISO path of its newest burn session (`get_staged_iso_path`); if missing/gone, report and point at `lcsas verify --all`.
5. Check the image as step 10 above, append a `CONDITION_CHECK` event (`ISO image check passed (batch, SHA-256): <ISO file name>; no disc was read`, or `FAILED`, or `batch, ECC`). Before schema v12 this was a `VERIFY_PASS` / `VERIFY_FAIL` with no location and the ISO's full path (`"Batch ISO verify: <path>"` / `"Batch SHA-256 verify: <path>"`); such old events still count as no disc's check (#1183), and a disc catalog cuts their path to the file name (#1202).
6. A pass changes no status: a `BURNED` volume stays `BURNED` until a disc of it is read back (#906).
7. Print a summary line: passed / failed / skipped.  The last line then says that no disc was read (#1005): `Checked the ISO images in the staging area. No disc was read. To read the discs back: lcsas verify --all` (with the `--location` given, if any); when every volume was skipped it starts at `No disc was read.`
8. Exit `1` if any volume failed *or* if every candidate was skipped; `0` otherwise.

**Steps (disc mode, plain `--all`):** iterate the ACTIVE discs of BURNED/VERIFIED volumes (optionally `--location`-filtered); for each, prompt to insert the disc, run the same identity-gate + device-hash check as the single-volume disc check; a PASS stamps `last_verified_at` on the disc and records `VERIFY_PASS` at its location, naming the disc (`disc_id`, #1183); a wrong disc records nothing (SKIPPED). A written disc whose Volume ID cannot be read is `UNREADABLE`: it records `VERIFY_FAIL` and the batch exits `1`; a drive with no written disc in it is `NOT READ`: nothing is recorded, but the batch exits `1` too (#1084). A `--location` that is not registered is an error before anything is read, in both modes (#1088).

**Expected outcome:**
- One log line per volume (`<label>: PASS` / `FAIL`, or `<label>: ISO not found ... — skipped`).
- One summary line: `Verification complete: N passed, M failed, K skipped`.
- One `VERIFY_PASS` or `VERIFY_FAIL` row in `volume_events` per non-skipped volume.
- No status changes: `BURNED` volumes that passed stay `BURNED` (an ISO check does not verify a disc, #906).

**Variant axes that apply:**
- **Media type:** only the image file is read, so this works equally well for BD25 / MDISC100 / TEST_TINY ISO images.
- **Multi-repository:** Repository-blind, like the single form. A single sweep covers every repository's data at once.
- **Optical drive count:** ISO mode has no drive involvement (it reads the ISO images); it runs on any host that can mount the staging area. Disc mode (plain `--all`) uses the optical drive at `--device` and is serial on single-drive setups.
- **Multi-copy:** ISO mode operates on the volume, checking the *ISO image* once regardless of how many copies were burned. **Disc mode (plain `--all`) iterates the discs** (one `volume_copies` row at a time), stamping `last_verified_at` per disc — that is the multi-copy-aware path. Use `--location` to restrict either mode to one location.
- **ECC:** This workflow is the canonical way to exercise the DVDisaster RS03 layer in bulk. Without ECC, the value of batch verify drops sharply (you'd just be re-reading SHA-256s without any redundancy margin).
- **Storage stage:** The discs, or in ISO mode their ISO images in the staging area; never touches the mirrors.

**Test coverage:**
- Existing: `tests/unit/test_db_volume_events.py::TestGetEventsByType` (`tests/unit/test_db_volume_events.py:165-190`) covers the cross-volume query that an owner would use to audit the result. List-volume queries are covered indirectly by the broader volumes test suite (not in scope for this doc).
- Gaps:
  - No test exercises the `--location` filter.
  - No test asserts the "all skipped → exit 1" branch.
  - The #891 table (`tests/unit/test_volume_lifecycle_table.py`) pins that a passing batch ISO check leaves a `BURNED` volume `BURNED` (#906).

**Source refs:**
- `build_parser()` (`--all` / `--iso` / `--location`), `_verify_all`, `_verify_all_disc` (`src/lcsas/cli/commands/verify.py` and `src/lcsas/cli/parser.py`)
- `select_ecc_runner` (`src/lcsas/ecc/dvdisaster.py`); `touch_last_verified` (`src/lcsas/db/volume_copies.py`)
- `add_event` (`src/lcsas/db/volume_events.py`)
- `tests/unit/test_db_volume_events.py`

---

## `lcsas catalog validate` — disc/catalog cross-check (companion command)

> Listed here because it shares the verify/audit conceptual scope, even though the command lives under `catalog`. Owners routinely combine it with `lcsas verify` when a disc fails ECC.

**Purpose:** Mount a disc, and check that its disc catalog (`catalog.db`), the manifest in `volume_info.json` and the pack files in its `data/` directory list the same packs for this disc's volume (#963). A catalog that cannot be read fails; so do missing, orphaned and disagreeing packs. Where `verify` answers "is the ECC layer still good?", `catalog validate` answers "did all the files we *thought* were on this disc actually land here?"

**Prerequisites:**
- A mounted LCSAS disc at `disc_path` containing a `catalog.db` and a `data/` directory.
- The disc was burned with the `HolographicInjector` (`staging/metadata.py`) so `volume_info.json` and `catalog.db` are present.

**Steps:**
1. Argparse exposes `lcsas catalog validate <disc>` with an optional `--content` flag (`build_parser()`, `src/lcsas/cli/parser.py`).
2. `cmd_catalog_validate` calls `validate_disc(disc_path, content=args.content)` (`src/lcsas/cli/commands/catalog.py`).
3. `validate_disc` requires `catalog.db`, `data/` and a `volume_info.json` naming the volume's uuid; raises `FileNotFoundError` / `ValueError` otherwise (`src/lcsas/db/verify.py`).
4. Open the disc catalog with `open_disc_catalog` (`src/lcsas/db/disc_catalog.py`): read-only and immutable, `PRAGMA quick_check`, schema version. A zero-length, truncated or damaged file, one with no schema version, or one of a newer schema fails with the reason.
5. Take the packs the catalog places on the volume with that uuid (`volume_packs`); a catalog that does not list the volume fails.
6. Walk `data/` recursively, collecting any filename that is exactly 64 lowercase hex chars — this handles both flat (`data/HASH`) and two-level (`data/ab/abcdef...`) layouts.
7. Compare the three lists: `missing_from_disc` (listed, not in `data/`), `orphaned_on_disc` (in `data/`, listed by neither), `not_in_catalog` and `not_in_manifest` (catalog and manifest disagree).
8. **With `--content`:** additionally read every pack file on the disc and check its SHA-256 against its pack ID (the filename), collecting `corrupt_on_disc` (detects bit-rot; reads the full data payload).
9. `cmd_catalog_validate` logs each pack ID that disagrees and returns `0` only if catalog, manifest and data agree.

**Expected outcome:**
- `Catalog validation PASSED` (exit 0) or `Catalog validation FAILED — N missing, M orphaned, K corrupt, …` (exit 1), or the reason the catalog could not be read (exit 1).
- No mutation of the master catalog (this command is read-only against the disc catalog on the disc *itself*; it does *not* write a `volume_events` row — see "Gaps").

**Variant axes that apply:**
- **Media type:** Reads files from a mount point; works for any media that presents a filesystem.
- **Multi-repository:** A single disc can contain packs from several repositories — the volume's `volume_packs` rows cover every repository on the disc in one pass.
- **Multi-copy:** Validate one disc at a time by mounting each.
- **ECC:** Independent of the ECC layer — without `--content` this is a filesystem-level presence check; with `--content` it's a content SHA-256 check (still distinct from the sector-level RS03 ECC `verify` runs). Useful when ECC reports OK but you suspect a write-side regression.
- **Storage stage:** The discs; this is exactly what you run on the computer you restore on before trusting a disc's contents.

**Test coverage:**
- Existing: `tests/unit/test_db_verify.py` covers every branch of `validate_disc` — `volume_info`-driven (`test_single_disc_all_packs_present`), missing packs (`test_missing_packs_from_disc`), orphaned packs (`test_orphaned_packs_on_disc`), missing catalog (`test_missing_catalog_db_raises`), missing data dir (`test_missing_data_dir_raises`), empty manifest (`test_empty_disc_with_volume_info`), and the `ok` property (`test_catalog_validation_result_ok_property`). Both layout shapes (flat / two-level) are tested. A pack file named in uppercase hex counts under its lowercase pack ID.
- Gaps:
  - `tests/integration/test_catalog_validate_rebuild.py` runs it on staged discs: a zero-length, truncated or wrong-magic catalog fails, and so does a catalog that lost one of the volume's packs (#963).
  - `cmd_catalog_validate` does **not** record a `volume_events` entry — a successful validate doesn't move a volume's status. If you want the cross-check to count toward the audit trail, currently you have to follow it with a separate `lcsas verify <label> --mark-verified --detail "catalog validate ok"`.

**Source refs:**
- `cmd_catalog_validate` (`src/lcsas/cli/commands/catalog.py`)
- `src/lcsas/db/verify.py` (`validate_disc`, `_collect_disc_pack_paths`)
- `tests/unit/test_db_verify.py` (entire module)

---

## `lcsas status` — inventory dashboard

**Purpose:** One-shot human-readable summary of the archive: how many packs total / archived / staged / unarchived / pruned, a table of every volume, and **redundancy / staleness warnings** that flag the data-loss risks worth acting on this week. Two focused report flags drill in further:

- `--stale-discs [--older-than-days N]` — list ACTIVE discs never verified or overdue (default 365 days, or the `verify_days` of the [collection](collections.md#the-config) kept at the disc's location, #1302; `--older-than-days` holds for every location; FMA-05). A disc whose last check is dated in the future (a computer's clock was wrong) is listed too, until it is read again (#1216).
- `--redundancy [--min-copies N]` — blast-radius report: under-replicated packs grouped by the disc that holds them (default threshold 2; FMA-08).
- `--volumes` — list every volume. An archive of more than 30 volumes otherwise shows how many volumes have each status, how many discs each location has, and a line only for each volume that needs something: not `VERIFIED`, no disc in service, or a disc that failed its check (#1225). A `DEPRECATED` volume is counted, not listed: its packs are on newer volumes. So is a `LOST` volume once other discs in service hold its packs at each location that kept a disc of it (`lost_volumes_to_replace` in `src/lcsas/db/queries.py`); packs pruned from the mirror or of a retired repository do not keep it listed. `--json` always lists every volume.
- `--json` — the same summary as one JSON document on stdout, for scripts (#701). Messages go to stderr, so stdout holds only the document. Its `locations` table lists, per location, the disc count, the volumes waiting to be burned for it (`label`, `media_type`, `data_bytes`, `session_id`) and the volumes that need a re-burn there. The `format` field is 1; it changes only when a field changes meaning or is removed. Not with `--stale-discs` or `--redundancy`. See [collections.md](collections.md#status---json). The text output is unchanged.

**Prerequisites:**
- Catalog initialized (`lcsas init`); `cmd_status` opens it read-only and refuses to run against a non-existent catalog (it does **not** create one as a side effect).
- No external tools — pure SQL.

**Steps:**
1. Argparse: `status` subparser with `--stale-discs`, `--older-than-days` (default: `verify_days`, else 365), `--redundancy`, `--min-copies` (default 2) (`build_parser()`, `src/lcsas/cli/parser.py`).
2. Dispatch: `args.command == "status"` → `cmd_status` (`src/lcsas/cli/commands/status.py`).
3. `cmd_status` opens an existing catalog via `_open_existing_catalog` (read-only; errors if uninitialized).
4. If `--stale-discs`, delegate to `_print_stale_copies` (FMA-05) and return. If `--redundancy`, delegate to `_print_redundancy_report` (FMA-08) and return.
5. Otherwise: query `get_archive_status_summary`, `list_volumes`, the lost volumes (`get_lost_volume_ids`), partial sessions, the FMA-08 packs on only one disc (`single_disc_packs` in `src/lcsas/db/pack_copies.py`, added up in the catalog, #1225), the "needs re-burn" locations (`reburn_needs` in `src/lcsas/db/disc_failures.py`: the newest of `VERIFY_PASS`, `VERIFY_FAIL` and `VERIFY_FAIL_REBURN` is a failure; other events, an ISO image check among them, do not count, #671, #1183. A check that names its disc (schema v12) counts for that disc alone, and a later pass of another disc does not clear it; a check that names no disc counts for its location, cleared by a later pass there that names no disc either or by a pass since of every disc in service there; one with no location either counts for the volume's one location with discs in service, or, with several, until every disc of the volume in service has passed since. Once the volume's packs were staged again for that location, or are on another disc there, it is no longer listed unless a disc of it is still recorded there. A burn whose new disc failed while a disc of the volume stays in service there (`VERIFY_FAIL_REBURN`, and the read-back's `VERIFY_FAIL` of the same date) says nothing about that disc: it is left out of the rules above, so an earlier failure there is still listed, and it is listed on its own as a failed replacement, with the command to burn it again, while the session's ISO is in the staging area and no disc of the volume there has passed a check since, and not at all once the ISO is gone; `--json` gives it an entry of its own marked `replacement_failed`, #1207), and `find_stale_copies`.
6. Print the pack-stats line, the per-volume table (`_log_volumes`), and any **WARNING** lines: staged-never-burned packs (ghosts are only volumes never burned whose ISO is gone; a volume burned but with no disc recorded, by `burn_evidence` or as `BURNED`/`VERIFIED` with no disc, is listed separately with how to record its disc, #751, and so is one a catalog rebuild left with no record of whether it was burned, #758), volumes needing re-burn (with one next step, the same one the burn command and the import message print, #728: while the session's ISO is still in the staging area, `lcsas burn --session <id> --location <location>`; once it is gone, `lcsas stage --for-location <location>`; a volume listed there is not also listed as waiting to be burned or as a ghost), single-disc packs (→ `status --redundancy`), packs with two or more discs that are all at one location though they belong at two (→ `location list`), and stale discs (→ `status --stale-discs` / `verify --all --disc`).
7. Return `0`.

**Expected outcome:**
- A `Packs:` line (total / archived / staged / unarchived / pruned), a `Volumes: N total` line (`N total (M lost)` when any volume is lost), then one fixed-width row per volume (with more than 30 volumes only for those that need something, after the counts, unless `--volumes` is given): `<label:25> <media_type:10> <status:10> <location>`, followed by any risk warnings. The status column shows `LOST` for a lost volume and the recorded status otherwise, so a volume deprecated by consolidation still shows `DEPRECATED`. A lost volume's packs count as unarchived (the next `lcsas stage` burns them again), never as staged.
- Exit `0` (read-only; the only failure is a missing/uninitialized catalog).

**Variant axes that apply:**
- **Media type:** Listed per-volume in the `media_type` column.
- **Multi-repository:** Output is volume-centric; an archive with several repositories shows every repository's volumes interleaved. The redundancy/blast-radius detail is per-disc; `lcsas volume impact <LABEL>` breaks one disc down per repository.
- **Multi-copy:** The volume table's `location` column shows the volume row's own location; per-disc ACTIVE state lives in `volume_copies` and is surfaced by `--stale-discs` and `--redundancy` (and `lcsas location list` / `volume impact`).
- **ECC:** N/A.
- **Storage stage:** None; catalog-only, no disc is touched.

**Test coverage:**
- Existing: `get_archive_status_summary`, `list_volumes`, `find_stale_copies`, `get_redundancy_report` are covered by the queries/volumes/volume_copies suites.
- Gaps:
  - No CLI-level smoke test for the `--stale-discs` / `--redundancy` branches of `cmd_status`. `--json`, and the text summary's first line, are pinned by `tests/unit/test_collections.py::TestStatusJson`.

**Source refs:**
- `build_parser()` (`status` subparser), `cmd_status`, `_print_stale_copies`, `_print_redundancy_report` (`src/lcsas/cli/commands/status.py` and `src/lcsas/cli/parser.py`)
- `find_stale_copies` (`src/lcsas/db/volume_copies.py`); `single_disc_packs` (`src/lcsas/db/pack_copies.py`); `get_redundancy_report` / `get_live_volumes_for_packs` (`src/lcsas/db/queries.py`, for `--redundancy`)

---

## `lcsas session list` — list sessions

**Purpose:** Enumerate every burn session in the catalog (each session is a single staging+burn run that may produce multiple volumes). Used for picking the session ID to feed into `lcsas burn --session <id>`, or for forensically tracing "which run of LCSAS produced this disc?"

**Prerequisites:**
- Catalog initialized.
- `--config` is **required** — `cmd_session_list` errors out without it (this is inconsistent with `status`/`verify`, which fall back to `catalog.db`). See "Gaps".

**Steps:**
1. Argparse: `session` subcommand with `list` (optional `--status` filter) and `abort` sub-commands (`build_parser()`, `src/lcsas/cli/parser.py`).
2. Dispatch: `args.command == "session"` and `args.session_command == "list"` → `cmd_session_list` (`src/lcsas/cli/commands/session.py`).
3. Refuse to run without `--config`.
4. Load config, open a connection on `config.db_path`.
5. Call `list_sessions(conn, status_filter=args.status)` which reads every burn session in the order it was made, with its status worked out from its volumes (#1216), and keeps those with the status asked for (`src/lcsas/db/sessions.py`).
6. For each session, also fetch `get_session_volumes` (`src/lcsas/db/sessions.py`) and render a one-line header plus an indented `volumes(N): ...` line.
7. Return `0`.

**Expected outcome:**
- A fixed-width header (`SESSION ID  STATUS  MEDIA  CREATED`), then one line per session, followed by an indented list of its volumes' labels when it has any (#748).
- Exit `0` even if there are zero sessions (just prints `No sessions found.`).

**Variant axes that apply:**
- **Media type:** `media_type` is displayed per session (one column). Sessions are media-typed at creation in `create_session` (`src/lcsas/db/sessions.py`).
- **Multi-repository:** Sessions are repository-blind — a single staging run can pack volumes from several repositories.
- **Multi-copy:** Sessions are not copy-aware. A session lists its volumes once, regardless of how many copies were burned later (discs are recorded in `volume_copies`, written by the burn orchestrator).
- **ECC:** N/A.
- **Storage stage:** None; catalog-only.

**Test coverage:**
- Existing: `tests/unit/test_cli_session.py::TestCmdSessionList::test_session_list_prints_volume_labels` (#748) checks the volumes line names labels, not ids. `tests/unit/test_db_sessions.py::TestSessionCRUD` covers `list_sessions` (`tests/unit/test_db_sessions.py:80-94`), including the status filter, `TestSessionProgress` the status of each state of its volumes, plus all neighbouring CRUD ops (`tests/unit/test_db_sessions.py:23-100`). Session-volume linkage is covered by `TestSessionVolumes` (`tests/unit/test_db_sessions.py:103-140`).
- Gaps:
  - No test for the `--config required` error path.

**Source refs:**
- `build_parser()` (`session list` subparser), `cmd_session_list` (`src/lcsas/cli/commands/session.py` and `src/lcsas/cli/parser.py`)
- `list_sessions` / `get_session_volumes` (`src/lcsas/db/sessions.py`)
- `tests/unit/test_db_sessions.py`

---

## `lcsas session abort` — abort a never-burned session

**Purpose:** Cleanly back out a session that was staged but never burned: delete its volumes and return their packs to the unarchived pool. This is the cleanup for an interrupted or abandoned stage (the staged volumes otherwise linger as STAGING ghosts that `lcsas status` and `catalog reconcile` will flag). A single stranded STAGING volume (with no session) can be aborted by label with `--volume`.

**Synopsis:**

```bash
lcsas --config lcsas.toml session abort [REF] [--volume LABEL]
```

- `REF` — session ID or `latest` (default `latest`).
- `--volume LABEL` — abort one stranded STAGING volume by label instead of a whole session.
- `--never-burned` — the owner confirms that no disc was ever burned of the volumes a catalog rebuild left with no record of whether they were burned (#758), so they are deleted too.

**Prerequisites:**
- `--config` is **required** (the handler errors without it).
- The session/volume must be in a never-burned state (the orchestrator refuses to abort a session that produced burned discs).
- A volume that was burned but has no disc recorded blocks the abort: a `BURNED` volume with no disc (a catalog rebuilt from discs records the newest discs like this), or a `STAGING` one whose events record a good disc. Nothing is deleted. Record each disc with `lcsas verify <label> --disc --location <where it is kept>` (or import its burn receipt), then abort again. `--never-burned` does not change this.
- A `STAGING` volume that a catalog rebuild brought in with no record of whether it was burned also blocks the abort (#758): a disc of it may exist. Record its disc the same way, or, if you are sure none was burned, abort again with `--never-burned`.

**Steps:**
1. Argparse: `session abort` with positional `ref` (default `latest`) and `--volume` (`build_parser()`, `src/lcsas/cli/parser.py`).
2. `cmd_session_abort` loads config, takes a `locked_connection`, and constructs a `SessionCleaner` (`src/lcsas/burn/clean.py`), which needs only the catalog.
3. With `--volume`, calls `SessionCleaner.abort_volume(label)`; otherwise `abort_session(ref)`. A `ValueError` (e.g. session already burned) is logged and returns 1.
4. Returns 0 on success.

**Expected outcome:**
- The session's never-burned STAGING volumes are deleted and their packs return to the unarchived pool (re-selectable by `lcsas stage`). Exit 0; exit 1 if the session is not abortable (including a burned volume with no disc recorded) or `--config` is missing.
- A burned volume of the session is kept, but its ISO image goes too; the question names each one whose ISO is still there.

**Variant axes that apply:**
- **Multi-repository:** repository-blind — aborting a session reclaims packs from every repository it staged.
- **Multi-copy / ECC / Storage stage:** N/A — this is a catalog/staging cleanup, not a media operation.

**Test coverage:**
- `abort_session` / `abort_volume` are covered in the burn-orchestrator suite; `resolve_session_id` and the session/volume CRUD in `tests/unit/test_db_sessions.py`.
- Gap: no CLI-level test for `cmd_session_abort`.

**Source refs:**
- `build_parser()` (`session abort` subparser), `cmd_session_abort` (`src/lcsas/cli/commands/session.py` and `src/lcsas/cli/parser.py`)
- `SessionCleaner.abort_session` / `abort_volume` (`src/lcsas/burn/clean.py`)
- `tests/unit/test_db_sessions.py`

---

## Re-verification schedules

**Purpose:** A disc that is never read is no different from a disc that has rotted: you only learn about decay when you read the disc back. This section is the one place that says how often to read discs back and when to re-burn. It has two schedules: the **owner schedule**, for while the owner maintains the archive, and the **long-term schedule**, for whoever holds the archive after the owner. Other docs link here instead of giving their own schedule, and the text burned onto the discs says the same thing.

**Prerequisites:** For the owner schedule, a running LCSAS install with at least one `BURNED` or `VERIFIED` volume. The commands below assume the config file is `lcsas.toml`.

### Owner schedule

Follow this schedule while you, the owner, maintain the archive.

1. **Every month, read back a twelfth of the discs,** so that every disc is read once a year. First list every in-service disc, never-read discs first, then the ones read longest ago:

   ```bash
   lcsas --config lcsas.toml status --stale-discs --older-than-days 0
   ```

   `--older-than-days 0` lists every in-service disc, not only the overdue ones, and the first line gives the count. Read back the discs at the top of the list, a twelfth of the count, one at a time:

   ```bash
   lcsas --config lcsas.toml verify <LABEL> --disc --location <LOCATION>
   ```

   A pass stamps the disc as read. Plain `lcsas status` warns about any disc not read for a year (365 days; a collection's `verify_days` sets another time for its location). To read every disc in one sitting instead, run `lcsas --config lcsas.toml verify --all --disc` (add `--location <LOCATION>` for one location). META discs are not on the list: read each one once a year too, by mounting it and running `lcsas meta verify <MOUNT>`. It reads every file its two manifests list (`recovery/MANIFEST.sha256` and `MANIFEST.sha256` at the disc root), so the root `restore.sh` and `restore.bat`, `tools/` and `metadata/` are read too; a file neither lists is reported only by `--strict`. It ends with `Meta disc verify PASSED` when every file matches. A META disc built by LCSAS v1.0.0-rc11 to rc13 has no root manifest: it still passes, with a warning that the files outside `recovery/` were not checked (`--strict` fails it). One built by an earlier LCSAS fails with `ABSENT` lines, because it lacks files a META disc now holds.

2. **Re-burn as soon as there is any read error.** Do not wait for the next month. A failed `verify` records a `VERIFY_FAIL` event, and `lcsas status` then warns that the volume needs a re-burn. Take the disc out of service, then burn a replacement for its location:

   ```bash
   lcsas --config lcsas.toml disc deprecate <LABEL> <LOCATION>
   lcsas --config lcsas.toml stage --for-location <LOCATION>
   lcsas --config lcsas.toml burn --session latest --location <LOCATION>
   ```

   If a collection names the location, stage with `--collection <NAME> --partial` instead of `--for-location <LOCATION>`: that keeps the collection's media type and backup sets, and `--partial` stages the replacement even when it is below the collection's minimum fill.

   `stage --for-location` stages every pack that has no in-service disc at that location, but it skips pruned packs (see [location-management.md](location-management.md#multi-copy-sync-via---for-location)).

3. **Every month, run a test restore** of the latest snapshot into a scratch directory, and check that it exits 0. First list the discs it needs:

   ```bash
   lcsas --config lcsas.toml restore plan latest --repo <REPO>
   ```

   The plan is worked out from the mirror (the snapshot's trees are read with the password file of `<REPO>`); no disc is read and rustic is not needed. It names each disc's location. Then restore:

   ```bash
   lcsas --config lcsas.toml restore exec latest <SCRATCH_DIR> --repo <REPO>
   ```

   The password comes from `password_file` in `[repos.<REPO>]`; `--password-file <PASSWORD_FILE>` names another file.

   `restore exec` asks for each disc the plan names: mount it and type its mount path. To run it without questions, mount or extract every disc of the plan into one folder, one sub-folder per disc label, and add `--volume-dir <FOLDER>`. The packs come from the discs only, and rustic (on `PATH`) restores the snapshot the plan resolved `latest` to. Compare a few restored files with the originals.

   This is the MONTHLY TEST-RESTORE item in `docs/development/recovery/READINESS_CHECKLIST.txt` (in the source repository, not on this disc).

4. **Once a year, run the drill and `lcsas password verify`.** The drill is the BLIND RESTORE DRILL in the checklist's EMERGENCY DRILL section. `lcsas password verify` checks that the share cards (any K of them), or a stored copy of the password, still unlock each repository:

   ```bash
   lcsas --config lcsas.toml password verify --repo <REPO> --share-file <CARD1> --share-file <CARD2>
   lcsas --config lcsas.toml password verify --repo <REPO> --password-file <PASSWORD_COPY>
   ```

   Exit code 0 and an `OK:` line mean they still work.

#### When the server has no drive

The commands above need a disc drive on the computer that holds the catalog. When the discs are burned and read on another computer (the writer computer, `burn-iso`), the same checks are done there and only the result is recorded in the catalog:

- **Discs kept at home:** read every one once a year, on the writer computer. Record each with a `burn-iso --verify-only` receipt; the disc's burn receipt stands in for the ISO, which need not be kept.
- **Discs kept offsite:** read them on each visit, and every one at least once in three years. Take a computer with a drive along (for 100 GB discs, a BDXL drive), or bring some of the discs home and return them on the next visit. Without more, `lcsas status` warns about any disc not read for 365 days, offsite or not. Set `verify_days = 1095` in the offsite collection, and it warns about a disc there only after three years ([collections.md](collections.md#the-config)).
- **The monthly test restore:** on the writer computer, from the META disc (`restore.sh` or `restore.bat`), as an heir would.
- **The META disc:** `lcsas meta verify <MOUNT>` on the writer computer, whenever you read the discs of its location.

The commands, and what to do when a disc fails, are in [two-media-routine.md](../guides/two-media-routine.md#read-the-discs-back).

### Long-term schedule

For whoever holds the archive after the owner. Every disc carries this schedule in `DISC_CARE.txt` (written by `HolographicInjector.write_disc_care()` in `src/lcsas/staging/metadata.py`), so the two must say the same thing:

- **Every 2-5 years:** verify a few discs (a spot-check).
- **Every 5-10 years:** verify every disc (read each one back in full). Keep any disc that reads back cleanly, however old it is.
- **After ANY read error:** re-burn ALL the data onto fresh discs at once. Discs from the same media batch may be failing together.

For the owner, re-burning all the data is `lcsas consolidate --all --execute`, then burning that session at every location and running `lcsas consolidate --deprecate --all` (docs/guides/occasional-tasks.md, "Re-burn the archive onto fresh discs"). `lcsas status --media-batch NAME` lists every disc from one media batch, with its location and status, when the batch was recorded with `--media-batch` on `lcsas burn`, `lcsas catalog import-receipts` or `lcsas verify --disc` / `--mark-verified` (#1097). DISC_CARE.txt does not name these commands: an heir may not have LCSAS installed.

**Variant axes that apply:**
- **Media type:** Both schedules apply to every media type. No disc is re-burned because of its age, whatever its media type; a disc still in service is re-burned only after a read error. LCSAS does not set a shorter schedule for BD-R LTH (organic dye) than for M-DISC; an owner who wants one can read those discs more often.
- **Multi-repository:** The schedules are per disc, not per repository. Reading a disc back covers every repository with packs on it.
- **Optical drive count:** Drive count and media type set how long the reading takes. 1x Blu-ray is 4.5 MB/s, so reading a full disc once takes about:

  | Disc | at 2x (9 MB/s) | at 4x (18 MB/s) |
  |---|---|---|
  | 25 GB | 45 minutes | 25 minutes |
  | 50 GB | 1.5 hours | 45 minutes |
  | 100 GB | 3 hours | 1.5 hours |

  These are worked out from the drive speeds, not measured. Many drives read 100 GB discs slowly, so time your first one. Making the ISO image from the disc first (`dd`) and then checking the disc with it reads the disc twice. With one drive at 4x, a twelfth of 1000 discs of 25 GB (about 83) takes about 35 hours a month.
- **Multi-copy:** Do not take both discs of a volume out of storage at the same time; that defeats having a second disc.
- **ECC:** The RS03 margin is for restoring from a damaged disc, not a reason to keep using it. Any read error means re-burn, even when RS03 could still repair the disc.
- **Storage stage:** These schedules cover the discs only; the mirror is checked continuously by Rustic itself.

**Test coverage:**
- The schedule text is pinned by `tests/unit/test_reverify_schedules.py` (the long-term bullets in this doc and in DISC_CARE.txt must match, neither may pair a re-burn with a time interval, and the 'After ANY read error' re-burn bullet must stay) and `tests/unit/test_disc_care_media_guidance.py` (MEDIA LONGEVITY: re-burn onto fresh discs after any read error, but never just because a disc is old). The monthly list (`status --stale-discs`, including `--older-than-days 0`) is tested in `tests/unit/test_cli_status.py`, and `tests/recovery_hardening/test_last_verified_writer_exists.py` pins that `verify --disc` writes the stamp it reads.
- Gaps:
  - There is no scheduled-task / hook integration; the owner runs the schedule by hand.
  - `lcsas status --stale-discs` does not list META discs, so their yearly read is not tracked.

**Source refs:**
- `src/lcsas/staging/metadata.py` (`write_disc_care`: the long-term schedule on every disc)
- `docs/development/recovery/READINESS_CHECKLIST.txt` in the source repository (the owner's checklist; its HOW OFTEN lines follow the owner schedule)
- `_print_stale_copies` / `find_stale_copies` (`src/lcsas/cli/commands/status.py`, `src/lcsas/db/volume_copies.py`)
- `src/lcsas/db/volume_events.py` (queries for "when was this last verified")

---

## Reading the `volume_events` audit trail

**Purpose:** `volume_events` is the immutable lifecycle log for every volume — every verification, ECC repair, location move, and free-form note lands here with a UTC timestamp. It is the single source of truth for "what happened to this disc, and when?" and is what an heir, auditor, or future-you will use to reconstruct the history of any volume.

**Prerequisites:**
- Catalog initialized.
- Events have been recorded (every burn, verify, and location move appends rows automatically).

**Steps:**

`lcsas volume show LABEL` prints one volume's events, the newest first, after its status and its discs (#1222; `cmd_volume_show` in `src/lcsas/cli/commands/volume.py`). It only reads the catalog, and needs no config with `--catalog FILE`, so it works on a disc catalog too, on the mounted disc itself (`lcsas --catalog <disc folder>/catalog.db volume show LABEL`). The rest is for code and sqlite3:

1. The valid event vocabulary is fixed at module load in `VALID_EVENT_TYPES`: `VERIFY_PASS`, `VERIFY_FAIL`, `VERIFY_FAIL_REBURN`, `ECC_REPAIR`, `LOCATION_MOVE`, `CONDITION_CHECK`, `NOTE`, `BURN_RECEIPT_IMPORTED` (`src/lcsas/db/volume_events.py`). The schema enforces this with a `CHECK` constraint.
2. Append events via `add_event(conn, volume_id, event_type, location=None, detail="", event_date=None, disc_id=None)` — invalid event types raise `ValueError`. `disc_id` (schema v12, #1183) is the disc the event is about (`volume_copies.id`, its disc number), when one is known: a burn's check names the disc it recorded, a disc check the disc it read, a receipt import the disc it recorded, a disc's fate note and move that disc. A burn whose new disc failed names none: no disc of it was recorded. With no `event_date` the event is dated now (`event_now`, #1216): never before the volume's newest event or disc check, so that a computer whose clock is behind cannot hide a failed check. It warns once when its clock is more than a minute behind. Readers order by `event_date`, then `event_id`.
3. Read all events for one volume, newest-first: `get_events_for_volume(conn, volume_id, event_type=None)`.
4. Read just the most-recent event (overall, or filtered by type) for a volume: the first of that list. This is the building block of "when was this volume last verified?"
5. Single-event lookup by primary key: `get_event(conn, event_id)`.

There is no query for one event type across all volumes; use sqlite3 (`SELECT * FROM volume_events WHERE event_type = 'VERIFY_FAIL' ORDER BY event_date DESC`).

**Expected outcome:**
- Calling `add_event` returns a fully-populated `VolumeEvent` (dataclass) with `event_id`, `event_date` (UTC ISO), and `detail` set.
- Read functions return `list[VolumeEvent]` newest-first, empty when there is none.

**Variant axes that apply:**
- **Media type:** Events are media-agnostic.
- **Multi-repository:** Events are tied to a `volume_id`, not a repository. A single event "covers" every repository whose packs are on that volume.
- **Multi-copy:** `volume_events.disc_id` (schema v12, #1183) names *which* disc an event applies to, and `volume_events.location` where it was (e.g. "VERIFY_PASS at SafeDeposit_NYC"). `status` and `disc deprecate` take a check that names its disc as that disc's result alone: a pass of another disc, or a check of the ISO image, does not clear it. A check that names no disc (one written before v12) counts for its location. (See `tests/unit/test_db_volume_events.py::TestAddEvent::test_with_location`.)
- **ECC:** `ECC_REPAIR` stays a valid event type (an older catalog may hold it, and the schema's `CHECK` keeps it) but no command writes it: an ECC check of an ISO image is a `CONDITION_CHECK`, and nothing repairs a disc in place.
- **Storage stage:** None; catalog-only.

**Test coverage:**
- Existing: `tests/unit/test_db_volume_events.py` is the most-complete test module in this area — every function in `volume_events.py` is covered, including invalid-type rejection (`tests/unit/test_db_volume_events.py:44-50`), every valid type (`tests/unit/test_db_volume_events.py:52-59`), custom event dates (`tests/unit/test_db_volume_events.py:61-68`), and the global cross-volume query with a `limit` (`tests/unit/test_db_volume_events.py:181-190`).
- Gaps:
  - No command lists the events of all volumes, such as every recent `VERIFY_FAIL`: that needs sqlite3, as above.
  - `VERIFY_FAIL_REBURN` is written by a burn whose new disc failed its check while the volume already has a disc recorded: a re-burn, or a disc in service at that location (`burn_failed`, `src/lcsas/db/lifecycle.py`; a failing receipt, `failing_receipt_imported`). It, and the read-back's `VERIFY_FAIL` of the same date, say nothing about a recorded disc (#1207); `CONDITION_CHECK` by every ISO image check (`verify LABEL --iso`, `verify --all --iso`). `ECC_REPAIR` is written by no command.
  - There is no "delete-event" or "amend" function — by design, events are append-only — but neither is this constraint documented anywhere visible to the owner.

**Source refs:**
- `src/lcsas/db/volume_events.py` (entire module)
- `tests/unit/test_db_volume_events.py` (entire module)
