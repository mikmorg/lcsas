# Restore from a Running macOS Host

> **Single source for the steps:** the heir's step-by-step procedure is `recovery/docs/RESTORE.txt` (Linux and macOS) and `recovery/docs/RESTORE_WINDOWS.txt` (Windows) on the META disc. In the repository: [RESTORE.txt](../../recovery/docs/RESTORE.txt), [RESTORE_WINDOWS.txt](../../recovery/docs/RESTORE_WINDOWS.txt). This file covers the macOS-specific context, variant axes, and the tests that validate this path. If it differs from RESTORE.txt, RESTORE.txt wins.

> **Storage stage:** the discs — exercises the repository metadata +
> packs on optical discs from a macOS host.

## Purpose

Walk an heir from "fresh macOS box with the META disc + data
discs in hand" to "files restored to `~/Restored/`".  Phase 21.1
unlocked this path by bundling per-target rustic + Python binaries on
the META disc; this doc is the heir-facing companion.

## Table of contents

- [Assumed environment](#assumed-environment)
- [Workflow: bootstrap from the META disc](#workflow-bootstrap-from-the-meta-disc)
- [Workflow: mounting data discs (`hdiutil` and the GUI)](#workflow-mounting-data-discs-hdiutil-and-the-gui)
- [Workflow: ISO verification without dvdisaster](#workflow-iso-verification-without-dvdisaster)
- [Apple Silicon vs Intel — which target wins](#apple-silicon-vs-intel--which-target-wins)
- [Gaps and known limitations](#gaps-and-known-limitations)
- [Variant axes that apply](#variant-axes-that-apply)
- [Test coverage summary](#test-coverage-summary)

## Assumed environment

- A working macOS Big Sur (11.x) or later.  Earlier macOS versions
  ship Python 2 by default; the bundled CPython 3.12 on the
  META disc covers them too, but `hdiutil` semantics changed across
  10.13/10.14 and we don't test pre-Big Sur.
- An external USB or Thunderbolt **optical drive** (the Mac itself
  hasn't shipped a built-in optical drive since 2012).  Any
  USB BD-R / DVD drive that macOS Finder can mount is enough — the
  recovery scripts never go below the filesystem layer.
- The LCSAS **META disc** burned via Phase 21.1's
  `make fetch-recovery` + `lcsas meta build` pipeline so the disc
  contains `recovery/bin/aarch64-apple-darwin/` and
  `recovery/bin/x86_64-apple-darwin/` subtrees.
- One or more LCSAS **data discs** burned to BD-R / M-Disc.
- The repository **password** on an offline medium (paper
  printout, USB stick, etc. — see `docs/ESTATE_PLANNING.md`).

## Workflow: bootstrap from the META disc

1. Insert the newest META disc (if it fails, use the META disc burned
   closest in date to the data discs).  Finder mounts it under
   `/Volumes/LCSAS_META` (or similar — the label is whatever
   `lcsas meta build` produced).
2. Open Terminal and run:

   ```sh
   sh /Volumes/LCSAS_META/restore.sh --restore-folder ~/Restored
   ```

   The driver auto-detects the host arch via `uname -s` + `uname -m`
   and selects `recovery/bin/aarch64-apple-darwin/` on Apple Silicon
   or `recovery/bin/x86_64-apple-darwin/` on Intel (see the `Darwin`
   arm of the target-dispatch block in `recovery/scripts/restore.sh`).
3. The script copies itself, the binaries for this Mac and the backup
   sets' metadata into its tools folder, `~/lcsas-tools`, and
   runs from there, so the META disc can come out of the drive.  It
   then asks, in order (see `recovery/docs/RESTORE.txt`, "WHAT
   restore.sh ASKS"):
   - for your **newest data disc**: eject the META disc
     (`drutil eject`, or Finder's Eject), insert the data disc with the
     latest year and then the highest number in its label, and press
     Enter.  `S` skips (the META disc's copies are used), `Q` quits;
   - which **backup set**, when there are several (number, name or
     id);
   - for the **password**, which is not shown as you type; a wrong one
     is asked for again.  Paste from the offline copy.

   Alternative non-interactive forms:

   - `LCSAS_PASSWORD='...' sh restore.sh --restore-folder ~/Restored`
   - `LCSAS_PASSWORD_FILE=/path/to/password.txt sh restore.sh --restore-folder ~/Restored`

   If the password of the repository you are restoring was **split** into
   SLIP-0039 shares, the script asks for the share cards itself when the
   set's `LCSAS_BACKUP_SET.txt` says so (type `P` there to type a rebuilt
   password instead).  When only `PASSWORD_INFO.txt` says the password
   is split (an older disc), rebuild it first with the
   bundled combiner — primary path is the static
   `recovery/bin/aarch64-apple-darwin/lcsas-shares <card1> <card2> ...`
   (or the `x86_64-apple-darwin` build on Intel); the Python fallback is
   `python3 combine_shares.py <card1> <card2> ...` run under the META
   disc's bundled CPython at
   `recovery/bin/<platform>/python/bin/python3`.  See
   [`docs/SHARE_FORMAT.md`](../SHARE_FORMAT.md) for the share
   format and [`docs/guides/recovery-runbook.md`](../guides/recovery-runbook.md) for
   the full runbook.

4. Tier 1 (prebuilt C89 `lcsas-restore`) runs.  If it succeeds, restored
   files land in `~/Restored/`.  Tier 2 (`rustic-static`) and
   tier 3 (`python3 python_reader.py`, using the META disc's
   bundled CPython at `recovery/bin/<target>/python/bin/python3`)
   are reached only when tier 1 is missing or will not run on this
   Mac; the cascade is transparent to the heir.  Tier-1 fall-through
   to tier-2/3 after a tier-1 failure is opt-in via
   `LCSAS_TIER_FALLBACK=1` (default `0` runs tier 1 and exits with its
   code, so a tier-1 regression surfaces loudly — see
   `recovery/docs/ENV_VARS.txt`).  If you stop (`q` at a disc prompt,
   exit 75, or Ctrl-C), the tools folder stays: carry on with
   `sh ~/lcsas-tools/resume.sh`, no META disc needed.  The macOS tier-1 binaries are
   cross-built with `zig cc -target <arch>-macos` (Phase 21.12; no
   Apple SDK required).

**Source refs:** `recovery/scripts/restore.sh` (the `case "$OS" in`
Darwin dispatch arm selects the `*-apple-darwin` triple),
`src/lcsas/meta/builder.py` (`tier1_map`).

## Workflow: mounting data discs (`hdiutil` and the GUI)

The recovery scripts probe `/Volumes/*` for any mounted LCSAS data
discs and pass each as a `--pack-search` argument to
`lcsas-restore` (`add_pack_search` in `recovery/scripts/restore.sh`).
There are two ways for a disc to land in `/Volumes`:

### a. Finder GUI (default)

Insert the disc.  Finder mounts it automatically under `/Volumes/<LABEL>`
where `<LABEL>` is the volume label set at burn time (e.g.
`LCSAS_BD25_2026_0001`).  Nothing else to do.

### b. `hdiutil` for ISO files / DMG images / scripted flows

If you've received the data as `.iso` files rather than physical
discs (e.g. they were dd'd off the originals and sent over the
network), mount each one explicitly:

```sh
hdiutil mount -nobrowse -mountpoint /Volumes/LCSAS_BD25_2026_0001 LCSAS_BD25_2026_0001.iso
hdiutil mount -nobrowse -mountpoint /Volumes/LCSAS_BD25_2026_0002 LCSAS_BD25_2026_0002.iso
# ... etc, one per disc
sh /Volumes/LCSAS_META/restore.sh --restore-folder ~/Restored
```

`hdiutil` is in the macOS base install — no Homebrew or App Store
download needed.  When the restore is done, eject:

```sh
hdiutil detach /Volumes/LCSAS_BD25_2026_0001
```

## Workflow: ISO verification without dvdisaster

DVDisaster isn't bundled for the Darwin targets (cross-compiling it is
high effort and the restore path doesn't strictly need it — see
[`CROSS_PLATFORM_META_RFC.md`](../history/CROSS_PLATFORM_META_RFC.md) §6 Q2).
The first check, on every computer, is a SHA-256 compare against the
hash recorded at burn time; on macOS it is the only one:

```python
from lcsas.restore.executor import verify_iso_sha256

# Expected SHA-256 lives in session_volumes.iso_sha256 for discs
# that came out of `lcsas burn`, or in a *.json burn receipt for discs
# burned via `lcsas burn-iso --emit-receipt`.
ok = verify_iso_sha256(Path("/Volumes/LCSAS_BD25_2026_0001.iso"),
                       expected_sha256="abc123...")
```

The shape is **detect-only** (Phase 21.2.b): if the SHA matches, the
ISO is byte-identical to what was burned.  If it doesn't, you've got
corruption and you need another disc of that volume from another
location — the SHA check can tell you which disc is bad but it can't
repair like RS03 can.  For RS03-level repair, mount the disc on a Linux host
that has dvdisaster installed.

**Source refs:** `src/lcsas/restore/executor.py:verify_iso_sha256`,
`src/lcsas/restore/executor.py:RestoreExecutor.verify_iso`
(now accepts an `expected_sha256` kwarg).

## Apple Silicon vs Intel — which target wins

The arch dispatcher picks based on `uname -m`:

| `uname -m` reports | Target selected |
|---|---|
| `arm64` or `aarch64` | `aarch64-apple-darwin` |
| `x86_64` | `x86_64-apple-darwin` |

If you're on Apple Silicon but want to run the Intel binary under
Rosetta 2 (e.g. for compatibility testing), force it:

```sh
LCSAS_PLATFORM=x86_64-apple-darwin sh /Volumes/LCSAS_META/restore.sh --restore-folder ~/Restored
```

The `LCSAS_PLATFORM` env var short-circuits auto-detection in
`restore.sh` (the `if [ -n "${LCSAS_PLATFORM:-}" ]` branch of the
target-dispatch block); see `recovery/docs/ENV_VARS.txt` (LCSAS_PLATFORM).

## Gaps and known limitations

- **Tier 1 (`lcsas-restore`) IS bundled for macOS** as of Phase
  21.12.  Both Darwin targets (`aarch64-apple-darwin`,
  `x86_64-apple-darwin`) carry a prebuilt C89 `lcsas-restore`,
  cross-compiled with `zig cc -target <arch>-macos` — no osxcross or
  Apple-licensed SDK required.  The cascade on macOS is the same as
  on Linux: tier 1 (`lcsas-restore`) → tier 2 (`rustic-static`) →
  tier 3 (bundled Python).  The durability story (long-lived C89
  binary as the primary path) holds on macOS, not just on the build
  host (see
  [`CROSS_PLATFORM_META_RFC.md`](../history/CROSS_PLATFORM_META_RFC.md) §6 Q6).
  This is no longer a gap: `.github/workflows/macos-tier1.yml` executes
  the committed Mach-O binaries on `macos-15` (Apple Silicon) and
  `macos-15-intel` (Intel) via
  `tests/recovery_hardening/test_tier1_macos_native.py`.
- **Boot directly from the META disc (intentional: no LCSAS disc is
  bootable, BOOT-01):** Mac firmware doesn't boot ISO
  9660 on USB optical drives well.  If your Mac is fully bricked,
  a restore from this META disc is *not* the path — use macOS Recovery
  Mode or a target-disk-mode dump first, then run the META disc
  restore on another Mac.
- **Single-drive multi-disc swap:** tier 1 (`lcsas-restore`) has its
  own swap prompt: it names the missing disc, waits for ENTER and
  re-scans `/Volumes`, `/media`, `/mnt` and `/run/media` (since #455 it
  also picks up a disc that mounts by itself; `--auto-mount off`
  restores the Enter-only prompt).  This is exercised on macOS:
  `.github/workflows/macos-e2e.yml` (`macos-15` and `macos-15-intel`)
  `hdiutil attach`es the meta ISO and one data ISO, starts `restore.sh`
  on a terminal, and answers each prompt by attaching a wrong disc
  (ENTER: "still not found"), then the right disc (ENTER: the restore
  resumes), then the right disc with no input (the rescan finds it).
  The prompt only appears when `restore.sh` runs on a terminal (or with
  `LCSAS_INTERACTIVE=on`); with stdin piped or redirected, there is
  no prompt: each file whose pack is not found is listed in
  `RESTORE_FAILURES.txt` ("pack not found: <id>"), the rest is
  restored, and tier 1 exits 4 (#909).  Discs burned before #534 was fixed carry a
  WAL-mode catalog, which SQLite cannot query in place on a read-only
  disc.  Tier 1 now reopens it as immutable and names the disc
  (#543); older recovery binaries said "catalog could not be queried
  -- likely written by a newer LCSAS" instead.  Nothing is wrong with
  those discs: insert them one at a time.  Mounting every disc first (Finder will hold them
  all in `/Volumes`) and running the restore remains the simplest path
  for a first run.  The
  `INSERT DISC:` box was the older bash flow in `restore_legacy.sh`,
  retired from the META disc in #689.
- (Fixed, #533) **Repository picker with two or more data discs
  mounted:** every data disc carries `metadata/<repo>/`, and repository
  discovery de-duplicated by path, so with N data discs mounted a
  single-repository archive was listed N times ("Multiple repositories on
  this archive: 1) win  2) win ...") and a run without a terminal exited
  1 at the picker.  Candidates are now de-duplicated by repository id
  (the folder name).  Found by `macos-e2e.yml`; not macOS-specific.
  Which copy is kept changed in rc6 (#605): the META disc's own copy is
  only the fallback, for a set that no mounted data disc carries.  A
  mounted data disc's copy wins, because the meta copy can be older than
  the data discs (and a set added after the META disc was made is on the
  data discs only).  Keeping the META disc's copy first, as #533 did, is
  what made the reader restore a stale "latest" snapshot.
- **Quarantine attribute (intentional: OS behaviour, with a documented
  workaround; the heir-docs half is #490):** macOS may attach
  `com.apple.quarantine` to
  files copied off an optical disc.  Restored files inherit it.
  Strip with `xattr -rd com.apple.quarantine ~/Restored` if needed.

## Variant axes that apply

- **Media type** — TEST_TINY, BD25, BD50, BDXL100 (M-Disc variants
  alias).  All supported; the SHA-fallback is media-agnostic.
- **Multi-repository** — one repository or several.  Same flow either way.
- **Multi-copy** — single or multiple locations.  Mount whichever
  discs the heir has on hand; `--pack-search` finds packs
  wherever they live.
- **Live distro** — not applicable (macOS host is already running).
- **Recovery tier** — tier 1 / 2 / 3, exactly as on Linux.

## Test coverage summary

| Variant | Status | Notes |
|---|---|---|
| Apple Silicon target selection | [covered] | `tests/unit/test_restore_sh_dispatcher.py` — Darwin + arm64 → aarch64-apple-darwin |
| Intel Mac target selection | [covered] | same file — Darwin + x86_64 → x86_64-apple-darwin |
| SHA-256 portable verifier | [covered] | `tests/unit/test_restore_executor.py::TestVerifyIsoSha256` (5 tests) |
| verify_iso with no ECC tool: SHA only | [covered] | `tests/unit/test_restore_executor.py::TestVerifyIsoFallback` (4 tests) |
| Full end-to-end macOS restore (`restore.sh` journey) | [covered] | `.github/workflows/macos-e2e.yml` (driver `tests/e2e/macos_restore_smoke.py`) runs the real `restore.sh` off `hdiutil`-attached fixture ISOs on `macos-15` (arm64) and `macos-15-intel` (x86_64): all discs attached with the read-only relocation re-exec into the tools folder (byte-exact against the manifest), wrong password (exit 77, no partial tree), and a multi-disc swap prompt (4 data discs, 3 swaps: wrong disc, right disc with ENTER, right disc with no input). The all-discs-attached restore runs both as the heir's plain invocation and with `--backup-set`. A stock-hardware pass by a person is still the manual real-Mac drill, #475 |
| Tiers 2, 2b and 3 on macOS (bundled rustic-static, restic, CPython) | [covered] | The same workflow, `fallback --tier 2`, `2b` and `3` (#1223): all discs attached, `restore.sh` run from a copy of the META disc without the programs of the tiers before, on a PATH with no rustic or restic; byte-exact against the manifest. Files fetched in CI carry no quarantine mark, so what Gatekeeper does with these programs copied off a real disc is part of the manual drill, #475 |
| `hdiutil` mount flow | [covered] | The same workflow attaches every ISO with `hdiutil attach -readonly -nobrowse -mountpoint /Volumes/<LABEL>`; the manual real-Mac drill is #475 |
| Apple Silicon binary execution | [covered] | `.github/workflows/macos-tier1.yml` runs the committed Mach-O binaries via `tests/recovery_hardening/test_tier1_macos_native.py` on `macos-15` (arm64) and `macos-15-intel` (x86_64) |
