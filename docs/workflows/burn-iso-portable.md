# Portable Burn-ISO Workflow

The canonical LCSAS burn pipeline (`lcsas stage` → `lcsas burn`) holds an open
write transaction against the SQLite catalog while it stages, masters, burns,
and verifies each volume. That works well when the burner machine has direct
access to the master `catalog.db`, but it is unsuitable for two important
deployment shapes:

1. **Remote / airgapped burn machines.** Discs are physically produced at a
   place that cannot reach the catalog (an offsite safe, a customer's
   premises, a classified network, a slow-link branch office). The
   catalog lives back at HQ and must not be exposed to the remote host.
2. **Split-machine workflows.** The machine that has fast access to the
   Rustic mirrors (NAS-attached) is not the machine with the fastest /
   spare optical drive. Staging happens on machine **A**, ISOs are shipped
   to machine **B**, and machine **B** drives the optical stack.

The portable workflow decouples the *physical burn* from the *catalog
update*. `lcsas burn-iso` writes a single, already-mastered ISO to optical
media without touching any catalog, then optionally emits a small JSON
**receipt** describing what happened (label, location, device, burn date,
ISO SHA-256, verify result). Receipts travel back to the canonical host
where `lcsas catalog import-receipts` reconciles them with the master
catalog: status is advanced, discs and audit events are recorded. A
receipt must name a location that is already registered. The receipt is the only authoritative record of a
remote burn, so its handling — generation, transport, idempotent
ingestion — is the central concern of this document.

## Table of contents

- [Portable burn — `lcsas burn-iso`](#portable-burn--lcsas-burn-iso)
- [Remote burner — assemble on A, burn on B, reconcile on A](#remote-burner--assemble-on-a-burn-on-b-reconcile-on-a)
- [Receipt ingestion — `lcsas catalog import-receipts`](#receipt-ingestion--lcsas-catalog-import-receipts)
- [Failure modes](#failure-modes)
- [Gaps](#gaps)

---

## Portable burn — `lcsas burn-iso`

**Purpose:** Burn a single, pre-mastered `.iso` file to optical media from
a host that does not (and should not) hold the master catalog. The command
optionally emits a JSON receipt that can be transported back to the
canonical host for catalog reconciliation. Useful for offsite burners,
airgapped machines, and split-machine "stage here, burn there" pipelines.

**Prerequisites:**

- An ISO previously produced by `lcsas stage` (typically containing the
  disc catalog, with DVDisaster RS03 ECC already
  applied — see `src/lcsas/burn/orchestrator.py`).
- `xorriso` ≥ 1.4.0 on the burner machine (used for burning, the blank
  check and the volume ID — `src/lcsas/iso/xorriso.py`).
  The read-back itself is a plain read of the device.
- A target optical drive (`/dev/sr0` by default).
- For receipt emission: a known **volume label** (defaults to the ISO's
  own PVD volume ID, i.e. the label it was mastered with, then to the
  parent directory name for a non-ISO file — #514) and the
  **location** the disc goes to. The location is read from the
  `<label>.iso.staged` file beside the ISO. A data ISO without that file
  is refused unless `--allow-no-staged-file` is given, and `--location`
  is then required when `--emit-receipt` is given (`cmd_burn_iso`).
- **No** config file, **no** catalog, **no** mirror access is required.

**Steps:**

1. Check that the ISO exists; bail out early if it does not
   (`cmd_burn_iso`).
2. Read the `<label>.iso.staged` file beside the ISO, when there is one
   (#1299, `src/lcsas/burn/iso_sidecar.py`). `lcsas stage` writes it: the
   ISO's SHA-256 and size, the location the volume was staged for, the
   burn session and the volume's media type (#1312: the volumes of one
   session may be on different disc sizes; `burn-iso` says which one
   this ISO was staged for, so you put in the right blank). The
   location and the session go on the receipt unless
   `--location` or `--session` is given. A `--location` other than the
   staged-for one is refused, naming both, unless
   `--allow-other-location` is given (a disc for one more location). A
   file that cannot be read is refused. A data ISO with no such file is
   refused too, before it is hashed (#1318): `stage` writes the file
   when the whole stage has finished, just before `session.json`, so an
   ISO without it cannot be checked and may be one of a stage that was
   killed, whose disc would list backups with packs on no disc.
   `--allow-no-staged-file` burns it all the same (an ISO staged by a
   release before v1.0.0-rc17, or one LCSAS did not stage) and warns
   that the copy cannot be checked. `--verify-only` and a META ISO need
   no such file.
   If `--emit-receipt` is requested and no location is known, refuse the
   run so that downstream import has a destination to write
   (`cmd_burn_iso`).
3. Hash the ISO with SHA-256 **before** the burn, so the receipt records
   exactly the bits that went to disc even if the file is later
   replaced, and the disc can be compared with them (`cmd_burn_iso`,
   `src/lcsas/utils/hashing.py`). A hash other than the one in the
   `.iso.staged` file is refused before anything is burned: the copy was
   damaged on its way, and its disc would be refused at the import.
4. If `--emit-receipt` was given, work out the receipt file (step 8) and
   refuse the run, before anything is burned, if a file is already there
   that is not a receipt of this volume at this location, or if a file
   stands where the receipt's folder should be (#675;
   `overwrite_refusal` in `src/lcsas/burn/receipt.py`).
5. Unless `--no-verify` is passed, a blank-media pre-check refuses a disc
   that already carries data before the burn begins (`cmd_burn_iso`).
6. Stream the ISO to the optical device with xorriso in `-as cdrecord
   -dao` mode (`cmd_burn_iso`, `src/lcsas/iso/xorriso.py`). When the
   burn fails, the message says that no receipt was written, that a disc
   the drive wrote on is spoiled, and to run the same command with a new
   blank (#1314).
7. Unless `--no-verify` is passed, check the disc against the ISO at
   once (#664, `_burn_iso_readback`, through `check_disc` in
   `src/lcsas/burn/disc_check.py`), with the same steps as `lcsas burn`:
   1. The disc's PVD Volume ID equals the label: it is the right disc.
   2. Read back exactly the ISO's length from the device, hash it with
      SHA-256 and compare it with the ISO's hash
      (`read_device_sha256` in `src/lcsas/burn/device_verify.py`). A
      short read fails. This reads every byte of the image, so it also
      proves the disc readable; no separate `xorriso -check_media` pass
      runs (#1081). A readable disc with the wrong bytes fails here,
      where `-check_media` alone would pass it.

   `verify_passed` is true only if both pass. The burn's timeout scales
   with the ISO's size (2x BD speed, at least four hours).

   Straight after a burn, a drive that shows no disc (no volume ID),
   from which nothing at all can be read, or that ends before the
   image's length has not loaded the new disc (#1318,
   `_new_disc_not_seen`): some drives report the blank until the disc
   is loaded anew. That says nothing bad about the disc, and the step
   says so. Only then
   `burn-iso` opens and closes the tray, best effort, waits up to three
   minutes for the drive to show the disc (`_reload_disc`; a tray that
   does not close by itself is waited for while you push it closed) and
   reads the disc once more. The tray is not opened after every burn:
   most slim drives are closed by hand. If the drive still does not show
   the disc, or its tray does not open by command, `burn-iso` prints
   `Verify: NOT DONE`, says to open and close the tray and to run the
   same command again with `--verify-only` added, writes **no** receipt
   and exits 1. A read that got data and then failed, or data that
   differs from the ISO, is a failed disc as before, at the first read.
   With `--verify-only` a drive that shows no disc at all is `Verify:
   NOT DONE` too (below); a disc that is seen and reads short is a
   failed check.
8. If `--emit-receipt` was given, write the receipt with
   `volume_label` (from `--label`, else the ISO's PVD volume ID),
   `session_id`, `location`, `device`, `burn_date` (UTC ISO 8601),
   `iso_sha256`, `iso_size_bytes`, `verify_passed`, `device_sha256` (the
   hash read back from the disc; null when nothing was read back) and
   `verify_only` (`cmd_burn_iso`). The target is a folder when it exists
   as one, ends in a path separator (`receipts/`), or does not exist and
   has no file extension (`receipts`); the receipt is then
   `<label>_<location>.json` inside it, and the folder is created if
   needed (#675). Any other target is the receipt file itself, and its
   parent folders are created as needed. The write is `fsync()`-ed
   before the process returns so the receipt survives a power loss on
   the burner (`cmd_burn_iso`).
9. Exit non-zero if `--verify` was on and verification failed — but the
   receipt is still written so the failure is recorded
   (`cmd_burn_iso`); not when the drive did not show the new disc
   (step 7), which is no failure of the disc. Otherwise end with the label and the location to
   write on the disc, as `lcsas burn` does.

**`--verify-only`** (#673): skip steps 5 and 6. Nothing is burned; the
disc already in the drive is checked as in step 7 and a receipt is
written for it with `verify_only: true`. Use it when a receipt was lost
(see "Missing receipt" below), after `Verify: NOT DONE`, and for the
yearly read-back of a disc the catalog records. It cannot be combined
with `--no-verify`. The tray is never opened: the owner loaded the disc.

**Yearly re-check without the ISO** (#1216): with `--verify-only` the
first argument may also be a burn receipt of the disc or the ISO's
`.iso.staged` file. Both record the label, the location, the SHA-256 and
the size, so the ISO need not be kept:

```
lcsas burn-iso receipts/<label>_<location>.json --verify-only \
    --emit-receipt <receipts-dir>/
```

An `.iso` path whose file is gone works too while its `.iso.staged` file
is still there. In a folder the new receipt is named
`<label>_<location>_CHECKED_<date>.json`, and the file the disc is checked
against is never overwritten. A file without a label, a checksum or a size
is refused, and so is a receipt or `.iso.staged` file without
`--verify-only`: nothing can be burned from it. Import the new receipt on
the computer with the catalog as below.

The location is the one the old receipt names. For a disc moved since
(`lcsas location move`), or whose location was renamed or merged, give its
present place with `--location <place> --allow-other-location`; the import
refuses the receipt otherwise.

A drive that shows no disc at all (no volume ID: an empty tray, a drive
that has not noticed the disc) has checked nothing (#1318): `burn-iso`
says so, prints `Verify: NOT DONE`, writes **no** receipt and exits 1.
The message says to check that the disc is in and to run the command
again, and names `lcsas verify <label> --mark-failed --location
<location>` for a disc that no drive shows. A disc that is seen and is
another volume's, reads short or differs from the ISO is a failed check,
with its receipt.

What the import does with a `verify_only` receipt (#1318; before, a
failing one was recorded as a failed new burn and the disc on record
stayed in service, #1216):

- passing, while one disc of the volume is in service at that location:
  the check is recorded on that disc (`last_verified_at`, a `VERIFY_PASS`
  naming it); its disc number and burn date stay (#1216; before, it was
  recorded as a new disc and the old number was deprecated). With two or
  more in service there no disc is stamped, and the message names `lcsas
  verify <label> --location <location> --disc-number N`;
- passing or failing, with no disc of the volume in service there
  because it was moved from there to another place where it is in service
  (`discs_moved_away`): refused, naming that place and the check that
  records it. `--allow-other-location` says that the disc checked is
  another one, kept there;
- passing, with no disc of the volume in service there otherwise: the disc
  is recorded, burned on the day of the check (a lost burn receipt);
- failing, while a disc of the volume is in service at that location: a
  `VERIFY_FAIL` is recorded against that disc, the message names `lcsas
  disc deprecate <label> <location>` and the stage that replaces it, and
  `lcsas status` lists the disc as needing a re-burn. A receipt cannot
  tell which disc was in the drive; the message says how to clear the
  failure when the disc checked was not the one kept there;
- failing, with no disc of the volume in service there: a failed first
  disc, as any failing receipt.

In one `import-receipts` run the `verify_only` receipts are imported
after the others, in the order of their check times, whatever the order
of the files (`ReceiptImport.import_files`): a check of a disc comes
after the receipt of its burn. `lcsas verify <label> --mark-failed
--location <location>` on A stays the way to record a failed check that
left no receipt (the disc could not be read at all).

**Expected outcome:**

- One physical disc burned at `--device`.
- Optionally one receipt JSON on disk, containing every datum needed for
  later catalog import (label, location, device, burn date, ISO hash,
  verify result, hash read back from the disc, session id).
- Exit code `0` on success, `1` on missing ISO, missing `--location`
  with `--emit-receipt`, a receipt file that belongs to another disc, or
  verify failure (including a disc whose bytes differ from the ISO).
- No changes to any SQLite catalog; the local filesystem is the only
  state touched.

**Variant axes that apply:**

- **Media type:** Mostly transparent — `xorriso -as cdrecord -dao`
  drives BD-R, BD-RE, M-DISC, and DVD identically. The ECC layer is
  already baked into the ISO at staging time
  (`src/lcsas/burn/orchestrator.py`) so no media-specific behaviour
  is needed here.
- **Optical drive count:** The command is single-drive; multi-drive
  burning is achieved by running multiple `burn-iso` invocations in
  parallel against distinct `--device` paths, each emitting its own
  receipt file (auto-naming uses `<label>_<location>.json` so
  collisions are avoided when locations differ).
- **Multi-copy:** Re-burns of the same volume to additional locations
  are handled by running `burn-iso` again with a different `--location`
  and `--allow-other-location`
  (each produces a distinct receipt; on import the catalog detects the
  already-VERIFIED volume and only records another disc — see "Receipt
  ingestion" below).
- **ECC:** Not toggled here; the ISO is consumed as-is.
- **Recovery tier:** N/A — this is a pure write-path tool.

The **Multi-repository** and **OS** axes do not change behaviour for this
command.

**Test coverage:**

- `tests/unit/test_cli_burn.py::TestCmdBurnIso::test_burn_iso_missing_file` — missing-ISO bail-out.
- `tests/unit/test_cli_burn.py::TestCmdBurnIso::test_burn_iso_file_exists` — happy path, runner
  invoked, exit 0.
- `tests/unit/test_cli_burn.py::TestCmdBurnIso::test_burn_iso_emit_receipt_requires_location` — guard for
  `--emit-receipt` without `--location`.
- `tests/unit/test_cli_burn.py::TestCmdBurnIso::test_burn_iso_emits_receipt_with_label_inferred` — parent-dir label
  inference; receipt structure asserted (label, location,
  `verify_passed`, 64-char SHA-256).
- `tests/unit/test_cli_burn.py::TestCmdBurnIso::test_burn_iso_emits_receipt_with_explicit_label` — `--label` overrides
  inference; receipt path is honoured as a file (not a directory).
- `tests/unit/test_cli_burn.py::TestCmdBurnIso::test_burn_iso_receipt_records_verify_failure` — failed verify still
  emits a receipt with `verify_passed: false` and exits 1.
- `tests/unit/test_iso_sidecar_1299.py` — the `.iso.staged` file: a
  damaged copy and another location are refused before the burn, a data
  ISO without the file is refused unless `--allow-no-staged-file` is
  given, and the label to write is said last.
- `tests/unit/test_burn_iso_readback.py` — the read-back; the tray cycle
  before it, and a drive that does not show the new disc (#1318).
- `tests/unit/test_xorriso.py::test_burn_iso_args` — underlying xorriso command
  shape.
- `tests/unit/test_subprocess_timeouts.py::test_burn_iso_timeout_raises_runtime_error` — timeout handling.
- `tests/unit/test_burn_iso_receipt_io.py::TestEmitReceiptCreatesParents` —
  `--emit-receipt` into a directory tree that does not exist yet creates
  every missing parent (`mkdir(parents=True)`) and writes the receipt at the
  exact path given (`::test_nested_missing_dirs_are_created`), alongside a
  single missing parent, an existing parent, replacing this disc's own
  receipt, and a failed burn leaving no receipt and creating no directories.
- `tests/unit/test_burn_iso_receipt_io.py::TestReceiptIsFsynced` — the receipt
  file is `fsync()`-ed exactly once, after every byte has been flushed
  (`::test_receipt_file_is_fsynced_with_all_data_already_flushed`); the same
  holds for the receipt of a failed verify and for a receipt written into a
  directory target, and no receipt requested means no `fsync`.
- `tests/unit/test_burn_iso_receipt_io.py::TestEmitReceiptMissingFolder` —
  `--emit-receipt receipts/` and `--emit-receipt receipts` with no such
  folder create it and write `<label>_<location>.json`; three burns leave
  three receipts; a file where the folder should be is refused before
  the burn (#675).
  `::TestEmitReceiptCreatesParents::test_existing_receipt_of_another_volume_is_refused`
  — another volume's receipt is kept and nothing is burned.
- `tests/unit/test_burn_iso_readback.py` — the read-back against a
  stand-in device file (#664): a matching disc passes and its hash is in
  the receipt; a disc with part of the image zeroed, or shorter than the
  ISO, fails with `verify_passed: false`; exactly the ISO's length is
  read; an unreadable or wrong disc is not read back. `TestVerifyOnly`
  covers `--verify-only` (#673). `test_iso_sidecar_1299.py` covers a
  check against a receipt or an `.iso.staged` file, and
  `test_portable_burn_loop.py::test_yearly_recheck_from_the_receipt_needs_no_iso`
  its import (#1216).
- `tests/integration/test_portable_burn_loop.py::test_disc_that_differs_from_the_iso_fails_the_readback`
  and `::test_lost_receipt_is_replaced_by_verify_only` — the same through
  stage, burn-iso and import.
- `tests/e2e/test_burn_verify_disc.py::test_burn_iso_readback_pass_then_altered_image_fails`
  — the read-back against a CDEmu drive: a disc whose image is altered
  by one byte fails. Opt-in (`LCSAS_BURN_E2E=1`, `make verify-burn-e2e`);
  it skips without `cdemu` and `xorriso`.

**Gaps in coverage:**

- (Resolved, #514) `--no-verify` records `verify_passed: null` (not
  verified), and import keeps such a volume `BURNED`, never `VERIFIED`
  (`TestCmdBurnIso::test_burn_iso_no_verify_records_null_not_true`,
  `TestCmdCatalogImport::test_import_unverified_burn_is_burned_not_verified`).
- (Resolved, #514) The default label is the ISO's PVD volume ID, so a
  staged `<session>/<volume_label>.iso` gets the right label:
  `TestCmdBurnIso::test_burn_iso_label_defaults_to_the_iso_volume_id`.
  The older label-inference tests
  (`test_burn_iso_emits_receipt_with_label_inferred` and
  `_receipt_records_verify_failure`) still use a label-named parent
  directory (`ARCHIVE_TEST_0001/vol.iso`), which is now only the
  fallback for an ISO without a readable PVD.

**Source refs:**

- `build_parser()` in `src/lcsas/cli/parser.py` — argparse wiring for `burn-iso`.
- `cmd_burn_iso` in `src/lcsas/cli/commands/burn.py` — handler and dispatch.
- `src/lcsas/iso/xorriso.py` — `burn_iso` and `verify_disc`.
- `src/lcsas/burn/device_verify.py` — `read_device_sha256`, shared with
  `lcsas burn`.
- `src/lcsas/utils/hashing.py` — `sha256_file`.
- `tests/unit/test_cli_burn.py` — `TestCmdBurnIso` test class.

---

## Remote burner — assemble on A, burn on B, reconcile on A

**Purpose:** Run the burn pipeline across two machines so that the
catalog stays on the trusted "master" host (A) while physical burns
happen on a host with better optical hardware or close to the location
where its discs will be kept (B).

**Prerequisites:**

- Master host **A** has the canonical `catalog.db`, the LCSAS config,
  Rustic mirror access, and a writable staging area.
- Burner host **B** has `xorriso` ≥ 1.4.0, an optical drive, and a
  directory where ISOs and receipts can land.
- A one-way (or round-trip) transport channel between A and B —
  scp/rsync over SSH, a courier USB stick, a write-once jump host, etc.
  ISOs go A → B; receipts go B → A.

**Steps:**

1. **On A — stage.** Run `lcsas stage [--media-type ...]` to bin-pack
   unarchived packs into one or more volumes; each volume is staged
   into `<staging>/<session>/<volume_label>/`, an ISO is created next
   to it as `<staging>/<session>/<volume_label>.iso`, and ECC is
   applied. Volumes are written to the catalog in `STAGING` status
   (`src/lcsas/burn/orchestrator.py`).
2. **On A — check staging.** The session manifest `session.json` is
   written into the session directory and lists every volume label,
   ISO path, UUID, and set of pack row numbers (`pack_ids`)
   (`src/lcsas/burn/orchestrator.py`). This is the manifest you
   ship alongside the ISOs.
3. **Transport.** Copy each `<volume_label>.iso` from A to B with the
   `<volume_label>.iso.staged` file beside it (`<volume_label>.iso*`
   names both): B then refuses a damaged copy before the burn and knows
   the location. Optional: also copy `session.json` and the per-volume
   directory's `volume_info.json` so whoever runs the burner can sanity-check
   what they are about to write. The ISO already embeds the disc
   catalog and the tier-3 Python reader
   (`src/lcsas/staging/metadata.py`), so the disc is self-describing
   regardless of which host burns it.
4. **On B — burn.** For each ISO, run `lcsas burn-iso <iso> --device
   /dev/srN --emit-receipt <receipts-dir> [--location <location-name>]
   [--label <volume_label>] [--session <session-id>]`. `--location` and
   `--session` come from the `.iso.staged` file when it is beside the
   ISO. `--label` defaults
   to the ISO's PVD volume ID, the label it was mastered with, so it can
   be left out for ISOs from `lcsas stage` (#514; before that the default
   was the session directory's name and the identity check failed).
   `--session` ends up in the receipt's `session_id` field and may be
   left out. The import finds the volume by its label. It uses this field
   only to pick the burn session to update when the volume is in more
   than one (else the newest one), and keeps the value verbatim in the
   `BURN_RECEIPT_IMPORTED` audit event (`build_parser()`, `cmd_burn_iso`).
5. **On B — collect receipts.** Each burn writes one JSON receipt to
   the directory passed to `--emit-receipt`, auto-named
   `<label>_<location>.json`
   (`cmd_burn_iso`). After all burns finish, B has
   one receipt per (volume, location) pair.
6. **Transport back.** Copy the receipt directory back to A. Receipts
   are small JSON files; bandwidth and trust requirements are minimal.
   A receipt does not contain Rustic secrets or pack contents.
7. **On A — reconcile.** Import the new receipts, then move them into an
   `imported/` subfolder, so the next round imports only its own:

   ```
   lcsas catalog import-receipts <receipts-dir>/*.json
   mkdir -p <receipts-dir>/imported
   mv <receipts-dir>/*.json <receipts-dir>/imported/
   ```

   Each receipt transitions its volume's status (or records another disc
   if the volume is already VERIFIED — see next section). A receipt that
   is refused stays refused until you fix the cause; read the messages
   before you move the files. Importing a receipt again is harmless: it
   is reported as "already imported" and changes nothing (#666).
8. **Optional — physical handoff.** If the burner is also where the
   discs will be kept, the discs stay where they are. If they
   are being couriered to a third place, follow up with `lcsas location
   move <label> --from <burner-location> --to <location>` after the disc
   physically arrives (`build_parser()`, `cmd_location`).

**Expected outcome:**

- Catalog on A reflects every successful burn on B (`STAGING →
  BURNING → VERIFIED` for first burns, plus a `volume_copies` row per
  location).
- A failed verify on B leaves the volume `STAGING` on A (#483), records
  no disc, and writes a `VERIFY_FAIL` event. `lcsas status` then lists
  the volume under "needs re-burn" with one next step (#671, #728;
  `ReceiptImport`): while the session's ISO is still in A's
  staging area, burn it again (`lcsas burn --session <id> --location
  <location>`, or `burn-iso` it again on B and import that receipt);
  once the ISO is gone, stage it again for that location with
  `lcsas stage --for-location <location>` and burn the new volume.
- A complete audit trail exists on A: every receipt-imported event
  includes the receipt filename in its detail field
  (`ReceiptImport`).

**Variant axes that apply:**

- **Multi-copy:** This is the single most common reason to use the
  remote workflow — host A stages once, host B burns one disc for its
  location, a second ISO goes to host C which burns its own disc, both
  receipts come back to A. The catalog merges them via two
  `volume_copies` rows for the same volume_id (re-burn case handled by
  `ReceiptImport`).
- **Multi-repository:** Each volume can contain packs from several
  repositories; the receipt is repository-agnostic — it carries only the
  volume label — so multi-repository archives need no special handling at
  burn-iso time.
- **Optical drive count:** B can run multiple `burn-iso` invocations in
  parallel against distinct devices and locations; each gets its own
  receipt.
- **ECC:** Applied on A at staging time; B is unaware of it.
- **Media type:** Optical only.
- **Recovery tier:** N/A.

**OS** does not vary behaviour here as long as xorriso is available on
B.

**Test coverage:**

- The two halves of the workflow have unit-level coverage individually
  (`test_burn_iso_*` and `test_import_*` test classes — see the per-
  command sections of this document). The receipt JSON format is
  pinned by the burn-iso tests and consumed by the import tests using
  the same field names, providing implicit end-to-end coverage at the
  format level.
- The session-staging side is covered by
  `tests/unit/test_session_pipeline.py` and
  `tests/unit/test_burn_orchestrator.py`.

**Gaps in coverage:**

- (Resolved, #517) The two halves are chained through the real handlers
  (stage, `burn-iso --emit-receipt`, `catalog import-receipts`) by
  `tests/integration/test_portable_burn_loop.py`.
- (Resolved) The `session_id` carried by a remote-burn receipt is
  preserved verbatim in the `BURN_RECEIPT_IMPORTED` audit event and
  asserted by `tests/unit/test_cli_catalog.py::TestCmdCatalogImport::test_import_persists_receipt_provenance`.
  For volume status transitions `ReceiptImport` consults only
  `volume_label`, `location`, `verify_passed`, `burn_date`, `iso_sha256`,
  and `iso_size_bytes`. The `session_id` picks the burn session that the
  receipt's copy beside the catalog names, when that session holds the
  volume (else the volume's newest).
- The dates of a receipt are recorded as it gives them. One dated before
  its volume was staged gives a warning (#1334): the clock of the
  computer that burned the disc was wrong.
- (Resolved, #968) An import leaves what a local `lcsas burn` leaves. The
  burn session's status follows from its volumes, as after a local burn
  (#1216): `PARTIAL` while some of them have no disc yet, `COMPLETE` once
  every one was burned; a `CLEANED` one stays `CLEANED`. Each imported
  receipt is also copied
  to `<catalog dir>/receipts/<session>_<label>_<location>.json` (a
  failing one to `..._<location>_FAILED_<burn date>.json`, so it never
  replaces a good disc's receipt, #1207; one of a later check that passed
  to `..._<location>_CHECKED_<date>.json`, #1216), the name
  the local burn gives its own, with the session filled in, so the
  documented replay of that folder covers remote burns too. A receipt
  imported from that folder is not copied onto itself.
  `tests/integration/test_session_cleanup_messages.py`.

**Source refs:**

- `build_parser()` in `src/lcsas/cli/parser.py` — `burn-iso` and
  `catalog import-receipts` CLI wiring.
- `cmd_burn_iso` in `src/lcsas/cli/commands/burn.py`.
- `cmd_catalog_import` in `src/lcsas/cli/commands/catalog.py`, a thin
  caller of `ReceiptImport` in `src/lcsas/burn/receipt_import.py`.
- `src/lcsas/burn/receipt.py` — the receipt's shape (`BurnReceipt`),
  its file and its reading (`read_receipt`).
- `src/lcsas/burn/orchestrator.py` — `stage()` (on host A) and the
  session manifest + receipt writers.
- `src/lcsas/staging/metadata.py` — disc catalog injection.

---

## Receipt ingestion — `lcsas catalog import-receipts`

**Purpose:** Pull one or more burn receipts produced by remote (or
local) `burn-iso` runs into the canonical master catalog, advancing
volume status and recording discs and audit events. This is the only
"write" path that mutates the catalog based on out-of-band burn
evidence; everything else in the catalog is produced by a live burn
pipeline.

**Prerequisites:**

- An LCSAS config file: from `--config`, `$LCSAS_CONFIG` or the default
  path (`cmd_catalog_import`).
- Read/write access to the master `catalog.db` (defaults from config;
  overridable via `--catalog`).
- One or more receipt JSON files with the keys `volume_label`,
  `location` and `verify_passed` (`ReceiptImport`).
- The referenced volume must already exist in the master catalog —
  i.e. `lcsas stage` must have run for it.
- The receipt's location must be registered (`lcsas location add`).

Every receipt that cannot be imported is refused with a message and
writes nothing. The other receipts of the batch are still imported, and
the command exits non-zero (#669).

**Options:**

- `--allow-unhashed` — let a passing receipt make its volume VERIFIED
  when its ISO hash cannot be matched to the staged ISO (the receipt
  has no `iso_sha256`, or no hash was recorded at staging, as for the
  newest burn session after a `catalog rebuild`). Check the disc first.
- `--allow-other-location` — accept a first disc at a location other
  than the one its volume was staged for, or a `--verify-only` receipt of
  another disc at a location that the volume's disc was moved from.

**Steps:**

1. Load the LCSAS config; refuse if `--config` was not provided
   (`ReceiptImport`).
2. Open `catalog.db` under a locked connection and ensure the schema
   exists (`ReceiptImport`,
   `src/lcsas/db/connection.py`, `src/lcsas/db/schema.py`).
3. For each receipt file:
   1. Parse JSON; refuse a file that cannot be read or is not a JSON
      object (`ReceiptImport`).
   2. Check the fields: `volume_label` and `location` must be non-blank
      strings, `iso_size_bytes` a non-negative integer, and
      `verify_passed` JSON `true`, `false` or `null` — nothing else, so
      the string `"false"` is refused, not read as passed (#669).
   3. Look up the volume by label; refuse the receipt if it is unknown.
   4. Already imported (#666): if a receipt with the same location,
      burn date and ISO hash was imported for this volume before, say
      "already imported" and change nothing. This is not an error. The
      same goes for a receipt that `lcsas burn` wrote on this catalog
      (#727): the burn records the disc, and dates its verify events,
      with the receipt's burn date, so the receipt matches them, also
      when the disc failed verification or a later disc at that location
      replaced the record. If
      that disc has since been recorded lost, destroyed or deprecated,
      the message says so, and the disc stays that way.
   5. Location (#669): refuse a location that is not registered, as
      `lcsas burn` does; the message lists the known locations. A
      receipt for a volume with no verified disc yet (STAGING, BURNING
      or BURNED) must name the location the volume was staged for
      (`volumes.location`), unless `--allow-other-location` is given.
      Volumes staged before that column was set are not checked, and a
      VERIFIED volume taking a disc at another location is the
      multi-copy path, also not checked.
      Unfinished staging (#665): a receipt for a never-burned volume
      (STAGING or BURNING) whose staging did not finish (no ISO hash
      was recorded, so mastering or ECC was cut short and the ISO may
      lack RS03 data) is refused unless `--allow-incomplete-staging` is
      given.  The fix is `lcsas session abort <session>` and a new
      `lcsas stage`.
      Killed stage (#1318): a receipt for a volume with no verified disc
      whose burn session's staging folder has no `session.json` (the
      stage was killed hard, #862) is refused the same way, with the
      same flag: the volumes that stage had finished have an ISO and a
      hash, but their discs list backups whose packs were planned for
      volumes never made.  `lcsas burn` refuses that session; a copy of
      its ISO burned on another computer reaches the catalog only here
      (`killed_stage_of`).
   6. Staged-ISO guard (#644): compare the receipt's `iso_sha256` and
      `iso_size_bytes` with the values recorded on the volume
      (`volumes`, schema v13) when its ISO was mastered.  On a
      difference, **reject** the receipt (both hashes named): the disc
      was burned from a copy of the ISO that is not the one staged, for
      example one damaged on its way to the burner.  `burn-iso`'s own
      verify cannot catch this, since it compares the disc with the file
      it was given (#664), not with the ISO that was staged
      (`volume_iso` in `src/lcsas/db/volume_iso.py`).  The refusal
      ends "Copy the ISO again, check it with sha256sum, and re-burn.",
      unless `lcsas burn` would refuse that re-burn (the session was
      staged before a password split): then it ends with the split's
      fix instead (#1159, `reburn_plan` in
      `src/lcsas/burn/next_step.py`).  When another volume of the
      session has no disc recorded, that fix first says to import the
      receipt of any such volume burned with `burn-iso`, since its
      `lcsas session abort` deletes a volume with no disc recorded
      (#1265, `BurnPlan.receipt_step`); a failing receipt's
      needs-re-burn sentence (`reburn_hint`), and the "To try again:"
      of a failing new disc of a volume that keeps its disc there
      (`replacement_hint`), say the same.
   7. Issue #18 hash guard: if any prior `BURN_RECEIPT_IMPORTED` event
      for this volume recorded a different `iso_sha256`, **reject** the
      receipt.
   8. Missing hash (#669): when the check in step 6 cannot be made (no
      hash in the receipt, or none recorded at staging), a passing
      receipt for a volume with no verified disc yet is refused unless
      `--allow-unhashed` is given. Other receipts are imported with a
      warning that the check was SKIPPED.
   9. Lost disc (#666): if the disc recorded at this location is
      DESTROYED or DEPRECATED, refuse a receipt whose burn date is not
      later than the time that was recorded. A receipt for a disc burned
      after it (a real re-burn) puts the disc back in service.
   10. Older disc (#754): if the disc in service at this location was
      burned after the receipt's disc (it was burned again there), the
      disc record keeps its burn date and verify time. A passing receipt
      only adds an ISO hash and size the record lacks (a disc recorded
      by `lcsas verify --disc --location` after a rebuild has none). A
      failing one records no `VERIFY_FAIL_REBURN`. Only the
      `BURN_RECEIPT_IMPORTED` event is written, so a re-run says
      "already imported". This is not an error. A recorded burn date in
      the future (a computer's clock was ahead) does not make that disc
      the newer one (#1216): the receipt is then imported as usual.
   11. Status (#670): a volume with no verified disc yet (STAGING,
      BURNING or BURNED) is handled the same way whatever its status:
      - `verify_passed: true` → `VERIFIED` + `mark_closed` +
        `VERIFY_PASS` event.
      - `verify_passed: null` (`burn-iso --no-verify`) → `BURNED`.
      - `verify_passed: false` → back to `STAGING` (#483) +
        `VERIFY_FAIL` event, and no disc is recorded (BURN-05). The
        message names the next step, the same one `lcsas status` gives
        (#671, #728): while the session's ISO is still in the staging
        area, `lcsas burn --session <id> --location <location>`; once it
        is gone, `lcsas stage --for-location <location>` and burn the
        new volume. A volume that already has a disc gets a
        `VERIFY_FAIL_REBURN` event instead. Either event is dated at the
        receipt's `burn_date` (in UTC; the import time if it is missing,
        unreadable or in the future), when `burn-iso` read the disc
        back, as the direct burn dates it (#727, #1233): a failure
        imported after a later good disc's receipt is older than that
        disc's check, so `consolidate --deprecate` counts the good disc
        as passed.
        When a disc of the volume is already in service at that
        location, the failure is the new disc's, which was not recorded
        (#1207): the warning says `The disc of it already recorded at
        <location> is unchanged and still in service.  To try again:`
        and the next step, and `lcsas status` says a replacement burn failed there
        (while the session's ISO is in the staging area), not that the
        disc there failed; `consolidate --deprecate` does not count it
        against that disc either.
        A failing receipt of a check that burned nothing (`verify_only:
        true`, the yearly read-back) while a disc of the volume is in
        service there is about that disc (#1318): a `VERIFY_FAIL` naming
        it is recorded, as `verify --mark-failed` records one, the
        warning names `lcsas disc deprecate <label> <location>` and the
        stage that replaces it, and `lcsas status` lists the disc as
        needing a re-burn.
      An already-`VERIFIED` volume keeps its status. Every passing
      receipt writes a `VERIFY_PASS` event, as the direct burn does,
      naming the disc it recorded (schema v12, #1183), so
      `lcsas status` sees the newest verify result of each disc.
   12. Unless the verify failed, or the receipt is a `verify_only` one of
      a disc in service there (#1216), add a `volume_copies` row for this
      `(volume_id, location)` pair, stamping the burn date.  When the stage
      recorded no ISO hash or size, the receipt's become the volume's;
      they never replace a recorded one.  For a receipt with
      `verify_passed: true` it also sets `last_verified_at` to the
      receipt's `burn_date` (in UTC; the import time if it is missing,
      unreadable or in the future), since `burn-iso` read the disc back
      right after burning and compared its SHA-256 with the ISO (#664;
      `--verify-only` read it back at that time), so `lcsas status` does
      not count the disc as
      never verified (#646).  A `--no-verify` receipt leaves it NULL.
      Discs imported before #646 keep a NULL `last_verified_at` and are
      listed by `lcsas status --stale-discs` until `lcsas verify <label>
      --disc` is run on them.
   13. Record a `BURN_RECEIPT_IMPORTED` audit event whose `detail` is a
      JSON blob of the receipt provenance (`iso_sha256`, `burn_date`,
      `session_id`, `device`, receipt filename,
      `verify_passed`).
   14. Commit per receipt.
4. Password split after the stage (#1152): once every receipt is
   imported, for each burn session and location with a disc recorded
   in this run, check whether a repository's password was split after
   the session was staged and before the disc was burned (the
   receipt's `burn_date`; a date that cannot be read counts as after
   the split). `lcsas burn` refuses that burn, but `burn-iso` opens no
   catalog, so the disc exists. It stays recorded, and one WARNING per
   session and location gives the split text of `lcsas burn` for a
   burned volume (`imported_split_warning` in
   `src/lcsas/burn/next_step.py`): its
   discs do not show the split, so deprecate each one (`lcsas disc
   deprecate <label> <location>`) and stage the packs again (`lcsas
   stage --for-location <location>`); `lcsas stage --clean --session
   <id>` removes the session's ISOs.
   When the session still has a volume with no disc recorded, `stage
   --clean` refuses it, so the warning puts `lcsas session abort <id>`
   first. Before that it says to import the receipt of any of those
   volumes that was burned with `burn-iso`, since the abort deletes a
   volume with no disc recorded, and it names each of them whose
   receipt this run refused: do what that message says before the
   abort.  A receipt refused with the split's fix (its ISO hash, as
   above) is not named: that fix stages again, and so does the
   warning's (#1265).
   A split recorded with `password split --record-existing` is known
   only to the day printed on its cards (#1159), read in the time zone
   lcsas runs in (its `TZ`; run it in the zone `password split` dated
   the cards in): a session staged on that day counts as staged before
   the split, unless it was staged after the record was written, and a
   disc burned on that day, or after the record was written, counts as
   burned after it, so a disc burned earlier that day is warned of too.
   A record made by rc15 or earlier holds only the day, so every
   session staged that day counts. A card that prints no date gives an
   unknown date: every session staged before the record counts, and
   every disc burned after the stage. That is on purpose (a false
   warning costs a disc, a missed one leaves wrong split text on a
   disc).
   Not warned of: a disc burned before the split (for example a receipt
   replayed onto a rebuilt catalog; with a split from a card that
   prints no date, the split's date is unknown, so such a receipt is
   warned of too), and a disc that failed
   verification. No disc is recorded for that one, and its own message
   already names the split: for a volume never burned, `lcsas session
   abort <id>` and a new stage; for one burned before, stage the packs
   again. The exit code is not changed.
5. Log how many receipts were imported, already imported, kept out by
   a newer disc, and rejected; exit non-zero if any was rejected (`cmd_catalog_import`).

**Expected outcome:**

- One `volume_copies` row per `(volume_id, location)` in the receipts
  that passed or were not verified.
- One status change per first-time-burned volume (to VERIFIED, BURNED,
  or back to STAGING) with a `volume_events` row citing the receipt
  filename in `detail`.
- For volumes that were already `VERIFIED` at import time, **no**
  status change — only a `volume_copies` row is added (the "re-burn to a
  new location" path)
  (`ReceiptImport`;
  asserted by `TestCmdCatalogImport::test_import_reburn_only_adds_copy`).
- Exit `0` when every receipt was imported, already imported, or older
  than the disc recorded at its location.
  Exit `1` when any receipt was refused — malformed, unknown volume or
  location, wrong location, missing hash, a lost disc, or an ISO hash or
  size that differs from the staged ISO (#644) or from a prior receipt
  (#18) — while the good receipts are still imported
  (`tests/unit/test_cli_catalog.py`, and end to end with a
  byte flipped in B's copy of the ISO,
  `tests/integration/test_portable_burn_loop.py::test_iso_damaged_in_transit_is_rejected_at_import`).

**Variant axes that apply:**

- **Multi-copy:** First-class — a single volume can have many receipts
  (one per location); each adds a `volume_copies` row, and the volume
  remains `VERIFIED` after the first one passes.
- **Multi-repository:** Volumes carry packs from several repositories but
  the receipt and import path are repository-agnostic.
- **Recovery tier:** Indirectly affected — without imported receipts,
  the catalog cannot answer "where is this pack physically?" and
  restore planning degrades. This is why receipt-import discipline is
  critical to the restore contract.

**Media type, Optical drive count, OS, ECC** do not vary import
behaviour.

**Test coverage:**

- `tests/unit/test_cli_catalog.py::TestCmdCatalogImport::test_import_receipts_from_json` — basic import path.
- `tests/unit/test_cli_catalog.py::TestCmdCatalogImport::test_import_transitions_staging_to_verified` — STAGING →
  VERIFIED with `VERIFY_PASS` event and `closed_at` set.
- `tests/unit/test_cli_catalog.py::TestCmdCatalogImport::test_import_keeps_staging_on_verify_fail` — the volume
  stays STAGING (#483) with a `VERIFY_FAIL` event, `closed_at` left null.
- `tests/unit/test_cli_catalog.py::TestCmdCatalogImport::test_import_reburn_only_adds_copy` — already-VERIFIED
  volume keeps its status; just a `volume_copies` row is added.
- `tests/unit/test_cli_catalog.py::TestMalformedReceiptFile` — a
  truncated, empty, non-JSON or trailing-comma file, a nonexistent path, a
  directory in place of a receipt, and JSON that is not a receipt object
  (`[]`, a bare string, `{}`) are each skipped with a warning, exit 1
  (#669), and leave the catalog tables unchanged.
- `tests/unit/test_cli_catalog.py::TestMissingKeys` — a receipt
  missing `volume_label`, `location` or both is skipped and the missing keys
  are named (and only those); a receipt with just those two keys and
  `verify_passed` imports (the other keys are optional).
- `tests/unit/test_cli_catalog.py::TestOrphanReceipt` — a receipt
  whose `volume_label` is not in the catalog is skipped, writes nothing
  (not even its `location` row, and no volume is invented), and the label
  match is exact, not a prefix match.
- `tests/unit/test_cli_catalog.py::TestMixedBatch` — a batch
  mixing good and bad receipts (malformed, missing keys, orphan,
  nonexistent file), bad first or bad last, still imports the good receipt
  and leaves no trace of the bad one; bad receipts sandwiching two good ones
  import both; an all-bad batch exits 1 and changes nothing; and an
  `iso_sha256` mismatch exits 1 yet does not stop the rest of the batch
  (`::test_hash_mismatch_exits_nonzero_but_does_not_stop_the_batch`).
- `tests/unit/test_cli_catalog.py::TestReimport` (#666) — the
  same receipt imported twice changes nothing the second time and says
  "already imported" (also for a receipt imported before the burn date was
  recorded in the event); after `disc destroy --lost` the old receipt
  leaves the disc DESTROYED with a warning, another receipt not newer than
  the loss is refused, and a later re-burn puts the disc back in service.
- `tests/unit/test_receipt_replay_direct_burn.py` (#727) — a receipt
  written by a direct `lcsas burn` (verified, `skip_burn`, failed verify,
  or the first of two discs burned at one location) replayed on the same
  catalog is "already imported" and changes no volume, disc or event row;
  on a catalog rebuilt from the disc it still imports.
- `tests/unit/test_import_receipt_order.py` (#754) — two receipts of
  discs burned at one location, imported in either order into a rebuilt
  catalog, leave the newer disc's burn date, verify time and hash; a
  failed older receipt asks for no re-burn; an older receipt adds the
  hash to a disc recorded by `verify --disc --location`.
- `tests/unit/test_cli_catalog.py::TestStrictReceipt` (#669) — a
  non-boolean or missing `verify_passed` is refused; an unknown location is
  refused and the known ones are listed; a refused receipt exits 1 while
  the good one still imports; a location other than the staged-for one is
  refused unless `--allow-other-location`; a volume without a staged-for
  location is not checked.  `TestStagedIsoCheck::test_receipt_without_hash_warns_that_the_check_was_skipped`
  pins `--allow-unhashed`.
- `tests/unit/test_cli_catalog.py::TestFirstDiscStates` (#670) —
  a passing receipt makes a STAGING, BURNING or BURNED volume VERIFIED with
  `closed_at` and `VERIFY_PASS`, and `lcsas stage` no longer selects its
  packs; a failed receipt returns a BURNING or BURNED volume with no disc
  to STAGING.
- `tests/unit/test_cli_catalog.py::TestFailedBurnNextStep` (#671)
  — fail, status, re-burn, pass: with the ISO kept, the import message
  and `lcsas status` name `lcsas burn --session` (#728), the for-location
  query leaves the packs out while the ISO is kept and takes them once it
  is gone (#1216), and the passing re-burn clears "needs re-burn";
  a pass at another location does not clear a failure.
- `tests/unit/test_cli_catalog.py::TestMalformedReceiptFile` also
  pins the shapes that used to abort the whole batch (#522): a file that
  is not valid UTF-8 (UTF-16 from a PowerShell `>`, binary garbage), JSON
  that is `null`, a number or `true`, an `iso_size_bytes` that is not a
  non-negative integer (which also must not leave a stray `locations`
  row), and a non-string or blank `volume_label` / `location` are each
  skipped and the later receipts still import
  (`::test_undecodable_file_is_skipped_and_later_receipts_still_import`,
  `::test_scalar_json_is_skipped_and_later_receipts_still_import`,
  `::test_invalid_size_is_skipped_and_writes_nothing`,
  `::test_non_string_or_blank_label_or_location_is_skipped`).

**Gaps in coverage:**

- (Resolved) `iso_sha256` and `iso_size_bytes` are persisted onto the
  volume when its stage recorded none, and `iso_sha256`, `session_id` and `device` are
  persisted as a `BURN_RECEIPT_IMPORTED` audit event
  (issue #18 — `ReceiptImport`), pinned by
  `TestCmdCatalogImport::test_import_persists_receipt_provenance` and
  `::test_import_rejects_hash_mismatch`. (Resolved, #514) A
  `verify_passed: false` receipt records no disc:
  `TestCmdCatalogImport::test_import_failed_first_burn_records_no_copy`
  and `::test_import_failed_reburn_records_event_not_copy`.

**Source refs:**

- `build_parser()` in `src/lcsas/cli/parser.py` — argparse for `catalog
  import-receipts`.
- `cmd_catalog_import` in `src/lcsas/cli/commands/catalog.py` — handler and dispatch;
  the rules are `ReceiptImport` in `src/lcsas/burn/receipt_import.py`.
- `src/lcsas/db/lifecycle.py` — `VolumeLifecycle`, the receipt
  events (`passing_receipt_imported`, `unverified_receipt_imported`,
  `failing_receipt_imported`) and the status graph;
  `src/lcsas/db/volumes.py` — `mark_closed`.
- `src/lcsas/db/volume_copies.py` — `add_volume_copy` upsert,
  `get_copy_at_location`, `get_disc_retired_at`.
- `src/lcsas/db/volume_events.py` — `add_event`, `get_events_for_volume`.
- `src/lcsas/db/locations.py` — `resolve_location`.
- `tests/unit/test_cli_catalog.py` — `TestCmdCatalogImport` test class.

---

## Failure modes

This section catalogues realistic ways the portable workflow can break
and how the code responds today.

### Partial burn (xorriso dies mid-burn)

- **Symptom:** xorriso exits non-zero before the ISO is fully written
  (cable yank, drive eject, write error, timeout).
- **Behaviour:** `SubprocessXorrisoRunner.burn_iso` raises (see
  `src/lcsas/iso/xorriso.py` —
  `CalledProcessError` is logged and re-raised after
  `_translate_burn_error`; `TimeoutExpired` becomes a `RuntimeError`
  via `_handle_timeout`).
- **Catalog impact:** None on the burner — no catalog is touched. No
  receipt is emitted because the receipt-write step
  (`cmd_burn_iso`) is reached only after the burn
  and (optionally) the verify both complete.
- **Fix:** Discard the bad disc; re-run `burn-iso` with a fresh
  disc. No reconciliation needed on host A.

### Partial burn that passes write but fails verify

- **Symptom:** xorriso reports a successful write, but the disc names
  another volume, the read-back fails, or the bytes read back from the
  disc do not have the ISO's SHA-256 (the log names both hashes).
- **Behaviour:** `cmd_burn_iso` sets `verify_passed = False` and, when
  the disc was read back, records the hash read in `device_sha256`. The
  receipt is **still written** with `verify_passed: false`; the
  process exits 1 (`cmd_burn_iso`). The disc is physically present
  but suspect.
- **Catalog impact on import:** the volume stays `STAGING` (#483, as
  `burn_session` does) and a `VERIFY_FAIL` audit event is appended.
  No `volume_copies` row is added (BURN-05, #514): a disc that failed
  verification is not counted as holding the volume, so its packs stay
  unarchived. While the session's ISO is in A's staging area `lcsas
  stage` leaves them out and names the re-burn; once it is gone the next
  stage takes them (#1216; `ReceiptImport`;
  `TestCmdCatalogImport::test_import_keeps_staging_on_verify_fail`,
  `::test_import_failed_first_burn_records_no_copy`). `lcsas status`
  lists the volume under "needs re-burn" (#671).
- **Fix:** While the ISO is still in A's staging area, burn it again:
  `lcsas burn --session <id> --location <location>`, or `burn-iso` again
  on B and import that receipt. Once it is gone, stage the packs again
  with `lcsas stage --for-location <location>` and burn the new volume.
  The import message and `lcsas status` name the same step (#671, #728).
  Do not keep the suspect disc.

### Missing receipt (burn happened, JSON never arrived)

- **Symptom:** Host A never receives a receipt for a known burn on B.
- **Behaviour:** The volume remains in `STAGING` (or whatever state
  it had before staging). There is no way for the canonical catalog
  to learn about the burn until the receipt is retrieved.
- **Fix options:**
  1. Re-fetch the receipt from B (still on disk unless deleted).
  2. Check the burned disc against the ISO and write a new receipt,
     without burning again (#673). Put the disc in the drive on a
     machine that has the ISO, or only its `.iso.staged` file, and run
     (with that file in place of the ISO when the ISO is gone):

     ```
     lcsas burn-iso <volume_label>.iso --verify-only --device /dev/srN \
         --emit-receipt <receipts-dir>/ --location <location-name>
     ```

     It runs the same checks as `burn-iso --verify` (readable, right
     volume ID, SHA-256 read back equals the ISO's) and writes
     `<label>_<location>.json` with `verify_only: true`. Copy it to A
     and run `lcsas catalog import-receipts` on it as usual. A failed
     check writes `verify_passed: false` and exits 1: re-burn instead.
     Use the ISO staged on A (or a copy of it): the import rejects a
     receipt whose `iso_sha256` is not the staged ISO's.
  3. If neither the receipt nor the ISO is available, use the manual
     path: `lcsas verify <label> --mark-verified --location
     <location-name> --detail "remote burn, receipt lost"`
     (`cmd_verify`). It works for `STAGING` and `BURNED` volumes. For a
     volume with no disc recorded, `--location` is required: the disc
     is recorded there as ACTIVE, with the staged ISO's hash, the volume
     is closed and set `VERIFIED`, and a `VERIFY_PASS` event is
     written. Nothing reads the disc, so its `last_verified_at` stays
     empty until `lcsas verify <label> --disc` is run on it.

### Duplicate import (same receipt fed twice)

- **Symptom:** The owner imports the same receipt directory twice, or
  ships overlapping batches.
- **Behaviour (#666):** a receipt whose location, burn date and ISO hash
  were already imported for its volume is reported as "already
  imported" and changes nothing: no status change, no event, and the
  disc row's `last_verified_at` and `notes` are left alone. The exit
  code stays `0`. If the disc has since been recorded lost, destroyed
  or deprecated, it stays so and the message says so; any other receipt
  for that location must have a burn date later than that record to put
  a disc back in service.
- **Prevention:** move imported receipts into an `imported/` subfolder
  (step 7 of the remote-burner workflow).
- **Caveat (resolved, #514):** If the second receipt has
  `verify_passed: false` and the volume is already `VERIFIED`, no disc is
  recorded or refreshed for that location; a `VERIFY_FAIL_REBURN` event
  is added instead, as `BurnOrchestrator` does, so the location still
  shows as needing the volume
  (`TestCmdCatalogImport::test_import_failed_reburn_records_event_not_copy`).

### Receipt arrives before the volume is in the catalog

- **Symptom:** The owner races and imports a receipt before A has
  staged the volume (e.g. the staging-side `catalog.db` was rolled
  back, or the receipt is for a volume that never existed).
- **Behaviour:** `get_volume_by_label` returns `None`; the receipt is
  skipped with a warning and the command exits `1` (#669)
  (`ReceiptImport`). No partial update.
- **Fix:** Stage the volume on A (or put back the missing volume
  row), then re-import the receipt.

### Receipt JSON is corrupt or unreadable

- **Symptom:** Truncated file, encoding error (e.g. UTF-16 from a
  PowerShell `>` redirect), permission denied, JSON that is not an
  object, a non-string or blank `volume_label` / `location`, or an
  `iso_size_bytes` that is not a non-negative integer.
- **Behaviour:** each of these is caught per receipt (`ValueError`,
  which includes `JSONDecodeError` and `UnicodeDecodeError`, plus
  `OSError` and the field checks). The file is skipped with a warning
  and writes nothing. The rest of the batch continues, and the command
  exits `1` (`cmd_catalog_import`, #522, #669; pinned by
  `tests/unit/test_cli_catalog.py::TestMalformedReceiptFile`).
- **Fix:** Repair the file, or re-export it on B if the
  filesystem there is intact.

### Standalone `burn-iso` receipts cannot register pack membership

- **Symptom:** Importing a `burn-iso` receipt on host A does not, by
  itself, populate the `volume_packs` rows for the volume. No receipt
  lists packs: `cmd_burn_iso` has no catalog access on the burner host,
  and a receipt of `lcsas burn` only says how many there are
  (`pack_count`). One written by v1.0.0-rc17 or older also lists
  `volume_id` and `pack_ids`, row numbers of the catalog that wrote it.
- **Behaviour on import:** `catalog import-receipts` ignores those two
  keys (#1216) and inserts no `volume_packs` rows — pack membership is
  owned by the session-stage path and by `lcsas scan`.
- **Fix:** Pack membership for portable-burn volumes must already
  be present in the catalog at the time `lcsas stage` ran on A. If you
  imported a `burn-iso` receipt for a volume that was never staged
  through the session pipeline (e.g. an ISO produced out-of-band), stage
  its packs with `lcsas stage` and burn that volume. This is the explicitly deferred half of issue #18 — the
  fix in that issue persists provenance (`iso_sha256`, `session_id`,
  `device`) but does **not** expand `burn-iso` to
  track pack membership, which would require giving the burner host
  catalog access and was judged the higher-risk option.

### Burner host loses power immediately after write

- **Behaviour:** The receipt write uses `flush()` + `fsync()`
  (`cmd_burn_iso`), so a successful return from
  `cmd_burn_iso` implies the receipt is durable on B's filesystem
  (pinned by `tests/unit/test_burn_iso_receipt_io.py::TestReceiptIsFsynced`).
- **Caveat:** If power is lost **before** the write completes, no
  receipt exists; treat as "Missing receipt" above.

---

## Gaps

The following are intentional or accidental gaps in the portable burn
workflow as currently implemented. None of the open ones block the
workflow (the three that could leave the catalog wrong were resolved in
#514):

- **(Resolved, issue #18) Receipt provenance is persisted on import.**
  The importer records `iso_sha256` (and `iso_size_bytes`) on the volume
  when its stage recorded none, and emits a `BURN_RECEIPT_IMPORTED` `volume_events`
  row whose `detail` JSON carries `iso_sha256`, `session_id` and
  `device`. A receipt whose `iso_sha256` differs from a prior
  `BURN_RECEIPT_IMPORTED` event for the same volume is **rejected** with
  a non-zero exit code and no event row (pinned by
  `TestCmdCatalogImport::test_import_persists_receipt_provenance` and
  `::test_import_rejects_hash_mismatch`). A receipt lists no
  packs — see "Standalone `burn-iso` receipts cannot register pack
  membership" under Failure modes for the rationale.
- **No "dry-run" / preview for `import-receipts`.** The owner cannot
  preview which receipts would be skipped, which volumes would
  transition, or which disc rows would be refreshed before committing.
  (`import-receipts` takes only `receipt_files`; no `--dry-run` flag.)
- **(Resolved, #644, #669) Cross-check between the receipt's
  `iso_sha256` and the staging-side ISO hash.** The import compares the
  receipt with `volumes.iso_sha256` and rejects a difference;
  a passing receipt with no hash to compare is refused unless
  `--allow-unhashed`.
- **(Resolved, #514) Failed and unverified receipts.** A receipt with
  `verify_passed: false` no longer records a disc (BURN-05: a failed disc
  is not counted as holding the volume, so the location still needs it); a failed
  re-burn of a `VERIFIED` volume records `VERIFY_FAIL_REBURN`, as
  `BurnOrchestrator` does.  `verify_passed: null` (`--no-verify`) records
  the disc but keeps the volume `BURNED`, not `VERIFIED`.  The
  `BURN_RECEIPT_IMPORTED` detail carries `verify_passed`.
- **(Resolved, #514) The default `--label`** is the ISO's PVD volume ID,
  not the parent directory (which is the session directory for a staged
  ISO).
- **No batching guarantee (intentional: per-receipt commits keep a bad
  receipt from poisoning the rest, and re-running is idempotent).** Each
  receipt is committed individually (`ReceiptImport`), so a
  `KeyboardInterrupt` mid-batch leaves a partial import; this is benign
  because every operation is idempotent on re-run (a receipt imported
  before is reported as "already imported" and changes nothing, #666),
  but worth documenting for the owner.

---

## See also

- [Architecture overview](../architecture.md) — the burn pipeline,
  storage stages, and disc-catalog design that this workflow
  decouples.

---

## Source refs (consolidated)

- CLI: `build_parser()` in `src/lcsas/cli/parser.py` (argparse for
  `burn-iso` and `catalog import-receipts`), `cmd_burn_iso` and
  `cmd_catalog_import` in `src/lcsas/cli/commands/burn.py`, `src/lcsas/cli/commands/catalog.py` and `src/lcsas/cli/parser.py` (handlers + dispatch).
- Burn pipeline: `src/lcsas/burn/orchestrator.py` — `stage`,
  `burn_session`, and the manifest + receipt writers.
- Receipts: `src/lcsas/burn/receipt.py` (`BurnReceipt`, `read_receipt`)
  and `src/lcsas/burn/receipt_import.py` (`ReceiptImport`, the import
  rules).
- ISO tooling: `src/lcsas/iso/xorriso.py` — `burn_iso`, `verify_disc`.
- Catalog: `src/lcsas/db/lifecycle.py` (`VolumeLifecycle`, the status
  graph), `src/lcsas/db/volumes.py` (`mark_closed`), `src/lcsas/db/volume_copies.py` (`add_volume_copy`
  UPSERT), `src/lcsas/db/volume_events.py` (`add_event`,
  `get_events_for_volume`), `src/lcsas/db/locations.py`
  (`resolve_location`).
- Hashing: `src/lcsas/utils/hashing.py` (`sha256_file`).
- Tests: `tests/unit/test_cli_burn.py` (`TestCmdBurnIso`),
  `tests/unit/test_cli_catalog.py` (`TestCmdCatalogImport`), `tests/unit/test_burn_iso_receipt_io.py`
  (receipt parent directories and `fsync`),
  `tests/unit/test_cli_catalog.py` (bad-receipt skipping and
  mixed batches), `tests/unit/test_xorriso.py` (xorriso
  burn/verify), `tests/unit/test_subprocess_timeouts.py` (burn timeout).