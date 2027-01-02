# LCSAS — Roadmap & Shipped-Phases Summary

> Forward-looking roadmap plus a concise record of completed work.  For the
> living architecture reference see [`../architecture.md`](../architecture.md);
> for the cross-platform meta disc design (historical RFC) see
> [`../history/CROSS_PLATFORM_META_RFC.md`](../history/CROSS_PLATFORM_META_RFC.md).

LCSAS (Linux Cold Storage Archival Suite) orchestrates Rustic, Xorriso, and
DVDisaster to write deduplicated, encrypted data packs onto optical media
(BD-R, M-Disc). Core capabilities:

- **CDC-based infinite incrementalism** via Rustic (zero-cost renames/moves)
- **Per-repository encryption isolation** (each repository has its own keys; repositories share discs)
- **Disc catalogs** (complete SQLite catalog on every disc)
- **Multi-location tracking** (burn N copies of a volume, each disc tagged to a location)
- **Session-based multi-volume staging** (decouple ISO creation from burning)
- **DVDisaster RS03 ECC** (image-level error correction, always-on for production media)
- **3-tier recovery cascade** (in-house C `lcsas-restore` → pinned upstream
  `rustic-static` → the Python reader `python_reader.py`; tiers 1–2 are Python-free)
- **Shamir password split** (recorded K/N + SLIP-0039 split; `key_escrow` table, KEY-08)

The codebase has zero runtime pip dependencies (pure stdlib; `zstandard` is
optional for the tier-3 Python reader). The catalog's schema and its version
are in `src/lcsas/db/schema.py`.

---

## 1. Forward roadmap

Items below are deferred beyond the work already shipped and are listed
roughly in descending order of "addresses a real limitation owners have hit."

| Item | Status | Notes |
|---|---|---|
| **RISC-V meta disc target** | Blocked on upstream | `riscv64gc-*` has no upstream rustic / python-build-standalone artifact yet. Add when upstream ships. See [`../history/CROSS_PLATFORM_META_RFC.md`](../history/CROSS_PLATFORM_META_RFC.md) §6 Q1. |
| **Windows ARM64 (`aarch64-pc-windows-msvc`)** | Blocked on upstream | No upstream rustic artifact, so no native build. `restore.bat` runs the x86-64 programs on Windows 11 on ARM (not tested on real hardware). |
| **FreeBSD / OpenBSD targets** | Deferred | No upstream rustic artifact; different binary formats. |
| **Restore from a remote copy (S3)** | By hand now; in the restore scripts after v1.0.0 | The restic on the META disc reads the copy a backup job made: [`restore-from-the-remote-copy.md`](../guides/restore-from-the-remote-copy.md) and a printed card. Next: `restore.sh` and `restore.bat` offer it, for a missing disc or for no discs at all ([#1352](https://github.com/mikmorg/lcsas/issues/1352)). |
| **Writing to cloud storage (S3/rclone)** | Out of scope | The owner's backup job makes the remote copy ([`your-own-backup-job.md`](../guides/your-own-backup-job.md#a-remote-copy-of-the-mirror)); LCSAS does not. |
| **Multi-session optical writing** | Out of scope | Adds complexity; the current whole-disc model is simpler and sufficient. |
| **Dashboard / rich status TUI** | Out of scope | `lcsas status` and `verify --all` are sufficient for owner use. |
| **Email / webhook notifications** | Out of scope | External orchestration (cron, systemd timers) can handle this. |

---

## 2. Shipped phases (summary)

All planned phases through Phase 21.12 are complete. The detail tables below
are a historical record; the canonical behavior is the code + tests.

### Phases 1–20 — foundation, hardening, completeness

| Phase | Title | Status |
|---|---|---|
| 1 | Bug fixes & code cleanup | ✅ |
| 2 | Wire `scan` CLI command (extended `--no-prune-sync` in 16) | ✅ |
| 3 | Wire `restore plan` + `restore exec` | ✅ |
| 4 | Wire `verify` CLI | ✅ |
| 5 | Wire `consolidate` CLI | ✅ |
| 6 | Wire `burn-iso` CLI | ✅ |
| 7 | Snapshot persistence | ✅ |
| 8 | Prune synchronization (delivered as Phase 16) | ✅ |
| 9 | Verification tracking (delivered as Phases 12 + 14) | ✅ |
| 10 | Stage dry-run + config validation | ✅ |
| 11 | 50-year survivability hardening | ✅ |
| 12 | Schema v4 (locations, volume_copies, burn_sessions, volume_events) | ✅ |
| 13 | Orchestrator refactoring (session-based staging) | ✅ |
| 14 | Verification pipeline (`cmd_verify --all`, event emission) | ✅ |
| 15 | Resilient restore (`PackSource`, alternates, `collect_failures`) | ✅ |
| 16 | Prune sync (`detect_pruned()`, integrated into `cmd_scan()`) | ✅ |
| 17 | Two-level staging layout (`data/<prefix>/<hash>`) | ✅ |
| 18 | Pure-Python restore improvements (hardlink dedup, xattr) | ✅ |
| 19 | CLI & operational (locked_connection, repo remove, XDG db_path) | ✅ |
| 20 | Documentation refresh (architecture, security, plan) | ✅ |

Key Phase 12–20 design decisions retained for traceability:

- **Volume status transitions** (12.3): every change of a volume's status
  goes through `src/lcsas/db/lifecycle.py`
  ([ADR 0004](../adr/0004-status-changes-go-through-volume-lifecycle-events.md)):
  `STAGING → BURNING → BURNED → VERIFIED → DEPRECATED`, with steps back for
  a retry or a re-burn. `DESTROYED` is the status of a disc, not of a volume.
- **Per-volume pack integrity** (D6): tracked via `volume_events` rather than
  denormalizing `sha256` into `volume_packs`.
- **Remote verification** (S1): `lcsas verify --mark-verified` /
  `--mark-failed` support burning on machine A and verifying on machine B.
- **Backward-compatible restore** (A6): the executor retains a
  flat-then-two-level pack search so pre-Phase-17 discs remain readable.
- **Catalog merge** (S3): skipped — the disc-catalog design (the newest
  volume's discs hold the cumulative catalog) makes it unnecessary in practice.
- **LTO tape I/O** (O2): dropped; LTO support was removed. Media is optical-only.

### Post-Phase-20 cleanup wave

Follow-up PRs covered: location-event audit, `--config` flag honoring,
receipt-provenance persistence, unknown-`--location` rejection, ECC
verify-or-repair on mounted ISOs, LTO removal, test-media simplification,
`lcsas db export` removal (redundant with the disc catalog on every disc), recovery
cascade collapse from 5 tiers to 3, vestigial-flag removal (`--key-file`,
`--skip-ecc`), always-on ECC for production media, `cmd_burn_legacy` removal,
and a GitHub Actions test workflow exercising real rustic.

### Phase 21 — cross-platform meta disc (SHIPPED 2026-05-17)

Phases 21.1–21.12 delivered the full cross-platform meta disc. All three
recovery tiers now cover **all six approved targets**:

- `x86_64-unknown-linux-musl`
- `aarch64-unknown-linux-musl`
- `armv7-unknown-linux-gnueabihf`
- `aarch64-apple-darwin`
- `x86_64-apple-darwin`
- `x86_64-pc-windows-gnu`

Tier-1 (`lcsas-restore`) cross-compiles via `zig cc -target X-{musl,windows-gnu,macos}`
— notably the macOS targets need no Apple SDK because zig bundles enough
libSystem. See [`../history/CROSS_PLATFORM_META_RFC.md`](../history/CROSS_PLATFORM_META_RFC.md)
§6 Q6 for the full sequence. Phase 21 also added 90+ tests across
`cmd_consolidate`, the dispatcher, bundlers, and verify paths.

### Later format/recovery work (SHIPPED)

- **FMT-01 — in-house RS03 ECC (`lcsas-ecc`):** the RS03 error-correction
  encode/decode path is implemented in-house (C, alongside the vendored
  recovery toolchain) for the recovery-side path, rather than depending on the
  upstream dvdisaster binary. Validated against the real dvdisaster binary for
  interoperability.
- **KEY-08 — Shamir password split:** the `key_escrow` table records a Shamir
  split (K/N threshold + SLIP-0039 identifier); `lcsas-shares` performs the
  split/combine. The catalog (schema v13) includes this table.

---

## 3. Definition of done (per phase)

- [x] All new code has corresponding unit tests
- [x] All existing tests still pass (zero regressions)
- [x] `ruff check` passes
- [x] `mypy --strict` passes
- [x] Changes committed with a descriptive commit message
- [x] README / workflow docs updated when owner- or heir-facing behavior changes

---

## 4. Verification strategy

After each phase:

1. Full test suite green (`make test-all`).
2. New tests cover every changed function.
3. Integration tests exercise end-to-end flows (gated on rustic/xorriso/dvdisaster).
4. `ruff check src/ tests/` — no lint regressions; `mypy --strict` clean.
5. For burn/restore-affecting changes: a manual burn + verify + restore on
   real BD-R media (the hardware drill in
   `recovery/docs/PHYSICAL_DISC_VALIDATION.txt`).
