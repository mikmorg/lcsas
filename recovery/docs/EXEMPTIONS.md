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
disc_locator.c:1439  DEFENSIVE   drain_walk path-too-long defensive continue (prefix_dir overflow)
disc_locator.c:1441  DEFENSIVE   "
disc_locator.c:1448  DEFENSIVE   drain_walk path-too-long defensive continue (cache_prefix overflow)
disc_locator.c:1450  DEFENSIVE   "
disc_locator.c:1461  DEFENSIVE   drain_walk path-too-long defensive continue (src path overflow)
disc_locator.c:1463  DEFENSIVE   "
disc_locator.c:1468  DEFENSIVE   drain_walk path-too-long defensive continue (dst path overflow)
disc_locator.c:1470  DEFENSIVE   "
disc_locator.c:1603   VOLATILE   drain_disc no-room warn (lcsas_drain_fits, #634); covered via the gated tmpfs harness (LCSAS_TEST_FULL_FS_DIR, test_restore_space_preflight.py) or on hosts whose cache fs lacks room for a test disc plus the margin [FMA-09]
disc_locator.c:1604   VOLATILE   "
disc_locator.c:1612   VOLATILE   "
disc_locator.c:1613   VOLATILE   "
disc_locator.c:1615   VOLATILE   "  (#786: the disc that did not fit is remembered)
disc_locator.c:1616   VOLATILE   "

# lcsas_io.c
lcsas_io.c:30   INTRACTABLE   EINTR retry in lcsas_pread_exact read loop; needs racy signal injection
lcsas_io.c:31   INTRACTABLE   "
lcsas_io.c:38   INTRACTABLE   lcsas_pread_exact unexpected-EOF EIO branch (#222 disc-disconnect classifier); needs a source that returns 0 mid-read - integration-only
lcsas_io.c:39   INTRACTABLE   "

# main.c
main.c:704   INTRACTABLE   main lcsas_mkdir_p ENOSPC/EDQUOT classifier on the --restore-folder path; needs filesystem-full tmpfs (integration-only)
main.c:708   INTRACTABLE   "  (exit 74)
main.c:742   INTRACTABLE   main exit 74 after the tree walk stopped on a full target (LCSAS_TREE_DISK_FULL); needs a filesystem-full target - integration-only (test_tier1_target_full.py)
main.c:748   INTRACTABLE   "
main.c:749   INTRACTABLE   "
main.c:771   INTRACTABLE   main 'tree restore failed' (exit 1): since #1187 a target error or a pack read failure is listed (exit 4), so only an internal failure in the tree walk (out of memory) reaches it, and no end-to-end test of the binary runs out of memory there
main.c:772   INTRACTABLE   "

# poly1305.c
poly1305.c:146   INTRACTABLE   Final-clamp non-underflow branch: fires when h >= 2^130-5 after accumulation; ~5/2^130 for random messages; requires a chosen-message attack on the MAC accumulator
poly1305.c:147   INTRACTABLE   "
poly1305.c:148   INTRACTABLE   "
poly1305.c:149   INTRACTABLE   "
poly1305.c:150   INTRACTABLE   "

# repo.c
repo.c:260   DEFERRED   key count exceeded sanity limit guard; needs >1M key files
repo.c:261   DEFERRED   "
repo.c:262   DEFERRED   "
repo.c:283   VOLATILE   keys-dir name-sort swap body; runs only when readdir returns the fixture's key files out of order, which varies with the filesystem's directory-hash seed (one CI runner covers it, another doesn't) - env-dependent, allowed either way
repo.c:284   VOLATILE   "
repo.c:285   VOLATILE   "
repo.c:414   DEFENSIVE     blob_id_qsort_cmp offset tie-break (#1241): needs one pack whose index lists the same blob twice, which rustic never writes; kept so the order is fixed whatever qsort does
repo.c:519   DEFENSIVE   strip_v2_prefix 0-byte-plaintext return; decrypt rejects <33B input so pt_len>=1 always -> provably unreachable
repo.c:520   DEFENSIVE   "
repo.c:521   DEFENSIVE   "
repo.c:757   DEFERRED   index count exceeded sanity limit guard; needs >1M index files
repo.c:758   DEFERRED   "
repo.c:759   DEFERRED   "
repo.c:1023   VOLATILE   snapshot_source malloc fail (#1191): only the fault-inject sweep (coverage-c step 3c) can fail this allocation, and whether its N lands here depends on the allocation count of the test binaries
repo.c:1207   VOLATILE   lcsas_repo_load_snapshots out of memory for a snapshot's source or the list (#1191); same fault-inject dependence as 1023
repo.c:1208   VOLATILE   "
repo.c:1209   VOLATILE   "
repo.c:1504   INTRACTABLE   read_blob pread() disc-disconnect EIO/ENXIO classifier; the fstat guard passed, so pread fails only on a real media error / shrink race - hardware/race only
repo.c:1505   INTRACTABLE   "
repo.c:1506   INTRACTABLE   "
repo.c:1507   INTRACTABLE   "
repo.c:1511   INTRACTABLE   "
repo.c:1512   INTRACTABLE   "
repo.c:1515   INTRACTABLE   read_blob pread generic-errno else-branch + shared exit; needs a non-classified errno from pread (hardware/race)
repo.c:1518   INTRACTABLE   "
repo.c:1520   INTRACTABLE   "  (#909: the exit now returns LCSAS_REPO_ERR_UNREADABLE)

# tree.c
tree.c:266   VOLATILE   nr_report_item row malloc fail (#783): only the fault-inject sweep (coverage-c step 3c) can fail this allocation, and whether its N lands here depends on the allocation count of the test binaries
tree.c:267   VOLATILE   "
tree.c:268   VOLATILE   "
tree.c:278   VOLATILE   nr_report_item rows realloc fail (#783); same fault-inject dependence as 235
tree.c:279   VOLATILE   "
tree.c:280   VOLATILE   "
tree.c:547   DEFENSIVE   decode_node_time decode-string fail (lcsas_json_decode_string<0); fixture mtime fields are always well-formed
tree.c:597   INTRACTABLE   write_blob_sparse lseek fail on the sparse-hole seek; SEEK_CUR on a writable regular fd cannot fail without syscall injection
tree.c:601   INTRACTABLE   write_blob_sparse write_exact fail on a short (<4 KiB) zero run; same syscall-injection need as 537 (the branch itself is now covered)
tree.c:629   INTRACTABLE   apply_node_ownership body; guarded by geteuid()!=0 early-return - only reachable when the test process runs as root, which coverage-c never does
tree.c:630   INTRACTABLE   "
tree.c:631   INTRACTABLE   "
tree.c:632   INTRACTABLE   "
tree.c:634   INTRACTABLE   "
tree.c:635   INTRACTABLE   "
tree.c:637   INTRACTABLE   "
tree.c:642   INTRACTABLE   apply_node_ownership lchown wrapper; only reachable when running as root with valid uid/gid fields
tree.c:1249   INTRACTABLE   restore_file_node ENOSPC/EDQUOT branch when lcsas_create_file fails (#221); needs a filesystem-full target - integration-only (test_tier1_target_full.py).  The create failure itself is covered (#909: test_tier1_unit.py, an unwritable target)
tree.c:1253   INTRACTABLE   "  (LCSAS_TREE_DISK_FULL, exit 74)
tree.c:1254   INTRACTABLE   "
tree.c:1332   INTRACTABLE   restore_file_node ENOSPC/EDQUOT classifier on write fail mid-content (#221); same constraint as 1010 (the write failure itself is covered: EFBIG, #1059)
tree.c:1333   INTRACTABLE   "
tree.c:1340   INTRACTABLE   "  (LCSAS_TREE_DISK_FULL, exit 74)
tree.c:1341   INTRACTABLE   "
tree.c:1390   INTRACTABLE   restore_file_node ENOSPC/EDQUOT from the ftruncate that sets a file's size after a tail of zeros (#1060); needs a filesystem-full target.  The ftruncate failure itself is covered (EFBIG via RLIMIT_FSIZE)
tree.c:1394   INTRACTABLE   "  (LCSAS_TREE_DISK_FULL, exit 74)
tree.c:1395   INTRACTABLE   "
tree.c:1576   DEFENSIVE   decode_link_target: the second lcsas_b64_decode over the same input returns a length other than the sizing pass's; the decoder is deterministic
tree.c:2016   INTRACTABLE   tree_restore_recurse 'file restore failed (strerror)': since #1187 a target error or a pack read failure is listed, so only an internal failure (out of memory) reaches it; the fault-inject sweep does not reach it with errno set
tree.c:2029   INTRACTABLE   tree_restore_recurse ENOSPC/EDQUOT classifier on mkdir_p fail (#221); a non-ENOSPC mkdir failure is tested, the fs-full branch is integration-only
tree.c:2033   INTRACTABLE   "  (LCSAS_TREE_DISK_FULL, exit 74)
tree.c:2034   INTRACTABLE   "
tree.c:2134   INTRACTABLE   tree_restore_recurse ENOSPC/EDQUOT classifier on symlink() fail (#221); needs a filesystem-full target - integration-only
tree.c:2138   INTRACTABLE   "  (LCSAS_TREE_DISK_FULL, exit 74)
tree.c:2139   INTRACTABLE   "
tree.c:2150   INTRACTABLE   symlink() EPERM/EOPNOTSUPP/ENOSYS: link listed as not restored (#224/#783); needs a non-POSIX (FAT32/exFAT/SMB) target - integration-only (test_tier1_fat32_target.py)
tree.c:2277   INTRACTABLE   write_failures_file write fail after a successful open (#783); needs a filesystem-full target - integration-only
tree.c:2283   INTRACTABLE   "
tree.c:2288   INTRACTABLE   "
tree.c:2289   INTRACTABLE   "
tree.c:2290   INTRACTABLE   "
tree.c:2291   INTRACTABLE   "
tree.c:2338   INTRACTABLE   lcsas_tree_restore summary for links the target cannot hold (#783); same constraint as 1634
tree.c:2361   VOLATILE   lcsas_tree_restore rows-lost summary (#783); reached only when 248/260 are, by the fault-inject sweep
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
