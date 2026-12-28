@echo off
REM ====================================================================
REM restore.bat -- LCSAS recovery driver for Windows.
REM
REM Run this file by double-clicking it in File Explorer, or by typing
REM `restore.bat` from a CMD or PowerShell prompt at the disc root.
REM
REM This is the Windows equivalent of recovery/scripts/restore.sh.  The
REM tier order is:
REM
REM   Tier 1.  bin\<arch>\lcsas-restore.exe   (prebuilt, static)
REM   Tier 2.  bin\<arch>\rustic-static.exe   (vendored cross-check)
REM
REM Tier 2 runs for a backup set whose folder holds its own data\ (a set
REM copied whole to one folder).  A set read from the discs keeps its
REM packs on the data discs, which only tier 1 can ask for one at a time.
REM Tier 2 runs for such a set only when ONE place already holds every
REM pack its pack list names (LCSAS_PACKS.txt, since rc16, #1231): the
REM pack cache, or one data disc in a drive.  It then reads them there
REM through a junction (see "Tier 2 on LCSAS discs" below); nothing is
REM copied and no disc is asked for.  Otherwise, when tier 1 stops the
REM script stops too: it keeps what is restored and says how to carry
REM on (#615).  So on Windows a set spread over several discs, with no
REM pack cache that holds it all, has no tier 2.
REM
REM Run from a disc, the script first copies what this computer needs
REM into the tools folder, %LOCALAPPDATA%\lcsas-tools (LCSAS_TOOLS_DIR
REM names another), and runs that copy, so the META disc can come out
REM of the drive.  The folder stays until the restore has finished.  A
REM restore that stopped carries on from it, with no META disc, through
REM "Resume LCSAS restore.bat" in that folder and on the Desktop (#609).
REM
REM If both tiers are missing or fail, the script exits non-zero with a
REM clear error including a manual-restore hint.  The tier-3 Python
REM reader and a Python to run it ship on the META disc but are NOT
REM orchestrated from this .bat; see recovery/docs/RESTORE_WINDOWS.txt
REM for the manual invocation.
REM
REM The order of the questions: the newest data disc (#605), the backup
REM set, by its name (#606), the folder, then the password or the share
REM cards (#607, #608), and after a good restore whether to restore
REM another backup set from the same discs.
REM
REM Split-password archives: when a backup set's LCSAS_BACKUP_SET.txt says its
REM password is split into share cards, the script asks for the cards
REM and rebuilds the password with the bundled combiner
REM bin\<arch>\lcsas-shares.exe (#607).  When only PASSWORD_INFO.txt
REM says so, rebuild it first -- see recovery/docs/RESTORE_WINDOWS.txt,
REM "SHARE CARDS (SPLIT PASSWORDS)".
REM ====================================================================

REM setlocal, taking LCSAS_RELOCATED (set by the copy on the disc when it
REM relaunches this one, see the end of the guard below) into the local
REM scope and out of the caller's environment.  The relaunch runs after
REM the copy on the disc has ended, so it sets the variable in the caller's
REM own environment; without this a later run from the same prompt
REM would think it had already been relocated.  LCSAS_PASSWORD_FILE_ARG, the
REM file --password-file named (#1219), comes and goes the same way.
for %%R in ("%LCSAS_RELOCATED%") do for %%P in ("%LCSAS_PASSWORD_FILE_ARG%") do (set "LCSAS_RELOCATED=" & set "LCSAS_PASSWORD_FILE_ARG=" & setlocal enabledelayedexpansion & set "LCSAS_RELOCATED=%%~R" & set "LCSAS_PASSWORD_FILE_ARG=%%~P")
REM cmd runs a program named without a folder (findstr, attrib, chcp)
REM from the current folder first, before Windows' own.  Started from a
REM downloads folder or a disc, a file of that name there would run
REM instead.  With this set, cmd does not look in the current folder.
REM In this script's own scope only: every program started here gets it.
set "NoDefaultCurrentDirectoryInExePath=1"
REM The script's own state, never taken from the caller's environment.
for %%V in (CACHE_SET_HERE CACHE_SAID ANOTHER_PASS STAYING_ON_DISC METADATA_SET_HERE PW_NOTE_SAID NEWEST_ROOT LIST_SNAPSHOTS OLDER_LABEL T1_HERE T1_BAD PW_ON_SCREEN RT_DISC) do set "%%V="
REM The ids of the backup sets restored in this run, and how many (#966).
set "RESTORED_LIST= "
set "RESTORED_N=0"

REM A retired environment variable, set, is refused before anything else
REM happens (#934): its value would be silently ignored otherwise.  Top
REM level, not in a ( ) block, for the exit below (see the exit 77 note
REM at tier 1).
set "OLD_ENV="
set "OLD_ENV_NEW="
set "OLD_ENV_VERB=renamed"
if defined LCSAS_REPO set "OLD_ENV=LCSAS_REPO" & set "OLD_ENV_NEW=LCSAS_BACKUP_SET"
if defined LCSAS_PWFILE set "OLD_ENV=LCSAS_PWFILE" & set "OLD_ENV_NEW=LCSAS_PASSWORD_FILE"
if defined LCSAS_PW set "OLD_ENV=LCSAS_PW" & set "OLD_ENV_NEW=LCSAS_PASSWORD" & set "OLD_ENV_VERB=removed"
if defined LCSAS_TARGET set "OLD_ENV=LCSAS_TARGET" & set "OLD_ENV_NEW=LCSAS_PLATFORM"
if defined LCSAS_FORCE_NONEMPTY_TARGET set "OLD_ENV=LCSAS_FORCE_NONEMPTY_TARGET" & set "OLD_ENV_NEW=LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER"
if defined OLD_ENV goto :old_env
goto :old_env_ok
:old_env
echo restore.bat: !OLD_ENV! was !OLD_ENV_VERB!: use !OLD_ENV_NEW!
pause
exit /b 2
:old_env_ok

REM ----- A click in this window pauses the restore (#613) ------------
REM Windows 10's console has QuickEdit on: a click or a tap in the
REM window starts selecting text, and while it selects, the console
REM stops whatever writes to it, so the restore looks hung.  The script
REM does not change the reader's console settings to turn it off; it
REM says so first, before the copy.  The copy that runs after the
REM relocation does not say it here, but the banner of every run says
REM it again in short (see "LCSAS Restore (Windows)" below).
if not defined LCSAS_RELOCATED (
    echo.
    echo  NOTE: do not click inside this window while the restore runs.
    echo  A click selects text and PAUSES the restore: the window title
    echo  then starts with "Select".  If that happens, press Esc or
    echo  right-click inside the window, and the restore carries on.
    echo.
)

REM --resume: "Resume LCSAS restore.bat" runs the copy in the tools
REM folder this way, to carry on a restore that stopped (#609).
set "RESUME="
if /i "%~1"=="--resume" set "RESUME=1"

REM --snapshot ID: restore that snapshot, not the latest one (#807).  ID
REM is a snapshot's id or the start of one, as lcsas-restore.exe
REM --list-snapshots prints it (see RESTORE_WINDOWS.txt).  A restore that
REM carries on takes it from resume.cfg.
REM --backup-set NAME: restore that backup set, by its name or its id: the
REM same as LCSAS_BACKUP_SET=NAME, as restore.sh takes it (#925).
REM --restore-folder DIR: restore into that folder, and do not ask for it
REM for the first backup set; another set asks, with DIR-<set> as the
REM default (#934).  Without it, another set's default is the first
REM set's folder, a dash and the set's name, as restore.sh's (#1008).
REM The retired --repo and --target are refused with the name that
REM replaced them, and any other argument is refused with exit 2, as
REM restore.sh refuses an unknown flag: up to rc10 restore.bat passed
REM over every word but --snapshot.
set "SNAP=latest"
set "SNAP_BAD="
set "ARG_BAD="
set "ARG_MISSING="
set "ARG_OLD="
set "ARG_OLD_NEW="
set "FOLDER_ARG="
set "FOLDER_BASE="
set "PWFILE_ARG="
REM #1076: delayed expansion is on, so cmd takes a lone "!" out of every
REM %1 and %VAR% this script expands: --restore-folder C:\Kim!\files
REM would restore into C:\Kim\files.  An argument with a "!" is refused,
REM found in a scope without delayed expansion, where %1 still has it.
setlocal disabledelayedexpansion
call :args_bang %*
endlocal & set "ARGS_BANG=%ARGS_BANG%"
call :parse_args %*
REM Top level, not in a ( ) block: an exit /b inside one does not reach
REM `cmd /c` on real Windows (see the exit 77 note at tier 1).
if defined ARGS_BANG goto :arg_bang
if defined ARG_OLD goto :arg_old
if defined ARG_MISSING goto :arg_missing
if defined ARG_BAD goto :arg_bad
REM A password file that is not there fails now, in one line, before
REM any question, as in restore.sh (#953).
if defined PWFILE_ARG if not exist "!LCSAS_PASSWORD_FILE!" goto :arg_pwfile_bad
if not defined SNAP_BAD goto :snap_ok
echo ERROR: --snapshot needs a snapshot id: the letters 0-9 and a-f,
echo as the list of snapshots shows it, or the word latest.
pause
exit /b 2
:arg_bang
echo ERROR: an argument holds an exclamation mark.  cmd takes that mark
echo out of the folder and file names this script passes on, so the
echo restore would use another folder or file.  Use a folder or file
echo whose name has no exclamation mark.
pause
exit /b 2
:arg_old
echo restore.bat: !ARG_OLD! was renamed: use !ARG_OLD_NEW!
pause
exit /b 2
:arg_missing
if "!ARG_MISSING!"=="--restore-folder" goto :arg_missing_folder
if "!ARG_MISSING!"=="--password-file" goto :arg_missing_pwfile
echo ERROR: --backup-set needs the name or the id of a backup set.
call :arg_usage
pause
exit /b 2
:arg_missing_folder
echo ERROR: --restore-folder needs a folder.
call :arg_usage
pause
exit /b 2
:arg_missing_pwfile
echo ERROR: --password-file needs a file.
call :arg_usage
pause
exit /b 2
:arg_pwfile_bad
echo restore.bat: --password-file: cannot read '!LCSAS_PASSWORD_FILE!'
pause
exit /b 2
:arg_bad
REM Delayed expansion prints the word as it is: nothing in it is run.
echo ERROR: restore.bat does not know the argument "!ARG_BAD!".
call :arg_usage
pause
exit /b 2
:snap_ok

REM ----- Detect target (arch + OS) ----------------------------------
REM
REM Phase 21.1 aligned the bundled-binary path to a single rust-style
REM target triple: bin\x86_64-pc-windows-gnu\.  The variable is named
REM ARCH for historical reasons; treat it as the target triple.  It is
REM known before the relocation, which copies only this triple (#612).
REM
REM Windows on ARM (ARM64) gets the same triple (#1219): Windows 11 runs
REM x86-64 programs there itself.  Windows 10 on ARM runs only 32-bit
REM ones, and 32-bit Windows (x86) none of these: there the start check
REM (:t1_check) says that the program does not start.  Up to rc17 ARM64
REM was refused, with a workaround that cannot read a set from the discs.
REM
REM Override with LCSAS_PLATFORM if auto-detection misfires.
set "ARCH="
if defined LCSAS_PLATFORM (
    set "ARCH=%LCSAS_PLATFORM%"
) else (
    if /i "%PROCESSOR_ARCHITECTURE%"=="AMD64"   set "ARCH=x86_64-pc-windows-gnu"
    if /i "%PROCESSOR_ARCHITECTURE%"=="x86"     set "ARCH=x86_64-pc-windows-gnu"
    if /i "%PROCESSOR_ARCHITEW6432%"=="AMD64"   set "ARCH=x86_64-pc-windows-gnu"
    if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64"   set "ARCH=x86_64-pc-windows-gnu"
)

if not "%ARCH%"=="" goto :arch_known
echo ERROR: unsupported processor architecture: %PROCESSOR_ARCHITECTURE%
echo Supported: AMD64 / x86 / ARM64 ^(all map to x86_64-pc-windows-gnu^)
pause
exit /b 1
:arch_known

REM ----- The tools folder (#609) -------------------------------------
REM The copy of this script that does the restore lives there, with this
REM computer's programs, the backup sets' metadata, the pack cache, a
REM copy of the catalog, resume.cfg and "Resume LCSAS restore.bat".
REM That copy is TOOLS\recovery\scripts\restore.bat, so it finds TOOLS
REM two folders up.  Otherwise TOOLS is LCSAS_TOOLS_DIR, else
REM %LOCALAPPDATA%\lcsas-tools: not %TEMP%, which Disk Cleanup and
REM Storage Sense empty.  A run that does not relocate keeps its pack
REM cache, its catalog copy and the metadata it merges in TOOLS\in-place
REM (see "A run that does not relocate" below).
REM
REM #1076: a user name with a "!" puts one in USERPROFILE, LOCALAPPDATA
REM and TEMP, and cmd takes it out of every %VAR% here (delayed
REM expansion is on): the tools folder, the default folder and the
REM password file would go somewhere else, or nowhere, and the script
REM would stay on the disc.  Then the tools folder is
REM %SystemDrive%\lcsas-tools, the default folder is on %SystemDrive%, no
REM launcher goes on the Desktop, and TEMP is %SystemRoot%\Temp (a file
REM made there is its maker's own).  LCSAS_TOOLS_DIR with a "!" is
REM refused.
set "PROFILE_BANG="
call :has_bang USERPROFILE
if defined HAS_BANG set "PROFILE_BANG=1"
call :has_bang LOCALAPPDATA
if defined HAS_BANG set "PROFILE_BANG=1"
call :has_bang TEMP
if defined HAS_BANG set "TEMP=%SystemRoot%\Temp"
if defined HAS_BANG set "TMP=%SystemRoot%\Temp"
if defined LCSAS_RELOCATED goto :tools_from_script
if defined RESUME goto :tools_from_script
set "TOOLS=%USERPROFILE%\AppData\Local\lcsas-tools"
if defined LOCALAPPDATA set "TOOLS=%LOCALAPPDATA%\lcsas-tools"
if defined PROFILE_BANG set "TOOLS=%SystemDrive%\lcsas-tools"
call :has_bang LCSAS_TOOLS_DIR
if defined HAS_BANG goto :tools_bang
if defined LCSAS_TOOLS_DIR set "TOOLS=%LCSAS_TOOLS_DIR%"
goto :tools_known
:tools_from_script
set "TOOLS=%~dp0..\.."
:tools_known
for %%I in ("%TOOLS%") do set "TOOLS=%%~fI"
if "%TOOLS:~-1%"=="\" set "TOOLS=%TOOLS:~0,-1%"
REM The tools folder is deleted once the restore has finished, so the
REM script uses only a folder that is new, empty, or one it made itself:
REM it writes .lcsas-tools there before anything else.  Any other folder
REM is refused before anything in it changes: one that LCSAS_TOOLS_DIR
REM names and that holds the reader's own files (a META disc copied to a
REM USB stick, say), or a whole drive (E:\ is "E:" by now, and
REM `rmdir /s /q "E:"` would empty the drive's current folder).  A run
REM that does not relocate is checked too.  The copy that runs from the
REM tools folder (relocated, or carrying on) is in such a folder already.
if defined LCSAS_RELOCATED goto :tools_owned
if defined RESUME goto :tools_owned
if /i "%~1"=="--check-disc" goto :tools_owned
if "%TOOLS:~-1%"==":" goto :tools_taken
if not exist "%TOOLS%\" goto :tools_owned
if exist "%TOOLS%\.lcsas-tools" goto :tools_owned
dir /b /a "%TOOLS%" 2>nul | findstr "." >nul
if not errorlevel 1 goto :tools_taken
:tools_owned
REM .done means "the restore has finished: delete this folder", and is
REM written only after a good restore.  One left over by a run whose
REM delete failed must not delete the folder after a stop this time.
del /f /q "%TOOLS%\.done" >nul 2>nul

REM A restore that stopped: take the backup set, the folder and the
REM drive letters from resume.cfg, and the META disc's letter as the
REM relocation sets it.  The password is asked again: it is never kept.
if not defined RESUME goto :resume_loaded
call :read_resume
if defined RS_backup_set goto :resume_found
echo ERROR: there is no stopped restore to carry on in
echo    !TOOLS!
echo To restore, put the META disc in and run restore.bat from it.
pause
exit /b 1
:resume_found
set "LCSAS_RELOCATED=!RS_meta!"
set "LCSAS_BACKUP_SET=!RS_backup_set!"
set "RESUME_TARGET=!RS_restore_folder!"
if defined RS_snapshot set "SNAP=!RS_snapshot!"
set "RESUME_LETTERS=!RS_letters!"
:resume_loaded

REM ----- Single-drive guard: copy the tools off the disc ------------
REM
REM If this .bat is being interpreted from a read-only optical disc,
REM cmd.exe holds the file open and the heir cannot eject -- fatal
REM for anybody with only ONE optical drive.  Detect that case, copy
REM what the restore needs to the tools folder, and re-launch from
REM there.  Subsequent disc swaps then work.
REM
REM LCSAS_RELOCATED is the sentinel: when set, we are the copy in the
REM tools folder and its value is the original meta disc drive letter.

if defined LCSAS_RELOCATED goto :after_relocate
if /i "%LCSAS_NO_RELOCATE%"=="1" goto :after_relocate
REM --check-disc reads an image file, not the disc in the drive: it runs
REM from the disc and leaves no tools folder behind.
if /i "%~1"=="--check-disc" goto :after_relocate

REM Probe writability of %~dp0 by trying to create a temp file there.
REM cmd itself reports a redirect it cannot open (#611: "Access is denied."
REM at every start from a disc).  Real cmd prints it on its OWN stderr, so
REM only a 2>nul on a block around the write catches it; wine prints it
REM unless the 2>nul comes first on the command itself.  So every write
REM that may fail has both: (2>nul > "file" echo ...) 2>nul.
set "PROBE=%~dp0lcsas-probe-%RANDOM%.tmp"
(2>nul > "%PROBE%" echo.) 2>nul
if exist "%PROBE%" (
    del "%PROBE%" 2>nul
    goto :after_relocate
)

REM Find the recovery root on the disc the way :after_relocate does,
REM for both places this script lives: recovery\scripts\restore.bat
REM (the root is ..) and the copy at the disc root, E:\restore.bat (the
REM root is recovery\).  Copying "%~dp0..\bin" was right only for the
REM first: from E:\ it named E:\bin, the RAM copy got no binaries, and
REM the restore.bat an heir double-clicks ended in "no working recovery
REM method" (#531).
set "SRC_ROOT="
if exist "%~dp0..\bin\" for %%I in ("%~dp0..") do set "SRC_ROOT=%%~fI"
if exist "%~dp0recovery\bin\" for %%I in ("%~dp0recovery") do set "SRC_ROOT=%%~fI"

REM The repository metadata (keys/index/config/snapshots under
REM metadata\<repo>\) goes too.  Without it the copy finds no backup
REM set once the meta disc is ejected -- defeating the whole point of
REM relocating.  metadata\ is small (KBs-low MBs).  Two source forms:
REM ..\..\metadata when run from recovery\scripts\, metadata when
REM surfaced at the disc root.
set "META_SRC="
if exist "%~dp0..\..\metadata\" for %%I in ("%~dp0..\..\metadata") do set "META_SRC=%%~fI"
if not defined META_SRC if exist "%~dp0metadata\" for %%I in ("%~dp0metadata") do set "META_SRC=%%~fI"

REM An earlier run left a whole copy of this very script (restore.bat is
REM copied last): run that, with the metadata, catalog copy and pack
REM cache it has.  fc /b compares the bytes.
if not exist "%TOOLS%\recovery\scripts\restore.bat" goto :tools_fresh
if not exist "%TOOLS%\recovery\bin\%ARCH%\lcsas-restore.exe" goto :tools_fresh
fc /b "%~f0" "%TOOLS%\recovery\scripts\restore.bat" >nul 2>nul <nul
if errorlevel 1 goto :tools_fresh
REM ...and only when it was copied from this very META disc (archive.txt,
REM see :archive_id).  A folder left by a stopped restore of another
REM archive, or from an older META disc, holds that disc's sets, catalog
REM copy and merged-from.txt, whose labels repeat from one archive to the
REM next: it is replaced.
call :archive_id
set "OLD_ARCHIVE="
if exist "%TOOLS%\archive.txt" for /f "usebackq delims=" %%A in ("%TOOLS%\archive.txt") do if not defined OLD_ARCHIVE set "OLD_ARCHIVE=%%A"
if not "!OLD_ARCHIVE!"=="!ARCHIVE_ID!" goto :tools_fresh
echo [lcsas-restore] using the recovery files already copied to !TOOLS!
REM A backup set on this META disc that the earlier copy lacks goes in
REM too (#605); the sets already there keep what the earlier run read.
if defined META_SRC for /f "delims=" %%T in ('dir /ad /b "%META_SRC%" 2^>nul') do (
    if not exist "!TOOLS!\metadata\%%T\" echo                   metadata\%%T
    if not exist "!TOOLS!\metadata\%%T\" xcopy /e /i /q /y "%META_SRC%\%%T" "!TOOLS!\metadata\%%T" >nul 2>nul <nul
)
call :copy_retired
goto :relaunch

:tools_fresh
REM Otherwise remove what an earlier copy left there -- one from another
REM version, or one cut short -- by name, as LCSAS_TOOLS_DIR may hold
REM other files, and copy afresh.  Its pack cache stays only when its
REM tier-1 program is the very same as this disc's: the cache is that
REM program's.
if not exist "%TOOLS%\pack-cache\" goto :tools_cleared
set "KEEP_CACHE="
if defined SRC_ROOT if exist "%TOOLS%\recovery\bin\%ARCH%\lcsas-restore.exe" (
    fc /b "!SRC_ROOT!\bin\%ARCH%\lcsas-restore.exe" "%TOOLS%\recovery\bin\%ARCH%\lcsas-restore.exe" >nul 2>nul <nul
    if not errorlevel 1 set "KEEP_CACHE=1"
)
if not defined KEEP_CACHE rmdir /s /q "%TOOLS%\pack-cache" 2>nul
:tools_cleared
REM Tier 2's folder by name, its junction first (:t2_clear), never with
REM rmdir /s.
call :t2_clear "%TOOLS%"
call :t2_clear "%TOOLS%\in-place"
if exist "%TOOLS%\recovery\" rmdir /s /q "%TOOLS%\recovery" 2>nul
if exist "%TOOLS%\metadata\" rmdir /s /q "%TOOLS%\metadata" 2>nul
if exist "%TOOLS%\metadata-new\" rmdir /s /q "%TOOLS%\metadata-new" 2>nul
del /f /q "%TOOLS%\catalog.db" "%TOOLS%\resume.cfg" "%TOOLS%\Resume LCSAS restore.bat" "%TOOLS%\merged-from.txt" "%TOOLS%\retired-from-disc.txt" "%TOOLS%\archive.txt" >nul 2>nul

REM .lcsas-tools first: the folder is the restore's own from now on.
call :claim_tools "%TOOLS%"
mkdir "%TOOLS%\recovery\scripts" 2>nul
mkdir "%TOOLS%\recovery\bin\%ARCH%" 2>nul
mkdir "%TOOLS%\recovery\docs" 2>nul
if not exist "%TOOLS%\recovery\bin\%ARCH%\" (
    echo [lcsas-restore] cannot create !TOOLS! -- staying on disc.
    echo                 Do not eject this disc until the restore has finished.
    call :say_stay_why
    set "STAYING_ON_DISC=1"
    goto :after_relocate
)

REM Only what a restore on this computer runs (#612): the three programs
REM in bin\<arch>\ and rustic-static.exe (tier 2); this computer's
REM guide; the backup sets' metadata.  Up to rc5 this was the whole bin
REM tree, 744 MB for six kinds of computer, with nothing on screen.
REM rustic-static.exe went only when a backup set here held its own
REM data\; since rc16 tier 2 may also read a set from the pack cache or
REM a data disc (#1231), which the META disc cannot know of, so it goes
REM whenever it is on the disc.  It goes through :copy_spare, not
REM :copy_one: the restore can do without it, so a copy of it that
REM fails (antivirus may hold a program it does not know) is deleted and
REM leaves the copy as a whole good.
REM Every program that needs no input reads from <nul (xcopy, attrib,
REM fc, reg, lcsas-shares, --list-snapshots): on real Windows xcopy
REM and attrib read the script's own input, so with answers piped in
REM (windows-e2e, a test rig) they swallowed every answer left.  Wine's
REM do not, so only CI showed it.
REM copy and xcopy, not robocopy: wine runs them too (its robocopy exits
REM 16 on these flags), so the local tests check the copy.  restore.bat
REM is copied last, so a copy cut short is never taken for a whole one.
set "COPY_BAD="
echo [lcsas-restore] copying the restore programs for this computer to
echo                 !TOOLS!
echo                 so that the META disc can come out of the drive:
for %%F in (lcsas-restore.exe lcsas-shares.exe lcsas-ecc.exe) do call :copy_one "bin\%ARCH%\%%F"
call :copy_spare "bin\%ARCH%\rustic-static.exe"
call :copy_one "docs\RESTORE_WINDOWS.txt"
if defined META_SRC for /f "delims=" %%T in ('dir /ad /b "%META_SRC%" 2^>nul') do (
    echo                   metadata\%%T
    mkdir "!TOOLS!\metadata\%%T" 2>nul
    xcopy /e /i /q /y "%META_SRC%\%%T" "!TOOLS!\metadata\%%T" >nul 2>nul <nul
    if errorlevel 4 set "COPY_BAD=1"
)
call :copy_retired
if defined SRC_ROOT if exist "!SRC_ROOT!\catalog.db" copy /Y "!SRC_ROOT!\catalog.db" "!TOOLS!\catalog.db" >nul 2>nul
call :archive_id
if not defined ARCHIVE_ID goto :archive_saved
(2>nul > "%TOOLS%\archive.txt" echo !ARCHIVE_ID!) 2>nul
:archive_saved
echo                   recovery\scripts\restore.bat
copy /Y "%~f0" "%TOOLS%\recovery\scripts\restore.bat" >nul 2>nul
if errorlevel 1 set "COPY_BAD=1"

REM A copy with no programs in it, or one cut short, could only fail.
REM Stay on the disc instead: the restore still works, but the disc
REM cannot be ejected until it has finished.  The copy goes, so the
REM next run does not take it for a whole one.
dir /b "%TOOLS%\recovery\bin\%ARCH%\*.exe" >nul 2>nul
if errorlevel 1 set "COPY_BAD=1"
if defined COPY_BAD (
    echo [lcsas-restore] could not copy the recovery programs to !TOOLS! -- staying on disc.
    echo                 Do not eject this disc until the restore has finished.
    call :say_stay_why
    rmdir /s /q "!TOOLS!\recovery" 2>nul
    set "STAYING_ON_DISC=1"
    goto :after_relocate
)

echo [lcsas-restore] copied recovery files to !TOOLS!
echo [lcsas-restore] The META disc can come out of the drive now.

REM Re-launch the copy in the tools folder, and end THIS one first.
REM While a batch file is running, cmd goes back to it when a `call`
REM returns -- even with `exit /b` on the same line -- and by then the
REM heir has ejected the disc it is on: "The system cannot find the path
REM specified." and exit 1 after a good restore (#532).  `(goto) 2>nul`
REM ends this batch at once; the rest of the line, already read and
REM %%-expanded, still runs in the caller's context, and the exit code
REM is the copy's.  Ending the batch also undoes setlocal, which puts
REM the cwd back on the disc (blocking Explorer's Eject), so cd off it
REM here, and set LCSAS_RELOCATED (the disc's drive letter, e.g. "E:\")
REM here too, with LCSAS_PASSWORD_FILE_ARG (the full path of the file given with
REM --password-file, or nothing).  Measured on windows-latest with every other placement of
REM the exit.
REM
REM When the copy returns, the tools folder goes only if the restore
REM finished: the copy then leaves .done in it (a running batch file
REM cannot delete its own folder), and only if it is the restore's own
REM (.lcsas-tools, see "The tools folder" above).  A folder that is
REM still there after rmdir (Windows had a file in it open: a virus
REM scanner reading the program that just ran) is removed again after
REM two seconds (ping).  A restore that
REM stopped keeps the folder, for "Resume LCSAS restore.bat" (#609).  A
REM command after the `call` replaces its exit code (a trailing `set`
REM turned 7 into 0), so keep the code in LCSAS_RC first and end with
REM `cmd /c exit` to hand it back.  `call` expands %%ERRORLEVEL%% after
REM the copy has returned; the child cmd expands %%LCSAS_RC%%.  Not
REM `exit`, which would close the prompt window of an heir who started
REM this from one.
REM
REM wine's cmd does not end a batch at (goto): it prints "Argument
REM missing", skips the rest of the line and goes on with the next one,
REM so under wine the run carries on from the disc, not relocated.  The
REM wine tests check the copy that way; windows-e2e runs this line.
:relaunch
(goto) 2>nul & cd /d %SystemDrive%\ & set "LCSAS_RELOCATED=%~d0\" & set "LCSAS_PASSWORD_FILE_ARG=%PWFILE_ARG%" & call "%TOOLS%\recovery\scripts\restore.bat" %* & call set "LCSAS_RC=%%ERRORLEVEL%%" & (if exist "%TOOLS%\.done" if exist "%TOOLS%\.lcsas-tools" (rmdir /s /q "%TOOLS%"&if exist "%TOOLS%\" (ping -n 3 127.0.0.1 >nul&rmdir /s /q "%TOOLS%"))) 2>nul & cmd /c exit %%LCSAS_RC%%

:after_relocate
REM ----- Auto-discover recovery root from this script's path --------
set "SCRIPT_DIR=%~dp0"
set "RECOVERY="
if exist "%SCRIPT_DIR%..\bin" set "RECOVERY=%SCRIPT_DIR%.."
if exist "%SCRIPT_DIR%recovery\bin" set "RECOVERY=%SCRIPT_DIR%recovery"
if "%RECOVERY%"=="" set "RECOVERY=%SCRIPT_DIR%"

REM Normalise (remove trailing backslash).
if "%RECOVERY:~-1%"=="\" set "RECOVERY=%RECOVERY:~0,-1%"

REM ----- --check-disc: scratched-disc repair path [FMT-01] ----------
REM The Windows equivalent of restore.sh --check-disc.  Runs the bundled
REM in-house RS03 ECC tool (lcsas-ecc.exe) on a disc image to check it and,
REM on damage, offer/perform an in-place repair using the burned parity.
REM No externally installed dvdisaster is required.  Usage:
REM     restore.bat --check-disc C:\path\to\disc.iso
REM Labels, not ( ) blocks: real cmd may lose an exit code given inside
REM one (#384, #1227; see the exit 77 note at tier 1).
if /i not "%~1"=="--check-disc" goto :check_disc_done
set "CHECK_IMG=%~2"
if "!CHECK_IMG!"=="" goto :check_disc_no_arg
if not exist "!CHECK_IMG!" goto :check_disc_no_image
REM #1190: a drive letter or a folder is not an image file.
if exist "!CHECK_IMG!\*" goto :check_disc_folder
set "ECC_BIN=%RECOVERY%\bin\%ARCH%\lcsas-ecc.exe"
if not exist "!ECC_BIN!" goto :check_disc_no_tool
echo [check-disc] scanning !CHECK_IMG! for damage with !ECC_BIN!
"!ECC_BIN!" verify "!CHECK_IMG!"
set "VRC=!ERRORLEVEL!"
if !VRC! equ 0 goto :check_disc_intact
REM lcsas-ecc.exe's 2 (no RS03 ECC data it can use, #1139) is this
REM script's 5: its own 2 is a usage error (#887).
if !VRC! equ 2 goto :check_disc_no_ecc
if not !VRC! equ 1 goto :check_disc_unread
echo [check-disc] DAMAGE DETECTED in !CHECK_IMG!.
if /i "%LCSAS_CHECK_DISC_AUTOFIX%"=="1" goto :check_disc_fix
set "FIX_ANS="
set /p "FIX_ANS=Repair it now using the burned ECC parity? [y/N]: "
if /i "!FIX_ANS!"=="y" goto :check_disc_fix
if /i "!FIX_ANS!"=="yes" goto :check_disc_fix
echo [check-disc] left unrepaired at your request.
pause
exit /b 1
:check_disc_fix
echo [check-disc] repairing in place with !ECC_BIN! ...
REM #1219: silence for hours looked like a hang.
echo [check-disc] For a full disc this can take hours.  You may stop it: the image
echo [check-disc] is then as it was, and !CHECK_IMG!.part can be deleted.
"!ECC_BIN!" fix "!CHECK_IMG!"
set "FRC=!ERRORLEVEL!"
if !FRC! equ 0 goto :check_disc_fixed
if !FRC! equ 1 goto :check_disc_part_fixed
echo [check-disc] repair failed ^(exit !FRC!^).
pause
exit /b 3
:check_disc_fixed
echo [check-disc] repair succeeded; !CHECK_IMG! is now intact.
pause
exit /b 0
:check_disc_part_fixed
REM #1188: lcsas-ecc.exe wrote every position it could repair and
REM check against the CRCs into the image, perhaps none, left the rest
REM as they were, and said above how many sectors.  The words are
REM restore.sh's, but for the section.
echo [check-disc] some of the damage is more than the ECC parity can repair,
echo [check-disc] or cannot be checked: those sectors are uncorrectable.
echo [check-disc] lcsas-ecc repaired in !CHECK_IMG! what it could repair and check,
echo [check-disc] and left the rest as it was; it said above how many sectors, if any.
echo [check-disc] Use another disc with the same label.  Without one, mount the
echo [check-disc] image and restore what can be read from it: what cannot be read
echo [check-disc] is listed in RESTORE_FAILURES.txt. See RESTORE_WINDOWS.txt, PHYSICAL DISC PROBLEMS.
pause
exit /b 1
:check_disc_intact
echo [check-disc] no damage found; disc image is intact.
pause
exit /b 0
:check_disc_unread
echo [check-disc] could not read the image ^(exit !VRC!^).
pause
exit /b 3
:check_disc_no_arg
echo ERROR: --check-disc requires an IMAGE argument.
pause
exit /b 3
:check_disc_no_image
echo ERROR: --check-disc: image not found: !CHECK_IMG!
pause
exit /b 3
:check_disc_folder
echo ERROR: --check-disc: !CHECK_IMG! is a drive or a folder, not an image file of the disc.
echo Make an image file of the disc first, on a disk with free space of twice the
echo disc's size: see RESTORE_WINDOWS.txt, PHYSICAL DISC PROBLEMS.
pause
exit /b 3
:check_disc_no_tool
echo ERROR: no lcsas-ecc.exe under !RECOVERY!\bin\%ARCH%\ --
echo this META disc cannot repair discs.  Try the newest META disc.
pause
exit /b 3
:check_disc_done

REM ----- A run that does not relocate (#609) ---------------------------
REM Run from a copy that can be written to (a META disc copied to a USB
REM stick or a folder, or LCSAS_NO_RELOCATE=1), or from the disc after a
REM copy that failed, the script keeps its pack cache, its catalog copy
REM and the metadata it merges in TOOLS\in-place, never in TOOLS itself:
REM TOOLS may hold a restore that stopped, which "Resume LCSAS
REM restore.bat" carries on, and that must stay as it is.  TOOLS_TOP is
REM the tools folder.  :use_tools makes both the first time they are
REM needed.
set "TOOLS_TOP=%TOOLS%"
if not defined LCSAS_RELOCATED set "TOOLS=%TOOLS%\in-place"
REM A tier-2 folder an earlier run left (closed while tier 2 ran): its
REM junction goes now, before anything could delete through it.
call :t2_clear "%TOOLS_TOP%"
call :t2_clear "%TOOLS_TOP%\in-place"

REM ----- The newest data disc (#605) ---------------------------------
REM Each backup set's index and snapshots on the META disc are as old as
REM the META disc: a backup made after it was burned is not in them, and
REM a backup set added since is not there at all.  Every data disc has
REM them too, as of its own burn, so the newest data disc has the newest.
REM Up to rc5 the META disc's copy won, and with one drive no data disc
REM is in at the start, so "latest" meant the latest when the META disc
REM was burned.
REM
REM So, run from a META disc (or its copy in the tools folder), the script
REM first asks for the highest-numbered data disc (owner, rc14 Q7a).
REM "Highest" comes from the label in the disc's VOLUME_INFO.txt (or
REM volume_info.json), never from the drive's own name: Windows cuts
REM that to 16 characters, LCSAS_CD700_2026 for every CD of a year.
REM - No data disc in any drive: put it in (:newest_ask).
REM - A labelled data disc in (rc14 Q10, :newest_in): its label is shown,
REM   and ENTER with it still in keeps it.  A disc put in that is not
REM   lower-numbered than every disc shown so far is taken.  A lower-
REM   numbered one is said, and the question is asked again about it
REM   (ENTER then keeps it).  The third ENTER goes on with the disc that
REM   is in.  cmd cannot tell an empty answer from the end of its input,
REM   so with no input the first empty answer keeps the disc that is in,
REM   as before rc14.  Up to rc13 the newest of the discs in was taken
REM   with no question.
REM - No labelled data disc in, but one with no label: the box below, as
REM   for none (it is said at the first ENTER), so the steps to take the
REM   META disc out are shown.  Run from the META disc itself (the copy
REM   failed), :newest_in: said, and the highest-numbered data disc asked
REM   for, as restore.sh does.  Owner, 2026-12-14 (#1229): it was not
REM   asked, and the restore went on with the copies on the META disc.
REM Then the tools folder's metadata\ gets, for each backup set on that
REM disc, its snapshots\ and index\ from that disc ONLY, keys\ from both,
REM and its LCSAS_BACKUP_SET.txt; a set only on the META disc keeps the
REM META copy (C2).
REM Never a union of index\ or snapshots\: the META copy can be newer
REM than any disc at hand, and an index entry for a pack pruned since
REM would make tier 1 pick between two at random.  The catalog copy is
REM taken from that disc too (see the catalog below).
REM
REM Not when carrying on a stopped restore: that must go on with the very
REM same snapshot.  Not when the script runs from the META disc itself
REM (the copy failed): that disc cannot come out, so with no data disc in
REM nothing is asked; a data disc in another drive is asked about.
REM LCSAS_NEWEST_DISC_PROMPT=0 asks nothing (the discs in are used).
REM
REM #1313: an archive can keep its discs at two locations, and label
REM numbers run across both.  A disc lists only the backups its own
REM location's discs hold in full, so the highest-numbered disc can be
REM one of a location that is behind: it lists an older backup than the
REM other location's highest-numbered disc, or none.  Both questions say
REM so in one sentence (:say_two_locations) and point at
REM RESTORE_WINDOWS.txt; a disc that lists no backup of the chosen set is
REM asked about after the set menu (:empty_list).
for %%I in ("%RECOVERY%\..") do set "DISC_ROOT=%%~fI"
set "DISC_ROOT_S=%DISC_ROOT%"
if not "%DISC_ROOT_S:~-1%"=="\" set "DISC_ROOT_S=%DISC_ROOT_S%\"
REM T1_HERE: lcsas-restore.exe is here and starts (:t1_check, #1219).
call :t1_check
if defined RESUME goto :newest_done
REM A META disc: relocated from one, or (C2) no label in VOLUME_INFO.txt
REM and recovery\scripts\restore.bat at the root.
set "META_HERE="
set "ND_FRESH="
if defined LCSAS_RELOCATED set "META_HERE=1"
if defined META_HERE goto :meta_known
if not exist "%DISC_ROOT_S%recovery\scripts\restore.bat" goto :newest_done
call :read_label "%DISC_ROOT_S%"
if defined RL_LABEL goto :newest_done
:meta_known
call :find_newest
if defined NEWEST_ROOT goto :newest_in
if defined STAYING_ON_DISC if defined DATA_SEEN goto :newest_in
if "%LCSAS_NEWEST_DISC_PROMPT%"=="0" goto :newest_done
REM With no program here that can read a data disc (#631, #1274), the
REM reader is not asked to swap discs first; the banner below says what
REM is wrong.  Two can: lcsas-restore.exe, and since rc16 rustic-static.exe
REM (tier 2), which restores a set whose packs are all on one data disc
REM in a drive (:t2_place, #1231).  restore.bat runs no tier 2b or 3, so
REM these two files are its a_tier_is_here (restore.sh).  They are the
REM files :t2_place and the banner look for: keep the three in step.
REM A lcsas-restore.exe that does not start counts as none (T1_HERE).
REM With a labelled data disc in (or any, staying on the disc),
REM :newest_in asks only with lcsas-restore.exe.
if not defined T1_HERE if not exist "%RECOVERY%\bin\%ARCH%\rustic-static.exe" goto :newest_done
REM --list-snapshots: only lcsas-restore.exe lists them (the banner
REM stops such a run with 64 without it), so rustic-static.exe alone
REM is no reason to swap discs either.
if defined LIST_SNAPSHOTS if not defined T1_HERE goto :newest_done
if defined STAYING_ON_DISC goto :newest_done
echo.
REM #1227: not relocated, this script runs from a copy of the META disc in
REM a folder or on a USB stick, so there is no META disc to take out; or
REM LCSAS_NO_RELOCATE=1 keeps it on the disc, which cmd then reads all
REM along, so it must stay in.  restore.sh's words for both.
if not defined LCSAS_RELOCATED goto :newest_box_copy
echo  Take the META disc out and put in your NEWEST data disc: the
echo  highest-numbered one you have.  It knows every backup set.  File
echo  Explorer shows only the first 16 characters of the label; the full
echo  label is printed on the disc.
goto :newest_box_said
:newest_box_copy
echo  Put your NEWEST data disc in the drive: the highest-numbered one
echo  you have.  It knows every backup set.  File Explorer shows only the
echo  first 16 characters of the label; the full label is printed on the
echo  disc.
:newest_box_said
call :say_two_locations
set "ND_TRIES=0"
:newest_ask
echo.
echo  Press ENTER when it is in; S then ENTER to skip ^(use the copies
echo  on the META disc^); Q then ENTER to quit.
set "ND_ANS="
set /p "ND_ANS=Newest data disc: "
if /i "!ND_ANS!"=="q" goto :newest_quit
if /i "!ND_ANS!"=="s" goto :newest_skip
call :find_newest
REM #1053: a disc put into an empty drive is taken: said below.
if defined NEWEST_ROOT set "ND_FRESH=1"
if defined NEWEST_ROOT goto :newest_found
set /a ND_TRIES+=1
if defined DATA_SEEN goto :newest_unlabelled
if not defined FOREIGN_ROOT goto :newest_none
REM #952: a disc of another archive is refused.
call :say_foreign "!FOREIGN_ROOT!"
goto :newest_again
:newest_none
echo  No data disc is in a drive yet.  Wait until File Explorer shows
echo  it, then press ENTER again.
goto :newest_again
:newest_unlabelled
echo  The disc that is in has no LCSAS label in its VOLUME_INFO.txt, so
echo  it is not a data disc of this archive.  Put in the newest data
echo  disc, the one whose label is printed on it.
:newest_again
REM An empty answer and the end of the input look the same to cmd: after
REM five tries the restore goes on with the copies on the META disc, so
REM a run whose input has ended does not ask for ever.
if %ND_TRIES% lss 5 goto :newest_ask
echo  Going on with the copies on the META disc.
REM #1317: as S does, so that the line is true in a run again.  This
REM ending is not the reader's choice, as S is, and the META disc's copy
REM can be older than the list a data disc gave: said, with the sentence
REM of the older-disc question's S line.  Not when the META disc was out
REM of the drive and the copies read from a data disc stayed (UM_OUT;
REM :use_meta_copies said so).  restore.sh says the same.
call :use_meta_copies
if not defined UM_OUT echo  Those copies may lack the latest backups.
if not defined UM_OUT echo  The META disc's copy may name a backup that is on no disc.
goto :newest_done
:newest_skip
echo  Using the copies on the META disc.
call :use_meta_copies
goto :newest_done
:newest_in
REM A data disc is in (rc14 Q7a, Q10; see above).  With
REM LCSAS_NEWEST_DISC_PROMPT=0, or no lcsas-restore.exe: no question.
REM rustic-static.exe alone is not enough here (#1274): tier 2 reads a
REM set from one place and asks for no disc, so the disc that is in is
REM kept.  A higher-numbered disc put in for it might not hold the set,
REM where the disc in does.  restore.sh asks here with any tier.
REM One with no label is said, and the question asked (see above).
if "%LCSAS_NEWEST_DISC_PROMPT%"=="0" goto :newest_found
if not defined T1_HERE goto :newest_found
REM NI_LABEL: the disc the question names (nothing: none is in).  NI_HIGH,
REM NI_Y, NI_S: the highest-numbered disc shown so far (-1 when none has
REM a label: :find_newest sets them so).  NI_N: ENTERs.
set "NI_LABEL=!NEWEST_LABEL!"
set "NI_HIGH=!NEWEST_LABEL!"
set "NI_Y=%NEWEST_Y%"
set "NI_S=%NEWEST_S%"
set "NI_N=0"
REM Said once, before the question (#1313).
echo.
call :say_two_locations
if defined NEWEST_ROOT goto :newest_in_ask
echo.
goto :newest_in_unlabelled
:newest_in_ask
echo.
if not defined NI_LABEL goto :newest_in_empty
echo  The disc in the drive is !NI_LABEL!.
echo  Use the highest-numbered disc you have: it knows every backup set.
echo  If !NI_LABEL! is the highest, press ENTER.
echo  Otherwise put in the higher one, then press ENTER.
goto :newest_in_read
:newest_in_empty
echo  Put in the highest-numbered data disc you have, then press ENTER.
:newest_in_read
set "ND_ANS="
set /p "ND_ANS=Newest data disc: "
if /i "!ND_ANS!"=="q" goto :newest_quit
set /a NI_N+=1
call :find_newest
if not defined NEWEST_ROOT goto :newest_in_gone
if "!NEWEST_LABEL!"=="!NI_LABEL!" goto :newest_found
REM Not lower-numbered than the highest disc shown so far: taken.  One
REM test per line: wine's cmd cannot parse "if ... if".
if %NEWEST_Y% gtr %NI_Y% goto :newest_found
if %NEWEST_Y% lss %NI_Y% goto :newest_in_lower
if %NEWEST_S% geq %NI_S% goto :newest_found
:newest_in_lower
if %NI_N% geq 3 goto :newest_found
echo  !NEWEST_LABEL! is lower-numbered than !NI_HIGH!.
set "NI_LABEL=!NEWEST_LABEL!"
goto :newest_in_ask
:newest_in_gone
REM No labelled data disc in now.  The third ENTER goes on without one.
if %NI_N% geq 3 goto :newest_in_tired
set "NI_LABEL="
if defined DATA_SEEN goto :newest_in_unlabelled
if not defined FOREIGN_ROOT goto :newest_in_none
call :say_foreign "!FOREIGN_ROOT!"
goto :newest_in_ask
:newest_in_none
echo  No data disc is in a drive now.
goto :newest_in_ask
:newest_in_unlabelled
echo  The disc that is in has no LCSAS label in its VOLUME_INFO.txt, so
echo  it is not a data disc of this archive.
goto :newest_in_ask
:newest_in_tired
echo  No data disc after three tries: the restore goes on with the
echo  copies on the META disc, and asks for the discs it needs.
REM #1317: as S at the question for the newest data disc does, and
REM what those copies may lack (see :newest_again).
call :use_meta_copies
if not defined UM_OUT echo  Those copies may lack the latest backups.
if not defined UM_OUT echo  The META disc's copy may name a backup that is on no disc.
goto :newest_done
:newest_found
if not defined NEWEST_ROOT goto :newest_done
echo.
echo [lcsas-restore] newest data disc: !NEWEST_LABEL! in drive !NEWEST_ROOT:~0,2!
REM #1053: the disc cannot know whether higher-numbered discs exist,
REM and the script cannot either.  A disc put into an empty drive at the
REM question is said to be taken, as restore.sh does, so a person who
REM put in an older disc knows what that means.  (A disc already in was
REM named in the question, "If ... is the highest": not said then.)
if not defined ND_FRESH goto :newest_said
echo  A backup set added after !NEWEST_LABEL! was made may be
echo  missing: if you have a disc numbered higher than that one, quit
REM #1317: not when the reader was sent to this disc.  A correct estate
REM card says "Start with the highest-numbered disc kept at A" while B's
REM discs, which are behind, carry the higher numbers; and this script
REM sends the reader to the other location's disc when a disc leaves out
REM newer backups (:say_left_off).
echo  ^(Q then ENTER^) and start again with that disc in, unless the estate
echo  card or this restore told you to start with another location's disc.
:newest_said
set "OC_QUIT="
call :take_retired
call :merge_newest
if defined OC_QUIT goto :newest_quit
REM Another disc may have been put in at the older-disc question.
call :take_retired
:newest_done

REM ----- Find the restic repository ---------------------------------
REM A restic repository is any directory holding both keys\ and index\.  The
REM layout LCSAS burns puts each repository's metadata under
REM metadata\<repo>\ on EVERY disc (meta disc and data discs).  restore.bat is
REM surfaced at the disc root, so %RECOVERY% is <disc>\recovery and the
REM repository metadata is one level up at <disc>\metadata\<repo>\ and on any
REM other mounted disc at <drive>:\metadata\<repo>\.  This follows
REM restore.sh's candidate model (legacy direct layouts first, then the
REM metadata\ layout on this disc, then every other mounted disc).
REM In the tools folder, <disc> is TOOLS: its metadata\ is the copy.
REM Canonicalise DISC_ROOT (drop the trailing "\.." so later globs and
REM error text are clean, and so interpreters that choke on "..\" path
REM segments still enumerate metadata\).
for %%I in ("%RECOVERY%\..") do set "DISC_ROOT=%%~fI"
set "REPO="
set "NCAND=0"

REM add_candidate <path>: if <path>\keys and <path>\index both exist and
REM its repository name (last path component) is new, record it.
REM Implemented inline via the :add_cand label because CMD has no funcs.

REM -- Legacy direct layouts (cheap; keep first for old discs).
call :add_cand "%RECOVERY%\repo"
call :add_cand "%RECOVERY%"
REM -- The copy merged with the newest data disc, when this run made it in
REM    the tools folder without relocating (#605); relocated, it is
REM    %DISC_ROOT%\metadata already.  First, so it wins over the copy on
REM    the disc this script runs from.
if defined METADATA_SET_HERE call :scan_metadata "%TOOLS%\metadata"
REM -- Repository metadata on this disc (disc root and relocated RAM dir).
REM    `dir /ad /b` enumerates the repository subdirs; it is portable across
REM    CMD interpreters where `for /d` globbing is unreliable.
call :scan_metadata "%DISC_ROOT%\metadata"
call :scan_metadata "%RECOVERY%\metadata"
REM -- Repository metadata on every other mounted disc (data discs carry
REM    metadata\<repo>\ too).
REM    A disc of another archive is left out, and said so (#952).
for %%L in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do (
    call :scan_drive %%L
)

if !NCAND! gtr 0 goto :sets_found
echo ERROR: could not find an LCSAS backup set ^(a folder containing keys\ and index\^).
echo Looked in:
echo    !RECOVERY!\repo
echo    !RECOVERY!
echo    !DISC_ROOT!\metadata\^<name^>\
echo    D:\metadata\^<name^>\ .. Z:\metadata\^<name^>\
echo.
echo Insert the disc labelled LCSAS_META ^(or any LCSAS data disc^), wait
echo for it to appear in File Explorer, then run restore.bat again.
pause
exit /b 1
:sets_found

REM -- Select the repository.  (goto-based; labels must NOT live inside a
REM parenthesised block, so the multi-candidate prompt is its own loop.)
REM The menu shows each set's name from its LCSAS_BACKUP_SET.txt (#606): the
REM folders are named by an id, a UUID since `repo add`.  Only the
REM marker's name_cmd, which holds nothing cmd acts on (C1), and printed
REM with delayed expansion, so even a marker someone edited is printed,
REM never run.  A set with no marker shows its folder name.
REM LCSAS_BACKUP_SET picks a set by its id, its name_cmd or its name.  After a
REM good restore, "another backup set?" comes back here (ANOTHER_PASS).
REM See the :add_cand portability note re: %%NCAND%% / `call set`.
:choose_set
set "REPO="
set "SEL="
if not defined LCSAS_BACKUP_SET goto :menu
for /l %%I in (1,1,%NCAND%) do call :match_set %%I
if defined SEL goto :repo_selected
REM Not an id: a name_cmd or a name.  Two sets of the same name are both
REM refused, as restore.sh refuses them (#627 item 8): up to rc9 the
REM first one was restored, which may not be the one the reader meant.
set "SEL_N=0"
for /l %%I in (1,1,%NCAND%) do call :match_name %%I
if %SEL_N% gtr 1 goto :repo_ambiguous
if defined SEL goto :repo_selected
echo ERROR: LCSAS_BACKUP_SET=!LCSAS_BACKUP_SET! is not among the backup sets on this archive:
for /l %%I in (1,1,%NCAND%) do call :menu_line %%I
pause
exit /b 1
:repo_ambiguous
echo ERROR: more than one backup set is called !LCSAS_BACKUP_SET!.  Set LCSAS_BACKUP_SET
echo to the id of the one to restore, or leave it unset and choose by
echo number.  The ids and the names:
for /l %%I in (1,1,%NCAND%) do call :id_line %%I
pause
exit /b 1

:menu
if %NCAND% equ 1 (
    set "SEL=1"
    goto :repo_selected
)
echo.
echo This archive contains more than one backup set:
REM PICK_DEF = what ENTER takes: the first set not restored in this run
REM (:menu_line).  It was 1 always, so after set 1 was restored the menu
REM offered that same set again (#476).
set "PICK_DEF="
for /l %%I in (1,1,%NCAND%) do call :menu_line %%I
if not defined PICK_DEF set "PICK_DEF=1"
echo.
echo Type the number of the one to restore, or Q then ENTER to quit.
:pick_repo
set "REPO_PICK="
set /p "REPO_PICK=Which one do you want to restore? [%PICK_DEF%]: "
REM Spaces around the number, and "1)" or "1.", are taken (#966).
if defined REPO_PICK set "REPO_PICK=!REPO_PICK: =!"
if defined REPO_PICK if "!REPO_PICK:~-1!"==")" set "REPO_PICK=!REPO_PICK:~0,-1!"
if defined REPO_PICK if "!REPO_PICK:~-1!"=="." set "REPO_PICK=!REPO_PICK:~0,-1!"
if "!REPO_PICK!"=="" set "REPO_PICK=%PICK_DEF%"
if /i "!REPO_PICK!"=="q" goto :menu_quit
set "SEL="
for /l %%I in (1,1,%NCAND%) do (
    if "!REPO_PICK!"=="%%I" set "SEL=%%I"
)
if not defined SEL (
    echo Please enter a number between 1 and %NCAND%, or Q to quit.
    goto :pick_repo
)

goto :repo_selected

:menu_quit
REM After a set was restored, Q here means "no more": the run has done
REM all the reader chose (exit 0, C5).  Before any, nothing was restored.
if defined ANOTHER_PASS goto :all_done
echo Stopped; nothing was restored.
pause
exit /b 65

:menu_line
REM %~1 = a candidate's number.  Delayed expansion prints the text as it
REM is: nothing in it is run.  A set restored in this run is marked
REM (#1008), as restore.sh marks it: RESTORED_LIST holds its id.  The
REM first one not marked is PICK_DEF, the menu's default.
set "ML_ID=!CAND_NAME_%~1!"
set "ML_MARK="
set "_T=!RESTORED_LIST: %ML_ID% =!"
if not "!_T!"=="!RESTORED_LIST!" set "ML_MARK= (already restored)"
if not defined ML_MARK if not defined PICK_DEF set "PICK_DEF=%~1"
echo    [%~1] !CAND_LABEL_%~1!!ML_MARK!
goto :eof

:id_line
REM %~1 = a candidate's number: its id, then its line in the menu.
echo    !CAND_NAME_%~1!  !CAND_LABEL_%~1!
goto :eof

:match_set
REM %~1 = a candidate's number.  SEL = it when LCSAS_BACKUP_SET is its folder
REM name (the id), case-blind.  Ids are unique.
if defined SEL goto :eof
if /i "!CAND_NAME_%~1!"=="!LCSAS_BACKUP_SET!" set "SEL=%~1"
goto :eof

:match_name
REM %~1 = a candidate's number.  When LCSAS_BACKUP_SET is its name_cmd or the
REM name= line of its marker (case-blind), SEL = it and SEL_N counts it;
REM tried only when no id matched.  The name= line may hold any
REM character, "!" and "^" too, so it is compared with delayed expansion
REM off, straight from the file.  cmd reads the file in the console's
REM code page, so a name with letters outside A-Z may not match: use the
REM id or the name in the menu then.
if defined CAND_NC_%~1 if /i "!CAND_NC_%~1!"=="!LCSAS_BACKUP_SET!" goto :match_hit
if not defined CAND_MK_%~1 goto :eof
set "MN_FILE=!CAND_%~1!\LCSAS_BACKUP_SET.txt"
setlocal disabledelayedexpansion
set "MN_HIT="
REM (Brackets, not `if ... if /i ...` on one line: wine cannot parse a
REM second `if /i` after a compare.)
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%MN_FILE%") do (
    if "%%A"=="name" (
        if /i "%%B"=="%LCSAS_BACKUP_SET%" set "MN_HIT=1"
    )
)
endlocal & set "MN_HIT=%MN_HIT%"
if not defined MN_HIT goto :eof
:match_hit
set "SEL=%~1"
set /a SEL_N+=1
goto :eof

:add_cand
REM %~1 = candidate dir.  Validity: keys\ and index\ both present.
REM De-dup by repository name (last path component); first hit wins so the
REM copy merged with the newest data disc, scanned first, is preferred.
REM
REM Portability note: the for-range uses %%NCAND%% (plain expansion, set
REM before the loop) and dereferences CAND_NAME_<n> via `call set`.  Both
REM avoid the `!VAR!`-in-for-range and `!CAND_%%I!`-nested-deref forms,
REM which real CMD honours but wine's cmd does NOT (the documented
REM delayed-expansion divergence) -- this keeps the same code working
REM under the wine smoke and the real-Windows e2e gate.
if not exist "%~1\keys" goto :eof
if not exist "%~1\index" goto :eof
set "_CN=%~nx1"
for /l %%I in (1,1,%NCAND%) do (
    call set "_EXIST=%%CAND_NAME_%%I%%"
    if /i "!_EXIST!"=="!_CN!" goto :eof
)
set /a NCAND+=1
call set "CAND_%%NCAND%%=%~f1"
call set "CAND_NAME_%%NCAND%%=!_CN!"
REM The set's marker (C1): CAND_MK_<n> = its id when it has a marker,
REM CAND_NC_<n> = its name_cmd (empty without a marker), CAND_K_<n>/CAND_N_<n> = its split, CAND_SID_<n> = the Split
REM ID on its cards, CAND_LABEL_<n> = its line in the menu.
call :read_marker "%~f1"
set "CAND_MK_%NCAND%=!MK_ID!"
set "CAND_NC_%NCAND%=!MK_NC!"
set "CAND_K_%NCAND%=!MK_K!"
set "CAND_N_%NCAND%=!MK_N!"
set "CAND_SID_%NCAND%=!MK_SID!"
REM CAND_ONE_<n>: its marker says split=none, one password.
set "CAND_ONE_%NCAND%=!MK_ONE!"
set "_LB=!MK_NC!"
if not defined _LB set "_LB=!_CN!"
if defined MK_K set "_LB=!_LB! (password split: any !MK_K! of !MK_N! share cards)"
set "CAND_LABEL_%NCAND%=!_LB!"
goto :eof

:read_marker
REM %~1 = a backup set's folder.  Reads its LCSAS_BACKUP_SET.txt (C1), and
REM only when its id= is the folder's name: MK_NC = name_cmd, when every
REM character of it is one C1 allows (else the folder name is shown),
REM MK_K and MK_N = the split's K and N when split=K-of-N, MK_SID = the
REM Split ID.  The marker is a hint: lcsas-shares checks the shares.
REM The name= line, which may hold any character, never reaches a for
REM body here: eol=n skips the lines that start with "n" (name= and
REM name_cmd=), and name_cmd= is fetched alone with findstr.  Real cmd
REM puts a for variable's text in after it has parsed the command, but
REM wine puts it in before, so a name with & or | in it would be run
REM there.  (The "#" lines have no "=": they set nothing.)
REM #1317: MK_LO and MK_LOD = left_off= and left_off_newest=, as they
REM are in the file: :read_left_off checks them.  (No key may start with
REM "n": eol=n would skip its line.)
for %%K in (ID NC SPLIT SID K N ONE LO LOD) do set "MK_%%K="
if not exist "%~1\LCSAS_BACKUP_SET.txt" goto :eof
for /f "usebackq eol=n tokens=1,* delims==" %%A in ("%~1\LCSAS_BACKUP_SET.txt") do (
    if "%%A"=="id" set "MK_ID=%%B"
    if "%%A"=="split" set "MK_SPLIT=%%B"
    if "%%A"=="split_id" set "MK_SID=%%B"
    if "%%A"=="left_off" set "MK_LO=%%B"
    if "%%A"=="left_off_newest" set "MK_LOD=%%B"
)
for /f "tokens=1,* delims==" %%A in ('findstr /c:"name_cmd=" "%~1\LCSAS_BACKUP_SET.txt" 2^>nul') do if "%%A"=="name_cmd" set "MK_NC=%%B"
if not "!MK_ID!"=="%~nx1" (
    for %%K in (ID NC SPLIT SID LO LOD) do set "MK_%%K="
    goto :eof
)
REM Any other character leaves a token.  Spaces are taken out first, and
REM the value is read with %%...%% on a line of its own: wine's for /f
REM splits a "!VAR!" before it expands it, and stops at a space inside
REM delims=.  (The leading x: for /f skips a line that starts with ";".)
REM A quote is made "#" first, with delayed expansion (which never reads
REM the text again): put in a line with %%...%% as it is, a quote would
REM end the quoted text there, and what follows it would run.  The marker
REM is a file on a disc, so the same goes for split= and split_id=.
if not defined MK_NC goto :marker_nc_read
set "_T=!MK_NC: =!"
set "_T=!_T:"=#!"
for /f "delims=abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._+,-" %%x in ("x%_T%") do set "MK_NC="
:marker_nc_read
if defined MK_SID set "MK_SID=!MK_SID:"=#!"
if not defined MK_SPLIT goto :marker_nosplit
set "_T=!MK_SPLIT:-of-= !"
set "_T=!_T:"=#!"
for /f "tokens=1,2" %%a in ("%_T%") do (
    set "MK_K=%%a"
    set "MK_N=%%b"
)
REM MK_ONE: split=none, one password (rc13 final review).  Compared with
REM %%...%%, once the quotes are gone: wine reads a "!VAR!" too early.
if /i "%_T%"=="none" set "MK_ONE=1"
call :to_number "%MK_K%" MK_K
call :to_number "%MK_N%" MK_N
if not defined MK_N set "MK_K="
if not defined MK_K goto :marker_nosplit
if %MK_K% lss 1 goto :marker_nosplit
if %MK_K% gtr %MK_N% goto :marker_nosplit
call :to_number "%MK_SID%" MK_SID_OK
if not defined MK_SID_OK set "MK_SID="
goto :eof
:marker_nosplit
set "MK_K="
set "MK_N="
set "MK_SID="
goto :eof

:scan_drive
REM %1 = a drive letter: its sets, unless it holds a disc of another
REM archive (#952), which is said once.
call :disc_foreign "%1:\"
if not defined DF_FOREIGN goto :scan_drive_ours
if defined FOREIGN_SAID_%1 goto :eof
set "FOREIGN_SAID_%1=1"
call :say_foreign "%1:\"
goto :eof
:scan_drive_ours
REM A disc that holds only retired sets (#992): where each is restored from.
if defined DF_ALLRET call :say_retired_disc "%1:\"
call :scan_metadata "%1:\metadata"
goto :eof

:scan_metadata
REM %~1 = a "...\metadata" dir.  Enumerate its immediate subdirs (one per
REM repository) and offer each as a candidate.  `dir /ad /b` is used instead
REM of `for /d` globbing because the latter is unreliable across CMD
REM interpreters (notably wine), whereas `dir /ad /b` lists bare names
REM consistently.  Absent dir -> dir errors -> nothing enumerated.
if not exist "%~1\" goto :eof
for /f "delims=" %%T in ('dir /ad /b "%~1" 2^>nul') do call :add_cand "%~1\%%T"
goto :eof

:repo_selected
set "REPO=!CAND_%SEL%!"
set "SET_ID=!CAND_NAME_%SEL%!"
set "SET_NAME=!CAND_NC_%SEL%!"
if not defined SET_NAME set "SET_NAME=!CAND_NAME_%SEL%!"
set "SPLIT_K=!CAND_K_%SEL%!"
set "SPLIT_N=!CAND_N_%SEL%!"
set "SPLIT_SID=!CAND_SID_%SEL%!"
set "SPLIT_NONE=!CAND_ONE_%SEL%!"
REM A data disc that lists no backup of this set (#1313) is asked about
REM here, before the folder, the password and the restore: :empty_list.
REM Q quits as at the set menu; no disc that lists one ends the run
REM with 1 (:empty_fail).
set "EL_QUIT="
set "EL_FAIL="
call :empty_list
if defined EL_QUIT goto :menu_quit
if defined EL_FAIL goto :empty_fail
REM OLDER_LABEL (#1002): the label of the older disc the reader chose
REM with O at the older-disc question, when this set is one of those the
REM question named and its newest backup is restored (a backup named
REM with --snapshot is the reader's own choice).  Chosen in this run:
REM OLDER_<id>.  Else, as restore.sh does (pre-tag review D2-2), from
REM the tools folder, when the set's copy there was read from that very
REM disc (:older_from_files): the next set of a resumed run, or a run
REM again from the META disc, says so too.  Last, a restore that
REM carries on takes it from resume.cfg.  A label read from a file is
REM checked as any (:label_ok).
set "OLDER_LABEL=!OLDER_%SET_ID%!"
if defined OLDER_LABEL goto :older_label_known
call :older_from_files
if defined OLDER_LABEL goto :older_label_known
if not defined RESUME goto :older_label_known
set "RL_LABEL=!RS_older!"
call :label_ok
set "OLDER_LABEL=!RL_LABEL!"
:older_label_known
if /i not "!SNAP!"=="latest" set "OLDER_LABEL="
REM A retired set (#992): where its newest files are (said once a run).
call :say_retired "!REPO!" "!SET_ID!"

REM ----- Ask for target directory -----------------------------------
REM Another backup set goes into a folder of its own by default, so its
REM files do not land among the last set's.
REM #1076: with a "!" in USERPROFILE, on %SystemDrive% (see the tools
REM folder above).  !DT_HOME!, not %USERPROFILE%: a "!" in that broke the
REM line's !SET_NAME! too.
set "DT_HOME=%USERPROFILE%\Documents"
if defined PROFILE_BANG set "DT_HOME=%SystemDrive%"
set "DEFAULT_TARGET=!DT_HOME!\restored"
if defined ANOTHER_PASS set "DEFAULT_TARGET=!DT_HOME!\restored-!SET_NAME!"
set "DT_HOME="
if defined ANOTHER_PASS if defined FOLDER_BASE call :default_from_base
echo.
echo ============================================================
echo                 LCSAS Restore (Windows)
echo ============================================================
echo.
echo Backup set:    !SET_NAME!
echo.
REM The QuickEdit note again, in short (#613): the relocated copy, which
REM the reader watches for the rest of the restore, does not print the
REM long one at the top.
echo Do not click inside this window: a click pauses the restore, and
echo the window title then starts with "Select".  Press Esc to go on.
echo.
REM ----- A disc that leaves out newer backups of the set (#1317) ----
REM A disc lists only the backups that the discs kept at its own
REM location hold in full (#1292).  While that location is behind, its
REM newest disc lists an older backup than the mirror held, and the
REM restore said "Restoring the backup of DATE, the newest on this disc."
REM and ended "Restore complete" with nothing more.  Since rc17 such a
REM disc says in the set's marker how many newer backups its list leaves
REM out and the date of the newest (FORMAT.txt, "backup set marker";
REM :read_left_off).  Said here, when the copy is taken, before the
REM folder and the password, with what to do; again in the closing
REM banner (:restore_done); and under the list of --list-snapshots.  The
REM tools folder's copy read from such a disc carries the marker, so the
REM next set and a restore that carries on say it too (that one without
REM the steps: it carries on with the same backup, and the closing lines
REM say what to do next).  Not for a backup named with --snapshot: the
REM reader chose it.  The words are restore.sh's.
REM Limit: a location that simply got no new discs has no disc that says
REM so; the estate card and the META disc's copy cover that.
set "LO_N="
set "LO_DATE="
set "LO_LABEL="
set "LO_NAME=!SET_NAME!"
if /i "!SNAP!"=="latest" call :read_left_off "!REPO!"
if defined LIST_SNAPSHOTS call :read_left_off "!REPO!"
if not defined LO_N goto :left_off_said
call :copy_disc_label
set "LO_LABEL=!EL_LABEL!"
if defined LIST_SNAPSHOTS goto :left_off_said
call :say_left_off
if defined RESUME goto :left_off_gap
echo  To restore the newest backup: quit ^(Q then ENTER at the next question^),
echo  take this disc out and run the restore again from the META disc.  When
echo  it asks for the newest data disc, put in the highest-numbered disc kept
echo  at the other location.  With no such disc, go on with this one.
:left_off_gap
echo.
:left_off_said
REM Tier 1's program missing, or there but not starting (:t1_check,
REM #1219: blocked by antivirus or Smart App Control, or a Windows that
REM cannot run it), for a backup set read from the discs (no
REM data\ in its folder): tier 2 cannot ask for discs, so nothing here
REM can restore the set (C5, #631).  Antivirus may have removed the
REM program; say so now, before the folder and the password, and stop.
REM Not inside the tier-1 step below: that runs only when the program
REM is there.  A set with its own data\ still goes on to tier 2, and so
REM since rc16 does a set whose packs are all in one place already, the
REM pack cache or one data disc in a drive (:t2_place, #1231).  Not
REM for --list-snapshots: only lcsas-restore.exe lists them, so that
REM stops here with 64 as before rc16.  T2_PLACE and T2_TRIED start
REM empty for each backup set: tier 2 below uses a place found here or
REM after tier 1, and :tier1_missing says whether tier 2 was tried.
call :t1_check
set "T2_PLACE="
set "T2_WHY="
set "T2_SPREAD="
set "T2_TRIED="
set "T2_RAN="
if defined T1_HERE goto :tier1_present
if exist "%REPO%\data\" goto :tier1_present
if defined LIST_SNAPSHOTS goto :tier1_missing
call :t2_place
if not defined T2_PLACE goto :tier1_missing
if defined T1_BAD echo lcsas-restore.exe does not start, so rustic-static.exe restores this
if not defined T1_BAD echo lcsas-restore.exe is missing, so rustic-static.exe restores this
echo backup set: every pack it needs is in !T2_PLACE!\data.
echo.
:tier1_present
REM --list-snapshots (#966): nothing is restored, so no folder is asked
REM for: straight to the password, then the list.
if defined LIST_SNAPSHOTS goto :pw_section
REM A restore that carries on goes into the folder it was going into.
if not defined RESUME goto :ask_target
set "TARGET=!RESUME_TARGET!"
echo Carrying on the restore into:
echo    !TARGET!
goto :target_chosen
REM Clear TARGET first: `set /p` keeps the old value when the answer is
REM empty, so a TARGET left in the caller's environment would silently
REM win over the default (#615).
:ask_target
set "TARGET="
REM --restore-folder DIR answers the question for the first set.  Taken
REM once: a folder that fails the checks below is asked for again.
if defined FOLDER_ARG goto :target_from_flag
echo Type a folder, or ENTER for the one in brackets; Q then ENTER quits.
set /p "TARGET=Restore to which folder? [%DEFAULT_TARGET%]: "
REM #1076: the "!" check comes first, before !TARGET! is used at all.
REM cmd keeps a "!" in the value of !TARGET!, but the wine on the CI
REM runner reads the value again and drops it.
call :has_bang TARGET
if defined HAS_BANG goto :target_bang
if /i "!TARGET!"=="q" goto :target_quit
goto :target_typed
:target_from_flag
set "TARGET=!FOLDER_ARG!"
set "FOLDER_ARG="
:target_typed
REM Drop any quotes typed around the folder, then any trailing backslash.
REM The programs get the folder as --restore-folder "<folder>", and a backslash
REM right before the closing quote escapes it: the program then reads the
REM rest of the line as part of the folder name (#615).
if defined TARGET set "TARGET=!TARGET:"=!"
REM #1076: a folder with a "!" in its name cannot be used: cmd takes the
REM mark out of every %TARGET% below, so the marker, the folder made and
REM tier 1 would use another folder than the one shown.  Asked again.
call :has_bang TARGET
if not defined HAS_BANG goto :target_no_bang
:target_bang
echo.
echo  !TARGET! has an exclamation mark in its name.  cmd takes that
echo  mark out of the folder names this script passes on, so the restore
echo  would go into another folder.  Choose a folder whose name has none.
echo.
goto :ask_target
:target_no_bang
:strip_target
if defined TARGET if "!TARGET:~-1!"=="\" (
    set "TARGET=!TARGET:~0,-1!"
    goto :strip_target
)
if not defined TARGET set "TARGET=%DEFAULT_TARGET%"
REM A whole drive, such as E:\ (E: by now), is refused and the question
REM asked again.  Tier 1 makes the folder, and each folder inside it,
REM with mkdir and accepts only "already exists".  For the top of a
REM drive Windows answers "access denied", so the restore would stop the
REM same way on every run (#615).  Drop this check once tier 1 accepts a
REM folder that is already there.
if "!TARGET:~-1!"==":" (
    echo.
    echo  !TARGET!\ is a whole drive, not a folder.  Choose a folder on
    echo  it instead, for example !TARGET!\restored
    echo.
    goto :ask_target
)
REM A folder without its drive (restored, or \restored) would be made
REM wherever cmd happens to be: C:\ after the relaunch.  Ask for the
REM whole path.  \\server\share\folder is a whole path too.
if "!TARGET:~1,1!"==":" goto :target_chosen
if "!TARGET:~0,2!"=="\\" goto :target_chosen
echo.
echo  !TARGET! is not a whole path.  Type the folder with its drive,
echo  for example C:\restored
echo.
goto :ask_target
:target_chosen
REM #1321: rustic-static.exe (tier 2) writes straight into the folder.
REM On a damaged pack it can leave a file with holes under its name, with
REM the right size and date, and tier 1 keeps such a file unread.  So the
REM note tier 2 leaves until it ends well (see :t2_run) means: not into
REM this folder.  Not asked again here: ENTER would give the same folder.
if not exist "%TARGET%\LCSAS_NOT_FINISHED.txt" goto :target_finished
echo.
echo  rustic-static.exe did not finish an earlier restore into
echo    !TARGET!
echo  Files it left there may be incomplete although their size and date
echo  look right, and this restore would keep them.  Run restore.bat again
echo  from the META disc and give it a new, empty folder.
pause
exit /b 65
:target_finished

REM ----- Non-empty-target guard [UX-07] -----------------------------
REM Warn BEFORE the password prompt when %TARGET% already holds the
REM heir's OWN files (same names would silently overwrite live data).
REM Re-running into a prior LCSAS restore is the supported resume from
REM an interrupted run, so we skip the prompt when the hidden marker
REM file .lcsas-restore-marker names this backup set (and when
REM LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER=1).  The marker is written after
REM confirmation/creation so subsequent re-runs are silent.
REM The marker lists the ids of the sets restored into the folder, one a
REM line, as restore.sh's does (#953): another set restored on top of one
REM would keep (tier 1 skips a file of the same size and date) or
REM overwrite the first set's files with no word, so a folder that holds
REM ANOTHER set's restore is warned about too.  An empty marker, from an
REM older restore.bat, names no set: it is warned about the same way.
REM Not when carrying on a restore: that goes on into its own folder.
set "MARKER=%TARGET%\.lcsas-restore-marker"
REM An earlier restore wrote into this folder: the free-space check below
REM counts what it wrote (#660).  Asked before the marker is written.
set "TARGET_RESUMED="
if exist "%MARKER%" set "TARGET_RESUMED=1"
set "TG_OTHER="
if "%LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER%"=="1" goto :target_guarded
if not exist "%TARGET%\" goto :target_guarded
if not exist "%MARKER%" goto :target_files
if defined RESUME goto :target_guarded
call :marker_read
if defined MR_SAME goto :target_guarded
set "TG_OTHER=1"
if not defined MR_ANY set "TG_OTHER=2"
:target_files
REM Only files other than the marker count: a folder emptied but for it
REM has nothing to overwrite.
set "TG_FILES="
for /f "delims=" %%F in ('dir /a /b "%TARGET%" 2^>nul ^<nul') do if /i not "%%F"==".lcsas-restore-marker" set "TG_FILES=1"
if not defined TG_FILES goto :target_guarded
echo.
echo ==========================================================
echo   WARNING: the folder
echo       !TARGET!
if "!TG_OTHER!"=="1" goto :target_warn_other
if "!TG_OTHER!"=="2" goto :target_warn_unknown
echo   already contains files that do not look like a previous
echo   LCSAS restore.  Restored files with the same names will
echo   OVERWRITE what is there now.
echo.
echo   Safest choice: stop, and restore into a NEW, empty
echo   folder instead.
goto :target_warned
:target_warn_unknown
echo   already holds an earlier LCSAS restore, which does not say
echo   which backup set it was: it may be ANOTHER backup set.  Files
:target_warn_other
if "!TG_OTHER!"=="1" echo   already holds the restore of ANOTHER backup set.  Files
echo   of !SET_NAME! with the same names as that set's
echo   would be mixed in with them: some OVERWRITE them, and
echo   some are skipped as already restored.
echo.
echo   Safest choice: stop, and restore this set into a NEW,
echo   empty folder instead.
:target_warned
echo ==========================================================
set "OVERWRITE_ANS="
set /p "OVERWRITE_ANS=Type YES to overwrite, anything else to stop: "
if /i "!OVERWRITE_ANS!"=="YES" goto :target_guarded
echo Aborting; nothing was written.
pause
exit /b 65
:target_guarded

if not exist "%TARGET%" mkdir "%TARGET%" 2>nul
if exist "%TARGET%" goto :target_made
echo ERROR: could not create !TARGET!
pause
exit /b 1
:target_made
REM Mark this folder so a later resume into it does not re-prompt: the
REM set's id goes in, unless it is there already.
REM Kept intentionally simple: a bare redirect, no `if`/`attrib` around
REM it (the test is a goto on the line before).  Anything more here sits
REM between the target prompt and the
REM password prompt, and a subtle cmd parse of a conditional redirect
REM can swallow the next piped stdin line -- which silently ate the
REM password on the windows-e2e runner (issue #384).  The marker is a
REM known filename; callers that must ignore it (the windows-e2e
REM negative case, the shell/wine tests) exclude it BY NAME rather than
REM relying on a hidden attribute.  2>nul first, as for the probe: a
REM folder that cannot be written to says so below, not with "Access is
REM denied." here (#611).
call :marker_read
if defined MR_SAME goto :target_marked
(2>nul >> "%MARKER%" echo !SET_ID!) 2>nul
:target_marked

REM ----- Pack cache and the local copy of the catalog (#610) ---------
REM Both live in the tools folder, TOOLS (see "The tools folder" above).
REM
REM The pack cache: the first time tier 1 finds a pack on a disc, it
REM copies the backup set's packs on that disc into this folder (and the
REM other sets', when there is room to spare, #1219), so each disc is
REM asked for about once instead of once per file.  restore.bat makes
REM the folder itself and checks it is there: tier 1 can only make the
REM last folder of the path.  (cmd cannot set a variable to an empty
REM value, so unlike restore.sh there is no "LCSAS_PACK_CACHE_DIR="
REM switch to turn the cache off; set it to another folder instead.)
REM (CACHE_SET_HERE is cleared at the top, not here: another backup set,
REM restored in the same run, uses the cache this run made.)
call :use_tools
set "CACHE_OK="
if not defined LCSAS_PACK_CACHE_DIR (
    set "LCSAS_PACK_CACHE_DIR=%TOOLS%\pack-cache"
    set "CACHE_SET_HERE=1"
)
if not exist "%LCSAS_PACK_CACHE_DIR%\" mkdir "%LCSAS_PACK_CACHE_DIR%" 2>nul
if exist "%LCSAS_PACK_CACHE_DIR%\" set "CACHE_OK=1"
if not defined CACHE_OK (
    echo [lcsas-restore] cannot create the pack cache folder !LCSAS_PACK_CACHE_DIR!
    echo                 so a disc may be asked for more than once.
    if defined CACHE_SET_HERE set "LCSAS_PACK_CACHE_DIR="
    set "CACHE_SET_HERE="
)

REM ----- Where tier 1 looks for discs (#604) --------------------------
REM Tier 1 looks for packs in each --pack-search folder.  At each disc
REM prompt it also re-reads each --mount-parent folder, to find the disc
REM just put in and the catalog.db on it.  It goes back to the same drive
REM letters after every swap, so it gets:
REM
REM  * The META disc's own letter (LCSAS_RELOCATED), always.  With ONE
REM    optical drive that is the only drive: every data disc goes into
REM    it.  --meta-disc makes tier 1 skip the letter only while the META
REM    disc is still in it (it checks for recovery\scripts\restore.sh,
REM    #143).  Up to rc5 the letter was left out, so a one-drive restore
REM    could never find a data disc (#604).  The very same string goes
REM    to --meta-disc, --pack-search and --mount-parent: tier 1 compares
REM    them byte for byte, so "d:\" would not match "D:\".
REM  * A restore that carries on: the letters the stopped run searched.
REM    A drive that is empty now is not seen below (`if exist X:\` is
REM    false), and it is where the next disc goes (#609).
REM  * Every other letter that holds a data disc at launch: one with a
REM    data\ folder and a metadata\ folder, or with a volume_info.json
REM    and no recovery\scripts\restore.bat (that is a META disc).  A
REM    data\ folder alone is not a data disc (#1175): see :consider_disc.
REM
REM The letters go unquoted: "D:\" would end in \" and the program would
REM read it as a quote and swallow the rest of the line.
REM
REM --mount-parent only once the pack cache folder exists.  Without the
REM cache, tier 1 opens a catalog.db it finds there in place, and that
REM disc cannot come out of the drive until the restore ends.
for %%L in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do set "_SEEN_%%L="
set "DISC_LETTERS="
if defined LCSAS_RELOCATED set "DISC_LETTERS= %LCSAS_RELOCATED%"
if defined LCSAS_RELOCATED set "_SEEN_%LCSAS_RELOCATED:~0,1%=1"
REM (`if defined` first: wine runs a for over an empty list once.)
if defined RESUME_LETTERS for %%L in (%RESUME_LETTERS%) do if not defined _SEEN_%%L (
    set "_SEEN_%%L=1"
    set "DISC_LETTERS=!DISC_LETTERS! %%L:\"
)
set "PACK_SEARCH_ARGS="
for %%L in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do (
    set "ADD_L="
    if exist "%%L:\data\" if exist "%%L:\metadata\" set "ADD_L=1"
    if exist "%%L:\volume_info.json" if not exist "%%L:\recovery\scripts\restore.bat" set "ADD_L=1"
    if defined _SEEN_%%L set "ADD_L="
    if defined ADD_L set "DISC_LETTERS=!DISC_LETTERS! %%L:\"
    REM Old discs kept the packs under repo\data\.
    if exist "%%L:\repo\data\" set "PACK_SEARCH_ARGS=!PACK_SEARCH_ARGS! --pack-search %%L:\repo"
)
if not defined DISC_LETTERS goto :letters_done
for %%D in (%DISC_LETTERS%) do (
    set "PACK_SEARCH_ARGS=!PACK_SEARCH_ARGS! --pack-search %%D"
    if defined CACHE_OK set "PACK_SEARCH_ARGS=!PACK_SEARCH_ARGS! --mount-parent %%D"
)
echo [lcsas-restore] drives searched for discs:%DISC_LETTERS%
:letters_done

REM --meta-disc: tier 1 skips the META disc's letter while the META disc
REM is in it, and moves its own working folder off the disc before it
REM asks for one, so the disc can come out.
set "META_DISC_ARG="
if defined LCSAS_RELOCATED set "META_DISC_ARG=--meta-disc %LCSAS_RELOCATED%"

REM LCSAS_INTERACTIVE=on/off/auto is passed to tier 1 as --interactive.
REM Its own default, auto, asks at the disc prompt only when it reads
REM from a console; a test that feeds the answers through a pipe sets on.
set "INTERACTIVE_ARG="
if /i "!LCSAS_INTERACTIVE!"=="on"   set "INTERACTIVE_ARG=--interactive on"
if /i "!LCSAS_INTERACTIVE!"=="off"  set "INTERACTIVE_ARG=--interactive off"
if /i "!LCSAS_INTERACTIVE!"=="auto" set "INTERACTIVE_ARG=--interactive auto"

REM Optional --catalog if a catalog.db is present.  It lets the disc
REM prompt name the disc that holds a pack.
REM The meta disc deliberately carries NO catalog.db (it would always
REM be stale at burn time).  Tier 1 gets a COPY in TOOLS, never the file
REM on a disc: it keeps the catalog open until it ends, and an open file
REM holds the disc in the drive (#610).  `copy` keeps the file's date,
REM which tier 1 compares with any catalog.db it finds later: it takes a
REM newer one, never an older one.  The copy comes from, in this order:
REM  1. The newest data disc, when the step above found it (C2): it is
REM     still in its drive, as nothing has asked for another disc yet.
REM  2. The copy already in TOOLS, when a restore carries on, or when an
REM     earlier run here read the newest data disc (merged-from.txt): it
REM     is that disc's.  The disc in a drive now may be any disc, and an
REM     older disc's catalog would leave the disc prompts for the packs
REM     burned after it with no disc to name (#609).
REM  3. Else the LAST catalog.db found (highest drive letter), not the
REM     newest: plain cmd has no locale-proof way to compare file times
REM     (#482).  With an older catalog, the prompts for packs burned
REM     after it say "no record", and the restore still works.
REM Another backup set in the same run keeps the copy the first one
REM used: the disc in a drive by then is any disc.
if defined ANOTHER_PASS if defined CATALOG_ARG goto :catalog_done
set "CATALOG_ARG="
set "CATALOG_PICK="
set "CATALOG_COPIED="
set "CATALOG_COPY=%TOOLS%\catalog.db"
if not defined NEWEST_ROOT goto :catalog_not_newest
if not exist "!NEWEST_ROOT!catalog.db" goto :catalog_not_newest
set "CATALOG_PICK=!NEWEST_ROOT!catalog.db"
goto :catalog_picked
:catalog_not_newest
if not exist "%CATALOG_COPY%" goto :catalog_scan
set "CATALOG_PICK=%CATALOG_COPY%"
if defined RESUME goto :catalog_picked
if exist "%TOOLS%\merged-from.txt" goto :catalog_picked
:catalog_scan
if exist "%RECOVERY%\catalog.db" set "CATALOG_PICK=%RECOVERY%\catalog.db"
if exist "%REPO%\catalog.db"     set "CATALOG_PICK=%REPO%\catalog.db"
REM Not the catalog of a disc of another archive (#952).
for %%L in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do (
    if exist "%%L:\catalog.db" call :catalog_drive %%L
)
:catalog_picked
if not defined CATALOG_PICK goto :catalog_done
for %%I in ("%CATALOG_PICK%") do set "CATALOG_PICK=%%~fI"
if /i "%CATALOG_PICK%"=="%CATALOG_COPY%" goto :catalog_copied
REM /f: a copy made from a disc keeps the disc's read-only mark, which
REM plain del cannot remove -- the old copy was then used while the line
REM below named the new one.  attrib -r takes the mark off the new copy.
del /f /q "%CATALOG_COPY%" >nul 2>nul
copy /Y "%CATALOG_PICK%" "%CATALOG_COPY%" >nul 2>nul
attrib -r "%CATALOG_COPY%" >nul 2>nul <nul
set "CATALOG_COPIED=1"
:catalog_copied
if not exist "%CATALOG_COPY%" (
    echo [lcsas-restore] could not copy !CATALOG_PICK! to !TOOLS!,
    echo                 so the disc prompts will not name the discs.
    goto :catalog_done
)
set "CATALOG_ARG=--catalog "!CATALOG_COPY!""
REM Not `if ... echo ... (a copy ...)`: wine reads those brackets as
REM a block.  A copy left by an earlier run is used as it is.
if not defined CATALOG_COPIED goto :catalog_kept
echo [lcsas-restore] using catalog !CATALOG_PICK! (a copy in !TOOLS!)
goto :catalog_done
:catalog_kept
echo [lcsas-restore] using the catalog copy in !TOOLS!
:catalog_done

REM ----- Free space (#660) --------------------------------------------
REM Stop now, before the password and the first disc, when a drive has
REM too little free space for the restore: not part-way through, after
REM discs have been swapped.  The size comes from the catalog copy,
REM through lcsas-restore.exe --list-pending-packs --repo-id: the size of
REM the chosen set's packs, each counted once however many discs hold it
REM (#951; #798: its folder name under metadata\ is its id in the
REM catalog).  When that counts no pack (an older disc names
REM its folders by set name) it is the size of every set on the discs.
REM Either way it is an estimate.  The pack cache needs
REM about that size too, so when the folder and the pack cache are on
REM the same drive (the usual: both on C:) that drive needs both.  What
REM an earlier run already wrote counts: the packs in the cache, and the
REM files in a folder an earlier restore wrote to.  A catalog that
REM lcsas-restore.exe cannot read gives no size, and the script says so.
REM With no catalog, no program or a size that cannot be read, there is
REM no check: a missing size never stops a restore.
REM LCSAS_SKIP_SPACE_CHECK=1 skips it.
REM As the size is an estimate, a short drive asks, and y carries on;
REM anything else (or the end of the input) stops.  restore.sh asks too.
if "%LCSAS_SKIP_SPACE_CHECK%"=="1" goto :space_done
call :space_check
if not defined SPACE_SHORT goto :space_done
echo.
if defined SP_HUGE goto :space_huge
if defined SP_WHOLE goto :space_whole
echo  That size is an estimate from the catalog, and the restore
echo  may need less.
goto :space_ask
:space_whole
echo  That size counts every backup set on these discs, not only
echo  !SET_NAME!, so the set you chose may need less.
goto :space_ask
:space_huge
echo  Make sure the drive of that folder has room for it, and for the
echo  pack cache in the tools folder, before you carry on.
:space_ask
echo  You can carry on, but if the drive fills up the restore stops
echo  part-way.
REM Cleared first: `set /p` keeps the old value on an empty answer.
set "SPACE_ANS="
set /p "SPACE_ANS=Carry on anyway? [y/N]: "
if /i "!SPACE_ANS!"=="y" goto :space_done
if /i "!SPACE_ANS!"=="yes" goto :space_done
goto :space_short
:space_done

REM ----- How to carry on if the restore stops (#609) ----------------
REM Relocated, the tools folder outlives this run until the restore has
REM finished.  resume.cfg says what the run was doing (never the
REM password), and "Resume LCSAS restore.bat" carries on from it with no
REM META disc.  Written before the password is asked, so every way the
REM run can stop from here on leaves a way to carry on.
set "RESUME_CMD="
set "DESK_LAUNCHER="
if defined LCSAS_RELOCATED call :save_resume

:pw_section
REM ----- The password (#607, #608) -----------------------------------
REM The password reaches the programs in a file in %TEMP%, PWFILE, which
REM is deleted on every way out.  It comes from the first of:
REM   LCSAS_PASSWORD_FILE      a file; its exact bytes are copied (copy /b)
REM   LCSAS_PASSWORD    the password itself
REM   LCSAS_SHARES_DIR  a folder of share card files, one card a file
REM   the share cards, typed here, when the set's LCSAS_BACKUP_SET.txt says its
REM                     password is split (P there: type it yourself)
REM   the keyboard.
REM Before tier 1 starts, lcsas-restore.exe --list-snapshots tries the
REM password: it exits 77 when a key file rejects it.  The script then
REM says so and asks again (up to rc5 it stopped there).  An empty
REM answer asks again, and Q quits with 77 (C5).  cmd cannot tell an
REM empty answer from the end of its input, so the third empty answer
REM in a row quits too: a run whose input has ended stops, and does not
REM ask for ever.
REM CMD has no `read -s` equivalent, so a typed password is visible on
REM the screen; the script says so once.  RESTORE_WINDOWS.txt shows how
REM to type it hidden in PowerShell and pass it in LCSAS_PASSWORD_FILE.
REM A window closed while a password or typed share cards sat in %TEMP%
REM left them there, and a new run picks new names, so nothing ever
REM removed them.  The first pass removes every lcsas-pw-*.txt file and
REM lcsas-shares-* folder in %TEMP% before it asks.  (So run one restore
REM at a time on a computer: a second one would remove the first one's.)
if defined ANOTHER_PASS goto :temp_cleared
del /f /q "%TEMP%\lcsas-pw-*.txt" >nul 2>nul
for /f "delims=" %%D in ('dir /ad /b "%TEMP%\lcsas-shares-*" 2^>nul') do rmdir /s /q "%TEMP%\%%D" 2>nul
:temp_cleared
set "PWFILE=%TEMP%\lcsas-pw-%RANDOM%-%TIME:~6,2%%TIME:~9,2%.txt"
set "KS_EXE=%RECOVERY%\bin\%ARCH%\lcsas-shares.exe"
set "PW_SOURCE="
set "PW_OWN="
set "PW_WRONG="
set "PW_FROM="
set "PW_EMPTY=0"
if defined LCSAS_PASSWORD_FILE set "PW_SOURCE=LCSAS_PASSWORD_FILE"
if not defined PW_SOURCE if defined LCSAS_PASSWORD set "PW_SOURCE=LCSAS_PASSWORD"
if not defined PW_SOURCE if defined LCSAS_SHARES_DIR set "PW_SOURCE=LCSAS_SHARES_DIR"

:pw_next
del /f /q "%PWFILE%" >nul 2>nul
if "!PW_SOURCE!"=="LCSAS_PASSWORD_FILE" goto :pw_from_file
if "!PW_SOURCE!"=="LCSAS_PASSWORD" goto :pw_from_env
if "!PW_SOURCE!"=="PW_TYPED" goto :pw_from_env
if "!PW_SOURCE!"=="LCSAS_SHARES_DIR" goto :pw_from_shares_dir
if defined PW_OWN goto :pw_ask
if defined SPLIT_K goto :shares_ask

:pw_ask
if defined PW_NOTE_SAID goto :pw_prompt
set "PW_NOTE_SAID=1"
echo.
echo What you type for the password is shown on the screen: make sure
echo nobody is looking.  RESTORE_WINDOWS.txt shows how to type it hidden.
REM Split: the script asks for the cards itself (or has said why it
REM cannot).  One password, as the set's marker says: no cards to
REM rebuild it from.  Only a set whose marker says neither (an older
REM disc) gets the pointer to the share combiner (rc13 final review).
if defined SPLIT_K goto :pw_prompt
if defined SPLIT_NONE goto :pw_prompt
echo If PASSWORD_INFO.txt says the password is SPLIT into share cards,
echo type Q then ENTER to quit.  Rebuild it into a file with
echo bin\%ARCH%\lcsas-shares.exe, as "SHARE CARDS (SPLIT PASSWORDS)" in
echo recovery\docs\RESTORE_WINDOWS.txt shows, then start again with
echo restore.bat --password-file and the name of that file.
:pw_prompt
echo.
REM Cleared first: `set /p` keeps the old value on an empty answer.
REM Typed at the console, the letters arrive whole in any code page
REM (#1062).  A password piped in is decoded in the active one: give one
REM with letters outside ASCII in LCSAS_PASSWORD_FILE instead.
set "PW_TYPED="
set /p "PW_TYPED=Password: "
REM `if not defined`, not `if "%PW_TYPED%"==""`: a '"' in the password
REM broke that comparison's syntax (#482).
if not defined PW_TYPED goto :pw_empty
set "PW_ON_SCREEN=1"
if /i "!PW_TYPED!"=="q" goto :pw_gave_up
REM C: back to the share cards, after P at them (#966).
if defined SPLIT_K if defined PW_OWN if exist "%KS_EXE%" if /i "!PW_TYPED!"=="c" goto :pw_cards
set "PW_EMPTY=0"
set "PW_VALUE=!PW_TYPED!"
set "PW_TYPED="
set "PW_FROM=typed"
call :write_pw
goto :pw_check

:pw_empty
set /a PW_EMPTY+=1
if %PW_EMPTY% geq 3 goto :pw_gave_up
echo Type the password and press ENTER, or Q then ENTER to quit.
goto :pw_prompt

:pw_from_file
set "PW_SOURCE="
copy /b /y "!LCSAS_PASSWORD_FILE!" "%PWFILE%" >nul 2>nul
REM The copy keeps a read-only mark the reader's file has (a file on a CD
REM or a locked USB stick): take it off, or no later del could remove the
REM copy and no typed password could replace it.
attrib -r "%PWFILE%" >nul 2>nul <nul
if exist "%PWFILE%" goto :pw_file_copied
echo [lcsas-restore] cannot read the password file LCSAS_PASSWORD_FILE names:
echo                 !LCSAS_PASSWORD_FILE!
goto :pw_next
:pw_file_copied
echo [lcsas-restore] using the password in the file LCSAS_PASSWORD_FILE names
set "PW_FROM=preset"
goto :pw_check

:pw_from_env
set "PW_VALUE=!%PW_SOURCE%!"
echo [lcsas-restore] using the password in %PW_SOURCE%
set "PW_SOURCE="
set "PW_FROM=preset"
call :write_pw
goto :pw_check

:pw_from_shares_dir
REM Every file in the folder is one card.  They are copied as card1.txt,
REM card2.txt ... into a new folder under %TEMP% and combined there, so
REM no name in the folder reaches the command line.  More than K cards
REM is fine (lcsas-shares uses K of them).
REM A card file with a mistake in it (lcsas-shares exit 3) is left out
REM and the others are combined, as restore.sh does (#627 item 3); up to
REM rc9 one bad file failed the whole folder.  When the cards do not
REM rebuild the password, the script asks on the keyboard; a run whose
REM input has ended stops there with 77.
set "PW_SOURCE="
set "SH_DIR="
if not exist "%KS_EXE%" goto :shares_dir_bad
call :new_shares_dir
if not defined SH_DIR goto :shares_dir_bad
set "SH_N=0"
for /f "delims=" %%F in ('dir /b /a-d "%LCSAS_SHARES_DIR%" 2^>nul') do (
    set /a SH_N+=1
    set "SH_NAME_!SH_N!=%%F"
    copy /y "%LCSAS_SHARES_DIR%\%%F" "!SH_DIR!\card!SH_N!.txt" >nul 2>nul
    if not exist "!SH_DIR!\card!SH_N!.txt" call :shares_dir_unread
)
if "%SH_N%"=="0" goto :shares_dir_bad
set "SH_ARGS="
for /l %%I in (1,1,%SH_N%) do set "SH_ARGS=!SH_ARGS! card%%I.txt"
pushd "%SH_DIR%"
"%KS_EXE%" %SH_ARGS% > "%PWFILE%" 2> "keyshare.txt" <nul
set "KRC=%ERRORLEVEL%"
popd
if "%KRC%"=="0" goto :shares_dir_ok
if not "%KRC%"=="3" goto :shares_dir_failed
REM Each card alone: :shares_dir_one keeps it, leaves it out, or finds
REM that the combiner itself does not work here (SH_BROKEN).
set "SH_ARGS="
set "SH_KEPT=0"
set "SH_BROKEN="
for /l %%I in (1,1,%SH_N%) do call :shares_dir_one %%I
if defined SH_BROKEN goto :shares_dir_broken
if "%SH_KEPT%"=="0" goto :shares_dir_failed
if %SH_KEPT% geq %SH_N% goto :shares_dir_failed
echo [lcsas-restore] combining the other %SH_KEPT% card files
del /f /q "%PWFILE%" >nul 2>nul
pushd "%SH_DIR%"
"%KS_EXE%" %SH_ARGS% > "%PWFILE%" 2> "keyshare.txt" <nul
set "KRC=%ERRORLEVEL%"
popd
if "%KRC%"=="0" goto :shares_dir_ok
:shares_dir_failed
del /f /q "%PWFILE%" >nul 2>nul
echo [lcsas-restore] the share cards in LCSAS_SHARES_DIR did not rebuild
echo                 the password:
type "%SH_DIR%\keyshare.txt"
rmdir /s /q "%SH_DIR%" 2>nul
goto :pw_next
:shares_dir_broken
del /f /q "%PWFILE%" >nul 2>nul
rmdir /s /q "%SH_DIR%" 2>nul
set "KRC=%SH_BROKEN%"
goto :keyshare_broken
:shares_dir_bad
if defined SH_DIR rmdir /s /q "%SH_DIR%" 2>nul
echo [lcsas-restore] cannot use the share cards in LCSAS_SHARES_DIR:
echo                 !LCSAS_SHARES_DIR!
goto :pw_next
:shares_dir_ok
rmdir /s /q "%SH_DIR%" 2>nul
echo [lcsas-restore] rebuilt the password from the share cards in LCSAS_SHARES_DIR
set "PW_FROM=shares"
goto :pw_check

:shares_ask
REM Share entry (C7).  Each card goes in a file of its own, in a new
REM folder under %TEMP% (never the tools folder, which outlives the run),
REM and is checked alone with lcsas-shares <file>: file mode names a
REM mistyped word (exit 3), so only that card is asked again.  Then all
REM K are combined into PWFILE, and the folder goes.
if not exist "%KS_EXE%" (
    echo [lcsas-restore] lcsas-shares.exe is missing, so the share cards
    echo                 cannot be used here.
    call :say_rebuild
    set "PW_OWN=1"
    goto :pw_next
)
call :new_shares_dir
if not defined SH_DIR (
    echo [lcsas-restore] cannot make a folder for the share cards in %%TEMP%%.
    call :say_rebuild
    set "PW_OWN=1"
    goto :pw_next
)
set "SID_TEXT="
if defined SPLIT_SID set "SID_TEXT= (Split ID !SPLIT_SID!)"
echo.
echo The password for !SET_NAME! is split into !SPLIT_N! share cards; you
echo need any !SPLIT_K! of them!SID_TEXT!.
REM #1029 item 4: the same sentence as restore.sh.
echo If you have already rebuilt the password, type P then ENTER instead
echo of a card, then type the password.
set "SI=1"
:share_next
if %SI% gtr %SPLIT_K% goto :shares_combine
REM #1002: no card is asked for by a number (the question said "Share
REM card 1 of 2" to a reader holding the card headed "Share : 3 of 3"),
REM only how many are typed: restore.sh's two lines.
set /a SH_DONE=SI-1
echo.
echo Share cards typed so far: %SH_DONE% of the %SPLIT_K% needed.
echo Type the words of any share card you have not typed yet, on one line,
echo then ENTER ^(or Q to quit^).
:share_read
REM :share_bad comes here: after a card with a mistake its lines are the
REM only question (#1029 item 2: "type the card again" was followed by
REM "any share card you have not typed yet").
set "SHARE="
set /p "SHARE=Words of the card: "
if not defined SHARE goto :share_empty
set "PW_ON_SCREEN=1"
if /i "!SHARE!"=="q" goto :shares_gave_up
if /i "!SHARE!"=="p" goto :shares_own
REM R starts again, with any card (#966).
if /i "!SHARE!"=="r" goto :shares_again
set "PW_EMPTY=0"
REM One word cannot be a card (a card has 20 words or more), and
REM `echo on` would act on echo itself.  The line is handed on as typed:
REM lcsas-shares skips the numbers a card prints beside its words (#955).
if "!SHARE!"=="!SHARE: =!" goto :share_one_word
REM The card is checked in a file named "the card you just typed", so
REM that lcsas-shares' line about it names it so, not by the order it
REM was typed in (pre-tag review D1-1, as #1002 for the question); a
REM good card is then kept as card<SI>.txt for the combiner.
> "%SH_DIR%\the card you just typed" echo !SHARE!
set "SH_TYPED=!SHARE!"
set "SHARE="
pushd "%SH_DIR%"
"%KS_EXE%" "the card you just typed" >nul 2> "keyshare.txt" <nul
set "KRC=%ERRORLEVEL%"
popd
REM 0: a card that holds the whole password; 1: a good card that needs
REM others (C1 amendment).  3: a word is wrong.  Anything else (2: the
REM file the script wrote cannot be read, or the program does not run
REM here) is not the card's fault, and typing it again would not help:
REM the password is asked for instead, as restore.sh does (#627 item 8).
if "%KRC%"=="3" goto :share_bad
if "%KRC%"=="0" goto :share_kept
if "%KRC%"=="1" goto :share_kept
rmdir /s /q "%SH_DIR%" 2>nul
goto :keyshare_broken
:share_kept
move /y "%SH_DIR%\the card you just typed" "%SH_DIR%\card%SI%.txt" >nul 2>nul <nul
:share_good
REM #966: the same card twice counts once, so the cards could not be
REM combined: said now.  Typed with or without the card's numbers, in
REM any case, in full or in four letters, it is the same card
REM (:share_key).  And every card of one split begins with the same
REM two words (the split's id and settings): a card of another split
REM is named as it is typed, not at the end.
call :share_key
set "SH_DUP="
set /a SH_PREV=SI-1
for /l %%J in (1,1,%SH_PREV%) do call :share_dup %%J
if defined SH_DUP (
    del "%SH_DIR%\card%SI%.txt" 2>nul
    echo That is a card you already typed.  Type a different card.
    goto :share_next
)
REM One test per line: wine's cmd cannot parse "if ... if /i not ...".
if %SI% equ 1 goto :share_first
if /i not "!SK2!"=="!SK2_FIRST!" goto :share_other_split
:share_first
set "SKEY%SI%=!SK!"
if %SI% equ 1 set "SK2_FIRST=!SK2!"
if %SI% equ 1 set "SKW_FIRST=!SKW!"
if %SI% equ 1 set "SKN_FIRST=!SK_N!"
REM #1008: said, so the reader knows the card was taken.
echo Card accepted.
set /a SI+=1
goto :share_next

:share_other_split
del "%SH_DIR%\card%SI%.txt" 2>nul
REM No card is named by the order it was typed in (pre-tag review D1-1).
echo This card is not from the same split as the first card you typed:
echo the cards of one split all begin with the same two words.
echo The first card you typed begins '!SKW_FIRST!'; this card begins '!SKW!'.
echo Type another card of that split, or R then ENTER to start again
echo with any card.
goto :share_next

:shares_again
rmdir /s /q "%SH_DIR%" 2>nul
goto :shares_ask

:share_dup
REM Card %1's key is this card's: SH_DUP.
if /i "!SKEY%1!"=="!SK!" set "SH_DUP=1"
exit /b 0

:share_key
REM From SH_TYPED, the card as typed: SK, its words each cut to four
REM letters, the numbers a card prints beside them left out (lcsas-shares
REM reads a word by its first four letters, and skips the numbers);
REM SK2, the first two of those; SKW, the first two words as typed.
REM The line was accepted by lcsas-shares: its words are letters, and a
REM token that starts with a digit is a number.  One word at a time, read
REM back from a file with for /f, so no character of the line is ever
REM parsed as part of a command (a typed "1)" included).
set "SK="
set "SK2="
set "SKW="
set "SK_N=0"
set "SK_FILE=%SH_DIR%\key.txt"
set "SK_REST=!SH_TYPED!"
:share_key_next
if not defined SK_REST goto :share_key_done
> "%SK_FILE%" echo !SK_REST!
set "SK_W="
set "SK_REST="
for /f "usebackq tokens=1,*" %%A in ("%SK_FILE%") do (
    set "SK_W=%%A"
    set "SK_REST=%%B"
)
if not defined SK_W goto :share_key_done
set "SK_F=!SK_W:~0,1!"
set "SK_NUM="
for %%D in (0 1 2 3 4 5 6 7 8 9) do if "!SK_F!"=="%%D" set "SK_NUM=1"
if defined SK_NUM goto :share_key_next
set /a SK_N+=1
set "SK=!SK! !SK_W:~0,4!"
if !SK_N! equ 2 set "SK2=!SK!"
if !SK_N! equ 1 set "SKW=!SK_W!"
if !SK_N! equ 2 set "SKW=!SKW! !SK_W!"
goto :share_key_next
:share_key_done
del /f /q "%SK_FILE%" >nul 2>nul
exit /b 0

:share_one_word
echo That is not a whole card: type all of its words on one line.
goto :share_next

:share_empty
set /a PW_EMPTY+=1
if %PW_EMPTY% geq 3 goto :shares_gave_up
echo No words typed.
goto :share_next

:share_bad
echo.
REM lcsas-shares' first line names the bad word: "share (the card you
REM just typed): word 5 'x' is not a share word", or the card's word
REM count (#1008).  It is shown as "The card you just typed: word 5 ...",
REM and its second line ("failed individual validation") is left out:
REM the lines below say what to do (rc13 final heir review).  Read with
REM set /p and shown with !...!, so no character typed is ever parsed as
REM a command.
set "KS_LINE="
set /p "KS_LINE=" <"%SH_DIR%\keyshare.txt"
REM Where lcsas-shares ends its lines with LF alone (as under wine),
REM set /p reads both lines: the second is cut out here.
if defined KS_LINE set "KS_LINE=!KS_LINE:lcsas-shares: one or more shares failed individual validation; fix the flagged words above and retry=!"
if not defined KS_LINE goto :share_bad_said
if not "!KS_LINE:~0,33!"=="share (the card you just typed): " goto :share_bad_other
echo   The card you just typed: !KS_LINE:~33!
goto :share_bad_said
:share_bad_other
echo   !KS_LINE!
:share_bad_said
set "KS_LINE="
del "%SH_DIR%\the card you just typed" 2>nul
REM #1008: every card of one split has as many words as the first card
REM typed.  One test per line: wine's cmd cannot parse "if ... if".
REM rc14 Q2: "the lines above" when the first card's word count is said.
set "SB_WHERE=the line above says where"
if %SI% equ 1 goto :share_bad_do
call :share_key
if "!SK_N!"=="!SKN_FIRST!" goto :share_bad_do
echo   The first card you typed has !SKN_FIRST! words.
set "SB_WHERE=the lines above say where"
:share_bad_do
REM The same words as restore.sh.
echo That share card was not typed right: !SB_WHERE!.
echo Check each word against the card and type it again, on one line,
echo then ENTER ^(or Q to quit^).
goto :share_read

:shares_combine
set "SH_ARGS="
for /l %%I in (1,1,%SPLIT_K%) do set "SH_ARGS=!SH_ARGS! card%%I.txt"
del /f /q "%PWFILE%" >nul 2>nul
pushd "%SH_DIR%"
"%KS_EXE%" %SH_ARGS% > "%PWFILE%" 2> "keyshare.txt" <nul
set "KRC=%ERRORLEVEL%"
popd
if "%KRC%"=="0" goto :shares_rebuilt
del /f /q "%PWFILE%" >nul 2>nul
rmdir /s /q "%SH_DIR%" 2>nul
REM 1 (cannot combine) and 3 (a bad card) are the cards'; anything else
REM is the program's.
if "%KRC%"=="1" goto :shares_misfit
if "%KRC%"=="3" goto :shares_misfit
goto :keyshare_broken
:shares_misfit
echo.
echo Those share cards do not fit together, so they do not rebuild the
echo password.  Every card must have the same Split ID and belong to
echo !SET_NAME!, and no card may be typed twice.
set "SH_AGAIN="
set /p "SH_AGAIN=Press ENTER to type the cards again, or Q then ENTER to quit: "
if /i "!SH_AGAIN!"=="q" goto :pw_gave_up
goto :shares_ask

:shares_rebuilt
rmdir /s /q "%SH_DIR%" 2>nul
echo [lcsas-restore] the share cards rebuilt the password.
set "PW_FROM=shares"
goto :pw_check

:shares_own
rmdir /s /q "%SH_DIR%" 2>nul
set "PW_OWN=1"
goto :pw_next

:shares_gave_up
rmdir /s /q "%SH_DIR%" 2>nul
goto :pw_gave_up

:keyshare_broken
REM lcsas-shares.exe answered with a code it never gives for a card
REM (KRC): it does not work on this computer.  The cards are not to
REM blame, so the password is asked for instead.
echo [lcsas-restore] lcsas-shares.exe does not work on this computer
echo                 ^(exit %KRC%^); the cards are not to blame.
call :say_rebuild
set "PW_OWN=1"
goto :pw_next

:pw_check
REM Try the password before the restore (#608).  77 = a key file
REM rejected it; anything else is left to the restore itself to report.
set "BIN=%RECOVERY%\bin\%ARCH%\lcsas-restore.exe"
set "PW_CRASH="
if not defined T1_HERE goto :pw_ok
echo [lcsas-restore] checking the password ...
"%BIN%" --repo "%REPO%" --password-file "%PWFILE%" --list-snapshots >nul 2>nul <nul
set "PW_RC=%ERRORLEVEL%"
REM A program that crashed (#1069) ends with a Windows error code such as
REM 0xC0000005, which cmd shows as a negative number (-1073741819): the
REM password could not be checked.  That is said (at :pw_ok, once the
REM window is cleared: PW_CRASH), never taken for "accepted" in silence;
REM the restore then reports the crash itself.
REM 0xC000013A (-1073741510) is Ctrl-C, not a crash.
call :is_crash %PW_RC%
if defined IS_CRASH set "PW_CRASH=%PW_RC%"
if not "%PW_RC%"=="77" goto :pw_ok
del /f /q "%PWFILE%" >nul 2>nul
set "PW_WRONG=1"
echo.
if "%PW_FROM%"=="shares" goto :pw_wrong_shares
echo That password is wrong: it does not open the backup set !SET_NAME!.
if defined SPLIT_K if defined PW_OWN if exist "%KS_EXE%" goto :pw_wrong_split
echo Check it and type it again, or type Q then ENTER to quit.
goto :pw_next
:pw_wrong_split
echo Check it and type it again, C then ENTER to type the share cards
echo instead, or Q then ENTER to quit.
goto :pw_next
:pw_cards
set "PW_OWN="
set "PW_TYPED="
goto :pw_next
:pw_wrong_shares
echo The password rebuilt from those share cards does not open the backup
echo set !SET_NAME!.  Check that every card belongs to it.
goto :pw_next

:pw_gave_up
REM Q (or the end of the input) at the password or the share cards: this
REM set's restore never began, whatever was typed before (a wrong
REM password, then C, then Q, said "could not decrypt"), and a set
REM restored before it in this run stays restored (#1029 item 1).
del /f /q "%PWFILE%" >nul 2>nul
echo.
echo ============================================================
echo  Stopped before the restore of !SET_NAME! began:
echo  none of its files were restored this time.
if !RESTORED_N! gtr 0 echo  The backup sets restored before it stay restored.
if defined RESUME_CMD echo  To try again, run "!RESUME_CMD!"
if not defined RESUME_CMD echo  To try again, run restore.bat again.
echo ============================================================
pause
goto :wrong_password

:pw_ok
REM Antivirus may take the program away once it has run: looked at again
REM (#1219).  Without it the way on is the one of a missing program: tier
REM 2 when one place holds the set, else :tier1_missing.
call :t1_check
if defined PW_ON_SCREEN call :clear_typed
if defined PW_CRASH echo [lcsas-restore] could not check the password: lcsas-restore.exe stopped
if defined PW_CRASH echo                 with code %PW_CRASH% ^(it crashed^).
if defined LIST_SNAPSHOTS goto :list_snapshots
REM --snapshot ID that is the start of no snapshot of the set (#966): said
REM now, and no way to carry on is offered, as it would fail the same
REM way.  The list prints the first 8 letters of each id.  Only a list
REM that came out (its "ID" header line) is judged: else tier 1 says.
REM findstr with /c only, a form wine's findstr takes too.  #1219: the
REM start of more than one id is said here too, as restore.sh says it; up
REM to rc17 it ended as a restore that stopped, and carrying on failed the
REM same way.  Capital letters match no id, as in tier 1.  An ID longer
REM than the list shows is left to tier 1 when its first 8 letters match.
if /i "!SNAP!"=="latest" goto :snap_found
if not defined T1_HERE goto :snap_found
set "SNAP8=%SNAP:~0,8%"
set "SNAP_LIST=%TEMP%\lcsas-snaps-%RANDOM%.txt"
"%BIN%" --repo "%REPO%" --password-file "%PWFILE%" --list-snapshots >"%SNAP_LIST%" 2>nul <nul
set "SNAP_MISSING="
findstr /c:"ID " "%SNAP_LIST%" >nul 2>nul <nul
if errorlevel 1 goto :snap_listed
set "SNAP_N=0"
for /f "usebackq tokens=1" %%A in ("%SNAP_LIST%") do call :snap_count "%%A"
if %SNAP_N% equ 0 set "SNAP_MISSING=none"
if not "!SNAP!"=="!SNAP8!" goto :snap_listed
if %SNAP_N% gtr 1 set "SNAP_MISSING=several"
:snap_listed
del /f /q "%SNAP_LIST%" >nul 2>nul
if not defined SNAP_MISSING goto :snap_found
del /f /q "%PWFILE%" >nul 2>nul
if defined DESK_LAUNCHER del /f /q "!DESK_LAUNCHER!" >nul 2>nul
del /f /q "%TOOLS%\resume.cfg" >nul 2>nul
del /f /q "%TOOLS%\Resume LCSAS restore.bat" >nul 2>nul
echo.
if "%SNAP_MISSING%"=="several" goto :snap_several
echo No snapshot of !SET_NAME! starts with !SNAP!.  List them with
goto :snap_how
:snap_several
echo More than one snapshot of !SET_NAME! starts with !SNAP!.  List them with
:snap_how
echo     restore.bat --list-snapshots
echo and give one with --snapshot ID ^(or leave --snapshot out: the latest^).
pause
exit /b 1
:snap_found

REM The reader chose an older disc at the older-disc question (#1002):
REM say so before the restore starts.  The reader program then says
REM "Restoring the backup of DATE, the newest on this disc" (#1008), so
REM the two lines agree.
if not defined OLDER_LABEL goto :older_said
echo.
REM #1317: "a later disc holds a newer one" was false when the newer
REM backup is on another location's lower-numbered discs.
echo You chose an older disc.  The backup restored next is the newest on THIS
echo disc; a newer data disc, or the highest-numbered disc kept at another
echo location, may hold a newer one.
:older_said

REM #1303: lcsas-restore says that it copies the discs, and where to;
REM that the copies do not stay is said here, once (a folder named in
REM LCSAS_PACK_CACHE_DIR does stay: see :all_done).
if not defined CACHE_SET_HERE goto :cache_said
if not defined T1_HERE goto :cache_said
if defined CACHE_SAID goto :cache_said
set "CACHE_SAID=1"
echo [lcsas-restore] what is copied off the discs goes to !LCSAS_PACK_CACHE_DIR!
echo                 and is deleted once the restore has finished.
:cache_said

REM ----- Tier 1: prebuilt lcsas-restore.exe -------------------------
REM T1_RC: tier 1's exit code once it has failed (another backup set in
REM the same run starts without one).
set "T1_RC="
set "IS_CRASH="
set "BIN=%RECOVERY%\bin\%ARCH%\lcsas-restore.exe"
if defined T1_HERE (
    echo.
    echo [tier 1] running !BIN!
    call :drop_old_failures
    "%BIN%" --repo "%REPO%" --password-file "%PWFILE%" --restore-folder "%TARGET%" --snapshot %SNAP% %PACK_SEARCH_ARGS% %CATALOG_ARG% %META_DISC_ARG% %INTERACTIVE_ARG%
    set "RC=!ERRORLEVEL!"
    REM %PWFILE% is deleted only on the TERMINAL branches below -- the
    REM fall-through to tier 2 needs it alive or rustic-static.exe gets
    REM a --password-file pointing at nothing and can never succeed.
    REM Tier 2, the no-tier epilogue and :tier1_stopped each do their
    REM own del.
    if !RC! equ 0 (
        del /f /q "%PWFILE%" >nul 2>nul
        goto :restore_done
    )
    REM A key file POSITIVELY rejected the password (issue #384).  Every
    REM tier reads the same keys with the same password, so tier 2 would
    REM only fail identically (and leave a partial tree behind first);
    REM stop here instead of falling through.  Exit 77 must be raised at
    REM TOP LEVEL: a bare "exit /b 77" INSIDE this parenthesized
    REM `if defined T1_HERE` block does NOT propagate to `cmd /c` on real
    REM Windows (cmd /c returns 0), so goto a top-level label to exit.
    REM The tools folder stays: the restore has not finished (#609).
    if !RC! equ 77 (
        del /f /q "%PWFILE%" >nul 2>nul
        echo.
        echo ============================================================
        echo  ERROR: could not decrypt the backup set with that password.
        echo  Check the password ^(and any share cards^) and re-run.
        if defined RESUME_CMD echo  To try again, run "!RESUME_CMD!"
        echo ============================================================
        pause
        goto :wrong_password
    )
    REM 75: the reader typed q at the disc prompt, and tier 1 paused the
    REM restore.  That ends this run whatever the set's layout (#615).
    REM 74: the disk is full; tier 2 would only fill it again.
    if !RC! equ 75 goto :tier1_stopped
    if !RC! equ 74 goto :tier1_stopped
    REM 4: tier 1 finished, but some items could not be restored
    REM (#872): every other item is restored, and RESTORE_FAILURES.txt
    REM lists them (#799).  Tier 2 would only restore the same set
    REM again.  :count_failures counts the "pack not found" rows: a
    REM disc that was not in a drive (#909).
    REM With one of those the same restore, run again with the disc in,
    REM restores them, so the tools folder stays (#887); else nothing
    REM is left to carry on.
    if !RC! equ 4 (
        call :count_failures
        if !NR_M! gtr 0 goto :restore_discs_missing
        goto :restore_partial
    )
    REM A crash (#1069, :is_crash).  A set with its own data\ goes on to
    REM tier 2 below.  A set read from the discs has no other program
    REM here: carrying on would only crash the same way, so the stop text
    REM says so and points to the Python reader on the disc.
    REM Any other exit.  Tier 2, rustic-static, reads packs only from
    REM one data\ folder.  A set found under a metadata\ folder has
    REM none: its packs are on the data discs.  Tier 2 could only fail
    REM there, and then report "no working recovery method" although
    REM tier 1 ran fine (#615).  Stop instead and keep what is restored,
    REM as restore.sh does (#227).
    REM Since rc16 (#1231), both go on to tier 2 when one place holds
    REM every pack of the set's pack list (:t2_place): the pack cache,
    REM which holds the discs tier 1 has read, or one data disc in a
    REM drive.  T1_RC keeps tier 1's code for the stop text, should
    REM tier 2 fail too.
    REM Ctrl-C (0xC000013A): the reader stopped it, as restore.sh's
    REM 130.  Never tier 2: tier 1's stop, and the run can carry on.
    if "!RC!"=="-1073741510" goto :tier1_stopped
    call :is_crash !RC!
    set "T1_RC=!RC!"
    call :t2_after_t1
    if "!T2_AFTER!"=="crashed" goto :tier1_crashed
    if "!T2_AFTER!"=="stopped" goto :tier1_stopped
    echo [tier 1] failed with exit code !RC!; trying tier 2...
)

REM ----- Tier 2: vendored rustic-static.exe -------------------------
REM A backup set with its own data\ is read where it is.  A set read
REM from the discs is read only when one place holds every pack its pack
REM list names (:t2_place): :t2_build then puts the set together in
REM TOOLS\tier2-repo\<id>, its data\ a junction to that place, and
REM --no-cache keeps rustic from writing a cache of its own.  The
REM junction goes as soon as rustic has run (:t2_clear), whatever it
REM did.  Its two calls run at top level, not inside a ( ) block: wine's
REM cmd sends a program's stderr into a pipe only there (#805).
set "BIN=%RECOVERY%\bin\%ARCH%\rustic-static.exe"
set "T2_REPO=%REPO%"
set "T2_ARGS="
set "T2_BUILT="
if not exist "%BIN%" goto :t2_none
if exist "%REPO%\data\" goto :t2_run
REM The place :t2_after_t1 found just now is used as it is.  One the
REM banner found (no tier 1) is checked again, every pack of it: the
REM folder and password questions came between, and a disc may have
REM been changed.  If it no longer holds them all, :t2_place looks again
REM and gives the reason when nothing does.
if defined T1_RC goto :t2_look
if not defined T2_PLACE goto :t2_look
set "T2_TRY=!T2_PLACE!"
set "T2_PLACE="
call :t2_place_try
:t2_look
if not defined T2_PLACE call :t2_place
if not defined T2_PLACE goto :t2_unplaced
call :t2_build
if defined T2_BUILT goto :t2_built
REM With tier 1 missing, :tier1_missing says why (below).
if defined T1_RC call :t2_say_why
goto :t2_not_run
:t2_unplaced
REM :t2_after_t1 (tier 1 failed) or :tier1_missing (no tier 1) says why.
goto :t2_not_run
:t2_built
set "T2_REPO=!T2_BUILT!"
set "T2_ARGS=--no-cache"
:t2_run
set "T2_RAN=1"
echo.
echo [tier 2] running !BIN!
if defined T2_BUILT echo [tier 2] reading the packs in !T2_PLACE!\data
REM #1321: a note in the folder, before rustic starts, so a closed window
REM or a power cut leaves it too.  It goes when rustic ends with 0, or
REM refused the password (it wrote nothing then).  See :target_chosen;
REM restore.sh reads the same note.
set "T2_NOTE=%TARGET%\LCSAS_NOT_FINISHED.txt"
(2>nul > "%T2_NOTE%" echo LCSAS: rustic-static.exe did not finish restoring into this folder.) 2>nul
if not exist "%T2_NOTE%" goto :t2_no_note
>>"%T2_NOTE%" echo Files in it may be incomplete although their size and date look right.
>>"%T2_NOTE%" echo Restore into a new, empty folder instead.
"%BIN%" --repository "%T2_REPO%" --password-file "%PWFILE%" %T2_ARGS% restore %SNAP% "%TARGET%"
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" del /f /q "%T2_NOTE%" >nul 2>nul
REM #805: rustic says a wrong password in its own words (exit 1):
REM ask it again, as restore.sh does, and stop with 77.
set "T2_WRONG="
if "%RC%"=="0" goto :t2_asked
"%BIN%" --repository "%T2_REPO%" --password-file "%PWFILE%" %T2_ARGS% snapshots 2>&1 <nul | findstr /c:"No suitable key found" >nul 2>nul
if not errorlevel 1 set "T2_WRONG=1"
:t2_asked
if defined T2_BUILT call :t2_clear "%TOOLS%"
if "%RC%"=="0" goto :restore_done
del /f /q "%PWFILE%" >nul 2>nul
if not defined T2_WRONG goto :t2_failed
del /f /q "%T2_NOTE%" >nul 2>nul
echo.
echo ============================================================
echo  ERROR: could not decrypt the backup set with that password.
echo  Check the password ^(and any share cards^) and re-run.
if defined RESUME_CMD echo  To try again, run "!RESUME_CMD!"
echo ============================================================
pause
goto :wrong_password
:t2_no_note
echo [tier 2] cannot write into !TARGET!, so rustic-static.exe is not run.
set "RC=1"
set "T2_WRONG="
goto :t2_asked
:t2_failed
echo [tier 2] failed with exit code !RC!.
if not exist "%T2_NOTE%" goto :t2_not_run
echo [tier 2] rustic-static.exe did not finish.  Files it left in
echo          !TARGET!
echo          may be incomplete although their size and date look right.
echo          Restore again into a new, empty folder.
:t2_not_run
REM A backup set read from the discs that tier 2 did not restore.  Tier
REM 1 failed on it: tier 1's stop, with tier 1's code, as before rc16;
REM the restored files stay, and the run can carry on.  Tier 1 missing:
REM :tier1_missing, exit 64, as when no place held the set (never "no
REM working recovery method": that names a missing rustic-static.exe).
if exist "%REPO%\data\" goto :t2_none
del /f /q "%PWFILE%" >nul 2>nul
set "T2_TRIED=1"
if not defined T1_RC goto :tier1_missing
set "RC=!T1_RC!"
if defined IS_CRASH goto :tier1_crashed
goto :tier1_stopped
:t2_none

del /f /q "%PWFILE%" >nul 2>nul
echo.
echo ============================================================
echo  ERROR: no working recovery method on this system.
echo.
echo  Looked for:
echo    !RECOVERY!\bin\%ARCH%\lcsas-restore.exe
echo    !RECOVERY!\bin\%ARCH%\rustic-static.exe
if defined T1_BAD echo  lcsas-restore.exe is there but does not start.
echo  Antivirus software or Windows may have removed or blocked a program:
echo  see "SMARTSCREEN WARNING" in the guide named below.
echo.
echo  A manual restore with the tier-3 Python reader on the disc
echo  (the META disc has a Python for Windows to run it) is described in
echo  !RECOVERY!\docs\RESTORE_WINDOWS.txt -- this .bat does not
echo  launch it for you.
if exist "%TARGET%\LCSAS_NOT_FINISHED.txt" echo.
if exist "%TARGET%\LCSAS_NOT_FINISHED.txt" echo  Restore into a new, empty folder, not the one used now: files
if exist "%TARGET%\LCSAS_NOT_FINISHED.txt" echo  rustic-static.exe left there may be incomplete.
echo ============================================================
pause
exit /b 1

REM ----- The restore has finished -------------------------------------
REM Reached only via `goto` from tier 1 or tier 2 when they exit 0, and
REM from tier 1 when it exits 4 (:restore_partial, #799, #872):
REM some items could not be restored and RESTORE_FAILURES.txt lists
REM them.  That set is done too (nothing to carry on), so the same
REM questions follow, and the run ends with exit code 4.  Not when a
REM row says "pack not found": see :restore_discs_missing.
:restore_done
set "PARTIAL="
del /f /q "%PWFILE%" >nul 2>nul
REM Where the files are and how many (#966); the marker is not one, nor
REM is the list of items the restore program itself wrote (#1303).
set "RC_N=0"
for /f "delims=" %%F in ('dir /s /b /a-d "%TARGET%" 2^>nul ^<nul') do set /a RC_N+=1
if exist "%MARKER%" set /a RC_N-=1
set "RC_LINE="
if exist "%TARGET%\RESTORE_FAILURES.txt" set /p "RC_LINE=" <"%TARGET%\RESTORE_FAILURES.txt"
if "!RC_LINE:~0,6!"=="LCSAS " set /a RC_N-=1
set "RC_F=files"
if "%RC_N%"=="1" set "RC_F=file"
echo.
echo ============================================================
echo  Restore complete.  !RC_N! !RC_F! restored to:
echo     !TARGET!
REM #1002: nothing after the choice said an older backup was restored.
if defined OLDER_LABEL echo  This was an OLDER backup ^(disc !OLDER_LABEL!^).  If you find
if defined OLDER_LABEL echo  a data disc with a later label, or the discs kept at another
if defined OLDER_LABEL echo  location, run the restore again with them.
REM #1317: the disc said that it leaves out newer backups: said when its
REM copy was taken, and again here, with what to do.
if defined LO_N call :say_left_off
if defined LO_N echo  To restore the newest backup, run the restore again from the META
if defined LO_N echo  disc, into a new, empty folder: when it asks for the newest data
if defined LO_N echo  disc, put in the highest-numbered disc kept at the other location.
echo ============================================================
goto :restore_asked
:restore_partial
set "PARTIAL=1"
del /f /q "%PWFILE%" >nul 2>nul
echo.
echo ============================================================
REM #1002: "entries", and what one can be: a row of the list may be a
REM whole folder.  rc14 Q3: no count here: the restore program's own
REM count of files, just above, is the only number.
echo  The restore finished, but some entries could not be restored.
echo  An entry can be a whole folder: the files inside it are missing too.
echo  Everything else was restored to: !TARGET!
echo  The items, and why, are listed in
echo    !TARGET!\RESTORE_FAILURES.txt
REM #1219: this computer has no copy of a guide by now (the tools folder
REM goes), so the disc is named, and what another run costs.
echo  See "ITEMS NOT RESTORED" in RESTORE_WINDOWS.txt for what to do: it
echo  is on the META disc, in the folder recovery\docs.
echo  A restore into another folder reads the data discs again.
echo ============================================================
:restore_asked
REM Another backup set from the same discs?  The drill restores one set,
REM then another.  Asked only when the archive has more than one, and
REM before anything is cleaned up: yes goes back to the menu with the
REM tools folder, the pack cache (the discs read so far) and the
REM catalog copy as they are.  Only no (or LCSAS_ANOTHER_SET=0) ends the
REM run, and only then is the tools folder deleted (C6).  The end of the
REM input reads as no.
REM Not when every set has been restored (#966).  An empty answer asks
REM again: an ENTER pressed late, after a disc that mounted by itself,
REM ended the run and deleted the tools folder and the pack cache.  Only
REM n (or Q) ends.  cmd cannot tell an empty answer from the end of its
REM input, so the third empty answer in a row ends too.
set "_T=!RESTORED_LIST: %SET_ID% =!"
if not "!_T!"=="!RESTORED_LIST!" goto :restored_counted
set "RESTORED_LIST=!RESTORED_LIST!%SET_ID% "
set /a RESTORED_N+=1
:restored_counted
if %NCAND% leq 1 goto :all_done
if "%LCSAS_ANOTHER_SET%"=="0" goto :all_done
if %RESTORED_N% geq %NCAND% goto :all_done
set "AN_EMPTY=0"
:another_ask
set "ANOTHER_ANS="
echo.
set /p "ANOTHER_ANS=Restore another backup set from these discs? [y/N]: "
if /i "!ANOTHER_ANS!"=="y" goto :another_set
if /i "!ANOTHER_ANS!"=="yes" goto :another_set
if /i "!ANOTHER_ANS!"=="n" goto :all_done
if /i "!ANOTHER_ANS!"=="no" goto :all_done
if /i "!ANOTHER_ANS!"=="q" goto :all_done
if not defined ANOTHER_ANS set /a AN_EMPTY+=1
if %AN_EMPTY% geq 3 goto :all_done
echo Please type y or n, then ENTER.
goto :another_ask
:all_done
REM The pack cache is no longer needed.  Only remove a folder this
REM script chose; one named in LCSAS_PACK_CACHE_DIR stays.
if defined CACHE_SET_HERE rmdir /s /q "!LCSAS_PACK_CACHE_DIR!" 2>nul
REM Nothing is left to carry on, so the launcher on the Desktop goes.
REM It ended its own batch with (goto) before it ran this copy, so it
REM can be deleted while this copy runs.  The one in TOOLS goes with
REM the folder.
if defined DESK_LAUNCHER del /f /q "!DESK_LAUNCHER!" >nul 2>nul
REM Relocated, this copy runs from TOOLS and cannot delete it: .done
REM tells the copy on the disc (or the launcher) to, once this copy has
REM returned (#609).  Not relocated, the run kept its pack cache, its
REM catalog copy and any metadata\ it merged (#605) in TOOLS\in-place,
REM which goes; then the tools folder goes too if nothing else is in it
REM (a stopped restore's files stay, and .lcsas-tools with them).
REM Tier 2's folder goes first, its junction by itself (:t2_clear).  Should
REM it still be there, nothing below deletes the folder that holds it
REM with rmdir /s: no .done, and in-place\ stays.  rmdir /s does not go
REM through a junction on Windows; this holds whatever cmd does.
REM TOOLS is TOOLS_TOP (relocated) or TOOLS_TOP\in-place: both are
REM cleared and checked, since an earlier run of the other kind may have
REM left one, and .done (relocated) deletes all of TOOLS_TOP.
call :t2_clear "%TOOLS_TOP%"
call :t2_clear "%TOOLS_TOP%\in-place"
set "T2_LEFT="
set "CLOSE_ELSE="
if exist "%TOOLS_TOP%\tier2-repo\" set "T2_LEFT=1"
if exist "%TOOLS_TOP%\in-place\tier2-repo\" set "T2_LEFT=1"
if not defined LCSAS_RELOCATED goto :all_done_in_place
if defined T2_LEFT goto :all_done_t2_left
(2>nul > "%TOOLS%\.done" echo.) 2>nul
set "CLOSE_DIR=!TOOLS!"
set "CLOSE_SAYS=is removed once you press a key here"
set "CLOSE_ELSE=1"
goto :all_done_end
:all_done_t2_left
set "CLOSE_DIR=!TOOLS!"
set "CLOSE_SAYS=was kept: the link in its tier2-repo folder could not be removed"
goto :all_done_end
:all_done_in_place
REM The tools line only for a folder there was (pre-tag review D2-7: a
REM run that could not make it, STAYING_ON_DISC, said it "was
REM removed"); "holds other files" only when it does (D3-2).
set "CLOSE_DIR="
if exist "!TOOLS_TOP!\" set "CLOSE_DIR=!TOOLS_TOP!"
if not defined T2_LEFT if /i "!TOOLS!"=="!TOOLS_TOP!\in-place" rmdir /s /q "!TOOLS!" 2>nul
del /f /q "!TOOLS_TOP!\.lcsas-tools" >nul 2>nul
rmdir "!TOOLS_TOP!" >nul 2>nul
set "TT_FULL="
if exist "!TOOLS_TOP!\" for /f "delims=" %%F in ('dir /b /a "!TOOLS_TOP!" 2^>nul ^<nul') do set "TT_FULL=1"
if defined TT_FULL call :claim_tools "%TOOLS_TOP%"
set "CLOSE_SAYS=was removed"
if exist "!TOOLS_TOP!\" set "CLOSE_SAYS=is empty but could not be removed; you may delete it"
if defined TT_FULL set "CLOSE_SAYS=was kept: it holds other files"
:all_done_end
REM #1002: the run ended after a complete restore with no closing line.
REM Not after a restore that could not restore every entry (PARTIAL).
REM Relocated, the folder goes once this copy has returned (.done), after
REM the pause below: a window closed at the pause leaves it (#1227), and
REM the line says so (CLOSE_ELSE).
REM Run from the disc itself (STAYING_ON_DISC, or LCSAS_NO_RELOCATE=1
REM with this script on a disc it cannot write to), cmd still reads
REM this file from the disc until the window closes (pre-tag review
REM D2-7): the disc comes out after that.
if defined PARTIAL goto :all_done_said
set "ON_DISC="
if defined STAYING_ON_DISC set "ON_DISC=1"
if defined LCSAS_RELOCATED goto :all_done_where
if defined ON_DISC goto :all_done_where
if /i not "%LCSAS_NO_RELOCATE%"=="1" goto :all_done_where
set "SOD_PROBE=%~dp0lcsas-probe-%RANDOM%.tmp"
(2>nul > "%SOD_PROBE%" echo.) 2>nul
if not exist "%SOD_PROBE%" set "ON_DISC=1"
del "%SOD_PROBE%" 2>nul
:all_done_where
echo.
if defined ON_DISC echo The restore is finished.  Take the disc out once this window has closed.
if not defined ON_DISC echo The restore is finished.  You may take the disc out of the drive.
if defined CLOSE_DIR echo The tools folder ^(!CLOSE_DIR!^) !CLOSE_SAYS!.
if defined CLOSE_ELSE echo If you close the window instead, you may delete that folder yourself.
:all_done_said
pause
if defined PARTIAL exit /b 4
exit /b 0

REM Reached only via `goto` from :restore_done: the reader wants another
REM backup set.  Back to the menu, which shows every set again; the next
REM one asks for its folder and its password.
:another_set
set "ANOTHER_PASS=1"
REM The next set's default folder is <first set's folder>-<set>, as in
REM restore.sh (#1008): the folder just restored into is the base, unless
REM --restore-folder gave one; a third set keeps the first set's.
if not defined FOLDER_BASE call :base_from_target
set "PARTIAL="
set "LCSAS_BACKUP_SET="
set "SNAP=latest"
set "RESUME="
set "RESUME_TARGET="
goto :choose_set

REM ----- Subroutines --------------------------------------------------

:has_bang
REM HAS_BANG = 1 when the variable named %1 holds a "!" (#1076).  Its
REM value is read with `call set`, in a scope without delayed expansion,
REM where the "!" is not taken out first.  Not for /f over ('set %1'):
REM the wine on the CI runner opens 'set as a file there.
setlocal disabledelayedexpansion
set "HB_V="
set "HB="
if not defined %~1 goto :hb_done
call set "HB_V=%%%~1%%"
if not defined HB_V goto :hb_done
REM Quotes out first: a typed "C:\my folder" must not break the if.
set "HB_V=%HB_V:"=%"
if not defined HB_V goto :hb_done
if not "%HB_V:!=%"=="%HB_V%" set "HB=1"
:hb_done
endlocal & set "HAS_BANG=%HB%"
goto :eof

:args_bang
REM ARGS_BANG = 1 when an argument holds a "!" (#1076).  Called in a
REM scope without delayed expansion, so %1 still has it.
set "ARGS_BANG="
:ab_next
if "%~1"=="" goto :eof
set "AB_V=%~1"
if not "%AB_V:!=%"=="%AB_V%" set "ARGS_BANG=1"
shift
goto :ab_next

:base_from_target
REM FOLDER_BASE = TARGET, the folder just restored into, less a
REM "-<set>" at its end for the set just restored (#1047), as restore.sh
REM finds its base.  A restore of a second set that stopped and was
REM carried on ("Resume LCSAS restore.bat") went into <base>-<set>, and
REM the run that carries it on does not know <base>: the third set's
REM default was <base>-<set>-<third set>.  The !...! values are compared
REM after cmd has read the line, so no quote or other sign in a folder
REM or a set name can break it.  The length of "-<set>" is counted
REM first, then one cut: a for /l variable inside !TARGET:~-N! is not
REM substituted by wine, a %~1 is everywhere.  The count stops at the
REM "#" put after it, as wine gives back the whole of a one-letter
REM value for !V:~1! where cmd gives nothing.
set "FOLDER_BASE=!TARGET!"
set "BT_SUF=-!SET_NAME!"
set "BT_S=!BT_SUF!#"
set "BT_LEN=0"
:bt_count
if "!BT_S!"=="#" goto :bt_counted
set "BT_S=!BT_S:~1!"
set /a BT_LEN+=1
if !BT_LEN! lss 400 goto :bt_count
:bt_counted
set "BT_S="
call :bt_cut !BT_LEN!
if not defined FOLDER_BASE set "FOLDER_BASE=!TARGET!"
set "BT_SUF="
set "BT_LEN="
goto :eof

:bt_cut
REM %1 = the length of BT_SUF.
if /i "!TARGET:~-%~1!"=="!BT_SUF!" set "FOLDER_BASE=!TARGET:~0,-%~1!"
goto :eof

:marker_read
REM MR_ANY = the restore folder's marker, MARKER, names a backup set;
REM MR_SAME = one of them is this one, SET_ID (#953).  Read line by line
REM with for /f (which skips empty lines), not findstr /x or /r, which
REM wine's findstr does not take.
set "MR_ANY="
set "MR_SAME="
if not exist "%MARKER%" goto :eof
for /f "usebackq delims=" %%L in ("%MARKER%") do call :marker_line "%%L"
goto :eof
:marker_line
REM %~1 = a line of the marker.
set "MR_ANY=1"
if "%~1"=="%SET_ID%" set "MR_SAME=1"
goto :eof

:parse_args
REM %* = this script's arguments (#925).  SNAP = the ID of --snapshot ID
REM (latest when none); SNAP_BAD = 1 when the ID is missing, or holds
REM anything but 0-9 and a-f: it goes on the lcsas-restore.exe command
REM line.  --backup-set NAME sets LCSAS_BACKUP_SET, and --restore-folder DIR
REM sets FOLDER_ARG and FOLDER_BASE, --password-file FILE sets
REM LCSAS_PASSWORD_FILE, as restore.sh takes it (#953) (ARG_MISSING = the
REM flag, without its value).  The retired --repo and --target set ARG_OLD and ARG_OLD_NEW.
REM --resume and --check-disc IMAGE are read where they are used, and
REM only as the first argument; the IMAGE is checked there.  Any other
REM word: ARG_BAD = it, and the rest is not read.  Flat, with goto: a
REM shift inside a ( ) block does not change %~1 in that block.
set "PA_FIRST=1"
:pa_next
if "%~1"=="" goto :eof
if /i "%~1"=="--snapshot" goto :pa_snapshot
if /i "%~1"=="--backup-set" goto :pa_repo
if /i "%~1"=="--restore-folder" goto :pa_folder
if /i "%~1"=="--password-file" goto :pa_password_file
if /i "%~1"=="--list-snapshots" goto :pa_list
if /i "%~1"=="--repo" goto :pa_old_repo
if /i "%~1"=="--target" goto :pa_old_target
if defined PA_FIRST if /i "%~1"=="--resume" goto :pa_resume
if defined PA_FIRST if /i "%~1"=="--check-disc" goto :pa_check_disc
set "ARG_BAD=%~1"
goto :eof
:pa_resume
set "PA_FIRST="
shift
goto :pa_next
:pa_check_disc
set "PA_FIRST="
shift
shift
goto :pa_next
:pa_repo
set "PA_FIRST="
if "%~2"=="" goto :pa_repo_missing
set "LCSAS_BACKUP_SET=%~2"
shift
shift
goto :pa_next
:pa_repo_missing
set "ARG_MISSING=--backup-set"
goto :eof
:pa_folder
set "PA_FIRST="
if "%~2"=="" goto :pa_folder_missing
set "FOLDER_ARG=%~2"
set "FOLDER_BASE=%~2"
shift
shift
goto :pa_next
:pa_folder_missing
set "ARG_MISSING=--restore-folder"
goto :eof
:pa_password_file
set "PA_FIRST="
if "%~2"=="" goto :pa_password_file_missing
REM As a full path.  The copy in the tools folder gets the same words
REM but runs from %SystemDrive%\, where a file named without its folder
REM is another file: the relaunch line hands the full path over in
REM LCSAS_PASSWORD_FILE_ARG, and the copy takes that.  Not LCSAS_PASSWORD_FILE:
REM the reader may have set it to another file, and the word on the
REM command line wins (#1219).
set "LCSAS_PASSWORD_FILE=%~f2"
if defined LCSAS_RELOCATED if defined LCSAS_PASSWORD_FILE_ARG set "LCSAS_PASSWORD_FILE=!LCSAS_PASSWORD_FILE_ARG!"
set "PWFILE_ARG=!LCSAS_PASSWORD_FILE!"
shift
shift
goto :pa_next
:pa_password_file_missing
set "ARG_MISSING=--password-file"
goto :eof
:pa_list
set "PA_FIRST="
set "LIST_SNAPSHOTS=1"
shift
goto :pa_next
:pa_old_repo
set "ARG_OLD=--repo"
set "ARG_OLD_NEW=--backup-set"
goto :eof
:pa_old_target
set "ARG_OLD=--target"
set "ARG_OLD_NEW=--restore-folder"
goto :eof
:pa_snapshot
set "PA_FIRST="
set "SNAP=%~2"
shift
shift
if not defined SNAP (
    set "SNAP_BAD=1"
    goto :eof
)
if /i "!SNAP!"=="latest" (
    set "SNAP=latest"
    goto :pa_next
)
REM What is left once every 0-9 and a-f (any case) is taken out must be
REM nothing.  One letter at a time, in a call: wine's cmd neither
REM expands !SNAP! in a for /f string nor !VAR:x=! in a for body.
set "SNAP_LEFT=!SNAP!"
for %%H in (0 1 2 3 4 5 6 7 8 9 a b c d e f) do call :strip_hex %%H
if defined SNAP_LEFT set "SNAP_BAD=1"
goto :pa_next

:arg_usage
REM The arguments restore.bat takes, after an argument it refused.
echo.
echo restore.bat takes no argument for an ordinary restore: double-click
echo it, or run it on its own, and it asks its questions.  It also takes:
echo    --backup-set NAME  restore the backup set NAME ^(its name or its id^)
echo    --restore-folder DIR  restore into the folder DIR
echo    --snapshot ID      restore that snapshot, not the latest one
echo    --password-file FILE  the password is in the file FILE
echo    --list-snapshots   list the backup set's snapshots, restore nothing
echo    --check-disc IMAGE check a disc image for damage, and repair it
echo See RESTORE_WINDOWS.txt.
goto :eof

:default_from_base
REM DEFAULT_TARGET = the --restore-folder folder, a dash and the set's
REM name, for another set (#934).  A trailing backslash is taken off.
set "DFB=!FOLDER_BASE!"
:dfb_strip
if defined DFB if "!DFB:~-1!"=="\" (
    set "DFB=!DFB:~0,-1!"
    goto :dfb_strip
)
if defined DFB set "DEFAULT_TARGET=!DFB!-!SET_NAME!"
goto :eof

:strip_hex
REM %~1 = one hex letter: take it out of SNAP_LEFT.
if defined SNAP_LEFT set "SNAP_LEFT=!SNAP_LEFT:%~1=!"
goto :eof

:write_pw
REM Write PW_VALUE into PWFILE, then forget it.  `echo !PW_VALUE!` runs
REM a password of exactly "on", "off" or "/?" as an echo argument and
REM writes no password (#482).  Those three go through `set /p`, which
REM writes them as-is (without a newline).  Not `echo(`: Windows takes
REM it, but wine writes a literal "(" and the wine tests drive this
REM script.
REM
REM #1062: the file is written in UTF-8, the bytes the password was set
REM with (tier 1 hashes the bytes of the file's first line).  cmd writes
REM redirected text in the code page it knew when it began the line: OEM
REM 850 or 437, so a u-umlaut was written as 81, not C3 BC, and never
REM accepted.  `chcp 65001` on the same line did not help (Windows 11, the
REM rc17 drill): this cmd still wrote 81.  A cmd STARTED after chcp writes
REM UTF-8, so a child does the write.  It gets the password in its
REM environment (PW_VALUE), and its /v:on expands it after the line is
REM parsed, so no character of it acts: ^! below reaches the child as !.
REM All on one line, so this cmd reads no line of this file while 65001 is
REM active (Windows 7 cmd stopped running a batch file in 65001).
REM As before (:wp_as_is): the three words above, no code page read
REM (wine's chcp says 0), and a child that wrote nothing.
del /f /q "%PWFILE%" >nul 2>nul
set "PW_PLAIN_ECHO=1"
if /i "!PW_VALUE!"=="on" set "PW_PLAIN_ECHO="
if /i "!PW_VALUE!"=="off" set "PW_PLAIN_ECHO="
if "!PW_VALUE!"=="/?" set "PW_PLAIN_ECHO="
call :cp_save
if not defined CP_OLD goto :wp_as_is
if not defined PW_PLAIN_ECHO goto :wp_as_is
(chcp 65001 >nul & cmd /d /v:on /c "(echo ^!PW_VALUE^!)>"^!PWFILE^!"" <nul 2>nul & chcp !CP_OLD! >nul)
if exist "%PWFILE%" goto :wp_written
:wp_as_is
if defined PW_PLAIN_ECHO (
    > "%PWFILE%" echo !PW_VALUE!
) else (
    > "%PWFILE%" <nul set /p "=!PW_VALUE!"
)
:wp_written
set "PW_PLAIN_ECHO="
set "PW_VALUE="
goto :eof

:cp_save
REM CP_OLD = the number of the active code page, from chcp's one line
REM ("Active code page: 850." -- in any language: the digits after the
REM colon), to set it back after a switch to 65001 (#1062).  Unset when
REM there is no such number, when it is 0 (wine), or when it is 65001
REM already: then nothing is switched.  CP_NOW = the same number, 65001
REM too, for "Resume LCSAS restore.bat".
set "CP_LINE="
for /f "delims=" %%A in ('chcp 2^>nul ^<nul') do set "CP_LINE=%%A"
call :cp_parse
set "CP_LINE="
goto :eof

:cp_parse
REM CP_LINE (chcp's line) to CP_OLD; see :cp_save.  %CP_LINE%, not
REM !CP_LINE!: wine's for /f does not expand !VAR! there.
set "CP_OLD="
set "CP_NOW="
if not defined CP_LINE goto :eof
for /f "tokens=2 delims=:" %%A in ("%CP_LINE%") do set "CP_OLD=%%A"
if not defined CP_OLD goto :eof
set "CP_OLD=!CP_OLD: =!"
set "CP_OLD=!CP_OLD:.=!"
call :sp_digits CP_OLD
if not defined CP_OLD goto :eof
if "!CP_OLD!"=="0" set "CP_OLD="
set "CP_NOW=!CP_OLD!"
if "!CP_OLD!"=="65001" set "CP_OLD="
goto :eof

:claim_tools
REM %~1 = the tools folder.  Make it, and write .lcsas-tools in it: the
REM folder is the restore's own, so it may be deleted once the restore
REM has finished (see "The tools folder" above).
if not exist "%~1\" mkdir "%~1" 2>nul
if exist "%~1\.lcsas-tools" goto :eof
(2>nul > "%~1\.lcsas-tools" echo restore.bat made this folder; it deletes it once the restore is done.) 2>nul
goto :eof

:space_check
REM Sets SPACE_SHORT, and says which drive is short, when a drive has
REM less free space than the restore needs.  Sizes are in MB of 1000000
REM bytes: set /a counts only to 2147483647.
set "SPACE_SHORT="
set "SP_WHOLE="
set "SP_HUGE="
if not defined CATALOG_ARG goto :eof
set "SP_BIN=%RECOVERY%\bin\%ARCH%\lcsas-restore.exe"
if not defined T1_HERE goto :eof
REM The chosen set's size; else, SP_WHOLE, the size of every set.
for %%I in ("%REPO%") do set "SP_ID=%%~nxI"
call :sp_pending --repo-id "%SP_ID%"
if defined SP_MIB goto :sp_sized
if not defined SP_N goto :sp_unknown
call :sp_pending
if not defined SP_MIB goto :eof
set "SP_WHOLE=1"
:sp_sized
REM %SP_MIB%, not !SP_MIB!: wine's for /f does not expand !VAR! there.
for /f "delims=." %%M in ("%SP_MIB%") do set "SP_MIB=%%M"
call :sp_digits SP_MIB
if not defined SP_MIB goto :eof
REM 9 digits or more (100 TB) would not fit set /a below: anything but
REM zeros before the last 8 digits.  (Not the ninth digit alone: that is
REM 0 in 4000000000, 4000 TB.)  Padded first: wine gives the whole value
REM for !V:~0,-8! of a shorter one; %SP_P%, as %SP_MIB% above.
set "SP_P=000000000!SP_MIB!"
set "SP_P=!SP_P:~0,-8!"
set "SP_BIG="
for /f "delims=0" %%M in ("%SP_P%") do set "SP_BIG=1"
if defined SP_BIG goto :sp_huge
REM Rounded up (the digits after the point went above).
set /a "SP_REQ=SP_MIB + 1"
REM What each still needs.
set "SP_USED=0"
if defined TARGET_RESUMED call :sp_used "%TARGET%" SP_USED
set /a "SP_TNEED=SP_REQ - SP_USED"
if !SP_TNEED! lss 0 set "SP_TNEED=0"
set "SP_CDIR="
if defined CACHE_OK set "SP_CDIR=%LCSAS_PACK_CACHE_DIR%"
set "SP_CNEED=0"
if defined SP_CDIR call :sp_used "%SP_CDIR%" SP_USED
if defined SP_CDIR set /a "SP_CNEED=SP_REQ - SP_USED"
if !SP_CNEED! lss 0 set "SP_CNEED=0"
REM The same drive letter: one drive holds both.
for %%I in ("%TARGET%") do set "SP_TDRV=%%~dI"
set "SP_CDRV="
if defined SP_CDIR for %%I in ("%SP_CDIR%") do set "SP_CDRV=%%~dI"
if not defined SP_CDIR goto :sp_apart
if not "!SP_TDRV:~1!"==":" goto :sp_apart
if /i not "!SP_TDRV!"=="!SP_CDRV!" goto :sp_apart
set /a "SP_NEED=SP_TNEED + SP_CNEED"
call :sp_short "%TARGET%" !SP_NEED!
if not defined SP_WAS_SHORT goto :eof
call :sp_human !SP_TNEED! SP_T_TXT
call :sp_human !SP_CNEED! SP_C_TXT
echo     !SP_T_TXT! for the restored files, and !SP_C_TXT! for the pack
echo     cache in !SP_CDIR!, on the same drive.
goto :eof
:sp_apart
call :sp_short "%TARGET%" !SP_TNEED!
if defined SP_CDIR call :sp_short "%SP_CDIR%" !SP_CNEED!
goto :eof
:sp_huge
REM Too big to count (#927): up to rc10 the check was skipped without a
REM word, where restore.sh asks.  Say so, and ask as for a short drive
REM (SPACE_SHORT); SP_HUGE changes what is said around the question.
REM The size in TB, from the MB with their last 6 digits dropped, when
REM that is not too long a number.
set "SP_TB_TXT=100 TB or more"
set "SP_T=!SP_MIB:~0,-6!"
set "SP_P=000000000!SP_T!"
if not "!SP_P:~-10,1!"=="0" goto :sp_huge_say
set "SP_TB_TXT=about !SP_T! TB"
:sp_huge_say
REM !SP_DIR!, not %TARGET%: a folder name may hold an ampersand.
set "SP_DIR=%TARGET%"
echo restore.bat: The catalog says this restore needs !SP_TB_TXT!.
echo restore.bat cannot check the free space at !SP_DIR! for a size
echo this large.
set "SPACE_SHORT=1"
set "SP_HUGE=1"
goto :eof
:sp_unknown
REM #951: lcsas-restore.exe printed no total: it could not read the
REM catalog.  Say so; the restore goes on without the check.
echo restore.bat: could not work out the size of this restore: the
echo catalog cannot be read.  The free space is not checked.
goto :eof

:sp_pending
REM sp_pending [--repo-id ID]: SP_MIB = the size in MB of the packs
REM lcsas-restore.exe --list-pending-packs counts; unset when it counts
REM no pack or prints no total.  SP_N = the number of packs; unset when
REM it prints no total (#951: it could not read the catalog).  "Total: 4
REM packs, 0.2 MB. They are on 2 discs; some hold the same packs." -- MB
REM of 1000000 bytes, each pack counted once.  --repo and
REM --password-file must be given, but are not read.
set "SP_MIB="
set "SP_N="
set "SP_OUT=%TOOLS%\pending-packs.txt"
"%SP_BIN%" --repo "%REPO%" --password-file NUL --catalog "%CATALOG_COPY%" --list-pending-packs %* >"%SP_OUT%" 2>nul <nul
if exist "%SP_OUT%" for /f "usebackq tokens=1,2,4" %%A in ("%SP_OUT%") do if "%%A"=="Total:" (set "SP_N=%%B" & set "SP_MIB=%%C")
del /f /q "%SP_OUT%" >nul 2>nul
if "%SP_N%"=="0" set "SP_MIB="
goto :eof

:sp_short
REM sp_short FOLDER NEED_MB: says so, and sets SPACE_SHORT and
REM SP_WAS_SHORT, when the drive of FOLDER has less than NEED_MB free.
REM Free space that cannot be read is not short.
set "SP_WAS_SHORT="
set "SP_LAST="
for /f "delims=" %%L in ('dir /-c /ad "%~1" 2^>nul ^<nul') do set "SP_LAST=%%L"
call :sp_lastnum SP_FREE
if not defined SP_FREE goto :eof
call :sp_mb SP_FREE
if !SP_FREE! geq %~2 goto :eof
call :sp_human %~2 SP_NEED_TXT
call :sp_human !SP_FREE! SP_FREE_TXT
REM !SP_DIR!, not %~1: a folder name may hold an ampersand.
set "SP_DIR=%~1"
echo restore.bat: Need about !SP_NEED_TXT! free at !SP_DIR!; only !SP_FREE_TXT! available.
set "SPACE_SHORT=1"
set "SP_WAS_SHORT=1"
goto :eof

:sp_used
REM sp_used FOLDER VAR: VAR = MB of the files in FOLDER and below, 0
REM when that cannot be read.  dir /s ends with the total of the files,
REM then the free-space line.
set "%~2=0"
set "SP_LAST="
set "SP_PREV="
for /f "delims=" %%L in ('dir /s /-c /a-d "%~1" 2^>nul ^<nul') do (
    set "SP_PREV=!SP_LAST!"
    set "SP_LAST=%%L"
)
set "SP_LAST=!SP_PREV!"
call :sp_lastnum SP_BYTES
if not defined SP_BYTES goto :eof
call :sp_mb SP_BYTES
set "%~2=!SP_BYTES!"
goto :eof

:sp_lastnum
REM VAR = the last word of SP_LAST that is all digits ("3 Dir(s)
REM 59672178688 bytes free", in any language).  Unset when none is.
REM The brackets go first: the line is expanded as the for is read.
set "%~1="
if not defined SP_LAST goto :eof
set "SP_LAST=!SP_LAST:(= !"
set "SP_LAST=!SP_LAST:)= !"
for %%W in (%SP_LAST%) do (
    set "SP_W=%%W"
    call :sp_digits SP_W
    if defined SP_W set "%~1=!SP_W!"
)
goto :eof

:sp_digits
REM Unsets VAR unless it is all digits.
if not defined %~1 goto :eof
set "SP_DG=!%~1!"
for /f "delims=0123456789" %%x in ("%SP_DG%") do set "%~1="
goto :eof

:sp_mb
REM VAR, a count of bytes, becomes MB (rounded down); 999999999 when
REM it is a petabyte or more.
set "SP_N=!%~1:~0,-6!"
if not defined SP_N set "SP_N=0"
for /f "tokens=* delims=0" %%x in ("%SP_N%") do set "SP_N=%%x"
if not defined SP_N set "SP_N=0"
REM 10 digits or more: padded first, as for SP_MIB above.
set "SP_P=0000000000!SP_N!"
if not "!SP_P:~-10,1!"=="0" set "SP_N=999999999"
set "%~1=!SP_N!"
goto :eof

:sp_human
REM sp_human MB VAR: VAR = "N MB", or "N.N GB" from 1000 MB.
if %~1 lss 1000 (set "%~2=%~1 MB" & goto :eof)
set /a "SP_G=%~1 / 1000, SP_D=(%~1 %% 1000) / 100"
set "%~2=!SP_G!.!SP_D! GB"
goto :eof

:use_tools
REM Make the tools folder (TOOLS_TOP, with .lcsas-tools) and TOOLS, its
REM in-place\ for a run that does not relocate, before the first file
REM goes in.
if not exist "%TOOLS_TOP%\.lcsas-tools" call :claim_tools "%TOOLS_TOP%"
if not exist "%TOOLS%\" mkdir "%TOOLS%" 2>nul
goto :eof

:archive_id
REM ARCHIVE_ID = when the META disc this script runs from was made: the
REM "created_at" of its volume_info.json, nothing without one.  The tools
REM folder keeps it in archive.txt, and only a run from the very same
REM META disc uses that folder as it is.
set "ARCHIVE_ID="
if not defined SRC_ROOT goto :eof
for %%I in ("%SRC_ROOT%\..") do set "AI_JSON=%%~fI"
if not "%AI_JSON:~-1%"=="\" set "AI_JSON=%AI_JSON%\"
set "AI_JSON=%AI_JSON%volume_info.json"
if not exist "%AI_JSON%" goto :eof
for /f "tokens=1,* delims=:" %%A in ('findstr /c:"created_at" "%AI_JSON%" 2^>nul') do if not defined ARCHIVE_ID set "ARCHIVE_ID=%%B"
if not defined ARCHIVE_ID goto :eof
set "ARCHIVE_ID=!ARCHIVE_ID:"=!"
set "ARCHIVE_ID=!ARCHIVE_ID: =!"
set "ARCHIVE_ID=!ARCHIVE_ID:,=!"
goto :eof

:new_shares_dir
REM SH_DIR = a new, empty folder under %TEMP% for share card files, or
REM nothing when it cannot be made.
set "SH_DIR=%TEMP%\lcsas-shares-%RANDOM%%RANDOM%"
rmdir /s /q "%SH_DIR%" 2>nul
mkdir "%SH_DIR%" 2>nul
if not exist "%SH_DIR%\" set "SH_DIR="
goto :eof

:shares_dir_unread
REM Card file SH_N of LCSAS_SHARES_DIR could not be copied (#1062): a name
REM with letters the window's code page does not have comes out of dir
REM as another name.  Said, with the name as it came out, and not
REM counted, so the other cards are still combined.
echo [lcsas-restore] cannot read this card file in LCSAS_SHARES_DIR; it is left out:
echo                 !SH_NAME_%SH_N%!
echo                 Rename it with plain letters and digits, card1.txt for one.
set /a SH_N-=1
goto :eof

:shares_dir_one
REM %1 = the number of a card file copied from LCSAS_SHARES_DIR into
REM SH_DIR.  It is checked alone: 0 or 1 keeps it (SH_ARGS, SH_KEPT); 3,
REM a mistake in it, leaves it out and says which file; anything else
REM means lcsas-shares.exe does not work here (SH_BROKEN = the code).
if defined SH_BROKEN goto :eof
pushd "%SH_DIR%"
"%KS_EXE%" "card%1.txt" >nul 2> "one.txt" <nul
set "SH_RC=%ERRORLEVEL%"
popd
if "%SH_RC%"=="0" goto :shares_dir_keep
if "%SH_RC%"=="1" goto :shares_dir_keep
if not "%SH_RC%"=="3" set "SH_BROKEN=%SH_RC%"
if not "%SH_RC%"=="3" goto :eof
echo [lcsas-restore] leaving out !SH_NAME_%1!: it has a mistake:
type "%SH_DIR%\one.txt"
goto :eof
:shares_dir_keep
set /a SH_KEPT+=1
set "SH_ARGS=!SH_ARGS! card%1.txt"
goto :eof

:find_listing
REM %~1 = a backup set's id.  As :find_newest, among the data discs
REM whose copy of that set lists a backup only (#1313): NEWEST_ROOT and
REM NEWEST_LABEL = the newest of those; nothing when none lists one.
set "FN_SET=%~1"
goto :find_newest_go

:find_newest
REM DATA_SEEN = a drive D: to Z: holds a data disc.  NEWEST_ROOT ("E:\")
REM and NEWEST_LABEL = the one whose label is newest, by year, then by
REM number (C2); nothing when no data disc has a label.
set "FN_SET="
:find_newest_go
set "DATA_SEEN="
set "FOREIGN_ROOT="
set "NEWEST_ROOT="
set "NEWEST_LABEL="
set "NEWEST_Y=-1"
set "NEWEST_S=-1"
for %%L in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do call :consider_disc %%L
goto :eof

:consider_disc
REM %1 = a drive letter.  A data disc, as for tier 1's search list below:
REM a data\ folder and a metadata\ folder, or a volume_info.json and no
REM recovery\scripts\restore.bat (that is a META disc).  A data\ folder
REM alone is not one (#1175): a second partition, USB disk or share with
REM a folder named Data counted as a data disc with no label, and the
REM newest data disc was then not asked for.  restore.sh, too, takes a
REM folder for a disc only when it holds metadata/.
set "CD_DATA="
if exist "%1:\data\" if exist "%1:\metadata\" set "CD_DATA=1"
if exist "%1:\volume_info.json" if not exist "%1:\recovery\scripts\restore.bat" set "CD_DATA=1"
if not defined CD_DATA goto :eof
REM A disc of another archive (#952): FOREIGN_ROOT = the first one.
call :disc_foreign "%1:\"
if not defined DF_FOREIGN goto :consider_ours
if not defined FOREIGN_ROOT set "FOREIGN_ROOT=%1:\"
goto :eof
:consider_ours
set "DATA_SEEN=1"
call :read_label "%1:\"
if not defined RL_LABEL goto :eof
call :parse_label
if not defined PL_YEAR goto :eof
if not defined FN_SET goto :consider_rank
REM :find_listing: only a disc whose copy of that set lists a backup.
if not exist "%1:\metadata\%FN_SET%\keys\" goto :eof
if not exist "%1:\metadata\%FN_SET%\index\" goto :eof
call :snapshots_listed "%1:\metadata\%FN_SET%"
if not defined SL_ANY goto :eof
:consider_rank
if %PL_YEAR% lss %NEWEST_Y% goto :eof
if %PL_YEAR% gtr %NEWEST_Y% goto :consider_take
if %PL_SEQ% lss %NEWEST_S% goto :eof
if %PL_SEQ% gtr %NEWEST_S% goto :consider_take
REM The same label on two discs (a disc and a copy of it, say): the one
REM whose catalog.db is newer, as restore.sh ranks them (C2, #605).
REM Else the first, by drive letter.
call :file_newer "%1:\catalog.db" "!NEWEST_ROOT!"
if not defined FN_NEWER goto :eof
:consider_take
set "NEWEST_ROOT=%1:\"
set "NEWEST_LABEL=!RL_LABEL!"
set "NEWEST_Y=%PL_YEAR%"
set "NEWEST_S=%PL_SEQ%"
goto :eof

:disc_foreign
REM %~1 = a disc root ("E:\").  DF_FOREIGN = 1 when it holds backup sets
REM and none of them is this archive's (#952).  A disc carries no
REM archive id (the owner's decision on #952): an archive is known by its
REM sets' ids, which every disc carries as metadata\<id>\.  This
REM archive's sets are those of the META disc (or its copy in the tools
REM folder, DISC_ROOT_S) and, once merged, of the tools folder's copy.  A
REM META disc that carries none says nothing: then the first data disc
REM accepted defines the archive, as its sets are merged.
REM A retired set (#992) is this archive's too: its id is in the
REM retired-set list (:retired_file).  DF_ALLRET = 1 when every set on the
REM disc is a retired one.
REM And a disc whose own retired-set list names one of this archive's sets
REM is this archive's (#1218): with an old META disc whose sets were all
REM retired since, a newer data disc shares none with it.
set "DF_FOREIGN="
set "DF_ANY="
set "DF_OURS="
set "DF_KNOWN="
set "DF_RET="
set "DF_LIVE="
set "DF_ALLRET="
for /f "delims=" %%T in ('dir /ad /b "%DISC_ROOT_S%metadata" 2^>nul ^<nul') do set "DF_KNOWN=1"
if defined METADATA_SET_HERE for /f "delims=" %%T in ('dir /ad /b "%TOOLS%\metadata" 2^>nul ^<nul') do set "DF_KNOWN=1"
if not defined DF_KNOWN goto :eof
for /f "delims=" %%T in ('dir /ad /b "%~1metadata" 2^>nul ^<nul') do call :df_one "%~1" "%%T"
if defined DF_RET if not defined DF_LIVE set "DF_ALLRET=1"
if defined DF_OURS goto :eof
if defined DF_ANY set "DF_FOREIGN=1"
if not defined DF_FOREIGN goto :eof
call :df_retires "%~1"
if defined DR_OURS set "DF_FOREIGN="
goto :eof
:df_retires
REM %~1 = a disc root.  DR_OURS = 1 when its retired-set list names a set
REM that the META disc, or its copy in the tools folder, holds.
set "DR_OURS="
if not exist "%~1metadata\RETIRED_SETS.txt" goto :eof
for /f "delims=" %%T in ('dir /ad /b "%DISC_ROOT_S%metadata" 2^>nul ^<nul') do if exist "%DISC_ROOT_S%metadata\%%T\keys\" call :df_retires_one "%~1" "%%T"
if defined METADATA_SET_HERE for /f "delims=" %%T in ('dir /ad /b "%TOOLS%\metadata" 2^>nul ^<nul') do if exist "%TOOLS%\metadata\%%T\keys\" call :df_retires_one "%~1" "%%T"
goto :eof
:df_retires_one
REM %~1 = a disc root, %~2 = the id of one of this archive's sets:
REM DR_OURS when a line of the disc's list starts with that id.  Read as
REM :retired_line reads this archive's own list.
for /f "tokens=1 delims=|" %%A in ('findstr /c:"%~2|" "%~1metadata\RETIRED_SETS.txt" 2^>nul ^<nul') do (
    set "DF_A=%%A"
    if "!DF_A!"=="%~2" set "DR_OURS=1"
)
goto :eof
:df_one
REM %~1 = a disc root, %~2 = a folder in its metadata\.
if not exist "%~1metadata\%~2\keys\" goto :eof
set "DF_ANY=1"
if exist "%DISC_ROOT_S%metadata\%~2\keys\" set "DF_OURS=1"
if defined METADATA_SET_HERE if exist "%TOOLS%\metadata\%~2\keys\" set "DF_OURS=1"
call :retired_line "%~2"
if defined RT_HIT set "DF_OURS=1"
if defined RT_HIT set "DF_RET=1"
if not defined RT_HIT set "DF_LIVE=1"
goto :eof

:retired_file
REM RT_FILE = this archive's retired-set list, metadata\RETIRED_SETS.txt
REM (#992): the META disc's (or its copy in the tools folder), else the
REM newest data disc's, merged into the tools folder; nothing when there
REM is none (discs made before the list existed).  What a newer data
REM disc's list adds to it is in retired-from-disc.txt (:take_retired).
set "RT_FILE="
if exist "%DISC_ROOT_S%metadata\RETIRED_SETS.txt" set "RT_FILE=%DISC_ROOT_S%metadata\RETIRED_SETS.txt"
if defined RT_FILE goto :eof
if defined METADATA_SET_HERE if exist "%TOOLS%\metadata\RETIRED_SETS.txt" set "RT_FILE=%TOOLS%\metadata\RETIRED_SETS.txt"
goto :eof

:retired_line
REM %~1 = a backup set's id.  RT_HIT = 1 when the retired-set list names
REM it; RT_LABEL and RT_DATE = the disc to start it from and the date
REM that disc was prepared (nothing when none of its files is on a
REM disc).  A line is "id|label|date|name" (the file's own comment lines
REM say so).  Only the lines with "<id>|" in them reach the for body,
REM and the name, the free text, never does (see :read_marker); findstr
REM with /c only, as wine's findstr takes it.
set "RT_HIT="
set "RT_LABEL="
set "RT_DATE="
call :retired_file
if defined RT_FILE call :retired_find "%~1"
if defined RT_HIT goto :retired_found
REM Not in it: the list a newer data disc gave (:take_retired), in this
REM run or, relocated, in the stopped run this one carries on.
set "RT_FILE="
if defined LCSAS_RELOCATED set "RT_DISC=1"
if defined RT_DISC if exist "%TOOLS%\retired-from-disc.txt" set "RT_FILE=%TOOLS%\retired-from-disc.txt"
if defined RT_FILE call :retired_find "%~1"
if defined RT_HIT goto :retired_found
goto :eof
:retired_find
REM %~1 = the id looked for in RT_FILE.
for /f "tokens=1-3 delims=|" %%A in ('findstr /c:"%~1|" "%RT_FILE%" 2^>nul ^<nul') do (
    set "RT_A=%%A"
    set "RT_B=%%B"
    set "RT_C=%%C"
    if not defined RT_HIT call :retired_one "%~1"
)
goto :eof
:retired_found
REM The label is text from a file on a disc: kept only as :label_ok
REM keeps a disc's label ("-", none, is dropped too).  The date: digits
REM and "-" only.
set "RT_KEEP=!RL_LABEL!"
set "RL_LABEL=!RT_LABEL!"
call :label_ok
set "RT_LABEL=!RL_LABEL!"
set "RL_LABEL=!RT_KEEP!"
if not defined RT_DATE goto :eof
set "_T=!RT_DATE:"=#!"
for /f "delims=0123456789-" %%x in ("0%_T%") do set "RT_DATE="
goto :eof
:retired_one
REM %~1 = the id looked for; RT_A, RT_B, RT_C = a line's first fields.
if not "!RT_A!"=="%~1" goto :eof
set "RT_HIT=1"
set "RT_LABEL=!RT_B!"
set "RT_DATE=!RT_C!"
goto :eof

:copy_retired
REM The META disc's retired-set list (#992) goes into the tools folder
REM with the sets' metadata (META_SRC is the META disc's metadata\).
if not defined META_SRC goto :eof
if not exist "%META_SRC%\RETIRED_SETS.txt" goto :eof
mkdir "%TOOLS%\metadata" 2>nul
copy /Y "%META_SRC%\RETIRED_SETS.txt" "%TOOLS%\metadata\RETIRED_SETS.txt" >nul 2>nul <nul
attrib -r "%TOOLS%\metadata\RETIRED_SETS.txt" >nul 2>nul <nul
goto :eof

:take_retired
REM When the retired-set list of the newest data disc, NEWEST_ROOT, names
REM a set the META disc holds, that set was retired after the META disc
REM was built (#1218).  The META disc's list cannot say so: this disc's
REM list is kept in the tools folder beside it, and :retired_line reads
REM both.
if not defined NEWEST_ROOT goto :eof
call :df_retires "!NEWEST_ROOT!"
if not defined DR_OURS goto :eof
call :use_tools
del /f /q "%TOOLS%\retired-from-disc.txt" >nul 2>nul
copy /Y "!NEWEST_ROOT!metadata\RETIRED_SETS.txt" "!TOOLS!\retired-from-disc.txt" >nul 2>nul <nul
attrib -r "!TOOLS!\retired-from-disc.txt" >nul 2>nul <nul
set "RT_DISC=1"
goto :eof

:say_retired_disc
REM %~1 = the root of a data disc whose sets are all retired (#992):
REM #959's sentence for each of them.
for /f "delims=" %%T in ('dir /ad /b "%~1metadata" 2^>nul ^<nul') do call :say_retired "%~1metadata\%%T" "%%T"
goto :eof

:say_retired
REM %~1 = a backup set's folder, %~2 = its id.  When the set is retired
REM (#992), #959's sentence: the disc to start it from, or the highest
REM one the estate card lists for it (#1019, #1010).  Once a run for
REM each set.  The name is its marker's name_cmd, as the menu shows it,
REM printed with delayed expansion (never run); else its id.  A "-" label
REM (its discs are all out of service, or it was never burned, #1217):
REM one may still be in the drive now, so say to use it.
if defined RTS_SAID_%~2 goto :eof
call :retired_line "%~2"
if not defined RT_HIT goto :eof
set "RTS_SAID_%~2=1"
call :read_marker "%~1"
set "RT_NAME=!MK_NC!"
if not defined RT_NAME set "RT_NAME=%~2"
echo.
echo A retired backup set:
if not defined RT_LABEL echo   !RT_NAME!: retired.  The archive lists no disc in service for it.
if not defined RT_LABEL echo   If you have discs of it, use the highest-numbered one you have
if not defined RT_LABEL echo   as the newest data disc.
if not defined RT_LABEL goto :eof
echo   !RT_NAME!: retired after !RT_DATE!.  Its backups are on the discs
echo   up to !RT_LABEL!.  To restore it,
echo   use !RT_LABEL! as the newest data disc, or, if you do not
echo   have it, the highest-numbered data disc you have that is listed for
echo   it on the estate card.
goto :eof

:say_foreign
REM %~1 = the root of a disc of another archive (#952).
call :read_label "%~1"
echo.
if defined RL_LABEL echo  The disc labelled !RL_LABEL! belongs to a
if not defined RL_LABEL echo  The disc in drive %~d1 belongs to a
echo  different LCSAS archive ^(it has none of this archive's backup
echo  sets^).  Take it out and insert a disc of this archive.
echo  Or this META disc was made for another archive: use the META disc
echo  that was kept with these discs.
goto :eof

:catalog_drive
REM %1 = a drive letter with a catalog.db: CATALOG_PICK, unless the disc
REM is of another archive (#952).
call :disc_foreign "%1:\"
if not defined DF_FOREIGN set "CATALOG_PICK=%1:\catalog.db"
goto :eof

:older_check
REM #952.  The newest data disc in reach, NEWEST_ROOT, may know fewer
REM backups of a set than the copy in hand: the META disc's, or the one
REM read from an earlier disc (merged-from.txt).  It is the authority for
REM the set's snapshots, and they are never merged across discs (a
REM backup the owner removed would come back), but it may be an older
REM disc, or a newer one from which a backup was removed, or one of a
REM location whose discs are behind (#1313: a disc lists only the
REM backups its own location's discs hold in full): the script cannot
REM tell, so it asks.  Snapshot files are named by their content,
REM so the lists compare by name.
REM No key has two meanings there (#1002), in restore.sh's words.  ENTER
REM looks again, for a newer disc put in; the same disc still in is said,
REM and the question asked again.  O uses this disc, and its older
REM backup: OLDER_<id> = its label, for the lines before the restore and
REM in the closing banner; :merge_set keeps it in the tools folder
REM (<id>.older.txt), for the next set's run, a resumed one and a run
REM again from the META disc, as restore.sh's .older-sets.  S: the copy
REM in hand stays for those sets (KEPT_<id>, for the rest of the run),
REM and the drives are looked at again (the disc may have come out).
REM Q: OC_QUIT.  cmd cannot tell an empty answer from the end of its
REM input, so the third empty answer in a row with this disc still in
REM uses it, as O does (OLDER_<id>), as every empty answer did up to
REM rc12, and says so; with no data disc in, the fifth in a row goes on
REM with the copy in hand, as the newest data disc question does: a run
REM whose input has ended does not ask for ever (pre-tag review D2-1,
REM D2-4).  restore.sh does the same since rc14 (#1029 item 7), and
REM reads the end of its input as these empty answers.  Labels are not
REM compared: they are numbered across all locations.
set "OC_QUIT="
if not defined NEWEST_ROOT goto :eof
:older_again
set "OC_ANY="
set "OC_LIST="
set "OC_FROM="
set "OC_MIXED="
set "OC_META="
set "OC_EMPTY=0"
set "OC_NONE=0"
set "OC_LABEL=!NEWEST_LABEL!"
set "OC_ROOT=!NEWEST_ROOT!"
for /f "delims=" %%T in ('dir /ad /b "!NEWEST_ROOT!metadata" 2^>nul ^<nul') do call :older_one "%%T"
if not defined OC_ANY goto :eof
echo  It may be an older disc, or a newer one from which a backup was removed.
REM #1313: or a disc of a location whose discs are behind.
echo  Or the backups it lacks are only on another location's discs.
:older_ask
echo.
REM #1317: the newer backup may be on a lower-numbered disc, one kept
REM at another location.
echo  If you have a newer data disc, or the highest-numbered disc kept at
echo  another location, put it in now.
echo  ENTER: I put in another disc: look again.
echo  O then ENTER: I have neither: restore the OLDER backup on this one.
REM S keeps the copy in hand, which is not always the META disc's: the
REM line says which, as the lines above it do (OC_USE); "the copies
REM named above" when the sets' copies came from different places.
if defined OC_MIXED goto :older_ask_mixed
if defined OC_FROM goto :older_ask_from
set "OC_USE=the copy from the META disc"
echo  S then ENTER: use the copy from the META disc.
goto :older_ask_meta
:older_ask_mixed
set "OC_USE=the copies named above"
goto :older_ask_use
:older_ask_from
set "OC_USE=the copy read from the disc labelled !OC_FROM!"
:older_ask_use
echo  S then ENTER: use !OC_USE!.
REM Owner 2026-12-14 (#1229), as restore.sh: a META disc made before
REM #1176 knows backups made after the newest data disc, whose files
REM may be on no disc; and a backup that added no files is on the META
REM disc and on no data disc.  Said whenever a copy S keeps is the META
REM disc's (OC_META).
if not defined OC_META goto :older_ask_q
:older_ask_meta
echo    The META disc's copy may name a backup that is on no disc.
:older_ask_q
echo  Q then ENTER: quit.
:older_ask_answer
set "OC_ANS="
set /p "OC_ANS=ENTER, O, S or Q: "
if /i "!OC_ANS!"=="q" goto :older_quit
if /i "!OC_ANS!"=="s" goto :older_keep
if /i "!OC_ANS!"=="o" goto :older_look
if not defined OC_ANS goto :older_look
set "OC_EMPTY=0"
echo  Press ENTER, or type O, S or Q, then ENTER.
goto :older_ask
:older_look
REM ENTER or O: what is in the drives now.  Another disc is looked at,
REM whatever was typed (O was about the disc before it).
call :find_newest
if not defined NEWEST_ROOT goto :older_gone
if "!NEWEST_LABEL!"=="!OC_LABEL!" goto :older_same
echo.
echo [lcsas-restore] newest data disc: !NEWEST_LABEL! in drive !NEWEST_ROOT:~0,2!
goto :older_again
:older_same
set "OC_NONE=0"
if defined OC_ANS goto :older_use
set /a OC_EMPTY+=1
if %OC_EMPTY% geq 3 goto :older_tired
echo  No newer data disc found: this is still the disc labelled !OC_LABEL!.
goto :older_ask
:older_tired
REM The disc is used, and so its older backup: as O (pre-tag review
REM D1-4), so that the restore says so before it starts and at its end.
echo  No other disc after three tries, so the OLDER backup on this disc
echo  ^(!OC_LABEL!^) is used.
:older_use
for %%T in (%OC_LIST%) do set "OLDER_%%T=!OC_LABEL!"
goto :eof
:older_gone
REM The disc was taken out and no data disc is in (:find_newest left
REM NEWEST_ROOT empty): asked again.  An empty answer with no disc in
REM counts on its own (OC_NONE): at the fifth in a row the restore goes
REM on with the copy in hand, and says so (pre-tag review D2-4).
if defined OC_ANS goto :older_gone_say
set "OC_EMPTY=0"
set /a OC_NONE+=1
if %OC_NONE% geq 5 goto :older_none
:older_gone_say
echo  No data disc is in a drive now.  Put a data disc in, then press ENTER.
goto :older_ask
:older_none
echo  No data disc after five tries: the restore goes on with !OC_USE!,
echo  and asks for the discs it needs.
goto :eof
:older_keep
for %%T in (%OC_LIST%) do set "KEPT_%%T=1"
echo  Using that copy: the restore asks for the discs it needs.
REM The disc may have come out, or another be in, since the question
REM was asked (pre-tag review D2-3): the drives are read again.  No data
REM disc in: nothing is merged.  Another disc: it is looked at as a disc
REM put in at ENTER is, so its other sets get the same check (the sets
REM kept here are not asked about again).
call :find_newest
if not defined NEWEST_ROOT goto :eof
if "!NEWEST_LABEL!"=="!OC_LABEL!" goto :eof
echo.
echo [lcsas-restore] newest data disc: !NEWEST_LABEL! in drive !NEWEST_ROOT:~0,2!
goto :older_again
:older_quit
set "OC_QUIT=1"
goto :eof

:older_one
REM %~1 = a backup set's folder on the disc NEWEST_ROOT.  When its
REM snapshots are a strict subset of the copy in hand's, say so, and add
REM it to OC_LIST.
set "OS_SRC=!NEWEST_ROOT!metadata\%~1"
if not exist "!OS_SRC!\keys\" goto :eof
if not exist "!OS_SRC!\snapshots\" goto :eof
if "!KEPT_%~1!"=="1" goto :eof
REM OS_FROM: the label of the disc the copy in hand was read from
REM (<id>.from.txt, written by :merge_set), or nothing: the META disc's
REM (pre-tag review D2-8: one label for the whole tools folder named a
REM set's copy by a disc that did not carry it).
set "OS_FROM="
set "OS_COPY=%DISC_ROOT_S%metadata\%~1"
if not defined LCSAS_RELOCATED goto :older_copy_known
set "OS_COPY=%TOOLS%\metadata\%~1"
set "RL_LABEL="
if exist "%TOOLS%\metadata\%~1.from.txt" for /f "usebackq delims=" %%A in ("%TOOLS%\metadata\%~1.from.txt") do if not defined RL_LABEL set "RL_LABEL=%%A"
call :label_ok
set "OS_FROM=!RL_LABEL!"
:older_copy_known
set "OS_WHERE=the copy from the META disc"
if defined OS_FROM set "OS_WHERE=the copy read from the disc labelled !OS_FROM!"
if not exist "!OS_COPY!\snapshots\" goto :eof
set "OS_N=0"
set "OS_M=0"
set "OS_BAD="
for /f "delims=" %%F in ('dir /b /a-d "%OS_SRC%\snapshots" 2^>nul') do call :older_file "%%F"
if defined OS_BAD goto :eof
for /f "delims=" %%F in ('dir /b /a-d "%OS_COPY%\snapshots" 2^>nul') do set /a OS_M+=1
if %OS_M% leq %OS_N% goto :eof
REM #1317: a disc that lists no backup of the set has no older backup to
REM offer with O: the question after the set menu (:empty_list, #1313)
REM asks for another data disc instead.
if %OS_N% equ 0 goto :eof
call :read_marker "%OS_SRC%"
set "OS_NAME=!MK_NC!"
if not defined OS_NAME set "OS_NAME=%~1"
set "OS_B=backups"
if %OS_N% equ 1 set "OS_B=backup"
if not defined OC_ANY echo.
echo  This disc carries !OS_N! !OS_B! of '!OS_NAME!'; !OS_WHERE! knows !OS_M!.
REM What S keeps, for its line (#1002): OC_FROM, the first set's copy;
REM OC_MIXED when another set's came from elsewhere.
if not defined OC_ANY set "OC_FROM=!OS_FROM!"
if not "!OS_FROM!"=="!OC_FROM!" set "OC_MIXED=1"
if not defined OS_FROM set "OC_META=1"
set "OC_ANY=1"
set "OC_LIST=!OC_LIST! %~1"
goto :eof

:older_file
REM %~1 = a snapshot file's name on the disc: counted, and OS_BAD when the
REM copy in hand has no file of that name.
set /a OS_N+=1
if not exist "%OS_COPY%\snapshots\%~1" set "OS_BAD=1"
goto :eof

:file_newer
REM %~1 = a file, %~2 = a folder ending in "\".  FN_NEWER = 1 when %~1
REM is there and is newer than the file of the same name in %~2 (or
REM that one is missing).  A file's date as cmd prints it depends on the
REM computer's language (#482), so xcopy compares them: /D lists a file
REM only when it is newer than the one it would replace, and /L only
REM lists, it copies nothing.  The list names the file; its last line,
REM the count, is in the computer's language and holds no file name.
REM The folder goes as "%~2." ("E:\."): a program reads the \" of "E:\"
REM as a quote and the rest of the line as part of the name.
set "FN_NEWER="
if not exist "%~1" goto :eof
xcopy "%~1" "%~2." /D /L /Y 2>nul <nul | findstr /i /l /c:"%~nx1" >nul 2>nul
if not errorlevel 1 set "FN_NEWER=1"
goto :eof

:read_label
REM %~1 = a disc root ending in "\".  RL_LABEL = the disc's label: the
REM rest of the first "  Label:" line of its VOLUME_INFO.txt, which no
REM rc6 change moved (the backup sets' rows come after it, indented),
REM else volume_info.json's "label"; nothing when neither has one.
set "RL_LABEL="
REM Only the lines with "Label:" (or "label") in them reach the for body:
REM the other lines list the backup sets' names (see :read_marker).
if exist "%~1VOLUME_INFO.txt" for /f "tokens=1,*" %%A in ('findstr /c:"Label:" "%~1VOLUME_INFO.txt" 2^>nul') do if not defined RL_LABEL if "%%A"=="Label:" set "RL_LABEL=%%B"
if defined RL_LABEL goto :read_label_ok
if not exist "%~1volume_info.json" goto :eof
REM (The `if` inside the brackets: wine loses the closing bracket of
REM `do if ... (`.)
for /f "tokens=1,* delims=:" %%A in ('findstr /c:"label" "%~1volume_info.json" 2^>nul') do (
    set "JL_K=%%A"
    set "JL_V=%%B"
    if not defined RL_LABEL call :json_label_line
)
:read_label_ok
call :label_ok
goto :eof

:say_two_locations
REM #1313: one sentence at the newest data disc question (see "The
REM newest data disc" above).
echo  With discs from two locations, the other location's highest-numbered
echo  disc may list a newer backup: see "THE NEWEST DATA DISC FIRST" in
echo  RESTORE_WINDOWS.txt.
goto :eof

:empty_list
REM #1313.  An archive can keep its discs at two locations, each meant
REM to be a whole copy.  A disc lists only the backups that the discs
REM kept at its own location hold in full (#1292), so while a location is
REM behind (a last volume left out for its fill, a max_volumes round, a
REM lost disc) its newest disc can list no backup of a set at all: the
REM set's snapshots\ folder is there and empty (#657).  So can an early
REM disc, made before the set's first backup was on the discs.  Label
REM numbers run across the locations, so such a disc can be the
REM highest-numbered one, and the copy used.  Up to rc16 the restore went
REM on to the password and tier 1's "no snapshot" error.
REM
REM Now the disc is named, with the reason, and another data disc asked
REM for, in restore.sh's words.  The reason is one sentence that holds
REM for a location that is behind, for an early disc and for a set that
REM is not kept at that location at all.  A labelled data disc in a
REM drive that lists a backup of the set is used (:empty_take): the
REM newest such disc (:find_listing), with no question when one is in
REM already (two drives).  Else ENTER looks again; the newest disc in
REM then (:find_newest), when it lists none either, is named in its
REM turn.  Q: EL_QUIT.  cmd cannot tell an empty answer from the end
REM of its input, so the third empty answer in a row with the same disc
REM still in, or the fifth with no data disc in, ends the run with 1 and
REM nothing restored (EL_FAIL): a run whose input has ended does not ask
REM for ever.  restore.sh counts the same way.
REM
REM Only for a copy that is on a labelled data disc, or was read from
REM one (:copy_disc_label): the META disc's own copy and a disc with no
REM label say nothing about a location.  Not for --snapshot ID (the
REM reader named the backup), not for --list-snapshots (the list is the
REM answer), not when carrying on a stopped restore (the same copy as
REM before), and not when no program here reads a data disc (the banner
REM below stops that run).
if defined RESUME goto :eof
if defined LIST_SNAPSHOTS goto :eof
if /i not "!SNAP!"=="latest" goto :eof
if not exist "!REPO!\snapshots\" goto :eof
if not defined T1_HERE if not exist "%RECOVERY%\bin\%ARCH%\rustic-static.exe" goto :eof
call :snapshots_listed "!REPO!"
if defined SL_ANY goto :eof
call :copy_disc_label
if not defined EL_LABEL goto :eof
REM The disc the copy is on, or was read from: the one given up when
REM another disc is taken (:empty_take, :empty_other).
set "EL_FIRST=!EL_LABEL!"
set "EL_SAME=0"
set "EL_NONE=0"
call :empty_say
call :find_listing "%SET_ID%"
if defined NEWEST_ROOT goto :empty_take
:empty_ask
echo.
echo  Take it out and put in another data disc: the highest-numbered one
echo  kept at another location or, failing that, a lower-numbered one.
echo  ENTER: another disc is in: look at it.
echo  Q then ENTER: quit.
set "EL_ANS="
set /p "EL_ANS=ENTER or Q: "
if /i "!EL_ANS!"=="q" goto :empty_quit
if not defined EL_ANS goto :empty_look
echo  Press ENTER, or type Q then ENTER.
goto :empty_ask
:empty_look
call :find_listing "%SET_ID%"
if defined NEWEST_ROOT goto :empty_take
call :find_newest
if not defined NEWEST_ROOT goto :empty_gone
if "!NEWEST_LABEL!"=="!EL_LABEL!" goto :empty_same
REM Another disc that lists none either: named in its turn.
set "EL_LABEL=!NEWEST_LABEL!"
set "EL_SAME=0"
set "EL_NONE=0"
call :empty_say
goto :empty_ask
:empty_same
set "EL_NONE=0"
set /a EL_SAME+=1
if %EL_SAME% geq 3 goto :empty_tired
echo  This is still the disc labelled !EL_LABEL!.
goto :empty_ask
:empty_tired
echo  No other data disc after three tries: nothing was restored.
call :say_empty_next
set "EL_FAIL=1"
goto :eof
:empty_gone
set "EL_SAME=0"
set /a EL_NONE+=1
if %EL_NONE% geq 5 goto :empty_none
if defined DATA_SEEN goto :empty_unlabelled
if not defined FOREIGN_ROOT goto :empty_nodisc
REM #952: a disc of another archive is refused.
call :say_foreign "!FOREIGN_ROOT!"
goto :empty_ask
:empty_nodisc
echo  No data disc is in a drive now.  Put a data disc in, then press ENTER.
goto :empty_ask
:empty_unlabelled
echo  The disc that is in has no LCSAS label in its VOLUME_INFO.txt, so
echo  it is not a data disc of this archive.
goto :empty_ask
:empty_none
echo  No data disc after five tries: nothing was restored.
call :say_empty_next
set "EL_FAIL=1"
goto :eof
:empty_quit
set "EL_QUIT=1"
goto :eof
:empty_say
REM The disc, and why.
echo.
echo  The data disc labelled !EL_LABEL! lists no backup of '!SET_NAME!'.
echo  When it was made, the discs kept at its location did not hold a
echo  whole backup of this backup set.  Another data disc may list one.
goto :eof
:empty_take
set "EL_SRC=!NEWEST_ROOT!metadata\!SET_ID!"
echo  Found the data disc labelled !NEWEST_LABEL! in drive !NEWEST_ROOT:~0,2!
echo  it lists a backup of '!SET_NAME!'.
REM The set's copy from this disc is the one used.  A copy in the tools
REM folder's metadata\ (read from the disc that lists none: it has an
REM <id>.from.txt beside it) is made again from this disc, as the newest
REM data disc step makes it (:merge_set; it writes <id>.from.txt), so the
REM tools folder and the launcher on the Desktop carry on with it.  The
REM reader's choice to keep the copy in hand (S at the older-disc
REM question), or to use the older backup on the disc that lists none
REM (O there), was about that copy: it goes.  Any other copy, or a copy
REM that could not be made again: the set's folder on the disc itself.
set "KEPT_%SET_ID%="
set "OLDER_%SET_ID%="
REM #1317: so are the other sets' copies read from the disc given up
REM (:empty_other).
set "EO_SAID="
if exist "%TOOLS%\metadata\" for /f "delims=" %%T in ('dir /ad /b "!NEWEST_ROOT!metadata" 2^>nul ^<nul') do call :empty_other "%%T"
if exist "%TOOLS%\metadata-new\" rmdir /s /q "%TOOLS%\metadata-new" 2>nul
set "EL_DIR="
for %%I in ("%REPO%") do set "EL_DIR=%%~dpI"
if not exist "!EL_DIR!!SET_ID!.from.txt" goto :empty_from_disc
if not exist "!TOOLS!\metadata\!SET_ID!\" goto :empty_from_disc
echo [lcsas-restore] reading that backup set on !NEWEST_LABEL!:
call :merge_set "%SET_ID%"
if exist "!TOOLS!\metadata-new\" rmdir /s /q "!TOOLS!\metadata-new" 2>nul
call :snapshots_listed "!TOOLS!\metadata\!SET_ID!"
if not defined SL_ANY goto :empty_from_disc
set "REPO=!TOOLS!\metadata\!SET_ID!"
goto :eof
:empty_from_disc
set "REPO=!EL_SRC!"
goto :eof

:empty_other
REM %~1 = a backup set's folder name on the disc NEWEST_ROOT, the one
REM :empty_take now uses.  #1317: the tools folder's copy of ANOTHER set
REM read from the disc given up (EL_FIRST in its <id>.from.txt) went on
REM being used: "Restore another backup set" restored that disc's older
REM list of the next set with nothing said.  It is made again from the
REM disc now used (:merge_set), as if the restore had started with it,
REM and a choice of that disc's older backup (O) goes with it: when
REM that disc lists every backup the copy lists and at least one more.
REM A set of which it lists the same backups, fewer, or other ones
REM (after a prune the two lists can each hold a backup the other lacks,
REM and without the password the script cannot tell which is newer)
REM keeps its copy, as the older-disc question would leave it; so does
REM one the reader chose to keep (S there), and one this disc does not
REM hold.  restore.sh does the same.
if /i "%~1"=="!SET_ID!" goto :eof
if "!KEPT_%~1!"=="1" goto :eof
if not exist "%TOOLS%\metadata\%~1.from.txt" goto :eof
if not exist "%TOOLS%\metadata\%~1\snapshots\" goto :eof
set "RL_LABEL="
for /f "usebackq delims=" %%A in ("%TOOLS%\metadata\%~1.from.txt") do if not defined RL_LABEL set "RL_LABEL=%%A"
call :label_ok
if not "!RL_LABEL!"=="!EL_FIRST!" goto :eof
REM OS_SRC is the copy and OS_COPY the disc here, as in :retake_one:
REM :older_file counts the copy's backups and looks for each on the disc.
set "OS_SRC=%TOOLS%\metadata\%~1"
set "OS_COPY=!NEWEST_ROOT!metadata\%~1"
if not exist "!OS_COPY!\keys\" goto :eof
if not exist "!OS_COPY!\index\" goto :eof
set "OS_N=0"
set "OS_M=0"
set "OS_BAD="
for /f "delims=" %%F in ('dir /b /a-d "%OS_SRC%\snapshots" 2^>nul') do call :older_file "%%F"
if defined OS_BAD goto :eof
for /f "delims=" %%F in ('dir /b /a-d "%OS_COPY%\snapshots" 2^>nul') do set /a OS_M+=1
if %OS_M% leq %OS_N% goto :eof
if not defined EO_SAID echo [lcsas-restore] reading the other backup sets on !NEWEST_LABEL!:
set "EO_SAID=1"
set "OLDER_%~1="
call :merge_set "%~1"
goto :eof

:say_empty_next
REM #1317: the next step, at each ending of the :empty_list question
REM with nothing restored, in restore.sh's words.  The run again with S
REM reaches the META disc's copy since :use_meta_copies.
echo  Run the restore again with another data disc in: the highest-numbered
echo  one kept at another location or, failing that, a lower-numbered one.
echo  With no other data disc: run it again from the META disc with no data
echo  disc in, and type S then ENTER when it asks for the newest data disc.
echo  The restore then uses the copies on the META disc.
goto :eof

:use_meta_copies
REM #1317.  S at the question for the newest data disc means "use the
REM copies on the META disc".  In a run again, the tools folder still
REM held each set's copy as read from a data disc (<id>.from.txt beside
REM it), and that copy went on being used: the line was not true, and a
REM set whose disc lists no backup (#1313) could not be restored from
REM the META disc's list at all.  Each such copy is now made again from
REM the META disc (LCSAS_RELOCATED is its drive), whole, as the first
REM copy to the tools folder makes it, and its <id>.from.txt and
REM <id>.older.txt go; merged-from.txt goes once no copy is from a data
REM disc.  A set the META disc does not hold keeps its copy: there is no
REM other.  With the META disc out of the drive nothing can be read from
REM it: the copies stay, and that is said.  A run that is not relocated
REM has made no copy yet (TOOLS\in-place is each run's own).
set "UM_OUT="
if not defined LCSAS_RELOCATED goto :eof
if not exist "%TOOLS%\metadata\" goto :eof
for /f "delims=" %%T in ('dir /ad /b "%TOOLS%\metadata" 2^>nul ^<nul') do call :use_meta_one "%%T"
if exist "%TOOLS%\metadata-new\" rmdir /s /q "%TOOLS%\metadata-new" 2>nul
if not exist "%TOOLS%\metadata\*.from.txt" del /f /q "%TOOLS%\merged-from.txt" >nul 2>nul
if not defined UM_OUT goto :eof
echo  The META disc is not in the drive, so the copies read from the
echo  data disc labelled !UM_OUT! are used.
goto :eof

:use_meta_one
REM %~1 = a backup set's folder name in the tools folder's metadata\.
if not exist "%TOOLS%\metadata\%~1.from.txt" goto :eof
set "UM_SRC=%LCSAS_RELOCATED%metadata\%~1"
set "UM_DST=%TOOLS%\metadata\%~1"
set "UM_NEW=%TOOLS%\metadata-new\%~1"
set "UM_OLD=%TOOLS%\metadata-new\%~1.old"
if not exist "%LCSAS_RELOCATED%recovery\scripts\restore.bat" goto :use_meta_out
if not exist "!UM_SRC!\keys\" goto :eof
if not exist "!UM_SRC!\index\" goto :eof
rmdir /s /q "!UM_NEW!" 2>nul
rmdir /s /q "!UM_OLD!" 2>nul
xcopy /e /i /q /y "!UM_SRC!" "!UM_NEW!" >nul 2>nul <nul
if errorlevel 2 goto :use_meta_bad
if not exist "!UM_NEW!\index\" goto :use_meta_bad
if not exist "!UM_NEW!\keys\" goto :use_meta_bad
if exist "!UM_DST!\" move "!UM_DST!" "!UM_OLD!" >nul 2>nul
if exist "!UM_DST!\" goto :use_meta_bad
move "!UM_NEW!" "!UM_DST!" >nul 2>nul
if exist "!UM_DST!\index\" goto :use_meta_done
if exist "!UM_OLD!\" move "!UM_OLD!" "!UM_DST!" >nul 2>nul
:use_meta_bad
rmdir /s /q "!UM_NEW!" 2>nul
goto :eof
:use_meta_done
del /f /q "%TOOLS%\metadata\%~1.from.txt" "%TOOLS%\metadata\%~1.older.txt" >nul 2>nul
goto :eof
:use_meta_out
set "RL_LABEL="
for /f "usebackq delims=" %%A in ("%TOOLS%\metadata\%~1.from.txt") do if not defined RL_LABEL set "RL_LABEL=%%A"
call :label_ok
if defined RL_LABEL set "UM_OUT=!RL_LABEL!"
goto :eof

:read_left_off
REM %~1 = a backup set's folder.  #1317: what the list of backups in
REM that copy of the set leaves out, as the disc it is on (or was read
REM from) says in the set's marker.  LO_N: how many backups, newer than
REM every backup the copy lists, were left off the list when the disc
REM was made (left_off=; the discs kept at its location did not hold
REM them in full, #1292).  LO_DATE: the date of the newest of them
REM (left_off_newest=, "YYYY-MM-DD HH:MM"), or nothing.  LO_N is empty
REM when the marker says none: a disc of a location that was up to
REM date, a disc made before rc17, and every META disc.  The marker is
REM text off a disc: a count that is not a number of at most 6 digits,
REM or a date of another form, is not used; a quote is made "#" first
REM (see :read_marker).
REM The lengths are tested on a padded copy (LO_P), one character at a
REM place that exists: for a place past the end of the text wine's cmd
REM gives the last character where Windows gives nothing, so
REM "!MK_LO:~6!"=="" was never true there and no note was said.
set "LO_N="
set "LO_DATE="
call :read_marker "%~1"
if not defined MK_LO goto :eof
set "MK_LO=!MK_LO:"=#!"
set "LO_P=!MK_LO!#######"
if not "!LO_P:~6,1!"=="#" goto :eof
call :to_number "%MK_LO%" LO_N
if not defined LO_N goto :eof
if "%LO_N%"=="0" set "LO_N="
if not defined LO_N goto :eof
if not defined MK_LOD goto :eof
set "MK_LOD=!MK_LOD:"=#!"
set "LO_P=!MK_LOD!#################"
if not "!LO_P:~16,1!"=="#" goto :eof
if not "!LO_P:~0,16!"=="!MK_LOD!" goto :eof
if not "!LO_P:~4,1!"=="-" goto :eof
if not "!LO_P:~7,1!"=="-" goto :eof
if not "!LO_P:~10,1!"==" " goto :eof
if not "!LO_P:~13,1!"==":" goto :eof
set "_T=!LO_P:~0,4!!LO_P:~5,2!!LO_P:~8,2!!LO_P:~11,2!!LO_P:~14,2!"
set "LO_BAD="
for /f "delims=0123456789" %%x in ("0%_T%") do set "LO_BAD=1"
if defined LO_BAD goto :eof
set "LO_DATE=!MK_LOD!"
goto :eof

:say_left_off
REM #1317: the three lines that say what :read_left_off found, for the
REM set LO_NAME on the disc LO_LABEL (empty: a disc with no label), in
REM restore.sh's words (say_left_off).
if defined LO_LABEL echo  The data disc labelled !LO_LABEL! leaves out
if not defined LO_LABEL echo  This data disc leaves out
set "LO_OF="
if defined LO_DATE set "LO_OF=, the newest of !LO_DATE!"
if "!LO_N!"=="1" if defined LO_DATE set "LO_OF=, of !LO_DATE!"
if "!LO_N!"=="1" echo  1 newer backup of '!LO_NAME!'!LO_OF!.
if "!LO_N!"=="1" echo  The discs kept at another location, or a later disc, may hold it.
if not "!LO_N!"=="1" echo  !LO_N! newer backups of '!LO_NAME!'!LO_OF!.
if not "!LO_N!"=="1" echo  The discs kept at another location, or a later disc, may hold them.
goto :eof

:retake_one
REM %~1 = a backup set's folder name on the disc NEWEST_ROOT, a disc
REM numbered LOWER than the one the tools folder's copies were read from
REM (merged-from.txt; :merge_newest).  #1317: a disc of a location that
REM is behind says how many newer backups its list leaves out, and the
REM restore then tells the reader to run it again with the
REM highest-numbered disc kept at the other location.  That disc has a
REM lower number, so the run again kept the copy read from the first
REM disc and went on with the same list.  So: when the copy's marker
REM says newer backups were left off it, and the disc in now lists every
REM backup the copy lists and at least one more, the set is read again
REM from this disc (:merge_set).  Only for a disc whose own marker says
REM it leaves out nothing, or fewer backups than the copy's does: a disc
REM that is as far behind is not the one the reader was sent for.
REM What the script cannot see without the password is the DATE of a
REM backup: the disc's extra backups are taken to be newer ones.  A
REM lower-numbered disc of the SAME location usually lists no more than
REM the copy and changes nothing; after a prune it can list a backup the
REM copy no longer does (VOLUME_INFO.txt sends the reader to such a disc
REM when the newest lists none).  When it also lists every backup of the
REM copy it is taken, and the note is not said again.  The backup
REM restored is then the same one, unless a backup newer than it was
REM removed on purpose after that disc was made: a limit of this rule.
REM Not for a copy the reader chose to keep, and not in a restore
REM carried on (--resume does not come here).
REM restore.sh does the same, in the same words.
if "!KEPT_%~1!"=="1" goto :eof
if not exist "%TOOLS%\metadata\%~1.from.txt" goto :eof
set "OS_SRC=%TOOLS%\metadata\%~1"
set "OS_COPY=!NEWEST_ROOT!metadata\%~1"
if not exist "!OS_SRC!\snapshots\" goto :eof
if not exist "!OS_COPY!\keys\" goto :eof
if not exist "!OS_COPY!\index\" goto :eof
if not exist "!OS_COPY!\snapshots\" goto :eof
call :read_left_off "%OS_SRC%"
if not defined LO_N goto :eof
set "RT_N=%LO_N%"
set "OS_N=0"
set "OS_M=0"
set "OS_BAD="
for /f "delims=" %%F in ('dir /b /a-d "%OS_SRC%\snapshots" 2^>nul') do call :older_file "%%F"
if defined OS_BAD goto :eof
for /f "delims=" %%F in ('dir /b /a-d "%OS_COPY%\snapshots" 2^>nul') do set /a OS_M+=1
if %OS_M% leq %OS_N% goto :eof
call :read_left_off "%OS_COPY%"
if not defined LO_N goto :retake_take
if %LO_N% geq %RT_N% goto :eof
:retake_take
set "RL_LABEL="
for /f "usebackq delims=" %%A in ("%TOOLS%\metadata\%~1.from.txt") do if not defined RL_LABEL set "RL_LABEL=%%A"
call :label_ok
if not defined RL_LABEL goto :eof
if "!RL_LABEL!"=="!NEWEST_LABEL!" goto :eof
set "RT_FROM=!RL_LABEL!"
call :read_marker "%OS_COPY%"
set "RT_NAME=!MK_NC!"
if not defined RT_NAME set "RT_NAME=%~1"
echo.
echo  The list of backups of '!RT_NAME!' read from the disc labelled
echo  !RT_FROM! left out newer backups.  The disc labelled
echo  !NEWEST_LABEL! lists more, and its list is used.
set "RT_ANY=1"
set "OLDER_%~1="
call :merge_set "%~1"
goto :eof

:snapshots_listed
REM %~1 = a backup set's folder.  SL_ANY = 1 when it lists a backup: its
REM snapshots\ holds a file.
set "SL_ANY="
if not exist "%~1\snapshots\" goto :eof
for /f "delims=" %%F in ('dir /b /a-d "%~1\snapshots" 2^>nul ^<nul') do set "SL_ANY=1"
goto :eof

:copy_disc_label
REM EL_LABEL = the label of the data disc the set's copy REPO is on, or
REM was read from: for a copy in the tools folder, <id>.from.txt beside
REM it (:merge_set writes it); else the label of the disc whose
REM metadata\ it is in.  Nothing for any other copy: the META disc's, or
REM a disc with no label.  A label read from a file is checked as any
REM (:label_ok; :read_label checks its own).
set "EL_LABEL="
set "EL_DIR="
for %%I in ("%REPO%") do set "EL_DIR=%%~dpI"
if not defined EL_DIR goto :eof
if not exist "%EL_DIR%%SET_ID%.from.txt" goto :copy_label_disc
set "RL_LABEL="
for /f "usebackq delims=" %%A in ("%EL_DIR%%SET_ID%.from.txt") do if not defined RL_LABEL set "RL_LABEL=%%A"
call :label_ok
set "EL_LABEL=!RL_LABEL!"
goto :eof
:copy_label_disc
set "EL_ROOT="
for %%I in ("%EL_DIR%..") do set "EL_ROOT=%%~fI"
if not defined EL_ROOT goto :eof
if not "!EL_ROOT:~-1!"=="\" set "EL_ROOT=!EL_ROOT!\"
call :read_label "!EL_ROOT!"
set "EL_LABEL=!RL_LABEL!"
goto :eof

:older_from_files
REM OLDER_LABEL = the label in <id>.older.txt beside REPO (a copy in the
REM tools folder; a disc has no such file) when <id>.from.txt there, the
REM disc that copy was read from, names the same disc.  Else nothing.
set "OLDER_LABEL="
set "OF_DIR="
REM The folder REPO is in, as %%~dp gives it (with a trailing "\").
REM REPO is read with %%, as the other FOR sets here are: with !!, the
REM set came out as the current folder under wine (pre-tag D2-2).
for %%I in ("%REPO%") do set "OF_DIR=%%~dpI"
if not defined OF_DIR goto :eof
if "!OF_DIR:~-1!"=="\" set "OF_DIR=!OF_DIR:~0,-1!"
if not exist "%OF_DIR%\%SET_ID%.older.txt" goto :eof
if not exist "%OF_DIR%\%SET_ID%.from.txt" goto :eof
set "RL_LABEL="
for /f "usebackq delims=" %%A in ("%OF_DIR%\%SET_ID%.from.txt") do if not defined RL_LABEL set "RL_LABEL=%%A"
call :label_ok
set "OF_FROM=!RL_LABEL!"
set "RL_LABEL="
for /f "usebackq delims=" %%A in ("%OF_DIR%\%SET_ID%.older.txt") do if not defined RL_LABEL set "RL_LABEL=%%A"
call :label_ok
if not defined RL_LABEL goto :eof
if not "!RL_LABEL!"=="!OF_FROM!" goto :eof
set "OLDER_LABEL=!RL_LABEL!"
goto :eof

:label_ok
REM RL_LABEL = a label read from a disc, or from merged-from.txt.  It is
REM kept only when it holds nothing but A-Z, a-z, 0-9 and "_", as every
REM label LCSAS writes does.  It is text from a file on a disc, put in
REM lines below with %%RL_LABEL%%: a quote in it would end the quoted
REM text there, and what follows would run.  So a quote is made "#"
REM first, with delayed expansion (which never reads the text again),
REM and the check then sees it.
if not defined RL_LABEL goto :eof
set "_T=!RL_LABEL:"=#!"
for /f "delims=ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_" %%x in ("x%_T%") do set "RL_LABEL="
goto :eof

:json_label_line
REM JL_K, JL_V = a line of volume_info.json split at its first ":".  Set
REM RL_LABEL when JL_K is "label": what JL_V holds up to a "," or "}".
set "JL_K=!JL_K:"=!"
set "JL_K=!JL_K: =!"
set "JL_K=!JL_K:{=!"
if /i not "!JL_K!"=="label" goto :eof
set "JL_V=!JL_V:"=!"
set "JL_V=!JL_V:,= !"
set "JL_V=!JL_V:}= !"
for /f "tokens=1" %%v in ("%JL_V%") do set "RL_LABEL=%%v"
goto :eof

:parse_label
REM RL_LABEL = PREFIX_MEDIA_YYYY_SEQ.  PL_YEAR and PL_SEQ = its last two
REM "_" fields, read from the right (a prefix may hold "_"), as numbers;
REM both nothing when they are not numbers.
set "PL_REST=!RL_LABEL!"
set "PL_PREV="
set "PL_LAST="
:parse_label_next
set "PL_CUR=%PL_REST%"
set "PL_REST="
for /f "tokens=1,* delims=_" %%a in ("%PL_CUR%") do (
    set "PL_PREV=!PL_LAST!"
    set "PL_LAST=%%a"
    set "PL_REST=%%b"
)
if defined PL_REST goto :parse_label_next
call :to_number "%PL_LAST%" PL_SEQ
call :to_number "%PL_PREV%" PL_YEAR
if not defined PL_SEQ set "PL_YEAR="
if not defined PL_YEAR set "PL_SEQ="
goto :eof

:to_number
REM %~1 = text, %2 = a variable's name.  Sets it to the text without its
REM leading zeros when the text is all digits (so `if` does not read it
REM as octal), else to nothing.
set "%2="
set "TN=%~1"
if not defined TN goto :eof
set "TN_BAD="
for /f "delims=0123456789" %%x in ("%TN%") do set "TN_BAD=1"
if defined TN_BAD goto :eof
for /f "tokens=* delims=0" %%x in ("%TN%") do set "TN=%%x"
set "%2=%TN%"
REM All zeros: the line above left it as it was.
if "%TN:~0,1%"=="0" set "%2=0"
goto :eof

:merge_newest
REM Merge the backup sets on the newest data disc, NEWEST_ROOT, into the
REM tools folder's metadata\ (C2; see "The newest data disc" above).
REM Relocated, that folder holds the META disc's copy already.  A run
REM that is not relocated makes it from the copy beside this script, so
REM that copy is never changed (it may be the reader's own).
REM Never from an older disc than an earlier run of this tools folder
REM read (merged-from.txt): that would go back to an older snapshot.
set "MF_LABEL="
if exist "%TOOLS%\merged-from.txt" for /f "usebackq delims=" %%A in ("%TOOLS%\merged-from.txt") do if not defined MF_LABEL set "MF_LABEL=%%A"
if not defined MF_LABEL goto :merge_fresh
if not defined LCSAS_RELOCATED goto :merge_fresh
set "RL_LABEL=!MF_LABEL!"
call :label_ok
set "MF_LABEL=!RL_LABEL!"
call :parse_label
if not defined PL_YEAR goto :merge_fresh
if %PL_YEAR% lss %NEWEST_Y% goto :merge_fresh
if %PL_YEAR% equ %NEWEST_Y% if %PL_SEQ% leq %NEWEST_S% goto :merge_fresh
REM #1317: but a set whose copy left out newer backups, when this disc
REM lists them, is read again from this disc (:retake_one).
set "RT_ANY="
if not defined RESUME for /f "delims=" %%T in ('dir /ad /b "!NEWEST_ROOT!metadata" 2^>nul ^<nul') do call :retake_one "%%T"
if exist "%TOOLS%\metadata-new\" rmdir /s /q "%TOOLS%\metadata-new" 2>nul
set "LO_N="
set "LO_DATE="
if not defined RT_ANY echo [lcsas-restore] keeping the backup sets read from !MF_LABEL!, a newer disc
if defined RT_ANY echo [lcsas-restore] the other backup sets stay as read from !MF_LABEL!
set "NEWEST_ROOT="
goto :eof
:merge_fresh
call :older_check
if defined OC_QUIT goto :eof
REM No data disc in after the question (pre-tag review D2-3, D2-4): the
REM copy in hand, as it is.  "!NEWEST_ROOT!metadata" would then name a
REM folder below the current one.
if not defined NEWEST_ROOT goto :eof
if not exist "!NEWEST_ROOT!metadata\" goto :eof
if defined LCSAS_RELOCATED goto :merge_into
REM Not relocated: TOOLS is TOOLS\in-place, this run's own.
call :use_tools
if exist "%TOOLS%\metadata\" rmdir /s /q "%TOOLS%\metadata" 2>nul
del /f /q "%TOOLS%\merged-from.txt" >nul 2>nul
mkdir "%TOOLS%\metadata" 2>nul
if not exist "%TOOLS%\metadata\" goto :merge_cannot
set "METADATA_SET_HERE=1"
if exist "%DISC_ROOT_S%metadata\" for /f "delims=" %%T in ('dir /ad /b "%DISC_ROOT_S%metadata" 2^>nul') do xcopy /e /i /q /y "%DISC_ROOT_S%metadata\%%T" "!TOOLS!\metadata\%%T" >nul 2>nul <nul
:merge_into
if not exist "%TOOLS%\metadata\" mkdir "%TOOLS%\metadata" 2>nul
if not exist "%TOOLS%\metadata\" goto :merge_cannot
echo [lcsas-restore] reading the backup sets on !NEWEST_LABEL!:
for /f "delims=" %%T in ('dir /ad /b "!NEWEST_ROOT!metadata" 2^>nul') do call :merge_set "%%T"
REM No retired-set list from the META disc (#992): the newest data disc's.
if not exist "%TOOLS%\metadata\RETIRED_SETS.txt" if exist "!NEWEST_ROOT!metadata\RETIRED_SETS.txt" (
    copy /Y "!NEWEST_ROOT!metadata\RETIRED_SETS.txt" "!TOOLS!\metadata\RETIRED_SETS.txt" >nul 2>nul <nul
    attrib -r "!TOOLS!\metadata\RETIRED_SETS.txt" >nul 2>nul <nul
)
if exist "%TOOLS%\metadata-new\" rmdir /s /q "%TOOLS%\metadata-new" 2>nul
if not defined NEWEST_LABEL goto :eof
(2>nul > "%TOOLS%\merged-from.txt" echo !NEWEST_LABEL!) 2>nul
goto :eof
:merge_cannot
echo [lcsas-restore] cannot write to !TOOLS!, so the backup sets on the
echo                 META disc are used as they are.
set "METADATA_SET_HERE="
REM The META disc's copy is restored, not the older disc's (pre-tag
REM review D2-6).
for %%T in (%OC_LIST%) do set "OLDER_%%T="
goto :eof

:merge_set
REM %~1 = a backup set's folder name on the newest data disc.  Its copy
REM is made whole in metadata-new\ first (outside metadata\, so a run
REM cut short leaves no half copy for the menu), with keys\ from the copy
REM it replaces added: keys are named by their content, so a name in
REM both is the same key.  Then the old copy moves aside and the new one
REM into place, and back again if that fails: a disc that cannot be read
REM leaves the copy that was there as it was.
REM A set whose copy in hand the reader chose to keep (#952) stays.
if "!KEPT_%~1!"=="1" goto :eof
set "MS_SRC=!NEWEST_ROOT!metadata\%~1"
set "MS_DST=!TOOLS!\metadata\%~1"
set "MS_NEW=!TOOLS!\metadata-new\%~1"
set "MS_OLD=!TOOLS!\metadata-new\%~1.old"
if not exist "!MS_SRC!\keys\" goto :eof
if not exist "!MS_SRC!\index\" goto :eof
echo                   metadata\%~1
rmdir /s /q "!MS_NEW!" 2>nul
rmdir /s /q "!MS_OLD!" 2>nul
xcopy /e /i /q /y "!MS_SRC!" "!MS_NEW!" >nul 2>nul <nul
if errorlevel 2 goto :merge_set_bad
if not exist "!MS_NEW!\index\" goto :merge_set_bad
if not exist "!MS_NEW!\keys\" goto :merge_set_bad
if exist "!MS_DST!\keys\" xcopy /e /i /q /y "!MS_DST!\keys" "!MS_NEW!\keys" >nul 2>nul <nul
if exist "!MS_DST!\" move "!MS_DST!" "!MS_OLD!" >nul 2>nul
if exist "!MS_DST!\" goto :merge_set_bad
move "!MS_NEW!" "!MS_DST!" >nul 2>nul
if exist "!MS_DST!\index\" goto :merge_set_done
if exist "!MS_OLD!\" move "!MS_OLD!" "!MS_DST!" >nul 2>nul
:merge_set_bad
echo [lcsas-restore] could not read metadata\%~1 on that disc; using
echo                 the copy from the META disc.
set "OLDER_%~1="
rmdir /s /q "!MS_NEW!" 2>nul
goto :eof
:merge_set_done
REM Where this copy came from (<id>.from.txt: the older-disc question's
REM lines name it), and, when the reader chose this disc's older backup
REM with O, that label (<id>.older.txt).  The restore says OLDER only
REM while the two agree: a newer disc read since replaces the first
REM (pre-tag review D2-2, as restore.sh's .from and .older-sets).
(2>nul > "%TOOLS%\metadata\%~1.from.txt" echo !NEWEST_LABEL!) 2>nul
if not defined OLDER_%~1 goto :eof
(2>nul > "%TOOLS%\metadata\%~1.older.txt" echo !OLDER_%~1!) 2>nul
goto :eof

:copy_one
REM %~1 = a path under the recovery folder.  Copy it from the disc into
REM the tools folder and name it on screen.  A copy that fails or comes
REM out a different size marks the whole copy bad (COPY_BAD).
if not exist "%SRC_ROOT%\%~1" goto :eof
echo                   recovery\%~1
copy /Y "%SRC_ROOT%\%~1" "%TOOLS%\recovery\%~1" >nul 2>nul
if errorlevel 1 set "COPY_BAD=1"
for %%S in ("%SRC_ROOT%\%~1") do for %%D in ("%TOOLS%\recovery\%~1") do if not "%%~zS"=="%%~zD" set "COPY_BAD=1"
goto :eof

:copy_spare
REM %~1 = a path under the recovery folder, of a program the restore can
REM do without (rustic-static.exe, tier 2; about 20 MB, so a few seconds
REM from a Blu-ray and up to about half a minute from a slow CD drive).
REM As :copy_one, but the copy is made under a .part name and takes the
REM program's name only when it is whole (its size is the disc's): a
REM copy cut short, or one antivirus holds, never counts as the program
REM (:t2_place looks only for the name).  A copy that fails is deleted
REM if it can be, and the copy as a whole stays good (COPY_BAD is left
REM alone).
if not exist "%SRC_ROOT%\%~1" goto :eof
echo                   recovery\%~1
set "CS_DEST=%TOOLS%\recovery\%~1"
set "CS_BAD="
del /f /q "%CS_DEST%" "%CS_DEST%.part" >nul 2>nul
copy /Y "%SRC_ROOT%\%~1" "%CS_DEST%.part" >nul 2>nul
if errorlevel 1 set "CS_BAD=1"
for %%S in ("%SRC_ROOT%\%~1") do for %%D in ("%CS_DEST%.part") do if not "%%~zS"=="%%~zD" set "CS_BAD=1"
if defined CS_BAD goto :copy_spare_bad
ren "%CS_DEST%.part" "%~nx1" >nul 2>nul
if not errorlevel 1 goto :eof
:copy_spare_bad
del /f /q "%CS_DEST%.part" >nul 2>nul
echo                   ^(could not be copied: the restore goes on without it^)
goto :eof

:read_resume
REM Read TOOLS\resume.cfg (key=value lines; # starts a comment) into
REM RS_backup_set, RS_restore_folder, RS_meta, RS_letters, RS_snapshot and
REM RS_older (#1002: the label of the older disc chosen with O, or nothing).
REM RS_tools is only for the read-back in :save_resume.
for %%K in (backup_set restore_folder meta letters snapshot older tools) do set "RS_%%K="
if not exist "%TOOLS%\resume.cfg" goto :eof
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%TOOLS%\resume.cfg") do set "RS_%%A=%%B"
goto :eof

:save_resume
REM resume.cfg: the backup set's folder name, the restore folder, the
REM META disc's drive letter, the letters searched for discs and the
REM snapshot (--snapshot, else latest).  NEVER
REM the password.  The letters are kept because a drive that is empty
REM when the restore carries on is not seen at all.  Then the launcher,
REM in TOOLS and on the Desktop.  All of it is written by echo, so it
REM has CRLF line ends like every .bat.
for %%I in ("%REPO%") do set "SAVE_SET=%%~nxI"
set "SAVE_LETTERS="
for %%D in (%DISC_LETTERS%) do (
    set "_L=%%D"
    set "SAVE_LETTERS=!SAVE_LETTERS! !_L:~0,1!"
)
set "CFG=%TOOLS%\resume.cfg"
> "%CFG%" echo # What "Resume LCSAS restore.bat" carries on with.  No password.
>>"%CFG%" echo backup_set=!SAVE_SET!
>>"%CFG%" echo restore_folder=!TARGET!
>>"%CFG%" echo meta=!LCSAS_RELOCATED!
>>"%CFG%" echo letters=!SAVE_LETTERS!
>>"%CFG%" echo snapshot=!SNAP!
>>"%CFG%" echo older=!OLDER_LABEL!
REM LN_TOOLS: the tools folder as the launcher names it.  The usual one
REM by its variable, so no letter of the user's name goes through the
REM code page (#1062); any other as it is, and read back below.
set "LN_TOOLS=%%LOCALAPPDATA%%\lcsas-tools"
if /i "!TOOLS!"=="!LOCALAPPDATA!\lcsas-tools" goto :ln_tools_known
set "LN_TOOLS=!TOOLS!"
>>"%CFG%" echo tools=!TOOLS!
:ln_tools_known
REM Read it back: a folder name that cmd cannot carry through a file
REM (one with a "!" in it) must not send a resumed restore elsewhere.
call :read_resume
if not "!RS_backup_set!"=="!SAVE_SET!" goto :resume_unsaved
if not "!RS_restore_folder!"=="!TARGET!" goto :resume_unsaved
if not "!RS_meta!"=="!LCSAS_RELOCATED!" goto :resume_unsaved
if not "!RS_snapshot!"=="!SNAP!" goto :resume_unsaved
if defined RS_tools if not "!RS_tools!"=="!TOOLS!" goto :resume_unsaved
if not defined RS_tools if "!LN_TOOLS!"=="!TOOLS!" goto :resume_unsaved
REM The launcher.  (goto) ends it before the restore runs, as the
REM relaunch above, so this copy may delete the one on the Desktop at
REM the end; it removes the tools folder once .done is there.
REM cmd reads and writes these two files in the active code page: a
REM folder with a letter outside A-Z saved in a window with one page and
REM read in a window with another is another folder.  So the launcher
REM first sets the page they were written in, on a line of its own: a
REM line is read in the page that was active when it began (#1226).  No
REM such line when chcp gives no number (wine).
call :cp_save
set "LAUNCHER=%TOOLS%\Resume LCSAS restore.bat"
> "%LAUNCHER%" echo @echo off
if not defined CP_NOW goto :ln_page_done
>>"%LAUNCHER%" echo %%SystemRoot%%\System32\chcp.com !CP_NOW! ^>nul 2^>nul
:ln_page_done
>>"%LAUNCHER%" echo REM Carries on the LCSAS restore that stopped.  restore.bat wrote
>>"%LAUNCHER%" echo REM this file, and deletes it once the restore has finished.  The
>>"%LAUNCHER%" echo REM META disc is not needed: the restore runs from the folder below.
>>"%LAUNCHER%" echo setlocal
>>"%LAUNCHER%" echo set "TOOLS=!LN_TOOLS!"
>>"%LAUNCHER%" echo if exist "%%TOOLS%%\resume.cfg" goto :carry_on
>>"%LAUNCHER%" echo echo There is no stopped LCSAS restore to carry on in %%TOOLS%%
>>"%LAUNCHER%" echo echo To restore, put the META disc in and run restore.bat from it.
>>"%LAUNCHER%" echo pause
>>"%LAUNCHER%" echo exit /b 1
>>"%LAUNCHER%" echo :carry_on
>>"%LAUNCHER%" echo (goto) 2^>nul ^& cd /d %%SystemDrive%%\ ^& call "%%TOOLS%%\recovery\scripts\restore.bat" --resume ^& call set "LCSAS_RC=%%%%ERRORLEVEL%%%%" ^& (if exist "%%TOOLS%%\.done" del /f /q "%%~f0") 2^>nul ^& (if exist "%%TOOLS%%\.done" if exist "%%TOOLS%%\.lcsas-tools" (rmdir /s /q "%%TOOLS%%"^&if exist "%%TOOLS%%\" (ping -n 3 127.0.0.1 ^>nul^&rmdir /s /q "%%TOOLS%%"))) 2^>nul ^& cmd /c exit %%%%LCSAS_RC%%%%
if not exist "%LAUNCHER%" goto :resume_unsaved
set "RESUME_CMD=%LAUNCHER%"
REM The Desktop: where Explorer has it (OneDrive may have moved it),
REM else %USERPROFILE%\Desktop, also when the one it names is not there.
set "DESKTOP="
for /f "tokens=1,2,*" %%A in ('reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders" /v Desktop 2^>nul ^<nul') do if /i "%%A"=="Desktop" set "DESKTOP=%%C"
if defined PROFILE_BANG goto :eof
if defined DESKTOP if not exist "!DESKTOP!\" set "DESKTOP="
if not defined DESKTOP set "DESKTOP=%USERPROFILE%\Desktop"
if not exist "!DESKTOP!\" goto :eof
copy /Y "%LAUNCHER%" "!DESKTOP!\Resume LCSAS restore.bat" >nul 2>nul
if exist "!DESKTOP!\Resume LCSAS restore.bat" set "DESK_LAUNCHER=!DESKTOP!\Resume LCSAS restore.bat"
goto :eof

:resume_unsaved
del /f /q "%CFG%" >nul 2>nul
set "RESUME_CMD="
goto :eof

REM Reached only via `goto` from the check of the tools folder at the
REM start, before anything in it has changed.
:tools_bang
echo ERROR: LCSAS_TOOLS_DIR holds an exclamation mark.  cmd takes that
echo mark out of the folder names this script uses, so the tools would
echo go into another folder.  Set it to a folder whose name has none,
echo or leave it unset.
pause
exit /b 1

:tools_taken
echo ERROR: the tools folder !TOOLS!
echo is a folder that already holds other files, or a whole drive.  The
echo restore copies its programs there and deletes the folder once it
echo has finished, so it uses only a new or empty folder, or one it made
echo itself.  Set LCSAS_TOOLS_DIR to a new or empty folder, or leave it
echo unset to use the usual one, %%LOCALAPPDATA%%\lcsas-tools.
pause
exit /b 1

REM Reached only via `goto` from :pw_ok: --list-snapshots (#966), the
REM set's snapshots with their dates, from lcsas-restore.exe.
:list_snapshots
set "LS_RC=1"
echo.
if not defined T1_HERE echo No reader here can list them ^(see RESTORE_WINDOWS.txt^).
if not defined T1_HERE goto :list_done
echo The snapshots of !SET_NAME! ^(give one to --snapshot ID^):
"%BIN%" --repo "%REPO%" --password-file "%PWFILE%" --list-snapshots <nul
set "LS_RC=%ERRORLEVEL%"
REM #1317: the list is this disc's: what it leaves out, under it.
if not defined LO_N goto :list_done
echo.
call :say_left_off
echo  To list them, put in the highest-numbered disc kept at the other
echo  location and list the snapshots again.
:list_done
del /f /q "%PWFILE%" >nul 2>nul
pause
exit /b %LS_RC%

REM Reached only via `goto` from the newest-data-disc step: Q (C5: 65).
:newest_quit
echo Stopped; nothing was restored.
pause
exit /b 65

REM Reached only via `goto` from :repo_selected (#1313): the data disc
REM in use lists no backup of the chosen set, and no disc that lists one
REM was put in (:empty_list said so).  At top level so `exit /b 1`
REM reaches `cmd /c`, as for :space_short.
:empty_fail
pause
exit /b 1

REM Reached only via `goto` from the free-space check (#660), before the
REM password and the first disc.  At top level so `exit /b 1` reaches
REM `cmd /c`, as for :wrong_password.
:space_short
echo.
echo ============================================================
if defined SP_HUGE goto :space_short_huge
echo  Not enough free space for this restore; nothing of this backup set was restored.
echo  Free some space, or choose a folder on another drive, then
echo  run restore.bat again.
goto :space_short_how
:space_short_huge
echo  Stopped before the restore; nothing of this backup set was
echo  restored.  Run restore.bat again once a drive has room for it.
:space_short_how
echo.
echo  The size is an estimate from the catalog.  To restore anyway,
echo  open a Command Prompt, type
echo      set LCSAS_SKIP_SPACE_CHECK=1
echo  and run restore.bat from that Command Prompt.
echo ============================================================
pause
exit /b 1

REM Reached only via `goto` from the folder question: Q (C5: 65).  After
REM a set was restored, Q there means "no more", as at the menu.
:target_quit
if defined ANOTHER_PASS goto :all_done
echo Stopped; nothing was restored.
pause
exit /b 65

REM Reached only via `goto` from the tier-1 exit-77 branch above.  At
REM top level (outside every parenthesized block) so `exit /b 77`
REM reliably propagates to `cmd /c` (issue #384).  Normal flow stops at
REM the `exit /b 1` above and never falls into this label.
:wrong_password
exit /b 77

REM Reached only via `goto` from --check-disc when lcsas-ecc.exe verify
REM exits 2: no ECC data it can use, either none in the image or ECC
REM data it found but refused as too damaged to trust (#1139).  Exit 5,
REM as restore.sh: 2 is the usage error of both scripts (#887).  The
REM words are restore.sh's.
:check_disc_no_ecc
echo [check-disc] lcsas-ecc found no RS03 ECC data it can use in this image:
echo [check-disc] the disc was burned without it, or it is too damaged to trust.
echo [check-disc] Nothing was changed, and this image cannot be repaired.
echo [check-disc] Use another disc with the same label.  Without one, restore
echo [check-disc] from this disc anyway: what cannot be read is listed in RESTORE_FAILURES.txt.
pause
exit /b 5

REM Reached via `goto` from the banner, when lcsas-restore.exe is
REM missing and the backup set has no data\ of its own (#631): before
REM the folder and the password, so nothing was written.  Since rc16
REM also from :t2_not_run, when rustic-static.exe was tried for such a
REM set and did not restore it (T2_TRIED; T2_RAN when it ran, else it
REM could not be run, and :t2_say_why says why).  The relocated
REM copy has no lcsas-restore.exe either (:copy_one skips a file that is
REM missing on the disc), so the reader starts again from the META
REM disc once the program is back, not from "Resume LCSAS restore.bat".
REM 64 as in restore.sh: no program here can restore this set.
REM Since rc16 (#1231) rustic-static.exe restores such a set when one
REM place holds every pack of its pack list (:t2_place, at the banner):
REM not here.  It cannot ask for discs, so on Windows a set spread over
REM several discs, with no pack cache that holds it all, ends here.
REM Since #1219 also when the program is there but does not start
REM (T1_BAD, :t1_check).
:tier1_missing
for %%I in ("%RECOVERY%\bin\%ARCH%\lcsas-restore.exe") do set "TM_EXE=%%~fI"
for %%I in ("%RECOVERY%\docs") do set "TM_DOCS=%%~fI"
echo ============================================================
if not defined T1_BAD echo  ERROR: the restore program is missing:
if defined T1_BAD echo  ERROR: the restore program is there but does not start:
echo    !TM_EXE!
echo.
if defined T1_BAD goto :tier1_missing_blocked
echo  Antivirus software may have removed it ^(put it in "quarantine"^).
goto :tier1_missing_need
:tier1_missing_blocked
echo  Antivirus software or Smart App Control ^(Windows 11^) may be
echo  blocking it.  Or this Windows cannot run it: it needs a 64-bit
echo  Windows 10 or 11, and on an ARM computer Windows 11.
:tier1_missing_need
echo  Only that program can ask for the data discs one
if defined T2_TRIED goto :tier1_missing_tried
echo  by one, so nothing was restored.  rustic-static.exe can restore a
echo  backup set only when the pack cache, or one data disc in a drive,
echo  already holds every pack of it.
goto :tier1_missing_why
:tier1_missing_tried
if defined T2_RAN echo  by one.  rustic-static.exe was tried instead, and did not restore
if defined T2_RAN echo  this backup set.
if not defined T2_RAN echo  by one.  rustic-static.exe could not be run instead; the reason
if not defined T2_RAN echo  follows.
:tier1_missing_why
call :t2_say_why
echo.
echo  Restore it from your antivirus program's quarantine list, or
echo  allow it, then run restore.bat again from the META disc.  See
echo  "SMARTSCREEN WARNING" and "SMART APP CONTROL" in
echo  RESTORE_WINDOWS.txt, in the folder
echo    !TM_DOCS!
echo  Or use another Windows computer, or the Python reader: see
echo  "MANUAL PYTHON RESTORE" in the same file.
echo ============================================================
pause
exit /b 64

REM ----- RESTORE_FAILURES.txt (#799) -----------------------------------
REM :drop_old_failures removes a RESTORE_FAILURES.txt an earlier restore
REM left in the target (only one that starts with the tiers' header), so
REM that one there after tier 1 has run was written by this run.
:drop_old_failures
if not exist "%TARGET%\RESTORE_FAILURES.txt" goto :eof
set "DOF_LINE="
set /p "DOF_LINE=" <"%TARGET%\RESTORE_FAILURES.txt"
if "!DOF_LINE:~0,6!"=="LCSAS " del /f /q "%TARGET%\RESTORE_FAILURES.txt" >nul 2>nul
goto :eof

REM :count_failures sets NR_M to the rows of RESTORE_FAILURES.txt that say
REM "pack not found" (#887) (the rows are path TAB reason TAB blob id;
REM the column line's reason is "reason", and the header lines have no
REM TAB).  Up to rc13 it counted the other errors too, for a count on
REM screen; since rc14 (Q3) the restore program's count is the only one.
REM eol is the tab too: the default ; would skip a row whose path starts
REM with ;.  Each reason is handed to :count_row in NR_R, never as an
REM argument: it can hold " < > |, which CALL would parse again.
:count_failures
set "NR_M=0"
if not exist "%TARGET%\RESTORE_FAILURES.txt" goto :eof
for /f "usebackq eol=	 tokens=2 delims=	" %%B in ("%TARGET%\RESTORE_FAILURES.txt") do (
    set "NR_R=%%B"
    call :count_row
)
goto :eof
:count_row
if /i "!NR_R:~0,15!"=="pack not found:" set /a NR_M+=1
goto :eof

REM Reached only via `goto` from tier 1's exit 4 when RESTORE_FAILURES.txt
REM has a "pack not found" row (#887): a data disc was not in a drive
REM and tier 1 could not ask for it (#909).  Everything else is restored,
REM and the same restore, run again with that disc in, restores the
REM rest.  So, as at :tier1_stopped, the tools folder and "Resume LCSAS
REM restore.bat" stay and no other set is offered; the exit code is 4.
REM At top level for the same reason as :wrong_password.
:restore_discs_missing
del /f /q "%PWFILE%" >nul 2>nul
echo.
echo ============================================================
REM #1002: "entries", and what one can be: a row of the list may be a
REM whole folder.  rc14 Q3: no count here, as at :restore_partial.
echo  The restore finished, but some entries could not be restored.
echo  An entry can be a whole folder: the files inside it are missing too.
echo  Everything else was restored to: !TARGET!
echo  The items, and why, are listed in
echo    !TARGET!\RESTORE_FAILURES.txt
for %%I in ("%RECOVERY%\docs") do set "TM_DOCS=%%~fI"
echo  See "ITEMS NOT RESTORED" in RESTORE_WINDOWS.txt for what to do, in
echo  the folder
echo    !TM_DOCS!
echo.
echo  Some of them could not be read: a data disc was not in a drive
echo  ^("pack not found" in that list^).  Insert the data disc^(s^), then
echo  run the same restore again, into the same folder:
if defined RESUME_CMD (
    if defined DESK_LAUNCHER echo  double-click "Resume LCSAS restore.bat" on your Desktop,
    if defined DESK_LAUNCHER echo  or type this command:
    if not defined DESK_LAUNCHER echo  type this command:
    echo    "!RESUME_CMD!"
    echo  The META disc is not needed for that.
) else (
    echo  run restore.bat again from the META disc, and choose the same
    echo  folder.
)
echo  It skips the files already restored.  Run by a double-click or
echo  from a Command Prompt window, it asks for each disc it needs by
echo  its label.  If you do not have one of them, type s at its
echo  question: that disc is skipped and the restore finishes.
echo ============================================================
pause
exit /b 4

REM Reached only via `goto` from tier 1 when it stopped with exit code 75
REM (the reader typed q at the disc prompt) or 74 (the disk is full), or
REM with any exit code but 0, 4 or 77 when the backup set has no data\
REM folder, so tier 2 cannot run (#615).  At top level for the same
REM reason as :wrong_password.  Tier 1 never removes a file it has
REM restored, and a new run skips every file that is already complete
REM (#92).  The tools folder stays (#609).  Tier 1's own 2 is its usage
REM error; restore.bat's 2 means restore.bat was called wrongly, so it
REM ends with 1, as for any other failure (#887).
:tier1_crashed
REM lcsas-restore.exe crashed (#1069): code RC.  This script's own exit
REM code is 1, a failure: a Windows error code means nothing past here.
del /f /q "%PWFILE%" >nul 2>nul
echo.
echo ============================================================
echo  The restore program lcsas-restore.exe crashed ^(code !RC!^).
echo  Running it again would only crash the same way on this computer.
echo.
echo  The files restored so far are kept in:
echo    !TARGET!
echo.
echo  The disc also carries a Python reader that restores the same
echo  backup without this program: see "MANUAL PYTHON RESTORE" in
echo    !RECOVERY!\docs\RESTORE_WINDOWS.txt
echo  Or try the restore on another computer.
if exist "%TARGET%\LCSAS_NOT_FINISHED.txt" echo.
if exist "%TARGET%\LCSAS_NOT_FINISHED.txt" echo  Restore into a new, empty folder, not that one: files
if exist "%TARGET%\LCSAS_NOT_FINISHED.txt" echo  rustic-static.exe left there may be incomplete.
echo ============================================================
pause
exit /b 1

:clear_typed
REM #1226 (restore-bat-11): the password, or the share cards, typed in
REM this window stay on its screen for the hours the restore runs, and
REM the arrow keys bring them back.  cls clears the screen and what can
REM be scrolled back to, doskey /reinstall the list of typed lines.  A
REM password from a file or a variable was never shown: nothing is
REM cleared then.  What the restore works on is said again, and so is
REM every warning from before the password that still holds: the disc
REM this script runs from must stay in, there is no pack cache, the disc
REM prompts have no labels.
set "PW_ON_SCREEN="
doskey /reinstall >nul 2>nul <nul
cls
echo.
echo  The window was cleared, so that what you typed does not stay on it.
if defined LIST_SNAPSHOTS goto :eof
echo  Restoring !SET_NAME! into:
echo     !TARGET!
echo  A click in this window pauses it: press Esc to go on.
if not defined STAYING_ON_DISC goto :ct_disc_said
echo [lcsas-restore] the programs are not in !TOOLS_TOP! -- staying on disc.
echo                 Do not eject the META disc until the restore has finished.
call :say_stay_why
:ct_disc_said
if not defined CACHE_OK echo [lcsas-restore] there is no pack cache folder, so a disc may be asked for
if not defined CACHE_OK echo                 more than once.
if not defined CATALOG_PICK goto :eof
if not defined CATALOG_ARG echo [lcsas-restore] the disc prompts will not name the discs.
goto :eof

:say_rebuild
REM The share cards cannot be combined by this run.  The steps of the
REM guide write the password to a file and show nothing (#1062), so there
REM is nothing to type at the "Password:" that comes next: quit first,
REM as one restore runs at a time.
echo                 If you know the password, type it below.  If not, type
echo                 Q then ENTER to quit.  Rebuild the password into a file
echo                 as RESTORE_WINDOWS.txt "SHARE CARDS" says, then start
echo                 again with restore.bat --password-file and the name of
echo                 that file.
goto :eof

:say_stay_why
REM Why the copy may have failed, and what a reader with one disc drive
REM can do (#1219): the data discs need the drive this disc is in.
echo                 The drive of that folder may be full, or antivirus software
echo                 may have blocked a program ^(see "SMARTSCREEN WARNING" in
echo                 RESTORE_WINDOWS.txt^).
echo                 The data discs then need another disc drive.  With only one
echo                 drive, press Ctrl-C now, free some space or allow the
echo                 programs ^(or set LCSAS_TOOLS_DIR to a new folder on another
echo                 drive^), and run restore.bat again.
goto :eof

:t1_check
REM T1_HERE = 1 when lcsas-restore.exe is here and starts (#1219); T1_BAD
REM = 1 when it is here and does not: antivirus or Smart App Control
REM blocks it, or this Windows cannot run it.  --help prints the usage
REM and ends with 0.  The exit code is set to 99 first: a program cmd
REM cannot start may leave it as it was.  Tried twice, two seconds
REM apart: a virus scanner may hold a program that was just copied.
set "T1_HERE="
set "T1_BAD="
set "T1_EXE=%RECOVERY%\bin\%ARCH%\lcsas-restore.exe"
if not exist "%T1_EXE%" goto :eof
cmd /c exit 99 <nul
"%T1_EXE%" --help >nul 2>nul <nul
if "%ERRORLEVEL%"=="0" goto :t1_starts
ping -n 3 127.0.0.1 >nul 2>nul <nul
if not exist "%T1_EXE%" goto :eof
cmd /c exit 99 <nul
"%T1_EXE%" --help >nul 2>nul <nul
if "%ERRORLEVEL%"=="0" goto :t1_starts
set "T1_BAD=1"
goto :eof
:t1_starts
set "T1_HERE=1"
goto :eof

:snap_count
REM %1 = the first word of a line of the list of snapshots: SNAP_N is one
REM more when it starts with SNAP8.  (What is left of the word after the
REM first SNAP8 in it, put behind SNAP8, is then the word again.  The #
REM keeps that rest from being empty.)
set "SN_ID=%~1#"
set "SN_REST=!SN_ID:*%SNAP8%=!"
if "%SNAP8%!SN_REST!"=="!SN_ID!" set /a SNAP_N+=1
goto :eof

:is_crash
REM %1 = an exit code.  IS_CRASH = 1 when it is a Windows error code
REM (negative, 0xC0000005 and the like: the program crashed), but not
REM 0xC000013A (-1073741510), the code of a program ended with Ctrl-C.
set "IS_CRASH="
if "%~1"=="" goto :eof
if %~1 lss 0 set "IS_CRASH=1"
if "%~1"=="-1073741510" set "IS_CRASH="
goto :eof

:tier1_stopped
del /f /q "%PWFILE%" >nul 2>nul
if "%RC%"=="2" set "RC=1"
echo.
echo ============================================================
echo  The restore stopped before it finished ^(code %RC%^).
if "%RC%"=="75" echo  You stopped it at the disc box.
if "%RC%"=="-1073741510" echo  It was stopped with Ctrl-C.
if "%RC%"=="74" echo  The disk is full.  Free some space ^(or restore to a bigger
if "%RC%"=="74" echo  disk^), then carry on as below.
REM #1219: the pack cache is often the biggest thing on that disk.
REM Said only when it is on the drive that filled up, the restore
REM folder's: elsewhere, deleting it gives that drive no room.  One
REM question a line: wine 9's cmd said "Syntax error" to all in one.
if not "%RC%"=="74" goto :cache_room_said
if not defined CACHE_OK goto :cache_room_said
for %%I in ("%TARGET%") do set "SP_TDRV=%%~dI"
for %%I in ("%LCSAS_PACK_CACHE_DIR%") do set "SP_CDRV=%%~dI"
if not "!SP_TDRV:~1!"==":" goto :cache_room_said
if /i not "!SP_TDRV!"=="!SP_CDRV!" goto :cache_room_said
echo  The pack cache, the copies of the discs read so far, is in
echo    !LCSAS_PACK_CACHE_DIR!
echo  What is in it can be deleted to make room; the restore then
echo  asks for those discs again.
:cache_room_said
echo  The pack cache, the copies of the discs read so far, is in
echo    !LCSAS_PACK_CACHE_DIR!
echo  What is in it can be deleted to make room; the restore then
echo  asks for those discs again.
:cache_room_said
echo.
echo  The files restored so far are kept in:
echo    !TARGET!
echo.
if exist "%TARGET%\LCSAS_NOT_FINISHED.txt" goto :stopped_new_folder
if defined RESUME_CMD (
    if defined DESK_LAUNCHER echo  To carry on, double-click "Resume LCSAS restore.bat" on
    if defined DESK_LAUNCHER echo  your Desktop, or type this command:
    if not defined DESK_LAUNCHER echo  To carry on, type this command:
    echo    "!RESUME_CMD!"
    echo  The META disc is not needed for that.  It skips the files that
    echo  are already there and goes on from where it stopped.
) else (
    echo  To carry on, run restore.bat again from the META disc and
    echo  choose the same folder.  It skips the files that are already
    echo  there and goes on from where it stopped.
)
goto :stopped_said
:stopped_new_folder
REM #1321: tier 2 ran after tier 1 and did not finish.
echo  Do not carry on into that folder: files in it may be incomplete.
echo  Run restore.bat again from the META disc and give it a new, empty
echo  folder.
:stopped_said
echo ============================================================
pause
exit /b %RC%

REM ----- Tier 2 on LCSAS discs (rc16, #1231) ----------------------------
REM rustic-static reads a repository from one folder: config, keys\,
REM index\, snapshots\, and data\ with EVERY pack a snapshot needs.  On
REM LCSAS discs the packs of a set are spread over the data discs.  Since
REM rc16 each data disc carries metadata\<id>\LCSAS_PACKS.txt (FORMAT.txt,
REM "PACK LIST"): every pack of the set on a disc.  A list whose first
REM line is "# lcsas-pack-list 1 complete=yes" names every pack the
REM snapshots beside it need.  When ONE place already holds every pack
REM it names (the pack cache, or one data disc in a drive), the script
REM puts the set together in TOOLS\tier2-repo\<id>: config, keys\, index\
REM and snapshots\ copied from the list's folder, and data\ a junction
REM (mklink /J: no administrator needed) to that place's data\.  Nothing
REM else: no pack is copied and no disc is asked for (restore.sh does
REM both; owner, #1231).  So a set spread over several discs, with no
REM pack cache that holds it all, has no tier 2 on Windows.
REM
REM The junction is removed by itself, with rmdir and no /s, which takes
REM away the link and never what it points to (:t2_clear).  Nothing here
REM deletes tier2-repo or a folder in it with rmdir /s: a cmd that went
REM through the junction would delete the pack cache, or the reader's own
REM LCSAS_PACK_CACHE_DIR.  And while tier2-repo is still there, the run
REM leaves no .done and keeps in-place\ (see :all_done).

REM :t2_after_t1 -- tier 1 failed with RC (not 0, 4, 74, 75 or 77).
REM T2_AFTER: nothing when tier 2 runs (the set has its own data\, or
REM :t2_place found a place), else crashed or stopped: tier 1's stop.
:t2_after_t1
set "T2_AFTER="
if exist "%REPO%\data\" goto :eof
call :t2_place
if defined T2_PLACE goto :eof
call :t2_say_why
set "T2_AFTER=stopped"
if defined IS_CRASH set "T2_AFTER=crashed"
goto :eof

REM :t2_place -- for the chosen set (REPO): T2_PLACE, a folder whose
REM data\<xx>\<id> holds every pack of its pack list, or nothing, and
REM then in T2_WHY the reason in words when there is one worth saying
REM (T2_SPREAD when the list is good but no one place holds it all).
REM Also T2_LIST (the list), T2_META (its folder: the snapshots it speaks
REM for), T2_ID (the set's folder name) and T2_ONE (its first pack).
REM A list in another folder than REPO is used only when that folder
REM holds every snapshot of REPO (:t2_covers), as in restore.sh.
REM The list: the set's own folder first, then each data disc in a drive
REM (as at "Where tier 1 looks for discs"); the first one found decides.
REM The places: the pack cache, then each data disc in a drive, each
REM checked on its own: packs from two places are never mixed.
:t2_place
set "T2_PLACE="
set "T2_WHY="
set "T2_SPREAD="
set "T2_LIST="
set "T2_META="
set "T2_ONE="
set "T2_OK="
if not exist "%RECOVERY%\bin\%ARCH%\rustic-static.exe" goto :eof
for %%I in ("%REPO%") do set "T2_ID=%%~nxI"
if not exist "%REPO%\LCSAS_PACKS.txt" goto :t2_place_drives
set "T2_META=%REPO%"
set "T2_LIST=%REPO%\LCSAS_PACKS.txt"
call :t2_list_check
if not defined T2_OK goto :eof
goto :t2_place_tries
:t2_place_drives
REM The first list found on a drive decides, unless it does not cover
REM REPO's snapshots (:t2_covers): then the next drive's is tried, and
REM the first such list is named should none cover them.
set "T2_FIRST_WHY="
set "T2_DONE="
for %%L in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do (
    if not defined T2_DONE if exist "%%L:\data\" if exist "%%L:\metadata\!T2_ID!\LCSAS_PACKS.txt" call :t2_place_meta %%L
)
if not defined T2_DONE set "T2_WHY=!T2_FIRST_WHY!"
if not defined T2_DONE set "T2_META="
if not defined T2_OK goto :eof
:t2_place_tries
set "T2_TRY=%LCSAS_PACK_CACHE_DIR%"
if not defined LCSAS_PACK_CACHE_DIR set "T2_TRY=%TOOLS%\pack-cache"
if "%T2_TRY:~-1%"=="\" set "T2_TRY=%T2_TRY:~0,-1%"
call :t2_place_try
if defined T2_PLACE goto :eof
for %%L in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do (
    if not defined T2_PLACE if exist "%%L:\data\" if exist "%%L:\metadata\" call :t2_place_drive %%L
)
if defined T2_PLACE goto :eof
set "T2_SPREAD=1"
set "T2_WHY=no one place holds all of its packs: not the pack cache, and not one data disc in a drive"
goto :eof
:t2_place_drive
set "T2_TRY=%~1:"
call :t2_place_try
goto :eof
:t2_place_meta
REM %1 = a drive letter whose metadata\<id>\ holds a pack list.
set "T2_META=%~1:\metadata\%T2_ID%"
set "T2_LIST=%T2_META%\LCSAS_PACKS.txt"
call :t2_list_check
if not defined T2_OK set "T2_DONE=1"
if not defined T2_OK goto :eof
call :t2_covers
if not defined T2_UNCOVERED set "T2_DONE=1"
if not defined T2_UNCOVERED goto :eof
if not defined T2_FIRST_WHY set "T2_FIRST_WHY=!T2_WHY!"
set "T2_OK="
goto :eof

REM :t2_covers -- T2_UNCOVERED: the first snapshot of REPO\snapshots that
REM T2_META\snapshots does not hold (they are named by their content),
REM with the reason in T2_WHY; nothing when T2_META is REPO or holds
REM them all.  rustic-static.exe restores REPO's snapshots, the ones the
REM run named, and a complete list speaks only for the snapshots beside it.
:t2_covers
set "T2_UNCOVERED="
if /i "%T2_META%"=="%REPO%" goto :eof
for /f "delims=" %%S in ('dir /a-d /b "%REPO%\snapshots" 2^>nul ^<nul') do (
    if not defined T2_UNCOVERED if not exist "%T2_META%\snapshots\%%S" set "T2_UNCOVERED=%%S"
)
if not defined T2_UNCOVERED goto :eof
set "T2_WHY=the pack list in %T2_META% does not cover its snapshot !T2_UNCOVERED! (a newer data disc may carry one that does)"
goto :eof

REM :t2_list_check -- T2_OK when T2_LIST is a list tier 2 may go by: its
REM first line (for /f skips blank ones) is the complete=yes marker, and
REM every other line that does not start with # is one pack,
REM "sha256|size|labels", with at least one.  Else the reason in T2_WHY.
REM The marker is compared through a variable: a "=" typed into an if
REM line is a separator to cmd.  The id is 64 characters when its first
REM 64 characters, after 64 "#" are put behind it, are the id itself: a
REM shorter id takes in a "#", a longer one is cut.  No offset past the
REM end is ever read: wine and cmd give different answers there.
:t2_list_check
set "T2_FIRST="
for /f "usebackq delims=" %%A in ("%T2_LIST%") do if not defined T2_FIRST set "T2_FIRST=%%A"
set "T2_MARK=# lcsas-pack-list 1 complete=no"
set "T2_WHY=its pack list is not complete (the password was not at hand when the disc was made)"
if "!T2_FIRST!"=="!T2_MARK!" goto :eof
set "T2_MARK=# lcsas-pack-list 1 complete=yes"
set "T2_WHY=its pack list is not in a format this script knows"
if not "!T2_FIRST!"=="!T2_MARK!" goto :eof
set "T2_N=0"
set "T2_BAD="
set "T2_H64=################"
set "T2_H64=!T2_H64!!T2_H64!!T2_H64!!T2_H64!"
for /f "usebackq eol=# tokens=1-3 delims=|" %%P in ("%T2_LIST%") do (
    set "T2_ROW=%%P"
    set "T2_PAD=%%P!T2_H64!"
    if "%%R"=="" set "T2_BAD=1"
    if not "!T2_PAD:~0,64!"=="!T2_ROW!" set "T2_BAD=1"
    if not defined T2_ONE set "T2_ONE=%%P"
    set /a T2_N+=1
)
if defined T2_BAD goto :eof
set "T2_WHY=its pack list names no pack on a disc"
if "%T2_N%"=="0" goto :eof
set "T2_WHY="
set "T2_OK=1"
goto :eof

REM :t2_place_try -- T2_PLACE = T2_TRY when T2_TRY\data\<xx>\<id> is
REM there for every pack of T2_LIST.
:t2_place_try
if not exist "%T2_LIST%" goto :eof
if not exist "%T2_TRY%\data\" goto :eof
set "T2_MISS="
for /f "usebackq eol=# tokens=1 delims=|" %%P in ("%T2_LIST%") do (
    set "T2_ROW=%%P"
    if not defined T2_MISS if not exist "%T2_TRY%\data\!T2_ROW:~0,2!\%%P" set "T2_MISS=1"
)
if defined T2_MISS goto :eof
set "T2_PLACE=%T2_TRY%"
goto :eof

REM :t2_build -- T2_BUILT = TOOLS\tier2-repo\<id>, the set put together
REM for rustic-static (see above), or nothing, with the reason in T2_WHY.
REM config, keys\ and index\ come from the list's folder (its index is
REM what the complete list was checked against), snapshots\ from REPO:
REM rustic-static.exe restores the snapshot the run named (:t2_covers
REM checked the list's folder holds each of them).  Keys are named by
REM their content, so the keys of the folder in use (REPO, whose password
REM was checked) are added when the list's folder is another one, as
REM restore.sh does.  The junction is checked by a
REM pack read through it: a junction must point to a folder on a drive
REM of this computer, so one to a network folder fails here.
:t2_build
set "T2_BUILT="
call :use_tools
call :t2_clear "%TOOLS%"
set "T2_DIR=%TOOLS%\tier2-repo\%T2_ID%"
REM The longest path it makes is a snapshot's, T2_DIR\snapshots\<64>
REM (a pack's, T2_DIR\data\xx\<64>, is 2 shorter).  At 260 characters
REM or more cmd's "if exist" (and many programs) fail on it, and xcopy
REM /i still makes the folders, so it is checked before anything.  The
REM path is followed by 300 "#": the character at offset 259 is "#"
REM unless the path is that long (wine gives the whole value for an
REM offset past the end, where cmd gives nothing).
set "T2_H=##########"
set "T2_H=!T2_H!!T2_H!!T2_H!!T2_H!!T2_H!!T2_H!!T2_H!!T2_H!!T2_H!!T2_H!"
set "T2_LONG=%T2_DIR%\snapshots\%T2_ONE%!T2_H!!T2_H!!T2_H!"
set "T2_WHY=the path of a file in %T2_DIR% would be longer than Windows allows (260 characters): set LCSAS_TOOLS_DIR to a short folder, such as C:\lcsas-tools, and start again"
if not "!T2_LONG:~259,1!"=="#" goto :t2_build_failed
set "T2_WHY=it cannot be put together in %TOOLS%\tier2-repo"
if exist "%T2_DIR%\" goto :t2_build_failed
mkdir "%T2_DIR%" 2>nul
if not exist "%T2_DIR%\" goto :t2_build_failed
copy /Y "%T2_META%\config" "%T2_DIR%\config" >nul 2>nul
attrib -r "%T2_DIR%\config" >nul 2>nul <nul
for %%E in (keys index) do xcopy /e /i /q /y "%T2_META%\%%E" "%T2_DIR%\%%E" >nul 2>nul <nul
xcopy /e /i /q /y "%REPO%\snapshots" "%T2_DIR%\snapshots" >nul 2>nul <nul
REM One test per line: wine's cmd cannot parse "if /i not ... if ...".
set "T2_OTHER="
if /i not "%T2_META%"=="%REPO%" set "T2_OTHER=1"
if defined T2_OTHER if exist "%REPO%\keys\" xcopy /e /i /q /y /r /c "%REPO%\keys" "%T2_DIR%\keys" >nul 2>nul <nul
set "T2_WHY=its config, keys, index or snapshots could not be copied to %T2_DIR%"
if not exist "%T2_DIR%\config" goto :t2_build_failed
if not exist "%T2_DIR%\keys\" goto :t2_build_failed
if not exist "%T2_DIR%\index\" goto :t2_build_failed
if not exist "%T2_DIR%\snapshots\" goto :t2_build_failed
REM A file of each, not just the folders: xcopy /i makes a folder even
REM when its files fail to copy.
set "T2_SNAP1="
for /f "delims=" %%F in ('dir /a-d /b "%REPO%\snapshots" 2^>nul ^<nul') do if not defined T2_SNAP1 set "T2_SNAP1=%%F"
set "T2_IDX1="
for /f "delims=" %%F in ('dir /a-d /b "%T2_META%\index" 2^>nul ^<nul') do if not defined T2_IDX1 set "T2_IDX1=%%F"
if defined T2_SNAP1 if not exist "%T2_DIR%\snapshots\!T2_SNAP1!" goto :t2_build_failed
if defined T2_IDX1 if not exist "%T2_DIR%\index\!T2_IDX1!" goto :t2_build_failed
if defined T2_OTHER echo [lcsas-restore] the pack list is in !T2_META!: rustic-static.exe reads the
if defined T2_OTHER echo                 backup set's index from there.
set "T2_PROBE=%T2_DIR%\data\!T2_ONE:~0,2!\!T2_ONE!"
mklink /J "%T2_DIR%\data" "%T2_PLACE%\data" >nul 2>nul <nul
set "T2_WHY=a junction to %T2_PLACE%\data could not be made in %T2_DIR%"
if not exist "!T2_PROBE!" goto :t2_build_failed
set "T2_WHY="
set "T2_BUILT=%T2_DIR%"
goto :eof
:t2_build_failed
call :t2_clear "%TOOLS%"
goto :eof

REM :t2_clear -- %~1 = a folder that may hold tier2-repo\.  Removes it
REM one item at a time: first each set's data\ junction, with rmdir and
REM no /s (the link only), then the copied items by name, then the empty
REM folders, again with no /s.  Whatever is still there stays (a data\
REM that is not a junction, say): see :all_done.
:t2_clear
if not exist "%~1\tier2-repo\" goto :eof
for /f "delims=" %%D in ('dir /ad /b "%~1\tier2-repo" 2^>nul ^<nul') do call :t2_clear_set "%~1\tier2-repo\%%D"
rmdir "%~1\tier2-repo" 2>nul
goto :eof
:t2_clear_set
rmdir "%~1\data" 2>nul
if exist "%~1\keys\" rmdir /s /q "%~1\keys" 2>nul
if exist "%~1\index\" rmdir /s /q "%~1\index" 2>nul
if exist "%~1\snapshots\" rmdir /s /q "%~1\snapshots" 2>nul
del /f /q "%~1\config" >nul 2>nul
rmdir "%~1" 2>nul
goto :eof

REM :t2_say_why -- why rustic-static.exe cannot read this backup set
REM (T2_WHY), when there is something to say: a pack list was found, or
REM the set could not be put together.  Never "[tier 2]": that marks a
REM tier 2 that ran.
:t2_say_why
if not defined T2_WHY goto :eof
echo [lcsas-restore] rustic-static.exe cannot restore this backup set either:
echo                 !T2_WHY!.
if not defined T2_SPREAD goto :eof
echo                 On Windows a backup set spread over several data discs,
echo                 with no pack cache that holds all of its packs, can be
echo                 read only by lcsas-restore.exe.
goto :eof
