"""Restore journeys (#895): one list of what a person at the keyboard does,
run through both ``restore.sh`` and ``restore.bat``.

``restore.sh`` and ``restore.bat`` implement the same questions twice
(the newest data disc, the set menu, the password, the share cards,
"another set?") and must behave alike for the person answering them.
Each script's own tests drive it with its own fixtures; nothing ran the
same journey through both, so differences surfaced as drill findings
(#627).  Here a journey is data:

- :class:`Journey`: the archive (real rustic sets, burned by the real
  pipeline, unpacked into folders standing in for discs), the lines
  typed, and what must hold afterwards (:class:`Expect`).
- The questions are matched by key phrases per script
  (:data:`PROMPTS`), so the wording may differ while the sequence may
  not.  ``asked`` is that sequence of keys.
- ``differs`` holds, per script, the expectations that differ on
  purpose, each naming the :data:`DIFFERENCES` entry that explains it.
  An entry marked ``deliberate=False`` was found by these journeys and
  is not in #895's list: it is for the owner to decide, not to fix here.

Two drivers return the same :class:`JourneyResult`:

- :func:`run_journey_sh`: ``restore.sh`` from the META disc folder under
  a pseudoterminal, with ``tests/e2e/restore_sh_driver.py``'s
  ``drive_restore``.  The one drive is a folder in ``LCSAS_MOUNT_DIRS``;
  a disc goes in by renaming its folder onto the drive, as
  ``tests/integration/test_interactive_restore.py`` does.
- :func:`run_journey_bat`: ``restore.bat`` under wine, with the prefix
  and the one-answer-per-prompt runner of
  ``tests/recovery_hardening/test_restore_bat_journey_wine.py``.  The
  one drive is D:; a disc goes in by pointing D: at its folder.

Harness limits (not differences between the scripts):

- wine's cmd does not end a batch at ``(goto)``, so restore.bat's
  relaunch from the META disc cannot run here (see ``:relaunch`` in
  restore.bat).  The batch driver lays the tools folder out as the copy
  does and starts the copy in it with ``LCSAS_RELOCATED=D:\\``, as the
  relaunch line does; "tools folder removed" is then the ``.done`` the
  copy leaves for the relaunch line to act on.  For the same reason a
  journey that carries on (:class:`Leg`) runs the Desktop launcher with
  its ``(goto) 2>nul & `` taken out, as test_restore_bat_journey_wine
  does.  Real cmd runs both lines only in CI's windows-e2e job.
- Tier 1's disc questions are answered by the drivers (the disc it
  names goes in), and are not part of ``asked``: they are the same
  program's in both scripts, and how many there are depends on where
  the burn put the packs.  ``disc_prompts`` counts them.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from tests.contract.exit_codes import ScriptExit

REPO_ROOT = Path(__file__).resolve().parents[2]
BAT_TRIPLE = "x86_64-pc-windows-gnu"
WIN_PROGRAMS = ("lcsas-restore.exe", "lcsas-shares.exe", "lcsas-ecc.exe")

#: A share word no card has: typed in place of a card's fifth word.
TYPO_WORD = "zqzq"
#: A password no set has.
WRONG_PASSWORD = "not-the-password-1"
#: A valid share card of a split no archive here has: the SLIP-0039
#: test vector "Valid mnemonic without sharing (128 bits)"
#: (tests/fixtures/keyshare/vectors.json).  Valid alone, so a script
#: can tell it only by its first two words, which are its split's.
OTHER_SPLIT_CARD = ("duckling enlarge academic academic agency result length "
                    "solution fridge kidney coal piece deal husband erode duke "
                    "ajar critical decision keyboard")


# ── What the person types ───────────────────────────────────────────


@dataclass(frozen=True)
class Newest:
    """Put the newest data disc in the drive, then ENTER."""


@dataclass(frozen=True)
class Pick:
    """Choose the backup set called ``name`` at the set menu."""

    name: str


@dataclass(frozen=True)
class Password:
    """The password of the set ``name`` (a wrong one when ``wrong``)."""

    name: str
    wrong: bool = False


@dataclass(frozen=True)
class Card:
    """The words of share card ``n`` of the set ``name``, on one line;
    with ``typo``, its fifth word replaced by :data:`TYPO_WORD`; with
    ``numbered``, each word after its number, as the card prints them
    (#955: "1 change 2 marathon ..."); with ``short``, each word cut to
    its first four letters, in capitals, as lcsas-shares also reads it
    (#966)."""

    name: str
    n: int
    typo: bool = False
    numbered: bool = False
    short: bool = False


@dataclass(frozen=True)
class OtherCard:
    """A share card of another split (:data:`OTHER_SPLIT_CARD`), typed
    at a card question (#966)."""


@dataclass(frozen=True)
class Rebuilt:
    """The password of the set ``name`` as the person rebuilt it by
    hand, as the share card's fallback says: the META disc's
    ``lcsas-shares`` run on the printed cards ``cards`` (card numbers),
    and what it printed typed (#955)."""

    name: str
    cards: tuple[int, ...] = (1, 2)


@dataclass(frozen=True)
class Folder:
    """The folder typed at a folder question: the ``n``-th restore
    folder of the run (1: the first, 2: another, ...).  Optional: a
    folder question with no :class:`Folder` next in ``typed`` is
    answered with folder 1 by the driver (#953)."""

    n: int = 1


@dataclass(frozen=True)
class Insert:
    """Put a disc in the drive at the newest data disc question (or at
    the question an older disc asks, #952), then ENTER: ``"oldest"``,
    the oldest data disc of the archive; ``"newest"``; ``"foreign"``,
    the disc of another archive (:attr:`Archive.foreign`); or
    ``"none"``: the disc in the drive taken out, and none put in.
    ``answer``: typed before the ENTER (as S, after the disc is in)."""

    which: str
    answer: str = ""


Typed = (str | Newest | Pick | Password | Card | OtherCard | Rebuilt | Folder
         | Insert)
NEWEST = Newest()


@dataclass(frozen=True)
class Snapshot:
    """On the command line: the start of the id of the set ``name``'s
    snapshot, as ``--list-snapshots`` prints it."""

    name: str


@dataclass(frozen=True)
class PasswordFile:
    """On the command line: the path of a file that holds the set
    ``name``'s password (the driver writes it, in the script's own
    path form)."""

    name: str


Arg = str | Snapshot | PasswordFile


# ── The questions, by key phrase per script ─────────────────────────


@dataclass(frozen=True)
class Phrase:
    """One question: the regex that ends it on each script's screen
    (None: that script never asks it).  ``key`` may name the regex's
    group ``n`` (``"card {n}"``).  ``by_driver``: the driver answers it
    (a disc, the folder restore.bat asks for, a pause), not ``typed``."""

    key: str
    sh: str | None
    bat: str | None
    by_driver: bool = False


#: Tier 1's disc question (the same program under both scripts): its
#: box ends with the abort line, perhaps a note, the frame, then "> ".
TIER1_BOX_END = r"Type 'q' then ENTER to stop for now\.[\s\S]*?\n\+-+\+\r?\n> "

#: The share card question, the same words in both scripts (#1002).
_CARD_QUESTION = (
    r"Share cards typed so far: (?P<n>\d+) of the \d+ needed\.\r?\n"
    r"Type the words of any share card you have not typed yet, on one line,\r?\n"
    r"then ENTER \(or Q to quit\)\.")

#: The question after a share card with a mistake, the same words in
#: both scripts (#1029 item 2); "the lines above" when the first card's
#: word count is said too (rc14 Q2).
_CARD_AGAIN = (
    r"That share card was not typed right: "
    r"(?:the line above says|the lines above say) where\.\r?\n"
    r"Check each word against the card and type it again, on one line,\r?\n"
    r"then ENTER \(or Q to quit\)\.")

PROMPTS: tuple[Phrase, ...] = (
    Phrase("newest data disc", sh=r"ENTER, S or Q: ", bat=r"Newest data disc: "),
    # rc14 Q10: a data disc is in at the start: named, and ENTER keeps
    # it.  (restore.bat's prompt is the newest data disc question's, so
    # this match starts earlier and wins.)
    Phrase("highest data disc",
           sh=r"Otherwise put in the higher one, then press ENTER\. ",
           bat=r"Otherwise put in the higher one, then press ENTER\.\r?\nNewest data disc: "),
    # #952: the disc put in knows fewer backups of a set than the copy in
    # hand (the META disc's, or one read from a newer disc).
    # ENTER looks again, O restores this disc's older backup, S keeps
    # the copy in hand (#1002: no key with two meanings).
    Phrase("fewer backups",
           sh=r"ENTER, O, S or Q: ",
           bat=r"ENTER, O, S or Q: "),
    Phrase("which set",
           sh=r"Choose a backup set \(number or name\): ",
           bat=r"Which one do you want to restore\? \[\d+\]: "),
    # The second line of sh: the folder for another backup set (#953).
    # Both scripts ask it after the set menu (owner, #984).
    Phrase("folder",
           sh=(r"(?:Restore to which folder\? \(ENTER: [^)\r\n]*; Q then ENTER: stop\): "
               r"|Folder to restore it into \(ENTER: [^)\r\n]*; "
               r"Q then ENTER: no other set\): )"),
           bat=r"Restore to which folder\? \[[^\]\r\n]*\]: ", by_driver=True),
    Phrase("password", sh=r"(?<![a-z])Password: ", bat=r"(?<![a-z])Password: "),
    # The share card question (#1002): it names no card by a number (a
    # card's own heading is "Share : 3 of 3"), only how many are typed.
    # The same two lines in both scripts; ``n`` is that count.
    Phrase("card, {n} typed",
           sh=_CARD_QUESTION + r"\r?\n> ",
           bat=_CARD_QUESTION + r"\r?\nWords of the card: "),
    # #1029 item 2: after a card with a mistake, the lines that say so
    # are the question (not "any share card you have not typed yet").
    Phrase("card again",
           sh=_CARD_AGAIN + r"\r?\n> ",
           bat=_CARD_AGAIN + r"\r?\nWords of the card: "),
    Phrase("another set",
           sh=r"Restore another backup set from these discs\? \[y/N\] ",
           bat=r"Restore another backup set from these discs\? \[y/N\]: "),
    Phrase("overwrite",
           sh=r"Type YES to overwrite, anything else to stop: ",
           bat=r"Type YES to overwrite, anything else to stop: "),
    Phrase("space", sh=r"Carry on anyway\? \[y/N\] ", bat=r"Carry on anyway\? \[y/N\]: "),
    # Asked when the folder restored into is on tmpfs: a pytest temp
    # folder there is fine, so the driver says y (as
    # test_interactive_restore does), and the journey does not depend on
    # where the host keeps its temp folders.
    Phrase("ram", sh=r"Continue restoring into RAM anyway\? \[y/N\] ", bat=None,
           by_driver=True),
    Phrase("disc", sh=TIER1_BOX_END, bat=TIER1_BOX_END, by_driver=True),
    Phrase("pause", sh=None, bat=r"Press any key to continue[^\r\n]*", by_driver=True),
)

_COMPILED: dict[str, list[tuple[Phrase, re.Pattern[str]]]] = {
    script: [(p, re.compile(getattr(p, script))) for p in PROMPTS
             if getattr(p, script) is not None]
    for script in ("sh", "bat")
}


@dataclass(frozen=True)
class Hit:
    """A question found on the screen."""

    key: str
    start: int
    end: int
    by_driver: bool


def find_prompt(text: str, pos: int, script: str) -> Hit | None:
    """The first question in ``text[pos:]`` (``script`` "sh" or "bat")."""
    best: Hit | None = None
    for phrase, rx in _COMPILED[script]:
        m = rx.search(text, pos)
        if m is None or (best is not None and m.start() >= best.start):
            continue
        key = phrase.key.format(n=m.group("n")) if "{n}" in phrase.key else phrase.key
        start = m.start()
        if phrase.key == "disc":
            # From the frame line above the box's text, as
            # restore_sh_driver.PromptScanner reads it.
            box = text.rfind("\n+--", pos, m.start())
            start = box if box >= 0 else m.start()
        best = Hit(key, start, m.end(), phrase.by_driver)
    return best


_LABEL_LINE = re.compile(r"^\|\s+([A-Za-z0-9_]+)\s+\|$")


def box_labels(box: str) -> list[str]:
    """The labels tier 1's box names under "It is on any disc labelled:"."""
    i = box.rfind("It is on any disc labelled:")
    if i < 0:
        return []
    labels: list[str] = []
    for line in box[i:].splitlines()[1:]:
        m = _LABEL_LINE.match(line.strip())
        if m is None:
            break
        labels.append(m.group(1))
    return labels


# ── Differences between the scripts ─────────────────────────────────


@dataclass(frozen=True)
class Difference:
    """A way the scripts differ that a journey meets.  ``deliberate``:
    in #895's list (or an owner decision it cites); False: found here,
    for the owner to decide (filed as its own issue, not fixed here)."""

    what: str
    why: str
    deliberate: bool


DIFFERENCES: dict[str, Difference] = {
    "menu by number": Difference(
        what=("restore.bat's set menu takes a number only; restore.sh's "
              "takes a number or the set's name"),
        why=("#627 item 1, kept by the owner 2026-11-05 (menu wording and "
             "the choosing are documented per script)"),
        deliberate=True,
    ),
    "empty password": Difference(
        what=("ENTER with no password: restore.sh asks again for as long "
              "as it is pressed; restore.bat stops with exit 77 at the "
              "third empty answer in a row"),
        why=("kept (#953): cmd cannot tell an empty answer from the end of "
             "its input, so restore.bat counts them and stops, and a run "
             "whose input has ended does not ask for ever"),
        deliberate=True,
    ),
    "version": Difference(
        what=("restore.sh takes --version (and --help); restore.bat does "
              "not know them and refuses them with exit 2, listing the "
              "arguments it takes"),
        why=("kept (#953): restore.bat is double-clicked, not run with "
             "flags; RESTORE_WINDOWS.txt documents its arguments"),
        deliberate=True,
    ),
    "empty at the menu": Difference(
        what=("ENTER with nothing typed at the set menu: restore.sh asks "
              "again; restore.bat takes its default, the first set "
              "not restored yet"),
        why=("kept (#966): restore.bat shows its default in brackets "
             "([1], then the next one: #476), and cmd cannot tell an "
             "empty answer from the end of its input"),
        deliberate=True,
    ),
    "password shown": Difference(
        what=("restore.sh hides the password as it is typed, and says that "
              "nothing shows on the screen; restore.bat shows it, and says "
              "that it is shown"),
        why=("cmd has no hidden input (#607); #1002 item 3 adds restore.sh's "
             "line only"),
        deliberate=True,
    ),
    "no tier 1 on Linux": Difference(
        what=("the archive's META disc lacks the Linux tier-1 program (and "
              "for tier 2b rustic-static and the bundled restic too): "
              "restore.sh restores with rustic (tier 2) or restic (tier "
              "2b), putting the set together from the discs and asking for "
              "them with tier 1's box; restore.bat still has its Windows "
              "tier 1"),
        why=("#1231: what an heir meets when tier 1 cannot run on Linux; "
             "the questions, the end and the files restored must be the "
             "same as with tier 1"),
        deliberate=True,
    ),
    "too big to count": Difference(
        what=("restore.bat cannot compare a size of 100 TB or more with the "
              "free space (set /a counts to 2147483647 MB); it says it "
              "cannot check and asks the same question.  restore.sh "
              "compares any size and asks only when a drive is short"),
        why="cmd's set /a is 32-bit (#927)",
        deliberate=True,
    ),
}


@dataclass(frozen=True)
class Expect:
    """What must hold after a journey; None: not compared.

    ``asked``: the questions in order, by key (tier 1's disc questions
    left out).  ``restored``: the set (or sets) whose every file must be
    in the folders restored into, byte-exact.  ``tools_folder``: "removed" or
    "kept".  ``says``: regexes the output must match; ``never_says``:
    regexes it must not match.  ``disc_asked``: whether tier 1 asked for
    a disc at least once.  ``disc_session``: every disc question of tier
    1 named a disc, and each disc it named, and each the driver put in,
    was burned in that session (:attr:`Archive.session_of`, rc14 Q9).
    """

    exit: int
    asked: tuple[str, ...]
    restored: str | tuple[str, ...] | None = None
    tools_folder: str | None = None
    says: tuple[str, ...] = ()
    disc_asked: bool | None = None
    never_says: tuple[str, ...] = ()
    disc_session: int | None = None


@dataclass(frozen=True)
class Differs:
    """What one script does differently, and which :data:`DIFFERENCES`
    explain it.  Fields left None are as in the journey's ``expect``."""

    because: tuple[str, ...]
    asked: tuple[str, ...] | None = None
    exit: int | None = None
    tools_folder: str | None = None
    says: tuple[str, ...] | None = None
    #: The lines typed, when the questions differ.
    typed: tuple[Typed, ...] | None = None


class _PerScript:
    """typed_for and expect_for, for a journey and for its second leg."""

    typed: tuple[Typed, ...]
    expect: Expect
    differs: dict[str, Differs]

    def typed_for(self, script: str) -> tuple[Typed, ...]:
        d = self.differs.get(script)
        return self.typed if d is None or d.typed is None else d.typed

    def expect_for(self, script: str) -> Expect:
        d = self.differs.get(script)
        if d is None:
            return self.expect
        over: dict[str, Any] = {k: getattr(d, k)
                                for k in ("asked", "exit", "tools_folder", "says")
                                if getattr(d, k) is not None}
        return replace(self.expect, **over)


@dataclass(frozen=True)
class Leg(_PerScript):
    """The person carries on a restore that stopped: restore.sh's
    ``<tools>/resume.sh``, restore.bat's "Resume LCSAS restore.bat" on
    the Desktop.  The drive is empty when it starts."""

    typed: tuple[Typed, ...]
    expect: Expect
    differs: dict[str, Differs] = field(default_factory=dict)


@dataclass(frozen=True)
class Journey(_PerScript):
    name: str
    #: A key of :data:`ARCHIVES` or :data:`ALTERED`.
    archive: str
    typed: tuple[Typed, ...]
    expect: Expect
    #: Per script ("sh", "bat"): only for the differences above.
    differs: dict[str, Differs] = field(default_factory=dict)
    #: Extra environment for both scripts.
    env: dict[str, str] = field(default_factory=dict)
    #: On both scripts' command lines.
    args: tuple[Arg, ...] = ()
    #: Type q at tier 1's n-th disc question (1 = the first).
    quit_at_disc: int | None = None
    #: Type s ("I do not have this disc", #949) at tier 1's n-th disc
    #: question (1 = the first).
    skip_at_disc: int | None = None
    #: What happens when the person carries on.
    then: Leg | None = None
    #: A second drive holds the disc of another archive (#952).
    foreign_in_reach: bool = False
    #: Another drive holds a folder named data and nothing of LCSAS, as
    #: a second partition, a USB disk or a share may (#1175).
    plain_data_in_reach: bool = False
    #: Another drive holds a data disc with no label: folders named data
    #: and metadata, and no label in a VOLUME_INFO.txt or a
    #: volume_info.json (#1229: what both scripts still count as a data
    #: disc after #1175).
    unlabelled_in_reach: bool = False
    #: A data disc in the drive when the script starts (an
    #: :class:`Insert` ``which``), so the newest data disc question is
    #: asked about it (rc14 Q10); None: the drive is empty.
    in_drive: str | None = None
    #: restore.sh's PATH also holds the host's restic (tier 2b, #1231).
    #: restore.bat runs no tier 2b, and its PATH is left as it is.
    restic_on_path: bool = False
    #: restore.sh must find no stock restic or rustic on its PATH: one
    #: there is tier 2b, a restore program (#1171).  The journey is
    #: skipped on a host that has one in the folders of that PATH.
    no_host_reader: bool = False


# ── The archives: real rustic sets, burned, unpacked ────────────────


@dataclass(frozen=True)
class ArchiveSpec:
    """A fixture archive, built with :func:`tests.e2e.fixture_lib.
    build_windows_fixture` (rustic, the burn pipeline, the META builder).
    The first set is ``set_name``; ``others`` are smaller sets."""

    set_name: str
    file_count: int
    file_bytes: int
    others: tuple[str, ...] = ()
    splits: tuple[tuple[str, int, int], ...] = ()
    #: Sets made after the META disc was burned: on the data discs only,
    #: so a script finds them only by reading the newest data disc (#605).
    not_on_meta: tuple[str, ...] = ()


ARCHIVES: dict[str, ArchiveSpec] = {
    # One set, small: one data disc.
    "one set": ArchiveSpec("Holiday photos", file_count=3, file_bytes=32 * 1024),
    # Two sets, the second split 2-of-3; the first spans two data discs
    # and was made after the META disc (#605).
    "two sets": ArchiveSpec("Holiday photos", file_count=4, file_bytes=384 * 1024,
                            others=("Family documents",),
                            splits=(("Family documents", 2, 3),),
                            not_on_meta=("Holiday photos",)),
}


@dataclass(frozen=True)
class Altered:
    """An archive made from another by changing its data discs (or its
    META disc): the copies are the base's, then ``how``:

    - "damaged pack": a byte in the middle of the largest pack (a data
      pack) flipped, as a scratch the ECC could not repair leaves it;
    - "huge packs": every pack in each disc's catalog said to be 5 TB, so
      no disk has room for what the catalog says the set needs.  Under
      100 TB, so restore.bat's set /a can count it and compares;
    - "petabyte packs": every pack said to be 1 PB, more than set /a can
      count: restore.bat says it cannot check, and asks (#927);
    - "no restore program": the data discs are the base's, and the META
      disc is a copy with every restore program
      (:data:`RESTORE_PROGRAMS`) taken out of ``recovery/bin``, so no
      recovery tier can run.  All a script can still do is what it
      decides from the files on the discs alone, before it chooses a
      tier: the set-id rule (#1160 R1);
    - "META disc from before the retirement": for "a retired set's
      disc", the META disc a copy with the metadata of the first data
      disc, as one built then has it: it knows only the set retired
      since, and its retired-set list names none (#1218);
    - "rustic as tier 2": the META disc a copy with no Linux tier 1
      (``lcsas-restore`` of :data:`_HOST_TRIPLE`) and the host's rustic
      as its rustic-static, so restore.sh restores with tier 2 (#1231);
    - "no tiers 1 and 2": the same with no Linux rustic-static and no
      bundled Linux restic either, so restore.sh restores with a restic
      on PATH (tier 2b; the journey's ``restic_on_path``).  The Windows
      programs stay: restore.bat restores with tier 1."""

    base: str
    how: str


#: #1160 R1: the archives of the set-id rule's journeys, with no
#: restore program on the META disc (:class:`Altered`).
NO_TIER_FOREIGN = "two sessions, another archive's disc, no restore program"
NO_TIER_RETIRED = "a retired set's disc, no restore program"
#: #1218: every set of the META disc was retired after it was built.
OLD_META = "a retired set's disc, a META disc from before"
#: The restore programs, one a tier (1, 2, 2b, 3), as a META disc has
#: them in ``recovery/bin/<target>/`` (``.exe`` on Windows; ``python``
#: is a folder).
RESTORE_PROGRAMS = ("lcsas-restore", "rustic-static", "restic", "python")

ALTERED: dict[str, Altered] = {
    "one set, a pack damaged": Altered("one set", "damaged pack"),
    "one set, catalog sizes huge": Altered("one set", "huge packs"),
    "one set, catalog sizes in petabytes": Altered("one set", "petabyte packs"),
    NO_TIER_FOREIGN: Altered("two sessions, another archive's disc",
                             "no restore program"),
    NO_TIER_RETIRED: Altered("a retired set's disc", "no restore program"),
    OLD_META: Altered("a retired set's disc",
                      "META disc from before the retirement"),
    # #1231: tiers 2 and 2b on LCSAS discs.
    "one set, rustic as tier 2": Altered("one set", "rustic as tier 2"),
    "two sets, rustic as tier 2": Altered("two sets", "rustic as tier 2"),
    "two sets, no tiers 1 and 2": Altered("two sets", "no tiers 1 and 2"),
}


@dataclass(frozen=True)
class ArchiveSet:
    repo_id: str
    name: str
    name_cmd: str
    password: str
    #: {relative path: sha256} of the files backed up.
    manifest: dict[str, str]
    #: Each share card's words, card 1 first (a split set only).
    cards: tuple[str, ...] = ()
    #: Each printed share card, as ``lcsas password split`` wrote it.
    card_texts: tuple[str, ...] = ()
    #: The id of its one snapshot.
    snapshot: str = ""


@dataclass(frozen=True)
class Said:
    """What an owner command printed while an archive was built
    (rc14 Q9): its exit code, stdout and stderr; for a refused command,
    whether the catalog and the staging area were left as they were."""

    rc: int
    out: str
    err: str
    unchanged: bool | None = None


@dataclass(frozen=True)
class Archive:
    #: The META disc (a read-only folder).
    meta: Path
    #: Each data disc (a read-only folder), by label.
    discs: dict[str, Path]
    sets: dict[str, ArchiveSet]
    #: Data discs of ANOTHER archive (#952), by label.
    foreign: dict[str, Path] = field(default_factory=dict)
    #: The burn session (1, 2) of each data disc, by label, when known.
    session_of: dict[str, int] = field(default_factory=dict)
    #: What owner commands printed while it was built, by step.
    said: dict[str, Said] = field(default_factory=dict)

    @property
    def newest(self) -> str:
        return sorted(self.discs)[-1]

    def disc(self, which: str) -> Path:
        """The disc :class:`Insert` names."""
        if which == "foreign":
            return next(iter(self.foreign.values()))
        return self.discs[sorted(self.discs)[0 if which == "oldest" else -1]]


def _read_only(root: Path) -> None:
    for dirpath, _dirs, files in os.walk(root, topdown=False):
        for name in files:
            os.chmod(os.path.join(dirpath, name), 0o444)
        os.chmod(dirpath, 0o555)


def writable(root: Path) -> None:
    """Undo :func:`_read_only` (before a folder is deleted or written)."""
    if not root.exists():
        return
    for dirpath, _dirs, files in os.walk(root):
        os.chmod(dirpath, 0o755)
        for name in files:
            with contextlib.suppress(OSError):
                os.chmod(os.path.join(dirpath, name), 0o644)


def alter_archive(base: Archive, how: str, workdir: Path) -> Archive:
    """The archive ``base`` with its data discs, or its META disc,
    changed (:class:`Altered`)."""
    import sqlite3

    if how == "no restore program":
        return _without_restore_programs(base, workdir)
    if how == "META disc from before the retirement":
        return _meta_before_retirement(base, workdir)
    if how in ("rustic as tier 2", "no tiers 1 and 2"):
        return _without_linux_tier1(base, how, workdir)
    discs: dict[str, Path] = {}
    for label, disc in base.discs.items():
        discs[label] = workdir / "discs" / label
        shutil.copytree(disc, discs[label])
        writable(discs[label])
    if how == "damaged pack":
        pack = max((p for d in discs.values() for p in (d / "data").rglob("*")
                    if p.is_file()), key=lambda p: p.stat().st_size)
        data = bytearray(pack.read_bytes())
        data[len(data) // 2] ^= 0xFF
        pack.write_bytes(bytes(data))
    elif how in ("huge packs", "petabyte packs"):
        size = 5 * 10**12 if how == "huge packs" else 10**15
        for d in discs.values():
            with contextlib.closing(sqlite3.connect(d / "catalog.db")) as conn:
                conn.execute("UPDATE packs SET size_bytes = ?", (size,))
                conn.commit()
    else:
        raise ValueError(f"no such alteration: {how!r}")
    for d in discs.values():
        _read_only(d)
    return replace(base, discs=discs)


def _meta_before_retirement(base: Archive, workdir: Path) -> Archive:
    """``base`` with the META disc its owner had before the set of the
    first data disc was retired (#1218): a copy whose ``metadata/`` is
    that disc's.  Its retired-set list is there, and names no set."""
    old = base.disc("oldest") / "metadata"
    meta = workdir / "meta" / base.meta.name
    shutil.copytree(base.meta, meta, symlinks=True)
    writable(meta)
    shutil.rmtree(meta / "metadata")
    shutil.copytree(old, meta / "metadata")
    writable(meta)
    ids = {p.parent.name for p in (meta / "metadata").glob("*/keys")}
    newest = {p.parent.name
              for p in (base.disc("newest") / "metadata").glob("*/keys")}
    assert ids and not ids & newest, (ids, newest)
    listed = (meta / "metadata" / "RETIRED_SETS.txt").read_text()
    assert all(ln.startswith("#") for ln in listed.splitlines() if ln), listed
    _read_only(meta)
    return replace(base, meta=meta)


def _without_restore_programs(base: Archive, workdir: Path) -> Archive:
    """``base`` with a META disc that has no restore program
    (:data:`RESTORE_PROGRAMS`): a copy; the data discs are the base's."""
    meta = workdir / "meta" / base.meta.name
    shutil.copytree(base.meta, meta, symlinks=True)
    writable(meta)
    gone = 0
    for target in (meta / "recovery" / "bin").iterdir():
        for name in RESTORE_PROGRAMS:
            for path in (target / name, target / f"{name}.exe"):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                elif path.exists() or path.is_symlink():
                    path.unlink()
                else:
                    continue
                gone += 1
    assert gone, f"no restore program under {meta / 'recovery' / 'bin'}"
    _read_only(meta)
    return replace(base, meta=meta)


def _without_linux_tier1(base: Archive, how: str, workdir: Path) -> Archive:
    """``base`` with a META disc whose Linux programs are those of
    ``how`` (:class:`Altered`): a copy; the data discs are the base's."""
    meta = workdir / "meta" / base.meta.name
    shutil.copytree(base.meta, meta, symlinks=True)
    writable(meta)
    host = meta / "recovery" / "bin" / _HOST_TRIPLE
    assert (host / "lcsas-restore").exists(), f"no tier 1 under {host}"
    for name in ("lcsas-restore", "rustic-static", "restic"):
        path = host / name
        if path.exists() or path.is_symlink():
            path.unlink()
    if how == "rustic as tier 2":
        rustic = shutil.which("rustic")
        assert rustic, "rustic is not on PATH"
        shutil.copy2(rustic, host / "rustic-static")
    _read_only(meta)
    return replace(base, meta=meta)


def build_archive(spec: ArchiveSpec, workdir: Path) -> Archive:
    """Build ``spec`` under ``workdir`` (needs rustic and xorriso)."""
    from lcsas.keyshare import extract_mnemonic
    from tests.e2e.fixture_lib import build_windows_fixture

    fx = build_windows_fixture(
        workdir, file_count=spec.file_count, file_bytes=spec.file_bytes,
        set_name=spec.set_name, other_set_names=spec.others,
        split_sets={n: (k, m) for n, k, m in spec.splits}, meta_metadata=True,
    )
    discs_dir = workdir / "discs"
    discs: dict[str, Path] = {}
    for iso in fx.data_isos:
        dest = discs_dir / iso.stem
        subprocess.run(["xorriso", "-osirrox", "on", "-indev", str(iso),
                        "-extract", "/", str(dest)],
                       capture_output=True, check=True, timeout=300)
        discs[iso.stem] = dest
        iso.unlink()
    fx.meta_iso.unlink()
    # The META disc is the tree the builder made (and burned as is), in
    # a folder of its own: restore.sh looks for a catalog.db one and two
    # folders above itself (a META disc copied off a folder), and the
    # fixture's working catalog must not be one.
    meta = workdir / "meta" / "LCSAS_META"
    meta.parent.mkdir()
    os.rename(workdir / "meta_stage", meta)
    for p in workdir.glob("catalog.db*"):
        p.unlink()
    for fs in (fx.restore_set, *fx.other_sets):
        if fs.name in spec.not_on_meta:
            shutil.rmtree(meta / "metadata" / fs.repo_id)
    for d in (*discs.values(), meta):
        writable(d)
        _read_only(d)
    pw_files = [fx.password_file] + [workdir / f"other{i}.pw"
                                      for i in range(1, len(fx.other_sets) + 1)]
    sets: dict[str, ArchiveSet] = {}
    for fs, pw in zip((fx.restore_set, *fx.other_sets), pw_files, strict=True):
        card_texts = tuple((workdir / c).read_text(encoding="utf-8") for c in fs.cards)
        cards = tuple(extract_mnemonic(t) for t in card_texts)
        snaps = sorted(p.name for p in (next(iter(discs.values())) / "metadata"
                                        / fs.repo_id / "snapshots").iterdir())
        sets[fs.name] = ArchiveSet(
            repo_id=fs.repo_id, name=fs.name, name_cmd=fs.name_cmd,
            password=pw.read_text().strip(),
            manifest=json.loads((workdir / fs.manifest).read_text()),
            cards=cards, card_texts=card_texts,
            snapshot=snaps[0] if len(snaps) == 1 else "",
        )
    for scrap in ("mirror", "staging", "sources", "meta_stage.iso"):
        shutil.rmtree(workdir / scrap, ignore_errors=True)
    return Archive(meta=meta, discs=discs, sets=sets)


@dataclass(frozen=True)
class SessionsSpec:
    """An archive burned in two sessions by the owner's own commands
    (:class:`tests.integration.scratch_install.ScratchInstall`): one
    backup of each set, a burn, a second backup that changes every file,
    a second burn, then the META disc (#952).  So the first data disc
    knows one backup of each set, and the second disc and the META disc
    know both.  ``sets[name]`` is the latest backup;
    ``sets[f"{name}, first backup"]`` the first.  With ``foreign``, a disc
    of another archive (its own set, ``label_prefix`` OTHER) as well."""

    names: tuple[str, ...]
    foreign: bool = False
    #: Instead (#992): the set ``retired`` alone backed up and burned on
    #: the first disc, then retired (its mirror gone, its config table
    #: removed); then the sets in ``names`` backed up and burned on the
    #: second disc, and the META disc built from the catalog.  So the
    #: first disc holds only a retired set, and neither the second disc
    #: nor the META disc carries its metadata.
    retired: str | None = None
    #: Instead (rc14 Q9): the sets in ``names`` backed up once and burned
    #: in session 1, and the META disc built then.  Then the set ``late``
    #: is added (``repo add``), its password split 2 of 3 (``password
    #: split``), it is backed up in small packs that need two discs, a
    #: ``stage`` with its mirror unreadable is refused (Q6), and session
    #: 2 is staged and burned.  So the META disc knows nothing of
    #: ``late``, and only the session-2 discs hold it.  What the owner
    #: commands printed is in :attr:`Archive.said` (:data:`LATE_STEPS`).
    late: str | None = None
    #: #1176: after the second burn, one more backup of each set (every
    #: file changed) that is not staged, so it is on no disc; then the
    #: META disc is built, with the owner's config as ``lcsas meta
    #: build`` has it.  So the mirror knows three backups, and the META
    #: disc, like the second disc, only the two on burned discs.
    unburned_after: bool = False


#: #1176: the archive of :attr:`SessionsSpec.unburned_after`.
UNBURNED_AFTER = "two sessions, a backup after the last burn"

SESSIONS: dict[str, SessionsSpec] = {
    "two sessions": SessionsSpec(("documents",)),
    "two sets, two sessions": SessionsSpec(("documents", "pictures")),
    "two sessions, another archive's disc": SessionsSpec(("documents",), foreign=True),
    "a retired set's disc": SessionsSpec(("documents",), retired="photos"),
    "a set added after the META disc": SessionsSpec(("documents", "pictures"),
                                                    late="letters"),
    UNBURNED_AFTER: SessionsSpec(("documents",), unburned_after=True),
}

#: The steps of a ``late`` archive whose output :attr:`Archive.said`
#: keeps: ``repo add`` and ``password split`` of the late set, and the
#: ``stage`` refused while its mirror was an empty mount point.
LATE_STEPS = ("repo add", "password split", "stage, mirror unreadable")

#: The first backup of a set of a :class:`SessionsSpec` archive.
FIRST = "{}, first backup"


def build_sessions(spec: SessionsSpec, workdir: Path) -> Archive:
    """Build ``spec`` under ``workdir`` (needs rustic and xorriso)."""
    from lcsas.meta.builder import MetaVolumeBuilder
    from lcsas.staging.repo_marker import cmd_name
    from tests.integration.scratch_install import ScratchInstall

    if spec.retired is not None:
        return _build_retired(spec, spec.retired, workdir)
    if spec.late is not None:
        return _build_late(spec, spec.late, workdir)
    inst = ScratchInstall(workdir / "install", repos=spec.names)
    manifests: list[dict[str, str]] = []
    for n in (1, 2):
        for name in spec.names:
            # Both files new each time; one backup (one snapshot).
            (inst.data(name) / "f2.bin").write_bytes(os.urandom(9000))
            inst.backup(name, "f1.bin")
        manifests.append({name: _manifest(inst.data(name)) for name in spec.names})
        if n == 1:
            inst.add_repos()
        assert inst.lcsas("scan") == 0
        assert inst.lcsas("stage") == 0
        inst.mark_burned(inst.sessions()[-1])
    if spec.unburned_after:
        for name in spec.names:
            (inst.data(name) / "f2.bin").write_bytes(os.urandom(9000))
            inst.backup(name, "f1.bin")
    discs: dict[str, Path] = {}
    for label, tree in sorted(inst.disc_trees().items()):
        discs[label] = workdir / "discs" / label
        shutil.copytree(tree, discs[label])
    meta = workdir / "meta" / "LCSAS_META"
    meta.parent.mkdir()
    config = None
    if spec.unburned_after:
        from lcsas.config.settings import load_config
        config = load_config(inst.config)
    MetaVolumeBuilder(meta, catalog_db_path=inst.db, config=config,
                      allow_no_dvdisaster_source=True).build()
    if spec.unburned_after:
        # The META disc knows the backups of the newest disc, not the
        # one that is on no disc (#1176).
        newest = sorted(discs)[-1]
        for name in spec.names:
            on_meta = {p.name for p in (meta / "metadata" / inst.repo_id(name)
                                        / "snapshots").iterdir()}
            assert on_meta == inst.disc_snapshots(newest, name), name
            assert len(on_meta) == 2, (name, on_meta)
            assert on_meta < inst.mirror_snapshots(name), name
    sets: dict[str, ArchiveSet] = {}
    for name in spec.names:
        repo_id = inst.repo_id(name)
        password = inst.key(name).read_text().strip()
        for key, manifest in ((FIRST.format(name), manifests[0][name]),
                              (name, manifests[1][name])):
            sets[key] = ArchiveSet(repo_id=repo_id, name=name,
                                   name_cmd=cmd_name(name, repo_id),
                                   password=password, manifest=manifest)
    foreign: dict[str, Path] = {}
    if spec.foreign:
        other = ScratchInstall(workdir / "other", repos=("photos",))
        other.config.write_text(other.config.read_text().replace(
            'label_prefix = "LCSAS"', 'label_prefix = "OTHER"'))
        other.backup("photos", "f1.bin")
        other.add_repos()
        assert other.lcsas("scan") == 0
        assert other.lcsas("stage") == 0
        # (disc_trees knows the LCSAS_ prefix only.)
        for tree in (t for t in other.staging.glob("*/OTHER_*") if t.is_dir()):
            foreign[tree.name] = workdir / "foreign" / tree.name
            shutil.copytree(tree, foreign[tree.name])
        assert foreign, "the other archive staged no disc"
    for d in (*discs.values(), *foreign.values(), meta):
        writable(d)
        _read_only(d)
    return Archive(meta=meta, discs=discs, sets=sets, foreign=foreign)


def _build_retired(spec: SessionsSpec, retired: str, workdir: Path) -> Archive:
    """The archive of a :class:`SessionsSpec` with ``retired`` (#992)."""
    import re as _re

    from lcsas.meta.builder import MetaVolumeBuilder
    from lcsas.staging.repo_marker import cmd_name
    from tests.integration.scratch_install import ScratchInstall

    inst = ScratchInstall(workdir / "install", repos=(retired,))
    passwords = {retired: inst.key(retired).read_text().strip()}
    manifests: dict[str, dict[str, str]] = {}
    repo_ids: dict[str, str] = {}
    inst.backup(retired, "f1.bin")
    manifests[retired] = _manifest(inst.data(retired))
    assert inst.lcsas("repo", "add", retired, str(inst.mirror(retired))) == 0
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    inst.mark_burned(inst.sessions()[-1])
    repo_ids[retired] = inst.repo_id(retired)
    # Its mirror is gone for good: retired, and out of the config.
    shutil.rmtree(inst.mirror(retired))
    assert inst.lcsas("repo", "retire", retired) == 0
    inst.config.write_text(_re.sub(
        rf"\[repos\.{retired}\]\n(?:[^\[\n].*\n)*", "", inst.config.read_text()))
    for i, name in enumerate(spec.names, start=1):
        inst.config.write_text(
            inst.config.read_text()
            + f"[repos.{name}]\n"
            f'mirror_path = "{inst.mirror(name)}"\n'
            f'password_file = "{inst.key(name)}"\n')
        inst.key(name).write_text(f"scratch-password-{name}-{i}\n")
        passwords[name] = inst.key(name).read_text().strip()
        inst.data(name).mkdir(parents=True, exist_ok=True)
        inst.rustic(name, "init")
        inst.backup(name, "f1.bin")
        manifests[name] = _manifest(inst.data(name))
        assert inst.lcsas("repo", "add", name, str(inst.mirror(name))) == 0
        repo_ids[name] = inst.repo_id(name)
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    inst.mark_burned(inst.sessions()[-1])
    discs: dict[str, Path] = {}
    for label, tree in sorted(inst.disc_trees().items()):
        discs[label] = workdir / "discs" / label
        shutil.copytree(tree, discs[label])
    meta = workdir / "meta" / "LCSAS_META"
    meta.parent.mkdir()
    MetaVolumeBuilder(meta, catalog_db_path=inst.db,
                      allow_no_dvdisaster_source=True).build()
    assert not (meta / "metadata" / repo_ids[retired]).exists()
    sets = {
        name: ArchiveSet(repo_id=repo_ids[name], name=name,
                         name_cmd=cmd_name(name, repo_ids[name]),
                         password=passwords[name], manifest=manifests[name])
        for name in (retired, *spec.names)
    }
    for d in (*discs.values(), meta):
        writable(d)
        _read_only(d)
    return Archive(meta=meta, discs=discs, sets=sets)


def _owner_says(inst: Any, *argv: str) -> Said:
    """Run an owner command of ``inst`` and keep what it printed."""
    import io

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = inst.lcsas(*argv)
    return Said(rc=rc, out=out.getvalue(), err=err.getvalue())


#: The late set's files: two of 600 KB, in rustic packs of at most
#: 512 KiB, so its packs need more than one TEST_TINY (2 MB) disc (each
#: disc's metadata takes about 1 MB of it).
_LATE_FILES = 2
_LATE_FILE_BYTES = 600 * 1024


def _build_late(spec: SessionsSpec, late: str, workdir: Path) -> Archive:
    """The archive of a :class:`SessionsSpec` with ``late`` (rc14 Q9)."""
    from lcsas.keyshare import extract_mnemonic
    from lcsas.meta.builder import MetaVolumeBuilder
    from lcsas.staging.repo_marker import cmd_name
    from tests.integration.scratch_install import ScratchInstall

    inst = ScratchInstall(workdir / "install", repos=spec.names)
    manifests: dict[str, dict[str, str]] = {}
    # ── Session 1: the first sets, one backup each; then the META disc.
    for name in spec.names:
        inst.backup(name, "f1.bin")
        manifests[name] = _manifest(inst.data(name))
    inst.add_repos()
    assert inst.lcsas("scan") == 0
    assert inst.lcsas("stage") == 0
    inst.mark_burned(inst.sessions()[-1])
    first_labels = set(inst.labels())
    meta = workdir / "meta" / "LCSAS_META"
    meta.parent.mkdir()
    MetaVolumeBuilder(meta, catalog_db_path=inst.db,
                      allow_no_dvdisaster_source=True).build()
    # ── The late set: added, its password split, backed up.
    inst.config.write_text(
        inst.config.read_text()
        + f"[repos.{late}]\n"
        f'mirror_path = "{inst.mirror(late)}"\n'
        f'password_file = "{inst.key(late)}"\n'
        "split = true\nsplit_threshold = 2\nsplit_shares = 3\n")
    inst.key(late).write_text(f"scratch-password-{late}-late\n")
    inst.data(late).mkdir(parents=True, exist_ok=True)
    inst.rustic(late, "init")
    inst.rustic(late, "config",
                "--set-datapack-size", "256KiB", "--set-datapack-size-limit", "512KiB",
                "--set-treepack-size", "128KiB", "--set-treepack-size-limit", "256KiB")
    said: dict[str, Said] = {}
    said["repo add"] = _owner_says(inst, "repo", "add", late, str(inst.mirror(late)))
    assert said["repo add"].rc == 0, said["repo add"]
    cards_dir = workdir / "cards"
    said["password split"] = _owner_says(inst, "password", "split", "--repo", late,
                                         "--output", str(cards_dir))
    assert said["password split"].rc == 0, said["password split"]
    for i in range(1, _LATE_FILES + 1):
        (inst.data(late) / f"f{i}.bin").write_bytes(os.urandom(_LATE_FILE_BYTES))
    inst.rustic(late, "backup", str(inst.data(late)), "--as-path", f"/{late}")
    manifests[late] = _manifest(inst.data(late))
    assert inst.lcsas("scan") == 0
    # ── Q6: a stage while the late set's mirror is an empty mount point.
    mirror = inst.mirror(late)
    away = mirror.with_name(f"{late}-unmounted")
    mirror.rename(away)
    mirror.mkdir()
    before = inst.snapshot()
    refused = _owner_says(inst, "stage")
    said["stage, mirror unreadable"] = replace(
        refused, unchanged=inst.snapshot() == before)
    mirror.rmdir()
    away.rename(mirror)
    # ── Session 2.
    assert inst.lcsas("stage") == 0
    inst.mark_burned(inst.sessions()[-1])
    session_of = {label: 1 if label in first_labels else 2 for label in inst.labels()}
    discs: dict[str, Path] = {}
    for label, tree in sorted(inst.disc_trees().items()):
        discs[label] = workdir / "discs" / label
        shutil.copytree(tree, discs[label])
    card_texts = tuple(c.read_text(encoding="utf-8")
                       for c in sorted(cards_dir.glob("*-share-*-card.txt")))
    sets: dict[str, ArchiveSet] = {}
    for name in (*spec.names, late):
        repo_id = inst.repo_id(name)
        sets[name] = ArchiveSet(
            repo_id=repo_id, name=name, name_cmd=cmd_name(name, repo_id),
            password=inst.key(name).read_text().strip(), manifest=manifests[name],
            cards=tuple(extract_mnemonic(t) for t in card_texts) if name == late else (),
            card_texts=card_texts if name == late else ())
    for d in (*discs.values(), meta):
        writable(d)
        _read_only(d)
    return Archive(meta=meta, discs=discs, sets=sets, session_of=session_of, said=said)


def _manifest(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


# ── The result, and the comparison ──────────────────────────────────


@dataclass
class JourneyResult:
    script: str
    exit: int
    asked: list[str]
    disc_prompts: int
    #: Every file restored: its sha256.
    restored: set[str]
    tools_folder: str
    #: Typed lines not used (negative: questions asked after the last).
    untyped: int
    seconds: float
    output: str = field(repr=False, default="")
    #: The second leg (:class:`Leg`), when the journey has one.
    then: JourneyResult | None = None
    #: At each of tier 1's disc questions: the labels it named.
    disc_named: list[tuple[str, ...]] = field(default_factory=list)
    #: The discs the driver put in at tier 1's questions.
    disc_put_in: list[str] = field(default_factory=list)


def mismatches(journey: Journey, got: JourneyResult, archive: Archive) -> list[str]:
    """What in ``got`` differs from what ``journey`` expects of its script."""
    out = _leg_mismatches(journey.expect_for(got.script), got, archive)
    if journey.then is not None:
        if got.then is None:
            out.append("then: the restore was not carried on")
        else:
            out += [f"then: {m}" for m in _leg_mismatches(
                journey.then.expect_for(got.script), got.then, archive)]
    return out


def _leg_mismatches(want: Expect, got: JourneyResult, archive: Archive) -> list[str]:
    out: list[str] = []
    if got.exit != want.exit:
        out.append(f"exit {got.exit}, want {want.exit}")
    if tuple(got.asked) != want.asked:
        out.append(f"asked {got.asked}, want {list(want.asked)}")
    if got.untyped:
        out.append(f"{got.untyped} typed line(s) left over" if got.untyped > 0
                   else f"{-got.untyped} question(s) after the last typed line")
    wanted = (want.restored,) if isinstance(want.restored, str) else want.restored or ()
    for name in wanted:
        files = archive.sets[name].manifest
        missing = sorted(p for p, sha in files.items() if sha not in got.restored)
        if missing:
            out.append(f"{name}: not restored byte-exact: {missing}")
    if want.tools_folder is not None and got.tools_folder != want.tools_folder:
        out.append(f"tools folder {got.tools_folder}, want {want.tools_folder}")
    for rx in want.says:
        if not re.search(rx, got.output):
            out.append(f"does not say /{rx}/")
    for rx in want.never_says:
        if re.search(rx, got.output):
            out.append(f"says /{rx}/")
    if want.disc_asked is not None and (got.disc_prompts > 0) != want.disc_asked:
        out.append(f"tier 1 asked for a disc {got.disc_prompts} time(s), "
                   f"want {'some' if want.disc_asked else 'none'}")
    if want.disc_session is not None:
        if any(not named for named in got.disc_named):
            out.append(f"tier 1 named no disc at a question: {got.disc_named}")
        seen = sorted({lab for named in got.disc_named for lab in named}
                      | set(got.disc_put_in))
        other = [lab for lab in seen
                 if archive.session_of.get(lab) != want.disc_session]
        if other:
            out.append(f"tier 1 asked for {other}, not discs of session "
                       f"{want.disc_session} (named {got.disc_named}, put in "
                       f"{got.disc_put_in})")
    return out


#: How many restore folders a journey may type (:class:`Folder`).
FOLDERS = 3


def _restored_shas(*roots: Path) -> set[str]:
    shas: set[str] = set()
    for root in roots:
        if root.is_dir():
            shas |= _tree_shas(root)
    return shas


def _tree_shas(root: Path) -> set[str]:
    shas: set[str] = set()
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            h = hashlib.sha256()
            with open(os.path.join(dirpath, name), "rb") as f:
                for chunk in iter(lambda f=f: f.read(1 << 16), b""):
                    h.update(chunk)
            shas.add(h.hexdigest())
    return shas


# ── Typing ──────────────────────────────────────────────────────────


_MENU_HEAD = "This archive contains more than one backup set:"
_BAT_MENU_LINE = re.compile(r"^ {3}\[(\d+)\] (.*?)\r?$", re.MULTILINE)


def _bat_menu_number(screen: str, set_: ArchiveSet) -> str:
    """The number restore.bat's menu shows ``set_`` under (its name_cmd,
    perhaps followed by the split note, and by the note that this run
    restored it, #1008)."""
    menu = screen[screen.rfind(_MENU_HEAD):]
    for num, text in _BAT_MENU_LINE.findall(menu):
        text = text.removesuffix(" (already restored)")
        if text == set_.name_cmd or text.startswith(set_.name_cmd + " (password split"):
            return num
    raise AssertionError(f"{set_.name_cmd!r} is not on restore.bat's menu:\n{menu}")


def arg_text(item: Arg, archive: Archive, pw_file: Any = None) -> str:
    """A command-line argument of a journey, as typed.  ``pw_file(name)``
    writes the set's password to a file and returns its path as the
    script names it (:class:`PasswordFile`)."""
    if isinstance(item, Snapshot):
        snap = archive.sets[item.name].snapshot
        assert snap, f"{item.name} has not exactly one snapshot"
        return snap[:8]
    if isinstance(item, PasswordFile):
        assert pw_file is not None
        return str(pw_file(item.name))
    return item


def type_line(item: Typed, script: str, archive: Archive, screen: str) -> str:
    """What the person types for ``item`` (not :class:`Newest`)."""
    if isinstance(item, str):
        return item
    if isinstance(item, Pick):
        s = archive.sets[item.name]
        # The set menu: restore.bat takes a number only ("menu by number").
        return _bat_menu_number(screen, s) if script == "bat" else s.name
    if isinstance(item, Password):
        return WRONG_PASSWORD if item.wrong else archive.sets[item.name].password
    if isinstance(item, Card):
        words = archive.sets[item.name].cards[item.n - 1].split()
        if item.typo:
            words[4] = TYPO_WORD
        if item.short:
            words = [w[:4].upper() for w in words]
        if item.numbered:
            return " ".join(f"{i} {w}" for i, w in enumerate(words, start=1))
        return " ".join(words)
    if isinstance(item, OtherCard):
        return OTHER_SPLIT_CARD
    if isinstance(item, Rebuilt):
        return rebuild_password(archive, item)
    raise TypeError(f"cannot type {item!r}")


#: The META disc's folder of programs for this computer.
_HOST_TRIPLE = "x86_64-unknown-linux-musl"


def rebuild_password(archive: Archive, item: Rebuilt) -> str:
    """Run the META disc's ``lcsas-shares`` on the printed cards, as the
    share card's fallback says, and return what it printed."""
    import tempfile

    on_disc = archive.meta / "recovery" / "bin" / _HOST_TRIPLE / "lcsas-shares"
    texts = archive.sets[item.name].card_texts
    with tempfile.TemporaryDirectory() as tmp:
        # The disc folder here holds its files without the execute bit
        # (_read_only); a copy runs as the program on a mounted disc does.
        program = Path(tmp) / "lcsas-shares"
        shutil.copyfile(on_disc, program)
        program.chmod(0o755)
        files = []
        for n in item.cards:
            f = Path(tmp) / f"card{n}.txt"
            f.write_text(texts[n - 1], encoding="utf-8")
            files.append(str(f))
        proc = subprocess.run([str(program), *files], capture_output=True,
                              timeout=60, check=False)
    assert proc.returncode == 0, (
        f"{program} could not rebuild the password of {item.name}: "
        f"exit {proc.returncode}\n{proc.stderr.decode(errors='replace')}")
    return proc.stdout.decode()


def _unlabelled_disc(root: Path) -> None:
    """A data disc with no label at ``root`` (:attr:`Journey.unlabelled_in_reach`):
    a folder named data and one named metadata, as on every data disc,
    and no VOLUME_INFO.txt or volume_info.json.  Its metadata holds no
    backup set, so neither script takes it for another archive's."""
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "data" / "notes.txt").write_text("no label\n")
    (root / "metadata").mkdir(exist_ok=True)


# ── restore.sh under a pseudoterminal ───────────────────────────────


class _ShScanner:
    """``drive_restore``'s scanner, reading :data:`PROMPTS`."""

    def __init__(self) -> None:
        self._text = ""
        self._pos = 0

    def feed(self, chunk: bytes) -> list[Any]:
        from tests.e2e.restore_sh_driver import Prompt

        self._text += chunk.decode(errors="replace")
        found = []
        while (hit := find_prompt(self._text, self._pos, "sh")) is not None:
            labels = box_labels(self._text[hit.start:hit.end]) if hit.key == "disc" else []
            found.append(Prompt(hit.key, labels))
            self._pos = hit.end
        return found


def run_journey_sh(journey: Journey, archive: Archive, work: Path,
                   timeout: float = 300.0) -> JourneyResult:
    """Run ``journey`` through ``restore.sh`` in ``work``."""
    from tests.e2e.restore_sh_driver import (
        ENTER,
        DiscPicker,
        Prompt,
        build_restore_env,
        drive_restore,
    )

    shelf = work / "shelf"
    for label, disc in archive.discs.items():
        # The discs move in and out of the drive by rename, which needs
        # their folders writable; each run gets its own copy.
        shutil.copytree(disc, shelf / label)
        writable(shelf / label)
    mount = work / "mnt"
    drive = mount / "drive"
    drive.mkdir(parents=True)
    # (The folders of the drives are named so that none sorts as a disc.)
    for d in ("home", "tmp"):
        (work / d).mkdir()
    tools = work / "tools"
    targets = [work / ("restored" if n == 1 else f"restored-{n}")
               for n in range(1, FOLDERS + 1)]
    in_drive: list[str] = []

    for label, disc in archive.foreign.items():
        shutil.copytree(disc, shelf / label)
        writable(shelf / label)
    if journey.foreign_in_reach:
        # A second drive that holds the other archive's disc all along.
        (mount / "drive2").parent.mkdir(parents=True, exist_ok=True)
        os.rename(shelf / next(iter(archive.foreign)), mount / "drive2")
    if journey.plain_data_in_reach:
        # Another drive that holds only a folder named data (#1175).
        (mount / "drive3" / "data").mkdir(parents=True)
        (mount / "drive3" / "data" / "notes.txt").write_text("not a disc\n")
    if journey.unlabelled_in_reach:
        # Another drive that holds a data disc with no label (#1229).
        _unlabelled_disc(mount / "drive4")

    def eject() -> None:
        if in_drive:
            os.rename(drive, shelf / in_drive.pop())
            drive.mkdir()

    def insert(label: str) -> None:
        if in_drive == [label]:
            return
        eject()
        drive.rmdir()
        os.rename(shelf / label, drive)
        in_drive.append(label)

    def insert_which(which: str) -> None:
        insert(archive.disc(which).name)

    env = build_restore_env(home=work / "home", tools_dir=tools, mount_dir=mount,
                            meta_disc=archive.meta, tmpdir=work / "tmp")
    env.update(journey.env)
    if journey.restic_on_path:
        restic = shutil.which("restic")
        assert restic, "restic is not on PATH"
        on_path = work / "on-path"
        on_path.mkdir()
        (on_path / "restic").symlink_to(restic)
        env["PATH"] = f"{on_path}:{env['PATH']}"

    def leg(cmd: list[str], typed_: tuple[Typed, ...],
            quit_at: int | None, skip_at: int | None = None,
            in_drive: str | None = None) -> JourneyResult:
        typed = list(typed_)
        asked: list[str] = []
        discs = [0]
        named: list[tuple[str, ...]] = []
        put_in: list[str] = []
        picker = DiscPicker(list(archive.discs))
        over = [0]
        if in_drive is not None:
            insert_which(in_drive)

        def answer(prompt: Prompt, _n: int) -> bytes:
            if prompt.kind == "ram":
                return b"y\n"
            if prompt.kind == "folder":
                # Asked as restore.bat asks it (#926): the folder the
                # journey types (#953), else the first.
                asked.append(prompt.kind)
                n = 1
                if typed and isinstance(typed[0], Folder):
                    n = typed.pop(0).n  # type: ignore[union-attr]
                return (str(targets[n - 1]) + "\n").encode()
            if prompt.kind == "disc":
                discs[0] += 1
                named.append(tuple(prompt.labels))
                if discs[0] == skip_at:
                    return b"s\n"
                label = picker.pick(prompt.labels)
                if label is None or discs[0] == quit_at:
                    return b"q\n"
                insert(label)
                put_in.append(label)
                return ENTER
            asked.append(prompt.kind)
            if not typed:
                over[0] += 1
                return b"q\n"
            item = typed.pop(0)
            if isinstance(item, Newest):
                insert(archive.newest)
                return ENTER
            if isinstance(item, Insert):
                if item.which == "none":
                    eject()
                else:
                    insert_which(item.which)
                return (item.answer + "\n").encode()
            return (type_line(item, "sh", archive, "") + "\n").encode()

        t0 = time.monotonic()
        try:
            rc, out = drive_restore(cmd, env, answer, timeout=timeout,
                                    scanner=_ShScanner())
        finally:
            eject()
        return JourneyResult(
            script="sh", exit=rc, asked=asked, disc_prompts=discs[0],
            restored=_restored_shas(*targets),
            tools_folder="kept" if tools.exists() else "removed",
            untyped=len(typed) - over[0], seconds=time.monotonic() - t0, output=out,
            disc_named=named, disc_put_in=put_in,
        )

    def pw_file(name: str) -> Path:
        path = work / "pw.txt"
        path.write_text(archive.sets[name].password)
        return path

    # No --restore-folder: restore.sh asks for the folder, as restore.bat
    # does (#926), and the driver answers it.
    result = leg(["sh", str(archive.meta / "restore.sh"),
                  *(arg_text(a, archive, pw_file) for a in journey.args)],
                 journey.typed_for("sh"), journey.quit_at_disc,
                 journey.skip_at_disc, journey.in_drive)
    if journey.then is not None and (tools / "resume.sh").is_file():
        result.then = leg(["sh", str(tools / "resume.sh")],
                          journey.then.typed_for("sh"), None)
    return result


# ── restore.bat under wine ──────────────────────────────────────────


def _bat_tools_copy(archive: Archive, tools: Path) -> None:
    """The tools folder as restore.bat's copy from the META disc lays it
    out (see ``:relaunch``): .lcsas-tools first, this computer's
    programs, the guide, the sets' metadata, restore.bat last."""
    tools.mkdir(parents=True)
    (tools / ".lcsas-tools").write_text("made by the journey harness\r\n")
    src = archive.meta / "recovery"
    bindir = tools / "recovery" / "bin" / BAT_TRIPLE
    bindir.mkdir(parents=True)
    for prog in WIN_PROGRAMS:
        # (A META disc with no restore program, ALTERED, has no
        # lcsas-restore.exe.)
        if (src / "bin" / BAT_TRIPLE / prog).is_file():
            shutil.copyfile(src / "bin" / BAT_TRIPLE / prog, bindir / prog)
    (tools / "recovery" / "docs").mkdir()
    shutil.copyfile(src / "docs" / "RESTORE_WINDOWS.txt",
                    tools / "recovery" / "docs" / "RESTORE_WINDOWS.txt")
    shutil.copytree(archive.meta / "metadata", tools / "metadata",
                    copy_function=shutil.copyfile)
    (tools / "recovery" / "scripts").mkdir()
    shutil.copyfile(src / "scripts" / "restore.bat",
                    tools / "recovery" / "scripts" / "restore.bat")
    writable(tools)


def run_journey_bat(journey: Journey, archive: Archive, wine: Any,
                    run_no: int) -> JourneyResult:
    """Run ``journey`` through ``restore.bat`` under ``wine`` (the
    ``_Wine`` of test_restore_bat_journey_wine, its drives reset).
    ``run_no`` makes the run's folders on C: its own."""
    from tests.e2e.restore_sh_driver import DiscPicker
    from tests.recovery_hardening.test_restore_bat_journey_wine import (
        _replay_launcher,
        _Run,
    )
    from tests.recovery_hardening.test_restore_bat_wine_smoke import _map_drive

    name = f"lcsas-j{run_no}"
    tools = wine.drive_c / name
    targets_win = [f"C:\\restored-{run_no}" + ("" if n == 1 else f"-{n}")
                   for n in range(1, FOLDERS + 1)]
    targets = [wine.drive_c / t[3:] for t in targets_win]
    _bat_tools_copy(archive, tools)
    # The one drive: the META disc in (the copy was made from it), or the
    # data disc the journey has in it at the start.
    _map_drive(wine.prefix, "d", archive.meta if journey.in_drive is None
               else archive.disc(journey.in_drive))
    if journey.foreign_in_reach:
        # A second drive, E:, holds the other archive's disc all along.
        _map_drive(wine.prefix, "e", archive.disc("foreign"))
    if journey.plain_data_in_reach:
        # Another drive, F:, holds only a folder named data (#1175).
        plain = wine.prefix / "_plain_data_drive"
        (plain / "data").mkdir(parents=True, exist_ok=True)
        (plain / "data" / "notes.txt").write_text("not a disc\r\n")
        _map_drive(wine.prefix, "f", plain)
    if journey.unlabelled_in_reach:
        # Another drive, G:, holds a data disc with no label (#1229).
        unlabelled = wine.prefix / "_unlabelled_drive"
        _unlabelled_disc(unlabelled)
        _map_drive(wine.prefix, "g", unlabelled)

    def leg(cmd: str | list[str], env: dict[str, str], typed_: tuple[Typed, ...],
            quit_at: int | None, skip_at: int | None = None) -> JourneyResult:
        typed = list(typed_)
        asked: list[str] = []
        discs = 0
        named: list[tuple[str, ...]] = []
        put_in: list[str] = []
        over = 0
        picker = DiscPicker(list(archive.discs))
        t0 = time.monotonic()
        run = _Run(wine, cmd, env)
        try:
            while True:
                text = run.text
                hit = find_prompt(text, run.pos, "bat")
                if hit is None:
                    if run.proc.poll() is not None:
                        run._pump.join(timeout=5)
                        if find_prompt(run.text, run.pos, "bat") is not None:
                            continue
                        break
                    if time.monotonic() > run.deadline:
                        break
                    time.sleep(0.2)
                    continue
                run.pos = hit.end
                if hit.key == "pause":
                    run.send("")
                elif hit.key == "disc":
                    discs += 1
                    labels = box_labels(text[hit.start:hit.end])
                    named.append(tuple(labels))
                    if discs == skip_at:
                        run.send("s")
                        continue
                    label = picker.pick(labels)
                    if label is None or discs == quit_at:
                        run.send("q")
                    else:
                        _map_drive(wine.prefix, "d", archive.discs[label])
                        put_in.append(label)
                        run.send("")
                elif hit.key == "folder":
                    asked.append(hit.key)
                    n = 1
                    if typed and isinstance(typed[0], Folder):
                        n = typed.pop(0).n  # type: ignore[union-attr]
                    run.send(targets_win[n - 1])
                else:
                    asked.append(hit.key)
                    if not typed:
                        over += 1
                        run.send("q")
                        continue
                    item = typed.pop(0)
                    if isinstance(item, Newest):
                        _map_drive(wine.prefix, "d", archive.discs[archive.newest])
                        run.send("")
                    elif isinstance(item, Insert):
                        if item.which == "none":
                            _map_drive(wine.prefix, "d", wine.prefix / "_no_drive")
                        else:
                            _map_drive(wine.prefix, "d", archive.disc(item.which))
                        run.send(item.answer)
                    else:
                        run.send(type_line(item, "bat", archive, text[:hit.end]))
        finally:
            rc = run.finish()
        if not tools.exists():
            folder = "removed"
        else:
            # The relaunch line deletes a tools folder holding .done.
            folder = "removed" if (tools / ".done").exists() else "kept"
        return JourneyResult(
            script="bat", exit=rc, asked=asked, disc_prompts=discs,
            restored=_restored_shas(*targets), tools_folder=folder,
            untyped=len(typed) - over, seconds=time.monotonic() - t0,
            output=run.text, disc_named=named, disc_put_in=put_in,
        )

    def pw_file(set_name: str) -> str:
        (wine.drive_c / f"pw-{run_no}.txt").write_text(archive.sets[set_name].password)
        return f"C:\\pw-{run_no}.txt"

    # One argv entry each (see _Run): inside one string, wine would pass
    # a '"' to cmd as \", and restore.bat would see \--backup-set\.
    result = leg([f"C:\\{name}\\recovery\\scripts\\restore.bat",
                  *(arg_text(a, archive, pw_file) for a in journey.args)],
                 {"LCSAS_RELOCATED": "D:\\", **journey.env},
                 journey.typed_for("bat"), journey.quit_at_disc,
                 journey.skip_at_disc)
    launcher = wine.desktop / "Resume LCSAS restore.bat"
    if journey.then is not None and launcher.is_file():
        # The drive is empty; the launcher runs as wine can run it (its
        # (goto) line without the `(goto) 2>nul & `, the harness limit).
        _map_drive(wine.prefix, "d", wine.prefix / "_no_drive")
        result.then = leg(_replay_launcher(wine, launcher), dict(journey.env),
                          journey.then.typed_for("bat"), None)
    for d in (tools, *targets):
        writable(d)
        shutil.rmtree(d, ignore_errors=True)
    (wine.drive_c / f"pw-{run_no}.txt").unlink(missing_ok=True)
    return result


# ── The journeys ────────────────────────────────────────────────────

PHOTOS = "Holiday photos"
DOCS = "Family documents"
DOC = "documents"
#: The second set of the archive "two sets, two sessions".
PICTURES = "pictures"
#: A set no archive has (not one of its names in other letters: a name
#: matched case-blind is #627 item 8).
UNKNOWN_SET = "Garden photos"

#: rc14 Q9: the set of the archive "a set added after the META disc"
#: that was added after the META disc was built, its password split.
LETTERS = "letters"
LATE = "a set added after the META disc"


def _menu_line(name: str, split: bool = False) -> str:
    """The set menu's line for the set ``name`` in either script
    (restore.sh: "  3) name", restore.bat: "   [3] name")."""
    note = r" \(password split: any 2 of 3 share cards\)" if split else ""
    return rf"(?:\d\)|\[\d\]) {re.escape(name)}{note}\r?\n"


#: rc14 Q9: the late set's menu line names it and its split, and the
#: sets of the first session are listed too.
_LATE_MENU = (_menu_line(LETTERS, split=True), _menu_line("documents"),
              _menu_line("pictures"))

#: #952 b: what the readers say of the backup restored, by its date.
_DATE = r"\d{4}-\d\d-\d\d \d\d:\d\d"

#: #992: the retired set of the archive "a retired set's disc".
RETIRED = "photos"
#: #959's sentence as either script prints it (with its own line
#: breaks).  It begins as ``RetiredSet.sentence`` does; since #1019 the
#: one label it names may be a disc kept at another location, so the
#: scripts also offer the highest-numbered disc the heir has that the
#: estate card lists for the set (#1010).  Both labels are the same one.
_RETIRED_WORDS = ('photos: retired after DATE.  Its backups are on the discs up to '
                  'LABEL.  To restore it, use LABEL as the newest data disc, or, if '
                  'you do not have it, the highest-numbered data disc you have that '
                  'is listed for it on the estate card.')
_RETIRED_SENTENCE = r"\s+".join(
    {"DATE.": r"\d{4}-\d\d-\d\d\.", "LABEL.": r"(?P<retired_label>LCSAS_\w+)\.",
     "LABEL": r"(?P=retired_label)"}.get(w, re.escape(w))
    for w in _RETIRED_WORDS.split())

#: #1002: the older-disc question, the same lines in both scripts; the
#: S line's warning since the owner's decision of 2026-12-14 (#1229).
_OLDER_QUESTION = (
    r"If you have a newer data disc, or the highest-numbered disc kept at\s+"
    r"another location, put it in now\.\s+"
    r"ENTER: I put in another disc: look again\.\s+"
    r"O then ENTER: I have neither: restore the OLDER backup on this one\.\s+"
    r"S then ENTER: use the copy from the META disc\.\s+"
    r"The META disc's copy may name a backup that is on no disc\.\s+"
    r"Q then ENTER: quit\.")
#: #1002: after O, said before the restore starts and in the closing banner.
_OLDER_BEFORE = (r"You chose an older disc\.\s+The backup restored next is the newest "
                 r"on THIS\s+disc; a newer data disc, or the highest-numbered disc "
                 r"kept at another\s+location, may hold a newer one\.")
_OLDER_BANNER = (r"This was an OLDER backup \(disc LCSAS_\w+_0001\)\.\s+If you find\s+"
                 r"a data disc with a later label, or the discs kept at another\s+"
                 r"location, run the restore again with them\.")
#: #1002: ENTER with the same disc still in.
_SAME_DISC = r"No newer data disc found: this is still the disc labelled LCSAS_\w+_0001\."
#: #1002: the last lines of a run that ends after a complete restore.
_CLOSING = (r"The restore is finished\.\s+You may take the disc out of the drive\.\s+"
            r"The tools folder \([^)\r\n]+\) (?:was removed|is removed once you "
            r"press a key here)\.")
#: #1002: the share card question's first line (see :data:`_CARD_QUESTION`).
_CARDS_SO_FAR = r"Share cards typed so far: {} of the 2 needed\."

JOURNEYS: tuple[Journey, ...] = (
    # #952 b, #966 item 2: before the restore and at its end, the
    # backup is named by its date.  #1002: restore.sh says that the
    # password does not show (restore.bat shows it, and says so), and
    # the run ends with a closing line.
    Journey(
        name="one set, password typed, one disc",
        archive="one set",
        typed=(NEWEST, Password(PHOTOS)),
        expect=Expect(exit=ScriptExit.OK, asked=("newest data disc", "folder", "password"),
                      restored=PHOTOS, tools_folder="removed", disc_asked=False,
                      says=(rf"Restoring the backup of {_DATE}, the newest on "
                            r"this disc\.",
                            rf"The backup of {_DATE} is restored\.",
                            r"Nothing shows on the screen while you type the "
                            r"password: that is normal\.\r?\nPassword: ",
                            _CLOSING),
                      # rc13 final review: the set's marker says one
                      # password, so restore.bat does not point at the
                      # share combiner ("Rebuild it into a file").
                      never_says=(r"OLDER backup", r"You chose an older disc",
                                  r"Rebuild it into a file", r"SPLIT into share cards")),
        differs={"bat": Differs(
            because=("password shown",),
            says=(rf"Restoring the backup of {_DATE}, the newest on "
                  r"this disc\.",
                  rf"The backup of {_DATE} is restored\.",
                  r"What you type for the password is shown on the screen",
                  _CLOSING))},
    ),
    Journey(
        name="two sets, pick by name, newest data disc asked first",
        archive="two sets",
        typed=(NEWEST, Pick(PHOTOS), Password(PHOTOS), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "password", "another set"),
                      restored=PHOTOS, tools_folder="removed", disc_asked=True),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #1231: tier 1 cannot run on Linux.  rustic (tier 2), then restic
    # (tier 2b), restore from the folder restore.sh puts together from
    # the discs by their pack list, asking for each disc with tier 1's
    # box.  The person meets the same questions as with tier 1.
    Journey(
        name="one set, no tier 1: rustic restores from the disc",
        archive="one set, rustic as tier 2",
        typed=(NEWEST, Password(PHOTOS)),
        expect=Expect(exit=ScriptExit.OK, asked=("newest data disc", "folder", "password"),
                      restored=PHOTOS, tools_folder="removed", disc_asked=False),
        differs={"sh": Differs(
            because=("no tier 1 on Linux",),
            says=(r"\[tier 2\] the backup set is put together in ",
                  r"\[tier 2\] using vendored rustic-static",
                  _CLOSING))},
    ),
    Journey(
        name="two sets, no tier 1: rustic restores, the discs asked for",
        archive="two sets, rustic as tier 2",
        typed=(NEWEST, Pick(PHOTOS), Password(PHOTOS), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "password", "another set"),
                      restored=PHOTOS, tools_folder="removed", disc_asked=True),
        differs={
            "sh": Differs(
                because=("no tier 1 on Linux",),
                says=(r"\[tier 2\] rustic and restic need all \d+ pack\(s\)",
                      r"A disc\s+named below that you do not have, or that was never made",
                      r"\[tier 2\] using vendored rustic-static")),
            "bat": Differs(because=("menu by number",)),
        },
    ),
    Journey(
        name="two sets, no tiers 1 and 2: restic on PATH restores",
        archive="two sets, no tiers 1 and 2",
        restic_on_path=True,
        typed=(NEWEST, Pick(PHOTOS), Password(PHOTOS), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "password", "another set"),
                      restored=PHOTOS, tools_folder="removed", disc_asked=True,
                      never_says=(r"falling through",)),
        differs={
            "sh": Differs(
                because=("no tier 1 on Linux",),
                says=(r"\[tier 2\] the backup set is put together in ",
                      r"\[tier 2b\] using stock restic \(\S+/on-path/restic\)")),
            "bat": Differs(because=("menu by number",)),
        },
    ),
    Journey(
        name="split password from share cards, one card mistyped then corrected",
        archive="two sets",
        typed=(NEWEST, Pick(DOCS), Card(DOCS, 1, typo=True), Card(DOCS, 1),
               Card(DOCS, 3), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "card, 0 typed", "card again", "card, 1 typed",
                             "another set"),
                      restored=DOCS, tools_folder="removed",
                      says=(rf"  The card you just typed: word 5 '{TYPO_WORD}' "
                            r"is not a share word",
                            _CARDS_SO_FAR.format(0), _CARDS_SO_FAR.format(1),
                            # #1008: each card taken is said.
                            r"Card accepted\.\r?\n"),
                      # #1002: no card is asked for by a number.  rc13
                      # final review: nor numbered by lcsas-shares'
                      # "share 1 (...)", and no "individual validation".
                      never_says=(r"Share card \d+ of \d+", r"Words of card \d",
                                  r"share (?:\d+ )?\(", r"individual validation")),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # Pre-tag review D1-1: the card headed "Share : 3 of 3" typed first,
    # then the card headed "1 of 3" with a word wrong.  The lines said
    # "share 1 (card 2): ..." and "Type card 2 again": a number on no
    # card the person holds.
    Journey(
        name="split password, the card headed 3 of 3 first, then a mistyped card",
        archive="two sets",
        typed=(NEWEST, Pick(DOCS), Card(DOCS, 3), Card(DOCS, 1, typo=True),
               Card(DOCS, 1), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "card, 0 typed", "card, 1 typed", "card again",
                             "another set"),
                      restored=DOCS, tools_folder="removed",
                      says=(rf"  The card you just typed: word 5 '{TYPO_WORD}' "
                            r"is not a share word",),
                      never_says=(r"\b[Cc]ard \d", r"share (?:\d+ )?\(",
                                  r"individual validation")),
        differs={"bat": Differs(
            because=("menu by number",),
            says=(rf"  The card you just typed: word 5 '{TYPO_WORD}' "
                  r"is not a share word",
                  r"That share card was not typed right: the line above says where\."))},
    ),
    # #955: the share card as printed: the words typed with their
    # numbers, a card at each question.
    Journey(
        name="split password, the share card's words typed with their numbers",
        archive="two sets",
        typed=(NEWEST, Pick(DOCS), Card(DOCS, 2, numbered=True),
               Card(DOCS, 3, numbered=True), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "card, 0 typed", "card, 1 typed", "another set"),
                      restored=DOCS, tools_folder="removed"),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #966 item 7: the same card typed again, in four-letter words (as
    # lcsas-shares reads it): caught as typed, not at the end.
    Journey(
        name="split password, the same card again in four-letter words",
        archive="two sets",
        typed=(NEWEST, Pick(DOCS), Card(DOCS, 1), Card(DOCS, 1, short=True),
               Card(DOCS, 3), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "card, 0 typed", "card, 1 typed", "card, 1 typed",
                             "another set"),
                      restored=DOCS, tools_folder="removed",
                      says=(r"That is a card you already typed",)),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #966 item 7: a card of another split is named as it is typed; R
    # starts again, with any card.
    Journey(
        name="split password, a card of another split named, then R",
        archive="two sets",
        typed=(NEWEST, Pick(DOCS), OtherCard(), Card(DOCS, 2), "R",
               Card(DOCS, 1), Card(DOCS, 3), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "card, 0 typed", "card, 1 typed", "card, 1 typed",
                             "card, 0 typed", "card, 1 typed", "another set"),
                      restored=DOCS, tools_folder="removed",
                      # Pre-tag review D1-1: no card named by the order
                      # it was typed in.
                      says=(r"This card is not from the same split as the first "
                            r"card you typed",
                            r"The first card you typed begins 'duckling enlarge'"),
                      never_says=(r"\b[Cc]ard \d",)),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #966 item 7: P, then a wrong password: C goes back to the cards.
    Journey(
        name="split password, P and a wrong password, then C: the cards",
        archive="two sets",
        typed=(NEWEST, Pick(DOCS), "P", Password(DOCS, wrong=True), "C",
               Card(DOCS, 1), Card(DOCS, 3), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "card, 0 typed", "password", "password", "card, 0 typed",
                             "card, 1 typed", "another set"),
                      restored=DOCS, tools_folder="removed",
                      says=(r"C then ENTER to type the share cards\s+instead",)),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #955: the password rebuilt by hand from the printed cards with the
    # META disc's lcsas-shares (the share card's fallback), then P at
    # the share-card question and the password, as the estate card says.
    Journey(
        name="split password rebuilt by hand, P at the card question, then the password",
        archive="two sets",
        typed=(NEWEST, Pick(DOCS), "P", Rebuilt(DOCS, (1, 3)), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "card, 0 typed", "password", "another set"),
                      restored=DOCS, tools_folder="removed"),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    Journey(
        name="wrong password, then the right one",
        archive="one set",
        typed=(NEWEST, Password(PHOTOS, wrong=True), Password(PHOTOS)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "folder", "password",
                             "password"),
                      restored=PHOTOS, tools_folder="removed"),
    ),
    Journey(
        name="q at the disc prompt, then carry on from the tools folder",
        archive="two sets",
        typed=(NEWEST, Pick(PHOTOS), Password(PHOTOS)),
        quit_at_disc=1,
        expect=Expect(exit=ScriptExit.READER_QUIT,
                      asked=("newest data disc", "which set", "folder",
                             "password"),
                      tools_folder="kept", disc_asked=True),
        differs={"bat": Differs(because=("menu by number",))},
        then=Leg(typed=(Password(PHOTOS), "n"),
                 expect=Expect(exit=ScriptExit.OK, asked=("password", "another set"),
                               restored=PHOTOS, tools_folder="removed",
                               disc_asked=True)),
    ),
    # #949: the person does not have the disc tier 1 asks for and types
    # s.  The files on the discs in reach are restored, the rest listed,
    # exit 4, and the end names the skipped disc; the tools folder stays,
    # and carrying on later with the disc in restores the rest.
    Journey(
        name="s at the disc prompt, then carry on with the disc",
        archive="two sets",
        typed=(NEWEST, Pick(PHOTOS), Password(PHOTOS)),
        skip_at_disc=1,
        expect=Expect(exit=ScriptExit.NOT_ALL_RESTORED,
                      asked=("newest data disc", "which set", "folder",
                             "password"),
                      tools_folder="kept", disc_asked=True,
                      # #1008: the files restored, and the disc the
                      # others need.
                      says=(r"files were restored; \d+ needs? discs? LCSAS_\w+",
                            r"type s at its\s+question")),
        differs={"bat": Differs(because=("menu by number",))},
        then=Leg(typed=(Password(PHOTOS), "n"),
                 expect=Expect(exit=ScriptExit.OK, asked=("password", "another set"),
                               restored=PHOTOS, tools_folder="removed",
                               disc_asked=True)),
    ),
    Journey(
        name="not enough space: the question, answered yes",
        archive="one set, catalog sizes huge",
        typed=(NEWEST, "y", Password(PHOTOS)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "folder", "space",
                             "password"),
                      restored=PHOTOS, tools_folder="removed"),
    ),
    Journey(
        name="a set too big to count: the space question, answered no",
        archive="one set, catalog sizes in petabytes",
        typed=(NEWEST, "n"),
        expect=Expect(exit=ScriptExit.FAILED, asked=("newest data disc", "folder", "space"),
                      # #1029 item 1: nothing of THIS set (a set before it
                      # may have been restored).
                      says=(r"nothing of this backup set\s+was\s+restored",)),
        differs={"bat": Differs(because=("too big to count",),
                                says=(r"nothing of this backup set\s+was\s+restored",
                                      r"cannot check the free space"))},
    ),
    Journey(
        name="some items not restored: exit 4, the failures file named",
        archive="one set, a pack damaged",
        typed=(NEWEST, Password(PHOTOS)),
        expect=Expect(exit=ScriptExit.NOT_ALL_RESTORED,
                      asked=("newest data disc", "folder", "password"),
                      tools_folder="removed",
                      # #1002: entries, and what an entry can be.  rc14
                      # Q3: no count of the script's own.
                      says=(r"but some entries could not be restored\.",
                            r"An entry can be a whole folder: the files inside it\s+"
                            r"are missing too\.",
                            r"RESTORE_FAILURES\.txt"),
                      never_says=(r"The restore is finished",)),
    ),
    Journey(
        name="--backup-set with an unknown name",
        archive="one set",
        args=("--backup-set", UNKNOWN_SET),
        typed=(NEWEST,),
        expect=Expect(exit=ScriptExit.FAILED, asked=("newest data disc",),
                      says=(r"not among", re.escape(PHOTOS))),
    ),
    Journey(
        name="--backup-set picks a set by name",
        archive="two sets",
        args=("--backup-set", PHOTOS),
        typed=(NEWEST, Password(PHOTOS), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "folder", "password",
                             "another set"),
                      restored=PHOTOS, tools_folder="removed"),
    ),
    Journey(
        name="an unknown argument is a usage error",
        archive="one set",
        args=("--bogus",),
        typed=(),
        expect=Expect(exit=ScriptExit.USAGE, asked=(), says=(r"--bogus",)),
    ),
    Journey(
        name="--repo was renamed (#934)",
        archive="one set",
        args=("--repo", PHOTOS),
        typed=(),
        expect=Expect(exit=ScriptExit.USAGE, asked=(),
                      says=(r"--repo was renamed: use --backup-set",)),
    ),
    Journey(
        name="--target was renamed (#934)",
        archive="one set",
        args=("--target", "restored"),
        typed=(),
        expect=Expect(exit=ScriptExit.USAGE, asked=(),
                      says=(r"--target was renamed: use --restore-folder",)),
    ),
    Journey(
        name="LCSAS_REPO was renamed (#934)",
        archive="one set",
        env={"LCSAS_REPO": PHOTOS},
        typed=(),
        expect=Expect(exit=ScriptExit.USAGE, asked=(),
                      says=(r"LCSAS_REPO was renamed: use LCSAS_BACKUP_SET",)),
    ),
    Journey(
        name="LCSAS_PWFILE was renamed (#934)",
        archive="one set",
        env={"LCSAS_PWFILE": "pw.txt"},
        typed=(),
        expect=Expect(exit=ScriptExit.USAGE, asked=(),
                      says=(r"LCSAS_PWFILE was renamed: use LCSAS_PASSWORD_FILE",)),
    ),
    Journey(
        name="LCSAS_BACKUP_SET with an unknown name",
        archive="one set",
        env={"LCSAS_BACKUP_SET": UNKNOWN_SET},
        typed=(NEWEST,),
        expect=Expect(exit=ScriptExit.FAILED, asked=("newest data disc",),
                      says=(r"not among", re.escape(PHOTOS))),
    ),
    # #953: the second pass.  "Restore another backup set?" answered y,
    # a folder of its own for the second set: both sets restored.
    Journey(
        name="another set into a folder of its own",
        archive="two sets",
        # Both sets restored: "another set?" is not asked again (#966).
        # The set first, then its folder (#984).
        typed=(NEWEST, Pick(PHOTOS), Folder(1), Password(PHOTOS), "y",
               Pick(DOCS), Folder(2), Card(DOCS, 1), Card(DOCS, 3)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "password", "another set", "which set", "folder",
                             "card, 0 typed", "card, 1 typed"),
                      restored=(PHOTOS, DOCS), tools_folder="removed"),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #953: the second set typed into the first set's folder: both
    # scripts warn and ask; anything but YES stops with 65, and the
    # first set's files are as they were.
    Journey(
        name="another set into the first set's folder: warned, no stops",
        archive="two sets",
        typed=(NEWEST, Pick(PHOTOS), Folder(1), Password(PHOTOS), "y",
               Pick(DOCS), Folder(1), "n"),
        expect=Expect(exit=ScriptExit.USER_ABORT,
                      asked=("newest data disc", "which set", "folder",
                             "password", "another set", "which set", "folder",
                             "overwrite"),
                      restored=PHOTOS,
                      says=(r"already holds the restore of ANOTHER backup set",
                            r"Aborting; nothing was written")),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #953: ENTER with nothing typed at the password.
    Journey(
        name="ENTER three times at the password",
        archive="one set",
        typed=(NEWEST, "", "", "", "q"),
        expect=Expect(exit=ScriptExit.WRONG_PASSWORD,
                      asked=("newest data disc", "folder", "password",
                             "password", "password", "password")),
        differs={"bat": Differs(
            because=("empty password",),
            asked=("newest data disc", "folder", "password", "password",
                   "password"),
            typed=(NEWEST, "", "", ""))},
    ),
    # #953: restore.sh refused an id that is no hex only after every
    # question; both refuse it now, at once, as restore.bat did.
    Journey(
        name="--snapshot with an id that is not one",
        archive="one set",
        args=("--snapshot", "zzzz"),
        typed=(),
        expect=Expect(exit=ScriptExit.USAGE, asked=(),
                      says=(r"--snapshot needs a snapshot id",)),
    ),
    # #953: restore.bat did not know --password-file.
    Journey(
        name="--password-file names the password file",
        archive="one set",
        args=("--password-file", PasswordFile(PHOTOS)),
        typed=(NEWEST,),
        expect=Expect(exit=ScriptExit.OK, asked=("newest data disc", "folder"),
                      restored=PHOTOS, tools_folder="removed"),
    ),
    Journey(
        name="--version",
        archive="one set",
        args=("--version",),
        typed=(),
        expect=Expect(exit=ScriptExit.OK, asked=(), says=(r"lcsas-restore\.sh ",)),
        differs={"bat": Differs(because=("version",), exit=ScriptExit.USAGE,
                                says=(r'does not know the argument "--version"',))},
    ),
    # #952: a data disc that knows fewer backups than the META disc's
    # copy, put in at the newest data disc question.  The person is
    # asked.  #1002: no key has two meanings there.  ENTER looks again
    # (the same disc still in: said, and asked again; a newer disc put
    # in: the restore goes on with it); O restores this disc's older
    # backup, and says so before the restore and in the closing banner;
    # S restores the newest backup from the copy in hand (tier 1 then
    # asks for the newer disc, which holds its packs); Q stops.
    Journey(
        name="older disc at the question, S: the META disc's copy",
        archive="two sessions",
        typed=(Insert("oldest"), "s", Password(DOC)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "fewer backups", "folder",
                             "password"),
                      restored=DOC, tools_folder="removed",
                      says=(r"This disc carries 1 backup of 'documents'; "
                            r"the copy from the META disc knows 2",
                            _OLDER_QUESTION,
                            r"Using that copy: the restore asks for the discs it needs\."),
                      never_says=(r"OLDER backup \(disc", r"You chose an older disc")),
    ),
    Journey(
        name="older disc at the question, ENTER with it still in asks again, then O",
        archive="two sessions",
        typed=(Insert("oldest"), "", "o", Password(DOC)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "fewer backups", "fewer backups",
                             "folder", "password"),
                      restored=FIRST.format(DOC), tools_folder="removed",
                      says=(_OLDER_QUESTION, _SAME_DISC, _OLDER_BEFORE,
                            _OLDER_BANNER, _CLOSING)),
    ),
    Journey(
        name="older disc at the question, O: this disc's older backup, and said",
        archive="two sessions",
        typed=(Insert("oldest"), "O", Password(DOC)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "fewer backups", "folder",
                             "password"),
                      restored=FIRST.format(DOC), tools_folder="removed",
                      # Before tier 1's own line, and inside the banner.
                      says=(_OLDER_BEFORE + rf"[\s\S]*Restoring the backup of {_DATE}, "
                            r"the newest on this disc\.",
                            r"Restore complete\.[\s\S]*" + _OLDER_BANNER),
                      never_says=(r"No newer data disc found",)),
    ),
    Journey(
        name="older disc at the question, then the newer one put in",
        archive="two sessions",
        typed=(Insert("oldest"), Insert("newest"), Password(DOC)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "fewer backups", "folder",
                             "password"),
                      restored=DOC, tools_folder="removed",
                      never_says=(r"OLDER backup \(disc", r"You chose an older disc",
                                  r"No newer data disc found")),
    ),
    Journey(
        name="older disc at the question, Q stops",
        archive="two sessions",
        typed=(Insert("oldest"), "q"),
        expect=Expect(exit=ScriptExit.USER_ABORT,
                      asked=("newest data disc", "fewer backups"),
                      says=(_OLDER_QUESTION,),
                      never_says=(r"Restoring the backup",)),
    ),
    # #1002: ENTER, again and again, with the same disc still in.
    # restore.bat cannot tell an empty answer from the end of its input,
    # so the third in a row uses the disc, as O does, and says so; since
    # rc14 restore.sh does the same (#1029 item 7: it asked for as long
    # as ENTER was pressed).  Pre-tag review D1-4: the restore says so
    # before it starts and in its frame.
    Journey(
        name="older disc at the question, ENTER three times with it still in",
        archive="two sessions",
        typed=(Insert("oldest"), "", "", "", Password(DOC)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "fewer backups", "fewer backups",
                             "fewer backups", "folder", "password"),
                      restored=FIRST.format(DOC),
                      says=(_SAME_DISC,
                            r"No other disc after three tries, so the OLDER backup on "
                            r"this disc\s+\(LCSAS_\w+_0001\) is used\.",
                            _OLDER_BEFORE, _OLDER_BANNER)),
    ),
    # Pre-tag review D2-4: the disc taken out at the question.  ENTER
    # with no disc in is asked again; restore.bat counted it with the
    # same-disc ENTERs and, at the third, went on without a word.
    Journey(
        name="older disc at the question, ENTER, then taken out: asked again",
        archive="two sessions",
        typed=(Insert("oldest"), "", Insert("none"), Insert("none"), "q"),
        expect=Expect(exit=ScriptExit.USER_ABORT,
                      asked=("newest data disc", "fewer backups", "fewer backups",
                             "fewer backups", "fewer backups"),
                      says=(_SAME_DISC,),
                      never_says=(r"Restoring the backup",)),
    ),
    # Pre-tag review D2-4: with no data disc in, restore.bat gives up at
    # the fifth empty answer in a row, as at the newest data disc
    # question, and says what it goes on with; restore.sh too since
    # rc14 (#1029 item 7).
    Journey(
        name="older disc at the question, taken out and none put in",
        archive="two sessions",
        typed=(Insert("oldest"), *(Insert("none"),) * 5, "q"),
        expect=Expect(exit=ScriptExit.WRONG_PASSWORD,
                      asked=("newest data disc", *("fewer backups",) * 5, "folder",
                             "password"),
                      says=(r"No data disc after five tries: the restore goes on with the "
                            r"copy from the META disc,\s+and asks for the discs it needs\.",)),
    ),
    # Pre-tag review D2-3: the disc taken out, put back, then S.
    # restore.bat merged what was in that drive unchecked, under an
    # empty label ("reading the backup sets on :"), and wrote "ECHO is
    # off." as the label read.
    Journey(
        name="older disc at the question, taken out and put back, then S",
        archive="two sessions",
        typed=(Insert("oldest"), Insert("none"), Insert("oldest", answer="s"),
               Password(DOC)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "fewer backups", "fewer backups",
                             "folder", "password"),
                      restored=DOC, tools_folder="removed",
                      says=(r"Using that copy: the restore asks for the discs it needs\.",),
                      never_says=(r"OLDER backup \(disc", r"reading the backup sets on :",
                                  r"ECHO is off")),
    ),
    # Pre-tag review D2-2: O, a stop at the password, then the restore
    # carried on, and the other set restored in the same run: both are
    # the older disc's backups, and both are said to be.  restore.bat
    # kept the choice only for the set carried on.
    Journey(
        name="older disc at the question, O, stopped, carried on, then the other set",
        archive="two sets, two sessions",
        typed=(Insert("oldest"), "o", Pick(DOC), Folder(1), "q"),
        expect=Expect(exit=ScriptExit.WRONG_PASSWORD,
                      asked=("newest data disc", "fewer backups", "which set",
                             "folder", "password"),
                      tools_folder="kept"),
        differs={"bat": Differs(because=("menu by number",))},
        then=Leg(typed=(Password(DOC), "y", Pick(PICTURES), Folder(2),
                        Password(PICTURES)),
                 expect=Expect(exit=ScriptExit.OK,
                               asked=("password", "another set", "which set",
                                      "folder", "password"),
                               restored=(FIRST.format(DOC), FIRST.format(PICTURES)),
                               tools_folder="removed",
                               says=(_OLDER_BANNER + r"[\s\S]*Restore complete\.[\s\S]*"
                                     + _OLDER_BANNER,)),
                 differs={"bat": Differs(because=("menu by number",))}),
    ),
    Journey(
        name="the newest data disc knows as many backups: no question",
        archive="two sessions",
        typed=(NEWEST, Password(DOC)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "folder", "password"),
                      restored=DOC, tools_folder="removed"),
    ),
    # #952: a disc of another archive is refused: at the question, and
    # in a second drive; its set is never listed.
    # The refusal also names the other cause: the META disc is the one
    # of another archive (#1218).
    Journey(
        name="a disc of another archive put in at the question",
        archive="two sessions, another archive's disc",
        typed=(Insert("foreign"), NEWEST, Password(DOC)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "newest data disc", "folder",
                             "password"),
                      restored=DOC, tools_folder="removed",
                      says=(r"The disc labelled OTHER_\w+ belongs to a\s+different "
                            r"LCSAS archive",
                            r"Or this META disc was made for another archive: use "
                            r"the META disc\s+that was kept with these discs\.")),
    ),
    Journey(
        name="a disc of another archive in reach",
        archive="two sessions, another archive's disc",
        foreign_in_reach=True,
        typed=(NEWEST, Password(DOC)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "folder", "password"),
                      restored=DOC, tools_folder="removed",
                      says=(r"The disc labelled OTHER_\w+ belongs to a\s+different "
                            r"LCSAS archive",)),
    ),
    # #1175: a drive that holds a folder named data and nothing of
    # LCSAS (a second partition, a USB disk, a share) is not a data
    # disc, so the newest data disc is still asked for.  restore.bat
    # took it for a data disc with no label, asked nothing and restored
    # from the META disc's copy; it also searched that drive for packs.
    Journey(
        name="a drive with a plain data folder in reach",
        archive="one set",
        plain_data_in_reach=True,
        typed=(NEWEST, Password(PHOTOS)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "folder", "password"),
                      restored=PHOTOS, tools_folder="removed",
                      never_says=(r"drives searched for discs:[^\r\n]*F:",)),
    ),
    # The owner, 2026-12-14 (#1229): a data disc with no label in reach.
    # Both scripts counted it as a data disc that is in, and asked no
    # question about the newest data disc (it has no label to show):
    # the restore went on with the copies on the META disc.  Now it is
    # as none: the newest data disc is asked for, and the first ENTER
    # says that the disc in has no label; the newest put in is taken.
    Journey(
        name="a data disc with no label in reach: the newest is asked for",
        archive="one set",
        unlabelled_in_reach=True,
        typed=("", NEWEST, Password(PHOTOS)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "newest data disc", "folder",
                             "password"),
                      restored=PHOTOS, tools_folder="removed",
                      says=(r"has no (?:LCSAS )?label in (?:a|its) VOLUME_INFO\.txt",
                            r"(?:Found the data disc labelled|newest data disc:) "
                            r"LCSAS_\w+")),
    ),
    # #1176: the META disc built after a backup that is on no disc yet
    # (made after the last burn, as between burns it always is).  It
    # carries only the backups on burned discs, as the data discs do, so
    # the newest data disc is not called an older one (it was: "This
    # disc carries 2 backups of 'documents'; the copy from the META disc
    # knows 3."), and the newest backup on it is restored.
    Journey(
        name="META disc built after a backup that is on no disc",
        archive=UNBURNED_AFTER,
        typed=(NEWEST, Password(DOC)),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "folder", "password"),
                      restored=DOC, tools_folder="removed",
                      never_says=(r"[Cc]arries \d+ backups? of",
                                  r"OLDER backup", r"You chose an older disc")),
    ),
    # #992: a disc whose every set is retired is this archive's, not
    # another's: the META disc names the retired set (RETIRED_SETS.txt).
    # Put in at the newest data disc question, as #959's sentence says,
    # its set is listed and restored, and the sentence is printed.
    Journey(
        name="a disc whose sets are all retired put in at the question",
        archive="a retired set's disc",
        typed=(Insert("oldest"), Pick(RETIRED), Password(RETIRED), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "password", "another set"),
                      restored=RETIRED, tools_folder="removed",
                      says=(_RETIRED_SENTENCE,),
                      never_says=(r"different\s+LCSAS\s+archive",)),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #1218: the META disc is from before its one set was retired, so
    # the newest data disc shares no set with it.  The disc's own
    # retired-set list names that set: the disc is this archive's, and
    # its set is listed beside the META disc's and restored.
    Journey(
        name="a META disc whose sets were all retired since",
        archive=OLD_META,
        typed=(NEWEST, Pick(DOC), Password(DOC), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "password", "another set"),
                      restored=DOC, tools_folder="removed",
                      never_says=(r"different\s+LCSAS\s+archive",)),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #1218: the retired set itself, from that META disc's copy.  Its
    # list cannot say that the set was retired, nor that its newest
    # backups may be on a later disc than its copy knows; the data
    # disc's list can, so #959's sentence is printed.
    Journey(
        name="a set retired since the META disc was built",
        archive=OLD_META,
        typed=(NEWEST, Pick(RETIRED), Password(RETIRED), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "password", "another set"),
                      restored=RETIRED, tools_folder="removed",
                      says=(_RETIRED_SENTENCE,),
                      never_says=(r"different\s+LCSAS\s+archive",)),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #1160 R1: the set-id rule, held with no restore program.  Whether
    # a disc is a disc of this archive (CONTEXT.md) is decided by each
    # script from the files on the disc alone: metadata/<id>/keys
    # against the META disc's sets and its RETIRED_SETS.txt (restore.sh:
    # disc_foreign, in_archive, disc_all_retired, disc_retires_ours,
    # retired_lines; restore.bat: :disc_foreign, :df_one, :retired_line,
    # :df_retires).  Each script
    # decides it for the discs in reach before it chooses a recovery
    # tier; whether a catalog is a catalog for this backup set is the
    # readers' question, not this one.  So the META disc here has no
    # restore program at all, and Python is turned off, so tier 3
    # cannot run from the computer's own python3: each script still
    # refuses the other archive's disc in reach, takes the disc in the
    # drive whose sets are all retired, lists its set and says #959's
    # sentence, and only then stops with exit 64, before the folder
    # question.
    # The discs are in reach from the start, and the newest data disc
    # question is turned off (LCSAS_NEWEST_DISC_PROMPT=0): that is the
    # disc question, not the set-id rule.  With no restore program
    # neither script asks it (#631, #1171), with no data disc in or with
    # one in: the two journeys after these.
    Journey(
        name="no restore program: a disc of another archive is still refused",
        archive=NO_TIER_FOREIGN,
        env={"LCSAS_ALLOW_PYTHON_TIER": "0", "LCSAS_NEWEST_DISC_PROMPT": "0"},
        foreign_in_reach=True,
        typed=(),
        expect=Expect(exit=ScriptExit.NO_RECOVERY_BIN, asked=(),
                      says=(r"The disc labelled OTHER_\w+ belongs to a\s+different "
                            r"LCSAS archive",)),
    ),
    Journey(
        name="no restore program: a disc whose sets are all retired is still taken",
        archive=NO_TIER_RETIRED,
        env={"LCSAS_ALLOW_PYTHON_TIER": "0", "LCSAS_NEWEST_DISC_PROMPT": "0"},
        in_drive="oldest",
        typed=(Pick(RETIRED),),
        expect=Expect(exit=ScriptExit.NO_RECOVERY_BIN, asked=("which set",),
                      says=(_RETIRED_SENTENCE,),
                      never_says=(r"different\s+LCSAS\s+archive",)),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #1171: with no restore program, neither script asks for the newest
    # data disc, nor whether a data disc in is the highest: no data disc
    # can be read, so a disc swap cannot help.  restore.bat did not ask
    # with lcsas-restore.exe missing from #631 (e7c6c290); restore.sh
    # asked, and stopped with exit 64 only after the swap.  Both now stop
    # at once, before the folder question.  With tier 1 missing and
    # another of its own tiers here, and no labelled data disc in, each
    # asks for the newest one: restore.bat since #1274 when
    # rustic-static.exe is here (it runs no tier 2b or 3; not for
    # --list-snapshots), as restore.sh does for any tier it runs
    # (a_tier_is_here; for --list-snapshots tier 1 or tier 3, the ones
    # that list, #1276).  With a labelled data disc in they still differ:
    # restore.sh asks whether it is the highest with any tier, restore.bat
    # only with tier 1, as its tier 2 reads the disc in and asks for no
    # disc (#1274).  No journey meets that (restore.bat's archives keep
    # lcsas-restore.exe, or have no restore program at all), so it is not
    # in DIFFERENCES; restore.bat's side is pinned under wine
    # (test_restore_bat_journey_wine.py, test_tier1_missing_*).
    Journey(
        name="no restore program: the newest data disc is not asked for",
        archive=NO_TIER_FOREIGN,
        env={"LCSAS_ALLOW_PYTHON_TIER": "0"},
        typed=(),
        expect=Expect(exit=ScriptExit.NO_RECOVERY_BIN, asked=()),
        no_host_reader=True,
    ),
    Journey(
        name="no restore program: the data disc in is not asked about",
        archive=NO_TIER_RETIRED,
        env={"LCSAS_ALLOW_PYTHON_TIER": "0"},
        in_drive="oldest",
        typed=(Pick(RETIRED),),
        expect=Expect(exit=ScriptExit.NO_RECOVERY_BIN, asked=("which set",),
                      says=(_RETIRED_SENTENCE,)),
        differs={"bat": Differs(because=("menu by number",))},
        no_host_reader=True,
    ),
    # rc14 Q9 (a): a set added after the META disc was built, its
    # password split.  The old META disc, and the highest-numbered disc
    # put in at the question: the menu lists the late set with its split
    # note, and tier 1 asks only for discs of the second session, the
    # one that holds it (its packs need two discs).
    Journey(
        name="a set added after the META disc: the highest disc lists it, split",
        archive=LATE,
        typed=(NEWEST, Pick(LETTERS), Card(LETTERS, 1), Card(LETTERS, 3), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "card, 0 typed", "card, 1 typed", "another set"),
                      restored=LETTERS, tools_folder="removed",
                      disc_asked=True, disc_session=2, says=_LATE_MENU,
                      never_says=(r"If you have a newer data disc",)),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # rc14 Q9 (b): a set of the first session, from the same discs: the
    # highest disc knows as many of its backups as the META disc, so no
    # older-disc question; tier 1 asks for the first session's disc.
    Journey(
        name="a set added after the META disc: an older set asks no older-disc question",
        archive=LATE,
        typed=(NEWEST, Pick(DOC), Password(DOC), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "password", "another set"),
                      restored=DOC, tools_folder="removed",
                      disc_asked=True, disc_session=1, says=_LATE_MENU,
                      never_says=(r"If you have a newer data disc",
                                  r"[Cc]arries \d+ backups? of",
                                  r"OLDER backup")),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # rc14 Q9 (c), Q10: a disc of the first session in the drive at the
    # start.  It is named, and the highest-numbered disc asked for; that
    # one put in is taken, and the menu lists the late set.
    Journey(
        name="a set added after the META disc: an older disc in first, asked for the highest",
        archive=LATE,
        in_drive="oldest",
        typed=(Insert("newest"), Pick(LETTERS), Card(LETTERS, 1), Card(LETTERS, 3),
               "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("highest data disc", "which set", "folder",
                             "card, 0 typed", "card, 1 typed", "another set"),
                      restored=LETTERS, tools_folder="removed",
                      disc_asked=True, disc_session=2,
                      says=(r"The disc in the drive is LCSAS_\w+_0001\.\r?\n",
                            r"Use the highest-numbered disc you have: it knows every "
                            r"backup set\.",
                            r"If LCSAS_\w+_0001 is the highest, press ENTER\.",
                            *_LATE_MENU),
                      never_says=(r"is lower-numbered than",
                                  r"If you have a newer data disc")),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #966 item 1: an ENTER pressed late (after a disc mounted by itself)
    # answered "another set?" with No, and the tools folder and the pack
    # cache went.  An empty answer asks again; only n ends.  Item 2: the
    # end says where the files are and how many.
    Journey(
        name="a stray ENTER at 'another set?' asks again",
        archive="two sets",
        typed=(NEWEST, Pick(PHOTOS), Password(PHOTOS), "", "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "folder",
                             "password", "another set", "another set"),
                      restored=PHOTOS, tools_folder="removed",
                      says=(r"Please type y or n",
                            r"Restore complete\.  4 files restored to:")),
        differs={"bat": Differs(because=("menu by number",))},
    ),
    # #966 item 6: the set question takes a loose answer: spaces, any
    # case, the start of a name; an empty line asks again.
    Journey(
        name="the set menu takes a loose answer",
        archive="two sets",
        typed=(NEWEST, "", "  holiday ", Password(PHOTOS), "n"),
        expect=Expect(exit=ScriptExit.OK,
                      asked=("newest data disc", "which set", "which set",
                             "folder", "password", "another set"),
                      restored=PHOTOS, tools_folder="removed"),
        differs={"bat": Differs(
            because=("menu by number", "empty at the menu"),
            asked=("newest data disc", "which set", "folder", "password",
                   "another set"),
            typed=(NEWEST, Pick(PHOTOS), Password(PHOTOS), "n"))},
    ),
    # #966 item 5: --list-snapshots lists the set's snapshots, with
    # their dates, and restores nothing.  #1193: so both scripts keep
    # the tools folder (restore.sh removed it, and with it a stopped
    # restore's pack cache and resume.sh).
    Journey(
        name="--list-snapshots",
        archive="one set",
        args=("--list-snapshots",),
        typed=(NEWEST, Password(PHOTOS)),
        expect=Expect(exit=ScriptExit.OK, asked=("newest data disc", "password"),
                      tools_folder="kept",
                      says=(r"ID +TIME +PATH", r"\n[0-9a-f]{8}  20\d\d-")),
    ),
    # #966 item 5: --snapshot naming no snapshot of the set is said as
    # such, and no command to carry on is offered (it would fail again).
    Journey(
        name="--snapshot of no snapshot: said, nothing to carry on",
        archive="one set",
        args=("--snapshot", "abcdef12"),
        typed=(NEWEST, Password(PHOTOS)),
        expect=Expect(exit=ScriptExit.FAILED,
                      asked=("newest data disc", "folder", "password"),
                      says=(r"No snapshot of Holiday photos starts with abcdef12",
                            r"--list-snapshots")),
    ),
    Journey(
        name="--snapshot names the snapshot",
        archive="one set",
        args=("--snapshot", Snapshot(PHOTOS)),
        typed=(NEWEST, Password(PHOTOS)),
        expect=Expect(exit=ScriptExit.OK, asked=("newest data disc", "folder", "password"),
                      restored=PHOTOS, tools_folder="removed"),
    ),
)
