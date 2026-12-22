# LCSAS — 50-Year Survivability Audit

> Created: 2026-02-21 | Mission-critical document for long-term archival integrity

---

## Mission Statement

LCSAS's most important goal is simple, full restoration of the most
recent snapshot by a **less-technical heir**, in the case of the
**death of the author and owner**.  The system must remain
restorable over an estimated **50-year term**.

Everything in this document is evaluated against that single objective.

> **Confidentiality counterpart.** This audit optimizes for *restoring*. The
> opposite concern — what a thief who steals a single disc gets, and the
> password entropy that is the only thing protecting your data — is documented
> in [DISC_CONFIDENTIALITY.md](../DISC_CONFIDENTIALITY.md). The hint examples
> below predate that threat model; write `password_hints` to name a
> custodian, not a findable cache (DISC_CONFIDENTIALITY.md §5).

---

## 1. Human Documentation on Disc

These concerns relate to what a non-technical person sees when they
insert a disc.  The audience is a grieving family member who may not
know what Linux, encryption, or a "repository" is.

### 1.1 No plain-language START_HERE file — P0 ✅ (resolved)

**Current state:** Data discs have `RESTORE_INSTRUCTIONS.txt` which
opens with *"This disc is part of an LCSAS (Linux Cold Storage Archival
Suite) archive.  It contains encrypted, deduplicated backup pack
files..."* — technically accurate, humanly useless.  META discs have
`README_RESTORE.md` (Markdown, requires rendering for readability).
Neither file explains in plain terms what the data IS.

**Fix:** Add a configurable `START_HERE.txt` on every disc (data AND
meta) written in plain English:
- What these discs are ("backup copies of family files created by [NAME]")
- That a password is required and where it might be found
- That a technical person can help with restoration
- What the "META disc" is and which disc it is
- Contact info for someone who can help

Requires: new config fields `archive_owner`, `archive_description`,
`password_hints`, `technical_contact` on `LCSASConfig`.

### 1.2 No "what is this data" description — P0 ✅ (resolved)

**Current state:** `volume_info.json` has `"repositories": ["family",
"work"]` but no human-meaningful description.  Config has no field for
a human-readable archive description.

**Fix:** Add `archive_description` to config, embed in `START_HERE.txt`
and `volume_info.json`.

### 1.3 No "where is the password" hint on disc — P0 ✅ (resolved)

**Current state:** `RESTORE_INSTRUCTIONS.txt` says the password is *"NOT
stored on any disc for security"* but never says WHERE the owner
put it.  Password storage strategy exists only in the owner's head.

**Fix:** Add `password_hints` to config (e.g. "Ask my sister
Ann": a person, never a place a thief could look in, and never where discs
are kept).  Embed in `START_HERE.txt`.

### 1.4 No "get a tech person" advice — P1 ✅ (resolved)

**Current state:** Neither `RESTORE_INSTRUCTIONS.txt` nor
`README_RESTORE.md` says *"If these instructions are confusing, take
all the discs plus the password to a computer professional."*

**Fix:** Add this guidance to `START_HERE.txt` and
`RESTORE_INSTRUCTIONS.txt`.

### 1.5 No password-to-repository mapping on disc — P1 ✅ (resolved)

**Current state:** If the owner used different passwords per
repository, nothing on disc tells the heir which password goes with
which repository.  The modern `restore.sh` prompts interactively for a
single password per invocation; the legacy `restore_legacy.sh` (retired
in #689) accepted a single key-file argument.  Neither path lets you specify
per-repository passwords in one run.

**Fix:** Write `PASSWORD_INFO.txt` listing each repository, its human
description, and which password file it needs.  Derive from config.

### 1.6 Placeholder URL in RESTORE_INSTRUCTIONS.txt — P1 ✅ (resolved)

**Original finding:** `staging/metadata.py` referenced
`https://github.com/your-org/lcsas` — a placeholder that would be a 404.

**Resolution:** The placeholder was removed; the only URLs the injector
writes today point at rustic.cli.rs / restic.net.

### 1.7 Markdown format for README_RESTORE — P2 ✅

**Current state:** `README_RESTORE.md` uses Markdown (headers, tables,
code blocks).  Viewed as raw text on a basic system, it's harder to
read than plain text.

**Fix:** Convert to `.txt` or keep both formats.

**Resolution:** `MetaVolumeBuilder._write_readme_txt()` writes a
plain-text `README_RESTORE.txt` alongside the Markdown version.
Uses `_strip_markdown()` to convert headings to UPPERCASE with
underlines, strip bold/italic/inline-code formatting, and convert
tables to aligned text.

Since rc14 (#1008) the META disc carries neither file: `START_HERE.txt`
covers them.

### 1.8 No disc labeling / estate planning guidance — P2 ✅

**Current state:** No documentation tells the owner to physically
label discs, maintain a paper manifest, or include a "letter to heirs"
in the disc binder.

**Fix:** Add `docs/ESTATE_PLANNING.md` with printable templates.

**Resolution:** Created `docs/ESTATE_PLANNING.md` with a printable
checklist, letter-to-heirs template, disc labeling conventions,
periodic verification schedule, and config examples.  Bundled on
the META disc automatically via `_DOC_ITEMS`.

---

## 2. Bundled Tools Architecture

These concerns relate to whether the META disc's bundled tools will
still function in 10, 25, or 50 years.

### 2.1 ELF binaries are architecture-locked — P0 ✅ (resolved)

**Current state:** Bundled `rustic`, `xorriso`, `python3` are Linux
x86_64 ELF binaries.  They will not run natively on ARM64, macOS, or
Windows.

**Mitigation:** x86_64 will remain runnable via emulation (QEMU,
Rosetta 2) for decades.  The installed base guarantees VM/emulation
support indefinitely.

**Fix:** Bundle a statically-linked musl `rustic` binary (`rustic-static`)
that eliminates glibc dependency entirely.  Add `--static-rustic` option
to the META disc builder.

### 2.2 glibc ABI dependency — P0 ✅ (resolved)

**Current state:** `bundler.py` explicitly does NOT bundle glibc family
libs (`libc.so`, `libpthread.so`, `ld-linux`, etc.).  The bundled
binaries depend on the host's glibc being ABI-compatible.  A future
Linux with a different libc or glibc major version will fail to load
them.

**Fix:** The static musl `rustic` binary (§2.1) eliminates this for
the critical-path tool.  xorriso dependency is being eliminated from
`restore.sh` (§2.4).

### 2.3 No tool version recording — P1 ✅ (resolved)

**Current state:** `volume_info.json` records `python_version` but not
`rustic` or `xorriso` versions.

**Fix:** Run `rustic --version`, `xorriso --version`, `dvdisaster
--version` during the META disc build.  Record in `volume_info.json`
under `tool_versions`.

### 2.4 xorriso dependency in restore.sh — P1 ✅ (resolved)

**Current state:** `restore.sh` calls `$XORRISO -indev "$iso" -osirrox
on -extract / "$dest"` to extract ISOs.  This is the ONLY use of
xorriso in the restore path.

**Fix:** Use kernel-native `mount -o loop,ro` (requires root) as
primary method, `7z x` as fallback, bundled `xorriso` as last resort.
ISO 9660 is kernel-native on every Linux — no userspace tool needed.

### 2.5 dvdisaster is abandoned — P2 ✅

**Current state:** Last release 2020.  RS03 ECC format is specific to
dvdisaster.  If ECC repair is needed in 50 years, the format would need
reverse-engineering unless the bundled binary still works.

**Fix:** Bundle the RS03 format documentation on the META disc.
Long-term: consider a pure-Python RS03 decoder.

**Resolution (FMT-02):** The abandonment risk is closed by three
concrete things, not just "docs written":

1. **Source pinned + bundled.** The exact dvdisaster 0.79.x source
   tarball is pinned by SHA-256 in `recovery/UPSTREAM.sha256`
   (`dvdisaster/src/`), fetched by `fetch_upstream.sh`, and bundled on
   every META disc under `tools/src/` (fail-loud if missing — see
   `MetaVolumeBuilder._bundle_dvdisaster_source`).  The code that
   defines the format now travels with the disc.
2. **Spec is definitive, not hand-wavy.** `docs/DVDISASTER_RS03_FORMAT.md`
   gives the byte-exact `EccHeader` table (every offset/width/endianness,
   transcribed from `dvdisaster.h`), the §4 image-layout and
   interleaving formulas (`CalcRS03Layout`/`RS03SectorIndex`), the
   correct GF(2^8) generator polynomial **0x187**, and a worked example
   verified against the real binary's `dvdisaster -t` output
   (`tests/integration/test_rs03_doc_conformance.py`).  It no longer
   punts to "consult the source code".
3. **In-house decoder (FMT-01).** The C89 `recovery/src/lcsas-ecc/`
   decoder, built against this spec, will be the durable repair path so
   a restore does not depend on the dvdisaster binary running.

A 2050 engineer holding a damaged disc, this spec, and the bundled
source can re-implement RS03 repair.  Bundled via
`_bundle_dvdisaster_source` (source) and `_DOC_ITEMS` (spec).

### 2.6 No restic format specification on disc — P0 ✅ (resolved)

**Current state:** The project treats pack files as opaque blobs,
delegating all format understanding to the `rustic` binary.  If rustic
can't run, there is no documentation on disc explaining the pack file
binary format, encryption scheme, or key derivation.

**Fix:** Create `docs/RESTIC_FORMAT_SPEC.md` documenting the repository
format (directory structure, key file JSON + scrypt KDF, AES-256-CTR
encryption, pack binary format, index JSON, snapshot JSON).  Bundle on
every META disc.  Long-term: implement a Python restore fallback (tier 3).

### 2.7 No Python restore fallback (tier 3) — P2 ✅

**Current state:** If both `rustic` and `rustic-static` fail to
execute, there is no way to decrypt and restore data without finding a
compatible binary.

**Fix:** Implement `src/lcsas/restore/restic_fallback.py` — a minimal
pure-Python implementation that can parse key files, derive the master
key (scrypt + AES-256-CTR), decrypt pack files, reconstruct files from
blobs.  Uses vendored pure-Python AES (no C extensions).  Long-term
effort (~500-1000 lines).

**Resolution:** Implemented `PurePythonRestorer` in
`src/lcsas/restore/restic_fallback.py` (~450 lines) with companion
`_aes_pure.py` (~220 lines).  Self-contained crypto stack: AES-256-CTR
(pure Python), Poly1305-AES MAC, scrypt (stdlib `hashlib.scrypt`),
SHA-256 (stdlib).  Supports key derivation, index parsing, snapshot
resolution, recursive tree traversal, file extraction, symlinks,
metadata restoration.  Optional zstd via `zstandard` package.  39 tests
including NIST AES vectors, RFC 8439 Poly1305 vector, and full
end-to-end restore of a synthetic repository.

---

## 3. Password Management

### 3.1 Password loss = total data loss — P0 (documented, not solvable)

**Current state:** Acknowledged in README.md: *"Your passwords are
the single point of total failure."*  But this warning is NOT on
any disc.

**Partial fix:** `START_HERE.txt` (§1.1) will include this warning and
hints about where the password is kept.

### 3.2 Multi-repository password confusion — P1 ✅ (resolved)

**Current state:** Different repositories may use different password
files.  The modern `restore.sh` prompts for one password per invocation
(re-run once per repository); the legacy `restore_legacy.sh` (retired in
#689) accepted a single key-file flag.  Neither maps passwords to repositories on disc.

**Fix:** `PASSWORD_INFO.txt` (§1.5) and enhance the entry-point scripts to
loop over repositories with per-repository passwords.

### 3.3 Config file not backed up to disc — P2 ✅

**Current state:** `config.toml` contains repository-to-password-file mappings
and archive configuration but is never written to any disc.

**Fix:** Include a sanitized config summary (without filesystem paths)
on each disc.

**Resolution:** `HolographicInjector.write_config_summary()` writes
`CONFIG_SUMMARY.txt` with media type, ECC redundancy, label prefix,
survivability fields, and repository names + key IDs.  Filesystem paths
are intentionally omitted (host-specific, useless on a standalone
disc).  Called from both orchestrator paths and the META disc
builder.

---

## 4. Media & Format Risks

### 4.1 ISO 9660 format — ✅ Low risk

ISO 9660 Level 3 with Rock Ridge + Joliet.  38-year-old standard,
universally supported.  Good choice.

**Multi-extent caveat (single files ≥ 4 GiB):** ISO 9660 Level 3
stores a file larger than 4 GiB − 2 KiB as multiple extents.
Windows' native CDFS driver (the `Mount-DiskImage` path behind
`restore.bat`) does not reassemble multi-extent files — the heir
sees a silently truncated file.  LCSAS closes this at the mastering
choke point: `iso/xorriso.py` raises `OversizeFileError` for any
file over the single-extent limit (both data volumes and the META disc), and
the bin-packer warns at plan time.  See
`recovery/docs/RESTORE_WINDOWS.txt` for the 7-Zip extraction
workaround on any pre-guard disc.

### 4.2 Filename compatibility — ✅ Low risk

Pack files named by pack ID (SHA-256, 64 lowercase hex chars).  Volume
labels use `[A-Z0-9_]`.  Both are valid on all OSes.

### 4.3 No media storage guidance on disc — P3 ✅

**Current state:** No guidance about storage conditions (cool,
dark, vertical orientation) on any disc or in the docs.

**Fix:** Add to `START_HERE.txt` or `DISC_CARE.txt`.

**Resolution:** `HolographicInjector.write_disc_care()` writes a
standalone `DISC_CARE.txt` covering handling, storage (vertical,
binder sleeves), environment (15–25 °C, 30–50 % RH, dark),
media longevity (M-DISC 1000+ yr, BD-R HTL 50–100 yr, DVD-R
10–50 yr), periodic verification schedule, and drive availability
advice.  Included on both data volumes and the META disc.

---

## 5. Single Points of Failure

| Failure Mode | Risk | Impact | Current Mitigation | Gap? |
|---|---|---|---|---|
| Password lost | Medium | Total loss | README advises backup | Storage hints not on disc |
| Family doesn't know discs exist | High | Total loss | None | No estate guidance |
| META disc lost | Low | Harder restore | Manual procedure in RESTORE_INSTRUCTIONS | Requires expertise |
| x86_64 obsolete | Low (50yr) | META disc ELF fails | None → static musl binary | In progress |
| glibc ABI break | Medium (50yr) | Dynamic ELF fails | None → static musl binary | In progress |
| Rustic project abandoned | Possible | Must find compatible tool | None → format spec on disc | In progress |
| Blu-ray drive unavailable | Medium | Can't read disc | None | No guidance |
| Wrong password for repository | Medium | Confusing error | None | No mapping on disc |
| Data disc bit-rot | Low (M-DISC) | Pack loss | RS03 ECC + SHA-256 | dvdisaster binary |

---

## 6. Implementation Status

| § | Concern | Priority | Status |
|---|---------|----------|--------|
| 1.1 | START_HERE.txt on every disc | P0 | ✅ Done |
| 1.2 | Archive description field | P0 | ✅ Done (config.archive_description) |
| 1.3 | Password storage hints on disc | P0 | ✅ Done (config.password_hints) |
| 1.4 | "Get a tech person" advice | P1 | ✅ Done (in START_HERE + RESTORE_INSTRUCTIONS) |
| 1.5 | Password-to-repository mapping (PASSWORD_INFO.txt) | P1 | ✅ Done |
| 1.6 | Fix placeholder URL | P1 | ✅ Done (removed placeholder) |
| 1.7 | README_RESTORE as plain text | P2 | ✅ Done |
| 1.8 | Estate planning guidance | P2 | ✅ Done |
| 2.1 | Static musl rustic binary | P0 | ✅ Builder support done (needs musl binary at burn time) |
| 2.2 | glibc ABI elimination | P0 | ✅ Via 2.1 |
| 2.3 | Tool version recording | P1 | ✅ Done (volume_info.json tool_versions) |
| 2.4 | Eliminate xorriso from restore.sh | P1 | ✅ Done (mount → 7z → xorriso cascade) |
| 2.5 | dvdisaster RS03 format docs | P2 | ✅ Done |
| 2.6 | Restic format spec on disc | P0 | ✅ Done (docs/RESTIC_FORMAT_SPEC.md) |
| 2.7 | Python restore fallback (tier 3) | P2 | ✅ Done |
| 3.1 | Password loss warning on disc | P0 | ✅ Done (via 1.1) |
| 3.2 | Multi-repository password mapping | P1 | ✅ Done (via 1.5) |
| 3.3 | Config backup to disc | P2 | ✅ Done |
| 4.3 | Media storage guidance | P3 | ✅ Done |
