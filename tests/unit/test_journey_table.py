"""The restore journeys' table (#895), checked without running a script.

``tests/recovery_hardening/test_journeys.py`` runs each journey through
restore.sh and restore.bat; it needs rustic, xorriso and wine.  This
checks, on every run, what it relies on: each difference a journey
records is named and explained, and the prompt table finds each
script's questions in the order they are printed.
"""
from __future__ import annotations

from tests.contract.journeys import (
    DIFFERENCES,
    JOURNEYS,
    PROMPTS,
    Folder,
    box_labels,
    find_prompt,
)


def test_every_difference_is_named_and_explained() -> None:
    """A journey's ``differs`` names only DIFFERENCES entries, each with
    what differs and why; and every entry is used by some journey."""
    used: set[str] = set()
    for j in JOURNEYS:
        assert set(j.differs) <= {"sh", "bat"}, j.name
        for d in j.differs.values():
            assert d.because, f"{j.name}: a difference with no reason"
            unknown = set(d.because) - set(DIFFERENCES)
            assert not unknown, f"{j.name}: {sorted(unknown)} not in DIFFERENCES"
            used |= set(d.because)
    for key, diff in DIFFERENCES.items():
        assert diff.what and diff.why, key
    assert used == set(DIFFERENCES), f"unused: {sorted(set(DIFFERENCES) - used)}"


def test_journey_names_are_unique_and_typed_lines_cover_the_questions() -> None:
    names = [j.name for j in JOURNEYS]
    assert len(names) == len(set(names))
    driver_keys = {p.key for p in PROMPTS if p.by_driver}
    for j in JOURNEYS:
        for leg in (j, j.then) if j.then is not None else (j,):
            for script in ("sh", "bat"):
                asked = [k for k in leg.expect_for(script).asked
                         if k not in driver_keys]
                typed = leg.typed_for(script)
                # One typed line per question the person answers; a
                # Folder answers a folder question, which the driver
                # answers when no Folder is typed (#953).
                lines = [t for t in typed if not isinstance(t, Folder)]
                assert len(asked) == len(lines), (j.name, script, asked)
                folders = [t for t in typed if isinstance(t, Folder)]
                assert len(folders) <= leg.expect_for(script).asked.count("folder"), (
                    j.name, script)


def _keys(text: str, script: str) -> list[str]:
    keys, pos = [], 0
    while (hit := find_prompt(text, pos, script)) is not None:
        keys.append(hit.key)
        pos = hit.end
    return keys


def test_find_prompt_reads_restore_sh_questions_in_order() -> None:
    text = (
        "  Press ENTER when it is in; S then ENTER to skip\r\n"
        "ENTER, S or Q: \r\n"
        "Several backup sets on this archive:\r\n  1) a\r\n  2) b\r\n"
        "Choose a backup set (number or name): a\r\n"
        "Type the password for a, then ENTER (Q then ENTER to quit).\r\n"
        "Nothing shows on the screen while you type the password: that is "
        "normal.\r\n"
        "Password: \r\n"
        "Share cards typed so far: 1 of the 2 needed.\r\n"
        "Type the words of any share card you have not typed yet, on one line,\r\n"
        "then ENTER (or Q to quit).\r\n> words\r\n"
        "\r\nRestore another backup set from these discs? [y/N] "
    )
    assert _keys(text, "sh") == ["newest data disc", "which set", "password",
                                 "card, 1 typed", "another set"]


def test_find_prompt_reads_the_older_disc_question_in_both_scripts() -> None:
    """#1002: the older-disc question ends "ENTER, O, S or Q: " in both
    scripts, and is not taken for the newest data disc question."""
    sh = ("ENTER, S or Q: \r\n"
          "S then ENTER: use the copy from the META disc.\r\n"
          "  The META disc's copy may name a backup that is on no disc.\r\n"
          "Q then ENTER: quit.\r\n"
          "ENTER, O, S or Q: ")
    assert _keys(sh, "sh") == ["newest data disc", "fewer backups"]
    bat = ("Newest data disc: \r\n"
           " S then ENTER: use the copy from the META disc.\r\n"
           "   The META disc's copy may name a backup that is on no disc.\r\n"
           " Q then ENTER: quit.\r\n"
           "ENTER, O, S or Q: ")
    assert _keys(bat, "bat") == ["newest data disc", "fewer backups"]


def test_find_prompt_reads_restore_bat_questions_in_order() -> None:
    text = (
        "Newest data disc: \r\n"
        "Which one do you want to restore? [1]: \r\n"
        "Restore to which folder? [C:\\Users\\me\\Documents\\restored]: \r\n"
        "Share cards typed so far: 0 of the 2 needed.\r\n"
        "Type the words of any share card you have not typed yet, on one line,\r\n"
        "then ENTER (or Q to quit).\r\n"
        "Words of the card: \r\n"
        "Password: \r\n"
        "Restore another backup set from these discs? [y/N]: \r\n"
        "Press any key to continue . . . "
    )
    assert _keys(text, "bat") == ["newest data disc", "which set", "folder",
                                  "card, 0 typed", "password", "another set",
                                  "pause"]
    # "Password: " inside a word is not the question.
    assert _keys("the Repository password: is wrong", "bat") == []


def _box(labels: list[str], note: bool = False) -> str:
    """Tier 1's disc question, as disc_locator.c prints it."""
    frame = "+" + "-" * 58 + "+"
    lines = ["", frame, "| A disc is required for the next file.                    |"]
    if labels:
        lines.append("| It is on any disc labelled:                              |")
        lines += [f"|   {lab:<54} |" for lab in labels]
    lines += ["|                                                          |",
              "| Insert the right disc and press ENTER to retry.          |",
              "| Type 'q' then ENTER to stop for now.                     |"]
    if note:
        lines.append("| (A disc that mounts by itself is found without ENTER.)   |")
    lines += [frame, "> "]
    return "\r\n".join(lines)


def test_tier1_box_is_one_question_with_its_labels() -> None:
    for note in (False, True):
        text = "before\r\n" + _box(["LCSAS_TEST_TINY_2026_0001"], note)
        hit = find_prompt(text, 0, "sh")
        assert hit is not None and hit.key == "disc" and hit.by_driver
        assert hit.end == len(text)
        assert box_labels(text[hit.start:hit.end]) == ["LCSAS_TEST_TINY_2026_0001"]
    assert box_labels(_box([])) == []


def test_the_retired_sentence_is_retiredset_sentence() -> None:
    """#992: the journeys look for #959's sentence as the scripts print
    it.  Its first two sentences are ``RetiredSet.sentence()``'s (the
    discs, the estate card and ``repo retire`` print that one); the
    scripts' last sentence is their own (#1010): they know one label
    only, which since #1019 may be a disc kept at another location."""
    import re

    from lcsas.db.repos import RetiredSet
    from tests.contract.journeys import _RETIRED_SENTENCE

    said = RetiredSet("photos", "LCSAS_BD25_2026_0010", "2026-03-02",
                      "0f1e2d3c").sentence()
    shared = said[:said.index("To restore it,")]
    assert shared == ("photos: retired after 2026-03-02.  Its backups are on the "
                      "discs up to LCSAS_BD25_2026_0010.  "), said
    script = (shared + "To restore it, use LCSAS_BD25_2026_0010 as the newest data "
              "disc, or, if you do not have it, the highest-numbered data disc "
              "you have that is listed for it on the estate card.")
    assert re.fullmatch(_RETIRED_SENTENCE, script), script
    # Both labels are the one label of RETIRED_SETS.txt.
    other = script.replace("use LCSAS_BD25_2026_0010", "use LCSAS_BD25_2026_0009")
    assert not re.fullmatch(_RETIRED_SENTENCE, other)
