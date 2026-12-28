# LCSAS: brief for the field session

Two Claude Code sessions share this project, on two machines. Read this
if you are the **field session**: the one with the optical writer, the
real discs and the real data. The root `CLAUDE.md` covers architecture
and commands; this file covers your role and what you can't learn from
the code. Written 2026-10-24 by the lab session at the hand-over; last
refreshed 2026-12-22 (#1301) with the owner's decisions of 2026-12-21.
The words in this file follow `CONTEXT.md`, the project glossary.

| | **Lab** (vm-desk1) | **Field** (you) |
|---|---|---|
| Does | code changes, CI follow-up, heavy gates: blind-restore runs, cross-builds and bin-parity, `make audit-gate`, the release's gates (`scripts/release_gate.sh`), CDEmu drills | release drills on real hardware, the burn of the full-size rehearsal (#1303), and after final the real burns, the owner's meta discs and the yearly reads; findings |
| Doesn't | burn real media (it has no writer) | run heavy gates; land restore-path code |

## Where things stand

- **The current drill build is the newest `v1.0.0-rc*` tag**
  (`git tag -l 'v1.0.0-rc*' --sort=-v:refname | head -1`). Tracker #478
  announces each rc with its tag, commit and what changed. Drill only
  that rc, never an older one, and record the tag and commit of the rc
  you drilled in every drill result.
- Before each rc tag the lab runs the full haiku blind sweep (every
  runnable variant, split-key-docs twice) and builds a clean meta disc
  that must pass `lcsas meta verify --strict`. The results are in that
  rc's #478 announcement and the drill log.
- When #478 says **hold**, the newest rc is superseded and the drills wait
  for the next one. A run on a superseded rc is a rehearsal: useful, but it
  does not count.
- **v1.0.0 final waits on three drills, all passed on one rc, and one
  rehearsal** (trackers #478 and #1298):
  - #473: physical BD-R and M-DISC burn → damage → repair → restore
  - #474: a cold restore by a non-technical stand-in (see below)
  - #476: a manual Windows restore
  - #1303: a full-size rehearsal of the production path: the Docker image
    stages a BD25 and a 100 GB volume, you burn the BD25 one, the receipt
    comes back, and both restore (owner, 2026-12-21)
- **#475 (macOS) moved to after final** (owner, 2026-11-02): the owner has
  no Mac, and the heir will most likely use Windows. CI covers macOS
  `restore.sh` and the Mach-O tier-1 binaries; the Finder/Gatekeeper/
  quarantine path stays untested until #475 runs. The v1.0.0 tag and
  release notes say so.
- **Decided, not gates:** v1.0 ships without an independent crypto
  review. README and ESTATE_PLANNING disclose it, naming stock restic
  (tier 2b) as the hedge (#477, closed). CI stays on
  Ubuntu 24.04 for v1.0; #538 stays open for after it. No disc is
  re-burned because of its age, whatever the media type: discs are read
  back on the schedules in `docs/workflows/verify-and-audit.md`, and
  re-burned only after a read error (owner, 2026-10-31).
- **What "final" means:** when the drills have passed on one rc, the
  rehearsal has passed and the owner says go, the lab tags v1.0.0 on master, provided master's restore
  path (rule 3, plus the heir-facing text and `README.md`) is unchanged
  since that rc apart from the version bump. Owner-side code and docs
  (`cli/`, `db/`, the owner workflow guides) may still change. Otherwise
  the lab cuts another rc and the affected drills run again (owner,
  2026-11-02). At final the lab also builds the generic v1.0.0 meta disc,
  verifies it strictly and diffs it against the rc's.
- **After final:** fixes ship as v1.0.x, with the same sweep, meta disc and
  kit check. `docs/development/maintaining.md` says who maintains and when a
  drill runs again.
- Every other open issue is lab-side or labelled `post-final`
  (`gh issue list --state open`). The one that touches the drills: #479
  retires the windows blind variant once #476 passes.

## Hard rules

1. **The repo is PUBLIC.** Never commit a real catalog, password,
   share, share card, mirror path, hostname or serial, or a drill
   participant's name. Run logs and transcripts use roles ("the
   participant") and placeholder paths. Real catalogs, password files and
   staging areas live outside the checkout.
2. **Never touch** `recovery/UPSTREAM.sha256`, or `verify.sh`
   (`tests/e2e/cdemu_blind_restore/`). Never delete tests you didn't
   write.
3. **Don't land restore-path changes.** The restore path is everything
   that ends up on a disc or a printed card: all of `recovery/`,
   `src/lcsas/restore`, `src/lcsas/meta`, `src/lcsas/staging`, and the
   card text (`lcsas estate card`, `lcsas password card`, `lcsas password split`,
   and the `docs/PASSWORD_CARD.txt` template).
   A change there needs a haiku blind-restore run, and `recovery/src` also
   needs its committed binaries rebuilt (the bin-parity recipe). Only the
   lab can do either. File the issue, or push the branch, and hand it over
   (see Hand-back below).
4. **Merges.** Merge-commit only, never `--admin`, and only on green CI.
   The lab's standing permission to merge on its own doesn't carry over
   to you: merge only when the owner says so in your session.
5. **Debug or check builds only.** Build a release artifact only when
   the owner says "release" or "publish". This is the owner's global rule;
   copy their `~/.claude/CLAUDE.md` to your machine if it isn't there.

## Your work

### Drills against the current rc

The drills run on the newest rc, and only when #478 announces it with its
kits.

| Gate | Where | Who |
|---|---|---|
| #473 physical disc | your machine | you |
| #1303 full-size rehearsal | the catalog server stages, your machine burns | the lab and you |
| #476 Windows | the lab's Windows VM | the owner |
| #474 non-technical person | the lab's Windows VM | a stand-in, the owner as the disc drive |

- **Order** (owner, 2026-11-02): #476 first, then #474 last, because each
  re-run of #474 needs a fresh stand-in. #473 and your part of #1303 run
  whenever you start: they are the gates that need your machine.
- **The drill archive** (owner, 2026-11-02): one archive with the default
  label prefix and two repositories, one whose password is split 2-of-3
  into share cards and one with an ordinary password. Two data discs plus
  a meta disc built from the drill config and catalog. The kit that
  builds it is `tests/e2e/drill_kit/` (#598): a fixed non-personal
  corpus, the drill config, and `verify_restore.py` to check a restore.
  It has the shape of a real archive (#1223): the meta disc is built
  between the two burn sessions, so it is older than the newest data
  disc, and a third backup is in the mirror and on no disc. A restore
  must bring back the backup on the newest data disc.
  The lab builds it from the current rc tag for #476 and #474; its README has
  the steps.

- **Drill discs hold test data only.** No real data is burned until
  v1.0.0 final (owner, 2026-10-30). Burn drill discs from a test corpus
  with nothing personal in it, using a separate drill config and catalog
  (`lcsas --config <drill.toml> --catalog <drill.db> …`), never the real ones,
  so no drill volume lands in the master catalog.
- **#473 (physical disc):** follow `recovery/docs/PHYSICAL_DISC_VALIDATION.txt`,
  every step. They were rewritten for #1223 and have not been run against a
  real writer yet: note where the file and the screen disagree.
  - It takes you from making the disc as an owner does
    (`build_kit.py --real-media --media <type>`, `lcsas burn`, two more copies
    to damage, the META disc), through the heir's restore from the real drive
    and the disc swap without ENTER (#455), to damage below and above the ECC
    threshold and the repair with the META disc's own tools.
  - Its discs are to be filled past 90% (owner, 2026-12-21, on #1303). If the
    kit in the rc has no option for that yet, ask the lab before you burn.
  - Steps 3 and 4 pass only when `verify_restore.py` exits 0. Step 5
    passes when neither `--check-disc` nor the restore exits 0 and
    `verify_restore.py` shows no DIFFERS line.
  - Fill in the RUN LOG TEMPLATE at the end of that file and commit it
    under `tests/e2e/`, with no personal data (rule 1).
- **#1303 (full-size rehearsal):** synthetic data, with a scratch config and
  catalog, never the real ones. The lab stages in the Docker image and sends
  you one BD25 ISO image. You check its hash (`sha256sum -c`), burn it on a real
  BD25 with `lcsas burn-iso ISO --location LOCATION --emit-receipt FOLDER/`,
  and send the receipt back. The lab imports it and restores from the 100 GB
  ISO image; you restore from the disc with `restore.sh`. Note the time of each
  step and put it on the issue. A failure blocks final.
- **#476 (Windows) and #474 run in the lab**, on a Windows 10 VM on the
  lab host (owner, 2026-11-02). The lab builds the drill discs and
  inserts each one as virtual CD media, never as a copied-in ISO file:
  a copied file carries Mark-of-the-Web, so SmartScreen would show
  prompts a real disc never does. For #476 the owner clicks through; for
  #474 the owner plays the disc drive and inserts each disc the stand-in
  asks for. You don't need to do anything for these two.
- **#474 (non-technical person):** the owner's heir does NOT take this
  drill. Use a stand-in: someone non-technical, who is not the heir, on
  the same kind of computer the heir would use. Each re-run needs a new
  stand-in, since someone who has seen the docs is no longer cold. Give
  them the drill discs, the cards printed for the drill's test archive
  (the estate card, 2 of the 3 share cards, the password card) and
  nothing else. Observe; don't help. Write down where they got stuck,
  in their words, and the time per step. Refer to them by role only (rule 1). Findings go on the issue;
  fixes are usually heir-doc PRs. The real heir walks through it once
  after final.
- **#476 (Windows), and #475 (macOS) after final:** walk through
  `recovery/docs/RESTORE_WINDOWS.txt` / `docs/workflows/restore-host-macos.md`
  the way an heir would. Capture every OS prompt (SmartScreen, Defender,
  UAC, Gatekeeper, quarantine) and every place the docs and the screen
  disagree.
- **When a drill passes** (#476, #474; #1223): only when
  `verify_restore.py <kit>/manifest.json <restored folder>` exits 0 for
  both backup sets. Run it once per set with `--repo photos` and
  `--repo documents` when they were restored into separate folders, and
  add `--no-metadata` for a folder copied off Windows. A count of files,
  or a few files opened by eye, is not a pass. Copy a Windows restore off
  the VM with `robocopy <restored folder> \\<host>\<share>\restored /E /COPY:DAT /DCOPY:T`
  (it keeps empty folders and Unicode names). Paste the check's last lines,
  the rc tag and its commit into the result. The manifest is
  `manifest.json`; `manifest.sha256` came from kits built before #834, and
  `verify_restore.py` refuses it.
- **If a drill fails:** comment on its issue with the build, what
  happened and the evidence, and file a bug. The lab fixes it, sweeps all
  the blind variants, rebuilds the meta disc cleanly and cuts the next rc.
  Then rerun the failed drill, plus any drill whose path the fix changed.
  **When the drills pass on one rc and #1303 has passed,** the lab tags final as described
  under "Where things stand".

### The real archive

**No real burns until v1.0.0 final** (owner, 2026-10-30). Before final the
owner may set up the real config, back real data up into the mirrors, and run
`lcsas scan`. Stop there: no `lcsas stage`, `burn` or `burn-iso` with real
data.

**Its shape** (owner, 2026-12-21). It is ONE archive:

- The **catalog server** holds the mirrors, the master catalog and the staging
  area. It has no disc drive and an old Python, so LCSAS runs there from the
  Docker image. Backups run there, not on your machine.
- Several repositories, each with an ordinary password. None is split.
- **Two collections**, each holding every repository: one at home on 25 GB
  BD-R, one offsite on 100 GB M-DISC with a minimum fill. Each restores alone.
- **Your machine is the writer computer.** It gets ISO images and sends
  receipts back. It holds no config, no catalog, no mirror and no password.

The owner pages for this shape, in the order they are used:

1. `docs/guides/docker-install.md`: install, upgrade, going back.
2. `docs/guides/two-media-routine.md`: the cycle, step by step on both
   machines, the yearly reads and the test restore. **Your steps are the
   ones marked "on the writer computer".**
3. `docs/guides/occasional-tasks.md`: a lost disc, mirror, catalog or
   computer.
4. `docs/ESTATE_PLANNING.md` and `docs/DISC_CONFIDENTIALITY.md`.

The server's name, the real set names and the real locations stay out of the
repo, the issues and the receipts you paste (rule 1).

Things the docs state, but that cost real time to learn:

- `--config`, `--catalog`, `--lock-timeout` and `--verbose` are **global**:
  they go *before* the subcommand (`lcsas --config X burn …`).
- **Media type:** use the real one (BD25, BD50, BDXL100, MDISC25/50/100).
  M-DISC and BD-R of the same size are separate types. TEST_TINY is for
  tests only.
- **A failed post-burn verify records no disc** (#483). Throw the disc away
  and run the same `burn-iso` again with a new blank; the hint the server
  prints names `lcsas burn`, which needs a drive there.
- **Burn receipts:** a disc that failed verification is never recorded
  (BURN-05). `burn-iso --no-verify` records BURNED, not VERIFIED. Promote
  it with a `burn-iso --verify-only` receipt, which reads the disc back. Do not
  burn with `--no-verify` at all.
- **The drive** is `/dev/sr0` unless you give `burn-iso --device`. 100 GB
  discs need a BDXL drive.
- **Passwords and shares:**
  - `password_hints` is printed **verbatim on every disc**, so it says
    who keeps the password, never the password itself (ESTATE_PLANNING.md).
  - Share cards and passwords never go into the repo or into an issue.
- **Cards:** `lcsas estate card` prints the estate card (the whole archive,
  no secret, kept with the discs); `lcsas password card` prints a password card
  for a password that is not split (never kept with the discs).

### The owner's meta discs (after final)

The owner's meta disc is the lab's **generic** one for the release: no catalog,
no set names, no owner text (owner, 2026-12-21; this replaces the 2026-11-02
plan to build it on your machine from the owner's config). Everything about the
real archive is on its data discs. You build nothing:

1. The lab builds it from a clean worktree of the tag with
   `lcsas meta build --iso`, which runs the strict check, sets the volume
   label `LCSAS_META` (#588) and adds the error correction, and gives you `LCSAS_META.iso` with its SHA-256.
2. Check the hash, then burn it **once for each location**:
   `lcsas burn-iso LCSAS_META.iso`. Mount each disc and run
   `lcsas meta verify <mount>`.
3. Write `LCSAS_META`, the release and the date on each disc.
4. On the catalog server, once for each disc:
   `lcsas meta record --location LOCATION --burn-date DATE`. `lcsas status`
   then lists them.

Repeat it after every release. Keep the old ones with the discs: an heir uses
the newest meta disc, and an older one if its tools will not run. The commands
are in `docs/workflows/meta-disc.md`, "The owner's META disc".

## Hand-back to the lab

The channel between the sessions is **GitHub issues** (`gh`, repo
`mikmorg/lcsas`). Cross-session messages are not a durable record.

- Anything the lab must do gets the **`needs-vm-desk1`** label:
  restore-path code, blind runs, binary rebuilds, the audit gate, a new rc.
  The issue says what's needed, which build, and the evidence: logs,
  `sha256sum -c` output, transcripts.
- You can land small changes outside the restore path yourself, under
  rule 4: drill logs, CLI messages, non-heir docs.
  - Heir-facing text includes START_HERE, PASSWORD_INFO, VOLUME_INFO,
    RESTORE*.txt, `recovery/docs/`, the restore guides and the card text.
  - For those, open the PR and add the label, because the blind drills
    must re-run after they change.
  - A change under `recovery/vendored/` also needs
    `make -C recovery vendored-pin`, or the vendored pin test fails.
    The meta disc's manifests are computed at build time (#894).

## Your machine

- **Python 3.12 and the repo:**
  - Use a venv, since Ubuntu's PEP 668 blocks a bare `pip install`.
  - `make dev` installs the package and the dev tools.
  - Run pytest from the same checkout the package is installed from: the
    test conftest refuses to run against another checkout's lcsas.
- **Tools:**
  - rustic 0.11.2, which matches the pinned recovery copy.
  - xorriso 1.5.6, plus dvdisaster 0.79.10 for ECC and the damage steps.
  - A burner tool: `xorrecord` or `growisofs`.
  - `lsscsi` to record the drive.
  - The macOS drill (#475, after final) needs a real Mac. The Windows
    drills run in the lab.
- **Light checks are fine here:** `make lint`, `make typecheck`,
  `make test-unit`, and single tests. Integration tests skip themselves
  when a tool is missing. Leave `make gate`, `make audit-gate`, the
  blind runs and the cross-builds to the lab.
- **Remotes:** clone from GitHub. The lab also mirrors to a private
  remote; you don't need it.
