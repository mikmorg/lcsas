# Maintaining LCSAS after v1.0.0

One page: who maintains LCSAS, how a fix is released, and what an owner does
with it.

## Who

- **The repository owner** decides what is fixed, says "release", and is the
  only one who may call a release final.
- **The lab session** (a Claude Code session on the lab machine) writes the
  fixes, runs the gates and builds what a release ships.
- **The field session** (on the machine with the disc writer) runs what needs
  real discs. Its brief is `.claude/HANDOFF.md` in the source repository (not on
  this disc).

Nobody has to maintain LCSAS for the discs to stay readable. Each META disc
carries the readers, their source and the formats
([RESTIC_FORMAT_SPEC.md](../RESTIC_FORMAT_SPEC.md),
[DVDISASTER_RS03_FORMAT.md](../DVDISASTER_RS03_FORMAT.md)), and stock restic
reads the data without LCSAS (`recovery/docs/RESTORE_STANDARD_TOOLS.txt`).

## What is fixed

- A wrong or failed restore, data missing from a disc, or a leaked secret: at
  once, in a release of its own.
- What stops an owner's routine: in the next release.
- Everything else waits in the issues labelled `post-final`.

## Versions

- Fixes ship as **v1.0.x**. A v1.0.x release renames no command, flag or config
  key, and reads every disc and every catalog of the releases before it.
- A new catalog format (schema) is a last resort in v1.0.x, because the older
  release can then no longer open the catalog. The release notes say it first.
- Pinned upstream files (`recovery/UPSTREAM.sha256`) change only for a named
  reason in the pull request, and only by the owner's word.

## Releasing v1.0.x

Every release goes through the same steps, whatever it changes. Steps 2, 3,
5, 6 and 7 are `scripts/release_gate.sh STEP COMMIT OUTPUT-FOLDER`, in the
source repository. Each works on a clean checkout of the commit, which it makes
in the output folder, and stops at the first thing that fails. The top of the
script says what each one needs.

1. CI green on master's merge commit, and one dispatch of the weekly workflow
   (`.github/workflows/weekly.yml`) green on the same commit. After 60 quiet
   days GitHub turns scheduled workflows off: turn it on again with
   `gh workflow enable weekly.yml`.
2. `sweep`: the full blind sweep, on haiku: every variant that can run,
   split-key-docs twice. It costs about USD 2 (`LCSAS_BLIND_ACK_COST=1`). A red
   run blocks the tag until it is explained and a new run is green. Log the results in
   `docs/development/recovery/READINESS_CHECKLIST.txt` (in the source
   repository, not on this disc).
3. `cdemu`: the tests of `make verify-burn-e2e` and the single-drive smoke
   test, on the lab machine (they need CDEmu).
4. The version change, then the tag, both on the owner's word.
5. `meta`: the generic META disc and its ISO image, from the tag
   ([The owner's META disc](../workflows/meta-disc.md#the-owners-meta-disc)):
   `meta verify --strict` passes.
6. `kit`, then `kitcheck`: build the drill kits from the tag
   (`tests/e2e/drill_kit/`), restore both backup sets with `restore.sh`, and
   check them with `verify_restore.py`.
7. `image`: the Docker image from the tag; `docker/smoke-test` passes. Keep its
   `docker save` file with the META ISO image, both with their hashes, in a
   place that is backed up.
8. The release notes: what changed, what the owner does, whether the catalog
   format changed. Add the same line to the table in
   [docker-install.md](../guides/docker-install.md#what-changed-in-each-release).

## When a drill runs again

The release gates of v1.0.0 were drills by people on real hardware: #473
(burn, damage, repair, restore), #474 (a person who is not technical), #476
(Windows), and the full-size rehearsal #1303.

A fix that changes nothing on a disc or a card needs none of them. A fix that
does needs a drill again **only when it touches what that drill covers**:

| The fix changes | Run again |
|---|---|
| Burning, the error correction or its repair, the media types | #473, and #1303 when the size matters |
| `restore.bat`, the Windows programs, `RESTORE_WINDOWS.txt` | #476 |
| What a non-technical heir reads or is asked: the cards, `START_HERE.txt`, the prompts | #474, with a new person |
| The Docker image's tools, staging at full size, the receipts | #1303 |
| Anything else on a disc | none; the blind sweep covers it |

The pull request says which row it is. When in doubt, the owner decides.

## What owners do

They upgrade by [docker-install.md](../guides/docker-install.md#upgrade):
finish what waits, copy the catalog, switch, check, burn the new META disc for
each location. No data disc is burned again because of a release, unless its
notes say so.
