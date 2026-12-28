# LCSAS Workflow Matrix

## Intro

These pages are the **maintainer's reference**: one page for each group of
commands, with what each step does in the code, the variants, and which test
covers what. They are not a way to learn LCSAS. For a restore, start with
[RECOVERY_GUIDE.md](RECOVERY_GUIDE.md), which says which page here to read, if
any. An owner follows the guides, which give the commands in order:
[getting-started.md](guides/getting-started.md),
[docker-install.md](guides/docker-install.md) (the Docker image: install,
upgrade, going back), [two-media-routine.md](guides/two-media-routine.md) (two
collections, burned on another computer) and
[occasional-tasks.md](guides/occasional-tasks.md).

The pages follow LCSAS's three storage stages. Workflows on the Rustic
mirror (backup-and-scan) belong to the **mirror**. Workflows that assemble
ISO images in the staging area (stage-and-burn, burn-iso-portable, consolidate)
belong to the **staging area**. Workflows that produce, verify, or restore from
discs (location-management, the five restore variants, meta-disc,
verify-and-audit) belong to the **discs**. Workflows that span stages (init,
multi-repository, recovery-toolchain) are called out as such in their detail files.

## Workflow catalog

| Category | File | One-line description |
|----------|------|----------------------|
| init-and-config | [workflows/init-and-config.md](workflows/init-and-config.md) | `init`, `config check`, and the TOML config. |
| multi-repository | [workflows/repositories.md](workflows/repositories.md) | `repo add/list/retire/activate/remove`, `password split/combine/unsplit/verify/card`, `estate card`, and one password for each repository. |
| backup-and-scan | [workflows/backup-and-scan.md](workflows/backup-and-scan.md) | Rustic backup, `scan` of the mirror, `pack unprune`. |
| stage-and-burn | [workflows/stage-and-burn.md](workflows/stage-and-burn.md) | `stage`, `burn`, `staging clean`: burn sessions, for every media type. |
| burn-iso-portable | [workflows/burn-iso-portable.md](workflows/burn-iso-portable.md) | `burn-iso`, a remote burner, `catalog import-receipts`. |
| location-management | [workflows/location-management.md](workflows/location-management.md) | `location add/list/status/discs/copies/move/merge/rename/remove`, `disc deprecate/destroy/reinstate`, and a second set of discs. |
| restore-host-linux | [workflows/restore-host-linux.md](workflows/restore-host-linux.md) | Restore from a running Linux host with `restore plan` and `restore exec`. |
| restore-host-macos | [workflows/restore-host-macos.md](workflows/restore-host-macos.md) | Restore from a running macOS host (Apple Silicon or Intel). |
| restore-live-usb | [workflows/restore-live-usb.md](workflows/restore-live-usb.md) | Restore with no OS: boot a live-Linux USB (discs are not bootable), then restore. |
| restore-windows | [workflows/restore-windows.md](workflows/restore-windows.md) | `restore.bat` end-to-end from a Windows host. |
| restore-disc-only | [workflows/restore-disc-only.md](workflows/restore-disc-only.md) | Restore from discs alone with the Python reader (tier 3), `restore from-disc`. |
| recovery-toolchain | [workflows/recovery-toolchain.md](workflows/recovery-toolchain.md) | `recovery build/test/manifest/verify`, and how the shipped binaries are built. |
| meta-disc | [workflows/meta-disc.md](workflows/meta-disc.md) | The META disc (not bootable): `meta build/verify/record`, the bundled binaries and source. |
| consolidate-and-catalog-ops | [workflows/consolidate-and-catalog-ops.md](workflows/consolidate-and-catalog-ops.md) | `consolidate`, `volume impact`, `catalog backup/validate/rebuild/reconcile`. |
| verify-and-audit | [workflows/verify-and-audit.md](workflows/verify-and-audit.md) | `verify`, `status`, `session list/abort`, `volume show`, the long-term schedule. |
| collections | [workflows/collections.md](workflows/collections.md) | `[collections.<name>]` in lcsas.toml: `stage --collection`, `--min-fill`/`--partial`, `status --json` for scripts. |

## Variant axis registry

Detail files cite these axes by name (e.g. "Media type (see registry)") rather
than redefining them. An axis applies to a workflow when changing it changes
the code path or required setup.

The matrix assumes a **single optical drive** as the canonical case. Multi-drive
setups are supported, but the only workflows whose behavior materially changes
between single-drive and multi-drive is the Windows restore path (it documents
a RAM-relocation pattern for the single-drive case). Its detail file,
`workflows/restore-windows.md`, still calls out drive count in its own
"Variant axes that apply" section. Treat drive count as a per-workflow concern
rather than a top-level axis.

- **Media type** — one of `CD700`, `BD25`, `BD50`, `BDXL100`, `MDISC25`,
  `MDISC50`, `MDISC100`, `TEST_TINY`, `TEST_SMALL` (defined in
  `src/lcsas/config/media.py`). On the seven production types 15% of the
  capacity is kept free for ECC; on the test-only `TEST_TINY` and
  `TEST_SMALL`, 0% (see the ECC axis below). A collection may list several
  (`media_types`): the last volume of a stage then goes on the smallest listed
  type that holds it ([workflows/collections.md](workflows/collections.md)).
  `CD700` suits bounded collections and realistic-size testing, not
  decades-scale archival — see the sizing and durability notes in `media.py`.
- **Multi-repository** — single registered repository vs. several repositories
  sharing the same discs, each with its own password.
- **OS** — Linux host, Linux live USB, Windows, macOS. Determines
  which entry point (`lcsas`, `restore.sh`, `restore.bat`) is exercised.
- **Storage stage** — the mirror (Rustic mirror on NAS/local disk), the
  staging area (assembled ISO image on SSD/HDD), the discs (burned discs).
- **Multi-copy** — exactly 1 location vs. N locations holding discs of the
  same volume; exercises `volume_copies` rows and `location move`.
- **ECC** — Always enabled for production media types (BD-R, M-Disc, BDXL):
  stage keeps 15% of the capacity free for the RS03 data. The test-only
  `TEST_TINY` media type is implicitly skipped
  (`MediaType.ecc_overhead_pct == 0`). There is no owner-facing toggle.
- **Live distro** — yes (restore run from a live system booted from USB) vs. no
  (workflow runs under the host OS).
- **Recovery tier** — `1` prebuilt static `lcsas-restore`, `2` pinned
  upstream `rustic-static`, `3` the Python reader (`python_reader.py`).
  Full definitions in `recovery/docs/TIERS.txt`; tiers 1–2 are the
  bare-minimum path and must remain Python-free.

## Conventions

Every step in every detail file carries a source reference pointing at the
code that implements it — by symbol name, e.g. `` `cmd_restore_plan()` in
`src/lcsas/cli/commands/restore.py` `` (symbol names survive the refactors that rot line
numbers; a few older detail files still carry legacy `file.py:LINE` refs
pending migration). Paths are repo-relative (rooted at the LCSAS checkout)
so they remain stable across worktrees and forks.
