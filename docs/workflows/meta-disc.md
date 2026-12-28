# Workflows: Meta Disc (Self-Contained Recovery Tools)

The **META disc** is the *entry point* for a worst-case LCSAS restore: the
machine that owned the archive is gone, the operating system is gone, the
LCSAS source tree is gone, and the only artifacts left in the world are:

1. One or more **data discs** (BD25 / MDISC100 / BDXL100 — each with its
   own disc catalog).
2. The **META disc** described in this document.
3. The owner's **password** (deliberately *not* on any disc).

A META disc is a single optical disc (typically BD25 or MDISC100 — the
smaller media types, because the recovery tools are small) that carries
*everything else needed to drive a restore*: per-target static binaries (our
own tier-1 programs, `rustic`, `restic` and a Python), the LCSAS Python source tree, the Python reader
`python_reader.py` (tier 3), the SLIP-0039 `combine_shares.py`,
and the orchestrating scripts: `restore.sh` (the one restore driver),
`restore.bat` (Windows) and `recovery/scripts/restore_auto.sh`
(automation).

**LCSAS discs are NOT bootable.** The Alpine live-boot stack was removed
(BOOT-07); there is no kernel, no initramfs, no GRUB/isolinux, and no boot
wizard. The META disc is an ordinary *non-bootable* disc that the heir
mounts on an existing OS. If the target machine has no OS at all, the heir
uses any other computer — a friend's, a library's, a second-hand laptop —
or makes a live Linux USB and runs `restore.sh` from there (see
`recovery/docs/BOOT.txt`).

The META disc *deliberately omits* `catalog.db`; see
[Catalog Policy](#catalog-policy-why-no-catalogdb-on-the-meta-disc) below.

Sibling docs: [`docs/workflows/recovery-toolchain.md`](recovery-toolchain.md)
(how the tier-1 binaries are built),
[`docs/workflows/restore-live-usb.md`](restore-live-usb.md),
[`docs/workflows/verify-and-audit.md`](verify-and-audit.md), and
[`docs/architecture.md`](../architecture.md).

## Table of Contents

- [The owner's META disc](#the-owners-meta-disc)
- [Workflow: `lcsas meta build` — produce the META disc tree](#workflow-lcsas-meta-build--produce-the-meta-disc-tree)
- [Cross-platform recovery tools (the six APPROVED_TARGETS)](#cross-platform-recovery-tools-the-six-approved_targets)
- [Inventory: what lives on a META disc](#inventory-what-lives-on-a-meta-disc)
- [Workflow: `lcsas meta verify` — audit a built META disc](#workflow-lcsas-meta-verify--audit-a-built-meta-disc)
- [Workflow: Single-drive bootstrap (META disc occupies the only drive)](#workflow-single-drive-bootstrap-meta-disc-occupies-the-only-drive)
- [Catalog policy: why no `catalog.db` on the META disc](#catalog-policy-why-no-catalogdb-on-the-meta-disc)
- [Workflow: Refresh the META disc when LCSAS source changes](#workflow-refresh-the-meta-disc-when-lcsas-source-changes)
- [Variant axes summary](#variant-axes-summary)
- [Test coverage summary](#test-coverage-summary)

---

## The owner's META disc

The META disc an owner keeps is the **generic** one of the release: built
from a clean checkout of the release tag, with no config and no catalog. It
names no backup set, no owner and no location, so one build serves every
archive and both locations, and it does not go out of date when a repository
is added or a password changes. Everything about one archive (the backup
sets, their locked key files, the catalog, the password hint) is on its data
discs, and the restore asks for the newest of them.

**Build it** (once per release, by whoever makes the release), in the source
folder LCSAS is installed from. It needs about 600 MB of pinned downloads,
once:

```bash
cd ~/lcsas-src
git checkout v1.0.0
git status --short
make fetch-recovery
env -u LCSAS_CONFIG XDG_CONFIG_HOME=/nonexistent lcsas meta build --output ~/lcsas-meta --iso ~/LCSAS_META.iso
```

`git status --short` must print nothing: local edits would go on the disc.
The `env` part keeps the build from picking up your config, and with it your
catalog: `meta build` must not print `Repository metadata bundled`.
It must say `Meta disc verify PASSED`, and it ends with the SHA-256 of the
ISO image, which is about 4.7 GB: RS03 error correction fills it up to the
size of a DVD. Keep the image and its hash with the release's Docker image.

**Burn it**, one disc for each location, on the computer with the writer:

```bash
lcsas burn-iso ~/LCSAS_META.iso
lcsas meta verify /media/$USER/LCSAS_META
```

`burn-iso` says `Verify: PASS`, and ends with what to write on the disc and
the command that records it. Write `LCSAS_META`, the release and the
date on the disc.

**Record it**, once for each disc, on the computer that holds the catalog,
after that computer runs the same release (the record keeps the version of
the LCSAS that makes it):

```bash
lcsas meta record --location home-shelf --burn-date 2027-01-15
lcsas meta record --location offsite --burn-date 2027-01-15
```

`lcsas status` then shows both on its `META discs:` line. Keep the older META
discs with the others: an heir uses the newest, and an older one if its tools
will not run.

`lcsas status` also prints a `WARNING` for a location that keeps data discs
in service and has no META disc in service recorded, and for a location
whose newest META disc in service was recorded with another release than
the one in use (#1318, `meta_disc_warnings` in `src/lcsas/db/meta_discs.py`).
The catalog cannot read a META disc: the release it records is the one that
ran `lcsas meta record`, taken to be the one that made the disc. So record
a META disc with the release that made it. When a disc of the release in
use was recorded while an older release ran, the warning says how to end
it: record the disc again (`--burn-date` with its date) and take the old
record out of service with `lcsas disc deprecate LCSAS_META LOCATION
--disc-number N`.

An owner may instead build a META disc with the config and catalog, as
[getting-started.md](../guides/getting-started.md), step 12, does. It also
carries the locked key files of each repository, as one more copy. It needs
the mirrors at hand (see the
[key gate](#key-gate-when-a-missing-repo-key-fails-the-build)), and a new one
after each added repository and password change. The Docker image
cannot build either kind.

---

## Workflow: `lcsas meta build` — produce the META disc tree

**Purpose:** Assemble the self-contained META disc — LCSAS source, documentation, restore scripts, the recovery toolchain
artifacts (per-target tier-1/2/3 binaries), optional repository
metadata, and the survivability docs — into an output directory ready
for mastering into an ISO image.

**Synopsis:**

```bash
lcsas [--config lcsas.toml] [--catalog catalog.db] meta build --output DIR \
      [--iso FILE] [--project-root DIR] [--allow-no-dvdisaster-source] \
      [--allow-incomplete]
```

`--config` / `--catalog` are **global** flags and must come *before* the
subcommand. `--output` / `-o` is required. It must be a new or empty
folder, or one an earlier `meta build` made: a rebuild first removes
everything a META build writes there, so the folder ends up as a build
into an empty one would leave it (#1113). A folder holding anything
else is refused, and nothing in it is removed: the root
`MANIFEST.sha256` would list that file as part of the disc.

**Prerequisites:**
- `python3`, and `git` for a build from a checkout. No program installed on
  the building computer goes on the disc: until rc18 the build copied its
  `rustic`, `xorriso`, Python and `zstandard` into `tools/`, and no restore
  path read them (#1224).
- Optional `--project-root DIR`, the source checkout to build from. It
  must be the checkout the running `lcsas` comes from (the tier-3 reader,
  the share combiner and the build SHA come from that code), or the build
  stops (#1095): run `PYTHONPATH=DIR/src python3 -m lcsas … meta build
  --project-root DIR`. Without it, the running `lcsas`'s own checkout is
  used.
- Optional `--config TOML` so survivability fields populate
  `START_HERE.txt`, `PASSWORD_INFO.txt`, and `CONFIG_SUMMARY.txt`. A
  config that is named, or found, and does not load stops the build.
- Optional `--catalog` (or the config's `[paths] catalog`) to seed the
  repository metadata. When either names a catalog that is not there, the
  build stops and writes nothing (#1221); with no config and no `--catalog`
  it makes the generic disc.
- The committed recovery binaries under `recovery/bin/<arch>/` (part of
  the checkout; the build refuses one that differs from the last commit,
  #1223) and the pinned upstream cache (run
  `sh recovery/scripts/fetch_upstream.sh`) for a *complete* build —
  otherwise the RST-05 completeness gate fails loud unless
  `--allow-incomplete` is given.

**Steps:**

1. CLI parses `lcsas meta build` and dispatches to `cmd_meta_build`
   (`src/lcsas/cli/commands/meta.py`), which resolves `--output`, optional
   `--config`, and the catalog, then constructs `MetaVolumeBuilder`.
2. `MetaVolumeBuilder.build` checks that `recovery/scripts/restore.sh`
   exists (else a `MetaBuildError`, #689), creates the output directory, drops a
   `.incomplete` marker, and runs each stage in order
   (`MetaVolumeBuilder.build`, `src/lcsas/meta/builder.py`):
   1. `_bundle_source` — copy `src/` from the project root into
      `lcsas/src/` (skipping `__pycache__`, `*.pyc`, `.git`).
   2. `_bundle_docs` — copy `docs/`, `README.md`, and `pyproject.toml`
      into `source/` (#1008: the top level holds what an heir uses).
      Relative Markdown links into `recovery/` and `src/` are rewritten
      to where those trees are on the disc (`relink_disc_markdown`,
      #1045), so they still lead to the file.
   3. `_bundle_dvdisaster_source` — bundle the pinned dvdisaster RS03
      source tarball (the format spec is only re-implementable against
      the source it transcribes; gated by `--allow-no-dvdisaster-source`).
   4. `_bundle_standalone_restorer` — generate the single-file Python
      reader `python_reader.py` at the meta root (tier 3).
   5. `_bundle_keyshare_combiner` — copy the stdlib-only SLIP-0039
      `combine_shares.py`, and the `keyshare/` package it imports beside
      it (as on a data disc), for the heir's share-combining pre-step when a password was split.
   6. `_bundle_metadata` — remove the `metadata/` an earlier build left
      in the output folder (#1075), then, if a catalog was provided, copy each
      repository's metadata (Rustic `config`, `keys`, `index`, and
      `snapshots`) into `metadata/<repo_id>/`. Only the snapshots whose
      packs are all on burned discs are copied (#1176), the rule the
      data discs follow (#657): the build walks each mirror with the
      set's `password_file` (`snapshot_coverage`), so before any burn
      `snapshots/` is empty. With no config, no `password_file` or a
      walk that fails, every snapshot is copied and a warning names
      the set; a retired set with no `password_file` is copied whole
      with no warning, as `stage` copies it. A tree that cannot be read
      although its pack is on a burned disc stops the build with
      `stage`'s damaged-mirror message (#947). From `keys/`, `index/`
      and `snapshots/` only rustic's own files are copied, those named
      by a 64-character id, as on the data discs (#1200): a password
      file kept in `keys/` stays off the disc, and a warning names each
      file left out. This stage *does not* copy
      `catalog.db` — see the policy section. A repository whose
      `mirror_path` is unreachable is **skipped, not fatal** (a stale
      catalog row must not block a META disc) — but never silently (#435):
      the skip is warned with the repository ID and path, counted in the
      build summary
      (`Rustic metadata bundled for N of M catalogued repo(s)`), and
      recorded on the disc under `volume_info.json` →
      `repo_metadata.not_bundled`, without the path: the building
      computer's paths stay off discs (#958, #1201). Reachability is probed in a
      short-lived child process with a 5 s bound, so a stale NFS/CIFS
      mount costs five seconds instead of hanging the build (the
      catalog-side twin of #427). This stage also records, per
      repository, whether it is `retired` and how many of its packs sit
      on volumes that still exist — the two facts the key gate below
      decides on.
   7. `_bundle_recovery_toolchain_artifacts` — copy `recovery/` onto the
      META disc, add the per-target binaries (`lcsas-restore`,
      **`lcsas-ecc`**, `rustic-static`, and the bundled CPython)
      (`_bundle_upstream_binaries` + `_bundle_tier1_binaries`), then compute
      `recovery/MANIFEST.sha256` and `recovery/docs/MANIFEST.sha256` from
      the files now there (`recovery_manifests`, #894; neither is kept in
      git). From a git checkout it copies only the
      git-tracked files under `recovery/`, less the developer files in
      `DEV_ONLY_RECOVERY_FILES`, and the tier-1 programs go on under
      their rust triple only (#1228), so untracked files such as the
      fuzzer output a local `make audit-gate` leaves in
      `recovery/fuzz/corpus/` stay off the disc (#562). Outside a git
      checkout it copies the whole folder minus build debris and fuzzer
      output, and warns that any other stray file will fail
      `lcsas meta verify --strict`. The upstream binaries (`rustic-static`,
      `restic`, the CPython tree, musl's loader) are unpacked from the
      archives pinned in `recovery/UPSTREAM.sha256`, checked against the
      pin in the same read, never copied from the folder
      `fetch_upstream.sh` unpacks beside each archive. If that folder
      differs from its archive, the build stops and names the file
      (#832). `lcsas meta verify --strict` unpacks the same archives from
      the recovery cache and compares them with the disc; archives the
      cache lacks are listed as not checked. Developer records stay off
      the disc (#724): the audit-gate files in `recovery/docs/`
      (`AUDIT.md`, `EXEMPTIONS.md`, `STATUS_LEDGER.md`,
      `SANITIZER_SUPPRESSIONS.txt`, listed in
      `DEV_ONLY_RECOVERY_FILES`) are skipped and their rows dropped from
      both on-disc manifests, and `_bundle_docs` skips
      `docs/development/recovery/`.
   8. `_write_restore_script` — copy `recovery/scripts/restore.sh` to the
      disc root as `restore.sh`, the disc's one restore driver, stamped
      with the build SHA and date, and leave a two-line redirect stub in
      `recovery/scripts/` (its `recovery/MANIFEST.sha256` row is
      refreshed). The automation wrapper `recovery/scripts/restore_auto.sh`
      came over with the rest of `recovery/` in step 7. #689 retired the
      legacy bash driver (`restore_legacy.sh`), its Python helper
      (`tools/restore_single_drive.py`), the bash `restore-auto.sh` and
      the root copy `restore_c89.sh`; a rebuild into an old output folder
      deletes them. With no `recovery/` tree there is no driver to ship,
      so `build()` stops with a `MetaBuildError` before any bundling: run
      `lcsas meta build` from a source checkout (or pass
      `--project-root <checkout>`), not from a wheel or the host-A Docker
      image.
   9. `_write_volume_info` — write `volume_info.json` with `type: "meta"`,
       timestamps, and `repo_metadata`
       (which catalogued repositories' keys this disc does — and does
       not — carry), plus its plain-text twin `VOLUME_INFO.txt` (this is
       the META disc, when it was built, the LCSAS version, and that it
       holds the tools but no catalog).
   10. `_write_start_here` — write `START_HERE.txt`, plus `PASSWORD_INFO.txt`
       and `CONFIG_SUMMARY.txt` (config builds), and `DISC_CARE.txt`;
       the last two via the `HolographicInjector`.  None of
       `START_HERE.txt`, `PASSWORD_INFO.txt` and `CONFIG_SUMMARY.txt`
       names a backup set or a split: the first two point at the highest-numbered data disc's
       `START_HERE.txt` / `PASSWORD_INFO.txt` (#1032), so a set added
       later does not make them out of date.
   11. Last, write `MANIFEST.sha256` at the disc root (`root_manifest`,
       #1074): a `sha256sum` row for every file outside `recovery/` (the
       root `restore.sh` and `restore.bat`, `python_reader.py`,
       `combine_shares.py`, the pages at the top, `keyshare/`, `tools/`, `lcsas/`,
       `source/`, `metadata/`). With `recovery/MANIFEST.sha256` it lists
       every file on the disc, and `sha256sum -c MANIFEST.sha256` at the
       disc root checks them.
3. The `.incomplete` marker is removed once every stage succeeds.
   `cmd_meta_build` then warns about any file in the built `recovery/`
   that `recovery/MANIFEST.sha256` does not list: the files
   `lcsas meta verify --strict` would report as `EXTRA` (#562). Since the
   manifest is computed from the tree, only a build step that writes into
   `recovery/` after it can cause this.
4. **RST-05 completeness gate:** `cmd_meta_build` then calls
   `builder.missing_required_contents()` (the `required_meta_paths()`
   contract). If any per-target tier-1/2/3 binary, `lcsas-ecc`, CPython
   tree, or root artifact is missing, the build **fails loud** and lists
   every gap grouped by `APPROVED_TARGET` — unless `--allow-incomplete`
   was passed (single-arch developer builds). This gate, the per-repo
   `keys/` gate and the #437 key gate run after the marker is removed and
   both manifests are written, so a failing gate writes `.incomplete` back
   with its reason (`MetaVolumeBuilder.refuse`), and `lcsas meta verify`
   fails on any tree that holds the marker, printing its text (#1223).
5. With `--iso FILE` (#1223), `cmd_meta_build` then runs the strict
   `meta verify` on the tree, and `write_meta_image`
   (`src/lcsas/meta/image.py`) masters it with xorriso, adds DVDisaster
   RS03 ECC, checks that it is there, and gives the image its name only
   then. An image just under the size of a CD or DVD is padded to the
   next size, as for a data disc (#732). A missing xorriso or
   dvdisaster, or a FILE that exists, stops the command before the
   build. The image is burned with `lcsas burn-iso`.
   The volume label is always `LCSAS_META`, whatever the archive's
   `label_prefix`: the estate card, `START_HERE.txt` and every restore
   guide tell the heir to look for that label (#588).

**Expected outcome:** `args.output` contains a complete META disc tree,
no `.incomplete` marker, and a `volume_info.json` whose `type` field is
`"meta"`. With a populated recovery `bin/` tree the RST-05 gate passes.
With `--iso`, FILE is the image to burn.

**Variant axes that apply:**
- **Media type:** BD25 or MDISC100 in practice — the meta payload is small
  (a few hundred MB of tools + source + docs + per-target binaries).
- **Optical drive count:** *biggest behavior difference* at restore time.
  With multiple drives, leave the META disc in one drive and rotate data
  discs through the other(s); with a single drive, self-extract the
  META disc first — see [Single-drive bootstrap](#workflow-single-drive-bootstrap-meta-disc-occupies-the-only-drive).
- **Storage stage:** the META disc is always one of the discs; each
  refresh re-bundles tools and source from the current project tree.
- **Completeness:** default builds enforce the full per-target contract
  (RST-05); `--allow-incomplete` permits a single-arch dev build, or one
  from changed programs in `recovery/bin/`.

**Test coverage:**
- `tests/unit/test_meta_builder.py` (build creates expected directory
  layout, no copies of the building computer's tools, restore.sh parses as bash, cascades
  present, START_HERE / disc-care files generated, `python_reader.py`
  shipped, one restore driver and none of the retired files (#689),
  no `.incomplete` marker after build; `TestBundleUpstreamBinaries`;
  `TestRecoveryBundleTrackedOnly`: only git-tracked `recovery/` files
  are bundled and a checkout with fuzzer output still passes
  `meta verify --strict`).
- `tests/unit/test_meta_image_1223.py` (`--iso`: the label, the order of
  the steps, no image left by a failure) and
  `tests/integration/test_burn_pipeline_checks.py` (a real image, repaired
  by `lcsas-ecc`).
- `tests/recovery_hardening/test_meta_upstream_provenance.py` (#832:
  bundled upstream bytes come from the pinned archives; a changed
  unpacked copy fails the build; `meta verify --strict` compares).
- `tests/integration/test_meta_volume_restore.py` end-to-end (build a
  META disc, nuke everything else, run its `restore.sh` against the
  unpacked data discs, check byte-for-byte file hashes).
- Contract gates: `tests/unit/test_doc_command_contract.py`
  (`test_meta_build_flags_in_docs_exist`) holds every doc-quoted
  `meta build` option to the real subparser.
- `test_copies_per_repo_rustic_metadata` in the same file and
  `tests/unit/test_meta_catalog_wal.py` (a build with a catalog puts
  `metadata/<repo_id>/keys` on the disc).

**Source refs:** `cmd_meta_build` (`src/lcsas/cli/commands/meta.py`);
`MetaVolumeBuilder` + `build()` + `missing_required_contents()`
(`src/lcsas/meta/builder.py`); `required_meta_paths` / `APPROVED_TARGETS`
(`src/lcsas/meta/required_contents.py`).

---

## Cross-platform recovery tools (the six APPROVED_TARGETS)

A complete META disc bundles, **per approved target**, the full tier
stack: tier-1 `lcsas-restore` (our C89 reader), tier-2 `rustic-static`,
tier-3 a bundled CPython, and the in-house **`lcsas-ecc`** RS03
verify/repair tool (FMT-01). `required_meta_paths()`
(`src/lcsas/meta/required_contents.py`) is the contract; the six
`APPROVED_TARGETS` are:

| Target (rust triple) | Notes |
|---|---|
| `x86_64-unknown-linux-musl`     | Linux x86_64, static |
| `aarch64-unknown-linux-musl`    | Linux ARM64, static (Pi 4/5, Asahi, Graviton) |
| `armv7-unknown-linux-gnueabihf` | Linux 32-bit ARM, ARMv7 and newer (Pi 2/3; not the ARMv6 Pi 1 or Zero) |
| `aarch64-apple-darwin`          | macOS Apple Silicon (built via `zig cc -target aarch64-macos`) |
| `x86_64-apple-darwin`           | macOS Intel (`zig cc -target x86_64-macos`) |
| `x86_64-pc-windows-gnu`         | Windows (`.exe`; POSIX-sh / `restore.bat` driver) |

**Workflow:**

```bash
sh recovery/scripts/fetch_upstream.sh   # pinned rustic + CPython cache
lcsas meta build --output ./meta  # bundle every target with a cached binary
```

`fetch_upstream.sh` verifies SHA-256 against `recovery/UPSTREAM.sha256` and
short-circuits when the cache is warm; air-gapped owners can rsync the
cache between hosts.

**At restore time**, `recovery/scripts/restore.sh` auto-detects
`(uname -s, uname -m)` and picks the right `recovery/bin/<arch>/` subtree.
Override with `$LCSAS_PLATFORM=<arch>` if auto-detection misfires (chroot,
foreign-arch emulator, unusual uname). See
`tests/unit/test_restore_sh_dispatcher.py` for the full `(OS, machine)`
matrix and the explicit rejections, and
[`docs/workflows/recovery-toolchain.md`](recovery-toolchain.md) for how the
binaries are built.

**The tier-1 binaries** (`lcsas-restore`, `lcsas-shares`, `lcsas-ecc`) are the
committed files in `recovery/bin/<arch>/`: what `lcsas meta build` bundles.
There is nothing to build first. CI rebuilds each from source with the pinned
zig (`recovery/TOOLCHAIN`) and compares the bytes. After a C change, take new
ones from the bin-parity run's artifact or `make -C recovery tier1-bins` (see
the recovery-toolchain doc), and commit them. The macOS targets need no Apple
SDK: zig brings enough of libSystem to link them. They are not signed or
notarized, so macOS asks before it runs them (Finder, "Open anyway"). See
[`../history/CROSS_PLATFORM_META_RFC.md`](../history/CROSS_PLATFORM_META_RFC.md) §6 Q6.

**Tiers 2 and 3** are upstream's own files: rustic from its
[releases](https://github.com/rustic-rs/rustic/releases), and a stripped
CPython 3.12 from
[python-build-standalone](https://github.com/astral-sh/python-build-standalone/releases).
`make fetch-recovery` downloads them once (about 600 MB) into
`~/.cache/lcsas/recovery-binaries/`, or `$LCSAS_RECOVERY_CACHE`.

**Not bundled, and why:**

- **RISC-V** — rustic ships no release file for it, and LCSAS does not
  cross-compile rustic. Tier 1 is built for the six targets only.
- **i686** (32-bit x86) — very few heirs will restore on such a computer.
- **FreeBSD / OpenBSD** — rustic ships no release file; it comes from ports.
- **Windows ARM64** — no binaries of its own. Windows 11 on ARM runs the
  x86-64 programs itself; Windows 10 on ARM does not. Not tested on a real
  ARM computer.

On a computer with no bundled programs, a restore needs a rustic or restic
installed there (tier 2b) or a Python 3.10+ (tier 3). The original design is in
[`../history/CROSS_PLATFORM_META_RFC.md`](../history/CROSS_PLATFORM_META_RFC.md) §6 Q1.

**Source refs:** `APPROVED_TARGETS` / `required_target_paths`
(`src/lcsas/meta/required_contents.py`);
`_bundle_recovery_toolchain_artifacts` / `_bundle_upstream_binaries` /
`_bundle_tier1_binaries` (`src/lcsas/meta/builder.py`);
`recovery/UPSTREAM.sha256`; `recovery/scripts/fetch_upstream.sh`;
`recovery/scripts/restore.sh`.

---

## Inventory: what lives on a META disc

Authoritative sources: `MetaVolumeBuilder.build` and the layout docstring
on `MetaVolumeBuilder` (`src/lcsas/meta/builder.py`), plus the
required-contents contract (`required_meta_paths`,
`src/lcsas/meta/required_contents.py`).

| Path on disc | Origin | What it is |
|---|---|---|
| `lcsas/src/lcsas/` | `_bundle_source` | LCSAS Python package source (no external deps). |
| `source/docs/`, `source/README.md`, `source/pyproject.toml` | `_bundle_docs` | Project docs including the restic-format spec for last-resort decoding. |
| `restore.sh` (root), `recovery/scripts/restore.sh` (redirect stub) | `_write_restore_script` | The one restore driver: the tier dispatcher heirs run (single-drive default). |
| `restore.bat`, `recovery/scripts/restore.bat`, `recovery/scripts/restore_auto.sh` | `_bundle_recovery_toolchain_artifacts` (copied from the source tree) | Windows dispatcher; POSIX-sh wrapper that runs `restore.sh` once per backup set it finds in the disc root's `metadata/` and on the mounted discs, with no questions (automation only). |
| `python_reader.py` | `_bundle_standalone_restorer` | The Python reader (tier 3), for when no binary works. |
| `combine_shares.py`, `keyshare/` | `_bundle_keyshare_combiner` | stdlib-only SLIP-0039 share combiner (heir pre-step when a password was split) and the package it imports, with the word list. Discs built before rc18 have the package in `tools/lib/python3.X/`. |
| `tools/src/` | `_bundle_dvdisaster_source` | The pinned dvdisaster source archive, the reference for `docs/DVDISASTER_RS03_FORMAT.md`. |
| `START_HERE.txt`, `PASSWORD_INFO.txt`, `CONFIG_SUMMARY.txt`, `DISC_CARE.txt` | `_write_start_here` (the last two via `HolographicInjector`) | Plain-language guidance for non-technical heirs; the backup sets and their passwords are on the data discs' pages (#1032). |
| `recovery/bin/<target>/lcsas-restore` | `_bundle_tier1_binaries` | Tier-1 C89 reader, per APPROVED_TARGET (`.exe` on Windows). |
| `recovery/bin/<target>/rustic-static` | `_bundle_upstream_binaries` | Tier-2 pinned upstream rustic, per target. |
| `recovery/bin/<target>/lcsas-ecc` | `_bundle_tier1_binaries` | **FMT-01:** in-house RS03 verify/repair, per target. Required, not optional. |
| `recovery/bin/<target>/python/...` | `_bundle_upstream_binaries` | Tier-3 bundled CPython tree, per target. |
| `recovery/bin/<target>/python/lib/ld-musl-<arch>.so.1` | `_bundle_upstream_binaries` | musl's loader for the Linux x86_64 / aarch64 CPython, so tier 3 runs on glibc hosts that lack musl (#714). Pinned in `recovery/UPSTREAM.sha256` (`musl/`, from an Alpine release). Required for those two targets. |
| `recovery/MANIFEST.sha256` | computed by `_bundle_recovery_toolchain_artifacts` from the bundled files (#894) | SHA-256 of the bundled recovery source/scripts (audited by `lcsas meta verify`). |
| `MANIFEST.sha256` (root) | `root_manifest`, the last step of `build()` (#1074) | SHA-256 of every file outside `recovery/` (read by every `lcsas meta verify`; `--strict` also reports files it does not list). |
| `metadata/<repo_id>/{config,keys,index,snapshots}` (optional) | `_bundle_metadata` | Per-repository Rustic state that *doesn't* go stale (keys decrypt any future pack). `snapshots/` holds only the snapshots whose packs are all on burned discs (#1176, as on the data discs, #657). A repository whose mirror was unreachable at build time is absent here — and named in the build summary and in `volume_info.json` (#435), and fails the build outright if it is a live repository with packs on discs (#437). |
| `VOLUME_INFO.txt` | `_write_volume_info` | Plain-text twin of `volume_info.json` for heirs: this is the META disc, when it was built, the LCSAS version, and that it holds the tools but no catalog. |
| `volume_info.json` | `_write_volume_info` | `type: "meta"` + `repo_metadata` (repositories whose keys are / are not on this disc, each with its `retired` flag and `packs_on_discs` count, plus `acknowledged` — whether the build was waved through with `--allow-missing-metadata`). |
| **NOT present:** `catalog.db` | — | Deliberately absent — see [Catalog policy](#catalog-policy-why-no-catalogdb-on-the-meta-disc). |
| **NOT present:** any kernel / initramfs / GRUB / isolinux / boot wizard | — | LCSAS discs are NOT bootable (the Alpine live stack was removed, BOOT-07). |

---

## Workflow: `lcsas meta verify` — audit a built META disc

**Purpose:** Confirm a built META disc directory (or a mounted META disc)
is intact and complete before — or long after — it is mastered into an
ISO image.

**Synopsis:**

```bash
lcsas meta verify <output-dir> [--strict]
```

**Steps:**

1. CLI dispatches to `cmd_meta_verify` (`src/lcsas/cli/commands/meta.py`).
   A tree that holds `.incomplete` fails at once, with the marker's text.
2. It reads `<output>/recovery/MANIFEST.sha256` and `MANIFEST.sha256` at
   the disc root and recomputes the SHA-256 of every listed file,
   reporting `MISSING` and `MISMATCH` (a root row is marked
   "MANIFEST.sha256 at the disc root"). So every verify reads the root
   `restore.sh`, `restore.bat`, `tools/` and `metadata/` (#1223). A disc
   built before #1074 has no root manifest: a plain verify passes it with
   a warning that the files outside `recovery/` were not checked, and
   `--strict` reports it `ABSENT`.
3. With `--strict`, files present on the disc but *absent* from their
   manifest are reported as `EXTRA`. `lcsas meta build` warns about the
   same files under `recovery/` when it builds the tree. `--strict` also:
   - reads the header of every per-target tier-1 binary
     (`lcsas-restore`, `lcsas-ecc`, `lcsas-shares` under
     `recovery/bin/<triple>/`) and reports `ARCH` when its format or
     machine is not the target's (ELF class and `e_machine`, PE
     `Machine`, Mach-O `cputype`; `src/lcsas/meta/binary_arch.py`), or
     when a Linux one is dynamically linked (`PT_INTERP`) or an armv7
     one is not hard-float (#1223);
   - compares the bundled upstream files with their pinned archives
     (`UPSTREAM`, #832), which it reads from this computer's recovery
     cache. When the cache lacks some, the last line says so: `Meta disc
     verify PASSED, but the files of N pinned archive(s) were NOT compared
     with them (not in the recovery cache)`. That still exits 0: a META
     disc in a drive has no archives beside it (#832);
   - compares the dvdisaster source archive in `tools/src/` with its pin in
     the disc's own `recovery/UPSTREAM.sha256`, which needs no cache
     (#1223). `dvdisaster_source` in `volume_info.json` says whether the
     disc was built with it.
4. Independent of the manifest, it runs the **RST-05 required-contents
   check** (`required_meta_paths()`), reporting any `ABSENT` contract
   artifact (a never-bundled target the manifest can't catch). The
   `VINTAGE_NOTE` explains that an ABSENT verdict against an older disc may
   be expected.
5. Exit 0 when the META disc is intact and complete; exit 1 on any
   issue.

**Expected outcome:** `Meta disc verify PASSED: N files match … and M
match MANIFEST.sha256 at the disc root; all required-contents artifacts
present.` on a clean META disc; a per-issue
listing and exit 1 otherwise.

This mirrors `make verify-recovery` (which audits the *build-host* upstream
cache) but operates on the output of `lcsas meta build` — useful for
catching bit-rot on a META disc tree before mastering, or periodic
disc-health checks on a mounted META disc. See
[`verify-and-audit.md`](verify-and-audit.md) for the full integrity story.

**Source refs:** `cmd_meta_verify` (`src/lcsas/cli/commands/meta.py`);
`required_meta_paths` / `VINTAGE_NOTE` (`src/lcsas/meta/required_contents.py`).

---

## Workflow: Single-drive bootstrap (META disc occupies the only drive)

**Purpose:** Handle the worst-case hardware configuration: one optical
drive, a stack of data discs, and the META disc. The META disc occupies
the drive at the start, so `restore.sh` copies everything it needs onto
local disk *before* the drive is freed to accept data discs. (This is a
software step on a running OS — the disc is not bootable.)

**Prerequisites:**
- A META disc and the host's existing OS (or a live Linux USB).
- Room in the home folder for the tools folder (about 130 MB for one
  platform's binaries, plus the pack cache: about the size of the data
  discs read).
- The password (a password file on a USB stick, or typed in from paper).

**Steps:**

1. Mount the META disc and run the restore from it:
   ```bash
   sudo mount /dev/sr0 /mnt
   sh /mnt/restore.sh --restore-folder ~/restored
   ```
2. `restore.sh` sees it runs off a read-only disc and copies itself,
   this computer's `recovery/bin/<triple>/`, the docs and the disc's
   `metadata/` into its tools folder, `~/lcsas-tools`, then runs
   that copy. Nothing on the disc is in use any more.
3. It asks for the **newest data disc**: eject the META disc, insert the
   data disc with the latest year and then the highest number in its
   label, mount it if it does not open by itself, and press Enter. That
   disc's snapshots and index replace the META disc's copies in the
   tools folder, and its `catalog.db` is copied there too.
4. It asks for the backup set (`Choose a backup set (number or name):`)
   and its password (or the set's share cards).
5. Tier 1 runs. At each disc box, eject, insert the named data disc and
   press Enter (a disc that mounts by itself is found without Enter).
   The first time it sees a data disc it copies all of it into the pack
   cache, so each disc goes in about once.
6. After a restore that succeeds it asks whether to restore another
   backup set from the same discs; when you decline, the tools folder
   goes.

For scripted runs use `recovery/scripts/restore_auto.sh`, with one drive
from a copy of the whole META disc on the computer (its `--help`); on Windows use
`restore.bat` (`docs/workflows/restore-windows.md`). (The older Bash
driver `restore_legacy.sh`, with its `INSERT DISC:` prompt and
"Directory Mode", was retired in #689.)

**Expected outcome:** The restore completes; the optical drive holds the
META disc only at the very start and is free for data discs afterward.
If the restore stops (`q` at a disc box, Ctrl-C), the tools folder stays
with the discs already copied, and `sh ~/lcsas-tools/resume.sh`
carries it on with no META disc.

**Variant axes that apply:**
- **Media type:** the data-disc media type determines swap count, not the
  bootstrap mechanism.
- **Optical drive count:** **single-drive is the only configuration where
  this bootstrap matters** — with multiple drives the META disc never needs
  to leave its drive.
- **Storage stage:** the cache lives on the restoring computer's local disk
  and is filled from the discs.
- **Repository selection:** with more than one backup set, `restore.sh`
  lists them by name and asks; `LCSAS_BACKUP_SET` (or `--backup-set`) picks one
  without the list.

**Test coverage:**
- `tests/recovery_hardening/test_restore_sh_journey.py` and
  `test_restore_sh_tools_folder.py`: the newest-disc step, the set list,
  the password, another set, the tools folder and resume.sh.
- `tests/unit/test_meta_builder.py::TestMovedRestoreScripts` (one
  restore driver; `restore_auto.sh` finds the sets on the META disc).
- `tests/integration/test_meta_volume_restore.py` runs the META disc's
  `restore.sh` end-to-end against unpacked data discs. Tier 1's own
  swap prompt is covered by
  `recovery/tests/test_multidisc.py::case_interactive_swap`.
- `tests/integration/test_interactive_restore.py` drives the META
  disc's `restore.sh` through a pseudoterminal with one drive (#756,
  #630): the newest-disc step, tier 1's disc question for each disc,
  the wrong disc and an empty drive (asked again), and `q` (exit 75).
  The drive is a folder in `LCSAS_MOUNT_DIRS`; each data ISO is
  unpacked once and renamed in and out of it, so it needs no root or
  cdemu and runs in CI's integration job.
- `scripts/smoke_single_drive.py` runs the same loop against a cdemu
  drive (`/dev/sr0`, mounted). It needs root and the lab's shared
  CDEmu, so it is a drill aid run by hand in a broker window, not a CI
  gate. `tests/unit/test_restore_sh_driver.py` checks the shared driver
  of both against `restore.sh` and tier 1 on every run.

**Source refs:** `recovery/scripts/restore.sh` and `_write_restore_script`
(`src/lcsas/meta/builder.py`).

---

## Key gate: when a missing repo key FAILS the build

**Policy:** `lcsas meta build` exits **1** when a catalogued repository
satisfies all three of:

1. it has packs on at least one volume whose `status != 'DESTROYED'`, **and**
2. it is not `retired` (`repositories.status`, schema v10), **and**
3. no Rustic keys were bundled for it.

Everything else keeps the #436 behaviour exactly — reported, exit 0.

**Why a gate at all:** #436 made the gap loud, but a build script that
only checks the exit code would still master and burn a disc that cannot
decrypt a repository's packs. Burning a disc you cannot prove restorable is
the thing this gate exists to prevent.

**Why it is narrowed, not blanket:** LCSAS cannot tell "mirror
temporarily unmounted" from "mirror gone for good" using `mirror_path`
alone. A blanket rule would fire on every routine build in an estate
with one long-dead repository, get pasted into the build script permanently,
and thereafter read as "checked" while checking nothing. So the gate
derives from *packs on discs* — data that exists right now and needs
these keys — mirroring `HolographicInjector.inject_metadata`'s existing
rule (`src/lcsas/staging/metadata.py`): a repository with data *here* hard-fails,
everything else skips.

**What is deliberately NOT gated:**

| Case | Why exempt |
|---|---|
| No catalog at all | `_bundle_metadata` returns early, so a build without a catalog bundles **zero** repositories — a supported, tested configuration (the blind-restore fixture builds one). A rule that failed 2-of-3 repositories while passing 0-of-3 would not be defensible. |
| Retired repository | The owner has stated the mirror is gone for good via `lcsas repo retire` — see [repositories.md](repositories.md#retire-a-repository-lcsas-repo-retire). |
| Repository with zero packs on discs | Nothing out there needs its keys yet (empty or freshly registered repository). |
| Packs only on `DESTROYED` volumes | Same filter the tier-1 C reader uses (`TIER1_FROZEN_SURFACE` in `src/lcsas/db/schema.py`), so gate and reader agree on what "data that still exists" means. |

`packs.is_pruned` is deliberately **not** filtered: `is_pruned` is not part
of the tier-1 frozen surface, so tier-1 will restore a pruned pack that is
still on a disc. A repository whose on-disc packs are all pruned still
needs its keys.

**The way out:** the error names the offending repositories and offers all three
remedies — mount the mirror and rebuild, `lcsas repo retire <repo>`, or
`--allow-missing-metadata` for this build. That last one is a **new flag,
deliberately not `--allow-incomplete`**: `--allow-incomplete` means "dev
build lacking per-target binaries", it lives habitually in build scripts,
and letting it double as the override would silence a survivability gap by
accident. When it is used, `volume_info.json` records
`repo_metadata.acknowledged: true`, so the **disc itself** carries the fact
that the gap was accepted — years later an heir can tell an accepted gap
from a defect, long after the build log is gone.

**Note:** `lcsas repo remove` is *not* a remedy. It refuses, even with
`--with-packs`, a repository with packs on burned discs (#962): deleting their
record would make the catalog forget packs that are on discs, and a
repository added again gets a new catalog ID. That is why retirement exists.

**The other shape of the same gap (#367 / #443):** this gate covers a
mirror that was **unreachable** at build time, so the repository never gets
bundled at all. But the RST-05 completeness gate (`missing_required_contents()`,
[above](#workflow-lcsas-meta-build--produce-the-meta-disc-tree)) can
*also* fail a build for a mirror that **was** reachable and bundled but
whose `keys/` subtree was itself absent — `metadata/<repo>/keys`. Both
are the identical failure ("this META disc cannot decrypt repository X"),
just reached by different routes, so both answer to the same valve:
`--allow-missing-metadata` only. `--allow-incomplete` covers neither.

**Source refs:** `_bundle_metadata`, `_read_retired_repos`,
`_read_packs_on_discs`, `RepoMetadataResult` (`src/lcsas/meta/builder.py`);
the exit-code decision in `cmd_meta_build` (`src/lcsas/cli/commands/meta.py`).

**Test coverage:** `tests/unit/test_cli_meta.py::TestCmdMetaBuildKeyGate`;
`tests/unit/test_meta_builder.py::TestBundleMetadata`;
`tests/unit/test_cli_meta.py::TestCmdMetaBuildPerRepoKeysNotAllowIncomplete`
(the `metadata/<repo>/keys` variant).

---

## Catalog policy: why no `catalog.db` on the META disc

**Policy:** `_bundle_metadata` deliberately copies each repository's
metadata (`config`, `keys`, `index`, `snapshots`) but **never** copies the
LCSAS catalog (`catalog.db`). The decision is documented in the docstring of
`_bundle_metadata` (`src/lcsas/meta/builder.py`):

> The META disc does NOT carry a catalog.db — it would always be stale
> (pre-dating data discs burned after the META disc). Instead, the restore
> script reads the catalog on the data discs. We do bundle repository
> metadata (keys, config, index, snapshots) because keys are needed to
> decrypt packs and don't go stale.

**Why it works:** every data disc carries a disc catalog — the
`HolographicInjector` (`src/lcsas/staging/metadata.py`) burns a complete
copy of the catalog (`catalog.db`) onto every data disc at burn time.
Therefore:

1. Any data disc is sufficient to seed the restore. `restore.sh` reads
   `catalog.db` off the mounted data discs, picking the freshest, and
   hands tier 1 a copy in the tools folder.
2. Discs of older volumes carry older disc catalogs; discs of newer
   volumes carry newer ones (a disc burned later to replace a disc of an
   old volume carries that old volume's catalog).
3. So `restore.sh`, run off the META disc, first asks for the NEWEST data
   disc (the latest year, then the highest number, in its label): its
   catalog and its copy of each backup set's metadata are the fullest,
   including volumes burned *after* the META disc. The metadata copies
   on the data discs rank above the META disc's own (C2, #605).
4. Tier 1 never swaps to a catalog older than the one it started with.
   `recovery/scripts/restore_auto.sh` runs `restore.sh` per backup set
   with the newest-disc question off, so mount the newest data disc
   before running it.  It lists the sets on the mounted discs too, so a
   set added after the META disc was made is restored (#801).

**Net effect:** the META disc never goes stale in a way that matters.
Rustic keys never go stale (a 2020-burnt META disc can still decrypt a
2030-burnt pack with the same key file), and the catalog gap is bridged by
the disc catalog on the freshest data disc.

**Source refs:** `_bundle_metadata` (`src/lcsas/meta/builder.py`); the
catalog pick and the newest-disc step in `recovery/scripts/restore.sh`;
`HolographicInjector` (`src/lcsas/staging/metadata.py`).

---

## Workflow: Refresh the META disc when LCSAS source changes

**Purpose:** Re-mint the META disc so it carries the latest LCSAS code,
bumped tool versions, that commit's tier-1 binaries, and (if
newly-added repositories exist, and the build has a config and a catalog)
updated repository metadata. The commands for the disc an owner keeps are in
[The owner's META disc](#the-owners-meta-disc).

**Prerequisites:**
- A development checkout of LCSAS with the desired source revision. For a
  META disc you will burn, use a clean git checkout of that revision (a
  `git worktree` of the tag, say). The builder bundles only the
  git-tracked files under `recovery/`, so untracked files cannot reach
  the disc, but it copies tracked files as they are in the work tree,
  local edits included; a clean checkout makes the disc reproducible.
- Same tool prerequisites as `lcsas meta build` (and the upstream cache
  for a complete build).

**Steps:**

1. Update the LCSAS source tree (git pull, version bump, etc.) and run
   `make lint`, `make test-unit`, `make typecheck` to confirm the build
   inputs are healthy.
2. Fetch the pinned upstream archives (`sh recovery/scripts/fetch_upstream.sh`).
   The tier-1 binaries are the committed ones; nothing is built here.
3. Run `lcsas [--config etc/lcsas.toml] [--catalog /var/lib/lcsas/catalog.db]
   meta build --output /tmp/meta-NEW --iso /tmp/meta-NEW.iso` (`--config`/`--catalog` are global flags
   and must come *before* the subcommand). The full pipeline regenerates
   `lcsas/src/` from the current project root and re-renders all in-source
   script constants. `--iso` runs the strict check and makes the ISO image,
   with its label and RS03 ECC.
4. Burn the image for each location: `lcsas burn-iso /tmp/meta-NEW.iso`.
5. Record each burned disc and where it is kept: `lcsas meta record
   --location <location> --burn-date <date>`. `meta build` never writes to
   the master catalog, and the META disc is not a volume.
6. Keep the previous META disc(s) with the other discs: an heir uses the
   newest, and if its tools fail, the one burned closest in date to the
   data discs (`docs/ESTATE_PLANNING.md`).

**Expected outcome:** A new META disc carrying the current LCSAS source, the
same `volume_info.json` schema with a newer `created_at`, and the same
catalog policy (no `catalog.db`).

**Variant axes that apply:**
- **Media type:** unchanged — BD25/MDISC100 in practice.
- **Optical drive count:** unaffected — refresh runs on a workstation.
- **Storage stage:** the input is the development tree; the output is one
  of the discs.
- **Cadence:** driven by LCSAS releases, key rotation, or per-disc
  `volume_events` review; not a per-burn-session activity.

**Test coverage:**
- `tests/unit/test_meta_builder.py::TestMetaVolumeBuilder::test_no_pycache_in_source`
  ensures the refreshed source is clean of `__pycache__`.
- `test_no_incomplete_marker_after_build` confirms a successful rebuild
  leaves no `.incomplete` flag.
- `tests/unit/test_meta_rebuild_stale_1113.py` builds three times into
  one folder (a config, another config, none) and compares each result
  with a build of the same inputs into an empty folder; it also checks
  that a folder holding other files is refused and left as it was.

**Source refs:** `cmd_meta_build` (`src/lcsas/cli/commands/meta.py`);
`MetaVolumeBuilder.build` + `_bundle_source` (`src/lcsas/meta/builder.py`).

---

## Variant axes summary

| Axis | Values | Where it matters |
|---|---|---|
| Media type | BD25, MDISC100 (typical), TEST_TINY (CI) | `lcsas meta build` output size and mastering choice (`src/lcsas/config/media.py`). |
| Optical drive count | 1 (must self-extract before swap) vs ≥2 (META disc stays loaded) | **Biggest behavior difference** — see [Single-drive bootstrap](#workflow-single-drive-bootstrap-meta-disc-occupies-the-only-drive). |
| Storage stage | The discs (the META disc itself), local disk (extracted copy + cache) | Drives how the heir copies tools off before swapping discs. |
| Completeness (RST-05) | full per-target contract vs `--allow-incomplete` dev build | `missing_required_contents()` (`src/lcsas/meta/builder.py`). |
| Target arch at restore | one of the six APPROVED_TARGETS | `restore.sh` `(uname -s, uname -m)` dispatch; `$LCSAS_PLATFORM` override. |
| Catalog freshness | Newest data disc first vs the META disc's older copies | The newest-disc step and catalog pick in `recovery/scripts/restore.sh`. |

---

## Test coverage summary

| Workflow | Unit | Integration | Gaps |
|---|---|---|---|
| `lcsas meta build` | `tests/unit/test_meta_builder.py::TestMetaVolumeBuilder`, `::TestBundleUpstreamBinaries` | `tests/integration/test_meta_volume_restore.py` | None significant. |
| `lcsas meta verify` | `tests/unit/test_meta_builder.py` (manifest + required-contents) | — | None significant. |
| META disc inventory | `test_build_creates_directory_structure`, `test_start_here_generated`, `test_python_reader_bundled`, `TestMovedRestoreScripts` (the two scripts under `recovery/scripts/` run from there, manifest rows), `TestMetaVolumeInfoTxt` | `TestMetaVolumeRestore::test_meta_volume_has_all_tools` / `_has_source` / `_has_docs` | None significant. |
| Cross-platform bundling | `TestBundleUpstreamBinaries` (5 tests), `test_restore_sh_dispatcher.py` | — | Per-target restore exercised in recovery-toolchain CI. |
| Single-drive bootstrap | `test_restore_sh_journey.py` (the newest-disc step), `recovery/tests/test_multidisc.py::case_interactive_swap` (tier 1's swap prompt) | `TestMetaVolumeRestore` (directory mode), `test_interactive_restore.py` (disc swaps in one drive through `restore.sh`, no root) | A real optical device node only in `scripts/smoke_single_drive.py` (cdemu, root; a drill aid run by hand). |
| Catalog policy | Code inspection | `TestMetaVolumeRestore` exercises the disc catalog implicitly | No direct `--reseed` precedence test. |
| Source refresh | `test_no_pycache_in_source`, `test_no_incomplete_marker_after_build` | — | No idempotency / re-run test. |
| Docs-vs-reality | `tests/unit/test_doc_command_contract.py` (`test_meta_build_flags_in_docs_exist`) | — | — |
