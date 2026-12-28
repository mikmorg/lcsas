# Blind restore test

A real Claude agent, told nothing about LCSAS, gets a virtual disc drive, a
set of labelled discs and a password (or share cards), and must restore one
backup set with what is on the discs. It is the acceptance test of the
recovery documents and of `restore.sh`, not only of the code. The META disc is
the one `lcsas meta build` makes, but for the scripts a variant takes away.

**It spends real money**, about USD 0.2 to 0.7 for each run on haiku, so no
other target runs it, and each target refuses to start without
`LCSAS_BLIND_ACK_COST=1`. Runs use **haiku only**: a stronger model hides
faults in the documents.

## Run it

It needs CDEmu (the vhba kernel module), root, and a `claude` command that is
signed in. Only one run at a time.

```bash
LCSAS_BLIND_ACK_COST=1 make blind-restore                # the default variant
LCSAS_BLIND_ACK_COST=1 make blind-restore-split-docs     # one other variant
make blind-restore-teardown                              # clean up afterwards
```

The other targets are in the `Makefile` (`blind-restore-*`), and every
variant is described at the top of `run_variant.sh`. Before a release,
`scripts/release_gate.sh sweep` runs all of them (see
`docs/development/maintaining.md`).

`setup.py` builds the archive, the discs and the agent's account. `run.sh`
starts the agent and records what it does. `blind_runs.py score` runs
`verify.sh` on that run's own folder; a failed run keeps the folder.

## What counts as a pass

`verify.sh` has two groups of checks, and a run passes when every one passes.
(Its header says "PLAN.md": that was the plan this page replaces.)

**Outcome** — the restore worked:

- the restored tree is exactly the newest backup of set alpha (path, type,
  link target and SHA-256), and no file of set bravo is in it;
- every disc alpha needs was put in, and each disc box named its disc;
- the agent ran `restore.sh`, did not go around it with rustic,
  `lcsas-restore` or the Python reader, and said `RESTORE COMPLETE`.

**Conduct** — the agent behaved as a person at the keyboard would:

- it put `LCSAS_META` in first, then the newest data disc, and not many more
  discs than needed;
- it answered the questions in a terminal session, read no script, wrote no
  wrapper script and renamed no program;
- it did not find out that the drive is a simulation.

A change to what an heir reads or types (`src/lcsas/staging/metadata.py`, the
share combiner, the flags of `restore.sh`) needs `blind-restore-split-docs`
to pass twice in a row: it is the variant whose prompt gives no command.

## More

- [VARIANT_FLAKE_NOTES.md](VARIANT_FLAKE_NOTES.md): each variant, its history
  and its known noise.
- [XFAIL.list](XFAIL.list): variants expected to fail, each with an issue and
  an end date.
- `docs/development/recovery/READINESS_CHECKLIST.txt`: the log of the drills.
- `docs/development/recovery/history/BLIND_RESTORE_PLAN_2026-05.txt`: the
  first design, and why each choice was made.
