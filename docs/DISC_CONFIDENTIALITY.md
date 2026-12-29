# Disc confidentiality — the stolen-disc threat model

> **One-line version:** A thief holding any single LCSAS data disc gets the
> archive's whole *catalog* in plaintext (without the snapshots' source
> folders, tags and descriptions) and every repository's *password-locked*
> key files. They do **not** get your file contents unless they also guess
> your password. The only thing standing between a stolen disc and your data
> is the strength of that password — so make it long and random, and choose
> where discs and cards are kept as if every disc carries this inventory;
> every data disc does.

This document is the deliberate, written threat model for **confidentiality**
of a burned LCSAS disc (restorability findings live elsewhere). It exists so
that an owner choosing where to store discs and cards can weigh the
tradeoff with eyes open. It is referenced from `docs/ESTATE_PLANNING.md`,
`docs/history/SURVIVABILITY_AUDIT_2026-02.md`, and `recovery/docs/TIERS.txt`, and is bundled on
every META disc.

---

## 1. What someone holding ONE disc learns (plaintext)

Every data disc carries, for **every repository** in the archive, the
following in the clear. The META disc carries the same key files and
`password_hints`, but no catalog.

- **The disc catalog** (`catalog.db`, a SQLite copy of the whole catalog
  on every data disc, current as of that disc's staging). That includes:
  - every repository's **name and id** (its mirror path is blank, see §2),
    and since v1.0.0-rc18 the **date its last password change was recorded**
    (`key_changed_at`; what that tells a finder is in §4);
  - every snapshot's **id, time and hostname**, and which repository it
    belongs to;
  - every **disc label**, volume uuid, media type, size and status;
  - every **pack's hash and size**, and which disc holds it;
  - every **location name and description**, and the full map of **which
    disc is where**, with each disc's **media serial** and **notes**;
  - the **volume_events audit trail** (dates, locations, free-text details);
  - the **burn sessions** (id, date, media type, status) and which
    volumes each one staged;
  - every recorded **password split**: K of N and the SLIP-0039 id
    (`key_escrow`), never a share or the password.
- **Every repository's rustic `keys/` directory** — the scrypt-wrapped master
  keys. The key-file JSON additionally carries the **plaintext `username` and
  `hostname`** of the machine that created the repository (a content-addressed
  artifact; see §6).
- **The owner's `password_hints`**, printed verbatim into `START_HERE.txt`
  and `PASSWORD_INFO.txt` on every disc.
- **Each repository's `LCSAS_BACKUP_SET.txt`** (its id, name and split K/N) and
  the disc's `VOLUME_INFO.txt` / `volume_info.json` (label, pack hashes,
  repository ids).
- **Each repository's `LCSAS_PACKS.txt`** (#1231): every pack of the set on a
  disc, by its hash, with its size and the labels of the discs that hold it.
  The disc catalog already holds the same (`packs`, `volume_packs`,
  `volumes`), so it discloses nothing new; it is in plain text so restore
  tiers 2 and 2b can read it with no SQLite.
- **`metadata/RETIRED_SETS.txt`** (#992): each retired repository's id and
  name, its last disc's label and the date that disc was prepared.
  When the locations hold different newest discs of a retired set,
  `VOLUME_INFO.txt` and `START_HERE.txt` name each of those locations
  beside its disc (#1018); the disc catalog already holds every location
  name.
- **`START_HERE.txt` and `CONFIG_SUMMARY.txt`**: the archive owner,
  description and technical contact when the config sets them, and every
  configured repository's name and key id. Filesystem paths are left out.
  The META disc's copies of these two list no repository.
- **`PASSWORD_INFO.txt`**: every configured repository's name and key id,
  and the **base name of its password file** (`family.txt`, not the
  folder it is in). This is by decision (#816): the name stays. So do
  not put the password, or a hint to it, in that file name.
- **File modification times.** The pack files and each repository's
  index, snapshot and key files keep the times they were written on the
  mirror, and the disc records them. They show when each backup ran,
  much as the catalog's snapshot times do.
- **On discs made before v1.0.0-rc10 only: Python `.pyc` files.** The
  LCSAS source copied to a data disc (`lcsas_src/`, on discs made before
  v1.0.0-rc18), and the bundled
  Python on a META disc, could carry `__pycache__/*.pyc` files. Each one
  records the full path of the file it was compiled from on the computer
  that made the disc, which shows a user name and a folder layout.
  Discs made since leave all `.pyc` files out (#815).

In short: a single disc reveals your whole backup *topology* — what
repositories exist, how big they are, when they were backed up, from which
computer, and where every disc is kept — and hands the attacker the locked
door (the wrapped keys) to attack offline at leisure.

## 2. What they do NOT get

- **Your actual file contents.** Pack data is encrypted with AES-256 and
  authenticated (Poly1305 / HMAC-SHA-256); the audited crypto is sound. The
  packs are useless without the repository password.
- **The password itself.** It is never written to any disc. From each
  mirror's `keys/`, `index/` and `snapshots/` folders a disc carries
  only rustic's own files, those named by a 64-character id (#1200), so
  a password file kept there stays off the disc. `lcsas stage`,
  `lcsas consolidate --execute` and `lcsas meta build` refuse to run
  while a `password_file` is inside a mirror, and `lcsas config check`
  reports it as an error.

  **Discs staged, and META discs built, by an LCSAS older than
  v1.0.0-rc16** carry every file those folders held: if a password file
  was kept there, it is on those discs in plaintext (§4).
- **The snapshots' source folders, tags and descriptions** (#733). They are
  only inside rustic's own snapshot files (`metadata/<repo>/snapshots/`),
  which are encrypted under the repository password. The disc catalog has
  the columns, but blank: `[]` for paths and tags, an empty description.
  Every restore tier reads a snapshot's folders and tags from the encrypted
  snapshot file once the password is given (none reads the description),
  so restore loses nothing. The owner's master catalog keeps them.

  **Discs staged by an LCSAS older than v1.0.0-rc9** still carry the source
  folders, tags and descriptions in their disc catalog, in plaintext.
  Destroying those discs is the only way to remove them (§4).
- **The catalog's paths of the computer that staged the disc** (#958):
  each mirror's path, each burn session's staging folder and each
  staged ISO's path. The disc catalog has the columns
  `repositories.mirror_path`, `burn_sessions.staging_dir` and
  `session_volumes.iso_path`, but blank.
  No restore tier reads them. The owner's master catalog keeps them;
  the config's `[repos.<name>] mirror_path` is where a mirror is, and
  on a catalog rebuilt from discs the next `lcsas scan` writes each
  mirror path again from the config.
  An ISO image check (`lcsas verify LABEL --iso`, `verify --all --iso`)
  names the ISO in its volume event by its file name only (#1202).
  Before schema v12 it wrote the ISO's full path there (`ISO verify:
  <path>`); the disc catalog cuts such a path to its file name.

  **Discs staged by an LCSAS older than v1.0.0-rc12** still carry those
  three paths in their disc catalog, in plaintext; discs staged before
  schema v12 may also carry the full path of an ISO checked with
  `verify --iso` in a volume event.
- **The mirror path of a repository a META disc does not bundle**
  (#1201). The META disc's `volume_info.json` names such a repository
  under `repo_metadata.not_bundled` with its id and the reason, not its
  mirror path; `meta build` prints the path for the owner. META discs
  built by an LCSAS older than v1.0.0-rc16 carry that path.

So the entire confidentiality of your *data* reduces to one question: can the
attacker guess the password?

## 3. The single defense: password entropy vs. offline guessing

Because the wrapped key files are on every disc, an attacker can run an
**unlimited, offline, parallel brute-force** against the password — forever,
on hardware that only gets faster. There is no rate limit, no lockout, no
server to take offline. The Key Derivation Function is the only speed bump:

```
scrypt(password, salt, N, r, p, dkLen=64)
```

Each key file records its own `N`, `r`, `p` (see `docs/RESTIC_FORMAT_SPEC.md`
§3). Measured 2026-10-20 (§7): **rustic 0.11.2, which writes LCSAS's
repositories, records `N=2^17` (131072), `r=8`, `p=1`**, i.e. 128 MiB of memory
and about 0.7 s of one CPU core per guess. restic 0.19 calibrates per host and
wrote `N=2^15`, `r=8` with `p=1` or `p=2` (32 MiB, 0.17–0.31 s). Being
memory-hard blunts GPU/ASIC speedups, but it is *not* a substitute for password
entropy over a multi-decade horizon.

### Entropy guidance (from the measurements in §7)

| Password entropy | Cost to search half the space at rustic's parameters (§7) |
|---|---|
| ~40 bits (e.g. a short human-chosen password) | ~10^4 core-years: about a year for a ten-thousand-core attacker today, and cheaper every decade. Treat as **broken** over the archive's lifetime |
| ~60 bits | ~10^10 core-years: out of reach today; erodes with hardware over decades |
| **≥ 90 bits** (≈ 7+ EFF-diceware words) | ~10^19 core-years: **out of reach through the 2060s** under any plausible scaling. Recommended |

**Recommendation:** generate the password — do not invent it. Use a
**diceware passphrase of 7 or more words** (≈ 90 bits) or an equivalent random
string from a password manager. `lcsas stage`, `lcsas password card` and
`lcsas password split` warn of a password that is easy to guess, and go on:
one shorter than 20 characters, one of fewer than 6 different characters, or
one of a single kind of character (only digits, say) shorter than 24. Six or
more different words, with spaces or dashes between them, are never too short.
These are plain rules, not a measure: a poor password can pass them.

**The weakest key file decides.** Each file in a repository's `keys/` is
another password that opens the same data, and every disc carries them all.
When a repository has more than one, `lcsas stage` and `lcsas password verify`
say which of them the password in use does not open (#1220).

## 4. Immutability = no rotation

**A burned disc is permanent.** Changing your repository password later does
**nothing** for discs already in the wild: their old, password-locked key
files remain valid forever and reconstruct the *old* password. There is no
"revoke" for an already-burned disc. A password change without the last step,
`key remove` of the old key file, protects nothing at all: every new disc
then carries the old key file too, and the old password opens it.

It also does nothing for **later** backups against someone who holds an old
disc and the old password. A password change (`rustic key add`, then `key
remove`) re-wraps the same master key under a new password; the master key
itself does not change. So the old key file on an old disc, opened with the
old password, plus the index and snapshots of any newer disc, decrypts
everything backed up after the change as well (#956). Only a new repository,
with a new master key, starts a clean break.

A disc staged after a password change also says when the change was recorded
(§1). With the volumes' dates and the locations in the same catalog, that
shows which older discs may still open with the old password, and where they
are kept. The date stays on the disc on purpose: with it, `lcsas status` can
name those locations on a catalog rebuilt from discs too (#1302). So when a
password has leaked, give the older discs a safe place, or destroy them, and
do not count on nobody knowing which they are.

The only true revocation for a leaked or weak password is the **physical
destruction of every disc** that carries the affected key files.
Plan accordingly: the password you burn is, in practice, the password those
discs will carry for their entire physical lifetime (for decades; no media
lifetime, M-DISC included, is proven).

## 5. Where to keep discs and cards

- **Treat every disc as carrying the full inventory in §1** when choosing
  offsite locations or places for cards. A disc in a given place exposes that
  place to whatever §1 reveals.
- **Never store a share card (or the password, or a password card) *with*
  a disc.** Password/data separation is the whole point: a thief who gets both
  a disc and the password (a password card, or K share cards) has everything.
- **`password_hints` is printed on every disc.** Write it so an heir can
  *locate* the password without a thief being *handed* it — name a custodian,
  not a findable cache. Good: "Sealed envelope with the family attorney (see
  my will)." Bad: "USB in safe deposit box #1234 at First National Bank."

## 6. Why the keys are on every disc anyway (a documented decision)

The wrapped key files ride on every disc, and the full catalog on every data
disc, **on purpose**: it is the *single-disc restore* property. An heir who
finds any one data disc — plus the password — can restore, with no central
server and no other disc required. For this system, **restorability is the
bar**, and it is deliberately chosen over confidentiality of the metadata
and the wrapped (not bare) keys. This is a tradeoff made with intent, not an accident:

- The bare key is *never* exposed; only the scrypt-wrapped form is, and it is
  only as weak as the password protecting it (§3).
- The plaintext catalog is metadata, not file contents.

The snapshots' source folders, tags and descriptions are the exception:
newly staged discs carry them only encrypted (§2, #733). That costs no
restorability. Every other column stays, so every already-burned data disc
and every new one carries the rest of the catalog in plaintext. The decision
not to redact more is recorded in §8.3.

Key files and their plaintext `username`/`hostname`: rustic 0.11.2 writes
**neither** field (measured, §7), so a repository LCSAS created carries none.
Only a repository first initialised by restic does (restic 0.19 writes
`username`, `hostname` and `created`). Rewriting those bytes would change the
file's SHA-256, which restic uses as the file's name, so a scrub means renaming
every key file on every future disc. It isn't done.

## 7. Measured numbers

Measured 2026-10-20 with `tools/kdf_bench.py` (FUP-03 Part 2, #489). The
parameters come from key files freshly written by `rustic init` (v0.11.2;
two repositories, both identical) and `restic init` (v0.19.0; three
repositories, which calibrated to `p=1` once and `p=2` twice). Each value
below is the fastest of seven guesses on **one core** of an Intel Westmere
E56xx (2010-era) VM, using
OpenSSL's scrypt through Python `hashlib`. A modern core is a few times
faster. An attacker multiplies by the cores, or the memory bandwidth, they can
afford.

| writer | N | r | p | memory/guess | s/guess | guesses/core-s |
|---|---|---|---|---|---|---|
| rustic 0.11 (LCSAS) | 131072 | 8 | 1 | 128 MiB | 0.706 | 1.4 |
| restic 0.19 (calibrated) | 32768 | 8 | 1 | 32 MiB | 0.170 | 5.9 |
| restic 0.19 (calibrated) | 32768 | 8 | 2 | 32 MiB | 0.312 | 3.2 |

Core-years to search **half** of a password space (the expected cost):

| entropy | guesses | rustic N=2^17 | restic N=2^15, p=1 |
|---|---|---|---|
| 40 bits | 5.5e11 | 1.2e4 | 3.0e3 |
| 50 bits | 5.6e14 | 1.3e7 | 3.0e6 |
| 60 bits | 5.8e17 | 1.3e10 | 3.1e9 |
| 70 bits | 5.9e20 | 1.3e13 | 3.2e12 |
| 80 bits | 6.0e23 | 1.4e16 | 3.3e15 |
| 90 bits | 6.2e26 | 1.4e19 | 3.3e18 |

Re-run with `tools/kdf_bench.py` (defaults), `--params N,r,p`, or
`--keys-dir <repo>/keys` for the parameters a given repository actually
records.

## 8. Findings from the Part 2 audit (2026-10-20, #489)

### 8.1 Repositories of different people

**Every data disc carries every repository's** catalog rows: repository names
(not mirror paths, since #958), every snapshot's id, time and hostname, locations, and the
volume map. It also carries every repository's wrapped keys and encrypted
metadata. So whoever holds one data disc sees every repository's metadata,
and can brute-force any repository's password offline (§3). Repositories
share volumes, so no binpack setting changes that. A stage keeps each
repository's packs together on few discs (#1302), so that a restore needs
few of them; the metadata is on every disc all the same.

**Collections** (`stage --collection`, #701) do not change it either. A
collection chooses which repositories' packs go to its location, but each
of its discs still carries the whole disc catalog and every repository's
encrypted metadata (index, key and snapshot files), not only those of the
collection's own repositories. Whoever holds a disc of one collection sees
the names, sizes and snapshot times of the repositories of every other
collection. The owner accepted that on 2026-11-13 (#733), on condition that
the snapshots' source folders, tags and descriptions are not readable
without the password (§2).

That is why an archive has one owner, who holds every repository's password.
People who need privacy from each other keep separate archives.

A binpack setting that keeps each repository on its own volumes was proposed.
Decided against (#491): each repository is encrypted with its own password,
keeping repositories on separate discs costs extra discs, and people who need
privacy from each other keep separate archives.

`PASSWORD_INFO.txt` says that one password opens every repository only when
every repository names the same password file. Otherwise it says that each
repository has its own password (#491).

### 8.2 Shamir share cards and discs

SLIP-0039 is Shamir sharing: any **K−1 cards reveal nothing about
the password except roughly how long it is**: the number of words on a card
gives its length (`SHARE_FORMAT.md` §1, "How many words a card has"), which
helps nobody against a strong password (§3). A disc adds only the wrapped
key, which still needs that password. So K−1 cards plus any number of discs leave an attacker exactly where §3 puts
them. `SHARE_FORMAT.md` on the META disc documents a public standard, and
knowing the format weakens nothing. The one real risk is a card stored *with* a
disc; §5 and `ESTATE_PLANNING.md` already forbid that.

### 8.3 Decision: keep the full catalog on every data disc

Decided per the charter's default ("keep full catalog, document it"). A
redacted disc catalog would cost restorability:
- `db/rebuild.py` rebuilds a lost master catalog from discs by merging their
  `locations`, `volume_events` and snapshot rows. Redacting them means a
  rebuilt catalog no longer knows where the other discs are kept or what
  happened to each volume.
- The swap prompts and restore planning need the pack → volume map.
- Every data disc already burned keeps the full catalog anyway (§6).

One redaction costs nothing, and is made (#733, owner decision 2026-11-13):
the snapshots' `paths`, `tags` and `description` are blank in every disc
catalog staged since. No restore tier reads them from the catalog; the
tiers read paths and tags from rustic's encrypted snapshot files. A
catalog rebuilt from such discs has the snapshot rows with those columns
blank; the rebuild fills them from an older disc that still has them, and
the next `lcsas scan` writes paths and tags again from rustic. Snapshot
hostnames stay on the disc for now.

A second costs nothing either, and is made (#958, owner decision
2026-11-23): the burning computer's paths (`repositories.mirror_path`,
`burn_sessions.staging_dir`, `session_volumes.iso_path`) are blank in
every disc catalog staged since. On a catalog rebuilt from such discs, a
burn session's staging folder and ISOs read as "not on this computer"
(`lcsas burn --session` says so, `stage --clean` and `session abort`
remove nothing), and each mirror's path comes from the config.

The mitigations stay as they are: opaque repository and location names, and
custodian-style `password_hints` (§5). Revisit only as an explicit opt-in if
an owner needs per-disc metadata confidentiality.
