r"""restore.bat over a large pick list, under wine: 20+ data discs (#1302).

The counterpart of tests/integration/test_restore_sh_many_discs.py, on
the same archive: one set, made with the owner's commands and real
rustic, on 20 or more TEST_TINY discs.  The other restore.bat journeys
have two or three discs.  RESTORE.txt ("EXPECTED SWAP COUNT") promises
one swap a disc, which holds only while each disc's packs are kept in the pack cache; a
disc asked for twice does not show at three discs and costs an heir an
evening at twenty.

One drive, D:.  The newest data disc goes in at its question, then at
each disc prompt a disc the box names.  Checks: every file comes back
byte for byte, by tier 1; every disc is asked for, none twice.

Wine cannot run the relaunch from the tools folder, so the run starts in
the tools folder, as the relaunch line starts it (LCSAS_RELOCATED); see
test_restore_bat_journey_wine.py.

Not named ``test_restore_*.py``: ``make shell-coverage`` runs that glob
again, and this long run adds no trace of restore.sh.
"""

from __future__ import annotations

import re
import shutil
import time
from collections import Counter
from pathlib import Path

import pytest

from tests.integration.scratch_install import tree_digest
from tests.integration.test_restore_sh_many_discs import (  # noqa: F401
    MIN_DISCS,
    SET,
    archive,
)
from tests.recovery_hardening.test_restore_bat_journey_wine import (  # noqa: F401
    BOX_END,
    NAMED,
    PROGRAMS,
    PROMPT,
    RESTORE_BAT,
    WIN_BIN,
    _Archive,
    _assert_clean,
    _map_drive,
    _Run,
    _tools_folder,
    _Wine,
    _write_meta,
    fresh,
    wine,
)

_WINE_OK = shutil.which("wine") is not None
_BINS_OK = all((WIN_BIN / p).is_file() for p in PROGRAMS)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_rustic,
    pytest.mark.requires_xorriso,
    pytest.mark.skipif(
        not (_WINE_OK and RESTORE_BAT.is_file() and _BINS_OK),
        reason=(
            f"restore.bat many-discs wine test requires wine "
            f"(present={_WINE_OK}), {RESTORE_BAT} and the Windows programs "
            f"in {WIN_BIN}"
        ),
    ),
]

#: The whole run: some 30 discs, each copied to the pack cache.
RUN_S = 900
RUN_ENDS = re.compile(r"Press any key|Restore complete")


def _box(run: _Run, seen: int) -> str | None:
    """The text of disc prompt number *seen* (0 the first), or None when
    the run ends (or its time is up) with no further prompt."""
    while True:
        text = run.text
        ends = [m.end() for m in BOX_END.finditer(text)]
        if len(ends) > seen:
            end = ends[seen]
            start = text.rfind("\n", 0, text.rfind(PROMPT, 0, end)) + 1
            return text[start:end].replace("\r", "")
        if (RUN_ENDS.search(text, run.pos) or run.proc.poll() is not None
                or time.monotonic() > run.deadline):
            return None
        time.sleep(0.2)


def test_restore_bat_asks_for_each_of_many_discs_once(
    request: pytest.FixtureRequest, tmp_path: Path,
) -> None:
    prefix: _Wine = request.getfixturevalue("fresh")
    many = request.getfixturevalue("archive")
    labels = sorted(many.discs)
    assert len(labels) >= MIN_DISCS

    # The META disc knows the set, as one made after the first burn does.
    meta = tmp_path / "meta"
    _write_meta(meta, [], created_at="2020-01-01T10:00:00.000000+00:00")
    shutil.copytree(many.discs[labels[0]] / "metadata", meta / "metadata")
    _tools_folder(prefix, _Archive(meta, {}, []), "lcsas-many")

    asked: Counter[str] = Counter()
    boxes = 0
    _map_drive(prefix.prefix, "d", meta)
    run = _Run(prefix, "C:\\lcsas-many\\recovery\\scripts\\restore.bat",
               {"LCSAS_RELOCATED": "D:\\"})
    run.deadline = time.monotonic() + RUN_S
    try:
        run.expect("Newest data disc: ")
        _map_drive(prefix.prefix, "d", many.discs[labels[-1]])
        run.send("")
        run.answer("Restore to which folder?", "C:\\many")
        run.answer("Password: ", many.install.key(SET).read_text().strip())
        while (box := _box(run, boxes)) is not None:
            boxes += 1
            named = [lab for lab in NAMED.findall(box) if lab in many.discs]
            if not named or boxes > 2 * len(labels):
                run.send("q")
                continue
            asked[named[0]] += 1
            _map_drive(prefix.prefix, "d", many.discs[named[0]])
            run.send("")
    finally:
        rc = run.finish()
    out = run.text

    _assert_clean(out)
    assert rc == 0, f"rc={rc}, {boxes} disc prompts, asked {dict(asked)}\n{out[-4000:]}"
    assert "Restore complete" in out, out[-4000:]
    assert "[tier 1] running" in out and "[tier 2]" not in out, out[-4000:]
    assert tree_digest(prefix.drive_c / "many" / SET) == tree_digest(
        many.install.data(SET))

    twice = {lab: n for lab, n in asked.items() if n > 1}
    assert not twice, f"asked for again (the pack cache should prevent it): {twice}"
    # The newest disc went in first; every other one holds packs of the
    # one backup, so each must have been asked for.
    never = set(labels) - set(asked) - {labels[-1]}
    assert not never, f"never asked for: {sorted(never)}"
