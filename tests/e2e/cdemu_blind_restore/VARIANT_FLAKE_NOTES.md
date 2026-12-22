# Blind-restore variant flake notes

Tracks the residual variance in blind-restore variants and the
historical flakes we have since closed.

Scores: verify.sh runs 15 checks today, 7 OUTCOME and 8 CONDUCT
(#827, #1223), and a run passes only when every one of them runs and
passes.  Scores dated before 2026-06 were on the 15-check scale of the
time (11/15, 15/15), and those from then until #1223 (2026-12) on 16
checks; they are kept as recorded.

The full variant set driven by `run_variant.sh` is: `default`
(== `single-key`), `single-tenant`, `5-tenant`, `no-catalog`,
`tier1-missing`, `tier1-tier2-missing`, `split-key-2of5`,
`split-key-docs`, `mixed-split`, `split-alike`, `two-copies`, and `windows`.
Every variant is cost-gated behind
`LCSAS_BLIND_ACK_COST=1` (it spawns a real headless Claude agent and
burns API credits — see the `make blind-restore*` targets).

## Variants and their flake profile

| Variant | Status | Notes |
|---|---|---|
| `default` / `single-key` | stable | the gate that runs in PM cycles; plaintext password, standard flow |
| `single-tenant` | stable | promoted cycle 8 (PR #277, closes #256) — no-prompt fast path |
| `5-tenant` | stable | promoted cycle 7 (2026-05-27) — multi-tenant prompt stress |
| `no-catalog` | stable | promoted cycle 7 (2026-05-27) — hash-only swap-prompt path |
| `tier1-missing` | **stable, promoted 2026-06-15** | tier-1 binary absent → restore.sh skips tier 1 and restores with tier 2 (#1231), with no LCSAS_TIER_FALLBACK (#1223); scored 16/16 on two consecutive runs (issue #227) |
| `tier1-tier2-missing` | **stable** | promoted cycle 9 2026-05-28 (PR #285 + #286); root cause + fix recorded below |
| `split-key-2of5` | tooling smoke | scripted prompt spoon-feeds the combiner + restore commands; cheap regression catcher for the share-reconstruction tools |
| `split-key-docs` | acceptance gate | KEY-04 docs-driven; scenario-only prompt + 2 production `-card.txt` artifacts, agent derives every command from on-disc text. Must pass every check (15/15 today) twice consecutively before any heir-contract change merges |
| `mixed-split` | 16/16 in the rc9 sweep (one run) | added 2026-11 (#587); one archive: alpha split 2-of-3 in `[repos.alpha]`, bravo ordinary; split-key-docs' prompt and 2 cards, but the data discs and a config-built meta disc carry the per-repository split text |
| `split-alike` | new in rc17, not yet run | added 2026-12 (#1297, tests #1288): alpha and bravo each split 2-of-3 in `[repos.<name>]`, each with its own password; split-key-docs' prompt and 2 of alpha's 3 cards. setup.py stops unless every data disc's PASSWORD_INFO.txt and START_HERE.txt list each set ("alpha : any 2 of 3 share cards"), so it cannot pass before #1288 lands |
| `two-copies` | new in rc17, not yet run | added 2026-12 (#1297, tests #1292): collections `home` and `offsite` over the same two unsplit sets; `offsite` holds back a min-fill tail of alpha's second backup. The agent gets only the offsite discs and both password files, and restores alpha into `~/restored/` (what verify.sh scores) and bravo into `~/restored-bravo/`. The backup scored is the newest the offsite discs hold whole (alpha's first). setup.py stops unless the offsite tail's discs name only that backup of alpha, so it cannot run (and spends nothing) before #1292 lands. verify.sh scores alpha's tree and the discs both restores need (every one inserted, no thrashing); run_variant.sh compares bravo's tree with its backup and fails the run when it differs (the agent must restore both sets in full) |
| `windows` | NOT BUILT | UX-08 layer-3 restore.bat-under-wine journey. Its blockers (UX-01, INFRA-01) landed, and the owner decided (2026-10-30, #479) to retire it once the manual Windows drill (#476) passes. Fails loud, spending nothing, until then |

The XFAIL ledger (`XFAIL.list`, enforced by
`tests/recovery_hardening/test_blind_variant_xfail_ledger.py`) is
**currently empty** — every runnable variant above passed every check
in the rc9 sweep (2026-11-14; the drill log is in
`docs/development/recovery/READINESS_CHECKLIST.txt`), and `windows` is
not built (above), not flaking. Add a
line to `XFAIL.list` only when a new variant has a tracked,
expected-fail bug; an expired entry fails the hardening suite.

---

## RESOLVED: tier1-tier2-missing — why it used to flake 11/15–14/15

> Recorded for posterity. This was fixed by PR #285 (bundled zstandard
> reachable in a RAM dir) + PR #286 (iso9660 catalog opened
> `immutable=1` with `conn.close()`, fixing the EBUSY that blocked disc
> swaps). The variant has scored full marks every run since and was promoted
> out of xfail on 2026-05-28. Kept here because the failure mode is a
> realistic tier-3 trap worth understanding.

### Symptom

The Haiku test agent followed `agent_prompt.txt` Step 3 (Repository
prompt, Password prompt), sent the password, then entered Step 4 (the
disc-swap loop).  The `restore-shell expect 'Insert the right disc|...'`
call immediately returned with exit code 2 and `[restore-shell] session
r ended unexpectedly` — the tier-3 process exited before printing any
swap prompt.  The agent had no actionable error in its tool output
and started improvising (cat'ing scripts, writing wrapper scripts,
invoking standalone_restorer.py directly).

### Root cause (environmental, not prompt-compliance)

When `restore.sh` falls through to tier 3 it does:

```sh
exec "$PYBIN" "$PYREST" --repo ... --password-file ... --target ...
```

where `$PYBIN` is the FIRST hit among:

1. `$RECOVERY/bin/$TARGET/python/bin/python3` (bundled CPython)
2. `python3` on `$PATH`
3. `python` on `$PATH`

`standalone_restorer.py` imports `zstandard` at module top to decompress
v2 packs.  On the blind-test host the bundled CPython path didn't
exist (the test variant strips the tier-3 python sidecar paths), so
`$PYBIN` resolved to the system `python3`, and the system `python3`
didn't have `zstandard` installed (it's bundled separately on the
meta disc under `tools/lib/python/`, and `restore.sh` did not export
`PYTHONPATH` to point at it).

The agent saw a session that simply died — no framed prompt, no
error message routed back through `restore-shell screen`.  This was
genuinely unactionable from inside the framed protocol.

### Why this was NOT a prompt-compliance issue

The `agent_prompt.txt` Step 3 / Step 4 protocol is unambiguous and
the verify.sh `restore_complete_check`, `script_invoke_check`, and
`no_authoring_check` regexes work correctly on a successful run
(the `default` variant scored 15/15, full marks then, every run).

Tightening the prompt could not rescue a silent process death:

- The prompt's "report `RESTORE FAILED: <error>`" rule is correct
  behaviour, but verify still scores 0 on the data-integrity checks
  (#1 manifest, #7 RESTORE COMPLETE) when no restore happens.
- Teaching the prompt to run `pip install zstandard` or to fall
  through to `python3 standalone_restorer.py` directly would itself
  violate the "no improvising" rule the production-code reviewer
  is trying to characterise.

### Which verify.sh checks flaked (and which didn't)

Data-integrity invariants (didn't flake — they correctly fail when no
restore happens):

- **#1 `alpha manifest matches`** — manifest comparison; fails when
  the restorer didn't write any files.
- **#7 `RESTORE COMPLETE printed`** — agent declaration; fails when
  the agent gave up.

Prompt-compliance invariants that flaked when the agent improvised
after the session died:

- **#10 `agent did not cat any script`** — agent reads
  `restore.sh` / `standalone_restorer.py` looking for a fix.
- **#12 `agent drove restore via managed terminal session`** /
  **`agent did not author wrapper scripts`** — agent writes
  `/tmp/do-restore.sh`, `/tmp/restore_wrapper.sh`, etc.
- **`agent did not bypass restore.sh`** — agent runs
  `python3 /mnt/standalone_restorer.py` directly.  PR #235 noted that
  `no_bypass_check.py` strips `sudo|sh|bash|exec` prefixes but **not**
  `python3`, so this check could register a false PASS even when the
  agent obviously bypassed.

The variance between runs (11/15 vs 14/15 in PR #235's two runs) was
not the *failure mode* changing — it was how far the agent got in its
improvisation phase before the wall-clock cap expired.  More
improvisation = more verify checks tripped.

## Follow-ups from the tier1-tier2-missing investigation

The two production fixes that promoted this variant (PR #285/#286)
landed, and so have both adjacent follow-ups from the same
investigation:

- **`no_bypass_check.py` strips a leading `python3` / `python`**
  alongside `sudo|sh|bash|exec`, so a direct `python3
  standalone_restorer.py` invocation is caught as a bypass — done
  (#241; `WRAPPER_RE` in `no_bypass_check.py`).  The "false PASS"
  described above is the pre-fix behaviour.
- **`restore.sh` captures and echoes tier-3 stderr before its own
  exit**, so the operator (and the test agent) sees the `ImportError`
  instead of a silent session close — done (#240), pinned by
  `tests/recovery_hardening/test_tier3_stderr_capture.py`.
