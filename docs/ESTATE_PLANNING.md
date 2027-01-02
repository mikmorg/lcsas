# LCSAS — Estate Planning for Digital Archives

> A guide for archive owners who want their data to survive them.

---

## Why This Matters

If you are creating long-term backups, you need to plan for the
possibility that *you* will not be the one restoring them.  A family
member, executor, or heir may need to access these files decades from
now — possibly without any technical knowledge.

This document provides a checklist and templates to make that possible.

---

## Checklist

### 1. Physical Disc Management

- [ ] **Label every disc** with a permanent marker or printed label:
  - Archive name (e.g. "Smith Family Archive")
  - Volume label (printed on the disc by LCSAS, e.g. `LCSAS_BD25_2026_0001`)
  - Date burned
  - "META" on the META disc (the disc that carries the recovery tools)

- [ ] **Store discs in a binder or case**
  - Use a disc binder with individual sleeves (not spindle stacking)
  - Store vertically (like books on a shelf), not flat
  - Keep in a cool, dry, dark place (ideally 15-25°C, 30-50% humidity)
  - Avoid attics, basements, and areas with temperature swings

- [ ] **Know how many discs one restore needs**
  - `lcsas restore plan` lists the discs. A stage keeps the packs of one
    backup set on few discs, but each later stage puts the new packs of
    several sets on the same discs, so an old set can need many of them.
  - A set that must be quick to restore can have a
    [collection](workflows/collections.md) of its own, and so its own discs.

- [ ] **Maintain a paper manifest**
  - Generate a one-page whole-archive **estate card** with
    `lcsas --config lcsas.toml estate card --output card.txt` — it fills in
    the owner, repositories, disc count (from the catalog: each burned
    volume with a disc still in service, counted once), whether the
    password is split, and the literal first command an heir runs per
    operating system. No password is printed. Store this sheet WITH the disc
    binder. A retired backup set is listed with the disc it is restored
    from (#959): print the card again after `lcsas repo retire`.
  - Or print a list of all disc labels and what they contain by hand.
  - Print the estate card again when `lcsas status` says it is out of
    date; update a list made by hand each time you burn new discs.

### 2. Password Management

- [ ] **Choose the password like it WILL be brute-forced.** Every burned disc
  carries the password-locked key files forever, so a thief who steals any one
  disc can guess your password offline, in parallel, with no rate limit, on
  hardware that only gets faster. The only defense is entropy. **Generate** the
  password — do not invent it: use a diceware passphrase of **7+ words**
  (≈ 90 bits) or an equivalent random string from a password manager. You are
  betting against scrypt (a fraction of a second for each guess). See
  [DISC_CONFIDENTIALITY.md](DISC_CONFIDENTIALITY.md) for the full stolen-disc
  threat model, the entropy table, and why changing the password later does
  nothing for discs already burned.

- [ ] **Store the password in several places, never where discs are kept.**
  Whoever finds a disc and its password together can read everything. Check
  each place against your list of disc locations (`lcsas location list`):
  - Good: a sealed envelope with your attorney or executor; a trusted relative
    who keeps no discs; a password manager entry (shared, or with emergency
    access for an heir).
  - Not good: the home safe when discs are kept at home; the bank safe deposit
    box when the offsite discs are in it.
  - Example: with discs at home and in a bank box, one card is with the attorney
    and one with a sister. None is at home. (The password files on the
    server stay there: the backups need them.)
  - The same holds for share cards: no location may hold as many cards as the
    split needs, and best none.

- [ ] **Label the password clearly**:
  - "LCSAS Archive Password"
  - "Required to access backup discs labeled LCSAS_*"
  - Include the date and which repositories it unlocks

- [ ] **NEVER store the password on an archive disc**
  (The whole point of encryption is keeping the password and the data apart)

- [ ] **Print a password card for each place you keep the password**:
  - Generate one with `lcsas --config lcsas.toml password card --repo <name>`
    (the password is never printed; the card carries a transcription
    check code so a hand-copied password can be checked later), or
  - Fill in `docs/PASSWORD_CARD.txt` by hand.
  - Store each card with that place's physical records — never with
    the discs (password/data separation).

- [ ] **Print a remote copy card, if there is a copy in an S3 bucket**: your
  heir can restore from it when discs are lost. It holds a key to the
  encrypted files, so keep it as you keep discs: never with the password. See
  [restore-from-the-remote-copy.md](guides/restore-from-the-remote-copy.md).

#### Option: Split the password into share cards (Shamir / SLIP-0039)

A single copy of the password is a single point of failure: lose it and the
archive is gone forever; let the wrong person find it and the archive is
exposed. LCSAS can instead **split the password into N share cards such that
any K reconstruct it and any K−1 reveal nothing about it except roughly how
long it is** (the number of words on a card; see `SHARE_FORMAT.md`, "How many
words a card has"). The default is **2-of-5**. This
biases toward restorability — the dominant risk for a backup is *loss*, not
theft.

- [ ] **Split the password** once your archive is configured:

  ```
  lcsas --config lcsas.toml password split --repo REPO
  ```

  This writes `N` share files plus a plain-language **share card** for each.
  Hand the cards to separate trusted share holders or places (e.g. three
  relatives, a friend, one attorney), never to a place where discs are kept.
  No single share holder can read the archive.
  Once the cards are printed, **delete the folder of card files**: together
  those files are the password.

  Share cards and password cards print `archive_owner` and
  `archive_description` from `lcsas.toml` on purpose, so that a holder, years
  later, knows whose card it is and what it is for (#1220). Whoever finds a
  card learns that too. To keep it off the cards, leave `archive_owner` and
  `archive_description` out of `lcsas.toml`; the discs and the estate card
  then leave them out as well.
  With `--config`, the split's **K/N and identifier are recorded in the
  catalog** so disc instructions can be derived from the split you actually
  performed (and the next-step reminder is printed).
  Register the repository with `lcsas repo add` first. If the catalog does
  not list the repository, or cannot be opened (damaged, or written by a
  newer LCSAS), `password split` stops before it writes any share. A split
  needs at least 2 shares. When the catalog already records a split of the
  repository, `password split` says which one and asks for `yes` before it
  makes a new one (`--yes` in a script): the new cards replace every card
  of that split (#1211). See "A SHARE CARD IS LOST" below.

- [ ] **Mark the password as split** so the discs print share instructions —
  set `split = true` (and your `split_threshold` / `split_shares`) in
  `lcsas.toml` (see §4): under `[defaults]` when every repository's password
  is split, or in the repository's own `[repos.<name>]` table when only some
  are. One archive can hold split and ordinary passwords side by side
  (#587). When split, every data disc's `PASSWORD_INFO.txt` and
  `START_HERE.txt` say so (the META disc's point at them): the restore
  asks for the share cards itself, and
  `PASSWORD_INFO.txt` has the steps to **rebuild the password by hand** for
  a restore that asks for a password instead; in a mixed archive they name
  each split repository with its own K/N, and say which repositories have
  an ordinary password.

  > **Drift guard (KEY-08).** `lcsas stage` aborts if a repository's `split` /
  > `split_threshold` / `split_shares` in `lcsas.toml` (its own table, else
  > `[defaults]`) disagree with its recorded split — so discs
  > can never print instructions that contradict the real split (e.g. config
  > says "any 2" while the split was 3-of-5, or `split=true` with no split
  > ever performed). Every page of a disc, its backup set markers and the
  > estate card state the split the catalog records: whether a password is
  > split, and its K/N (#1160). `lcsas status`, `lcsas estate card` and
  > `lcsas meta build` warn of drift. `--allow-split-drift` overrides the
  > abort for multi-config edge cases (logged as a volume event).
  >
  > If you abandon a split and go back to a single password, set
  > `split = false` and run `lcsas --config ... password unsplit --repo R`.
  > It asks first, clears the recorded split, and logs an `AUDIT` line
  > naming what it cleared (#681). It does not touch any card.
  >
  > A catalog rebuilt from discs has no record of a split made after the
  > newest disc read was staged, and `stage` then refuses. Do not split
  > again: that would void the cards you handed out. Record the existing
  > split from one of its cards instead:
  > `lcsas --config ... password split --repo R --record-existing
  > --share-file CARD`. It reads K, N and the split ID from the card,
  > checks them against lcsas.toml, and makes no new shares (#963).

- [ ] **Tell heirs how the cards are used**, in your letter (template
  below). The restore asks for them: the heir starts the restore as the
  estate card says, and when it gets to the password of a split backup set
  it asks for the share cards, one at each question. The heir types each
  card's words (the first 4 letters of each word are enough; the numbers
  printed beside the words may be typed or left out).

  Rebuilding the password by hand is the fallback, for a restore that does
  not ask for the cards:

  1. Gather any **K** share cards, put each card's words in a text file,
     and run the combiner from the META disc.
     The primary combiner is the static, python-free `lcsas-shares`
     binary (one per platform under `recovery/bin/<machine>/`; Windows
     heirs run `lcsas-shares.exe`):

     ```
     recovery/bin/<machine>/lcsas-shares <card1> <card2>
     ```

     If that binary won't run on the host, the Python fallback is
     equivalent:

     ```
     python3 combine_shares.py <card1> <card2>
     ```

     Either one prints the password (and nothing else).

  2. Type that password when the restore asks for the password. If the
     restore asks for the share cards instead, type `P` at the share-card
     question and then the password.

  The share format and a from-scratch re-implementation guide are in
  `source/docs/SHARE_FORMAT.md`, bundled on every META disc.

#### ROTATION — when you change the repository password

Changing the repository password (for example by a `rustic key` rotation)
**invalidates every distributed share card immediately, for the mirror and
for every disc staged from then on.** The shares
reconstruct the *old* password, which no longer unlocks the repository — and
nothing in the cards themselves says so. A share holder cannot tell a current
card from a void one by looking at it.

**The discs already burned are the other way round** (#1003): each carries
the key files of the day it was staged, so every disc burned before the
change opens only with the *old* password. Until a disc staged after the
change is burned, the old cards are the only ones that open any disc. Do not
destroy them at the change (step 3 below).

`lcsas password split` defaults to checking the password against the repository's
real key files before writing any card, and re-checks the written cards
round-trip, so it will refuse to split a password that does not unlock the
repository. But that protects the *moment of splitting* — it cannot reach
cards already in the field after a later password change.

What the tool does catch (#956): `password split` records the key file the
split password opens, and once a password change has removed that key file
from the mirror, `lcsas stage` refuses to stage, naming the repository and
the date of the split, until you split the new password (or clear the record
with `lcsas password unsplit --repo R`, if the password is no longer split).
New discs carry only the mirror's current key files, so a disc staged after
the change would tell the heir to gather cards that do not open it. For a
repository that is not split, `stage` only warns that the password
changed since it was registered: write a new password card, and keep the old
one as step 3 below says. `lcsas status` gives the same warning, and `stage`
gives it (or refuses) with nothing to stage too, until the new key file is
recorded: by the next stage that stages a volume, or by the new split. After
that, `lcsas status` names each location that keeps no disc staged since then
(#1302). Remove the old key file before the new split, in the order below:
while both key files are in the mirror, the split is not taken for a password
change. When `status` is quiet again, the old password is still needed until
step 3 is done.

A password change also does nothing against someone who holds an **older**
disc and the **old** password: rustic's master key does not change with the
password, so that disc's old key file, together with the index and snapshots
of a newer disc, opens everything backed up after the change too. Changing
the password protects nothing that an old disc and an old card already reach
(see [DISC_CONFIDENTIALITY.md](DISC_CONFIDENTIALITY.md), section 4).

The change itself, for repository R (`MIRROR` is its mirror; `OLD` and `NEW`
are password files):

```
rustic -r MIRROR --password-file OLD key add --new-password-file NEW
rustic -r MIRROR --password-file NEW key list
rustic -r MIRROR --password-file NEW key remove ID
```

`key list` marks the new key with `*`; `ID` is the other one, the old key.
Then update `password_file`: the file that `password_file` names under
`[repos.R]` in lcsas.toml must hold the new password, because the backups and
`lcsas` read it. Keep the old password too, on its card or share cards.

Procedure after any password change:

1. **Re-split** with the new password: `lcsas --config ... password split --repo R`.
   Each card is stamped with `Split on : <date>` and a `Split ID : NNNNN`
   (the SLIP-0039 identifier, shared by all cards of one split, different
   between splits) so you can tell card generations apart in the binder.
   `password split` will not write into a folder that already holds
   `R-share-*` files: move the old cards into a dated subfolder first, or
   pass `--output` with an empty folder (#683). Cards of two splits never
   combine with each other. It names the split the catalog records and
   asks for `yes` before it replaces it (`--yes` in a script).
2. **Redistribute** the new cards to the same share holders and places.
3. **Keep the superseded cards** (and an old password card) until a disc
   staged after the change is burned and a restore from that disc has passed
   with the new password, **then recall and destroy them** (shred /
   incinerate). Every disc burned before the change opens only with the old
   password.
   - **Getting such a disc.** The next `lcsas stage` that stages a volume
     makes one; burn it. (If `stage` holds a last volume back for its
     minimum fill, `--partial` stages it now.) While there is nothing new
     to stage, `lcsas stage` says `No packs need staging.` and makes none:
     wait for the next backups, or run
     `lcsas --config ... stage --for-location LOCATION` for a location that
     has no discs yet (add it with `lcsas location add`). That burns every
     pack again, as a second full set of discs.
   - **Testing it.** With that disc mounted:
     `lcsas restore from-disc DISC FOLDER --password-file NEW`
     (`DISC` is where it is mounted, `FOLDER` a new, empty folder). A
     password that does not open the disc stops it at once with `wrong
     password`; `Master key decrypted successfully` shows that it does. It
     then asks for each older disc it needs, or takes them from
     `--volume-dir`. The test has passed when it ends with `Restore
     complete`.

   Note the superseded `Split ID` in your estate notes so that a stray old
   card is recognisable as void afterwards.
4. **Confirm** the new cards work end-to-end:
   `lcsas --config ... password verify --repo R --share-file CARD1 --share-file CARD2`
   (any K). Exit 0 + an `OK:` line means the new split is good. This checks
   the cards against the mirror, not against any disc: the disc test is
   step 3.

The annual READINESS drill (`docs/development/recovery/READINESS_CHECKLIST.txt` in the source repository,
"PASSWORD REDUNDANCY") runs that same `lcsas password verify` so a silent
rotation drift is caught within a year, not at restore time. It is part
of the [owner schedule](guides/occasional-tasks.md#the-monthly-and-yearly-checks).

#### A SHARE CARD IS LOST

A share card is lost, destroyed, or its share holder dies or can no longer
keep it. The cards that are left still work: any K of them rebuild the
password. What is gone is the margin: with a 2-of-3 split and one card
gone, both cards that are left are needed.

No command makes a second copy of one card. A new split makes a whole new
set of cards, and cards of two splits cannot be combined with each other.
Choose one:

1. **Keep the split as it is.** Do this only when the card is known to be
   destroyed, and the cards that are left are enough. Nothing changes on
   the discs. Note in your estate notes which card is gone. A card that
   may be in a stranger's hands brings the finder one card closer to K:
   choose 2.
2. **Split again and replace every card.**
   - Split the same password into a new, empty folder:
     `lcsas --config ... password split --repo R --output NEW_FOLDER`.
     It names the split the catalog records and asks for `yes` (#1211).
   - Give every share holder a new card, including those whose old card is
     not lost. Cards of the old split do not combine with the new ones.
   - Check any K of the new cards (K is how many the split needs):
     `lcsas --config ... password verify --repo R --share-file CARD1 --share-file CARD2`
     (one `--share-file` per card). It prints `OK:`. Given cards of
     another split than the one the catalog records, it warns.
   - Print the estate card again (`lcsas --config ... estate card --output
     FILE`).
   - **Keep the old cards** until a disc staged after the new split is
     burned and a restore from it has passed, as ROTATION step 3 says
     ("Getting such a disc", "Testing it"). Until then the newest disc
     still names the old split ID, and the heir is told to take the cards
     whose split ID the disc shows.
   - **Then take back and destroy every old card.** They still rebuild the
     password, so a stray old card is as sensitive as a new one.

### 3. Letter to Heirs

- [ ] **Write a letter** and store it with the disc binder:

---

### Template: Letter to Heirs

```
Dear [Name],

In this binder you will find backup discs containing [describe your
files — family photos, financial records, creative work, etc.].

To access the files on these discs:

1. Find the password:
   [Name WHO keeps it, never a place near these discs — "ask Ann, my
   sister", "a sealed envelope at Smith & Jones Law Firm", etc.]

2. Find the newest META disc in this binder.  It contains all the software
   needed to restore the files.  If its tools will not run, use the META
   disc burned closest in date to the data discs instead.

3. Insert the META disc into any computer — Windows, macOS, or Linux
   all work.  Open the file called START_HERE.txt — it has
   step-by-step instructions for each system.

4. For a complete walkthrough (including how to boot a free Linux USB
   stick if that turns out to be easiest), see
   source/docs/RECOVERY_GUIDE.md on the META disc, or the printed copy
   in this binder.

5. If you are not comfortable doing this yourself, take ALL the discs
   AND the password to a computer professional.  The instructions
   are on the discs — they don't need to know this system.

Important: WITHOUT the password, the data CANNOT be restored.
Keep the password safe but accessible to someone you trust.

With love,
[Your name]
[Date]
```

---

### 4. Configuration

- [ ] **Fill in the [survivability] section** of your `lcsas.toml`:

```toml
[survivability]
archive_owner = "Your Full Name"
archive_description = "Family photos, videos, and documents 2000-2025"
# NOTE: password_hints is printed VERBATIM on every disc. Write it to point
# an heir to the password WITHOUT handing it to a disc thief — name a custodian,
# not a findable cache. See DISC_CONFIDENTIALITY.md §5.
password_hints = "Sealed envelope with the family attorney (see my will)"
technical_contact = "Jane Doe (jane@example.com) or any Linux IT professional"

[defaults]
# Only if you split the password into share cards (see §2):
split = true       # mark this archive as split — prints share instructions
split_threshold = 2      # K: share cards needed to reconstruct
split_shares = 5         # N: share cards produced
```

If only some repositories' passwords are split, leave `[defaults]` alone and
set the same three keys in each split repository's own table instead; a key
set there overrides `[defaults]` for that repository only:

```toml
[repos.photos]
mirror_path = "/mnt/mirror/photos"
password_file = "/root/passwords/photos.txt"
split = true       # only this repository's password is split
split_threshold = 2
split_shares = 3

[repos.documents]      # no split: an ordinary password
mirror_path = "/mnt/mirror/documents"
password_file = "/root/passwords/documents.txt"
```

Keep each password file to one line.  rustic and every LCSAS reader use only
the first line as the password, and `lcsas config check` warns about a file
with more than one.  Use seven random words, which a person can copy from a
card and type: step 3 of `docs/guides/getting-started.md` has the command.

This information is automatically written to `START_HERE.txt` on every
disc you burn — so your heirs can read it even without this document.
When a password is split, each data disc's `START_HERE.txt` says which backup
sets are split, and `PASSWORD_INFO.txt` has the two-step share-reconstruction
steps for a restore that does not ask for the cards.  Every data disc also
carries `combine_shares.py`, so share cards can be combined with no META disc.

### 5. Periodic Maintenance

- [ ] **Read your discs back on schedule, and re-burn any disc that shows
  a read error.** Follow the
  [owner schedule](guides/occasional-tasks.md#the-monthly-and-yearly-checks): it says how often to read discs
  back, when to re-burn, and when to run the test restore, the drill and
  `lcsas password verify`, with the commands for each.
- [ ] **Know the long-term schedule.** Whoever holds the archive after you
  follows the [long-term schedule](workflows/verify-and-audit.md#long-term-schedule).
  Every disc carries it in `DISC_CARE.txt`, so your heirs can read it
  without this document.
- [ ] **Update your letter** when you burn new discs or move the password
- [ ] **Tell someone trusted** that these discs exist and where to find them
- [ ] **Keep a Blu-ray drive available** — as optical drives disappear from
  consumer hardware, you may need to buy a USB Blu-ray drive separately
- [ ] **If your archive uses 100 GB BDXL media, check the stored drive is
  BDXL-capable** — many ordinary BD drives are NOT, and a non-BDXL drive
  reads none of the 100 GB discs

### 6. When Blanks or Drives Are No Longer Sold

Discs do not have to be replaced because they are old. But one kind of
blank, or the drives that read it, can go off the market. That will most
likely happen first to 100 GB discs: far fewer drives read them (BDXL)
than read 25 GB and 50 GB discs.

- [ ] **Keep a spare.** Put a second drive that reads your discs with the
  offsite discs, and a few blank discs of each kind you use with it. If you
  use 100 GB discs, the drive must be a BDXL one. Each time you read the
  offsite discs, read one of them in the spare drive.
- [ ] **When you can no longer buy your blanks, change the media type.** Set
  `media_type` (or `media_types`) of the collection in `lcsas.toml` to one you
  can buy; without collections, `media_type` in `[defaults]`. Only new discs
  change. The discs you have stay good, and a restore reads both kinds.
- [ ] **When drives that read your discs become hard to find, move the data
  while you still have two that work.** Set the new media type first. Then
  burn the data again onto the new kind of disc, for every location, as in
  [Re-burn the archive onto fresh discs](guides/occasional-tasks.md#re-burn-the-archive-onto-fresh-discs).
  With collections on different media types, do one collection at a time:
  `lcsas consolidate --all --collection NAME --execute`. The data comes
  from the mirror, so the old discs are not read. Keep the old discs until
  every new one is burned and read back, and longer if you want the backups
  that were pruned from the mirror: only the old discs hold those.
- [ ] **Tell your heirs which drive the discs need**, in the letter, and that
  the spare one is with the offsite discs.

---

## If You Cannot Act, and Who Comes After the First Heir

The checklist above covers your death. Plan for these as well.

### You are alive but cannot act (illness, an accident)

- [ ] **Give one person a power of attorney that holds while you cannot act**,
  and says that it covers your computers, your data and the box where the
  offsite discs are. An executor's powers start only at death. Ask an attorney
  what your law requires.
- [ ] **Write down for that person what to do with the server:** where it is,
  who may turn it off, and that nothing is lost when it is off. The backups
  stop, and nobody has to go on burning: the discs already made stay good.
- [ ] **Say what must stay paid:** the box rent, above all. A box that is not
  paid for can be opened and emptied.

### The offsite box

- [ ] **Make sure the heir can open it.** Put the heir (or the person with the
  power of attorney) on the box contract as a co-renter or deputy, and show
  them once how it is opened. A bank may keep a box closed for weeks after a
  death, and may accept neither a power of attorney nor a will by itself: ask
  yours.
- [ ] **Never let the offsite discs be the only complete set.** The discs at
  home must restore everything too, so that a closed box is a delay and not a
  loss. `lcsas location list` must show no location behind for long.
- [ ] Put in the letter: which bank, which box, where the key is, who may open
  it. Keep that out of `lcsas.toml`: the location's name is printed on discs.

### The heir is gone too

- [ ] **Name a second heir**, and a third person who knows that the archive
  exists. One accident can take two people of one household: choose someone who
  does not live with you.
- [ ] **Give the second heir a way to the password that does not pass through
  the first.** With one password card, that is a second card in another place.
  With share cards, count without the first heir's card: the cards left must
  still be as many as the split needs.
- [ ] **File a copy of the letter and the estate card with your will.** The
  estate card holds no secret. The executor then learns of the discs even if
  nobody else is left.
- [ ] **Look at the names once a year**, with the yearly check of the cards:
  are they alive, willing, and at the same address?

---

## No Independent Security Review

LCSAS v1.0 ships without an independent security review. No outside
person has reviewed LCSAS's own code, including the code that handles the
crypto: the tier-1 C reader's decryption and authentication (scrypt, AES,
Poly1305), the tier-3 Python reader's decryption and authentication, and
the SLIP-0039 share code (in Python and in the `lcsas-shares` C binary).
The 2026-06 audit was self-graded. The encryption format itself is not
LCSAS's: it is restic's repository format, which rustic also uses.

Why this is acceptable:

- **A reader bug fails loudly.** Every blob is authenticated (a Poly1305
  MAC and a SHA-256 hash), so a bug in a reader's decryption or
  authentication makes the restore reject data instead of restoring wrong
  data. Tier 2 (rustic) and tier 2b (stock restic) share none of the
  readers' code.
- **Tier 2b is the hedge.** It restores with no LCSAS code at all. The
  steps are in `recovery/docs/RESTORE_STANDARD_TOOLS.txt`.
- **The silent risk is the share code.** A bug there could write share
  cards that do not rebuild the password. The yearly `lcsas password verify` in
  the [owner schedule](guides/occasional-tasks.md#the-monthly-and-yearly-checks) tests
  exactly that: it rebuilds the password from the cards and checks that it
  unlocks the repository.

---

## Quick Reference: What's on Each Disc

Every disc has a `START_HERE.txt`: open that first. The files of a data disc
and of the META disc are listed in [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md),
Appendix B. In short:

- A **data disc** holds encrypted backup data, the disc catalog (which disc
  holds what) and the pages an heir reads: `START_HERE.txt`,
  `RESTORE_INSTRUCTIONS.txt` and `PASSWORD_INFO.txt`.
- The **META disc** holds the restore programs for Linux, macOS and Windows
  (`restore.sh`, `restore.bat`) and the LCSAS source. It holds no catalog and
  no backup data.

> **Print and include** `docs/RECOVERY_GUIDE.md` in your disc binder.
> It covers all restore scenarios step by step, including how to get
> Linux and what to do if something goes wrong.
