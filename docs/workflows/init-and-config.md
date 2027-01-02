# Workflows: Init & Config

First-time setup and ongoing config management: create the SQLite catalog and validate a TOML config. These run before any scan/stage/burn cycle.

The schema version is `CURRENT_SCHEMA_VERSION` in `src/lcsas/db/schema.py`; the TOML loader resolves relative paths against the config file's parent dir (`src/lcsas/config/settings.py`).

**Where the config and the catalog come from (#964).** Every command finds its config the same way, before it runs (`_look_up_config` in `src/lcsas/cli/common.py`, called once by `main`):

1. `--config PATH`;
2. else the environment variable `LCSAS_CONFIG` (a path that is not there is an error naming the variable, not a fallback);
3. else `$XDG_CONFIG_HOME/lcsas/lcsas.toml`, which is `~/.config/lcsas/lcsas.toml` when `XDG_CONFIG_HOME` is not set, if that file is there.

So on a configured machine `lcsas status` needs no flags. `--verbose` says which config a lookup found. The catalog is `--catalog PATH`, else the config's `[paths] catalog`; with neither there is no catalog, and the command refuses with `No config found, so no catalog is named.` and a hint naming the three places above and `--catalog`. There is no current-folder `catalog.db` any more. A command that needs the config itself (`scan`, `stage`, `burn`, ...) says `A config is required for <command>, and none was found.` with the same hint.

**Only `lcsas init` creates a catalog (#941, #964).** Every other command opens an existing one: a missing or mistyped path is `No catalog at X.` with a hint, and no file is made (`_open_catalog`'s `create` mode is `init`'s alone). `catalog rebuild --output` still writes the catalog it rebuilds.

**A lost master catalog is rebuilt, not initialised (#1004).** The hint gives both ways out (`_no_catalog_hint` in `src/lcsas/cli/common.py`):

```
No catalog at X.
Hint: for a NEW archive, run `lcsas init`.
If this archive already has burned discs, do NOT run init: rebuild the catalog
from the discs with `lcsas catalog rebuild <disc folder>... --output X`.
```

An empty catalog gives every repository a new id on `repo add`, and `scan` then reports every pack as unarchived, so the next `stage` would burn everything again beside the discs that carry the old ids. `lcsas init` therefore says, before it creates a catalog that is not there: ``This creates an EMPTY catalog. If this archive already has burned discs, stop and run `lcsas catalog rebuild` instead.`` It asks nothing (`init` stays non-interactive), and says nothing when the catalog already exists. See [`lcsas catalog rebuild`](consolidate-and-catalog-ops.md#lcsas-catalog-rebuild).

## Table of contents

- [`lcsas init`](#lcsas-init) — initialize the SQLite catalog
- [`lcsas config check`](#lcsas-config-check) — validate the TOML config
- [Notes & gaps](#notes--gaps) — observations from reading the source

---

## `lcsas init`

**Purpose:** Create an empty SQLite catalog and stamp it with the current schema version.

**Prerequisites:**
- A writable parent directory for the chosen catalog path; missing intermediate dirs are fine — the handler calls `mkdir(parents=True, exist_ok=True)`.
- A TOML config (found as above), whose `paths.catalog` is the catalog path; or `--catalog`, which needs no config.

**Steps:**
1. `lcsas [--config FILE] init [--catalog PATH]` — create the SQLite file and run `ensure_schema()` (which calls `create_all()` on a fresh catalog). (`cmd_init`, `src/lcsas/cli/commands/init.py`)
   - Parser: `init` subparser in `build_parser()` (`src/lcsas/cli/parser.py`).
   - Catalog path resolution order: `--catalog` (after `init`, or before it as the global flag) > the config's `paths.catalog`. With none of them `init` refuses (#964); it never creates `catalog.db` in the current folder.
   - `init` is the only command that creates a catalog.
2. `create_all()` issues `CREATE TABLE IF NOT EXISTS` for every table and inserts a row into `schema_version` if empty. (`src/lcsas/db/schema.py`)
3. With a config, its `[defaults] location` (`Home_Shelf` when the config sets none) is registered as `lcsas location add` would, so plain `stage`, `burn` and `stage --collection` agree on it (#968). Re-running `init` registers a default the config has changed to; the old one stays registered.

**Expected outcome:**
- A valid SQLite file exists at `--catalog` with every table that `create_all()` in `src/lcsas/db/schema.py` makes.
- `SELECT MAX(version) FROM schema_version` returns `CURRENT_SCHEMA_VERSION`.
- Idempotent — re-running against an existing catalog is a no-op and returns 0.

**Variant axes that apply:**
- Media type: N/A.
- Multi-repository: N/A — repositories are registered later via `lcsas repo add`.
- OS: Linux/macOS expected to behave identically; untested on Windows (XDG paths in defaults — `_xdg_db_path` in `src/lcsas/config/settings.py`).
- Multi-copy: N/A.
- ECC: N/A.
- Storage stage: none (master catalog only).

**Test coverage:**
- Existing:
  - `tests/unit/test_cli_init.py::TestCLIInit::test_init_creates_db` — catalog file created.
  - `tests/unit/test_config_lookup.py` — the config lookup order, the refusals with no config, and two walks over every command the parser has: with no config nothing is written anywhere, and with a mistyped `[paths] catalog` every command that opens the catalog says `No catalog at X` and none creates X (#964). `tests/integration/test_default_config_real.py` runs `init`, `repo add`, `scan` and `stage` on real rustic with the config at `~/.config/lcsas/lcsas.toml` and no `--config`.
  - `tests/unit/test_lost_catalog_hint.py` — the missing-catalog hint names `lcsas catalog rebuild` with the missing path as `--output`; `init` prints the empty-catalog line only when it creates a catalog (#1004). `tests/integration/test_lost_catalog_hint.py` deletes a real install's master catalog and follows the hint: the rebuilt catalog has the same repository ids and volumes.
  - `tests/unit/test_cli_init.py::TestCLIInit::test_init_honors_config_flag` — `--config` is honored (regression test for issue #17).
  - `tests/unit/test_cli.py::TestCLIParsing::test_init_command` — argparse wiring.
  - `tests/unit/test_cli_init.py::TestCmdInit::test_reinit_on_existing_db` — idempotent re-init.
  - `tests/unit/test_cli_init.py::TestCmdInit::test_init_creates_nested_parent_dirs` — the `mkdir(parents=True)` branch (`--catalog` under several missing directories, issue #40).
  - `tests/unit/test_db_schema.py::TestSchema::test_schema_version_recorded` — `create_all()` stamps `CURRENT_SCHEMA_VERSION`; `TestNextVersion` covers `ensure_schema()` migrating an older catalog, with a made-up next version, and `TestTooOld` the refusal of one older than v1.0.0-rc18.
- Gaps:
  - No CLI-level assertion that `init` itself leaves `schema_version == CURRENT_SCHEMA_VERSION` (intentional: `cmd_init` is a thin wrapper over `ensure_schema()`, and the stamp and migration are pinned one layer down by the tests above).

**Source refs:**
- Parser: `init` subparser in `build_parser()` (`src/lcsas/cli/parser.py`)
- Handler: `cmd_init` (`src/lcsas/cli/commands/init.py`)
- Schema DDL + `create_all` / `ensure_schema`: `src/lcsas/db/schema.py`
- Schema version constant: `CURRENT_SCHEMA_VERSION` (`src/lcsas/db/schema.py`)
- Catalog overview: `docs/architecture.md`

---

## `lcsas config check`

**Purpose:** Load a TOML config and report every validation error in a single pass.

**Prerequisites:**
- A TOML file: the global `--config` flag (on the top-level parser, not the `config check` subparser — `--config` in `build_parser()`, `src/lcsas/cli/parser.py`), else `LCSAS_CONFIG`, else `~/.config/lcsas/lcsas.toml` (see the top of this page).
- Paths referenced in the TOML must exist and be the correct type for a clean run.

**Steps:**
1. `lcsas [--config PATH] config check` — load and validate. (`cmd_config_check`, `src/lcsas/cli/commands/config.py`)
   - Parser: `config` subparser in `build_parser()` (`src/lcsas/cli/parser.py`).
   - With no config found it logs `A config is required for config check, and none was found.` and the hint naming the three places, and returns 1.
2. `load_config()` parses via `tomllib`, warns on unknown sections/keys, resolves relative paths, and builds a frozen `LCSASConfig`. (`src/lcsas/config/settings.py`) It stops with an error naming the key, for every command, when (#682):
   - a known key has the wrong TOML type: strings must be quoted, numbers and `true`/`false` must not be (`split = "false"`, `split_threshold = "3"`, `metadata_reserve_mb = "100"`, `media_type = 25`, `label_prefix = 7` are all errors);
   - `split_threshold`/`split_shares` (in `[defaults]`, or the pair a `[repos.<name>]` table makes by overriding either) is not `2 <= K <= N <= 16`, or `K = N = 1` for no split;
   - two `[repos.<name>]` tables have the same `mirror_path`;
   - a `[repos.<name>]` or `[collections.<name>]` table has an empty or blank name (#1221);
   - a `[repos.<name>]` `sources` is not a list of strings, or a `[collections.<name>]` table has no `location`, an empty or missing `repos`, a repository with no `[repos.<name>]` table, an unknown `media_type`, both `media_type` and `media_types`, a `media_types` list that is empty, names an unknown type, names one twice or names a test type beside real ones (#1312), a `min_fill_pct` outside 0-100, a `max_volumes` below 1, or a `verify_days` outside 1-36500 (#1302) (`fill_last_volume`, there or in `[defaults]`, must be `true` or `false`, #1322) (#701, #965, [collections.md](collections.md)).
3. `validate_config()` checks (`src/lcsas/config/settings.py`):
   - `[paths] mirror_base` exists and is a directory, but only when the config has no `[repos.<name>]` table: with one, nothing reads the key, and it may be left out (#1222).
   - `staging_path` exists, is a directory, and is writable.
   - `db_path` parent exists and is writable.
   - `metadata_reserve_bytes` non-negative and `< default_media_type.usable_bytes`.
   - `label_prefix` non-empty, matches `[A-Z0-9_]+`, short enough for a 32-char ISO 9660 label with the configured `media_type`'s token (CD700, BDXL100 and MDISC100 allow one character less than BD25); a prefix that fits the configured media type but not another production media type logs a WARNING, since `stage --media-type` can pick it.
   - Per-repository `mirror_path` exists and is a directory; `password_file` exists if set.  A `password_file` of more than one line logs a WARNING (#641), and so does each thing in its first line that a person cannot type back from a card: a byte-order mark, a space at either end, a tab, a letter outside ASCII, or no password at all (`password_typing_warnings`, #968).
   - `staging_path` does not overlap a repository mirror (cleanup would destroy it): it is not identical to, inside, or a parent of any repository's `mirror_path`.  A staging area beside the mirrors (`<base>/<repo>` and `<base>/staging`) is allowed, which keeps it on the mirrors' filesystem so packs are hardlinked (#645).  With no `[repos.<name>]` table, `[paths] mirror_base` is itself the fallback mirror and is checked in the same way.
4. When the catalog exists, a `[defaults] location` that is not registered is an error (after `lcsas location rename`, plain `stage` would still stage for the old name and `burn` would refuse it, #968); a default the config does not set is only a warning. Without a catalog this is not checked, and none is created.
5. With `[collections.<name>]` tables, `config check` also checks each collection (`_config_check_collections`, `src/lcsas/cli/commands/config.py`): every repository in it has a readable `password_file`, and, when the catalog exists, its location is registered (`lcsas location add`) and every repository is registered and active (`lcsas repo add`). Without a catalog it says these were not checked and does not create one.
   When the catalog exists, an active catalog repository with no `[repos.X]` table, or with no `password_file` in it, is an error (`_config_check_repo_tables`, #1009): `lcsas stage` and `lcsas consolidate --execute` refuse it unless that one run is given `--allow-unverified-repo-format` (#1302; not a config key).
   When the catalog exists, a `[repos.X]` table that no catalog repository is joined to (it was never registered with `lcsas repo add`) is an error naming `lcsas repo add X <its mirror_path>`, with `lcsas scan` first while a catalog repository that no table is joined to records a key file (#1184): `scan` skips it, so no disc holds it, and the discs and the estate card do not list it (they list the backup sets of the config join, `TableJoin.backup_sets`, and beside them each active catalog repository with no table, by its catalog name, as its backup set marker names it: #1261). So is a table joined to a repository by its mirror path whose name is the catalog name of another repository that is retired or has no table of its own (#1186): the discs and the estate card would name two backup sets alike; `lcsas stage`, `lcsas consolidate --execute` and `lcsas meta build` refuse it too, before they write anything (#1287).
   When the catalog exists, a `[repos.X]` table whose mirror the catalog registered under another name logs a WARNING (`_warn_repo_names`, #968; not an error, since a key that differs from the catalog name is resolved by its mirror path on purpose, #687): a table renamed in the config only would make new discs name the backup set `X` while the catalog and the discs already burned keep the old name.
6. The password hint (#960; the owner text module, `src/lcsas/config/owner_text.py`, decides it for every page that prints it, and `config check` reports every problem any of those pages refuses): `[survivability] password_hints` missing, empty, only blanks, or a placeholder (it contains `EDIT ME`, any case, or is the example text of `load_config`'s docstring) is an error. The hint is printed on every disc and on the estate card, and it is how the heir finds the password; `lcsas stage`, `lcsas consolidate --execute` and `lcsas estate card` refuse without one unless `--allow-no-password-hint` (then each staged volume records a NOTE event and the disc says no hint was given). `lcsas password card` and `lcsas meta build` refuse a placeholder hint with no override flag (#1144, #1154); with a missing, empty or blank hint the password card prints a blank to fill in by hand, and the META disc says nothing of where the password is. `archive_owner` and `technical_contact` missing are warnings only.
7. A placeholder elsewhere in `[survivability]` (#1009, the same module; checked before the hint): `archive_owner`, `archive_description` or `technical_contact` holding `EDIT ME` (any case) is an error, and `lcsas stage`, `lcsas consolidate --execute`, `lcsas estate card` and `lcsas meta build` refuse with no override flag: replace the text, or remove the key to leave it off the discs.

**Expected outcome:**
- Valid: one `Configuration is valid.` log line, exit 0.
- Invalid: one log line per error, exit 1. All errors reported in one pass. A value the loader rejects (step 2) is reported as one `Invalid value in <file>: ...` line, with every wrong-type key in it, and no traceback.

**Variant axes that apply:**
- Media type: `defaults.media_type` gates `metadata_reserve_bytes` against `usable_bytes`; the test media type (`TEST_TINY`) is accepted (`MediaType` in `src/lcsas/config/media.py`).
- Multi-repository: each `[repos.<name>]` block validated independently; one error per failing repository.
- OS: filesystem semantics of `Path.resolve()` and `os.access(..., W_OK)` matter; read-only mounts trip `[paths] staging is not writable`.
- Multi-copy: N/A.
- ECC: `[defaults] ecc_redundancy_pct` is ignored (BURN-07). It has no
  effect on RS03 augmented images (dvdisaster pads to the smallest
  fitting medium). Old configs still load, but any config that sets the
  key logs a WARNING that says it is ignored. Its value is not checked
  (#1228).
- Storage stage: none (config only).

**Test coverage:**
- Existing:
  - `tests/unit/test_cli_config.py::TestCmdConfigCheck::test_valid_config` — happy path.
  - `tests/unit/test_cli_config.py::TestCmdConfigCheck::test_missing_paths_errors` — missing dirs reported.
  - `tests/unit/test_cli_config.py::TestCmdConfigCheck::test_config_required` — `--config` omitted returns 1.
  - `tests/unit/test_cli_config.py::TestCmdConfigCheck::test_ignored_ecc_redundancy_stops_nothing` — any value of the ignored ECC key is accepted.
  - `tests/unit/test_config_validation.py::*` — mirror/staging missing/file, catalog parent dir missing, the ignored ECC key, negative metadata reserve, per-repository paths, password file.
  - `tests/unit/test_config.py::TestTomlKeyValidation` — the loader's unknown-section and unknown-`[defaults]`-key warnings.
  - `tests/unit/test_config_validation.py::TestStagingMirrorOverlap` — `staging_path` identical to `mirror_base_path`, nested inside it or containing it, or a symlinked alias of it, is rejected; a sibling that merely shares a name prefix (`mirror` vs `mirror2`) is accepted. `::TestStagingRepoOverlap` — with repositories configured, a staging area beside them inside `mirror_base_path` is accepted, while one inside, containing, or identical to a repository's `mirror_path` is rejected (#645), and `mirror_base` itself is not checked (#1222).
  - `tests/unit/test_config_validation.py::TestLabelPrefix` — empty prefix and non-`[A-Z0-9_]` characters rejected; for BD25 a 17-character prefix is accepted (and yields a 32-character label from `generate_volume_label`) and an 18-character one is reported as too long; a bad-charset prefix reports only the charset error; the ceiling follows the configured media type (`::test_17_char_prefix_rejected_for_five_char_media_token`, and `::test_any_accepted_prefix_yields_legal_labels_for_configured_media` over every production media type), and a prefix too long only for another media type warns instead of failing (`::test_prefix_too_long_only_for_other_media_warns_not_errors`) (#523).
  - `tests/unit/test_config_validation.py::TestMetadataReserveVsUsable` — `metadata_reserve_bytes` equal to or above the configured media type's `usable_bytes` rejected (message names the media type), one byte below accepted, the limit follows `default_media_type` (BD25 vs CD700), and a negative value takes the "must not be negative" branch instead.
  - `tests/unit/test_config_validation.py::TestUnknownKeyWarnings` — the loader warns (and still loads) for unknown `[paths]`, `[survivability]` and `[repos.<name>]` keys: each warning names the table and every unknown key, repositories are checked independently, known keys never warn, a typo'd key's value is silently dropped, and the warnings do not make `validate_config()` fail.
  - `tests/unit/test_cli_config.py::TestCmdConfigCheck::test_section_typo_fails_the_check` and `::test_repo_key_typo_fails_the_check` — `config check` itself exits 1 on an unknown section and on an unknown `[repos.<name>]` key (#515).
- Gaps:
  - No `config check`-level test for an unknown `[paths]`, `[defaults]` or `[survivability]` key (only the loader-level warnings above, and the section-typo and `[repos.<name>]`-key CLI tests, exist).
  - `optical_device` is not validated (intentional: `config check` runs on hosts that need not have the burner attached, and `load_config()` deliberately does no I/O (#427); the device is checked at burn time by `cmd_burn_session`, which refuses a missing node, and `BurnOrchestrator._assert_blank_media`).

**Source refs:**
- Parser / dispatch / handler: `config` subparser + `cmd_config_check` (`src/lcsas/cli/commands/config.py` and `src/lcsas/cli/parser.py`).
- Loader / validator / default-config factory: `load_config` / `validate_config` (`src/lcsas/config/settings.py`).
- Unknown-key warning whitelist: `_validate_toml_keys` in `src/lcsas/config/settings.py`.

---

## Notes & gaps

Observations from reading the source; **not** fixes.

- **Every disc carries a disc catalog.** The complete SQLite catalog is copied onto every burned disc by `staging/metadata.py::HolographicInjector`, so any single disc is self-describing. There is no separate JSON-export step. (intentional: design note, not a defect.)
- **Back up the master catalog with `lcsas catalog backup <file>`** (#1097). The catalog runs in WAL mode (`get_connection` in `src/lcsas/db/connection.py`), so a plain copy of the file taken while a command writes can miss the `-wal` sidecar. `catalog backup` holds the catalog lock shared, so a cron `scan` or `stage` cannot write meanwhile (the backup waits for one already running, or gives up after `--lock-timeout`), and copies with SQLite's online backup API into one self-contained file (journal mode DELETE, 0600), written to a temporary file in the destination's folder, checked and renamed into place. It never migrates the catalog, and replaces an existing file only with `--overwrite` (never the catalog or its `-wal`, `-shm` or `.lock` files). Code: `src/lcsas/db/backup.py`; tests: `tests/unit/test_catalog_backup.py`. A backup can replace the catalog if no volume was staged after it (otherwise rebuild from the newest disc: its disc catalog is newer than the backup). To use one, while no `lcsas` command runs, move the catalog and its `-wal` and `-shm` files (only those: `catalog.db.estate-card` and other files beside it stay) into another folder, copy the backup in its place, then record the discs burned since the backup with `lcsas catalog import-receipts <catalog folder>/receipts/*.json` (a receipt already recorded is skipped), and record again what else happened after it (owner steps: `docs/guides/occasional-tasks.md`, "The master catalog is lost"). A `-wal` left beside the catalog is applied to the backup on the next open (#1205): SQLite checks a WAL frame only against the salts in the WAL's own header, which an older copy of the same catalog still accepts. A backup older than a burned disc is refused at the next stage, and at `consolidate --execute` before its prompt (#1180): `stage` reads the burn receipts in `<catalog folder>/receipts` (the folder of the catalog file it has open, where `burn` writes them and `import-receipts` keeps its copies) and refuses while one names a label numbered above every label the catalog knows (the backup is older than that volume's stage: new volumes would get numbers already burned), or a disc read back good whose volume the catalog still has `STAGING` or `BURNING` with no disc recorded (the backup was taken between the stage and the burn: `import-receipts` records it). A receipt carries no mark of its archive, so the refusal also says to move the receipts out only when they are another archive's. It cannot see a volume staged after the backup and not burned yet. `refuse_catalog_behind_receipts` in `src/lcsas/db/label_mark.py`; tests: `tests/unit/test_catalog_restore_safety.py`. The disc catalog on every disc stays the designed backup; there is no `db import` or `db export` command.
- **An upgrade saves the catalog first** (#1203). When a writing command opens a catalog older than this build's schema, `ensure_schema` (`src/lcsas/db/schema.py`), under the catalog lock the command holds, first copies it with the same online backup API to `<catalog>.v<old>-before-upgrade` beside it (0600; `.2`, `.3`, ... when an earlier attempt left one, which is never replaced; when the newest of them holds the same bytes, as after a migration that failed with nothing changed since, no new copy is kept and that one is named), logs the copy's name, and only then migrates. When the copy fails, the catalog is not migrated (`CatalogBackupError`). Read-only commands never migrate (`volume impact` reads since #1214, without the lock). Tests: `tests/unit/test_catalog_restore_safety.py`.
- **`init` honors `--config`.** `lcsas --config foo.toml init` writes to the TOML's `paths.catalog` (resolution order: `--catalog` > the config's `paths.catalog`; no `./catalog.db` fallback since #964) — fixed in issue #17 and pinned by `tests/unit/test_cli_init.py::TestCLIInit::test_init_honors_config_flag` (`cmd_init`, `src/lcsas/cli/commands/init.py`). Resolved; kept as a behaviour note.
- **`init` migrates if needed.** On an existing catalog `ensure_schema()` calls `migrate()` to bring an older catalog up to `CURRENT_SCHEMA_VERSION`; on a fresh catalog `create_all()` stamps the current version directly (`src/lcsas/db/schema.py`). No step exists today: the oldest schema LCSAS opens is the current one, v13 (v1.0.0-rc18), and the next step goes into `MIGRATION_STEPS` there. An older catalog is refused with what to do, and nothing is changed (#1356). Pinned by `tests/unit/test_db_schema.py` (`TestSchema`, `TestNextVersion`). Resolved; kept as a behaviour note.
- **`config check` does not validate `optical_device`** — typos surface only at burn time. (intentional: see the Gaps bullet under `lcsas config check`.)
- **`--config` is a top-level flag.** `lcsas config check --config foo.toml` fails argparse (`lcsas: error: unrecognized arguments: --config foo.toml`); correct form is `lcsas --config foo.toml config check`. The error now adds `--config: top-level option(s); put them before the subcommand, ...` (the same for `--catalog`, `--lock-timeout` and `--verbose`); the exit is still argparse's status 2 with nothing run (`_LcsasArgumentParser` in `src/lcsas/cli/parser.py`; `tests/unit/test_cli_config_placement.py`, #517).
- **Unknown TOML keys are warnings everywhere except `config check`.** (Resolved for `config check` by #515.) `unknown_toml_keys` (`src/lcsas/config/settings.py`) lists unknown sections and keys; `load_config()` only logs each as `Unknown ... (typo?)`, so no command is blocked by a typo, but `config check` now adds an error and exits 1 instead of printing `Configuration is valid.` (`tests/unit/test_cli_config.py::TestCmdConfigCheck::test_section_typo_fails_the_check` and `::test_repo_key_typo_fails_the_check`). A `[repos.<name>]` block without `mirror_path` is now reported by name (`::test_missing_mirror_path_is_named`) instead of a bare `Unexpected error: 'mirror_path'`. Other commands such as `scan` still only warn, so a typo'd `passwrd_file` is still dropped silently there (the repository is scanned with no password file, so snapshot listing is skipped).
