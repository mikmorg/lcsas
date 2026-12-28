"""Smoke tests for recovery/scripts/restore.bat target dispatch.

Windows `.bat` scripts can't be executed on Linux, so we settle for
static-content assertions: the file must contain the post-Phase-21.1
target string, must NOT carry the pre-Phase-21.1 ``x86_64-windows``
string, and must run the x86-64 programs on Windows on ARM too.
"""

from __future__ import annotations

import re
from pathlib import Path

RESTORE_BAT = Path(__file__).resolve().parents[2] / "recovery" / "scripts" / "restore.bat"


def test_restore_bat_uses_new_target_name():
    """restore.bat must build paths under bin\\x86_64-pc-windows-gnu\\.

    This is the canonical target name from
    docs/history/CROSS_PLATFORM_META_RFC.md §3.  The meta-builder writes its
    bundle to bin\\x86_64-pc-windows-gnu\\, so the .bat must match.
    """
    content = RESTORE_BAT.read_text()
    assert "x86_64-pc-windows-gnu" in content


def test_restore_bat_does_not_use_legacy_arch_name():
    """The pre-Phase-21.1 ``x86_64-windows`` name no longer matches
    the bundled-binary directory layout and must not appear in the
    dispatcher.  Regression guard against an accidental revert.

    Note: docstrings or comment lines that reference the legacy name
    for context are still allowed; we just bar it from the active
    `set "ARCH=..."` assignments.
    """
    content = RESTORE_BAT.read_text()
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("REM") or stripped.startswith("::"):
            continue
        assert "x86_64-windows" not in stripped, (
            f"legacy arch name still in restore.bat: {line!r}"
        )
        # Also catch the ARM64-as-supported regression.
        assert "set \"ARCH=aarch64-windows\"" not in stripped


def test_restore_bat_runs_the_x86_64_programs_on_windows_arm64():
    """#1219 (restore-bat-4): ARM64 was refused with exit 1 and told to
    install rustic, which cannot read a set from the discs.  Windows 11
    on ARM runs x86-64 programs itself, so it gets the same triple; where
    they do not start (Windows 10 on ARM), the start check says so
    (test_restore_bat_checks_that_the_restore_program_starts).  Not
    tried on a real ARM computer."""
    code = [ln.strip() for ln in RESTORE_BAT.read_text().splitlines()
            if ln.strip() and not ln.strip().startswith("REM")]
    arm = [ln for ln in code if '=="ARM64"' in ln]
    assert [" ".join(ln.split()) for ln in arm] == [
        'if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "ARCH=x86_64-pc-windows-gnu"'
    ], arm
    text = "\n".join(code).lower()
    assert "winget" not in text and "install rustic" not in text


def test_restore_bat_honors_lcsas_target_override():
    """The .bat must respect $LCSAS_PLATFORM so operators can override
    the auto-detected target (e.g. when running under emulation)."""
    content = RESTORE_BAT.read_text()
    assert "LCSAS_PLATFORM" in content


def test_restore_bat_probes_holographic_metadata_layout():
    """UX-01: restore.bat must discover repos under the holographic
    ``metadata\\<tenant>\\`` layout the meta-builder actually writes, and
    the single-drive RAM relocation must carry ``metadata`` along so
    discovery still works after the meta disc is ejected.

    The pre-UX-01 dispatcher probed only ``%RECOVERY%\\repo`` and
    ``%RECOVERY%`` — neither of which ever exists on a real meta-volume —
    and the relocation copied only ``bin`` + ``catalog.db``.  This guard
    bites against that regression.
    """
    content = RESTORE_BAT.read_text()

    # The holographic per-tenant metadata\ tree must be enumerated.  The
    # implementation walks metadata\<tenant>\ subdirs via the :scan_metadata
    # helper (which uses `dir /ad /b` — `for /d` globbing is unreliable
    # across CMD interpreters, notably wine).
    assert ":scan_metadata" in content, "no :scan_metadata repo probe helper"
    assert "%RECOVERY%\\metadata" in content, (
        "this-volume metadata\\ probe missing (relocated-RAM case)"
    )
    assert "%DISC_ROOT%\\metadata" in content, (
        "disc-root metadata\\ probe missing"
    )

    # The drive-letter scan (D..Z) for other mounted discs must be present,
    # so a data disc carrying metadata\<tenant>\ is discoverable when the
    # meta disc itself ships no repo.
    # (Through :scan_drive, which leaves out a disc of another archive,
    # #952.)
    assert "call :scan_drive %%L" in content
    assert 'call :scan_metadata "%1:\\metadata"' in content, (
        "no per-drive-letter metadata probe (other mounted discs)"
    )

    # LCSAS_BACKUP_SET must select a tenant (parity with restore.sh).
    assert "LCSAS_BACKUP_SET" in content

    # The relocation block must copy metadata into the tools folder
    # (#609: metadata\<id>\ at its top, where the copy's DISC_ROOT is).
    assert "!TOOLS!\\metadata\\%%T" in content, (
        "single-drive relocation does not carry metadata\\ into the tools folder"
    )

    # The dead-end "no restic repo" message must be gone in favour of the
    # actionable multi-path error.
    assert "could not find an LCSAS backup set" in content
    assert "no restic repo" not in content, (
        "the dead-end 'no restic repo' message must be replaced"
    )


def test_restore_bat_warns_before_overwriting_nonempty_target():
    """UX-07: restore.bat must guard a non-empty, non-LCSAS target.

    Functional .bat coverage lives in INFRA-01's Windows e2e
    (``windows-e2e.yml``) and the local wine suite; this is the cheap
    static check that the load-bearing strings are present: the hidden
    marker filename, the YES confirmation prompt and the override env
    var.  The guard must sit BEFORE the password prompt so the heir is
    stopped before typing a secret.  (Its exit code, 65, is run in
    tests/contract/script_contract.py, "no at the overwrite question".)
    """
    content = RESTORE_BAT.read_text()

    assert ".lcsas-restore-marker" in content, "marker filename missing"
    assert "Type YES" in content, "YES confirmation prompt missing"
    assert "LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER" in content, "override env var missing"

    # The guard must precede the password prompt.
    guard_at = content.find(".lcsas-restore-marker")
    pw_at = content.find('set /p "PW_TYPED=Password:')
    assert guard_at != -1 and pw_at != -1
    assert guard_at < pw_at, "non-empty-target guard must come before the password prompt"


def _code_lines(text: str, comment_prefixes: tuple[str, ...] = ("REM",)) -> list[str]:
    """Non-blank, non-comment lines of *text*, stripped."""
    lines = (ln.strip() for ln in text.splitlines())
    return [ln for ln in lines if ln and not ln.startswith(comment_prefixes)]


def _relocation_block(content: str) -> str:
    start = content.index("if defined LCSAS_RELOCATED goto :after_relocate")
    end = content.index("\n:after_relocate\n")
    return content[start:end]


def test_restore_bat_relocation_copies_bin_for_both_script_locations():
    """#531: the meta disc carries restore.bat twice, at the disc root
    (E:\\restore.bat, what the heir double-clicks) and at
    recovery\\scripts\\.  The relocation used to mirror "%~dp0..\\bin",
    which is E:\\bin from the root copy, so the RAM copy had no binaries
    and the restore died with "no working recovery method".  The copy
    must come from a root resolved for both layouts, and an empty copy
    must not be launched.  windows-e2e's root relocation leg is the
    functional proof; this is the cheap guard against a revert.

    Updated for #612: the programs are copied one by one through
    :copy_one (from "%SRC_ROOT%\\<path>"), not as a robocopy/xcopy of
    the whole bin tree, and the check after the copy looks at this
    computer's bin\\<arch>\\ only."""
    content = RESTORE_BAT.read_text()
    block = _relocation_block(content)
    copy_loop = (
        'for %%F in (lcsas-restore.exe lcsas-shares.exe lcsas-ecc.exe) '
        'do call :copy_one "bin\\%ARCH%\\%%F"'
    )
    code = _code_lines(block)
    assert copy_loop in code, "relocation no longer copies the programs"
    first_copy = block.index(copy_loop)

    # :copy_one copies from the resolved root, never from %~dp0..\bin.
    sub = _label_body(content, ":copy_one")
    assert 'copy /Y "%SRC_ROOT%\\%~1" "%TOOLS%\\recovery\\%~1" >nul 2>nul' in sub, sub
    assert not any("%~dp0..\\bin" in ln for ln in sub)

    # Both layouts are probed before the first copy.
    assert 0 <= block.find('if exist "%~dp0..\\bin\\"') < first_copy
    assert 0 <= block.find('if exist "%~dp0recovery\\bin\\"') < first_copy

    # A copy with no .exe falls back to running from the disc.
    check = block.find('dir /b "%TOOLS%\\recovery\\bin\\%ARCH%\\*.exe"')
    assert check > first_copy, "no empty-copy check after the bin copy"
    assert "goto :after_relocate" in block[check:block.index("copied recovery files to")]


def test_restore_bat_relaunch_reads_nothing_more_from_the_disc():
    """#532: while a batch file runs, cmd goes back to it when a `call`
    returns, even with `exit /b` on the same line or in a ( ) block, so
    after the heir ejected the meta disc a good restore ended in "The
    system cannot find the path specified." and exit 1.  Measured on
    windows-latest: only ending the disc copy with `(goto) 2>nul` BEFORE
    the call avoids it and keeps the relocated copy's exit code.  Ending
    the batch undoes setlocal (the cwd goes back to the disc), so the cd
    and the LCSAS_RELOCATED sentinel belong on the same line.
    """
    block = _relocation_block(RESTORE_BAT.read_text())
    code = _code_lines(block)
    assert code[-1].startswith(
        '(goto) 2>nul & cd /d %SystemDrive%\\ & set "LCSAS_RELOCATED=%~d0\\" '
        '& set "LCSAS_PASSWORD_FILE_ARG=%PWFILE_ARG%" '
        '& call "%TOOLS%\\recovery\\scripts\\restore.bat" %* & '
    ), code[-1]
    assert not any(ln.startswith('call "%TOOLS%') for ln in code), code
    # The reuse branch jumps straight to the same line (#609).
    assert code[-2:-1] == [":relaunch"], code[-3:]


def test_restore_bat_relaunch_removes_the_copy_and_keeps_its_exit_code():
    """#545: every relocated run left its copy, tens of MB, in %TEMP%.
    The disc copy's relaunch line removes it once the relocated copy
    returns.  Any command after the `call` replaces the exit code (a
    trailing `set` turned 7 into 0 on windows-latest), so the code is
    kept first and handed back by `cmd /c exit` as the very last
    command.  windows-e2e's relocated wrong-password leg is the
    functional proof (exit 77 through the relocation); this guards the
    order.

    Updated for #609: the copy now lives in the fixed tools folder and
    goes only when the restore finished, which the copy marks with
    TOOLS\\.done.  A stopped restore keeps it for "Resume LCSAS
    restore.bat".  The `if` is in parentheses: bare, it would take the
    `& cmd /c exit` after it as part of its own command.

    Updated (B2 review): and only when the folder is the restore's own,
    with .lcsas-tools in it (the check at the start refuses any other).

    Updated (PR #874): a folder still there after rmdir is removed again
    after two seconds.  windows-e2e once found the folder's bin\\<arch>
    left empty behind: a scanner still held the program that had just
    run, and the next run of the same code passed.  The `&` inside the
    clause has no spaces, so the split above keeps the clause whole."""
    line = _code_lines(_relocation_block(RESTORE_BAT.read_text()))[-1]
    cmds = [c.strip() for c in line.split(" & ")]
    call = cmds.index('call "%TOOLS%\\recovery\\scripts\\restore.bat" %*')
    assert cmds[call + 1:] == [
        'call set "LCSAS_RC=%%ERRORLEVEL%%"',
        '(if exist "%TOOLS%\\.done" if exist "%TOOLS%\\.lcsas-tools" '
        '(rmdir /s /q "%TOOLS%"&if exist "%TOOLS%\\" '
        '(ping -n 3 127.0.0.1 >nul&rmdir /s /q "%TOOLS%"))) 2>nul',
        "cmd /c exit %%LCSAS_RC%%",
    ], cmds


def test_restore_bat_takes_the_relocation_sentinel_out_of_the_callers_env():
    """#532: the relaunch sets LCSAS_RELOCATED in the CALLER's environment
    (the disc copy has already ended).  The relocated copy must take it
    into its own setlocal scope and clear it outside, or a second run from
    the same prompt would skip relocation."""
    content = RESTORE_BAT.read_text()
    code = _code_lines(content, ("REM", "@"))
    assert code[0] == (
        'for %%R in ("%LCSAS_RELOCATED%") do for %%P in ("%LCSAS_PASSWORD_FILE_ARG%") do '
        '(set "LCSAS_RELOCATED=" & set "LCSAS_PASSWORD_FILE_ARG=" & '
        'setlocal enabledelayedexpansion & set "LCSAS_RELOCATED=%%~R" & '
        'set "LCSAS_PASSWORD_FILE_ARG=%%~P")'
    ), code[0]
    assert "setlocal enabledelayedexpansion" not in code[1:], (
        "a second setlocal would bring the caller's LCSAS_RELOCATED back"
    )


def _code(content: str) -> list[str]:
    return _code_lines(content, ("REM", "@"))


def test_restore_bat_runs_no_program_from_the_current_folder():
    """#1226 (restore-bat-12): cmd looks for findstr, attrib or chcp in the
    current folder before Windows' own, so a findstr.bat beside a file
    the reader downloaded ran instead.  The switch that stops it is set
    right after the setlocal, before any program runs.  What it does is
    proved only on real cmd (windows-e2e's hand-over leg has decoys in
    the current folder); wine does not read it."""
    code = _code(RESTORE_BAT.read_text())
    assert code[1] == 'set "NoDefaultCurrentDirectoryInExePath=1"', code[:3]


def test_restore_bat_searches_the_meta_disc_letter_after_a_swap():
    """#604: on a machine with ONE optical drive every data disc goes into
    the META disc's own letter.  Up to rc5 restore.bat skipped that letter
    (SKIP_L), so tier 1 never looked there again.  It must now be passed
    as --pack-search, and as --mount-parent once the pack cache exists,
    as the very same string as --meta-disc (tier 1 compares them byte for
    byte; --meta-disc makes it skip the letter only while the META disc
    is in).  Functional proof: test_restore_bat_single_drive_wine.py and
    windows-e2e's single-drive leg."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    assert "SKIP_L" not in content, "the meta-letter skip is back (#604)"
    assert 'if defined LCSAS_RELOCATED set "DISC_LETTERS= %LCSAS_RELOCATED%"' in code
    assert 'if defined LCSAS_RELOCATED set "META_DISC_ARG=--meta-disc %LCSAS_RELOCATED%"' in code
    loop = code.index("for %%D in (%DISC_LETTERS%) do (")
    assert code[loop + 1] == 'set "PACK_SEARCH_ARGS=!PACK_SEARCH_ARGS! --pack-search %%D"'
    assert code[loop + 2] == (
        'if defined CACHE_OK set "PACK_SEARCH_ARGS=!PACK_SEARCH_ARGS! --mount-parent %%D"'
    )
    # --mount-parent nowhere else: without a cache tier 1 would open a
    # disc's catalog.db in place and hold the disc (#610).
    mounts = [ln for ln in code if "--mount-parent" in ln]
    assert mounts == [code[loop + 2]], mounts
    # The letters stay unquoted: "X:\" would end in \" (#615).
    assert not any('"--pack-search' in ln or '--pack-search "' in ln for ln in code)


def test_restore_bat_sets_up_the_pack_cache_before_tier1():
    """#610: Windows tier 1 ran without LCSAS_PACK_CACHE_DIR, so discs went
    back and forth.  restore.bat must set it (unless the caller did) and
    make the folder itself before tier 1 starts."""
    content = RESTORE_BAT.read_text()
    tier1 = content.index("----- Tier 1:")
    head = content[:tier1]
    assert 'set "LCSAS_PACK_CACHE_DIR=%TOOLS%\\pack-cache"' in head
    assert 'mkdir "%LCSAS_PACK_CACHE_DIR%"' in head
    assert 'if exist "%LCSAS_PACK_CACHE_DIR%\\" set "CACHE_OK=1"' in head


def test_restore_bat_passes_a_local_copy_of_the_catalog():
    """#610: a catalog.db passed in place on a data disc stays open for the
    whole restore and holds that disc in the drive.  Tier 1 gets a copy
    in TOOLS, never a disc path."""
    code = _code(RESTORE_BAT.read_text())
    args = [ln for ln in code if "CATALOG_ARG=--catalog" in ln]
    assert args == ['set "CATALOG_ARG=--catalog "!CATALOG_COPY!""'], args
    assert 'set "CATALOG_COPY=%TOOLS%\\catalog.db"' in code
    assert 'copy /Y "%CATALOG_PICK%" "%CATALOG_COPY%" >nul 2>nul' in code


def test_restore_bat_passes_lcsas_interactive_through():
    """LCSAS_INTERACTIVE reaches tier 1 as --interactive, so a harness that
    feeds the disc prompt through a pipe can make tier 1 ask."""
    content = RESTORE_BAT.read_text()
    for value in ("on", "off", "auto"):
        assert f'set "INTERACTIVE_ARG=--interactive {value}"' in content
    tier1 = content[content.index("----- Tier 1:"):content.index("----- Tier 2:")]
    assert "%INTERACTIVE_ARG%" in tier1


def test_restore_bat_stops_without_tier2_for_a_metadata_only_set():
    """#615: after 'q' at the disc prompt (or any other tier-1 failure but
    77) restore.bat fell into tier 2, which reads packs only from the
    set's own data\\ folder.  A set under metadata\\<id>\\ has none, so
    tier 2 could only fail and then say "no working recovery method".
    The script must stop there instead, from a top-level label (an
    `exit /b` inside the tier-1 block does not reach `cmd /c`, #384).

    That it stops, without tier 2, with tier 1's code and the advice to
    carry on is run in tests/contract/script_contract.py ("tier 1
    failed, set read from the discs", "tier 1 usage error").  Kept here:
    what wine cannot show."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    label = code.index(":tier1_stopped")
    # Static: only real cmd.exe drops an exit code given inside a block.
    assert label > code.index(":wrong_password"), "must sit at top level, after the exits"
    body = code[label:]
    # Updated (B2 review): /f, as for every delete of the password file.
    assert 'del /f /q "%PWFILE%" >nul 2>nul' in body


def test_restore_bat_target_cannot_end_in_a_backslash():
    """#615: --restore-folder "E:\\" ends in \\", which the program reads as a
    quote, so the folder swallowed every later argument; and a TARGET
    left in the environment won over the default on an empty answer.

    A whole drive is refused and the question asked again: tier 1 makes
    the folder with mkdir and accepts only "already exists", and Windows
    answers "access denied" for the top of a drive.  Functional proof:
    test_restore_bat_wine_smoke.py::test_whole_drive_target_is_asked_again."""
    code = _code(RESTORE_BAT.read_text())
    ask = code.index('set /p "TARGET=Restore to which folder? [%DEFAULT_TARGET%]: "')
    # Updated (B2 review): the line that says Q quits comes first.
    assert code[ask - 4:ask] == [
        ":ask_target",
        'set "TARGET="',
        "if defined FOLDER_ARG goto :target_from_flag",
        "echo Type a folder, or ENTER for the one in brackets; Q then ENTER quits."]
    after = code[ask:ask + 40]
    assert 'if defined TARGET set "TARGET=!TARGET:"=!"' in after
    assert 'set "TARGET=!TARGET:~0,-1!"' in after
    drive = after.index('if "!TARGET:~-1!"==":" (')
    assert after.index('if not defined TARGET set "TARGET=%DEFAULT_TARGET%"') < drive
    refusal = after[drive:after.index(")", drive)]
    assert "goto :ask_target" in refusal, refusal
    assert not any(ln.startswith("set ") for ln in refusal), refusal
    targets = [ln for ln in code if ln.startswith('"%BIN%"')
               and ("--restore-folder " in ln or "restore %SNAP% " in ln)]
    assert len(targets) == 2 and all('"%TARGET%"' in ln for ln in targets), targets


def test_restore_bat_stop_banner_prints_the_folder_verbatim():
    """The banner after a tier-1 stop names the folder that holds the
    files restored so far.  `echo %TARGET%` is expanded before cmd splits
    the line, so a folder such as "Photos & Videos" was cut at the "&"
    and cmd tried to run "Videos".  `!TARGET!` is expanded after."""
    code = _code(RESTORE_BAT.read_text())
    body = code[code.index(":tier1_stopped"):]
    kept = body.index("echo  The files restored so far are kept in:")
    assert body[kept + 1] == "echo    !TARGET!", body[kept:kept + 2]


def test_restore_bat_disk_full_names_the_pack_cache():
    """#1219: exit 74 named only the restore folder, not the other thing
    that fills the drive.  Only when there is a pack cache, on the drive
    of the restore folder.  Functional proof: the two "disk full" rows of
    tests/contract/script_contract.py (wine)."""
    code = _code(RESTORE_BAT.read_text())
    body = code[code.index(":tier1_stopped"):]
    at = body.index('if not "%RC%"=="74" goto :cache_room_said')
    assert body[at + 1:at + 12] == [
        "if not defined CACHE_OK goto :cache_room_said",
        'for %%I in ("%TARGET%") do set "SP_TDRV=%%~dI"',
        'for %%I in ("%LCSAS_PACK_CACHE_DIR%") do set "SP_CDRV=%%~dI"',
        'if not "!SP_TDRV:~1!"==":" goto :cache_room_said',
        'if /i not "!SP_TDRV!"=="!SP_CDRV!" goto :cache_room_said',
        "echo  The pack cache, the copies of the discs read so far, is in",
        "echo    !LCSAS_PACK_CACHE_DIR!",
        "echo  What is in it can be deleted to make room; the restore then",
        "echo  asks for those discs again.",
        ":cache_room_said",
        "echo."]
    # The label once: a second one behind it would print the lines anyway.
    assert code.count(":cache_room_said") == 1


def test_restore_bat_check_disc_says_a_repair_takes_hours():
    """#1219: said before the repair starts, with what a stopped one
    leaves."""
    code = "\n".join(_code(RESTORE_BAT.read_text()))
    said = code.index("For a full disc this can take hours.")
    assert (code.index("[check-disc] repairing in place") < said
            < code.index("!CHECK_IMG!.part can be deleted.")
            < code.index('"!ECC_BIN!" fix "!CHECK_IMG!"'))


# ---------------------------------------------------------------------
# rc6 PR B2 (drill #476): the Windows journey from a disc.
# ---------------------------------------------------------------------


def _label_body(content: str, label: str) -> list[str]:
    """Code lines from ``label`` up to the next top-level ``goto :eof``
    or ``exit /b`` (the end of a subroutine or of a terminal label)."""
    code = _code(content)
    start = code.index(label)
    body = []
    for ln in code[start:]:
        body.append(ln)
        if ln in ("goto :eof",) or ln.startswith("exit /b"):
            break
    return body


#: The line that leads every run but --check-disc past its section.
_CHECK_DISC = 'if /i not "%~1"=="--check-disc" goto :check_disc_done'


def _exits_in_blocks(content: str) -> list[str]:
    """The ``exit /b`` lines of a .bat that stand inside a ( ) block.  The
    script opens a block at the end of a line and closes it at the start
    of one; a bracket opened and closed on one line counts too."""
    depth = 0
    found = []
    for ln in _code(content):
        bare = re.sub(r"\^.", "", ln)
        if bare.startswith(")"):
            depth -= 1
        printed = re.match(r"(?:>>?\S+\s+)?echo\b", bare)
        inline = re.search(r"\([^)]*\bexit /b", bare)
        if re.search(r"\bexit /b", bare) and not printed and (depth or inline):
            found.append(ln)
        if not printed and bare.endswith("("):
            depth += 1
    assert depth == 0, f"unbalanced: {depth}"
    return found


def test_restore_bat_never_exits_inside_a_block():
    """#1227 (restore-bat-13): on real Windows an exit code given inside a
    ( ) block may not reach ``cmd /c``, which then returns 0 (#384).
    Fourteen exits still stood in one, all of --check-disc's among them:
    0 for "image not found" would read as "no damage"."""
    content = RESTORE_BAT.read_text()
    assert content.count("exit /b") > 30
    assert _exits_in_blocks(content) == []


def test_the_block_check_sees_an_exit_in_a_block():
    """The check above is not vacuous."""
    assert _exits_in_blocks(
        'if "%A%"=="" (\n    echo no ^(A^)\n    if x==y (\n'
        "        exit /b 3\n    ) else (\n        exit /b 4\n    )\n)\n"
        "if x==y (echo a & exit /b 5)\necho exit /b 6\nexit /b 7\n") == [
            "exit /b 3", "exit /b 4", "if x==y (echo a & exit /b 5)"]


def test_restore_bat_check_disc_exit_codes():
    """#1227: each end of --check-disc, by its label.  Run under wine in
    test_restore_bat_ecc_dispatch_wine.py; on real cmd, windows-e2e."""
    content = RESTORE_BAT.read_text()
    assert _CHECK_DISC in _code(content)
    for label, code in (("intact", 0), ("fixed", 0), ("part_fixed", 1),
                        ("unread", 3), ("no_arg", 3), ("no_image", 3),
                        ("folder", 3), ("no_tool", 3), ("no_ecc", 5)):
        body = _label_body(content, f":check_disc_{label}")
        assert body[-2:] == ["pause", f"exit /b {code}"], body


def test_restore_bat_write_probes_send_errors_away_first():
    """#611: the write probe printed "Access is denied." on every start
    from a disc.  cmd reports a redirect it cannot open itself.  Real cmd
    prints it on its OWN stderr, so only a 2>nul on a block around the
    write catches it (windows-e2e showed the bare 2>nul-first form still
    printing it).  Wine prints it unless the 2>nul comes FIRST on the
    command (the wine tests showed the bare block form printing it).  So
    each write that may fail has both: `(2>nul > "file" echo ...) 2>nul`.
    The marker in the restore folder, .done, .lcsas-tools, archive.txt
    and merged-from.txt use the same form.  Functional proof: the wine
    relocation tests (a read-only META folder) and every windows-e2e
    relocation leg check for "Access is denied"."""
    code = _code(RESTORE_BAT.read_text())
    assert '(2>nul > "%PROBE%" echo.) 2>nul' in code
    # The marker lists the ids of the sets restored there (#953).
    assert '(2>nul >> "%MARKER%" echo !SET_ID!) 2>nul' in code
    assert not [ln for ln in code if ln.startswith("2>nul >") or ln.startswith("(>")]
    names = ("%PROBE%", "%MARKER%", '%TOOLS%\\.done', '%~1\\.lcsas-tools',
             '%TOOLS%\\archive.txt', '%TOOLS%\\merged-from.txt')
    seen = 0
    for ln in code:
        for name in names:
            if f'> "{name}"' in ln:
                seen += 1
                assert ln.startswith("(2>nul >") and ln.endswith(") 2>nul"), (
                    f"redirect error escapes: {ln}")
    assert seen == len(names), seen


def test_restore_bat_warns_about_quickedit_before_the_copy():
    """#613: a click in the console window starts QuickEdit's "Select"
    mode, which pauses the restore, and nothing told the reader.  The
    note comes first, before the long copy, once (the relocated copy does
    not repeat it), and says how to get out of it.  QuickEdit is not
    switched off: that would change the reader's console settings."""
    content = RESTORE_BAT.read_text()
    note = content.index("PAUSES the restore")
    assert note < content.index('(2>nul > "%PROBE%" echo.) 2>nul')
    assert note < content.index("call :copy_one")
    head = content[:note]
    assert head.rstrip().endswith("echo  A click selects text and"), head[-200:]
    guard = head.rindex("if not defined LCSAS_RELOCATED (")
    assert "Esc" in content[note:note + 300]
    assert "right-click" in content[note:note + 300]
    assert guard > content.index("setlocal enabledelayedexpansion")
    assert not any("reg add" in ln for ln in _code(content)), "no registry change"


def test_restore_bat_relocation_copies_only_this_platform():
    """#612: the relocation copied the whole recovery\\bin (744 MB, six
    kinds of computer) without a word.  It now copies bin\\<arch>\\'s three
    programs and rustic-static.exe, this computer's guide and the
    metadata, and names each on screen.  ARCH is known before the
    relocation for that.  rustic-static.exe went only when a set on the
    META disc held its own data\\; since rc16 tier 2 may read a set from
    the pack cache or a data disc (#1231), which the META disc cannot
    know of, so it always goes, through :copy_spare: a copy of it that
    fails is deleted and the run still relocates.  Functional proof:
    test_restore_bat_tools_folder_wine.py."""
    content = RESTORE_BAT.read_text()
    block = _relocation_block(content)
    code = _code_lines(block)
    assert content.index('set "ARCH=x86_64-pc-windows-gnu"') < content.index(
        "if defined LCSAS_RELOCATED goto :after_relocate")
    assert not any(ln.startswith("robocopy") or "where robocopy" in ln for ln in code)
    for ln in code:
        if ln.startswith(("xcopy", "copy")):
            assert "\\bin" not in ln, f"copies a whole bin folder: {ln}"
    assert 'call :copy_one "docs\\RESTORE_WINDOWS.txt"' in code
    # rustic-static.exe always (#1231), but best-effort: a copy of it
    # that fails is deleted and never marks the whole copy bad.
    assert 'call :copy_spare "bin\\%ARCH%\\rustic-static.exe"' in code, code
    assert not [ln for ln in code if "T2_EXE" in ln]
    spare = _label_body(content, ":copy_spare")
    # Copied under a .part name, which takes the program's name only
    # when the copy is whole: a copy cut short never counts as it.
    assert 'copy /Y "%SRC_ROOT%\\%~1" "%CS_DEST%.part" >nul 2>nul' in spare, spare
    ren_at = spare.index('ren "%CS_DEST%.part" "%~nx1" >nul 2>nul')
    assert spare[ren_at - 1] == "if defined CS_BAD goto :copy_spare_bad", spare
    assert spare[ren_at + 1] == "if not errorlevel 1 goto :eof", spare
    assert 'del /f /q "%CS_DEST%.part" >nul 2>nul' in spare, spare
    assert not [ln for ln in spare if "COPY_BAD" in ln], spare
    # The progress lines name what is copied.
    sub = _label_body(content, ":copy_one")
    assert "echo                   recovery\\%~1" in sub, sub
    assert "echo                   metadata\\%%T" in code
    # restore.bat is copied last: a copy cut short is never reused.
    last_copy = max(i for i, ln in enumerate(code)
                    if ln.startswith(("copy ", "xcopy ", "call :copy_one"))
                    or " call :copy_one " in ln)
    assert code[last_copy] == 'copy /Y "%~f0" "%TOOLS%\\recovery\\scripts\\restore.bat" >nul 2>nul'


def test_restore_bat_reuses_or_replaces_the_tools_folder():
    """#609 (C6): a tools folder with a byte-identical restore.bat is used
    as it is (`fc /b`), with its metadata, catalog copy and pack cache;
    otherwise what it holds is removed BY NAME (LCSAS_TOOLS_DIR may name a
    folder with other files) and copied afresh, keeping pack-cache\\ only
    when the tier-1 program is byte-identical.  wine's fc is a stub that
    answers "same" for any two files, so the replace branch is proved only
    on windows-e2e (Invoke-RelocationLeg -SeedStale)."""
    block = _relocation_block(RESTORE_BAT.read_text())
    code = _code_lines(block)
    reuse = code.index('fc /b "%~f0" "%TOOLS%\\recovery\\scripts\\restore.bat" >nul 2>nul <nul')
    assert code[reuse + 1] == "if errorlevel 1 goto :tools_fresh"
    # Updated (B2 review): and only a folder copied from this very META
    # disc -- its volume_info.json "created_at", kept in archive.txt.
    # Functional proof (wine, whose fc says "same" for any two files):
    # test_restore_bat_journey_wine.py::
    # test_tools_folder_from_another_meta_disc_is_replaced.
    assert code[reuse + 2:reuse + 6] == [
        "call :archive_id",
        'set "OLD_ARCHIVE="',
        'if exist "%TOOLS%\\archive.txt" for /f "usebackq delims=" %%A in '
        '("%TOOLS%\\archive.txt") do if not defined OLD_ARCHIVE '
        'set "OLD_ARCHIVE=%%A"',
        'if not "!OLD_ARCHIVE!"=="!ARCHIVE_ID!" goto :tools_fresh',
    ], code[reuse + 2:reuse + 6]
    # Reused: a set on this META disc that the copy lacks goes in (#605),
    # then the relaunch.  Nothing else.
    relaunch = code.index("goto :relaunch", reuse)
    assert code[reuse + 6].startswith(
        "echo [lcsas-restore] using the recovery files already copied")
    added = code[reuse + 7:relaunch]
    assert added[0].startswith("if defined META_SRC for /f ") and added[0].endswith(
        " do ("), added
    assert [ln for ln in added if "xcopy" in ln] == [
        'if not exist "!TOOLS!\\metadata\\%%T\\" xcopy /e /i /q /y "%META_SRC%\\%%T" '
        '"!TOOLS!\\metadata\\%%T" >nul 2>nul <nul'], added
    fresh = code.index(":tools_fresh")
    assert fresh > reuse
    same_exe = 'fc /b "!SRC_ROOT!\\bin\\%ARCH%\\lcsas-restore.exe"'
    keep = [ln for ln in code[fresh:] if ln.startswith(same_exe)]
    assert len(keep) == 1, code[fresh:]
    # Never a recursive delete of the folder itself before the restore.
    # Updated (B2 review): in the whole script, the only recursive deletes
    # of a tools folder are the relaunch line's (after .done, and only of
    # a folder with .lcsas-tools in it) and TOOLS\\in-place's at the end
    # of a run that did not relocate.
    whole = _code(RESTORE_BAT.read_text())
    for ln in whole:
        for name in ('"%TOOLS%"', '"!TOOLS!"', '"%TOOLS_TOP%"', '"!TOOLS_TOP!"'):
            if f"rmdir /s /q {name}" in ln:
                # Since rc16 (#1231) only while no tier-2 junction is
                # left in it (T2_LEFT).
                assert ln.startswith("(goto) 2>nul") or ln == (
                    'if not defined T2_LEFT if /i "!TOOLS!"=="!TOOLS_TOP!\\in-place" '
                    'rmdir /s /q "!TOOLS!" 2>nul'), ln
    # A folder that is not the restore's own is refused (see
    # test_restore_bat_tools_folder_must_be_its_own).
    assert any("goto :tools_taken" in ln for ln in whole)


def test_restore_bat_tools_folder_default_and_override():
    """C4/C6: the tools folder is %LOCALAPPDATA%\\lcsas-tools unless
    LCSAS_TOOLS_DIR names another; the copy in it finds it two folders up
    from itself.  Not %TEMP%: Disk Cleanup and Storage Sense empty it."""
    code = _code(RESTORE_BAT.read_text())
    assert 'if defined LOCALAPPDATA set "TOOLS=%LOCALAPPDATA%\\lcsas-tools"' in code
    assert 'if defined LCSAS_TOOLS_DIR set "TOOLS=%LCSAS_TOOLS_DIR%"' in code
    assert 'set "TOOLS=%~dp0..\\.."' in code
    assert not any("%TEMP%\\lcsas-restore" in ln for ln in code)
    # The cache and the catalog copy are in it (#610).
    assert 'set "LCSAS_PACK_CACHE_DIR=%TOOLS%\\pack-cache"' in code


def test_restore_bat_tools_folder_goes_only_after_a_finished_restore():
    """#609 (C6): the tools folder is deleted only after rc 0, through
    TOOLS\\.done and the (goto) relaunch line: the copy runs from that
    folder and cannot delete it itself (cmd reads a running batch file
    again after a `call` returns).  A stale .done is removed first, so it
    cannot delete the folder after a stop."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    writes = [ln for ln in code if '"%TOOLS%\\.done" echo.' in ln]
    assert writes == ['(2>nul > "%TOOLS%\\.done" echo.) 2>nul'], writes
    done = _label_body(content, ":restore_done")
    assert writes[0] in done, done
    assert code.index('del /f /q "%TOOLS%\\.done" >nul 2>nul') < code.index(
        "if defined LCSAS_RELOCATED goto :after_relocate")
    # The Desktop launcher goes at the same point.
    assert 'if defined DESK_LAUNCHER del /f /q "!DESK_LAUNCHER!" >nul 2>nul' in done


def test_restore_bat_q_at_the_disc_prompt_is_terminal():
    """C5 / #615: tier 1 exits 75 when the reader types q at the disc
    prompt ("paused by the reader").  That ends the run whatever the set's
    layout: keep the tools folder, print how to carry on, exit 75.  Tier 2
    must not run.  That is run in tests/contract/script_contract.py
    ("tier 1 q at the disc prompt", with a set that has data\\ and a
    tier 2 that says when it runs).  Static: the "Resume LCSAS
    restore.bat" command, written only by a relocated run, which wine
    cannot make (it does not end a batch at (goto))."""
    content = RESTORE_BAT.read_text()
    body = _label_body(content, ":tier1_stopped")
    assert 'echo    "!RESUME_CMD!"' in body, body


def test_restore_bat_snapshot_flag_reaches_both_tiers_and_the_resume():
    """#807: restore.bat --snapshot ID restores that snapshot.  The ID is
    checked (0-9, a-f, or latest) before it goes on a command line; tier 1
    and tier 2 get it; a stopped restore carries on with it (resume.cfg);
    the next backup set goes back to latest.  Functional proof:
    test_restore_bat_snapshot_wine.py."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    assert 'set "SNAP=latest"' in code
    assert "call :parse_args %*" in code
    assert code.index("call :parse_args %*") < code.index(":resume_loaded")
    start = code.index(":parse_args")
    parse = code[start:code.index(":arg_usage", start)]
    assert ("for %%H in (0 1 2 3 4 5 6 7 8 9 a b c d e f) "
            "do call :strip_hex %%H") in parse, parse
    assert 'if defined SNAP_LEFT set "SNAP_BAD=1"' in parse, parse
    assert 'if defined SNAP_LEFT set "SNAP_LEFT=!SNAP_LEFT:%~1=!"' in code
    assert [ln for ln in code if "--snapshot %SNAP% " in ln], "tier 1 must get SNAP"
    assert [ln for ln in code if ' restore %SNAP% "%TARGET%"' in ln], "tier 2 must get SNAP"
    assert not [ln for ln in code if ln.startswith('"%BIN%"')
                and ("--snapshot latest" in ln or " restore latest " in ln)]
    assert 'if defined RS_snapshot set "SNAP=!RS_snapshot!"' in code
    assert 'if not "!RS_snapshot!"=="!SNAP!" goto :resume_unsaved' in code
    start = code.index(":another_set")
    another = code[start:code.index("goto :choose_set", start)]
    assert 'set "SNAP=latest"' in another, another


def test_restore_bat_resume_cfg_never_holds_the_password():
    """#609 (C6): resume.cfg keeps the set, the folder, the META disc's
    letter, the letters searched and the snapshot (#807) -- NEVER the
    password.  It is written
    before the password prompt, so every stop after it can be carried on.
    Functional proof: test_restore_bat_tools_folder_wine.py reads the file
    for the password."""
    content = RESTORE_BAT.read_text()
    body = _label_body(content, ":save_resume")
    for ln in body:
        for word in ("PW_TYPED", "PWFILE", "LCSAS_PASSWORD"):
            assert word not in ln, f"resume.cfg/launcher writer touches {word}: {ln}"
    cfg = [ln[ln.index("echo ") + 5:] for ln in body if '"%CFG%" echo ' in ln]
    keys = [c.split("=", 1)[0] for c in cfg if not c.startswith("#")]
    # older (#1002): the label of the older disc chosen with O, or nothing.
    # tools (#1062): only for a tools folder that is not the usual one.
    assert keys == ["backup_set", "restore_folder", "meta", "letters", "snapshot",
                    "older", "tools"], cfg
    code = _code(content)
    asks = [i for i, ln in enumerate(code) if 'set /p "PW_TYPED=Password: "' in ln]
    assert len(asks) == 1, asks
    assert code.index("if defined LCSAS_RELOCATED call :save_resume") < min(asks)


def _launcher_lines(content: str) -> list[str]:
    """The lines restore.bat writes into "Resume LCSAS restore.bat", as
    the file will hold them (carets and doubled percents undone)."""
    out = []
    for ln in _code(content):
        if not ln.startswith(('> "%LAUNCHER%" echo ', '>>"%LAUNCHER%" echo ')):
            continue
        text = ln.split(" echo ", 1)[1]
        if "!" not in text:
            text = text.replace("^&", "&").replace("^>", ">")
        # A batch line's %% is one % in the file it writes.
        out.append(text.replace("%%", "%"))
    return out


def test_restore_bat_resume_launcher_ends_itself_before_the_restore():
    """#609 (C6): "Resume LCSAS restore.bat" runs the tools copy with
    --resume.  Like the relaunch line on the disc, it ends its own batch
    with (goto) first, so the copy can delete the Desktop launcher, and it
    removes the tools folder (and itself) only once the copy has left
    .done there.  wine cannot run the (goto); the wine test runs the rest
    of this line as it stands."""
    lines = _launcher_lines(RESTORE_BAT.read_text())
    assert lines[0] == "@echo off"
    # The code page the file is written in comes first, on its own line,
    # before any line that can hold a letter outside A-Z (#1062, #1226).
    # The shape only: windows-e2e's stop-and-resume leg runs it.
    assert lines[1] == (
        "%SystemRoot%\\System32\\chcp.com !CP_NOW! ^>nul 2^>nul"), lines
    assert 'set "TOOLS=!LN_TOOLS!"' in lines
    goto = [ln for ln in lines if ln.startswith("(goto) 2>nul & ")]
    assert len(goto) == 1, lines
    # Last: nothing after it is ever read (and wine, which runs on past a
    # (goto), then ends there too).
    assert lines[-1] == goto[0], lines
    cmds = [c.strip() for c in goto[0].split(" & ")]
    assert cmds == [
        "(goto) 2>nul",
        "cd /d %SystemDrive%\\",
        'call "%TOOLS%\\recovery\\scripts\\restore.bat" --resume',
        'call set "LCSAS_RC=%%ERRORLEVEL%%"',
        '(if exist "%TOOLS%\\.done" del /f /q "%~f0") 2>nul',
        # Updated (B2 review): only a folder with .lcsas-tools in it.
        '(if exist "%TOOLS%\\.done" if exist "%TOOLS%\\.lcsas-tools" '
        '(rmdir /s /q "%TOOLS%"&if exist "%TOOLS%\\" '
        '(ping -n 3 127.0.0.1 >nul&rmdir /s /q "%TOOLS%"))) 2>nul',
        "cmd /c exit %%LCSAS_RC%%",
    ], cmds
    # The script deletes the Desktop copy itself on rc 0 (it may be the
    # one that ran), so the order above is safe from either copy.


def test_restore_bat_resume_launcher_reads_what_was_written():
    """#1062 (resume-launcher-page), #1226 (restore-bat-8): cmd writes and
    reads the launcher and resume.cfg in the active code page.  A
    restore stopped in a window with page 850 and carried on in one with
    437 or 1252 looked for its tools folder, or restored into a folder,
    under another name.  Now: the page goes into the launcher, the usual
    tools folder is named by %LOCALAPPDATA%, another one is read back
    before the launcher is offered, and a Desktop that is not where
    Explorer says falls back to the profile's."""
    body = _label_body(RESTORE_BAT.read_text(), ":save_resume")
    at = body.index('set "LN_TOOLS=%%LOCALAPPDATA%%\\lcsas-tools"')
    assert body[at + 1:at + 4] == [
        'if /i "!TOOLS!"=="!LOCALAPPDATA!\\lcsas-tools" goto :ln_tools_known',
        'set "LN_TOOLS=!TOOLS!"',
        '>>"%CFG%" echo tools=!TOOLS!'], body[at:at + 4]
    back = body.index("call :read_resume")
    first = body.index('> "%LAUNCHER%" echo @echo off')
    assert at < back < first
    assert ('if defined RS_tools if not "!RS_tools!"=="!TOOLS!" goto :resume_unsaved'
            in body[back:first])
    assert "call :cp_save" in body[back:first]
    assert body[first + 1] == "if not defined CP_NOW goto :ln_page_done"
    gone = body.index('if defined DESKTOP if not exist "!DESKTOP!\\" set "DESKTOP="')
    assert body[gone + 1] == 'if not defined DESKTOP set "DESKTOP=%USERPROFILE%\\Desktop"'


def test_restore_bat_newest_disc_step_comes_before_the_menu():
    """#605 (C2, C7): before the set menu, a run from a META disc with no
    data disc in asks for the NEWEST data disc, in C7's words; Q quits
    with 65, S and LCSAS_NEWEST_DISC_PROMPT=0 skip it.  The label comes
    from VOLUME_INFO.txt's "  Label:" line (first one only), never from
    the drive.  Functional proof: test_restore_bat_journey_wine.py."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    step = code.index(":meta_known")
    ask = code.index('set /p "TARGET=Restore to which folder? [%DEFAULT_TARGET%]: "')
    assert step < code.index(":choose_set") < ask
    assert code.index(_CHECK_DISC) < step
    for line in (
        # rc14 Q7a: the same words as the question with a data disc in.
        "echo  Take the META disc out and put in your NEWEST data disc: the",
        "echo  highest-numbered one you have.  It knows every backup set.  File",
        "echo  Explorer shows only the first 16 characters of the label; the full",
        "echo  label is printed on the disc.",
        # #1227: run from a copy, no META disc is to come out.
        "echo  Put your NEWEST data disc in the drive: the highest-numbered one",
        "echo  Press ENTER when it is in; S then ENTER to skip ^(use the copies",
        "echo  on the META disc^); Q then ENTER to quit.",
    ):
        assert line in code, line
    assert 'if "%LCSAS_NEWEST_DISC_PROMPT%"=="0" goto :newest_done' in code
    assert "if defined RESUME goto :newest_done" in code
    quit_body = _label_body(content, ":newest_quit")
    assert quit_body[-1] == "exit /b 65", quit_body
    read = _label_body(content, ":read_label")
    assert any('"%%A"=="Label:"' in ln and "if not defined RL_LABEL" in ln
               for ln in read), read


def test_restore_bat_says_what_happens_1227():
    """#1227 (restore-bat-15).  Run from a writable copy of the META disc,
    the newest-disc box told the reader to take a META disc out.  The
    line after the copy said to wait with the eject until "the binary
    prompts", though the box right after it asks for it.  The banner
    showed three lines of paths and a target triple.  The warning about a
    folder an unknown set was restored into began a sentence at "of"."""
    code = _code(RESTORE_BAT.read_text())
    text = "\n".join(code)
    box = code.index("if not defined LCSAS_RELOCATED goto :newest_box_copy")
    first = code.index("echo  Take the META disc out and put in your NEWEST data disc: the")
    second = code.index("echo  Put your NEWEST data disc in the drive: the highest-numbered one")
    assert box < first < code.index(":newest_box_copy") < second
    assert "goto :newest_box_said" in code[first:second]
    assert "echo [lcsas-restore] The META disc can come out of the drive now." in code
    assert "when the binary" not in text
    title = code.index("echo                 LCSAS Restore (Windows)")
    assert code[title:title + 5] == [
        code[title], "echo ============================================================",
        "echo.", "echo Backup set:    !SET_NAME!", "echo."], code[title:title + 8]
    warn = code.index(":target_warn_unknown")
    assert code[warn + 2].endswith("it may be ANOTHER backup set.  Files")
    assert code[warn + 5] == "echo   of !SET_NAME! with the same names as that set's"


def test_restore_bat_merges_only_index_and_snapshots_from_the_newest_disc():
    """#605 (C2): no robocopy union of index\\ or snapshots\\.  Each set on
    the newest disc is copied whole into metadata-new\\ (outside
    metadata\\), keys\\ of the copy it replaces are added, and only then
    is it moved into place."""
    content = RESTORE_BAT.read_text()
    assert "robocopy" not in "\n".join(_code(content)).lower()
    body = _label_body(content, ":merge_set")
    joined = "\n".join(body)
    assert 'xcopy /e /i /q /y "!MS_SRC!" "!MS_NEW!"' in joined
    assert 'xcopy /e /i /q /y "!MS_DST!\\keys" "!MS_NEW!\\keys"' in joined
    assert joined.index('"!MS_NEW!"') < joined.index('move "!MS_NEW!" "!MS_DST!"')
    assert 'set "MS_NEW=!TOOLS!\\metadata-new\\%~1"' in body


def test_restore_bat_menu_shows_name_cmd_and_never_reparses_it():
    """#606 (C1): the menu shows the marker's name_cmd and split, printed
    with delayed expansion (`call echo` would re-parse a name), and the
    marker's name= line is never put in a variable."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    assert not [ln for ln in code if ln.startswith("call echo") or " call echo " in ln]
    # #1008: a set restored in this run is marked after its label.
    assert "echo    [%~1] !CAND_LABEL_%~1!!ML_MARK!" in code
    assert ('if defined MK_K set "_LB=!_LB! (password split: any !MK_K! '
            'of !MK_N! share cards)"') in code
    marker = "\n".join(_label_body(content, ":read_marker"))
    for key in ("id", "name_cmd", "split", "split_id"):
        assert f'if "%%A"=="{key}" set ' in marker, key
    assert 'if "%%A"=="name" set' not in marker


def test_restore_bat_tries_the_password_before_tier1():
    """#608 (C7): the password is tried with --list-snapshots (exit 77 on
    a wrong one) before tier 1 runs, and a wrong one asks again; an empty
    answer asks again, Q quits with 77."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    # (--list-snapshots also lists them for the reader, and checks a
    # --snapshot ID, #966: the check is the one whose output goes nowhere.)
    check = [ln for ln in code if "--list-snapshots >nul" in ln]
    head = '"%BIN%" --repo "%REPO%" --password-file "%PWFILE%" '
    assert check == [head + "--list-snapshots >nul 2>nul <nul"], check
    tier1 = [i for i, ln in enumerate(code)
             if ln.startswith(head + '--restore-folder "%TARGET%" --snapshot %SNAP% ')]
    assert len(tier1) == 1, tier1
    assert code.index(check[0]) < tier1[0]
    asks = [i for i, ln in enumerate(code) if 'set /p "PW_TYPED=Password: "' in ln]
    assert len(asks) == 1 and code.index('set "PW_TYPED="') < min(asks), asks
    assert 'if /i "!PW_TYPED!"=="q" goto :pw_gave_up' in code
    start = code.index(":pw_gave_up")
    gave_up = code[start:code.index("goto :wrong_password", start) + 1]
    assert "pause" in gave_up, gave_up
    assert not [ln for ln in gave_up if ln.startswith("goto :pw")], gave_up


def test_restore_bat_share_cards_live_in_temp_never_in_the_tools_folder():
    """#607 (C7): each typed card is a file of its own in a new folder
    under %TEMP%, checked alone with lcsas-shares, then all K are
    combined into PWFILE; P lets the reader type the password."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    new_dir = _label_body(content, ":new_shares_dir")
    assert 'set "SH_DIR=%TEMP%\\lcsas-shares-%RANDOM%%RANDOM%"' in new_dir
    assert not [ln for ln in code if "SH_DIR=" in ln and "TOOLS" in ln]
    # Checked as "the card you just typed" (pre-tag review D1-1), kept as
    # card<SI>.txt for the combiner.
    assert '"%KS_EXE%" "the card you just typed" >nul 2> "keyshare.txt" <nul' in code
    assert '"%KS_EXE%" %SH_ARGS% > "%PWFILE%" 2> "keyshare.txt" <nul' in code
    assert 'if "%KRC%"=="3" goto :share_bad' in code
    assert 'if /i "!SHARE!"=="p" goto :shares_own' in code


def test_restore_bat_asks_for_another_set_before_cleaning_up():
    """After a good restore, "Restore another backup set from these
    discs?" comes before the pack cache goes and before .done is
    written (C6): yes goes back to the menu, keeping both."""
    content = RESTORE_BAT.read_text()
    done = _label_body(content, ":restore_done")
    ask = [i for i, ln in enumerate(done)
           if "Restore another backup set from these discs? [y/N]: " in ln]
    assert len(ask) == 1, done
    rm_cache = 'if defined CACHE_SET_HERE rmdir /s /q "!LCSAS_PACK_CACHE_DIR!" 2>nul'
    assert ask[0] < done.index(rm_cache)
    assert ask[0] < done.index('(2>nul > "%TOOLS%\\.done" echo.) 2>nul')
    assert 'if /i "!ANOTHER_ANS!"=="y" goto :another_set' in done
    assert 'if "%LCSAS_ANOTHER_SET%"=="0" goto :all_done' in done
    # #966: an empty answer asks again (three at most), only n ends, and
    # with every set restored it is not asked.
    assert 'if /i "!ANOTHER_ANS!"=="n" goto :all_done' in done
    assert "goto :another_ask" in done
    assert "if %RESTORED_N% geq %NCAND% goto :all_done" in done


def test_restore_bat_c4_variables_are_documented():
    """C4: every variable restore.bat honours has a row in ENV_VARS.txt."""
    env_doc = (RESTORE_BAT.parents[1] / "docs" / "ENV_VARS.txt").read_text()
    content = RESTORE_BAT.read_text()
    for var in ("LCSAS_BACKUP_SET", "LCSAS_PLATFORM", "LCSAS_PASSWORD", "LCSAS_PASSWORD_FILE",
                "LCSAS_SHARES_DIR", "LCSAS_NEWEST_DISC_PROMPT",
                "LCSAS_TOOLS_DIR", "LCSAS_PACK_CACHE_DIR", "LCSAS_INTERACTIVE",
                "LCSAS_ANOTHER_SET"):
        assert var in content, var
        assert f"\n{var}\n" in env_doc, f"{var} has no entry in ENV_VARS.txt"


def test_restore_bat_tools_folder_must_be_its_own():
    """C4/C6 (B2 review): the tools folder is deleted once a restore has
    finished, so restore.bat refuses, before anything in it changes, a
    whole drive and any folder that holds files but no .lcsas-tools --
    for runs that relocate AND runs that do not.  The check used to run
    only for LCSAS_TOOLS_DIR, only on the relocation path, and only when
    the folder held no recovery\\ or pack-cache\\.  Functional proof:
    test_restore_bat_journey_wine.py::test_tools_folder_must_be_the_restores_own."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    start = code.index("if defined LCSAS_RELOCATED goto :tools_owned")
    assert code[start:start + 9] == [
        "if defined LCSAS_RELOCATED goto :tools_owned",
        "if defined RESUME goto :tools_owned",
        'if /i "%~1"=="--check-disc" goto :tools_owned',
        'if "%TOOLS:~-1%"==":" goto :tools_taken',
        'if not exist "%TOOLS%\\" goto :tools_owned',
        'if exist "%TOOLS%\\.lcsas-tools" goto :tools_owned',
        'dir /b /a "%TOOLS%" 2>nul | findstr "." >nul',
        "if not errorlevel 1 goto :tools_taken",
        ":tools_owned",
    ], code[start:start + 9]
    # Before anything is deleted in TOOLS, and before the relocation.
    assert start > code.index(':tools_known')
    assert start < code.index('del /f /q "%TOOLS%\\.done" >nul 2>nul')
    assert start < code.index("if defined LCSAS_RELOCATED goto :after_relocate")
    assert not any("LCSAS_TOOLS_DIR" in ln and "tools_taken" in ln for ln in code)
    # The copy marks the folder as the restore's own before it fills it.
    fresh = code.index(":tools_cleared")
    claim = code.index('call :claim_tools "%TOOLS%"', fresh)
    assert claim < code.index('mkdir "%TOOLS%\\recovery\\scripts" 2>nul', fresh)
    sub = _label_body(content, ":claim_tools")
    assert any(ln.startswith('(2>nul > "%~1\\.lcsas-tools" echo ') for ln in sub), sub
    taken = _label_body(content, ":tools_taken")
    assert any("already holds other files, or a whole drive" in ln for ln in taken)
    assert taken[-1] == "exit /b 1"


def test_restore_bat_runs_that_do_not_relocate_use_in_place():
    """#609 (B2 review): a run that does not relocate (a META copy that
    can be written to, LCSAS_NO_RELOCATE=1) keeps its pack cache, catalog
    copy and merged metadata in TOOLS\\in-place.  In TOOLS itself it
    deleted a stopped restore's metadata\\, pack cache and catalog copy,
    so "Resume LCSAS restore.bat" then found no backup set."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    top = code.index('set "TOOLS_TOP=%TOOLS%"')
    assert code[top + 1] == 'if not defined LCSAS_RELOCATED set "TOOLS=%TOOLS%\\in-place"'
    assert code.index(_CHECK_DISC) < top < code.index(":meta_known")
    # Made before the first file goes in.
    assert code.index("call :use_tools") < code.index('set "CACHE_OK="')
    merge = _label_body(content, ":merge_fresh")
    assert merge.index("call :use_tools") < merge.index(
        'if exist "%TOOLS%\\metadata\\" rmdir /s /q "%TOOLS%\\metadata" 2>nul')
    assert not any('"%DISC_ROOT_S%"=="%TOOLS%\\"' in ln for ln in merge)
    done = _label_body(content, ":restore_done")
    i = done.index(":all_done_in_place")
    # Pre-tag review D2-7: whether the folder was there is noted first;
    # it is claimed again only when it holds other files (D3-2).
    assert done[i + 3:i + 9] == [
        'if not defined T2_LEFT if /i "!TOOLS!"=="!TOOLS_TOP!\\in-place" '
        'rmdir /s /q "!TOOLS!" 2>nul',
        'del /f /q "!TOOLS_TOP!\\.lcsas-tools" >nul 2>nul',
        'rmdir "!TOOLS_TOP!" >nul 2>nul',
        'set "TT_FULL="',
        'if exist "!TOOLS_TOP!\\" for /f "delims=" %%F in (\'dir /b /a "!TOOLS_TOP!" '
        '2^>nul ^<nul\') do set "TT_FULL=1"',
        'if defined TT_FULL call :claim_tools "%TOOLS_TOP%"',
    ], done[i:]


def test_restore_bat_carrying_on_keeps_the_newest_catalog_copy():
    """#609/#605 (B2 review): a restore that carries on (or a tools folder
    that read the newest data disc before, merged-from.txt) keeps the
    catalog copy in TOOLS -- the newest data disc's -- instead of copying
    whatever disc is in a drive over it: an older disc's catalog has no
    record of the packs burned after it.  The copy is deleted with /f: a
    copy from a disc is read-only.  Functional proof:
    test_restore_bat_journey_wine.py::
    test_three_discs_one_drive_carry_on_keeps_the_newest_catalog."""
    code = _code(RESTORE_BAT.read_text())
    newest = code.index('set "CATALOG_PICK=!NEWEST_ROOT!catalog.db"')
    keep = code.index(":catalog_not_newest")
    scan = code.index(":catalog_scan")
    assert newest < keep < scan < code.index(":catalog_picked")
    assert code[keep + 1:scan] == [
        'if not exist "%CATALOG_COPY%" goto :catalog_scan',
        'set "CATALOG_PICK=%CATALOG_COPY%"',
        "if defined RESUME goto :catalog_picked",
        'if exist "%TOOLS%\\merged-from.txt" goto :catalog_picked',
    ], code[keep:scan]
    assert 'del /f /q "%CATALOG_COPY%" >nul 2>nul' in code
    assert not [ln for ln in code if ln.startswith('del "%CATALOG_COPY%"')]
    copy = code.index('copy /Y "%CATALOG_PICK%" "%CATALOG_COPY%" >nul 2>nul')
    assert code[copy + 1] == 'attrib -r "%CATALOG_COPY%" >nul 2>nul <nul'


def test_restore_bat_password_file_goes_even_when_read_only():
    """#608 (B2 review): `copy` keeps a read-only mark, so a copy of a
    read-only LCSAS_PASSWORD_FILE could not be deleted by plain `del` nor
    replaced by `> "%PWFILE%" echo`: the wrong password was tried again
    and again, and a right one stayed in %TEMP%.  Every delete of the
    password file is /f, and the mark comes off the copy.  A window
    closed mid-restore left the file there for good: the first pass
    removes every lcsas-pw-*.txt and lcsas-shares-* in %TEMP%."""
    code = _code(RESTORE_BAT.read_text())
    assert not [ln for ln in code if 'del "%PWFILE%"' in ln]
    assert len([ln for ln in code if 'del /f /q "%PWFILE%" >nul 2>nul' in ln]) >= 10
    copy = code.index('copy /b /y "!LCSAS_PASSWORD_FILE!" "%PWFILE%" >nul 2>nul')
    assert code[copy + 1] == 'attrib -r "%PWFILE%" >nul 2>nul <nul'
    clean = code.index("if defined ANOTHER_PASS goto :temp_cleared")
    assert code[clean + 1:clean + 4] == [
        'del /f /q "%TEMP%\\lcsas-pw-*.txt" >nul 2>nul',
        "for /f \"delims=\" %%D in ('dir /ad /b \"%TEMP%\\lcsas-shares-*\" 2^>nul') "
        'do rmdir /s /q "%TEMP%\\%%D" 2>nul',
        ":temp_cleared",
    ]
    assert code[clean + 4].startswith('set "PWFILE=%TEMP%\\lcsas-pw-')


def test_restore_bat_disc_text_never_breaks_out_of_quotes():
    """#605/#606 (B2 review): a disc's label and a marker's name_cmd=,
    split= and split_id= are text from a disc, and were put in lines with
    %...% inside quotes: a '"' in them ended the quotes and the rest of
    the line ran.  Every such value has its quotes made "#" with delayed
    expansion (which never reads the text again) before any %...% use,
    and a label is kept only when it is [A-Za-z0-9_].  Functional proof:
    test_restore_bat_journey_wine.py::test_disc_text_with_a_quote_is_never_run."""
    content = RESTORE_BAT.read_text()
    read = _label_body(content, ":read_label")
    assert read[-2:] == ["call :label_ok", "goto :eof"], read
    ok = _label_body(content, ":label_ok")
    q = ok.index('set "_T=!RL_LABEL:"=#!"')
    check = [i for i, ln in enumerate(ok) if '%%x in ("x%_T%") do set "RL_LABEL="' in ln]
    assert check and check[0] == q + 1, ok
    assert "delims=ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_" in ok[q + 1]
    code = _code(content)
    assert 'set "PL_REST=!RL_LABEL!"' in code
    assert 'set "NEWEST_LABEL=!RL_LABEL!"' in code
    assert not [ln for ln in code if "%RL_LABEL%" in ln or "%MF_LABEL%" in ln]
    mf = code.index('set "RL_LABEL=!MF_LABEL!"')
    assert code[mf + 1:mf + 4] == ["call :label_ok", 'set "MF_LABEL=!RL_LABEL!"',
                                   "call :parse_label"]
    marker = code[code.index(":read_marker"):code.index(":marker_nosplit")]
    nc = marker.index('set "_T=!MK_NC: =!"')
    assert marker[nc + 1] == 'set "_T=!_T:"=#!"' and '("x%_T%")' in marker[nc + 2]
    sp = marker.index('set "_T=!MK_SPLIT:-of-= !"')
    assert marker[sp + 1] == 'set "_T=!_T:"=#!"' and '("%_T%")' in marker[sp + 2]
    sid = marker.index('if defined MK_SID set "MK_SID=!MK_SID:"=#!"')
    assert sid < marker.index('call :to_number "%MK_SID%" MK_SID_OK')
    # The set's folder (a name on a disc) is never printed with %...%.
    assert not [ln for ln in code if ln.startswith("echo") and "%REPO%" in ln]


def test_restore_bat_folder_question_takes_q_and_a_whole_path():
    """#615 (B2 review): Q at the folder question quits (65, or "no
    more" after a set was restored), as at every other question: "q" used
    to become the folder C:\\q.  A folder with no drive is asked again.
    Functional proof: test_restore_bat_journey_wine.py::
    test_folder_question_takes_q_and_wants_a_whole_path."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    ask = code.index('set /p "TARGET=Restore to which folder? [%DEFAULT_TARGET%]: "')
    # #1076: the "!" check comes first, before !TARGET! is used at all.
    assert code[ask + 1:ask + 4] == [
        "call :has_bang TARGET",
        "if defined HAS_BANG goto :target_bang",
        'if /i "!TARGET!"=="q" goto :target_quit']
    chosen = code.index(":target_chosen", ask)
    assert code[chosen - 7:chosen] == [
        'if "!TARGET:~1,1!"==":" goto :target_chosen',
        'if "!TARGET:~0,2!"=="\\\\" goto :target_chosen',
        "echo.",
        "echo  !TARGET! is not a whole path.  Type the folder with its drive,",
        "echo  for example C:\\restored",
        "echo.",
        "goto :ask_target",
    ], code[chosen - 7:chosen]
    body = _label_body(content, ":target_quit")
    assert body == [":target_quit", "if defined ANOTHER_PASS goto :all_done",
                    "echo Stopped; nothing was restored.", "pause", "exit /b 65"], body


def test_restore_bat_helpers_never_read_the_scripts_input():
    """Every program that needs no input reads <nul: xcopy, attrib, fc,
    reg, lcsas-shares and the --list-snapshots password check.

    On real Windows xcopy and attrib read the script's own standard
    input.  With the answers piped in (windows-e2e), the catalog copy's
    `attrib -r` swallowed every answer after the folder question, and
    the run ended "No password was given" (77); a probe run on CI
    showed it.  Wine's xcopy and attrib leave stdin alone, so the wine
    tests passed; only a static pin can hold this here.
    """
    import re

    calls = re.compile(
        r'(?i)(?:^|[\s(&\'])(?:xcopy|attrib|fc|reg)\s|^"%KS_EXE%"\s|--list-snapshots\b')
    lines = [
        ln.strip() for ln in RESTORE_BAT.read_text().splitlines()
        if ln.strip() and not ln.strip().upper().startswith(("REM", "::"))
    ]
    hits = [ln for ln in lines if calls.search(ln) and not ln.startswith("echo")
            and not ln.startswith('if /i "%~1"==')]
    assert len(hits) >= 13, f"self-check: only {len(hits)} calls found:\n" + "\n".join(hits)
    missing = [ln for ln in hits
               if "<nul" not in ln.replace(" ", "") and "^<nul" not in ln]
    assert not missing, "these read the script's input:\n" + "\n".join(missing)


# ---------------------------------------------------------------------
# rc10: the two restore scripts aligned (#627, #631, #605, #608, #613)
# ---------------------------------------------------------------------


def test_restore_bat_password_retry_path_never_pauses():
    """#608: a wrong or empty password, or cards that do not fit, ask
    again.  A `pause` on that path would wait for a key with the answers
    piped in (windows-e2e) and eat the next answer.  The only pause
    between :pw_next and :pw_ok is the one under :pw_gave_up, the end of
    the run (77)."""
    code = _code(RESTORE_BAT.read_text())
    path = code[code.index(":pw_next"):code.index(":pw_ok")]
    gave_up = path.index(":pw_gave_up")
    gave_up_end = path.index("goto :wrong_password", gave_up)
    pauses = [i for i, ln in enumerate(path) if ln == "pause" or ln.startswith("pause ")]
    assert pauses, "self-check: :pw_gave_up has its pause"
    assert all(gave_up < i < gave_up_end for i in pauses), [path[i - 3:i + 1] for i in pauses]


def test_restore_bat_tier1_missing_stops_a_set_read_from_the_discs():
    """#631: the data\\ check sat inside the tier-1 block, so with
    lcsas-restore.exe missing (antivirus) a set read from the discs went
    to tier 2, which cannot ask for discs (C5).  The check is now at top
    level, before the folder and the password, and outside the tier-1
    block: missing program + no data\\ goes to :tier1_missing (64), which
    names the program, the antivirus and RESTORE_WINDOWS.txt."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    # Since rc16 (#1231) a set whose packs are all in one place goes on
    # to tier 2 too (:t2_place), after a line that says so; not for
    # --list-snapshots, which only lcsas-restore.exe can do (64 still).
    guard = [
        "if defined T1_HERE goto :tier1_present",
        'if exist "%REPO%\\data\\" goto :tier1_present',
        "if defined LIST_SNAPSHOTS goto :tier1_missing",
        "call :t2_place",
        "if not defined T2_PLACE goto :tier1_missing",
    ]
    at = code.index(guard[0])
    assert code[at:at + 5] == guard, code[at:at + 5]
    # #1219: nine, with the line for a program that does not start.
    assert code.index(":tier1_present") - at == 9, code[at:at + 10]
    # The tier-2 state starts empty for each set, and the program is
    # looked at again.
    assert code[at - 6:at] == ["call :t1_check",
                               'set "T2_PLACE="', 'set "T2_WHY="', 'set "T2_SPREAD="',
                               'set "T2_TRIED="', 'set "T2_RAN="'], code[at - 6:at]
    assert code.index(":repo_selected") < at < code.index(":ask_target")
    save = next(i for i, ln in enumerate(code) if ln.endswith("call :save_resume"))
    assert at < code.index(":pw_next") and at < save
    tier1 = content[content.index("----- Tier 1:"):content.index("----- Tier 2:")]
    assert ":tier1_missing" not in tier1 and ":tier1_present" not in tier1
    body = _label_body(content, ":tier1_missing")
    # Its exit code, 64, is run in tests/contract/script_contract.py
    # ("no program here can restore the set").
    text = "\n".join(body)
    for want in ("lcsas-restore.exe", "Antivirus", "RESTORE_WINDOWS.txt",
                 "run restore.bat again from the META disc"):
        assert want in text, want
    # Static: only real cmd.exe drops an exit code given inside a block.
    assert code.index(":tier1_missing") > code.index(":wrong_password"), "top level"


def test_restore_bat_checks_that_the_restore_program_starts():
    """#1219 (restore-bat-2): only the file's presence was looked at, so a
    lcsas-restore.exe that antivirus or Smart App Control blocks, or that
    this Windows cannot run, was found out after the folder and the
    password, in a stop that named no cause.  Now :t1_check starts it
    (--help) before the newest-disc question, at the banner, and once
    more after the password, and every later step goes by T1_HERE, never
    by the file alone.  Functional proof (wine, a stub):
    test_restore_bat_tier2_junction_wine.py."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    check = _label_body(content, ":t1_check")
    run = '"%T1_EXE%" --help >nul 2>nul <nul'
    first = check.index(run)
    # An exit code left from before never counts as the program's.
    assert check[first - 1] == "cmd /c exit 99 <nul", check
    assert check[first + 1] == 'if "%ERRORLEVEL%"=="0" goto :t1_starts', check
    calls = [i for i, ln in enumerate(code) if ln == "call :t1_check"]
    assert len(calls) == 3, calls
    assert calls[0] < code.index(":newest_ask")
    assert code.index(":repo_selected") < calls[1] < code.index(":ask_target")
    assert code[calls[2] - 1] == ":pw_ok"
    # After the first check nothing asks for the file itself.
    by_file = [ln for ln in code[calls[0]:]
               if re.search(r"if (not )?exist \"[^\"]*lcsas-restore\.exe\"", ln)]
    assert by_file == [], by_file
    assert "if defined T1_HERE (" in code
    # The stop says which of the two it is, and what else to use.
    body = "\n".join(_label_body(content, ":tier1_missing"))
    for want in ("does not start:", "SMART APP CONTROL", "ARM computer",
                 "another Windows computer", "MANUAL PYTHON RESTORE"):
        assert want in body, want


def test_restore_bat_says_why_it_stays_on_the_disc():
    """#1219: when the copy off the disc fails, a computer with one disc
    drive cannot go on: the data discs need the drive.  Both places say
    the likely causes and what to do, and so does :clear_typed (#1226),
    which clears the window they were said in."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    stays = [i for i, ln in enumerate(code) if ln.endswith("-- staying on disc.")]
    assert len(stays) == 3, stays
    for i in stays:
        assert code[i + 2] == "call :say_stay_why", code[i:i + 3]
    why = "\n".join(_label_body(content, ":say_stay_why"))
    for want in ("may be full", "antivirus", "another disc drive", "LCSAS_TOOLS_DIR"):
        assert want in why, want


def test_restore_bat_shares_dir_leaves_out_a_bad_card():
    """#627 item 3: a card file with a mistake (exit 3) is left out and
    the others are combined, as restore.sh does; each card is checked in
    a subroutine (no labels inside a block)."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    start = code.index(":pw_from_shares_dir")
    block = code[start:code.index(":shares_dir_bad", start)]
    assert 'if not "%KRC%"=="3" goto :shares_dir_failed' in block
    assert "for /l %%I in (1,1,%SH_N%) do call :shares_dir_one %%I" in block
    assert "if %SH_KEPT% geq %SH_N% goto :shares_dir_failed" in block
    one = _label_body(content, ":shares_dir_one")
    assert '"%KS_EXE%" "card%1.txt" >nul 2> "one.txt" <nul' in one
    assert "echo [lcsas-restore] leaving out !SH_NAME_%1!: it has a mistake:" in code


def test_restore_bat_shares_dir_names_a_file_it_cannot_read():
    """#1062: each copy is checked, and a card file that did not come
    over is named and not counted.  Functional proof (wine):
    test_restore_bat_journey_wine.py."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    at = code.index('if not exist "!SH_DIR!\\card!SH_N!.txt" call :shares_dir_unread')
    assert code[at - 1].startswith('copy /y "%LCSAS_SHARES_DIR%\\%%F" '), code[at - 1]
    body = _label_body(content, ":shares_dir_unread")
    assert any("!SH_NAME_%SH_N%!" in ln for ln in body), body
    assert body[-2] == "set /a SH_N-=1", body


def test_restore_bat_a_combiner_that_does_not_work_asks_for_the_password():
    """#627 item 8: a card checked alone that exits 2 (or any code but 0,
    1 and 3) is not the card's fault; restore.bat asked for that card
    again for ever.  Now it says the combiner does not work here and asks
    for the rebuilt password, as restore.sh does."""
    code = _code(RESTORE_BAT.read_text())
    assert 'if "%KRC%"=="2" goto :share_bad' not in code
    body = code[code.index(":keyshare_broken"):]
    body = body[:body.index("goto :pw_next") + 1]
    assert 'set "PW_OWN=1"' in body
    assert code.count("goto :keyshare_broken") == 3


def test_restore_bat_sends_a_rebuilt_password_in_as_a_file():
    """#1062: the guide's share steps write the password to a file and
    show nothing, but four messages told the reader to rebuild it and
    then type it at a "Password:" that was already waiting.  Each says to
    quit first and to start again with --password-file."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    assert "ype the rebuilt password" not in "\n".join(code)
    assert code.count("call :say_rebuild") == 3
    for said in ("lcsas-shares.exe is missing, so", "folder for the share cards in",
                 "lcsas-shares.exe does not work on this computer"):
        at = next(i for i, ln in enumerate(code) if said in ln)
        assert "call :say_rebuild" in code[at:at + 3], code[at:at + 3]
    ask = code[code.index(":pw_ask"):code.index(":pw_prompt")]
    for lines in (_label_body(content, ":say_rebuild"), ask):
        said = " ".join(" ".join(re.sub(r"^echo\b", "", ln) for ln in lines).split())
        at = [said.find(w) for w in ("Q then ENTER to quit", "into a file",
                                     "restore.bat --password-file")]
        assert -1 not in at and at == sorted(at), said


def test_restore_bat_lcsas_repo_refuses_a_name_two_sets_share():
    """#627 item 8: LCSAS_BACKUP_SET naming two sets by their name took the
    first; restore.sh refuses.  An id still picks at once; a name or
    name_cmd is counted (SEL_N) and two hits stop with exit 1."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    assert "if %SEL_N% gtr 1 goto :repo_ambiguous" in code
    assert code.index('set "SEL_N=0"') < code.index("if %SEL_N% gtr 1 goto :repo_ambiguous")
    match_set = _label_body(content, ":match_set")
    assert not [ln for ln in match_set if "CAND_NC_" in ln], match_set
    body = _label_body(content, ":repo_ambiguous")
    assert body[-2:] == ["pause", "exit /b 1"], body


def test_restore_bat_same_label_takes_the_newer_catalog():
    """#605: two discs with the same label (a disc and a copy of it): the
    one whose catalog.db is newer, as restore.sh ranks them.  cmd prints
    a file's date in the computer's language (#482), so xcopy /D /L
    compares the two and nothing parses a date."""
    content = RESTORE_BAT.read_text()
    consider = _label_body(content, ":consider_disc")
    assert 'call :file_newer "%1:\\catalog.db" "!NEWEST_ROOT!"' in content
    newer = _label_body(content, ":file_newer")
    xcopy = [ln for ln in newer if ln.startswith("xcopy")]
    assert xcopy == ['xcopy "%~1" "%~2." /D /L /Y 2>nul <nul '
                     '| findstr /i /l /c:"%~nx1" >nul 2>nul'], xcopy
    assert "%%~t" not in content and "~t" not in "".join(consider)


def test_restore_bat_a_bare_data_folder_is_not_a_data_disc():
    """#1175: a drive with a data\\ folder and nothing of LCSAS (a second
    partition, a USB disk or a share with a folder named Data) counted
    as a data disc with no label, so the newest data disc question was
    skipped, and the drive was searched for packs.  A data\\ folder
    counts only with a metadata\\ folder beside it, as restore.sh needs
    metadata/; a volume_info.json off a META disc still counts.  The
    journey "a drive with a plain data folder in reach" runs it."""
    content = RESTORE_BAT.read_text()
    consider = _label_body(content, ":consider_disc")
    assert ('if exist "%1:\\data\\" if exist "%1:\\metadata\\" '
            'set "CD_DATA=1"') in consider, consider
    assert ('if exist "%1:\\volume_info.json" if not exist '
            '"%1:\\recovery\\scripts\\restore.bat" set "CD_DATA=1"') in consider
    code = _code(content)
    assert ('if exist "%%L:\\data\\" if exist "%%L:\\metadata\\" '
            'set "ADD_L=1"') in code
    for line in code:
        assert not re.fullmatch(r'if exist "%(?:1|%L):\\data\\" set "\w+=1"',
                                line), line


def test_restore_bat_banner_repeats_the_quickedit_note():
    """#613: the relocated copy, which runs the rest of the restore, did
    not repeat the QuickEdit note; the banner of every run now says it
    in short."""
    content = RESTORE_BAT.read_text()
    banner = content[content.index("LCSAS Restore (Windows)"):content.index(":ask_target")]
    assert "a click pauses the restore" in banner
    assert '"Select"' in banner and "Esc" in banner


def test_restore_bat_check_disc_no_ecc_exits_from_top_level():
    """#887: "no ECC data" is the script's exit 5 (lcsas-ecc.exe's own 2
    is restore.bat's usage error).  That 5 is run under wine in
    tests/contract/script_contract.py.  Static, because only real
    cmd.exe drops an exit code given inside a ( ) block (#384): the exit
    sits at a label after :wrong_password, reached by goto."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    assert "if !VRC! equ 2 goto :check_disc_no_ecc" in code
    label = code.index(":check_disc_no_ecc")
    assert label > code.index(":wrong_password"), "top level"
    assert _label_body(content, ":check_disc_no_ecc")[-1] == "exit /b 5"


def test_restore_bat_check_disc_drive_and_part_repair_words():
    """#1190: a drive letter or a folder named for the image is refused
    as one (before lcsas-ecc.exe runs), not left to "could not read the
    image".  #1188: lcsas-ecc.exe fix's exit 1 now means it wrote every
    position it could repair and check into the image, perhaps none;
    the heir is told that, and to use another disc or restore from the
    image."""
    code = "\n".join(_code(RESTORE_BAT.read_text()))
    guard = code.index('if exist "!CHECK_IMG!\\*" goto :check_disc_folder')
    assert guard < code.index('"!ECC_BIN!" verify "!CHECK_IMG!"')
    folder = _label_body(RESTORE_BAT.read_text(), ":check_disc_folder")
    assert "is a drive or a folder, not an image file" in folder[1]
    assert folder[-1] == "exit /b 3"
    assert "if !FRC! equ 1 goto :check_disc_part_fixed" in code
    body = _label_body(RESTORE_BAT.read_text(), ":check_disc_part_fixed")
    assert body[-1] == "exit /b 1"
    part = "\n".join(body)
    for words in ("uncorrectable",
                  "lcsas-ecc repaired in !CHECK_IMG! what it could repair",
                  "another disc with the same label",
                  "RESTORE_FAILURES.txt"):
        assert words in part, words


def test_restore_bat_missing_disc_stop_exits_from_top_level():
    """#887: tier 1's exit 4 with a "pack not found" row keeps the tools
    folder and exits 4 from :restore_discs_missing (run under wine in
    tests/contract/script_contract.py, "tier 1 finished, a pack not
    found").  Static, because only real cmd.exe drops an exit code
    given inside a ( ) block (#384), and the "Resume LCSAS restore.bat"
    command is written only by a relocated run, which wine cannot make."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    assert "if !NR_M! gtr 0 goto :restore_discs_missing" in code
    assert code.index(":restore_discs_missing") > code.index(":wrong_password")
    body = _label_body(content, ":restore_discs_missing")
    assert body[-1] == "exit /b 4", body
    assert 'echo    "!RESUME_CMD!"' in body, body
    assert not any(":all_done" in ln or ".done" in ln for ln in body), body


def test_restore_bat_marker_names_the_set_and_guards_another_set():
    """#953: the marker in the restore folder was an empty file, so a
    second backup set typed into the first set's folder went in with no
    word.  It now lists the ids of the sets restored there, as
    restore.sh's does; a folder whose marker does not name this set (or
    names none: an older restore.bat) is warned about, not when carrying
    on.  Functional proof: the second-pass journeys of
    tests/contract/journeys.py (wine, and real cmd in windows-e2e)."""
    code = _code(RESTORE_BAT.read_text())
    assert 'set "SET_ID=!CAND_NAME_%SEL%!"' in code
    # Read with for /f, not findstr /x or /r (wine's findstr lacks them).
    check = "call :marker_read"
    assert code.count(check) == 2, "compared before the warning and before the write"
    i = code.index(check)
    assert code[i - 1] == "if defined RESUME goto :target_guarded"
    assert code[i + 2] == 'set "TG_OTHER=1"'
    assert 'if "%~1"=="%SET_ID%" set "MR_SAME=1"' in code
    assert "already holds the restore of ANOTHER backup set.  Files" in "\n".join(code)


def test_restore_bat_says_when_the_tools_folder_goes():
    """#1227 (restore-bat-14): the last lines said that the tools folder
    "is removed when this script ends", but the relaunch line removes it
    only after the pause under them: a window closed there leaves it.
    They now say what each does, only when the relaunch line is to delete
    it.  Static: wine runs no relaunch line, so it never gets there."""
    code = _code(RESTORE_BAT.read_text())
    assert "when this script ends" not in "\n".join(code)
    says = code.index('set "CLOSE_SAYS=is removed once you press a key here"')
    assert code[says + 1] == 'set "CLOSE_ELSE=1"'
    assert code.count('set "CLOSE_ELSE=1"') == 1
    # Relocated only, with .done written for the relaunch line.
    assert code.index('(2>nul > "%TOOLS%\\.done" echo.) 2>nul') < says
    assert (code.index('set "CLOSE_ELSE="')
            < code.index("if not defined LCSAS_RELOCATED goto :all_done_in_place") < says)
    line = code.index("if defined CLOSE_ELSE echo If you close the window "
                      "instead, you may delete that folder yourself.")
    assert code[line - 1].endswith("!CLOSE_SAYS!.")
    assert code[line + 1:line + 3] == [":all_done_said", "pause"]


def test_restore_bat_names_only_sections_its_guide_has():
    """#1219 (restore-bat-9): after a restore with items left out the
    script pointed to "ITEMS NOT RESTORED" in RESTORE.txt, a guide it
    never copies to the computer and that is written for restore.sh.
    Every section it names in quotes is one of RESTORE_WINDOWS.txt, and
    no message sends the reader to RESTORE.txt."""
    echoes = []
    for ln in _code(RESTORE_BAT.read_text()):
        m = re.search(r"\becho[ .(](.*)$", ln)
        if m:
            echoes.append(re.sub(r"\^([()&<>|])", r"\1", m.group(1)))
    said = " ".join(" ".join(echoes).split())
    guide = (RESTORE_BAT.parents[1] / "docs" / "RESTORE_WINDOWS.txt").read_text(
        encoding="utf-8")
    lines = guide.splitlines()
    names = set(re.findall(r'"([A-Z][A-Z0-9 .,?()/-]{5,})"', said))
    assert {"ITEMS NOT RESTORED", "SMARTSCREEN WARNING"} <= names, names
    for name in sorted(names):
        assert any(ln.startswith(name) for ln in lines), (
            f"RESTORE_WINDOWS.txt has no section {name!r}")
    assert not re.search(r"(?<![A-Z_])RESTORE\.txt", said)
    # Each message says where that guide is.
    code = _code(RESTORE_BAT.read_text())
    for label, where in ((":restore_partial", "recovery\\docs"),
                         (":restore_discs_missing", "!TM_DOCS!")):
        body = code[code.index(label):]
        at = next(i for i, ln in enumerate(body) if "ITEMS NOT RESTORED" in ln)
        assert any(where in ln for ln in body[at:at + 3]), label


def test_restore_bat_clears_what_was_typed_before_the_restore():
    """#1226 (restore-bat-11): a typed password or share card stayed on
    the screen, and in the window's list of typed lines, for the hours
    the restore runs.  Only a typed one: what a file, a variable or
    LCSAS_SHARES_DIR gave was never shown.  That real cmd clears both is
    not something a test here or windows-e2e (no console) can see."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    marked = [i for i, ln in enumerate(code) if ln == 'set "PW_ON_SCREEN=1"']
    assert [code[i - 1] for i in marked] == [
        "if not defined PW_TYPED goto :pw_empty",
        "if not defined SHARE goto :share_empty"]
    ok = code.index(":pw_ok")
    assert "if defined PW_ON_SCREEN call :clear_typed" in code[ok:ok + 3]
    body = _label_body(content, ":clear_typed")
    assert "cls" in body and "doskey /reinstall >nul 2>nul <nul" in body
    after = "\n".join(body[body.index("cls"):])
    assert "!SET_NAME!" in after and "!TARGET!" in after
    assert [ln for ln in code if ln == "cls"] == ["cls"]


def test_restore_bat_says_again_what_the_cleared_window_still_needed():
    """#1226 (restore-bat-11): the clear also wiped warnings printed just
    before it: do not eject the META disc, no pack cache folder, disc
    prompts without labels, and that lcsas-restore.exe crashed on the
    password (#1069).  Each comes after the clear.  Functional proof
    (wine): test_restore_bat_journey_wine.py (the disc and the cache),
    test_restore_bat_tier2_junction_wine.py (the crash)."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    body = _label_body(content, ":clear_typed")
    after = body[body.index("cls"):]
    at = after.index("if not defined STAYING_ON_DISC goto :ct_disc_said")
    said = after[at:after.index(":ct_disc_said")]
    assert any("Do not eject the META disc" in ln for ln in said), said
    assert "call :say_stay_why" in said
    assert any(ln.startswith("if not defined CACHE_OK echo ") for ln in after), after
    assert any(ln.startswith("if not defined CATALOG_ARG echo ") for ln in after), after
    # The crash: kept in PW_CRASH, said only after the clear.
    check = code[code.index(":pw_check"):code.index(":pw_ok")]
    assert check.index('set "PW_CRASH="') < check.index(
        "if not defined T1_HERE goto :pw_ok")
    assert 'if defined IS_CRASH set "PW_CRASH=%PW_RC%"' in check
    said_at = [i for i, ln in enumerate(code) if "could not check the password" in ln]
    assert len(said_at) == 1, said_at
    assert (code.index("if defined PW_ON_SCREEN call :clear_typed") < said_at[0]
            < code.index("if defined LIST_SNAPSHOTS goto :list_snapshots"))


def test_restore_bat_takes_password_file():
    """#953: restore.sh takes --password-file FILE; restore.bat refused
    it as an unknown argument.  It sets LCSAS_PASSWORD_FILE (a full
    path), and a file that is not there stops at once with exit 2, as in
    restore.sh.

    #1219 (restore-bat-5): the copy in the tools folder runs from C:\\,
    so it takes the full path the disc's copy made, which the relaunch
    line hands over in LCSAS_PASSWORD_FILE_ARG; an LCSAS_PASSWORD_FILE the
    reader had set never wins over the word on the command line.
    Functional proof: test_restore_bat_journey_wine.py (the copy's half)
    and windows-e2e's hand-over leg (the relaunch line too)."""
    code = _code(RESTORE_BAT.read_text())
    assert 'if /i "%~1"=="--password-file" goto :pa_password_file' in code
    at = code.index('set "LCSAS_PASSWORD_FILE=%~f2"')
    assert code[at + 1:at + 3] == [
        'if defined LCSAS_RELOCATED if defined LCSAS_PASSWORD_FILE_ARG '
        'set "LCSAS_PASSWORD_FILE=!LCSAS_PASSWORD_FILE_ARG!"',
        'set "PWFILE_ARG=!LCSAS_PASSWORD_FILE!"'], code[at:at + 3]
    assert ('if defined PWFILE_ARG if not exist "!LCSAS_PASSWORD_FILE!" '
            'goto :arg_pwfile_bad') in code


def test_restore_bat_refuses_a_disc_of_another_archive_and_asks_about_an_older_one():
    """#952: a data disc none of whose sets is this archive's was taken
    as one of its discs (its sets listed, its catalog used); an older
    data disc replaced the META disc's snapshot list without a word.
    Functional proof: the #952 rows of tests/contract/journeys.py (wine,
    and real cmd in windows-e2e)."""
    code = _code(RESTORE_BAT.read_text())
    text = "\n".join(code)
    # Left out of the newest-disc step, the set list and the catalog.
    assert text.count('call :disc_foreign "%1:\\"') == 3
    assert 'call :say_foreign "!FOREIGN_ROOT!"' in code
    assert "different LCSAS archive ^(it has none of this archive's backup" in text
    assert "echo  Or this META disc was made for another archive: use the META disc" in code
    # The older-disc question before the merge, and S keeps the copy.
    i = code.index(":merge_fresh")
    assert code[i + 1] == "call :older_check"
    # #1002: ENTER looks again, O uses the disc (and the restore says so),
    # S keeps the copy; the same words as restore.sh.
    assert 'set /p "OC_ANS=ENTER, O, S or Q: "' in code
    assert "echo  ENTER: I put in another disc: look again." in code
    assert ("echo  O then ENTER: I have neither: restore the OLDER backup "
            "on this one.") in code
    assert 'for %%T in (%OC_LIST%) do set "OLDER_%%T=!OC_LABEL!"' in code
    assert "ENTER: use this disc" not in text
    assert 'if "!KEPT_%~1!"=="1" goto :eof' in code
    assert "if defined OC_QUIT goto :newest_quit" in code


def test_restore_bat_heir_inputs_966():
    """#966: --list-snapshots lists the set's snapshots and restores
    nothing (no folder asked); a --snapshot ID that starts no snapshot is
    said before tier 1, with no way to carry on left behind; the end
    says how many files and where; the menu takes " 2 ", "2)" and "2.".
    Functional proof: the #966 rows of tests/contract/journeys.py (wine,
    and real cmd in windows-e2e)."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    assert 'if /i "%~1"=="--list-snapshots" goto :pa_list' in code
    assert code[code.index(":tier1_present") + 1] == "if defined LIST_SNAPSHOTS goto :pw_section"
    ok = code.index(":pw_ok")
    assert code[ok + 1:ok + 3] == [
        "call :t1_check", "if defined PW_ON_SCREEN call :clear_typed"]
    # Between them only the line about a crash (#1069).
    assert all(ln.startswith("if defined PW_CRASH echo ") for ln in
               code[ok + 3:code.index("if defined LIST_SNAPSHOTS goto :list_snapshots")])
    listing = _label_body(content, ":list_snapshots")
    assert '"%BIN%" --repo "%REPO%" --password-file "%PWFILE%" --list-snapshots <nul' in listing
    i = code.index(":pw_ok")
    snap = code[i:code.index(":snap_found")]
    assert 'del /f /q "%TOOLS%\\resume.cfg" >nul 2>nul' in snap
    assert "echo No snapshot of !SET_NAME! starts with !SNAP!.  List them with" in snap
    assert ("echo More than one snapshot of !SET_NAME! starts with !SNAP!.  List them with"
            in snap)
    assert "exit /b 1" in snap
    done = _label_body(content, ":restore_done")
    assert "echo  Restore complete.  !RC_N! !RC_F! restored to:" in done
    assert 'if defined REPO_PICK set "REPO_PICK=!REPO_PICK: =!"' in code


# ── rc13 pre-tag review (#1010): the share card lines and the older-disc
#    question.  Functional proof: the rows of tests/contract/journeys.py
#    named in each test (wine in CI, and real cmd in windows-e2e).


def test_restore_bat_share_card_lines_name_no_card_by_number():
    """D1-1/D2-5: "Share card 1 was not typed right", "Card 2 is not from
    the same split as card 1" and "Type card 2 again" numbered the cards
    by the order they were typed in, which the card's own heading
    ("Share : 3 of 3") contradicts.  The card is checked in a file named
    "the card you just typed", which is how lcsas-shares' line names it.
    Rows: "split password, the card headed 3 of 3 first, then a mistyped
    card"; "split password, a card of another split named, then R"."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    assert '> "%SH_DIR%\\the card you just typed" echo !SHARE!' in code
    assert ('move /y "%SH_DIR%\\the card you just typed" "%SH_DIR%\\card%SI%.txt" '
            '>nul 2>nul <nul') in code
    bad = _label_body(content, ":share_bad")
    assert "echo That share card was not typed right: !SB_WHERE!." in bad
    other = "\n".join(_label_body(content, ":share_other_split"))
    assert "This card is not from the same split as the first card you typed:" in other
    assert "The first card you typed begins '!SKW_FIRST!'; this card begins '!SKW!'." in other
    assert "Type another card of that split, or R then ENTER to start again" in other
    shown = [ln for ln in code if ln.startswith("echo") and re.search(
        r"\b[Cc]ard (?:%SI%|\d)", ln)]
    assert not shown, shown


def test_restore_bat_third_enter_at_the_older_disc_says_older():
    """D1-4/D2-1: the third ENTER with the older disc still in used it
    (and restored its older backup) without OLDER_<id>, so neither the
    line before the restore nor the closing frame said OLDER.  Row:
    "older disc at the question, ENTER three times with it still in"."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    i = code.index(":older_tired")
    assert code[i + 1:i + 4] == [
        "echo  No other disc after three tries, so the OLDER backup on this disc",
        "echo  ^(!OC_LABEL!^) is used.",
        ":older_use"], code[i:i + 5]


def test_restore_bat_keeps_the_older_choice_in_the_tools_folder():
    """D2-2: the O choice lived only in this process's OLDER_<id> (and
    resume.cfg for the set carried on), so a resumed run's next set, or a
    run again from the META disc, restored the older backup with no
    OLDER line.  As restore.sh's .from and .older-sets: <id>.from.txt
    names the disc each copy was read from, <id>.older.txt the disc
    chosen with O; OLDER while they agree.  D2-8: the question's lines
    name each set's own source.  Row: "older disc at the question, O,
    stopped, carried on, then the other set"."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    done = _label_body(content, ":merge_set_done")
    assert done == [
        ":merge_set_done",
        '(2>nul > "%TOOLS%\\metadata\\%~1.from.txt" echo !NEWEST_LABEL!) 2>nul',
        "if not defined OLDER_%~1 goto :eof",
        '(2>nul > "%TOOLS%\\metadata\\%~1.older.txt" echo !OLDER_%~1!) 2>nul',
        "goto :eof"], done
    assert 'if exist "!MS_DST!\\index\\" goto :merge_set_done' in code
    sel = code[code.index(":repo_selected"):code.index(":older_label_known")]
    assert sel[-6:-4] == ["call :older_from_files",
                          "if defined OLDER_LABEL goto :older_label_known"], sel
    files = "\n".join(_label_body(content, ":older_from_files"))
    assert files.count("call :label_ok") == 2
    assert 'if not "!RL_LABEL!"=="!OF_FROM!" goto :eof' in files
    one = "\n".join(_label_body(content, ":older_one"))
    assert "MF_LABEL" not in one
    assert 'if defined OS_FROM set "OS_WHERE=the copy read from the disc labelled !OS_FROM!"' in one
    assert 'if not "!OS_FROM!"=="!OC_FROM!" set "OC_MIXED=1"' in one
    assert 'set "OC_USE=the copies named above"' in code
    assert "echo  S then ENTER: use !OC_USE!." in code
    # #1229 (owner, 2026-12-14; review): the warning whenever a copy S
    # keeps is the META disc's, the mixed line too.
    assert 'if not defined OS_FROM set "OC_META=1"' in one
    assert "if not defined OC_META goto :older_ask_q" in code
    assert "echo    The META disc's copy may name a backup that is on no disc." in code


def test_restore_bat_s_after_the_disc_came_out_reads_the_drives_again():
    """D2-3: after the disc was taken out at the older-disc question, S
    merged whatever disc was then in that drive, unchecked, under an
    empty label, and wrote "ECHO is off." into merged-from.txt.  Row:
    "older disc at the question, taken out and put back, then S"."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    i = code.index(":older_keep")
    keep = code[i:code.index(":older_quit")]
    assert keep[3:] == [
        "call :find_newest",
        "if not defined NEWEST_ROOT goto :eof",
        'if "!NEWEST_LABEL!"=="!OC_LABEL!" goto :eof',
        "echo.",
        "echo [lcsas-restore] newest data disc: !NEWEST_LABEL! in drive !NEWEST_ROOT:~0,2!",
        "goto :older_again"], keep
    # Another disc is checked again; the sets kept are not asked about.
    assert 'if "!KEPT_%~1!"=="1" goto :eof' in _label_body(content, ":older_one")
    gone = "\n".join(code[code.index(":older_gone"):code.index(":older_keep")])
    assert 'set "NEWEST_ROOT=%OC_ROOT%"' not in gone
    i = code.index(":merge_fresh")
    assert code[i + 3] == "if not defined NEWEST_ROOT goto :eof", code[i:i + 5]
    w = code.index('(2>nul > "%TOOLS%\\merged-from.txt" echo !NEWEST_LABEL!) 2>nul')
    assert code[w - 1] == "if not defined NEWEST_LABEL goto :eof"


def test_restore_bat_keeps_the_retired_sets_a_newer_disc_names():
    """#1218: a set retired after the META disc was built is still offered
    from its copy, and the META disc's list cannot say it was retired.
    The newest data disc's list is kept in a file of its own and read
    after the META disc's.  A run that does not relocate reads it only
    when it wrote it: in-place\\ may hold another run's.  Rows: "a set
    retired since the META disc was built"."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    i = code.index("call :merge_newest")
    assert code[i - 1:i + 3] == [
        "call :take_retired", "call :merge_newest",
        "if defined OC_QUIT goto :newest_quit", "call :take_retired"]
    take = _label_body(content, ":take_retired")
    assert take[1:4] == ["if not defined NEWEST_ROOT goto :eof",
                         'call :df_retires "!NEWEST_ROOT!"',
                         "if not defined DR_OURS goto :eof"]
    assert take[-2:] == ['set "RT_DISC=1"', "goto :eof"]
    read = _label_body(content, ":retired_line")
    first = read.index("call :retired_file")
    kept = read.index('if defined RT_DISC if exist "%TOOLS%\\retired-from-disc.txt" '
                      'set "RT_FILE=%TOOLS%\\retired-from-disc.txt"')
    assert first < kept
    assert read[kept - 1] == 'if defined LCSAS_RELOCATED set "RT_DISC=1"'
    # A fresh tools folder has none, nor does the caller's environment.
    fresh = code[code.index(":tools_cleared"):code.index('call :claim_tools "%TOOLS%"')]
    assert any(ln.startswith("del ") and "retired-from-disc.txt" in ln for ln in fresh)
    assert any(" RT_DISC)" in ln for ln in code)


def test_restore_bat_no_disc_at_the_older_disc_question_gives_up_aloud():
    """D2-4: the third empty answer with no disc in went on silently
    (sharing the same-disc counter).  No-disc answers now count on their
    own, five as at the newest data disc question, and the script says
    what it goes on with.  Rows: "older disc at the question, ENTER, then
    taken out: asked again"; "older disc at the question, taken out and
    none put in"."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    gone = code[code.index(":older_gone"):code.index(":older_keep")]
    assert "set /a OC_NONE+=1" in gone
    assert "if %OC_NONE% geq 5 goto :older_none" in gone
    assert "if %OC_EMPTY% geq 3 goto :eof" not in gone
    assert ("echo  No data disc after five tries: the restore goes on with !OC_USE!,"
            in gone)


def test_restore_bat_merge_cannot_drops_the_older_mark():
    """D2-6: with the tools folder unwritable the META disc's copy is
    restored, yet OLDER_<id> stayed, so the frame said OLDER."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    i = code.index(":merge_cannot")
    body = code[i:code.index("goto :eof", i) + 1]
    assert 'for %%T in (%OC_LIST%) do set "OLDER_%%T="' in body, body


def test_restore_bat_closing_line_in_place():
    """D2-7: run in place, the closing line said the tools folder "was
    removed" when it was never made (STAYING_ON_DISC), and invited taking
    the disc out while cmd still read the script from it.  D3-2: an
    empty folder that could not be removed was said to hold other
    files."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    i = code.index(":all_done_in_place")
    end = code[i:code.index(":all_done_said", i) + 1]
    assert 'if exist "!TOOLS_TOP!\\" set "CLOSE_DIR=!TOOLS_TOP!"' in end
    assert "if defined CLOSE_DIR echo The tools folder ^(!CLOSE_DIR!^) !CLOSE_SAYS!." in end
    assert ('if exist "!TOOLS_TOP!\\" set "CLOSE_SAYS=is empty but could not be '
            'removed; you may delete it"') in end
    assert 'if defined TT_FULL set "CLOSE_SAYS=was kept: it holds other files"' in end
    assert ("if defined ON_DISC echo The restore is finished.  Take the disc out "
            "once this window has closed.") in end
    assert 'if defined STAYING_ON_DISC set "ON_DISC=1"' in end


# ---------------------------------------------------------------------
# rc16 (#1231): tier 2 on LCSAS discs, the small junction version
# ---------------------------------------------------------------------


def _t2_subs(content: str) -> list[str]:
    """The code lines of the tier-2 subroutines at the end of the file."""
    code = _code(content)
    return code[code.index(":t2_after_t1"):]


def test_restore_bat_tier2_reads_a_set_from_one_place_through_a_junction():
    """#1231 (owner: the small junction version): for a set read from the
    discs, tier 2 runs only when ONE place already holds every pack of a
    "complete=yes" pack list with at least one pack: the pack cache
    first, then one data disc in a drive.  The set is put together in
    TOOLS\\tier2-repo\\<id>, data\\ a junction to that place, and
    rustic-static.exe reads it with --no-cache.  No pack is copied and no
    disc is asked for.  Functional proof:
    tests/recovery_hardening/test_restore_bat_tier2_junction_wine.py."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    subs = _t2_subs(content)
    # The list: its first line through a variable (a "=" typed into an
    # if line is a separator to cmd); the rows; at least one pack.
    assert 'set "T2_MARK=# lcsas-pack-list 1 complete=yes"' in subs
    assert 'if not "!T2_FIRST!"=="!T2_MARK!" goto :eof' in subs
    assert ('for /f "usebackq eol=# tokens=1-3 delims=|" %%P in ("%T2_LIST%") do ('
            in subs)
    assert 'if "%T2_N%"=="0" goto :eof' in subs
    # The id is 64 characters: padded with 64 "#", its first 64 are the
    # id itself.  No offset past the end is read (wine and cmd differ).
    assert 'set "T2_H64=!T2_H64!!T2_H64!!T2_H64!!T2_H64!"' in subs
    assert 'set "T2_PAD=%%P!T2_H64!"' in subs
    assert 'if not "!T2_PAD:~0,64!"=="!T2_ROW!" set "T2_BAD=1"' in subs
    assert not any("T2_ROW:~6" in ln for ln in subs), subs
    # The places: the pack cache before the data discs, each on its own.
    place = _label_body(content, ":t2_place")
    cache = place.index('set "T2_TRY=%LCSAS_PACK_CACHE_DIR%"')
    drives = next(i for i, ln in enumerate(place)
                  if ln.startswith("if not defined T2_PLACE if exist \"%%L:\\data\\\""))
    assert cache < drives, place
    # The junction, checked by a pack read through it.
    assert 'mklink /J "%T2_DIR%\\data" "%T2_PLACE%\\data" >nul 2>nul <nul' in subs
    assert 'set "T2_PROBE=%T2_DIR%\\data\\!T2_ONE:~0,2!\\!T2_ONE!"' in subs
    assert 'if not exist "!T2_PROBE!" goto :t2_build_failed' in subs
    # A path too long for cmd is said as such, before the junction.
    # The longest path it makes (a snapshot's) is checked before
    # anything is made; then a copied snapshot and index file, not only
    # their folders (xcopy /i makes those whatever happens).
    build = _label_body(content, ":t2_build")
    # Followed by 300 "#": wine gives the whole value for an offset past
    # the end, where cmd gives nothing, so the end is never tested.
    assert 'set "T2_LONG=%T2_DIR%\\snapshots\\%T2_ONE%!T2_H!!T2_H!!T2_H!"' in build
    long_at = build.index('if not "!T2_LONG:~259,1!"=="#" goto :t2_build_failed')
    assert "longer than Windows allows" in build[long_at - 1], build[long_at - 1]
    assert long_at < next(i for i, ln in enumerate(build) if ln.startswith("mkdir"))
    for want in ('if defined T2_SNAP1 if not exist "%T2_DIR%\\snapshots\\!T2_SNAP1!" '
                 'goto :t2_build_failed',
                 'if defined T2_IDX1 if not exist "%T2_DIR%\\index\\!T2_IDX1!" '
                 'goto :t2_build_failed'):
        assert want in build, want
    # The list's folder gives config, keys and index; the snapshots are
    # REPO's (the ones the run named), and the list's folder must hold
    # each of them (:t2_covers, before any place is tried).
    assert ('for %%E in (keys index) do xcopy /e /i /q /y "%T2_META%\\%%E" '
            '"%T2_DIR%\\%%E" >nul 2>nul <nul') in build
    assert 'xcopy /e /i /q /y "%REPO%\\snapshots" "%T2_DIR%\\snapshots" >nul 2>nul <nul' in build
    assert not [ln for ln in build if "%T2_META%\\snapshots" in ln], build
    # A drive's list that does not cover REPO is passed over for the
    # next drive's (:t2_place_meta), before any place is tried.
    place = _label_body(content, ":t2_place")
    loop = next(i for i, ln in enumerate(place) if "call :t2_place_meta %%L" in ln)
    assert loop < place.index('set "T2_TRY=%LCSAS_PACK_CACHE_DIR%"')
    meta = _label_body(content, ":t2_place_meta")
    covers_at = meta.index("call :t2_covers")
    assert meta[covers_at + 1:covers_at + 5] == [
        'if not defined T2_UNCOVERED set "T2_DONE=1"',
        "if not defined T2_UNCOVERED goto :eof",
        'if not defined T2_FIRST_WHY set "T2_FIRST_WHY=!T2_WHY!"',
        'set "T2_OK="'], meta
    covers = _label_body(content, ":t2_covers")
    assert 'if /i "%T2_META%"=="%REPO%" goto :eof' in covers
    assert any('if not exist "%T2_META%\\snapshots\\%%S" set "T2_UNCOVERED=%%S"' in ln
               for ln in covers), covers
    # Nothing copied from a data folder, nothing asked.
    assert not [ln for ln in subs if ln.startswith(("copy", "xcopy", "for"))
                and "copy" in ln and "\\data" in ln]
    assert not [ln for ln in subs if "set /p" in ln]
    # rustic-static.exe: both calls with --no-cache for a set put
    # together, at top level (wine's cmd sends no stderr into a pipe
    # inside a ( ) block, #805), and the junction goes right after.
    start = code.index("set \"BIN=%RECOVERY%\\bin\\%ARCH%\\rustic-static.exe\"")
    section = code[start:code.index(":restore_done")]
    assert not [ln for ln in section if ln.endswith("(")], "tier 2 is not at top level"
    calls = [ln for ln in section if ln.startswith('"%BIN%" --repository "%T2_REPO%"')]
    assert len(calls) == 2 and all(" %T2_ARGS% " in ln for ln in calls), calls
    assert 'set "T2_ARGS=--no-cache"' in section
    asked = section.index(":t2_asked")
    assert section[asked + 1:asked + 3] == [
        'if defined T2_BUILT call :t2_clear "%TOOLS%"',
        'if "%RC%"=="0" goto :restore_done'], section[asked:asked + 3]
    # After tier 1 failed: tier 2 when a place holds the set, else tier
    # 1's stop as before; the codes 77, 75, 74 and 4 never reach it.
    block = code[code.index('set "BIN=%RECOVERY%\\bin\\%ARCH%\\lcsas-restore.exe"'):start]
    after = block.index("call :t2_after_t1")
    # Ctrl-C (0xC000013A) is a stop, as restore.sh's 130: never tier 2.
    for rc in ("if !RC! equ 77 (", "if !RC! equ 75 goto :tier1_stopped",
               "if !RC! equ 74 goto :tier1_stopped", "if !RC! equ 4 (",
               'if "!RC!"=="-1073741510" goto :tier1_stopped'):
        assert block.index(rc) < after, rc
    # A tier 2 the place was found for, with no tier 1 here, that did
    # not restore the set: :tier1_missing (64), never "no working
    # recovery method" (that names a missing rustic-static.exe).
    not_run = section.index(":t2_not_run")
    assert section[not_run + 1:not_run + 5] == [
        'if exist "%REPO%\\data\\" goto :t2_none',
        'del /f /q "%PWFILE%" >nul 2>nul',
        'set "T2_TRIED=1"',
        "if not defined T1_RC goto :tier1_missing"], section[not_run:not_run + 5]
    # The place found at the banner or after tier 1 is used, not looked
    # for again.
    assert "if not defined T2_PLACE call :t2_place" in section
    # ...except that one the banner found is checked again first.
    look = section.index(":t2_look")
    assert section[look - 5:look] == [
        "if defined T1_RC goto :t2_look",
        "if not defined T2_PLACE goto :t2_look",
        'set "T2_TRY=!T2_PLACE!"',
        'set "T2_PLACE="',
        "call :t2_place_try"], section[look - 5:look]
    assert block[after + 1:after + 3] == [
        'if "!T2_AFTER!"=="crashed" goto :tier1_crashed',
        'if "!T2_AFTER!"=="stopped" goto :tier1_stopped'], block[after:after + 3]


def test_restore_bat_a_folder_tier2_did_not_finish_is_not_used_again():
    """#1321: a rustic-static.exe that fails can leave files with holes,
    with the right size and date, and tier 1 keeps those unread.  A note
    is in the folder from before rustic starts until it ends with 0 (or
    refused the password), and a folder with that note is refused before
    anything is written to it.  Functional proof: the wine tests in
    test_restore_bat_tier2_junction_wine.py."""
    code = _code(RESTORE_BAT.read_text())
    chosen = code.index(":target_chosen")
    assert code[chosen + 1] == (
        'if not exist "%TARGET%\\LCSAS_NOT_FINISHED.txt" goto :target_finished')
    end = code.index(":target_finished")
    assert "exit /b 65" in code[chosen:end] and "set /p" not in " ".join(code[chosen:end])
    assert end < code.index('set "MARKER=%TARGET%\\.lcsas-restore-marker"')

    run = code.index(":t2_run")
    section = code[run:code.index(":t2_not_run")]
    assert 'set "T2_NOTE=%TARGET%\\LCSAS_NOT_FINISHED.txt"' in section
    made = next(i for i, ln in enumerate(section) if ln.startswith('(2>nul > "%T2_NOTE%"'))
    assert section[made].endswith(") 2>nul")
    assert section[made + 1] == 'if not exist "%T2_NOTE%" goto :t2_no_note'
    rustic = next(i for i, ln in enumerate(section) if " restore %SNAP% " in ln)
    assert made < rustic
    assert section[rustic + 1:rustic + 3] == [
        'set "RC=%ERRORLEVEL%"', 'if "%RC%"=="0" del /f /q "%T2_NOTE%" >nul 2>nul']
    gone = [i for i, ln in enumerate(section) if ln.startswith("del ") and "%T2_NOTE%" in ln]
    assert len(gone) == 1
    assert section[gone[0] - 1] == "if not defined T2_WRONG goto :t2_failed"
    # The stop text does not send the reader back into that folder.
    stopped = code[code.index(":tier1_stopped"):]
    assert (stopped.index('if exist "%TARGET%\\LCSAS_NOT_FINISHED.txt" goto :stopped_new_folder')
            < stopped.index("if defined RESUME_CMD ("))
    # The boxes that name the Python reader, which does not know the note.
    for label in (":t2_none", ":tier1_crashed"):
        box = code[code.index(label):]
        box = box[:box.index("pause")]
        assert [ln for ln in box if ln.startswith(
            'if exist "%TARGET%\\LCSAS_NOT_FINISHED.txt" echo  Restore into a new, empty folder')
        ], label


def test_restore_bat_never_deletes_through_the_tier2_junction():
    """#1231: the junction TOOLS\\tier2-repo\\<id>\\data points to the
    pack cache, the reader's own LCSAS_PACK_CACHE_DIR or a data disc.
    It goes by itself, with rmdir and no /s (the link only); no
    rmdir /s names tier2-repo or a set folder in it; every place that
    deletes a folder that may hold it runs :t2_clear first; and while
    tier2-repo is still there no .done is written (so neither the
    relaunch line nor the launcher deletes the tools folder) and
    in-place\\ stays."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    recursive = [ln for ln in code if re.search(r"(?i)\b(rmdir|rd)\s+/s", ln)]
    assert len(recursive) > 10, "self-check"
    assert not [ln for ln in recursive if "tier2-repo" in ln or "T2_DIR" in ln
                or "T2_REPO" in ln or "T2_BUILT" in ln]
    clear_set = _label_body(content, ":t2_clear_set")
    assert clear_set[1] == 'rmdir "%~1\\data" 2>nul', clear_set
    for ln in clear_set:
        if "/s" in ln:
            assert any(f'rmdir /s /q "%~1\\{d}"' in ln
                       for d in ("keys", "index", "snapshots")), ln
    assert clear_set[-2] == 'rmdir "%~1" 2>nul', clear_set
    clear = _label_body(content, ":t2_clear")
    assert 'rmdir "%~1\\tier2-repo" 2>nul' in clear, clear
    # At the start of every run, for both folders a run may use.
    top = code.index('if not defined LCSAS_RELOCATED set "TOOLS=%TOOLS%\\in-place"')
    assert code[top + 1:top + 3] == ['call :t2_clear "%TOOLS_TOP%"',
                                     'call :t2_clear "%TOOLS_TOP%\\in-place"']
    # Before an earlier copy is cleared away.
    cleared = code.index(":tools_cleared")
    assert code[cleared + 1] == 'call :t2_clear "%TOOLS%"'
    # Before the tools folder goes: both folders a run may use, whatever
    # this run is (an earlier run of the other kind may have left one).
    done = _label_body(content, ":restore_done")
    clear_at = done.index('call :t2_clear "%TOOLS_TOP%"')
    assert done[clear_at + 1:clear_at + 6] == [
        'call :t2_clear "%TOOLS_TOP%\\in-place"',
        'set "T2_LEFT="',
        'set "CLOSE_ELSE="',
        'if exist "%TOOLS_TOP%\\tier2-repo\\" set "T2_LEFT=1"',
        'if exist "%TOOLS_TOP%\\in-place\\tier2-repo\\" set "T2_LEFT=1"'], done[clear_at:]
    write = done.index('(2>nul > "%TOOLS%\\.done" echo.) 2>nul')
    assert clear_at < write and done[write - 1] == "if defined T2_LEFT goto :all_done_t2_left"
    in_place = [ln for ln in done if 'rmdir /s /q "!TOOLS!"' in ln]
    assert in_place == ['if not defined T2_LEFT if /i "!TOOLS!"=="!TOOLS_TOP!\\in-place" '
                        'rmdir /s /q "!TOOLS!" 2>nul'], in_place
    assert clear_at < done.index(in_place[0])
    # The relaunch line and the launcher delete the folder only after .done.
    whole = [ln for ln in code
             if re.search(r'rmdir /s /q "(%TOOLS%|%%TOOLS%%)"', ln)]
    assert len(whole) == 2 and all(".done" in ln for ln in whole), whole


def test_restore_bat_two_locations_and_a_disc_that_lists_no_backup_1313():
    """#1313: with discs kept at two locations the highest-numbered disc
    can be one of a location that is behind.  Both questions about the
    newest data disc say so in one sentence; the older-disc note names
    another location's discs; and a copy of the chosen set that lists no
    backup, on a labelled data disc or read from one, is asked about
    before the folder and the password, in restore.sh's words.
    Functional proof: test_restore_bat_empty_list_1313_wine.py."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    restore_sh = (RESTORE_BAT.parent / "restore.sh").read_text()

    # One sentence, in the box and once before the question with a disc in.
    say = _label_body(content, ":say_two_locations")
    assert say[1:-1] == [
        "echo  With discs from two locations, the other location's highest-numbered",
        'echo  disc may list a newer backup: see "THE NEWEST DATA DISC FIRST" in',
        "echo  RESTORE_WINDOWS.txt.",
    ], say
    assert code.count("call :say_two_locations") == 2
    # Both forms of the box (a META disc in the drive, or a copy of it in
    # a folder) go on to the sentence.
    box = code.index("echo  label is printed on the disc.")
    assert code[box + 1:box + 3] == ["goto :newest_box_said", ":newest_box_copy"]
    said = code.index(":newest_box_said")
    assert code[said - 1] == "echo  disc." and said > box
    assert code[said + 1] == "call :say_two_locations"
    newest_in = code.index(":newest_in")
    asked = code.index(":newest_in_ask")
    assert newest_in < code.index("call :say_two_locations", said + 2) < asked
    assert "With discs from two locations, the other location's highest-numbered" in restore_sh

    # The older-disc note.
    note = code.index("echo  It may be an older disc, or a newer one from which "
                      "a backup was removed.")
    assert code[note + 1] == ("echo  Or the backups it lacks are only on another "
                              "location's discs.")
    assert "Or the backups it lacks are only on another location's discs." in restore_sh

    # Asked after the set is chosen, before the folder question.
    chosen = code.index(":repo_selected")
    call = code.index("call :empty_list")
    ask = code.index('set /p "TARGET=Restore to which folder? [%DEFAULT_TARGET%]: "')
    assert chosen < call < ask
    assert code[call + 1:call + 3] == ["if defined EL_QUIT goto :menu_quit",
                                       "if defined EL_FAIL goto :empty_fail"]
    assert _label_body(content, ":empty_fail")[-1] == "exit /b 1"

    # When it is not asked.
    start = code.index(":empty_list")
    guards = code[start + 1:start + 10]
    for line in (
        "if defined RESUME goto :eof",
        "if defined LIST_SNAPSHOTS goto :eof",
        'if /i not "!SNAP!"=="latest" goto :eof',
        'if not exist "!REPO!\\snapshots\\" goto :eof',
        "if defined SL_ANY goto :eof",
        "if not defined EL_LABEL goto :eof",
    ):
        assert line in guards, (line, guards)

    # The words, the same as restore.sh's.
    for words in (
        "When it was made, the discs kept at its location did not hold a",
        "whole backup of this backup set.  Another data disc may list one.",
        "Take it out and put in another data disc: the highest-numbered one",
        "kept at another location or, failing that, a lower-numbered one.",
        "ENTER: another disc is in: look at it.",
        "Q then ENTER: quit.",
        "Press ENTER, or type Q then ENTER.",
        "No other data disc after three tries: nothing was restored.",
        "No data disc after five tries: nothing was restored.",
    ):
        assert f"echo  {words}" in code, words
        assert words in restore_sh, words
    assert ("echo  The data disc labelled !EL_LABEL! lists no backup of "
            "'!SET_NAME!'.") in code
    assert "The data disc labelled %s lists no backup of '%s'." in restore_sh
    assert 'set /p "EL_ANS=ENTER or Q: "' in code
    assert "printf 'ENTER or Q: ' >&2" in restore_sh

    # A disc in a drive that lists a backup of the set is looked for
    # first, before the question and at each ENTER.
    assert code.count('call :find_listing "%SET_ID%"') == 2
    listing = code.index(":find_listing")
    assert code[listing + 1:listing + 3] == ['set "FN_SET=%~1"', "goto :find_newest_go"]
    newest = code.index(":find_newest")
    assert code[newest + 1:newest + 3] == ['set "FN_SET="', ":find_newest_go"]
    assert 'call :snapshots_listed "%1:\\metadata\\%FN_SET%"' in code


# ── #1317: a location that is behind (third review round) ────────────
#    Functional proof: test_restore_bat_left_off_1317_wine.py and, for
#    restore.sh, test_restore_sh_left_off_1317.py.


def test_restore_bat_says_what_a_disc_leaves_out_in_restore_shs_words():
    """A disc of a location that is behind says in the set's marker how
    many newer backups its list leaves out.  Both scripts read it, say
    it when the copy is taken, in the closing lines and under the list
    of --list-snapshots, in the same words."""
    content = RESTORE_BAT.read_text()
    code = _code(content)
    restore_sh = (RESTORE_BAT.parent / "restore.sh").read_text()

    # The two marker lines are read, checked, and never start with "n".
    marker = "\n".join(_label_body(content, ":read_marker"))
    assert 'if "%%A"=="left_off" set "MK_LO=%%B"' in marker
    assert 'if "%%A"=="left_off_newest" set "MK_LOD=%%B"' in marker
    read = _label_body(content, ":read_left_off")
    assert 'set "MK_LO=!MK_LO:"=#!"' in read
    assert 'call :to_number "%MK_LO%" LO_N' in read
    assert 'set "MK_LOD=!MK_LOD:"=#!"' in read
    assert read.index('set "MK_LOD=!MK_LOD:"=#!"') < read.index(
        'for /f "delims=0123456789" %%x in ("0%_T%") do set "LO_BAD=1"')
    # Their lengths are tested on a padded copy, one character at a
    # place that exists.  For a place past the end of the text wine's
    # cmd gives the last character where Windows gives nothing, so a
    # test such as "!MK_LO:~6!"=="" passes on Windows and never under
    # wine: the note was not said there (CI, #1319).
    assert read.index('set "LO_P=!MK_LO!#######"') + 1 == read.index(
        'if not "!LO_P:~6,1!"=="#" goto :eof')
    assert read.index('set "LO_P=!MK_LOD!#################"') + 1 == read.index(
        'if not "!LO_P:~16,1!"=="#" goto :eof')
    assert not [ln for ln in read if "MK_LO:~" in ln or "MK_LOD:~" in ln], read
    assert "marker_field \"$1\" left_off)" in restore_sh
    assert "marker_field \"$1\" left_off_newest)" in restore_sh

    # The words, the same as restore.sh's.
    for words in (
        "The discs kept at another location, or a later disc, may hold it.",
        "The discs kept at another location, or a later disc, may hold them.",
        "take this disc out and run the restore again from the META disc.  When",
        "it asks for the newest data disc, put in the highest-numbered disc kept",
        "at the other location.  With no such disc, go on with this one.",
        "To restore the newest backup, run the restore again from the META",
        "disc, into a new, empty folder: when it asks for the newest data",
        "disc, put in the highest-numbered disc kept at the other location.",
        "To list them, put in the highest-numbered disc kept at the other",
        "location and list the snapshots again.",
        "Run the restore again with another data disc in: the highest-numbered",
        "one kept at another location or, failing that, a lower-numbered one.",
        "With no other data disc: run it again from the META disc with no data",
        "disc in, and type S then ENTER when it asks for the newest data disc.",
        "The restore then uses the copies on the META disc.",
        "The META disc is not in the drive, so the copies read from the",
        "If you have a newer data disc, or the highest-numbered disc kept at",
        "another location, put it in now.",
        "O then ENTER: I have neither: restore the OLDER backup on this one.",
        "card or this restore told you to start with another location's disc.",
        "location, run the restore again with them.",
    ):
        assert any(ln.endswith("echo  " + words) for ln in code), words
        assert words in restore_sh, words
    assert ("echo  To restore the newest backup: quit ^(Q then ENTER at the "
            "next question^),") in code
    assert ("To restore the newest backup: quit (Q then ENTER at the next "
            "question),") in restore_sh
    assert "echo  The data disc labelled !LO_LABEL! leaves out" in "\n".join(code)
    assert "The data disc labelled %s leaves out" in restore_sh
    assert "echo  !LO_N! newer backups of '!LO_NAME!'!LO_OF!." in "\n".join(code)
    assert "newer backups of '%s'%s." in restore_sh
    for words in (
        "echo disc; a newer data disc, or the highest-numbered disc kept at another",
        "echo location, may hold a newer one.",
    ):
        assert words in code, words
        assert words[len("echo "):] in restore_sh, words
    printed = "\n".join(code) + "\n".join(
        ln for ln in restore_sh.splitlines() if "printf" in ln)
    assert "a later disc holds a newer one" not in printed
    assert "I have no newer disc" not in printed
    assert "run the restore again with it." not in printed

    # Where it is said: after the set is chosen and before the folder
    # question; in the closing frame; under the list.
    chosen = code.index(":repo_selected")
    said = code.index(":left_off_said")
    ask = code.index('set /p "TARGET=Restore to which folder? [%DEFAULT_TARGET%]: "')
    assert chosen < code.index('if /i "!SNAP!"=="latest" call :read_left_off "!REPO!"') \
        < said < ask
    done = _label_body(content, ":restore_done")
    frame = done.index("if defined LO_N call :say_left_off")
    assert done.index("echo  Restore complete.  !RC_N! !RC_F! restored to:") < frame
    listing = _label_body(content, ":list_snapshots")
    assert listing.index("set \"LS_RC=%ERRORLEVEL%\"") < listing.index(
        "call :say_left_off")

    # A disc that lists no backup has no older backup to offer with O.
    one = _label_body(content, ":older_one")
    assert one.index("if %OS_M% leq %OS_N% goto :eof") + 1 == one.index(
        "if %OS_N% equ 0 goto :eof")
    assert '[ "$FB_DISC" -gt 0 ] || continue' in restore_sh

    # S at the newest data disc question, the endings, the other sets.
    skip = code.index(":newest_skip")
    assert code[skip + 1:skip + 4] == [
        "echo  Using the copies on the META disc.", "call :use_meta_copies",
        "goto :newest_done"]
    one_set = _label_body(content, ":use_meta_one")
    assert 'xcopy /e /i /q /y "!UM_SRC!" "!UM_NEW!" >nul 2>nul <nul' in one_set
    assert code.count("call :say_empty_next") == 2
    assert "say_empty_next\n" in restore_sh
    take = _label_body(content, ":empty_take")
    assert any('do call :empty_other "%%T"' in ln for ln in take), take
    assert 'call :merge_set "%~1"' in _label_body(content, ":empty_other")
    assert any('do call :retake_one "%%T"' in ln
               for ln in _label_body(content, ":merge_newest")), "retake"

    # The endings that say "the copies on the META disc" do what S does
    # (five empty answers; three with the disc taken out).
    # They are not the reader's choice, so they say what those copies
    # may lack, with the sentence of the older-disc question's S line;
    # not when the META disc was out and the copies stayed (UM_OUT).
    caveat = [
        "if not defined UM_OUT echo  Those copies may lack the latest backups.",
        "if not defined UM_OUT echo  The META disc's copy may name a backup "
        "that is on no disc.",
    ]
    ending = ["call :use_meta_copies", *caveat, "goto :newest_done"]
    again = _label_body(content, ":newest_again")
    assert again[again.index(
        "echo  Going on with the copies on the META disc.") + 1:][:4] == ending
    tired = code.index(":newest_in_tired")
    assert code[tired + 3:tired + 7] == ending, code[tired:tired + 7]
    three = restore_sh.index("No data disc after three tries: the restore goes on")
    assert "use_meta_copies\n                say_meta_caveat\n" in restore_sh[
        three:three + 400]
    assert "printf 'Those copies may lack the latest backups.\\n' >&2" in restore_sh
    assert restore_sh.count(
        "The META disc's copy may name a backup that is on no disc.\\n") == 2

    # A copy is replaced only by a disc that lists every backup it lists
    # and at least one more (review V4): in the run again the note asks
    # for, and when the question for another data disc switches discs.
    # The run again also needs a disc that says it leaves out fewer.
    for label in (":retake_one", ":empty_other"):
        body = _label_body(content, label)
        files = body.index(
            "for /f \"delims=\" %%F in ('dir /b /a-d \"%OS_SRC%\\snapshots\" "
            "2^>nul') do call :older_file \"%%F\"")
        assert body[files + 1] == "if defined OS_BAD goto :eof", label
        assert body[files + 3] == "if %OS_M% leq %OS_N% goto :eof", label
        assert 'set "OS_SRC=%TOOLS%\\metadata\\%~1"' in body, label
    retake = _label_body(content, ":retake_one")
    assert retake[retake.index('call :read_left_off "%OS_COPY%"') + 1:][:3] == [
        "if not defined LO_N goto :retake_take",
        "if %LO_N% geq %RT_N% goto :eof", ":retake_take"]
    assert ('fewer_backups "$TOOLS/metadata/$_lo_id" "$TOP_DIR/metadata/$_lo_id" '
            "|| continue") in restore_sh
    assert ('fewer_backups "$TOOLS/metadata/$_el_other" "$_el_src" '
            "|| continue") in restore_sh
    assert ('if [ -n "$LEFT_OFF_N" ] && [ "$LEFT_OFF_N" -ge "$_lo_n" ]; '
            "then continue; fi") in restore_sh
