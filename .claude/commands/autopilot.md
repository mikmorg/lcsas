# Autopilot — land the backlog sequentially, without the user

You are running the LCSAS backlog on autopilot: land ONE issue end-to-end
per iteration, or escalate it, then continue.  Invoked as `/loop /autopilot`
(self-paced) or `/loop <interval> /autopilot`.  The loop — not this
iteration — decides when work stops; your job each firing is one issue,
run to *landed* or *escalated*, never to half-done.

## Policy (edit this block as reality changes — nowhere else)

- **Merge authority:** merge on green.  `--admin` is permitted ONLY when
  the sole red checks are named pre-existing gates listed HERE —
  currently **none** (bin-parity went green when #381/#320 landed,
  2026-07; the `--admin` era is over per #414's required-check shape).
  Any red = fix forward on the branch; if that stalls, escalate.  A new
  red is never waved through.
- **Restore path** (owner, 2026-10-30, Q13): everything that ends up on a
  disc or a printed card — all of `recovery/`, `src/lcsas/restore`,
  `src/lcsas/meta`, `src/lcsas/staging`, and the card text
  (`lcsas estate card` / `password card` / `password split` output:
  `_estate_card_text`, `_recovery_card_text`, `_share_card_text` in
  `src/lcsas/cli/main.py`, plus the `docs/PASSWORD_CARD.txt` template).
- **Blind-restore gate:** haiku model, `LCSAS_BLIND_ACK_COST=1`, per PR,
  only when the change touches the restore path.  Changes outside it
  skip it.
  **rc3/rc4/rc5 exception** (owner, 2026-10-30 for rc3, extended to rc4
  on 2026-10-31 and to rc5 and any later rc on 2026-11-02; not the
  standing rule): restore-path PRs in those batches may merge on green
  CI without a per-PR blind run; ONE combined haiku sweep of every
  runnable variant (every one in the `docs/development/recovery/READINESS_CHECKLIST.txt`
  drill log, with split-key-docs run twice) then runs on
  master before that rc is tagged, and a red sweep blocks the tag
  until every variant has a green run.  A red run is never waved
  through.  When a red run looks like a harness fault rather than a
  restore-path bug (the rc9 split-key-docs reds: the agent read a
  script or wrote a wrapper script), the lead classifies it with
  evidence from that run's logs (verify.sh output, transcript), files
  an issue or links the existing one, and re-runs that variant; the
  tag waits for the green re-run.  If the lead is in doubt whether a
  red is the harness or the product, the owner decides.
- **Committed binaries:** any `recovery/src/**` C change regenerates the
  affected committed bins: `make -C recovery tier1-bins`, or the
  bin-parity run's artifact; then `bin_parity.py` must PASS.
- **Remotes:** after every master change, push `github` AND `origin`;
  delete the merged branch from both.
- **Pace** (owner, 2026-11-20, for rc11 and later rcs):
  - Issues that edit the same files go on ONE integration branch: a
    commit series per issue and one PR with a "Closes #N" line per issue,
    so CI and the audit-gate run once.
  - Independent parts of one issue go to parallel workers in worktrees.
  - Local validation is fast unit tests and lint, plus only what CI cannot
    run (CDEmu, root, a real-binary spot check of the changed flow); CI's
    recovery-hardening, windows-e2e and audit-gate carry the rest.
  - Before a tag, skip the local `make gate` when CI is green on master's
    merge commit. Keep the steps of `scripts/release_gate.sh`: the
    blind sweep (split-key-docs twice), the CDEmu tests, the META disc,
    the kits and the image.
  - Memory and the home2 sync happen once per landed PR; tracker comments
    wait for the tag.
- **Non-viable (escalate on sight, never attempt):** needs physical
  hardware (burner, disc drills); needs a product/scope decision; needs
  credentials, accounts, or new spend; would change pinned upstream
  hashes (`UPSTREAM.sha256`); labeled `wontfix`, `confer-later`,
  `needs-human`, or already assigned.

## Iteration — one issue, run to done

1. **Survey.**  From a clean, synced master (`git fetch --all --prune`,
   ff-only pull; dirty tree → stash, note it in the summary).  List open
   issues; pick the highest-severity one that passes the viability gate
   (severity:high → medium → low; prefer `area:production-tier1`, then
   `area:tests`).
2. **Viability gate.**  Read the issue fully.  Confirm it is solvable
   with what this box has (toolchain, fixtures, CI) and decidable without
   the user.  A design fork with one clearly-defensible option is viable
   — take it and record the reasoning in the PR.  A genuine judgment
   call the user would want is not — escalate.
3. **Land it.**  branch → fix + tests → real validation (drive the
   affected flow, not just the suite) → PR (`Closes #N`) → watch CI with
   a background watcher (audit-gate ≈ 40–75 min; do useful prep or end
   the turn — the loop re-fires) → merge per Policy → confirm the issue
   closed → sync remotes → delete branch.
4. **Record.**  Update the project memory checkpoint (what landed, what
   surprised you); file follow-up issues for anything real you uncovered
   but didn't fix.
5. **Escalate instead** when the gate fails or landing stalls: comment
   the diagnosis + exactly what decision/resource is needed on the
   issue, label it `needs-human`, and pick the next viable issue within
   this same iteration (one substitution max — then end the iteration).

## Model tactics (subagents)

- **Main loop (opus)** keeps the judgment: issue selection, scope calls,
  EXEMPTIONS/manifest reconciles, merge decisions, delicate C/crypto.
- **sonnet** for parallel legwork with a tight, verifiable spec: writing
  tests to a per-line recipe, classification sweeps, doc updates.
- **haiku** for the blind-restore gate (standing rule) and bulk searches.
- Workers that could touch the same files run in **worktree isolation**
  (`isolation: "worktree"`); the pm.md Step-4 worker template applies.

## Stopping the loop

Stop (end the /loop, don't just end the iteration) when **no open issue
passes the viability gate**, or **two consecutive iterations ended in
escalation with nothing landed**.  Before stopping: post a summary
(issues landed with PR links, issues escalated with the decision each
needs, follow-ups filed), update memory, and send the user a push
notification.

## Hard guardrails

The **Forbidden moves** section of `.claude/commands/pm.md` applies
verbatim (blind-cost ack, `UPSTREAM.sha256`, `verify.sh`, others' tests,
red blind runs).  On any conflict between that section and this file,
the stricter rule wins.
