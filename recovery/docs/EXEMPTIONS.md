# Tier-1 Coverage Exemptions

This document is **the authoritative list** of every uncovered line
in `recovery/src/lcsas-restore/*.c`.  Every uncov line must appear
here; every line listed here must actually be uncovered.

The `make coverage-c` target enforces both invariants via
`recovery/scripts/exemptions_check.py` — see "Enforcement" below.

> This file is a **live contract**, not a status ledger: it is parsed
> and enforced on every coverage run, so it stays in place.  For the
> consolidated open-vs-resolved audit tracker see
> [`STATUS_LEDGER.md`](STATUS_LEDGER.md); for the audit-gate mechanism
> see [`AUDIT.md`](AUDIT.md).

> **Scope note (KEY-06).** The line-by-line FENCE contract below and its
> enforcement script cover `src/lcsas-restore/*.c` only.  The
> `src/lcsas-keyshare/` combiner is *also* in the coverage-c gcovr report
> (added in KEY-06) and under the fuzz + sanitize gates.  It is not
> line-pinned, by decision (#488): its contract is the narrative posture in
> the "lcsas-shares (SLIP-0039 combiner)" section at the end of this file.

## Categories

- `INTRACTABLE` — cannot be tested without infrastructure beyond the
  current harness (signal injection, cryptographic break, etc.).
- `DEFENSIVE` — defensive code path provably unreachable given upstream
  invariants, kept for safety/readability.
- `DEFERRED` — TRACTABLE but cost > value (1M-file fixtures, etc.) and
  documented for a future contributor.
- `VOLATILE` — environment/order-dependent: legitimately covered on some
  hosts and uncovered on others (e.g. a branch whose coverage depends on
  filesystem `readdir` ordering). Stays documented so an uncovered one still
  satisfies the "every uncov line must be listed" rule, but is excluded from
  the "exempted-but-covered → remove it" drift rule (which would otherwise
  fail on whichever host happens to cover it).

## Enforcement

`recovery/scripts/exemptions_check.py` is invoked at the end of
`make coverage-c`.  It parses the `## Exemptions table` section below
and the live `build/coverage.json` and **fails** if:

1. An uncov line is NOT listed in the table (someone added uncovered
   code without updating the doc → either add a test or document why).
2. An entry IN the table is now covered (someone closed a gap and
   forgot to remove the entry → bring the doc back into sync).

This makes the doc a real contract.  Without it, the doc drifts the
moment anyone touches the tier-1 binary.

## Exemptions table

The block between the FENCE markers is parsed by the enforcement
script.  Each row is `file:line  CATEGORY  short-rationale`.
Order: by file, then by line number.  Comments and blank lines are
permitted (ignored by the parser).

<!-- EXEMPTIONS-FENCE-BEGIN -->
```
# catalog.c
catalog.c:171   INTRACTABLE   lcsas_catalog_check (#788): sqlite3_prepare_v2 of PRAGMA quick_check fails only on malloc inside SQLite (fault-inject cannot reach)

# disc_locator.c
disc_locator.c:1478  DEFENSIVE   drain_walk path-too-long defensive continue (prefix_dir overflow)
disc_locator.c:1480  DEFENSIVE   "
disc_locator.c:1487  DEFENSIVE   drain_walk path-too-long defensive continue (cache_prefix overflow)
disc_locator.c:1489  DEFENSIVE   "
disc_locator.c:1500  DEFENSIVE   drain_walk path-too-long defensive continue (src path overflow)
disc_locator.c:1502  DEFENSIVE   "
disc_locator.c:1507  DEFENSIVE   drain_walk path-too-long defensive continue (dst path overflow)
disc_locator.c:1509  DEFENSIVE   "
disc_locator.c:1675   VOLATILE   drain_disc no-room warn (lcsas_drain_fits, #634); covered via the gated tmpfs harness (LCSAS_TEST_FULL_FS_DIR, test_restore_space_preflight.py) or on hosts whose cache fs lacks room for a test disc plus the margin [FMA-09]
disc_locator.c:1676   VOLATILE   "
disc_locator.c:1684   VOLATILE   "
disc_locator.c:1685   VOLATILE   "
disc_locator.c:1687   VOLATILE   "  (#786: the disc that did not fit is remembered)
disc_locator.c:1688   VOLATILE   "

# lcsas_io.c
lcsas_io.c:32   INTRACTABLE   EINTR retry in lcsas_pread_exact read loop; needs racy signal injection
lcsas_io.c:33   INTRACTABLE   "
lcsas_io.c:40   INTRACTABLE   lcsas_pread_exact unexpected-EOF EIO branch (#222 disc-disconnect classifier); needs a source that returns 0 mid-read - integration-only
lcsas_io.c:41   INTRACTABLE   "

# main.c
main.c:837   INTRACTABLE   main lcsas_mkdir_p ENOSPC/EDQUOT classifier on the --restore-folder path; needs filesystem-full tmpfs (integration-only)
main.c:841   INTRACTABLE   "  (exit 74)
main.c:875   INTRACTABLE   main exit 74 after the tree walk stopped on a full target (LCSAS_TREE_DISK_FULL); needs a filesystem-full target - integration-only (test_tier1_target_full.py)
main.c:881   INTRACTABLE   "
main.c:882   INTRACTABLE   "
main.c:909   INTRACTABLE   main 'tree restore failed' (exit 1): since #1187 a target error or a pack read failure is listed (exit 4), so only an internal failure in the tree walk (out of memory) reaches it, and no end-to-end test of the binary runs out of memory there
main.c:910   INTRACTABLE   "

# poly1305.c
poly1305.c:146   INTRACTABLE   Final-clamp non-underflow branch: fires when h >= 2^130-5 after accumulation; ~5/2^130 for random messages; requires a chosen-message attack on the MAC accumulator
poly1305.c:147   INTRACTABLE   "
poly1305.c:148   INTRACTABLE   "
poly1305.c:149   INTRACTABLE   "
poly1305.c:150   INTRACTABLE   "

# repo.c
repo.c:267   DEFERRED   key count exceeded sanity limit guard; needs >1M key files
repo.c:268   DEFERRED   "
repo.c:269   DEFERRED   "
repo.c:290   VOLATILE   keys-dir name-sort swap body; runs only when readdir returns the fixture's key files out of order, which varies with the filesystem's directory-hash seed (one CI runner covers it, another doesn't) - env-dependent, allowed either way
repo.c:291   VOLATILE   "
repo.c:292   VOLATILE   "
repo.c:421   DEFENSIVE     blob_id_qsort_cmp offset tie-break (#1241): needs one pack whose index lists the same blob twice, which rustic never writes; kept so the order is fixed whatever qsort does
repo.c:526   DEFENSIVE   strip_v2_prefix 0-byte-plaintext return; decrypt rejects <33B input so pt_len>=1 always -> provably unreachable
repo.c:527   DEFENSIVE   "
repo.c:528   DEFENSIVE   "
repo.c:765   DEFERRED   index count exceeded sanity limit guard; needs >1M index files
repo.c:766   DEFERRED   "
repo.c:767   DEFERRED   "
repo.c:1031   VOLATILE   snapshot_source malloc fail (#1191): only the fault-inject sweep (coverage-c step 3c) can fail this allocation, and whether its N lands here depends on the allocation count of the test binaries
repo.c:1215   VOLATILE   lcsas_repo_load_snapshots out of memory for a snapshot's source or the list (#1191); same fault-inject dependence as 1023
repo.c:1216   VOLATILE   "
repo.c:1217   VOLATILE   "
repo.c:1521   INTRACTABLE   read_blob pread() disc-disconnect EIO/ENXIO classifier; the fstat guard passed, so pread fails only on a real media error / shrink race - hardware/race only
repo.c:1522   INTRACTABLE   "
repo.c:1523   INTRACTABLE   "
repo.c:1524   INTRACTABLE   "
repo.c:1527   INTRACTABLE   "  (with --verbose, by hand only)
repo.c:1528   INTRACTABLE   "
repo.c:1529   INTRACTABLE   "
repo.c:1531   INTRACTABLE   read_blob pread generic-errno else-branch + shared exit; needs a non-classified errno from pread (hardware/race)
repo.c:1534   INTRACTABLE   "
repo.c:1536   INTRACTABLE   "  (#909: the exit now returns LCSAS_REPO_ERR_UNREADABLE)

# tree.c
tree.c:276   VOLATILE   nr_report_item row malloc fail (#783): only the fault-inject sweep (coverage-c step 3c) can fail this allocation, and whether its N lands here depends on the allocation count of the test binaries
tree.c:277   VOLATILE   "
tree.c:278   VOLATILE   "
tree.c:288   VOLATILE   nr_report_item rows realloc fail (#783); same fault-inject dependence as 235
tree.c:289   VOLATILE   "
tree.c:290   VOLATILE   "
tree.c:570   DEFENSIVE   decode_node_time decode-string fail (lcsas_json_decode_string<0); fixture mtime fields are always well-formed
tree.c:620   INTRACTABLE   write_blob_sparse lseek fail on the sparse-hole seek; SEEK_CUR on a writable regular fd cannot fail without syscall injection
tree.c:624   INTRACTABLE   write_blob_sparse write_exact fail on a short (<4 KiB) zero run; same syscall-injection need as 537 (the branch itself is now covered)
tree.c:652   INTRACTABLE   apply_node_ownership body; guarded by geteuid()!=0 early-return - only reachable when the test process runs as root, which coverage-c never does
tree.c:653   INTRACTABLE   "
tree.c:654   INTRACTABLE   "
tree.c:655   INTRACTABLE   "
tree.c:657   INTRACTABLE   "
tree.c:658   INTRACTABLE   "
tree.c:660   INTRACTABLE   "
tree.c:665   INTRACTABLE   apply_node_ownership lchown wrapper; only reachable when running as root with valid uid/gid fields
tree.c:1324   INTRACTABLE   restore_file_node ENOSPC/EDQUOT branch when lcsas_create_file fails (#221); needs a filesystem-full target - integration-only (test_tier1_target_full.py).  The create failure itself is covered (#909: test_tier1_unit.py, an unwritable target)
tree.c:1328   INTRACTABLE   "  (LCSAS_TREE_DISK_FULL, exit 74)
tree.c:1329   INTRACTABLE   "
tree.c:1407   INTRACTABLE   restore_file_node ENOSPC/EDQUOT classifier on write fail mid-content (#221); same constraint as 1010 (the write failure itself is covered: EFBIG, #1059)
tree.c:1408   INTRACTABLE   "
tree.c:1415   INTRACTABLE   "  (LCSAS_TREE_DISK_FULL, exit 74)
tree.c:1416   INTRACTABLE   "
tree.c:1459   INTRACTABLE   restore_file_node ENOSPC/EDQUOT from the ftruncate that sets a file's size after a tail of zeros (#1060); needs a filesystem-full target.  The ftruncate failure itself is covered (EFBIG via RLIMIT_FSIZE)
tree.c:1463   INTRACTABLE   "  (LCSAS_TREE_DISK_FULL, exit 74)
tree.c:1464   INTRACTABLE   "
tree.c:1643   DEFENSIVE   decode_link_target: the second lcsas_b64_decode over the same input returns a length other than the sizing pass's; the decoder is deterministic
tree.c:2086   INTRACTABLE   tree_restore_recurse 'file restore failed (strerror)': since #1187 a target error or a pack read failure is listed, so only an internal failure (out of memory) reaches it; the fault-inject sweep does not reach it with errno set
tree.c:2099   INTRACTABLE   tree_restore_recurse ENOSPC/EDQUOT classifier on mkdir_p fail (#221); a non-ENOSPC mkdir failure is tested, the fs-full branch is integration-only
tree.c:2103   INTRACTABLE   "  (LCSAS_TREE_DISK_FULL, exit 74)
tree.c:2104   INTRACTABLE   "
tree.c:2204   INTRACTABLE   tree_restore_recurse ENOSPC/EDQUOT classifier on symlink() fail (#221); needs a filesystem-full target - integration-only
tree.c:2208   INTRACTABLE   "  (LCSAS_TREE_DISK_FULL, exit 74)
tree.c:2209   INTRACTABLE   "
tree.c:2220   INTRACTABLE   symlink() EPERM/EOPNOTSUPP/ENOSYS: link listed as not restored (#224/#783); needs a non-POSIX (FAT32/exFAT/SMB) target - integration-only (test_tier1_fat32_target.py)
tree.c:2347   INTRACTABLE   write_failures_file write fail after a successful open (#783); needs a filesystem-full target - integration-only
tree.c:2353   INTRACTABLE   "
tree.c:2358   INTRACTABLE   "
tree.c:2359   INTRACTABLE   "
tree.c:2360   INTRACTABLE   "
tree.c:2361   INTRACTABLE   "
tree.c:2408   INTRACTABLE   lcsas_tree_restore summary for links the target cannot hold (#783); same constraint as 1634
tree.c:2431   VOLATILE   lcsas_tree_restore rows-lost summary (#783); reached only when 248/260 are, by the fault-inject sweep
```<!-- EXEMPTIONS-FENCE-END -->

## Path forward

The categories above are honest about *why* each line is uncovered:

- **`DEFERRED`** entries are TRACTABLE but cost more than they are worth.
  Since #488 the only ones left are the two `repo.c` sanity limits (more
  than 1M key files, more than 1M index files): reaching them needs a
  million-entry fixture, and that stays deferred by design.  Every
  cheaply-testable row has been converted: **#401** turned 50 of them into
  real tests (ba3a93d), and #488 the last eleven `disc_locator.c` rows
  (`test_disc_locator.c`: the catalog-copy fallback, the path-too-long warn,
  the three print_prompt catalog branches, and the cwd-under-meta chdir).
  The C unit harness controls the master key (`test_repo.c enc_write`) and
  the blob metadata (`lcsas_blob_loc`), so a decrypt-MAC-fail /
  hash-mismatch / corrupt-zstd input is crafted by corrupting a valid blob:
  **no cryptographic primitive is broken** (the earlier "AEAD prevents
  crafting" framing was wrong; #383).
- **`INTRACTABLE`** entries genuinely need infrastructure beyond the unit
  harness: the fault-tolerant gcov runtime cannot reach some `malloc`-failure
  branches (`repo.c blob_index_push`); `EINTR` retries in `lcsas_io.c` need
  racy signal injection; the `poly1305` final-clamp needs a chosen-message
  attack; the ENOSPC/EDQUOT and disc-disconnect classifiers need a
  filesystem-full or hardware-eject target (exercised only by the
  integration-tier tests, not `coverage-c`).
- **`DEFENSIVE`** entries are provably unreachable given upstream invariants
  (kept as guards); **`VOLATILE`** entries are environment/order-dependent
  (`readdir` order, free-space) and covered on some hosts, uncovered on others.

Reducing the `INTRACTABLE` set further would need a fault-tolerant gcov runtime
patch (malloc-failure branches), an EINTR-injection wrapper (`lcsas_io.c`), or
running the integration-tier filesystem/disc-fault fixtures inside `coverage-c`.

## lcsas-shares (SLIP-0039 combiner)

The combiner `lcsas-shares` (source: `recovery/src/lcsas-keyshare/`)
recovers an LCSAS repository password from SLIP-0039 mnemonic shares
with no python3 dependency.  It
parses untrusted, heir-typed text (mnemonics and whole printed share-card
files) on the 50-year critical path, so KEY-06 brought it under the same
tier-1 gates as `lcsas-restore`:

- **Coverage** — `make coverage-c` now passes a second
  `--filter 'src/lcsas-keyshare/.*'` to gcovr, so `slip39.c` and `main.c`
  appear in `build/coverage.json` / the HTML report.
  `tests/recovery_hardening/test_tier1_coverage_baseline.py` asserts both
  files stay in the report, guarding against the filter silently
  regressing.
- **Fuzzing** — `fuzz/fuzz_slip39_mnemonic.c` exercises
  `lcsas_keyshare_extract`, `lcsas_keyshare_check_share`, and
  `lcsas_keyshare_recover_password` (passphrase matrix).  Run via
  `make -C recovery fuzz-keyshare-smoke` and included in the `fuzz-smoke`
  aggregate, so `make audit-gate` (and audit-gate CI) covers it.  Seed
  corpus: the 45 official SLIP-0039 vectors + real printed card files.
- **Sanitize** — `test_keyshare` is in `TEST_BINS`, so the `make
  -C recovery sanitize` ASan/UBSan/LSan run already builds and runs it
  (it formalises the one-off ASan check noted in PLAN.md C5.3).
- **CI trigger** — `.github/workflows/audit-gate.yml` runs on every
  pull_request (unfiltered since #412); its `changes` job counts
  `recovery/src/**`, which holds `recovery/src/lcsas-keyshare/`, as
  gate-relevant, so a PR touching only combiner source runs the gate.
  The push trigger (master only since #843) has the same `recovery/src/**`
  path filter.

Coverage notes (NOT FENCE-enforced — narrative only):

- `wordlist.c` is pure data (the 1024-word const table); gcov reports it
  as zero executable lines, so it neither needs an exclusion nor drags the
  line percentage.
- `slip39.c` carries the algorithm; its uncovered lines are the same class
  of cryptographic-failure / malloc-failure branches that the
  `lcsas-restore` table marks INTRACTABLE (a share set that decrypts but
  fails the integrity digest cannot be crafted without breaking the
  primitive).
- `main.c` is the CLI shell.  coverage-c drives it (Step 3d: real cards
  via `lcsas password split` for the success path, plus usage/error
  invocations); the binding correctness proof is the integration test
  `tests/integration/test_keyshare_binary_cards.py`, which subprocesses
  the *committed* binary against real card artifacts.  A source-only
  checkout without python3 skips Step 3d cleanly (non-fatal), so main.c
  may read low there — that is environment-dependent, not a regression.

These files are deliberately not line-pinned in the FENCE block, and that
is a decision, not a backlog item (#488).  The combiner is small and
self-contained, fuzzed (`fuzz_slip39_mnemonic`) and sanitized, and its
correctness proof is the byte-exact integration test against real cards
(`tests/integration/test_keyshare_binary_cards.py`).  Widening
`exemptions_check.py` to a second directory would add upkeep without
guarding anything those don't.  The gates above (fuzz + sanitize + CI
trigger + the baseline presence check) are the contract for the combiner.
