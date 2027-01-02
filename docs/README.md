# LCSAS Documentation

This is the map of the LCSAS documentation tree. Each area below has its own
home; start here and follow the link that matches what you need.

> **In an emergency and need to restore data?** Go straight to the
> [Recovery Guide](RECOVERY_GUIDE.md) — it routes you to the right
> OS-specific walkthrough in one click.

## Architecture

- [architecture.md](architecture.md) — synthesized
  architecture reference: storage stages (mirror, staging area, discs),
  burn pipeline, disc catalog, multiple repositories, and the recovery
  cascade.

## On-disc formats

How the bytes on a disc are laid out, encrypted, and protected:

- [RESTIC_FORMAT_SPEC.md](RESTIC_FORMAT_SPEC.md) — Rustic/restic pack file
  format (the encrypted, deduplicated blobs LCSAS archives).
- [DVDISASTER_RS03_FORMAT.md](DVDISASTER_RS03_FORMAT.md) — DVDisaster RS03 error-correction
  layer wrapped around every burned image.
- [SHARE_FORMAT.md](SHARE_FORMAT.md) — SLIP-0039 Shamir share
  format used by the `keyshare` package and the `lcsas password` commands
  to split a password.
- [DISC_CONFIDENTIALITY.md](DISC_CONFIDENTIALITY.md) — what a
  disc does and does not reveal to someone who finds it.

## Guides

Task-oriented walkthroughs for running an archive and restoring from it:

- [guides/getting-started.md](guides/getting-started.md) — for an owner,
  the first time: install, the config, the cards, the first burned and
  checked discs, the META disc. Every step is a command.
- [guides/docker-install.md](guides/docker-install.md) — for an owner whose
  server runs LCSAS from the Docker image: install, upgrade, going back, and
  what changed in each release (also without Docker).
- [guides/debian-packages.md](guides/debian-packages.md) — for an owner with
  Ubuntu 24.04 or later: the packages `lcsas-core`, `lcsas-burner` and
  `lcsas`, how to build and install them, and the commands that copy, burn
  and record on the computer with the disc writer.
- [guides/two-media-routine.md](guides/two-media-routine.md) — for an owner
  with two collections on two media types, burned on another computer: the
  monthly cycle, reading discs back, the test restore.
- [guides/your-own-backup-job.md](guides/your-own-backup-job.md) — for an
  owner whose own job runs rustic, every night for example: the rules it must
  keep, a script, files to leave out, pruning, a remote copy of the mirror.
- [guides/restore-from-the-remote-copy.md](guides/restore-from-the-remote-copy.md)
  — for an owner whose backup job copies the mirror to an S3 bucket: a key
  that can only read, the card for the family, a test, what it costs.
- [guides/occasional-tasks.md](guides/occasional-tasks.md) — for an owner,
  afterwards: the monthly and yearly checks, a new repository or location,
  a damaged or lost disc, a password change, a lost master catalog, a lost
  mirror, a lost computer, consolidation, a new META disc.
- [../recovery/docs/RESTORE.txt](../recovery/docs/RESTORE.txt) and
  [RESTORE_WINDOWS.txt](../recovery/docs/RESTORE_WINDOWS.txt) — the heir's
  steps for a restore, also on the META disc.
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md) — when a restore stops with an
  error.
- [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) — emergency router to the OS-specific
  restore path (Linux, macOS, Windows, live USB, disc-only fallback).
- [ESTATE_PLANNING.md](ESTATE_PLANNING.md) — handing the archive to an heir.
- [PASSWORD_CARD.txt](PASSWORD_CARD.txt) — printable fill-in-the-blanks
  password-card template for one repository's password (never kept with
  the discs — password and data stay physically apart).
- [REMOTE_COPY_CARD.txt](REMOTE_COPY_CARD.txt) — printable template of the
  card for restoring one backup set from its copy in an S3 bucket.
- [RUNBOOK_migration_recovery.md](RUNBOOK_migration_recovery.md) — runbook for
  repairing a catalog wedged by an interrupted schema migration.

## Workflows

The maintainer's reference. An owner follows the guides above.

- [WORKFLOWS.md](WORKFLOWS.md) — which page covers which command, and the
  variants. One page for each group of commands is under
  [workflows/](workflows/): what each step does in the code, and which test
  covers what.

## Development

- [development/maintaining.md](development/maintaining.md) — who maintains
  LCSAS after v1.0.0, how a fix is released, and when a drill runs again.
- [development/roadmap.md](development/roadmap.md) — phased development plan and
  roadmap.
- [adr/](adr/) — architecture decision records:
  - [0001](adr/0001-audit-gate-exemptions-reconciliation.md) — audit-gate
    exemptions reconciliation.
  - [0002](adr/0002-tier-means-only-a-recovery-tier.md) — "tier" means only
    a recovery tier; storage stages are named, disc sizes are media types.
  - [0003](adr/0003-lost-volumes-are-not-a-schema-state.md) — lost volumes
    are recorded as DEPRECATED and shown as LOST; no schema change.
  - [0004](adr/0004-status-changes-go-through-volume-lifecycle-events.md) —
    a volume's status changes only through `VolumeLifecycle` events
    (`src/lcsas/db/lifecycle.py`).
  - [0005](adr/0005-interface-names-follow-the-glossary.md) — commands,
    flags and config keys use the glossary's names, with no aliases.

## History

Dated records, kept as written. They are not current descriptions. See
[history/README.md](history/README.md).

- [history/PROJECT_REVIEW_2026-07.md](history/PROJECT_REVIEW_2026-07.md) — full-project
  review at `f181f11` (2026-07-01) that seeded the #361–#415 remediation.
- [history/READINESS_ASSESSMENT_2026-06.md](history/READINESS_ASSESSMENT_2026-06.md) —
  "is it ready?" assessment against the decades-long survivability bar.
- [history/SURVIVABILITY_AUDIT_2026-02.md](history/SURVIVABILITY_AUDIT_2026-02.md) —
  the first durability audit; its findings are resolved. Today's design is in
  [architecture.md](architecture.md).
- [history/CROSS_PLATFORM_META_RFC.md](history/CROSS_PLATFORM_META_RFC.md) — the
  design RFC for the cross-platform META disc (implemented 2026-05).

## On-disc recovery manuals

Plain-text manuals burned onto every META disc and followed literally by an
heir on a machine with nothing else installed:

- [../recovery/docs/](../recovery/docs/) — `RESTORE.txt`, `TIERS.txt`,
  `ENV_VARS.txt`, `PHYSICAL_DISC_VALIDATION.txt`, and the rest of the on-disc
  recovery manual.

## Project root

- [../README.md](../README.md) — the front page: what LCSAS is, the META disc,
  development.
- `CLAUDE.md` at the top of the source repository (not on this disc) — architecture map and contributor guidance.
