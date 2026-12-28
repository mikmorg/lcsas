#!/bin/sh
# restore.sh -- POSIX-sh driver for the LCSAS recovery cascade.
#
# Bare-minimum restore is prebuilt static binaries + POSIX sh ONLY.
# Python is NOT on the bare path; it lives on a separate tier (3) that
# is only reached when every C-based option has failed.
#
# Cascade (bare-minimum path = tiers 1-2):
#
#   Tier 1.  bin/<arch>/lcsas-restore        prebuilt static C89 binary
#   Tier 2.  bin/<arch>/rustic-static        vendored Rust binary (cross-check)
#   Tier 2b. bin/<arch>/restic (or PATH)     stock restic/rustic — independent
#                                            audited reader of the same format
#   ----- Bare minimum stops here.  None of the above needs Python. -----
#   Tier 3.  python3 python_reader.py  (only if all above failed)
#
# The script can be invoked two ways:
#
#   1. Auto-locate from script path:
#        sh /path/to/restore.sh [--restore-folder DIR] [--snapshot ID]
#      Recovery root is auto-detected from $0's location.
#
#   2. Explicit:
#        sh restore.sh [--restore-folder DIR] [--snapshot ID] RECOVERY_ROOT
#
#   Flags come first: --restore-folder DIR and --snapshot ID name the
#   restore folder and the snapshot; RECOVERY_ROOT is the one positional
#   argument; see --help.
#
# Inputs:
#   $LCSAS_PASSWORD  -- if set, used as password (otherwise prompts on stdin)
#   $LCSAS_PASSWORD_FILE -- if set, path to a password file (overrides above)
#   $LCSAS_SHARES_DIR -- if set, a folder of share card files: the password
#                       is rebuilt from them (after the two above)
# With none of these, the script asks: for the share cards when the set's
# marker (metadata/<id>/LCSAS_BACKUP_SET.txt) says its password is split, else
# for the password, again after a wrong one.
#
# Documented exit codes (recovery/docs/RESTORE.txt, "EXIT CODES"):
#   0    success
#   1    generic failure (no repository, unsupported OS/arch, not enough
#        free space, no recovery method available, a data disc that
#        lists no backup of the chosen set with no other disc put in
#        (#1313), a tier that failed, etc.)
#   2    usage error: this script was called wrongly
#   3    --check-disc: no image, no recovery tree or no lcsas-ecc, or the
#        image could not be read or repaired
#   4    the restore finished, but some items could not be restored:
#        they are listed in <target>/RESTORE_FAILURES.txt (#799).  When
#        a disc was not there ("pack not found" rows), the tools folder
#        and resume.sh stay: insert it and run resume.sh (#887)
#   5    --check-disc: no ECC data lcsas-ecc can use: the image has none,
#        or its ECC data is too damaged to trust (#1139).  Nothing was
#        changed (lcsas-ecc verify's own code for that is 2; #887)
#   64   no recovery binary available at any tier (issue #225), or none
#        that can read the chosen set: rustic or restic is here, but the
#        set has no pack list they may use and tier 3 cannot run (#1231)
#   65   the reader stopped at a question this script asked
#   74   the disk is full; free some space, then carry on with resume.sh
#   75   the reader typed q at the disc prompt of tier 1 (#615), of tier
#        3, or the one this script shows for tiers 2 and 2b (#1231)
#   77   a repository key rejected the password (any tier, #805), or the
#        reader stopped at the password or share card prompt
#   129, 130, 143  the terminal closed, Ctrl-C, killed with TERM
# Any other code is the one the tier that ran stopped with; a tier's own
# 2 (its usage error) is reported as 1 (#887).
#
# Tools folder (#609): run off a disc, the script copies itself, this
# computer's binaries, the docs and the meta disc's metadata/ into
# $LCSAS_TOOLS_DIR (default $HOME/lcsas-tools) and runs from
# there.  The pack cache, a copy of the catalog and resume.sh live
# there too.  It is removed after a restore that succeeds, or that
# finishes with items not restored (exit 4) unless a disc was not there,
# and kept after any other exit, so `sh <tools>/resume.sh` can carry on.
# --list-snapshots restores nothing and keeps it, so a stopped restore
# can still be carried on (#1193).

set -eu

# A retired environment variable, set, is refused before anything else
# happens (#934): its value would be silently ignored otherwise.
for _old_new in \
    LCSAS_REPO:LCSAS_BACKUP_SET \
    LCSAS_PWFILE:LCSAS_PASSWORD_FILE \
    LCSAS_TARGET:LCSAS_PLATFORM \
    LCSAS_ALLOW_TMPFS_TARGET:LCSAS_ALLOW_TMPFS_RESTORE_FOLDER \
    LCSAS_FORBID_TMPFS_TARGET:LCSAS_FORBID_TMPFS_RESTORE_FOLDER \
    LCSAS_FORCE_NONEMPTY_TARGET:LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER
do
    _old="${_old_new%%:*}"
    eval "_old_set=\${$_old+x}"
    if [ -n "$_old_set" ]; then
        printf 'restore.sh: %s was renamed: use %s\n' "$_old" "${_old_new#*:}" >&2
        exit 2
    fi
done
unset _old_new _old _old_set


# Test-infrastructure hook (issue #213): when `LCSAS_SHELL_TRACE` is
# set to a writable path, the script emits a `bash -x`-style trace
# of every executed line to that file.  Honoured only when bash is
# the interpreter (BASH_XTRACEFD is bash-specific); dash/POSIX-sh
# ignore the hook and run normally.  No production-path effect.
# The BASH_VERSION check is what makes "ignore" true (#569): the copy
# relocated to RAM re-runs under /bin/sh with the variable still set,
# and dash has no LINENO, so PS4's $LINENO failed `set -u` there.
if [ -n "${LCSAS_SHELL_TRACE:-}" ] && [ -n "${BASH_VERSION:-}" ]; then
    # 9 is a high enough fd to avoid clashing with stdin/stdout/stderr
    # or any of the script's later `exec N>...` redirections.
    exec 9>>"$LCSAS_SHELL_TRACE"
    # shellcheck disable=SC2154,SC3028
    BASH_XTRACEFD=9
    # shellcheck disable=SC3043
    PS4='+ $LINENO '
    set -x
fi

# Stamped at meta disc build time by src/lcsas/meta/builder.py.
LCSAS_RESTORE_BUILD_SHA="@@BUILD_SHA@@"
LCSAS_RESTORE_BUILD_DATE="@@BUILD_DATE@@"

# ── Argument handling and auto-discovery ──────────────────────────

SCRIPT="$(
    # POSIX-portable realpath approximation.
    cd "$(dirname "$0")" 2>/dev/null && pwd -P
)/$(basename "$0")"
SCRIPT_DIR="$(dirname "$SCRIPT")"

# ── Single-drive guard: relocate to RAM once the arguments are read ─
#
# If this script is being interpreted off a read-only optical disc
# (the meta disc), `sh` keeps an open file descriptor on it and the
# heir cannot eject -- which is fatal for anybody with only ONE
# optical drive.  Detect that case and re-exec ourselves from a
# writable directory after copying the script + the chosen binary
# tier into RAM (or any host writable dir).  Subsequent disc swaps
# then operate freely.  The check runs after the arguments are read
# (#800), below; these are its helpers.
#
# LCSAS_RELOCATED is the sentinel: when set, we are the in-RAM copy
# and its value is the path of the original meta disc mount.

find_meta_mount() {
    # Print the filesystem mount point covering "$1" on stdout.
    # Falls back to "$1" itself when neither findmnt nor df work.
    if command -v findmnt >/dev/null 2>&1; then
        m="$(findmnt -n -o TARGET --target "$1" 2>/dev/null || true)"
        if [ -n "$m" ]; then printf '%s\n' "$m"; return; fi
    fi
    if command -v df >/dev/null 2>&1; then
        # POSIX df -P prints the mount point in field 6 of line 2.
        m="$(df -P "$1" 2>/dev/null | awk 'NR==2 {
            out=""; for (i=6;i<=NF;i++) out=out (i>6?" ":"") $i; print out
        }')"
        if [ -n "$m" ]; then printf '%s\n' "$m"; return; fi
    fi
    printf '%s\n' "$1"
}

# host_triple OS MACHINE: the rust triple of the recovery/bin/<triple>/
# folder for this computer (OS from uname -s, MACHINE from uname -m), or
# nothing when the discs carry no programs for it.  The one table of the
# six targets the meta disc builder bundles (recovery/UPSTREAM.sha256).
# An ARMv6 processor maps to armv7: only the stock restic in that folder
# runs there (#803, see OLD_ARM).
host_triple() {
    case "$1" in
        Linux)
            case "$2" in
                x86_64|amd64)      echo x86_64-unknown-linux-musl ;;
                aarch64|arm64)     echo aarch64-unknown-linux-musl ;;
                armv7*|armv6*|arm) echo armv7-unknown-linux-gnueabihf ;;
            esac ;;
        Darwin)
            case "$2" in
                arm64|aarch64)     echo aarch64-apple-darwin ;;
                x86_64)            echo x86_64-apple-darwin ;;
            esac ;;
        MINGW*|MSYS*|CYGWIN*|Windows*)
            case "$2" in
                x86_64|amd64)      echo x86_64-pc-windows-gnu ;;
            esac ;;
    esac
}

# target_fstype DIR: the FSTYPE of the filesystem holding DIR; empty when
# undetectable.  Never returns non-zero (set -e safety).
# LCSAS_PROC_MOUNTS (test seam) points the fallback parser at an
# alternate mount table AND bypasses findmnt so the awk path is
# exercisable on hosts that have findmnt.  Used for the restore target
# (BOOT-05) and for the tools folder (a live USB's $HOME is RAM).
target_fstype() {
    target_mount_col "$1" FSTYPE
}

# target_mount_col DIR COLUMN: the SOURCE, FSTYPE or OPTIONS of the
# filesystem holding DIR, as findmnt names them (the columns 1, 3 and 4
# of /proc/mounts); empty when undetectable.  Never returns non-zero.
target_mount_col() {
    if [ -z "${LCSAS_PROC_MOUNTS:-}" ] && command -v findmnt >/dev/null 2>&1; then
        findmnt -n -o "$2" --target "$1" 2>/dev/null || true
        return 0
    fi
    _tft_table="${LCSAS_PROC_MOUNTS:-/proc/mounts}"
    [ -r "$_tft_table" ] || return 0
    case "$2" in
        SOURCE) _tft_col=1 ;;
        FSTYPE) _tft_col=3 ;;
        *)      _tft_col=4 ;;
    esac
    # Longest-prefix match of the target's canonical path against the
    # mount-point column; same-length later entries win (overmounts
    # append to the table).
    awk -v p="$(cd "$1" 2>/dev/null && pwd -P)" -v c="$_tft_col" '
        {
            pre = ($2 == "/") ? "/" : $2 "/"
            if (p != "" && (p == $2 || index(p, pre) == 1) &&
                length($2) >= l) { l = length($2); t = $c }
        }
        END { print t }' "$_tft_table" 2>/dev/null || true
    return 0
}

# ram_fstype DIR: the type of the filesystem holding DIR when what is
# written there is kept in RAM, else nothing (#1195).  That is tmpfs or
# ramfs, and the root of a live USB session, which findmnt calls
# overlay (or aufs), not tmpfs: one whose upperdir= is on a tmpfs
# (Debian, Fedora: under /run); Ubuntu's, whose source is /cow, when its
# upperdir= is not to be seen from the session; and an older Fedora's
# /dev/mapper/live-rw.  An overlay whose upper layer is on a disk (a
# container's, or a live stick's with persistence, which Ubuntu names
# /cow too) is not in RAM.  Never returns non-zero.
ram_fstype() {
    _rft_t="$(target_fstype "$1")"
    case "$_rft_t" in
        tmpfs|ramfs) printf '%s\n' "$_rft_t"; return 0 ;;
    esac
    _rft_src="$(target_mount_col "$1" SOURCE)"
    if [ "$_rft_src" = /dev/mapper/live-rw ]; then
        printf '%s\n' "${_rft_t:-live-rw}"
        return 0
    fi
    case "$_rft_t" in
        overlay|overlayfs|aufs) ;;
        *) return 0 ;;
    esac
    _rft_up="$(target_mount_col "$1" OPTIONS | tr ',' '\n' \
               | sed -n 's/^upperdir=//p' | sed -n 1p)"
    if [ -n "$_rft_up" ] && [ -d "$_rft_up" ]; then
        case "$(target_fstype "$_rft_up")" in
            tmpfs|ramfs) printf '%s\n' "$_rft_t" ;;
        esac
        return 0
    fi
    case "$_rft_src" in
        /cow|cow) printf '%s\n' "$_rft_t" ;;
    esac
    return 0
}

human_kb() {
    # Count of 1024 bytes -> "N.N GB" / "N MB" (rounded up), in the
    # 1000000-byte MB of a disc's box, restore.bat and tier 1 (#1227).
    awk -v kb="$1" 'BEGIN {
        mb = kb * 1024 / 1000000;
        if (mb > 999) printf "%.1f GB", mb / 1000;
        else printf "%d MB", mb + 0.999999;
    }'
}

# make_writable PATH: give the owner write permission on PATH and all
# under it.  A disc is mastered read-only (xorriso -as mkisofs -r: every
# folder r-x, every file r--) and cp -R keeps those modes, so a copy
# made from a disc could be neither replaced nor removed.  Every copy
# into the tools folder goes through this.
make_writable() {
    if [ -e "$1" ] && [ ! -L "$1" ]; then
        chmod -R u+w "$1" 2>/dev/null || true
    fi
    return 0
}

# rm_tree PATH...: remove copies this script made, read-only or not.
# 1 when one of them could not be removed.
rm_tree() {
    _rt_rc=0
    for _rt in "$@"; do
        if [ -e "$_rt" ] || [ -L "$_rt" ]; then
            make_writable "$_rt"
            rm -rf "$_rt" 2>/dev/null || _rt_rc=1
        fi
    done
    return "$_rt_rc"
}

space_probe_dir() {
    # Print the nearest EXISTING ancestor directory of "$1" (df needs
    # a path that exists; targets/caches often don't yet).
    _sp_probe="$1"
    while [ -n "$_sp_probe" ] && [ ! -d "$_sp_probe" ] \
          && [ "$_sp_probe" != "/" ] && [ "$_sp_probe" != "." ]; do
        _sp_probe="$(dirname "$_sp_probe")"
    done
    [ -d "$_sp_probe" ] && printf '%s\n' "$_sp_probe"
    return 0
}

# path_inside A B: 0 when the folder A is the folder B or is under it
# (both must exist; compared by their real paths).
path_inside() {
    _pi_a="$(cd "$1" 2>/dev/null && pwd -P)" || return 1
    _pi_b="$(cd "$2" 2>/dev/null && pwd -P)" || return 1
    if [ -z "$_pi_a" ] || [ -z "$_pi_b" ]; then return 1; fi
    case "$_pi_a/" in "${_pi_b%/}"/*) return 0 ;; esac
    return 1
}

# sh_quote S: S as one single-quoted shell word.
sh_quote() {
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

# sh_word S: S as a shell word to copy and paste: as it is when the shell
# would neither split nor expand it, else single-quoted.  For the
# commands this script prints, such as the resume command.
# shellcheck disable=SC2317  # runs from the EXIT trap
sh_word() {
    case "$1" in
        ''|*[!A-Za-z0-9_./+,:@%=-]*) sh_quote "$1" ;;
        *) printf '%s' "$1" ;;
    esac
}

# ── The tools folder (C6, #609) ───────────────────────────────────
#
# One fixed folder per user holds everything a restore needs once the
# meta disc is out of the drive.  A marker file says a folder is ours:
# the script only ever empties or deletes a folder that carries it.
TOOLS_MARK=".lcsas-tools"

# tools_dir_claim DIR: make DIR a tools folder.  0 = DIR now carries the
# marker.  An existing folder is claimed only when it is empty or
# already carries the marker, so a folder holding the reader's own files
# (LCSAS_TOOLS_DIR=$HOME, say) is never used and never deleted.
tools_dir_claim() {
    if [ -d "$1" ]; then
        [ -f "$1/$TOOLS_MARK" ] && return 0
        [ -z "$(ls -A "$1" 2>/dev/null)" ] || return 1
    else
        mkdir -p "$1" 2>/dev/null || return 1
    fi
    : > "$1/$TOOLS_MARK" 2>/dev/null || return 1
    return 0
}

# tools_dir_foreign DIR: 0 when DIR is a folder that holds files and was
# not made by this script (no marker): the reader's own folder, which is
# never used, emptied or deleted (#627 item 4).
tools_dir_foreign() {
    [ -d "$1" ] || return 1
    [ ! -f "$1/$TOOLS_MARK" ] || return 1
    [ -n "$(ls -A "$1" 2>/dev/null)" ]
}

# dir_runs_programs DIR: 0 when a program in DIR can be run (#496: a
# "noexec" mount refuses them).
dir_runs_programs() {
    printf '#!/bin/sh\nexit 0\n' > "$1/.exec-probe" 2>/dev/null || return 1
    chmod +x "$1/.exec-probe" 2>/dev/null || true
    if "$1/.exec-probe" 2>/dev/null; then
        rm -f "$1/.exec-probe"
        return 0
    fi
    rm -f "$1/.exec-probe"
    return 1
}

# room_for DIR KB: 0 unless df says DIR has less than KB free; then it
# says so and returns 1.  Unknown sizes count as room.
room_for() {
    _free_kb="$(df -Pk "$1" 2>/dev/null | awk 'NR==2 { print $4 }')"
    case "$2:$_free_kb" in
        *[!0-9:]*|:*|*:) return 0 ;;
    esac
    [ "$_free_kb" -lt "$2" ] || return 0
    printf '[lcsas-restore] %s has %s KB free, the recovery ' "$1" "$_free_kb" >&2
    printf 'binaries need %s KB; trying the next folder\n' "$2" >&2
    return 1
}

# What a tools folder holds besides the marker, all of it made by this
# script: .lcsas-build is the build line of the restore.sh that filled
# it, .lcsas-sets the ids of the META disc's backup sets it was filled
# for, .lcsas-retired the retired-set list taken from a data disc when
# the META disc has none or one that is out of date (#992, #1218),
# .lcsas-copy-ok says the copy off the
# disc finished, tier2-repo/ is the backup set tiers 2 and 2b read,
# put together from the discs (#1231).
TOOLS_FILES="recovery metadata catalog.db pack-cache tier2-repo resume.sh python_reader.py tools .lcsas-build .lcsas-sets .lcsas-retired .lcsas-copy-ok .exec-probe"

build_line() {
    grep '^LCSAS_RESTORE_BUILD_SHA=' "$1" 2>/dev/null | sed -n 1p
    return 0
}

# tools_dir_build DIR: the build line of the restore.sh that filled DIR.
tools_dir_build() {
    if [ -f "$1/.lcsas-build" ]; then
        sed -n 1p "$1/.lcsas-build"
    elif [ -f "$1/recovery/scripts/restore.sh" ]; then
        build_line "$1/recovery/scripts/restore.sh"
    fi
    return 0
}

# tools_dir_replace DIR REASON KEEP_CACHE: DIR holds what ANOTHER run
# left (another build, a copy that did not finish, another archive's
# sets).  Remove all of it but the marker; keep the pack cache only when
# KEEP_CACHE is 1 (packs are named by their hash, so the same build's
# cache is still good).
tools_dir_replace() {
    _tr_any=0
    _tr_ifs="$IFS"; IFS=' '
    for _tr in $TOOLS_FILES; do
        if [ -e "$1/$_tr" ]; then _tr_any=1; fi
    done
    if [ "$_tr_any" = 1 ]; then
        printf '[lcsas-restore] %s holds %s; replacing it\n' "$1" "$2" >&2
        for _tr in $TOOLS_FILES; do
            [ "$_tr" != pack-cache ] || [ "$3" != 1 ] || continue
            rm_tree "$1/$_tr" || true
        done
    fi
    IFS="$_tr_ifs"
    return 0
}

# tools_dir_remove DIR: the restore is done; remove what this script put
# in DIR, then DIR itself.  Never a blanket rm -rf: anything else that
# came to be in the folder stays, and so does the folder.
# shellcheck disable=SC2317  # runs from the EXIT trap
tools_dir_remove() {
    _tr_ifs="$IFS"; IFS=' '
    for _tr in $TOOLS_FILES; do
        rm_tree "$1/$_tr" || true
    done
    IFS="$_tr_ifs"
    rm -f "$1/$TOOLS_MARK" 2>/dev/null || true
    if [ -d "$1" ] && ! rmdir "$1" 2>/dev/null \
       && [ -n "$(ls -A "$1" 2>/dev/null)" ]; then
        printf '[restore.sh] %s holds other files, so the folder is kept\n' "$1" >&2
        # Still ours: without the marker the next run would refuse it as
        # a folder that holds other files (#627 item 4).  restore.bat
        # claims a folder that stays the same way.
        : > "$1/$TOOLS_MARK" 2>/dev/null || true
    fi
    return 0
}

# meta_sets MD: the ids of the backup sets in the metadata folder MD,
# one a line.
meta_sets() {
    for _ms in "$1"/*; do
        if [ -d "$_ms/keys" ]; then printf '%s\n' "${_ms##*/}"; fi
    done
    return 0
}

# retired_lines FILE: the set lines of a disc's metadata/RETIRED_SETS.txt
# (#992), "id|label|date|name" one a line; nothing when there is no
# FILE.  The file's own comment lines say the format.
retired_lines() {
    [ -f "$1" ] || return 0
    awk '{ sub(/\r$/, "") } /^#/ || !/\|/ { next } { print }' "$1" 2>/dev/null || true
}

# tools_other_archive DIR MD: 0 when the tools folder DIR was filled for
# ANOTHER archive: none of the backup sets in the META disc's metadata
# folder MD is among the META disc sets DIR was filled for (.lcsas-sets).
# Set ids are unique, so a newer or older META disc of the same archive
# always shares one.  A folder with no .lcsas-sets says nothing.
tools_other_archive() {
    [ -s "$1/.lcsas-sets" ] || return 1
    _toa_any=0
    for _toa in "$2"/*; do
        [ -d "$_toa/keys" ] || continue
        _toa_any=1
        if grep -qxF -- "${_toa##*/}" "$1/.lcsas-sets" 2>/dev/null; then return 1; fi
    done
    [ "$_toa_any" = 1 ]
}

# copy_tree SRC DST: copy the folder SRC to DST whole or not at all: into
# a hidden .<name>.new beside DST, swapped in only when every file was
# copied.  1, with DST as it was, when the copy failed (a scratched
# disc, a full disk, a disc taken out).
copy_tree() {
    _ct_new="${2%/*}/.${2##*/}.new"
    rm_tree "$_ct_new" || true
    if cp -R "$1" "$_ct_new" 2>/dev/null; then
        make_writable "$_ct_new"
        rm_tree "$2" || true
        if mv "$_ct_new" "$2" 2>/dev/null; then return 0; fi
    fi
    rm_tree "$_ct_new" || true
    return 1
}

relocate_to_ram() {
    # $1 = original meta disc mount root.
    orig_mount="$1"; shift
    # Preserve the bin/ tree so tier-1/tier-2 still resolve.  The
    # script lives at one of two valid locations on the meta disc:
    #   (a) $META/restore.sh                — top-level entry; the
    #       sibling tree is $META/recovery/bin/
    #   (b) $META/recovery/scripts/restore.sh — canonical RECOVERY
    #       layout; the sibling tree is $META/recovery/bin/ (i.e.
    #       one level up from $SCRIPT_DIR)
    # In case (a), $SCRIPT_DIR/../bin resolves to /bin (the HOST's
    # /bin -- the original blind-restore regression).  Try both and
    # pick the one that actually carries the recovery binaries.
    src_bin=""
    if [ -d "$SCRIPT_DIR/recovery/bin" ]; then
        src_bin="$SCRIPT_DIR/recovery/bin"
    elif [ -d "$SCRIPT_DIR/../bin" ]; then
        # Cheap sanity check: the recovery bin/ has per-target
        # subdirs (e.g. x86_64-unknown-linux-musl/).  Host /bin
        # does not.  If neither pattern is present, skip the copy
        # so the heir gets the actionable "no recovery method
        # available" message later rather than a silent flat copy
        # of /bin into the ramdir.
        if ls -d "$SCRIPT_DIR/../bin"/*-*-* >/dev/null 2>&1 \
           || ls -d "$SCRIPT_DIR/../bin"/x86_64* "$SCRIPT_DIR/../bin"/aarch64* \
                    "$SCRIPT_DIR/../bin"/armv7* >/dev/null 2>&1; then
            src_bin="$SCRIPT_DIR/../bin"
        fi
    fi
    # Copy only this host's bin/<triple>/ (#508): restore.sh never reads
    # another target's dir, and the whole tree is ~750 MB against ~130 MB
    # for one target.  Unknown platform or no such dir: copy everything.
    _copy_from="$src_bin"
    _copy_to="bin"
    _reloc_triple="${LCSAS_PLATFORM:-$(host_triple "$(uname -s 2>/dev/null)" "$(uname -m 2>/dev/null)")}"
    if [ -n "$src_bin" ] && [ -n "$_reloc_triple" ] \
       && [ -d "$src_bin/$_reloc_triple" ]; then
        _copy_from="$src_bin/$_reloc_triple"
        _copy_to="bin/$_reloc_triple"
    fi
    _bin_kb=""
    [ -n "$src_bin" ] && _bin_kb="$(du -sk "$_copy_from" 2>/dev/null | awk '{print $1}')"
    # The disc's root, for what is there and not under recovery/: its
    # metadata/ (each backup set's keys, index and snapshots), the
    # Python reader and tools/.  Nothing beside the disc is looked at: a
    # python_reader.py or a catalog.db in the folder that holds the
    # mount point is not this disc's (#1228).
    case "$SCRIPT_DIR" in
        */recovery/scripts) _meta_root="${SCRIPT_DIR%/recovery/scripts}" ;;
        *)                  _meta_root="$SCRIPT_DIR" ;;
    esac
    _meta_md="$_meta_root/metadata"
    # Where the copy goes (#609).  First the fixed tools folder, so a
    # stopped restore can carry on from it and a re-run reuses it: when
    # it already holds a copy made by this same restore.sh, nothing is
    # copied again.  When it cannot be used, a temporary folder, as
    # before: not inside the meta disc, with room for the bin/ tree, and
    # allowed to run programs (#496).  A small tmpfs (/run/user/<uid> is
    # 10% of RAM by default) used to take a partial copy silently, and a
    # "noexec" /tmp (common on hardened hosts) made every relocated tier
    # fail with "Permission denied".  The copy itself stays best-effort:
    # one unreadable file on a scratched disc must not block relocation.
    ramdir=""
    _reuse=0
    _td="${LCSAS_TOOLS_DIR:-${HOME:+$HOME/lcsas-tools}}"
    case "$_td" in ''|/*) ;; *) _td="$(pwd)/$_td" ;; esac
    # Reused only when an earlier run copied ALL of it off a disc of this
    # same build and archive: the copy finished (.lcsas-copy-ok), its
    # restore.sh and tier-1 binary match the disc's byte for byte, and
    # its sets are this META disc's.  A copy that stopped part-way (a
    # scratched disc, a full disk, Ctrl-C) is made again, never trusted.
    _td_why="an older copy of the recovery tools"
    _td_keep=0
    if [ -n "$_td" ] && [ -f "$_td/$TOOLS_MARK" ]; then
        if tools_other_archive "$_td" "$_meta_md"; then
            _td_why="the copies of another archive's backup sets"
        elif [ "$(tools_dir_build "$_td")" = "$(build_line "$SCRIPT")" ]; then
            _td_keep=1
            if ! cmp -s "$SCRIPT" "$_td/recovery/scripts/restore.sh"; then
                :   # another restore.sh: an older copy
            elif [ -f "$_td/.lcsas-copy-ok" ] && [ -d "$_td/recovery/$_copy_to" ] \
                 && { [ ! -f "$_copy_from/lcsas-restore" ] \
                      || cmp -s "$_copy_from/lcsas-restore" \
                                "$_td/recovery/$_copy_to/lcsas-restore"; }; then
                _reuse=1
                ramdir="$_td"
            else
                _td_why="a copy of the recovery tools that is not complete"
            fi
        fi
    fi
    if [ "$_reuse" = 0 ] && [ -n "$_td" ]; then
        _td_probe="$_td"
        [ -d "$_td_probe" ] || _td_probe="$(dirname "$_td")"
        if room_for "$_td_probe" "$_bin_kb" && tools_dir_claim "$_td" \
           && dir_runs_programs "$_td"; then
            tools_dir_replace "$_td" "$_td_why" "$_td_keep"
            ramdir="$_td"
        else
            printf '[lcsas-restore] cannot use %s for the recovery tools; ' "$_td" >&2
            printf 'trying a temporary folder\n' >&2
        fi
    fi
    for cand in "${TMPDIR:-}" "${XDG_RUNTIME_DIR:-}" /tmp /run /var/tmp \
                "${HOME:-}"; do
        [ -z "$ramdir" ] || break
        [ -n "$cand" ] || continue
        [ -d "$cand" ] || continue
        [ -w "$cand" ] || continue
        case "$cand" in "$orig_mount"|"$orig_mount"/*) continue;; esac
        room_for "$cand" "$_bin_kb" || continue
        ramdir="$(mktemp -d "$cand/lcsas-restore.XXXXXX" 2>/dev/null || true)"
        if [ -z "$ramdir" ] || [ ! -d "$ramdir" ]; then
            ramdir=""
            continue
        fi
        if ! dir_runs_programs "$ramdir"; then
            rm -rf "$ramdir"
            ramdir=""
            continue
        fi
        # The temporary folder is this run's tools folder: kept for a
        # resume until the computer is turned off, removed on success.
        : > "$ramdir/$TOOLS_MARK"
    done
    unset _free_kb _reloc_triple _td _td_probe _td_why _td_keep
    _copy_ok=1
    if [ -z "$ramdir" ]; then
        printf '[lcsas-restore] cannot find a writable dir to relocate to; ' >&2
        printf 'continuing from %s (drive will be held)\n' "$orig_mount" >&2
        return 1
    fi

    if [ "$_reuse" = 1 ]; then
        printf '[lcsas-restore] copied recovery binaries to %s on an earlier run; ' "$ramdir" >&2
        printf 'using that copy\n' >&2
    else
        # Mirror the on-disc layout under $ramdir so the script's own
        # AUTO_RECOVERY logic resolves $ramdir/recovery as RECOVERY.
        rm -f "$ramdir/.lcsas-copy-ok"
        mkdir -p "$ramdir/recovery/scripts" "$ramdir/recovery/$_copy_to"
        if [ -n "$src_bin" ]; then
            # #612: say what is happening BEFORE a copy that takes minutes
            # on a slow drive; it used to run in silence.
            printf '[lcsas-restore] copying the recovery tools for this computer (about %s)\n' \
                   "$(human_kb "${_bin_kb:-0}")" >&2
            printf '                from the disc to %s; on a slow drive this takes a few minutes...\n' \
                   "$ramdir" >&2
            cp -R "$_copy_from/." "$ramdir/recovery/$_copy_to/" 2>/dev/null \
                || _copy_ok=0
            # A copy of the disc on a FAT/exFAT stick (or a noexec mount) can
            # leave the binaries without their executable bits (#496).
            chmod -R u+x "$ramdir/recovery/bin" 2>/dev/null || true
            # The restore manuals travel with the tools (C6).
            if [ -d "$src_bin/../docs" ]; then
                cp -R "$src_bin/../docs" "$ramdir/recovery/" 2>/dev/null || _copy_ok=0
            fi
        fi
        cp -f "$SCRIPT" "$ramdir/recovery/scripts/restore.sh"
        chmod +x "$ramdir/recovery/scripts/restore.sh"
        # Issue #234 — copy python_reader.py for tier 3 too.  Without
        # this, post-relocation the tier-3 fall-through can't find the
        # script (the orig location was under the now-ejected meta disc).
        # The tier-3 search looks at $RECOVERY/../python_reader.py
        # (which resolves to $ramdir/python_reader.py post-reloc).
        if [ -f "$_meta_root/python_reader.py" ]; then
            cp -f "$_meta_root/python_reader.py" "$ramdir/python_reader.py" \
                2>/dev/null || true
        fi

        # Issue #284 — copy the bundled zstandard package so tier-3 PYTHONPATH
        # resolution works post-relocation.  PR #239 wired PYTHONPATH to
        # $META_ROOT/tools/lib/python*/zstandard/ but that path disappears
        # when the meta disc is ejected.  Mirror the directory into the RAM
        # dir so the existing PYTHONPATH search finds it at
        # $ramdir/tools/lib/python*/zstandard/.
        for _zstd_src in "$_meta_root/tools/lib/python"*/zstandard; do
            [ -d "$_zstd_src" ] || continue
            _zstd_pyver="$(basename "$(dirname "$_zstd_src")")"
            mkdir -p "$ramdir/tools/lib/$_zstd_pyver"
            cp -R "$_zstd_src" "$ramdir/tools/lib/$_zstd_pyver/zstandard" \
                2>/dev/null || _copy_ok=0
            break
        done
        unset _zstd_src _zstd_pyver

        printf '[lcsas-restore] copied recovery binaries to %s\n' "$ramdir" >&2
    fi

    # Copy the meta disc's metadata/ so the restore can find the sets once
    # the disc is out (#616).  Each set is copied whole or not at all
    # (copy_tree).  A reused copy keeps the sets an earlier run brought up
    # to date from a data disc (tagged in metadata/.from/); every other
    # set is taken from this META disc again.
    if [ -d "$_meta_md" ]; then
        if [ "$_reuse" = 0 ]; then
            rm_tree "$ramdir/metadata" || true
            _meta_kb="$(du -sk "$_meta_md" 2>/dev/null | awk '{print $1}')"
            printf '[lcsas-restore] copying the backup-set metadata (about %s) to %s/metadata...\n' \
                   "$(human_kb "${_meta_kb:-0}")" "$ramdir" >&2
        fi
        mkdir -p "$ramdir/metadata"
        for _meta_set in "$_meta_md"/*; do
            [ -d "$_meta_set" ] || continue
            if [ -f "$ramdir/metadata/.from/${_meta_set##*/}" ] \
               && [ -d "$ramdir/metadata/${_meta_set##*/}" ]; then
                continue
            fi
            copy_tree "$_meta_set" "$ramdir/metadata/${_meta_set##*/}" || _copy_ok=0
        done
        # The retired-set list (#992) is this META disc's, every time.
        rm -f "$ramdir/metadata/RETIRED_SETS.txt" 2>/dev/null || true
        if [ -f "$_meta_md/RETIRED_SETS.txt" ]; then
            cp "$_meta_md/RETIRED_SETS.txt" "$ramdir/metadata/RETIRED_SETS.txt" \
                2>/dev/null || _copy_ok=0
        fi
    fi
    # Everything copied off the disc can be replaced and removed later.
    make_writable "$ramdir"
    if [ "$_reuse" = 0 ]; then
        build_line "$SCRIPT" > "$ramdir/.lcsas-build"
        meta_sets "$_meta_md" > "$ramdir/.lcsas-sets"
        if [ "$_copy_ok" = 1 ]; then
            : > "$ramdir/.lcsas-copy-ok"
        else
            printf '[lcsas-restore] some files could not be copied from the disc; this\n' >&2
            printf '                copy is used for this run, and copied again next time.\n' >&2
        fi
    fi
    unset _bin_kb _meta_root _meta_md _meta_kb _meta_set _reuse _copy_ok

    # A live USB stick keeps $HOME (and /tmp) in RAM.
    if [ -n "$(ram_fstype "$ramdir")" ]; then
        cat >&2 <<EOF
[lcsas-restore] note: $ramdir is in RAM (normal on a live USB stick).
                It is lost when this computer is turned off, so a
                stopped restore can be carried on only until then.
EOF
    fi

    LCSAS_RELOCATED="$orig_mount"
    LCSAS_TOOLS_DIR="$ramdir"
    export LCSAS_RELOCATED LCSAS_TOOLS_DIR
    # cd outside the meta disc so the new sh inherits a safe cwd.
    cd / 2>/dev/null || true
    # Re-exec the relocated script with the SAME positional args.
    exec "$ramdir/recovery/scripts/restore.sh" "$@"
}

# Record the meta disc mount so we can pass it on to lcsas-restore.
# Prefer the post-relocation sentinel; fall back to an explicit env
# var (set by hand or by a test harness); otherwise leave empty.
META_DISC="${LCSAS_RELOCATED:-${LCSAS_META_DISC:-}}"

# When invoked as $META/restore.sh (top-level), RECOVERY is $META/recovery.
# When invoked as $RECOVERY/scripts/restore.sh, RECOVERY is parent dir.
# The disc's own layout is tried first (#1196): the test for the second
# was always true where a folder named scripts sat beside the folder
# that holds restore.sh (~/scripts beside ~/lcsas-meta, say), and the
# parent folder was taken for the recovery tree.
AUTO_RECOVERY=""
if [ -d "$SCRIPT_DIR/recovery/scripts" ]; then
    AUTO_RECOVERY="$SCRIPT_DIR/recovery"
else
    case "$SCRIPT_DIR" in
        */scripts) AUTO_RECOVERY="$(cd "$SCRIPT_DIR/.." && pwd -P)" ;;
    esac
fi

RECOVERY=""
# 1 when RECOVERY_ROOT was given (not auto-detected): the copy run from
# the tools folder is given it again.
RECOVERY_GIVEN=0
TARGET=""
TARGET_FLAG=""
SNAP="latest"
# --snapshot ID.
SNAP_FLAG=""
LIST_SNAPSHOTS=0
# --check-disc IMAGE: the heir-facing "my disc is scratched" path.  When
# set, restore.sh runs the bundled in-house RS03 ECC tool (lcsas-ecc) on
# IMAGE to check and, on damage, offer/perform a repair -- then exits.
# No password, no repository discovery, no restore.  [FMT-01]
CHECK_DISC_IMG=""

# flag_value FLAG WHAT VALUE: VALUE, the argument after FLAG, must not be
# empty; else say so and exit 2 (#887).  ${2:?} exited 2 in dash but 1
# in bash.
flag_value() {
    [ -n "$3" ] && return 0
    printf 'restore.sh: %s requires %s argument\n' "$1" "$2" >&2
    exit 2
}

# Flag parsing: strip named flags before positional-arg parsing so
# heirs can write `sh restore.sh --backup-set alpha RECOVERY` or
# `sh restore.sh --help` without knowing about LCSAS_* env vars.
# The `*) break ;;` stops the loop at the first non-flag argument so
# the existing positional-arg if/elif block below still works unchanged.
# Unknown `-*' flags are REJECTED loudly (exit 2): the burned-disc heir
# docs reference these flags verbatim, and a silently-misparsed flag
# used to become an uninterpretable snapshot-not-found failure [KEY-02].
while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help)
            cat <<EOF
usage: $0 [--backup-set NAME] [--restore-folder DIR] [--snapshot ID]
         [--password-file FILE] [--list-snapshots] [--version]
         [--check-disc IMAGE] [RECOVERY_ROOT]

SCRATCHED / DAMAGED DISC?
  sh restore.sh --check-disc /path/to/disc.iso
  Runs the bundled in-house RS03 ECC tool (lcsas-ecc) to scan the disc
  image for damage and, if any is found, offers to REPAIR it using the
  error-correction data burned with your data (about 12% of a full
  disc, more on a part-filled one).  No externally
  installed dvdisaster or ddrescue is required -- the repair tool ships
  on this META disc.  It takes an image file, not the drive: image the
  damaged disc first, e.g.
  'dd if=/dev/sr0 of=USBDISK/disc.iso conv=noerror,sync bs=2048',
  where USBDISK is the folder of a disk with free space of twice the
  disc's size (not /tmp, which may be in RAM).  See RESTORE.txt,
  "REPAIRING A DAMAGED DISC".

QUICK START:
  1. Insert the disc labelled LCSAS_META into your drive.
  2. Mount it (typically: sudo mount /dev/sr0 /mnt).
  3. Run: sh /mnt/restore.sh
  4. Answer its questions: put in your newest data disc (or type S
     to skip), choose the backup set, then the folder to restore
     into (ENTER: ~/restored), then type its password (or the words
     of its share cards).
  5. When asked to swap discs, do so and press Enter.
  To stop, type q at a disc prompt (or press Ctrl-C).  The tools stay
  in ~/lcsas-tools; run 'sh ~/lcsas-tools/resume.sh'
  to carry on later.

  RECOVERY_ROOT (auto-detected when restore.sh is run from inside the
  recovery tree) must contain bin/<arch>/lcsas-restore and/or src/.
  The restore folder is where to write restored files.  Name it with
  --restore-folder; without it the script asks (ENTER: ~/restored), or
  uses ~/restored when nobody is there to answer.

FLAGS AND ENVIRONMENT VARIABLES:
  --backup-set NAME       Backup set to restore, by its name or its id
                          (same as LCSAS_BACKUP_SET=NAME).  Skips the
                          backup set selection prompt.
  --restore-folder DIR    Where to write restored files.  Without it
                          the script asks (ENTER: ~/restored), or uses
                          ~/restored when nobody is there to answer.
  --snapshot ID           Which snapshot to restore: 'latest' (the
                          default), an ID or the start of one:
                            sh restore.sh --restore-folder ~/restored --snapshot a1b2c3d4
  --password-file FILE    Path to a file that holds the password (same as
                          LCSAS_PASSWORD_FILE=FILE): only its first line
                          is the password (a line break at the end is
                          ignored).  Skips the Password: prompt.
  --list-snapshots        List the backup set's snapshots, with their
                          dates, and restore nothing (asks the set and
                          its password).  Give one to --snapshot.
  --version               Print the build commit SHA and date, then exit.
  LCSAS_PASSWORD          The backup set's password (skips the Password: prompt).
                          Mutually exclusive with LCSAS_PASSWORD_FILE.
  LCSAS_PASSWORD_FILE     Path to a file that holds the password: only
                          its first line is the password (a line break
                          at the end is ignored).  Read instead of
                          prompting.
  LCSAS_SHARES_DIR        Folder of share card files, one card per file.
                          The password is rebuilt from them with the
                          bundled lcsas-shares instead of prompting.
  LCSAS_BACKUP_SET
                          Backup set to restore, by name or id.  Skips
                          the backup set prompt on archives with more
                          than one backup set.
  LCSAS_NEWEST_DISC_PROMPT
                          0 → skip the question for the highest-numbered
                          data disc at the start: use the discs mounted
                          now, else the copies on the META disc.
  LCSAS_ANOTHER_SET       0 → do not ask "Restore another backup set?"
                          after a restore that succeeds.
  LCSAS_PLATFORM
                          Override the auto-detected rust-triple (e.g.
                          force x86_64-unknown-linux-musl on a host
                          where uname -m misreports).
  LCSAS_META_DISC         Mount point of the META disc.
                          Tells the tier-1 binary not to look for
                          packs there and to chdir out before prompts.
                          Auto-detected via mtab when omitted.
  LCSAS_MOUNT_DIRS        Colon-separated list of directories to scan
                          for mounted data discs (default:
                          /Volumes:/media/<user>:/media:/mnt:/run/media/<user>).
                          Set to '' (empty) to disable the auto-scan.
  LCSAS_TOOLS_DIR         Tools folder (default: \$HOME/lcsas-tools).
                          Run off a disc, the script copies itself, this
                          computer's binaries, the docs and the disc's
                          metadata/ there, keeps the pack cache, a copy
                          of the catalog and resume.sh there, and runs
                          from there.  Removed after a restore that
                          succeeds; kept otherwise, so that
                          'sh <tools>/resume.sh' carries on (no META
                          disc needed).
  LCSAS_PACK_CACHE_DIR    Opportunistic pack cache.  'auto' (default
                          when unset) → <tools>/pack-cache;
                          a path → that path; '' (empty) → cache off.
                          Trades disk space for fewer disc swaps.
                          Tiers 1 and 3 both use it; tiers 2 and 2b
                          copy the packs off the discs into it (off:
                          into <tools>/tier2-repo/packs).
  LCSAS_INTERACTIVE       on / off / auto, passed to tiers 1 and 3 as
                          --interactive.  auto (default) asks at the
                          disc prompt only on a terminal (unset, tier
                          3 gets on).  The script's
                          own extra questions (newest data disc, a
                          wrong password, another backup set) follow
                          it too: on asks them even on a pipe.
  LCSAS_TIER_FALLBACK     0 (default) → tier 1 crash aborts the run.
                          1 → fall through to tier 2 / tier 3 on
                          non-zero exit.  Use when you suspect a bug
                          in a higher tier and want the script to
                          walk the cascade for you.  With no tier 1
                          here, a failed tier 2 or 2b falls through
                          anyway.
  LCSAS_ALLOW_NO_PACK_SEARCH
                          1 → suppress the 'no data discs detected'
                          hard-error (advanced / test environments).
  LCSAS_ALLOW_TMPFS_RESTORE_FOLDER
                          1 → skip the 'Continue restoring into RAM
                          anyway?' prompt when the restore folder sits on
                          a RAM-backed filesystem (tmpfs/ramfs, or a live
                          USB session's root).  The warning still prints.
  LCSAS_FORBID_TMPFS_RESTORE_FOLDER
                          1 → refuse a RAM-backed restore folder outright,
                          even with no TTY attached.  For automation
                          that must never restore into RAM.
  LCSAS_SKIP_SPACE_CHECK  1 → skip the free-space preflight that
                          compares the chosen set's size (from the
                          catalog) against free space at the restore folder and the
                          pack cache (twice the size when both are on
                          one disk) before any password/disc prompt.
                          Default: check ON when the size is derivable.
  LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER
                          1 → skip the 'The restore folder is non-empty and not
                          a previous LCSAS restore -- overwrite?' prompt.
                          Restoring into such a folder otherwise prompts
                          (and refuses with exit 65 when no terminal is
                          attached).  Re-runs of a set into its prior
                          LCSAS target are silent regardless (a hidden
                          marker file, .lcsas-restore-marker, names the
                          sets restored there); another set into that
                          folder prompts too.
  LCSAS_MAX_JSON_MIB      Max token-buffer memory (MiB) the tier-1
                          binary allocates to parse any single JSON
                          structure (index/snapshot/folder).  Default
                          2048 (256 on ARMv7), about 1.6 million entries
                          in one folder.  A folder over it is listed in
                          RESTORE_FAILURES.txt: raise it to restore that
                          folder.  An index over it stops the restore.
  LCSAS_MAX_TREE_DEPTH    Max directory-tree recursion depth the tier-1
                          binary will walk.  Default 1000 (~6 MB of the
                          default 8 MB stack).  A deeper tree fails loud
                          with a named error instead of crashing; raise
                          this AND run 'ulimit -s unlimited' to restore a
                          genuinely deeper layout, or use tier-2.
  LCSAS_NO_RELOCATE       1 → don't copy the recovery scripts into
                          RAM before exec (testing / development).
  LCSAS_PROGRESS          0 → silence the periodic tier-3 progress
                          stderr lines.  Default ON.

Most heirs don't need any of these.  See the META disc's
recovery/docs/RESTORE.txt for the heir-friendly walkthrough, and
source/docs/TROUBLESHOOTING.md when something goes wrong.
EOF
            exit 0 ;;
        --backup-set)
            flag_value --backup-set 'a NAME' "${2-}"
            LCSAS_BACKUP_SET="$2"
            shift 2 ;;
        --restore-folder)
            flag_value --restore-folder 'a DIR' "${2-}"
            TARGET_FLAG="$2"
            shift 2 ;;
        --repo|--repo=*|--target|--target=*|--key|--key=*)
            _old="${1%%=*}"
            case "$_old" in
                --repo) _new=--backup-set ;;
                --target) _new=--restore-folder ;;
                *) _new=--password-file ;;
            esac
            printf 'restore.sh: %s was renamed: use %s\n' "$_old" "$_new" >&2
            exit 2 ;;
        --snapshot)
            flag_value --snapshot 'an ID' "${2-}"
            SNAP_FLAG="$2"
            # A snapshot id is hex: anything else is refused now, before
            # any question, as restore.bat refuses it (#953).
            case "$SNAP_FLAG" in
                latest) ;;
                *[!0-9a-fA-F]*)
                    printf 'restore.sh: --snapshot needs a snapshot id: the letters 0-9 and a-f,\n' >&2
                    printf 'as the list of snapshots shows it, or the word latest.\n' >&2
                    exit 2 ;;
            esac
            shift 2 ;;
        --password-file)
            flag_value --password-file 'a FILE' "${2-}"
            LCSAS_PASSWORD_FILE="$2"
            # Validate NOW -- before any password/disc prompts -- so a
            # typo'd path fails in one obvious line, not mid-restore.
            if [ ! -f "$LCSAS_PASSWORD_FILE" ] || [ ! -r "$LCSAS_PASSWORD_FILE" ]; then
                printf "restore.sh: --password-file: cannot read '%s'\n" \
                       "$LCSAS_PASSWORD_FILE" >&2
                exit 2
            fi
            export LCSAS_PASSWORD_FILE
            shift 2 ;;
        --list-snapshots)
            LIST_SNAPSHOTS=1
            shift ;;
        --version)
            printf 'lcsas-restore.sh %s (built %s)\n' \
                "$LCSAS_RESTORE_BUILD_SHA" "$LCSAS_RESTORE_BUILD_DATE"
            exit 0 ;;
        --check-disc)
            flag_value --check-disc 'an IMAGE' "${2-}"
            CHECK_DISC_IMG="$2"
            shift 2 ;;
        --) shift; break ;;
        -*)
            printf "restore.sh: unknown flag '%s'\n" "$1" >&2
            printf 'valid flags: --backup-set NAME, --restore-folder DIR, --snapshot ID, --password-file FILE, --list-snapshots, --version, --check-disc IMAGE, --help\n' >&2
            exit 2 ;;
        *) break ;;
    esac
done

# ── --check-disc: scratched-disc repair path [FMT-01] ─────────────
#
# Self-contained "my disc is scratched" entry point.  Resolves the
# recovery root + per-target triple, locates the bundled in-house
# lcsas-ecc binary, runs `lcsas-ecc verify`, and -- on damage (exit
# 1) -- offers/performs `lcsas-ecc fix`.  Never touches the
# repository, password, or restore machinery; exits when done.
#
# Exit codes, from the wrapped tool's:
#   0   disc clean, or damage fully repaired
#   1   damage remained after fix: every position lcsas-ecc could
#       repair and check is written into the image (perhaps none); the
#       rest are uncorrectable (#1188).  Or the heir declined the fix
#   3   usage / I-O error (missing image, a drive or folder named
#       instead of an image, no lcsas-ecc binary, a repair lcsas-ecc
#       refused to write)
#   5   no RS03 ECC data lcsas-ecc can use: none in the image, or
#       data too damaged to trust (a damaged header no parity confirms,
#       a grown or cut image; #1139).  lcsas-ecc verify exits 2 for
#       both, which is this script's usage error, so it is reported as
#       5 (#887)
if [ -n "$CHECK_DISC_IMG" ]; then
    # #1190: lcsas-ecc reads an image file.  Named the drive (/dev/sr0)
    # or the mounted disc, say so, and how to make the image, rather
    # than "image not found".
    if [ -b "$CHECK_DISC_IMG" ] || [ -c "$CHECK_DISC_IMG" ] \
       || [ -d "$CHECK_DISC_IMG" ]; then
        cd_drive=/dev/sr0
        if [ -d "$CHECK_DISC_IMG" ]; then
            printf 'restore.sh: --check-disc: %s is a folder, not an image file of the disc.\n' \
                   "$CHECK_DISC_IMG" >&2
        else
            cd_drive="$CHECK_DISC_IMG"
            printf 'restore.sh: --check-disc: %s is the drive itself, not an image file of the disc.\n' \
                   "$CHECK_DISC_IMG" >&2
        fi
        printf 'Make an image of the disc first, on a disk with free space of twice the\n' >&2
        printf "disc's size (not /tmp, which may be in RAM), for example:\n" >&2
        printf '  dd if=%s of=USBDISK/disc.iso conv=noerror,sync bs=2048\n' \
               "$cd_drive" >&2
        printf '  sh restore.sh --check-disc USBDISK/disc.iso\n' >&2
        printf "where USBDISK is your USB disk's folder: /media/\$USER/<name> on most\n" >&2
        printf "Linux systems, /run/media/\$USER/<name> on Fedora, /Volumes/<name> on a\n" >&2
        printf "Mac (where the drive is /dev/diskN: 'diskutil list' names it).\n" >&2
        printf 'See RESTORE.txt, "REPAIRING A DAMAGED DISC".\n' >&2
        exit 3
    fi
    if [ ! -f "$CHECK_DISC_IMG" ]; then
        printf 'restore.sh: --check-disc: image not found: %s\n' \
               "$CHECK_DISC_IMG" >&2
        exit 3
    fi

    # Resolve the recovery root the same way the main path does, but
    # without requiring a restore folder: an explicit recovery
    # root as $1, else the auto-detected tree.
    cd_recovery=""
    if [ $# -ge 1 ] && { [ -d "$1/bin" ] || [ -d "$1/src" ]; } 2>/dev/null; then
        cd_recovery="$1"
    elif [ -n "$AUTO_RECOVERY" ]; then
        cd_recovery="$AUTO_RECOVERY"
    else
        printf 'restore.sh: --check-disc: cannot locate the recovery tree ' >&2
        printf '(run from inside it, or pass RECOVERY_ROOT as the first arg)\n' >&2
        exit 3
    fi

    # The triple: $LCSAS_PLATFORM, else this computer's (host_triple).
    # Resolve bin/<triple>/lcsas-ecc, with a bin/lcsas-ecc fallback for
    # flat layouts / tests.
    cd_machine="$(uname -m 2>/dev/null || echo x86_64)"
    cd_triple="${LCSAS_PLATFORM:-$(host_triple "$(uname -s 2>/dev/null || echo Linux)" "$cd_machine")}"
    if [ -z "${LCSAS_PLATFORM:-}" ]; then
        case "$cd_machine" in
            armv6*)
                # #803: lcsas-ecc is built for ARMv7 and stops with an
                # illegal instruction on ARMv6.
                printf 'restore.sh: --check-disc: this computer has an ARMv6 processor (%s);\n' "$cd_machine" >&2
                printf 'lcsas-ecc needs ARMv7 or newer.  Check the disc on a newer computer.\n' >&2
                exit 3 ;;
        esac
    fi
    if [ -z "$cd_triple" ]; then
        printf 'restore.sh: --check-disc: the discs carry no lcsas-ecc for this computer (%s %s).\n' \
               "$(uname -s 2>/dev/null)" "$cd_machine" >&2
        printf 'Check the disc on a Linux, macOS or Windows computer (x86_64 or ARM).\n' >&2
        exit 3
    fi

    cd_ecc_bin=""
    for cd_cand in \
        "$cd_recovery/bin/$cd_triple/lcsas-ecc" \
        "$cd_recovery/bin/$cd_triple/lcsas-ecc.exe" \
        "$cd_recovery/bin/lcsas-ecc"; do
        if [ -x "$cd_cand" ]; then cd_ecc_bin="$cd_cand"; break; fi
    done
    # A disc check runs where it is, with no tools folder (#800).  A copy
    # of the disc on a FAT stick has the tool without its run permission,
    # and a "noexec" mount refuses to run it (#496): then that one file
    # is copied to a temporary folder, removed when the check ends.
    cd_tmp=""
    if [ -z "$cd_ecc_bin" ]; then
        for cd_cand in \
            "$cd_recovery/bin/$cd_triple/lcsas-ecc" \
            "$cd_recovery/bin/$cd_triple/lcsas-ecc.exe" \
            "$cd_recovery/bin/lcsas-ecc"; do
            [ -s "$cd_cand" ] || continue
            cd_tmp="$(mktemp -d "${TMPDIR:-/tmp}/lcsas-check-disc.XXXXXX" 2>/dev/null || true)"
            [ -n "$cd_tmp" ] || break
            trap 'rm -rf "$cd_tmp"' EXIT
            trap 'exit 130' INT
            trap 'exit 143' TERM
            trap 'exit 129' HUP
            if dir_runs_programs "$cd_tmp" \
               && cp "$cd_cand" "$cd_tmp/${cd_cand##*/}" 2>/dev/null \
               && chmod u+x "$cd_tmp/${cd_cand##*/}" 2>/dev/null; then
                cd_ecc_bin="$cd_tmp/${cd_cand##*/}"
            fi
            break
        done
    fi
    if [ -z "$cd_ecc_bin" ]; then
        printf 'restore.sh: --check-disc: no lcsas-ecc binary found under ' >&2
        printf '%s/bin/%s/ -- this META disc cannot repair discs.\n' \
               "$cd_recovery" "$cd_triple" >&2
        printf 'Try the newest META disc you have (its tooling can repair ' >&2
        printf 'older data discs).\n' >&2
        exit 3
    fi

    printf '[check-disc] scanning %s for damage with %s\n' \
           "$CHECK_DISC_IMG" "$cd_ecc_bin" >&2
    cd_rc=0
    "$cd_ecc_bin" verify "$CHECK_DISC_IMG" || cd_rc=$?
    case "$cd_rc" in
        0)
            printf '[check-disc] no damage found; disc image is intact.\n' >&2
            exit 0 ;;
        2)
            # #1139: lcsas-ecc's 2 is "no layout it can trust": no ECC
            # data at all, or ECC data it found but refused.  The words
            # are restore.bat's :check_disc_no_ecc.
            printf '[check-disc] lcsas-ecc found no RS03 ECC data it can use in this image:\n' >&2
            printf '[check-disc] the disc was burned without it, or it is too damaged to trust.\n' >&2
            printf '[check-disc] Nothing was changed, and this image cannot be repaired.\n' >&2
            printf '[check-disc] Use another disc with the same label.  Without one, restore\n' >&2
            printf '[check-disc] from this disc anyway: what cannot be read is listed in RESTORE_FAILURES.txt.\n' >&2
            exit 5 ;;
        1)
            : ;;  # damage found -- fall through to the repair offer
        *)
            printf '[check-disc] could not read the image (exit %d).\n' \
                   "$cd_rc" >&2
            exit 3 ;;
    esac

    printf '[check-disc] DAMAGE DETECTED in %s.\n' "$CHECK_DISC_IMG" >&2
    # Confirm before writing, unless told to repair non-interactively.
    cd_do_fix=0
    if [ "${LCSAS_CHECK_DISC_AUTOFIX:-0}" = "1" ]; then
        cd_do_fix=1
    elif [ -t 0 ]; then
        printf 'Repair it now using the burned ECC parity? [y/N]: ' >&2
        # Ctrl-D (the end of the input) is "no" (#1079): an unguarded
        # read ended the run under set -e with exit 1 and no word.
        IFS= read -r cd_ans || cd_ans=""
        case "$cd_ans" in y|Y|yes|YES|Yes) cd_do_fix=1 ;; esac
    else
        printf '[check-disc] no terminal to confirm on; not repairing.\n' >&2
        printf 'Re-run with LCSAS_CHECK_DISC_AUTOFIX=1 to repair ' >&2
        printf 'non-interactively.\n' >&2
        exit 1
    fi
    if [ "$cd_do_fix" != "1" ]; then
        printf '[check-disc] left unrepaired at your request.\n' >&2
        exit 1
    fi

    printf '[check-disc] repairing in place with %s ...\n' "$cd_ecc_bin" >&2
    # #1219: silence for hours looked like a hang.
    printf '[check-disc] For a full disc this can take hours.  You may stop it: the image\n' >&2
    printf '[check-disc] is then as it was, and %s.part can be deleted.\n' "$CHECK_DISC_IMG" >&2
    cd_fix_rc=0
    "$cd_ecc_bin" fix "$CHECK_DISC_IMG" || cd_fix_rc=$?
    case "$cd_fix_rc" in
        0)
            printf '[check-disc] repair succeeded; %s is now intact.\n' \
                   "$CHECK_DISC_IMG" >&2
            exit 0 ;;
        1)
            # #1188: lcsas-ecc wrote every position it could repair and
            # check against the CRCs into the image (perhaps none), left
            # the rest as they were, and said above how many sectors.
            printf '[check-disc] some of the damage is more than the ECC parity can repair,\n' >&2
            printf '[check-disc] or cannot be checked: those sectors are uncorrectable.\n' >&2
            printf '[check-disc] lcsas-ecc repaired in %s what it could repair and check\n' \
                   "$CHECK_DISC_IMG" >&2
            printf '[check-disc] (it said above how many sectors, if any), and left the rest\n' >&2
            printf '[check-disc] as it was.  Use another disc with the same label.  Without one,\n' >&2
            printf '[check-disc] mount the image and restore what can be read from it: what\n' >&2
            printf '[check-disc] cannot be read is listed in RESTORE_FAILURES.txt (RESTORE.txt,\n' >&2
            printf '[check-disc] "REPAIRING A DAMAGED DISC").\n' >&2
            exit 1 ;;
        *)
            printf '[check-disc] repair failed (exit %d).\n' "$cd_fix_rc" >&2
            exit 3 ;;
    esac
fi

# The one positional argument is RECOVERY_ROOT.  The restore folder and
# the snapshot are named with --restore-folder and --snapshot (#934); a
# second positional, or a first that is no recovery root, is refused.
if [ $# -gt 1 ]; then
    printf "restore.sh: unexpected argument '%s'\n" "$2" >&2
    printf 'Name the restore folder with --restore-folder DIR and the snapshot with --snapshot ID; RECOVERY_ROOT is the only positional argument.\n' >&2
    exit 2
elif [ $# -eq 1 ]; then
    if { [ -d "$1/bin" ] || [ -d "$1/src" ]; } 2>/dev/null; then
        RECOVERY="$1"
        RECOVERY_GIVEN=1
    else
        printf "restore.sh: unexpected argument '%s' (it is not a recovery folder)\n" "$1" >&2
        printf 'Name the restore folder with --restore-folder DIR and the snapshot with --snapshot ID; RECOVERY_ROOT is the only positional argument.\n' >&2
        exit 2
    fi
elif [ -n "$AUTO_RECOVERY" ]; then
    RECOVERY="$AUTO_RECOVERY"
else
    cat >&2 <<EOF
usage: $0 [--backup-set NAME] [--restore-folder DIR] [--snapshot ID] [--password-file FILE] [--version] [RECOVERY_ROOT]

  RECOVERY_ROOT (auto-detected when restore.sh is run from inside the
  recovery tree) must contain bin/<arch>/lcsas-restore and/or src/.
  --restore-folder DIR is where to write restored files (asked when
  not given; ~/restored by default).  --snapshot ID is 'latest' (the default) or a
  snapshot ID.

  Password is read from stdin, \$LCSAS_PASSWORD env, \$LCSAS_PASSWORD_FILE,
  or --password-file FILE.
EOF
    exit 2
fi

# The restore folder (#926): --restore-folder names it.  Without the
# flag it is left empty here and settled once the set is chosen, as
# restore.bat does it: a person at the terminal is asked, with
# ~/restored as the ENTER default; a run nobody answers uses ~/restored.
TARGET="$TARGET_FLAG"
if [ -n "$SNAP_FLAG" ]; then
    SNAP="$SNAP_FLAG"
fi

# A recovery root given as a relative path is made absolute: resume.sh
# and the next set's run start from another folder, where it would name
# nothing (or be taken for the target).
case "$RECOVERY" in
    /*) ;;
    *) RECOVERY="$(cd "$RECOVERY" && pwd)" ;;
esac

# abs_path PATH: PATH as a full path, a relative one taken from the
# folder this script was started in.  pwd, not pwd -P: a macOS /var
# path keeps its form.  A Windows drive path (C:/..., C:\...) is full.
abs_path() {
    case "$1" in
        /*|[A-Za-z]:[/\\]*) printf '%s\n' "$1" ;;
        *)
            _ap_cwd="$(pwd)"
            printf '%s/%s\n' "${_ap_cwd%/}" "${1#./}" ;;
    esac
}

# The folders and files the reader named are made full paths now
# (#625): the copy that runs from the tools folder starts in /, where
# "restored" would be /restored and a relative --password-file FILE would name
# nothing.
# A "~/..." that reached the script unexpanded (typed in quotes) is the
# home folder, not a folder named "~" (#966).
# shellcheck disable=SC2088  # the text "~/", not a path
case "$TARGET" in
    '~') TARGET="${HOME:-}" ;;
    '~/'*) TARGET="${HOME:-}/${TARGET#'~/'}" ;;
esac
if [ -n "$TARGET" ]; then TARGET="$(abs_path "$TARGET")"; fi
if [ -n "${LCSAS_PASSWORD_FILE:-}" ]; then LCSAS_PASSWORD_FILE="$(abs_path "$LCSAS_PASSWORD_FILE")"; fi
if [ -n "${LCSAS_SHARES_DIR:-}" ]; then LCSAS_SHARES_DIR="$(abs_path "$LCSAS_SHARES_DIR")"; fi

# relocate_with_args MOUNT: relocate_to_ram, handing the copy the
# arguments as this run read them, every path in them full.
#
# A RECOVERY_ROOT given on the command line (restore_auto.sh always
# gives it; the docs show `restore.sh ... /mnt/recovery`) is not handed
# on when it is the recovery folder being copied, or lies inside the
# mount being left (#1061).  The copy then finds its own recovery folder
# in the tools folder, as it does when the root was not given.  Handed
# on, it pointed the copy back at the META disc: tier 1 ran from the
# disc, keeping it busy, and resume.sh named the disc, so with the disc
# out it failed ("not a recovery folder"), and answering S at the
# newest-disc question blamed a healthy disc ("META disc lacks all
# recovery binaries").  A mount of "/" (a read-only folder on the root
# file system) holds every root: there only the tree being copied is
# dropped.
relocate_with_args() {
    _rw_orig="$1"
    _rw_mount="${1%/}"
    set -- --snapshot "$SNAP"
    if [ "$LIST_SNAPSHOTS" = 1 ]; then set -- --list-snapshots "$@"; fi
    if [ -n "$TARGET" ]; then set -- --restore-folder "$TARGET" "$@"; fi
    if [ -n "${LCSAS_BACKUP_SET:-}" ]; then set -- --backup-set "$LCSAS_BACKUP_SET" "$@"; fi
    if [ "$RECOVERY_GIVEN" = 1 ]; then
        _rw_keep=1
        _rw_real="$(cd "$RECOVERY" 2>/dev/null && pwd -P)" || _rw_real=""
        _rw_auto=""
        if [ -n "$AUTO_RECOVERY" ]; then
            _rw_auto="$(cd "$AUTO_RECOVERY" 2>/dev/null && pwd -P)" || _rw_auto=""
        fi
        if [ -n "$_rw_real" ] && [ "$_rw_real" = "$_rw_auto" ]; then
            _rw_keep=0
        elif [ -n "$_rw_mount" ]; then
            case "$RECOVERY" in
                "$_rw_mount"|"$_rw_mount"/*) _rw_keep=0 ;;
            esac
        fi
        if [ "$_rw_keep" = 1 ]; then set -- "$@" -- "$RECOVERY"; fi
        unset _rw_keep _rw_real _rw_auto
    fi
    relocate_to_ram "$_rw_orig" "$@"
}

# ── The tools folder must be a new or empty folder, or our own ────
#
# The tools folder is emptied and deleted once the restore has finished,
# so a folder that holds other files (LCSAS_TOOLS_DIR=$HOME, or a copy of
# the META disc on a USB stick) is refused here, before anything changes,
# whether this run relocates or not.  restore.bat refuses it the same way
# (#627 item 4).  Up to rc9 the script used a temporary folder instead,
# and in a run that did not relocate that folder went at the end, so a
# stop there could not be carried on.  A folder that cannot be made, has
# no room or cannot run programs still falls back to a temporary folder.
_tools_want="${LCSAS_TOOLS_DIR:-${HOME:+$HOME/lcsas-tools}}"
case "$_tools_want" in ''|/*) ;; *) _tools_want="$(pwd)/$_tools_want" ;; esac
if [ -n "$_tools_want" ] && tools_dir_foreign "$_tools_want"; then
    cat >&2 <<EOF
ERROR: the tools folder $_tools_want
already holds other files.  The restore copies its programs there and
deletes the folder once it has finished, so it uses only a new or empty
folder, or one it made itself.  Set LCSAS_TOOLS_DIR to a new or empty
folder, or leave it unset to use the usual one, ~/lcsas-tools.
EOF
    exit 1
fi
unset _tools_want

# ── Single-drive guard: relocate (see relocate_to_ram above) ──────
#
# Only now, with the arguments read: --help, --version, --check-disc
# and a mistyped command line have ended above without copying
# anything off the disc (#800).
#
# Detect read-only / iso9660 / udf / squashfs by writability of
# SCRIPT_DIR.  When LCSAS_RELOCATED is already set (re-exec'd copy)
# or LCSAS_NO_RELOCATE=1 (tests/dev), skip relocation entirely.
if [ -z "${LCSAS_RELOCATED:-}" ] && [ "${LCSAS_NO_RELOCATE:-0}" != "1" ]; then
    relocate_needed=0
    # Strongest signal: the caller (a test harness, or by hand)
    # explicitly named the meta disc and we are running inside it.
    if [ -n "${LCSAS_META_DISC:-}" ]; then
        case "$SCRIPT_DIR" in
            "$LCSAS_META_DISC"|"$LCSAS_META_DISC"/*) relocate_needed=1 ;;
        esac
    fi
    # Fallback: probe for read-only / optical filesystem types.
    if [ "$relocate_needed" = "0" ] && [ ! -w "$SCRIPT_DIR" ]; then
        relocate_needed=1
    fi
    # #496: tier binaries that exist but can't be run from here (a
    # FAT/exFAT copy has no executable bits; a noexec mount refuses
    # them).  The relocated copy gets its bits back and an exec-able home.
    if [ "$relocate_needed" = "0" ]; then
        for _nx_bin in "$SCRIPT_DIR"/recovery/bin/*/lcsas-restore \
                       "$SCRIPT_DIR"/../bin/*/lcsas-restore; do
            if [ -s "$_nx_bin" ] && [ ! -x "$_nx_bin" ]; then
                relocate_needed=1
                break
            fi
        done
        unset _nx_bin
    fi
    if [ "$relocate_needed" = "0" ] && command -v findmnt >/dev/null 2>&1; then
        fstype="$(findmnt -n -o FSTYPE --target "$SCRIPT_DIR" 2>/dev/null || true)"
        case "$fstype" in
            iso9660|udf|squashfs|cramfs|romfs) relocate_needed=1 ;;
        esac
    fi
    if [ "$relocate_needed" = "1" ]; then
        # Trust an explicit override from the caller (LCSAS_META_DISC,
        # set by hand or by a test harness).  Otherwise probe.
        if [ -n "${LCSAS_META_DISC:-}" ]; then
            meta_mount="$LCSAS_META_DISC"
        else
            meta_mount="$(find_meta_mount "$SCRIPT_DIR")"
        fi
        relocate_with_args "$meta_mount" || true
        # If relocate_to_ram returned without exec, fall through and
        # continue from the original location -- best effort.
    fi
fi

# ── Target detection (arch + OS) ──────────────────────────────────
#
# Picks one of the six targets the meta disc carries (host_triple, at
# the top).  Override with $LCSAS_PLATFORM if auto-detection misfires.

MACHINE="$(uname -m)"
OS="$(uname -s 2>/dev/null || printf 'Linux\n')"

# $TARGET so far is the folder to restore into (empty until the set is
# chosen when --restore-folder was not given); from here on it is the
# triple that names the recovery/bin/<triple>/ folder.
RESTORE_FOLDER="$TARGET"
TARGET="${LCSAS_PLATFORM:-$(host_triple "$OS" "$MACHINE")}"
# 1 on an ARMv6 processor (#803): the bundled programs cannot run.  Only
# the stock restic (tier 2b) and a python3 of this computer (tier 3) do.
OLD_ARM=""
if [ -z "${LCSAS_PLATFORM:-}" ]; then
    case "$MACHINE" in armv6*) OLD_ARM=1 ;; esac
fi
if [ -z "$TARGET" ]; then
    case "$OS" in
        Linux)
            printf 'unsupported Linux machine: %s\n' "$MACHINE" >&2
            printf '(supported: x86_64, aarch64/arm64, armv7)\n' >&2 ;;
        Darwin)
            printf 'unsupported macOS machine: %s\n' "$MACHINE" >&2 ;;
        MINGW*|MSYS*|CYGWIN*|Windows*)
            printf 'unsupported Windows machine: %s\n' "$MACHINE" >&2
            printf '(only x86_64 is supported under POSIX-sh; use restore.bat instead)\n' >&2 ;;
        *)
            printf 'unsupported OS: %s\n' "$OS" >&2
            printf '(supported: Linux, Darwin, MINGW/MSYS/CYGWIN/Windows)\n' >&2 ;;
    esac
    exit 1
fi

if [ -n "$OLD_ARM" ]; then
    {
        printf '[restore.sh] This computer has an ARMv6 processor (%s, for example a\n' "$MACHINE"
        printf '             Raspberry Pi 1 or Zero).  The recovery programs on the disc\n'
        printf '             need ARMv7 or newer, so they cannot run here.  What still\n'
        printf '             works: Python 3.10 or newer installed on this computer\n'
        printf '             (python3; tier 3), or the stock restic when the backup set\n'
        printf '             is in one folder on a disk (tier 2b).  Or restore on a\n'
        printf '             newer computer.\n'
    } >&2
fi

# Cleanup hook for the temporary password file we may write below.
PWFILE_TMP=""
# The folder that holds the typed share cards (#607), one file each.
SHARE_DIR=""
# The terminal settings while the password is read with echo off; the
# exit handler puts them back if Ctrl-C lands at that prompt.
_stty_saved=""
# The copy of a tier's messages (issue #240; run_tier); set when a
# tier runs.
TIER_ERR=""
# Set by not_all_restored: it said "finished" (exit 4), and a disc was
# not there, so the tools folder stays (#887).
NOT_ALL_SAID=0
DISCS_MISSING=0
# 1 when the run ends after a complete restore (#1002): the exit handler
# then says that it is finished, that the disc can come out, and whether
# the tools folder was removed.
SAY_FINISHED=0
# 1 when the reader stopped at the password or the share cards
# (quit_password): the stop text then says nothing was restored.
STOPPED_AT_PASSWORD=0
# 1 once a tier's program has started the restore (try_tier).  Before
# that, a stop (Ctrl-C at the password, say) restored nothing of the
# set (#1029 item 1).
TIER_STARTED=0
# rustic or restic while it writes into the restore folder (stock_run,
# #1321), else empty: a stop then removes what it wrote so far.
STAGE_BUSY=""
# shellcheck disable=SC2317  # runs from the EXIT/INT/TERM trap below
_restore_exit_handler() {
    rc=$?
    _eh_tools=""
    # Every step below is best-effort: under set -e one failed rm used to
    # abort the handler and turn a restore that succeeded into exit 1.
    # A signal can land while IFS is changed (the set list splits on
    # newlines, the mount-dir walks on colons): put it back.
    set +e
    IFS='
'
    # --list-snapshots' stand-in folder (#966), however the run ends.
    if [ -n "${LIST_DIR:-}" ]; then rm_tree "$LIST_DIR"; fi

    if [ -n "${_stty_saved:-}" ]; then
        stty "$_stty_saved" 2>/dev/null
        printf '\n' >&2
    fi
    if [ -n "${TIER_ERR:-}" ]; then rm -f "$TIER_ERR"; fi
    if [ -n "${PWFILE_TMP:-}" ]; then rm -f "$PWFILE_TMP"; fi
    if [ -n "${SHARE_DIR:-}" ]; then rm -rf "$SHARE_DIR"; fi
    if [ -n "${RUN_TMP:-}" ]; then rm_tree "$RUN_TMP"; fi
    if [ -n "$STAGE_BUSY" ]; then stage_drop; fi
    # #609: the tools folder goes after a restore that succeeded (#508:
    # otherwise every run left ~130 MB behind), and stays after any other
    # exit -- a wrong password, q at the disc prompt, Ctrl-C -- so the
    # restore can carry on from it.  Only a folder carrying the marker,
    # and only what this script put there (tools_dir_remove).  Once the
    # set is restored (RESTORE_DONE), a stop at the "another set?"
    # questions leaves nothing to carry on, and with no tier that can
    # run here (NO_METHOD) resume.sh could not carry on either.
    if [ -n "${TOOLS:-}" ] && [ -f "$TOOLS/$TOOLS_MARK" ]; then
        if [ "${LIST_SNAPSHOTS:-0}" = 1 ]; then
            # --list-snapshots restores nothing (#1193): the folder is
            # kept, as restore.bat keeps it (only one with nothing in it
            # goes).  It was removed after a listing that worked, and
            # with it a stopped restore's pack cache and resume.sh.
            if [ -f "$TOOLS/resume.sh" ] || [ -d "$TOOLS/recovery" ] \
               || [ -d "$TOOLS/pack-cache" ]; then
                printf '[restore.sh] the tools copied from the disc stay in %s for the next run\n' \
                       "$TOOLS" >&2
            else
                tools_dir_remove "$TOOLS"
            fi
        elif [ "$rc" -eq 0 ] || [ "${RESTORE_DONE:-0}" = 1 ]; then
            cd / 2>/dev/null
            tools_dir_remove "$TOOLS"
            _eh_tools="$TOOLS"
        elif [ "${DISCS_MISSING:-0}" = 1 ]; then
            # Finished without the data of a disc that was not there
            # (#887): kept, and not_all_restored said how to carry on.
            :
        elif [ -f "$TOOLS/resume.sh" ] && [ -z "${NO_METHOD:-}" ]; then
            # #1002: a split set's resumed run asks for the share cards
            # (ask_typed), and "that folder" followed a sentence about
            # the folder of restored files: the tools folder is named.
            # What the resume.sh named asks for, as it recorded when it
            # was written: this run may have stopped before a set was
            # chosen, with resume.sh left by an earlier run of another
            # set (pre-tag review D3-3).
            _eh_asks="$(sed -n 's/^# asks: //p' "$TOOLS/resume.sh" 2>/dev/null | sed -n 1p)"
            # A run that looked for the share combiner and found none
            # asks for the password (ask_typed).
            case "$_eh_asks" in
                "share cards")
                    if [ -n "${KEYSHARE_BIN+set}" ] && [ -z "$KEYSHARE_BIN" ]; then
                        _eh_asks=password
                    fi ;;
                *) _eh_asks=password ;;
            esac
            if [ "$rc" -eq 77 ] || [ "${TIER_STARTED:-0}" != 1 ]; then
                # This run restored nothing of the set (#1029 item 1):
                # it stopped before a tier began (Q at the password or
                # the share cards, Ctrl-C), or no key took the password
                # (77: every tier checks it before it writes a file).
                # The set is named: a run started for another set (y at
                # "Restore another backup set?") follows one that
                # restored a set, and that set stays restored.
                if [ "$rc" -eq 77 ] && [ "${STOPPED_AT_PASSWORD:-0}" != 1 ]; then
                    printf '\nThe password did not open %s:\n' "${SET_NAME:-this backup set}" >&2
                else
                    printf '\nStopped before the restore of %s began:\n' "${SET_NAME:-this backup set}" >&2
                fi
                printf 'none of its files were restored this time.\n' >&2
                if [ -n "${LCSAS_SETS_RESTORED:-}" ]; then
                    printf 'The backup sets restored before it stay restored.\n' >&2
                fi
                printf 'The tools copied from the disc stay in\n' >&2
            elif [ -n "$STAGE_BUSY" ]; then
                # #1321: they are put in place only when it ends well.
                printf '\nThe restore stopped before it finished (exit code %s).  What %s\n' \
                       "$rc" "$STAGE_BUSY" >&2
                printf 'had written is removed: some of it may be incomplete.  The tools\n' >&2
                printf 'copied from the disc stay in\n' >&2
            else
                printf '\nThe restore stopped before it finished (exit code %s).  The files\n' "$rc" >&2
                printf 'restored so far stay in the target folder, and the tools copied from\n' >&2
                printf 'the disc stay in\n' >&2
            fi
            # A tier killed by a signal (#1069, say_crashed): the
            # resume runs the next tier when that one crashes again.
            _eh_fb=""
            if [ "${TIER_CRASHED:-0}" = 1 ]; then _eh_fb="LCSAS_TIER_FALLBACK=1 "; fi
            cat >&2 <<EOF
    $TOOLS
To carry on later (the META disc is not needed), run:
    ${_eh_fb}sh $(sh_word "$TOOLS/resume.sh")
It asks for the $_eh_asks again.  When everything is restored you may
delete the tools folder $TOOLS (not your restored files).
EOF
            # A tier that failed with another one after it (#1224,
            # say_failed).
            if [ "${TIER_FAILED:-0}" = 1 ]; then
                cat >&2 <<EOF
If it stops the same way again, run:
    LCSAS_TIER_FALLBACK=1 sh $(sh_word "$TOOLS/resume.sh")
That tries the other restore programs on the disc.
EOF
            fi
        elif [ -d "$TOOLS/recovery" ] || [ -d "$TOOLS/pack-cache" ]; then
            printf '[restore.sh] the tools copied from the disc stay in %s for the next run\n' \
                   "$TOOLS" >&2
        else
            # Nothing in it worth keeping: the run stopped before it began.
            tools_dir_remove "$TOOLS"
        fi
    fi
    # #806: a failure was logged to a file under /tmp that no run
    # removed (#259); the exit code is said here instead.
    # Exit 4 (#799) is a restore that finished, and said so.
    if [ "$rc" -ne 0 ] && { [ "$rc" -ne 4 ] || [ "${NOT_ALL_SAID:-0}" != 1 ]; }; then
        printf '[restore.sh] stopped with exit code %d\n' "$rc" >&2
    fi
    # #1002: the run ended after a complete restore with no closing line.
    if [ "$rc" -eq 0 ] && [ "${SAY_FINISHED:-0}" = 1 ]; then
        printf '\nThe restore is finished.  You may take the disc out of the drive.\n' >&2
        if [ -z "${_eh_tools:-}" ]; then
            :
        elif [ -n "$(ls -A "$_eh_tools" 2>/dev/null)" ]; then
            printf 'The tools folder (%s) was kept: it holds other files.\n' "$_eh_tools" >&2
        elif [ -d "$_eh_tools" ]; then
            # Empty, but rmdir failed: a read-only parent, a mount point
            # (pre-tag review D3-2).
            printf 'The tools folder (%s) is empty but could not be removed; you may delete it.\n' \
                   "$_eh_tools" >&2
        else
            printf 'The tools folder (%s) was removed.\n' "$_eh_tools" >&2
        fi
    fi
    # Return 0 so the trap does not clobber the script's exit status
    # (POSIX traps inherit the trap action's return code under some
    # shells -- notably dash on Debian / Ubuntu / busybox).  The set +e
    # above is what makes this line always reached.
    return 0
}
trap _restore_exit_handler EXIT
# Ctrl-C, TERM or a closed terminal end the run with the shell's usual
# status, so the EXIT handler sees a failure and KEEPS the tools folder.
# The handler used to run for INT/TERM itself, return 0 and let the
# script carry on, which then exited 0 (#616).
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# ── The tools folder and this run's own files (#609, #610) ───────
#
# TOOLS holds what a restore needs once the meta disc is out (see the
# header).  Relocated, it is the folder relocate_to_ram copied into; run
# in place, it holds only the pack cache, the catalog copy and
# resume.sh.  When no tools folder can be made (no $HOME, say), the run
# keeps those files in a temporary folder that goes when it exits, so a
# stopped restore cannot be carried on from it.
TOOLS=""
RUN_TMP=""
_tools_want="${LCSAS_TOOLS_DIR:-${HOME:+$HOME/lcsas-tools}}"
case "$_tools_want" in ''|/*) ;; *) _tools_want="$(pwd)/$_tools_want" ;; esac
if [ -n "$_tools_want" ] && tools_dir_claim "$_tools_want"; then
    TOOLS="$(cd "$_tools_want" && pwd -P)"
    # Run in place (relocate_to_ram has done this for a relocated run):
    # what another build or another archive left here is not used (C6).
    # Its catalog copy would be the first catalog considered, and its
    # sets would join the list.
    if [ -z "${LCSAS_RELOCATED:-}" ]; then
        _tw_meta="$(dirname "$RECOVERY")/metadata"
        _tw_build="$(tools_dir_build "$TOOLS")"
        if tools_other_archive "$TOOLS" "$_tw_meta"; then
            tools_dir_replace "$TOOLS" "the copies of another archive's backup sets" 0
        elif [ -n "$_tw_build" ] && [ "$_tw_build" != "$(build_line "$SCRIPT")" ]; then
            tools_dir_replace "$TOOLS" "an older copy of the recovery tools" 0
        elif [ -f "$TOOLS/recovery/scripts/restore.sh" ] \
             && ! cmp -s "$SCRIPT" "$TOOLS/recovery/scripts/restore.sh"; then
            tools_dir_replace "$TOOLS" "an older copy of the recovery tools" 1
        fi
        build_line "$SCRIPT" > "$TOOLS/.lcsas-build"
        if [ -n "$(meta_sets "$_tw_meta")" ]; then
            meta_sets "$_tw_meta" > "$TOOLS/.lcsas-sets"
        fi
        unset _tw_meta _tw_build
    fi
else
    [ -z "$_tools_want" ] \
        || printf '[restore.sh] cannot use %s as the tools folder; using a temporary one\n' \
                  "$_tools_want" >&2
    RUN_TMP="$(mktemp -d "${TMPDIR:-/tmp}/lcsas-restore-run.XXXXXX" 2>/dev/null || true)"
fi
STATE_DIR="${TOOLS:-$RUN_TMP}"
unset _tools_want
# A password file a run left when it was killed (kill -9, a power cut):
# in the tools folder only (#966), and never the file the person named
# (#1219: a --password-file called lcsas-pw.txt in the temporary folder
# was deleted before it was read).
if [ -n "$TOOLS" ]; then
    _pw_named=""
    if [ -n "${LCSAS_PASSWORD_FILE:-}" ]; then
        _pw_named="$(cd "$(dirname "$LCSAS_PASSWORD_FILE")" 2>/dev/null && pwd -P)" \
            || _pw_named=""
        _pw_named="$_pw_named/$(basename "$LCSAS_PASSWORD_FILE")"
    fi
    for _pw_old in "$TOOLS"/lcsas-pw.*; do
        if [ -f "$_pw_old" ] && [ -O "$_pw_old" ] && [ "$_pw_old" != "$_pw_named" ]; then
            rm -f "$_pw_old"
        fi
    done
    unset _pw_old _pw_named
fi

# tmp_file NAME: make a new private file NAME.XXXXXX and print its path:
# in $TMPDIR (else /tmp), else /tmp, else this run's own folder.  1 when
# none can be made.  TMPDIR is honoured as for every other temporary
# file (#806): /tmp may be read-only or missing on a rescue system.
tmp_file() {
    for _tf_dir in "${TMPDIR:-/tmp}" /tmp "${STATE_DIR:-}"; do
        [ -n "$_tf_dir" ] || continue
        _tf="$(mktemp "$_tf_dir/$1.XXXXXX" 2>/dev/null)" || continue
        chmod 600 "$_tf" 2>/dev/null || true
        printf '%s\n' "$_tf"
        return 0
    done
    return 1
}

# ── Mount directories, the meta disc and the newest data disc ─────
#
# The directories scanned for mounted discs, by repository discovery,
# the catalog pick and the pack search below.  Overridable via
# LCSAS_MOUNT_DIRS (colon-separated list), useful for tests and for
# unusual setups (e.g. systemd-mounted /run/media/$USER/).  Default
# mimics the /Volumes /media /mnt convention used elsewhere in the
# script.
LCSAS_MOUNT_DIRS_DEFAULT="/Volumes:/media/$(id -un 2>/dev/null):/media:/mnt:/run/media/$(id -un 2>/dev/null):/run/media"
LCSAS_MOUNT_DIRS_EFFECTIVE="${LCSAS_MOUNT_DIRS-$LCSAS_MOUNT_DIRS_DEFAULT}"
# Export so the tier-1 binary inherits the SAME list when it
# re-enumerates mount parents on every "press Enter to retry".  If
# the shell and the binary disagree here, a disc auto-mounted under
# (say) /run/media/$USER/ becomes invisible to the C-side locator
# even though the shell already found it.
export LCSAS_MOUNT_DIRS="$LCSAS_MOUNT_DIRS_EFFECTIVE"

# Opportunistic pack cache.  ON by default — without it the tier-1
# binary asks the heir to swap discs once per blob in the worst
# case (the v3 blind run took 16 swaps for 3 discs).  With it, each
# disc's packs of the backup set (and of the other sets, when there is
# room to spare, #1219) are drained into a local cache
# on first contact; subsequent packs from the same disc resolve
# locally and the disc-swap count drops to O(N_discs).  Tier 3 (the
# Python reader) reads the same exported variable and copies the
# same way (#602).  Tiers 2 and 2b copy the packs of the set into it
# too, each one's SHA-256 checked, when rustic or restic needs them
# all in one place (t2_assemble, #1231).
#
# Three equivalent values:
#   LCSAS_PACK_CACHE_DIR=/abs/path   use that path (advanced)
#   LCSAS_PACK_CACHE_DIR=auto        auto-allocate under $TMPDIR
#   LCSAS_PACK_CACHE_DIR=            (empty) disable — hosts short
#                                    on disk space only
#
# Default when UNSET: auto, which is pack-cache/ in the tools folder
# (#616: it used to be ${TMPDIR:-/tmp}/lcsas-pack-cache.<pid>, which no
# run ever removed and no later run could reuse).  Explicitly empty: off.
_cache_auto=0
if [ "${LCSAS_PACK_CACHE_DIR-auto}" = "auto" ]; then
    LCSAS_PACK_CACHE_DIR="${STATE_DIR:+$STATE_DIR/pack-cache}"
    _cache_auto=1
fi
export LCSAS_PACK_CACHE_DIR

# The meta disc.  META_ROOT is the folder that holds recovery/: the disc
# root when the script runs from the disc, the tools folder after
# relocation (which copies the disc's metadata/ there).  META_DISC is
# where the disc was mounted.  Like tier 1 (disc_locator.c
# meta_disc_is_live), it counts as the meta disc only while its
# recovery/scripts/restore.sh is there: once the disc is out, its old
# mount point may hold a data disc.
META_ROOT="$(dirname "$RECOVERY")"
meta_disc_is_live() {
    [ -n "${META_DISC:-}" ] && [ -e "$META_DISC/recovery/scripts/restore.sh" ]
}
is_meta_mount() {
    [ "$1" = "$META_ROOT" ] && return 0
    meta_disc_is_live || return 1
    case "$1" in "$META_DISC"|"$META_DISC"/*) return 0 ;; esac
    return 1
}

EXIT_USER_ABORT=65
# A single newline and a tab, the field separators of the lists below.
# restore.sh may run against discs auto-mounted at paths containing
# spaces (e.g. /media/user/DISC LABEL 1), so the flag lists
# (--pack-search / --catalog / --meta-disc / --mount-point) are stored
# one token per line and expanded with `IFS=$NL; set -- $LIST` at each
# call site — never as space-joined strings that word-split a spaced
# path (issue #364).
NL='
'
TAB="$(printf '\t')"

# is_interactive: 0 when this run may ask its own extra questions (the
# newest data disc, a wrong password, another backup set).  It follows
# LCSAS_INTERACTIVE like tier 1 does: on asks even on a pipe (test rigs),
# off never asks, and auto (the default) asks only on a terminal, so a
# piped or scripted run never waits for an answer nobody gives.
is_interactive() {
    case "${LCSAS_INTERACTIVE:-auto}" in
        on)  return 0 ;;
        off) return 1 ;;
    esac
    [ -t 0 ]
}

# Text read off a disc (a set's name, a disc's label) is untrusted: it is
# only ever printed with printf '%s' or compared, never run, and control
# characters are dropped so it cannot drive the terminal.
clean_text() {
    tr -d '\000-\037\177'
}

# marker_field SET_DIR KEY: the value of KEY in SET_DIR/LCSAS_BACKUP_SET.txt,
# the backup set marker (C1: key=value lines, a trailing CR stripped,
# # lines skipped), or nothing.  A marker whose id= is not the folder's
# name was copied into the wrong folder and is ignored.
marker_field() {
    [ -f "$1/LCSAS_BACKUP_SET.txt" ] || return 0
    MF_ID="${1##*/}" MF_KEY="$2" awk '
        { sub(/\r$/, "") }
        /^#/ { next }
        { i = index($0, "=") }
        i > 0 { f[substr($0, 1, i - 1)] = substr($0, i + 1) }
        END {
            if (f["id"] == ENVIRON["MF_ID"] && (ENVIRON["MF_KEY"] in f))
                print f[ENVIRON["MF_KEY"]]
        }' "$1/LCSAS_BACKUP_SET.txt" 2>/dev/null | clean_text
    return 0
}

# left_off SET_DIR (#1317): what the list of backups in the copy of a
# set at SET_DIR leaves out, as the disc it is on (or was read from)
# says in the set's marker.  LEFT_OFF_N: how many backups, newer than
# every backup the copy lists, were left off the list when the disc was
# made (the discs kept at its location did not hold them in full,
# #1292).  LEFT_OFF_DATE: the date of the newest of them ("YYYY-MM-DD
# HH:MM"), or nothing.  LEFT_OFF_N is empty when the marker says none:
# a disc of a location that was up to date, a disc made before rc17,
# and every META disc.  Only this copy's own marker counts
# (marker_field, never set_field): another copy of the set says nothing
# about this one's list.  The marker is text off a disc: a count that
# is not a number of at most 6 digits, or a date of another form, is
# not used.
left_off() {
    LEFT_OFF_N="$(marker_field "$1" left_off)"
    LEFT_OFF_DATE="$(marker_field "$1" left_off_newest)"
    case "$LEFT_OFF_N" in
        ''|*[!0-9]*|???????*) LEFT_OFF_N="" ;;
    esac
    while :; do
        case "$LEFT_OFF_N" in
            0?*) LEFT_OFF_N="${LEFT_OFF_N#0}" ;;
            *) break ;;
        esac
    done
    [ "$LEFT_OFF_N" != 0 ] || LEFT_OFF_N=""
    case "$LEFT_OFF_DATE" in
        [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' '[0-9][0-9]:[0-9][0-9]) ;;
        *) LEFT_OFF_DATE="" ;;
    esac
    [ -n "$LEFT_OFF_N" ] || LEFT_OFF_DATE=""
    return 0
}

# say_left_off LABEL NAME [INDENT] (#1317): the three lines that say
# what left_off found, for the set called NAME on the disc LABEL (empty:
# a disc with no label).  INDENT starts each line (the closing banner's
# space).  restore.bat says the same (:say_left_off).
say_left_off() {
    if [ -n "$1" ]; then
        printf '%sThe data disc labelled %s leaves out\n' "${3:-}" "$1" >&2
    else
        printf '%sThis data disc leaves out\n' "${3:-}" >&2
    fi
    if [ "$LEFT_OFF_N" = 1 ]; then
        printf "%s1 newer backup of '%s'%s.\n" "${3:-}" "$2" \
               "${LEFT_OFF_DATE:+, of $LEFT_OFF_DATE}" >&2
        printf '%sThe discs kept at another location, or a later disc, may hold it.\n' \
               "${3:-}" >&2
    else
        printf "%s%s newer backups of '%s'%s.\n" "${3:-}" "$LEFT_OFF_N" "$2" \
               "${LEFT_OFF_DATE:+, the newest of $LEFT_OFF_DATE}" >&2
        printf '%sThe discs kept at another location, or a later disc, may hold them.\n' \
               "${3:-}" >&2
    fi
}

# set_field SET_DIR KEY: marker_field for the set at SET_DIR, falling
# back to the tools folder's and the META disc's copies of the same set:
# a disc made before the marker existed has none, while a newer META
# disc's copy may.
set_field() {
    for _sf_dir in "$1" ${TOOLS:+"$TOOLS/metadata/${1##*/}"} \
                   "$META_ROOT/metadata/${1##*/}"; do
        _sf="$(marker_field "$_sf_dir" "$2")"
        if [ -n "$_sf" ]; then
            printf '%s' "$_sf"
            return 0
        fi
    done
    return 0
}

# set_label SET_DIR: the name a person knows the set by (#606): the
# marker's name=, else the folder's name, which is the set's id.
set_label() {
    _sl="$(set_field "$1" name)"
    case "$_sl" in
        *[!' ']*) printf '%s' "$_sl" ;;
        *)        printf '%s' "${1##*/}" ;;
    esac
}

# set_folder_name SET_DIR: the set's name as part of a folder name
# (#1008: the next set's default folder is <first folder>-<this>): its
# marker's name_cmd, the plain-letters name restore.bat shows and names
# that folder by, else its id.  The marker is text off a disc: any
# character but [A-Za-z0-9 ._+,-] becomes _, as name_cmd's own rule.
set_folder_name() {
    _sfn="$(set_field "$1" name_cmd | tr -c 'A-Za-z0-9 ._+,-' '_')"
    case "$_sfn" in
        *[A-Za-z0-9]*) printf '%s' "$_sfn" ;;
        *) printf '%s' "${1##*/}" | tr -c 'A-Za-z0-9 ._+,-' '_' ;;
    esac
}

# set_split SET_DIR: "K N" when the marker says the set's password is
# split into N share cards, any K of which rebuild it; else nothing.
set_split() {
    set_field "$1" split | awk -F'-of-' '
        NF == 2 && $1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ &&
        $1 + 0 >= 1 && $1 + 0 <= $2 + 0 && $2 + 0 <= 16 { print $1 + 0, $2 + 0 }'
}

# set_split_text SET_DIR: the menu's note for a split password.
set_split_text() {
    _st="$(set_split "$1")"
    [ -n "$_st" ] || return 0
    printf ' (password split: any %s of %s share cards)' "${_st% *}" "${_st#* }"
}

# set_restored_text SET_DIR: the menu's note for a set this run, or the
# runs before it that restored another set (LCSAS_SETS_RESTORED), has
# restored (#1008).
set_restored_text() {
    case "$NL${LCSAS_SETS_RESTORED:-}$NL" in
        *"$NL${1##*/}$NL"*) printf ' (already restored)' ;;
    esac
}

# file_mtime FILE: its mtime in seconds, 0 when it is missing.
file_mtime() {
    _fm="$(stat -c '%Y' "$1" 2>/dev/null || stat -f '%m' "$1" 2>/dev/null || true)"
    case "$_fm" in ''|*[!0-9]*) _fm=0 ;; esac
    printf '%s\n' "$_fm"
}

# each_mount_dir: every folder a disc may be mounted at, one a line: each
# folder of LCSAS_MOUNT_DIRS that is there (sudo mount /dev/sr0 /mnt mounts
# a disc AT /mnt, #412), then the folders in it.  Which of them is a disc,
# and of what kind, is for the caller to say (#1228: this walk was written
# out for each of them, and one had a list of folders of its own).
each_mount_dir() {
    _em_ifs="$IFS"; IFS=":"
    for _em_parent in $LCSAS_MOUNT_DIRS_EFFECTIVE; do
        IFS="$_em_ifs"
        if [ -n "$_em_parent" ] && [ -d "$_em_parent" ]; then
            for _em_dir in "$_em_parent" "$_em_parent"/*; do
                if [ -d "$_em_dir" ]; then printf '%s\n' "$_em_dir"; fi
            done
        fi
        IFS=":"
    done
    IFS="$_em_ifs"
    return 0
}

# find_reader_script: the path of tier 3's python_reader.py; 1 when there
# is none.  At the root of the META disc and of the tools folder.
find_reader_script() {
    for _fr in "$RECOVERY/../python_reader.py" "$RECOVERY/python_reader.py"; do
        if [ -f "$_fr" ]; then printf '%s\n' "$_fr"; return 0; fi
    done
    return 1
}

# is_meta_root DIR: 0 when DIR is the root of a META disc (or a copy).
is_meta_root() {
    [ -e "$1/recovery/scripts/restore.sh" ] && return 0
    [ -f "$1/volume_info.json" ] || return 1
    grep -q '"type"[[:space:]]*:[[:space:]]*"meta"' "$1/volume_info.json" 2>/dev/null
}

# disc_label DIR: the full label of the data disc mounted at DIR, from
# the "  Label:  <LABEL>" line of its VOLUME_INFO.txt (or the "label" of
# its volume_info.json); nothing for a META disc or a folder without
# one.  Never the name the computer shows for the disc: Joliet cuts that
# to 16 characters, the same for every disc of a year (C2).
disc_label() {
    _dl=""
    is_meta_root "$1" && return 0
    if [ -f "$1/VOLUME_INFO.txt" ]; then
        _dl="$(sed -n 's/^  Label:[[:space:]]*//p' "$1/VOLUME_INFO.txt" 2>/dev/null \
               | sed -n 1p | clean_text)"
    fi
    if [ -z "$_dl" ] && [ -f "$1/volume_info.json" ]; then
        _dl="$(sed -n 's/^.*"label"[[:space:]]*:[[:space:]]*"\([^"]*\)".*$/\1/p' \
                   "$1/volume_info.json" 2>/dev/null | sed -n 1p | clean_text)"
    fi
    printf '%s' "${_dl%"${_dl##*[! ]}"}"
}

# label_key LABEL: 18 digits that sort like the label's age (C2): the
# second-to-last "_" token is the year, the last the disc's number, so
# LCSAS_CD700_2026_0002 is newer than LCSAS_CD700_2025_0019.  A label of
# another shape counts as the oldest.
label_key() {
    printf '%s\n' "$1" | awk -F_ '{
        y = 0; s = 0
        if (NF >= 3 && $NF ~ /^[0-9]+$/ && $(NF - 1) ~ /^[0-9]+$/ &&
            length($NF) <= 9 && length($(NF - 1)) <= 9) {
            y = $(NF - 1) + 0; s = $NF + 0
        }
        printf "%09d%09d\n", y, s
    }'
}

# key_newer A B: 0 when label_key A is greater than label_key B.
key_newer() {
    awk -v a="$1" -v b="$2" 'BEGIN { exit !(a + 0 > b + 0) }'
}

# ── This archive's backup sets, and a disc of another archive (#952) ─
#
# A disc carries no archive id (owner decision on #952: none for v1.0).
# An archive is known by its backup sets' ids, which every disc carries
# as metadata/<id>/: ARCHIVE_SETS are the META disc's (the tools
# folder's .lcsas-sets, else the META disc's metadata/).  A data disc
# none of whose sets is among them, and whose own list of retired sets
# names none of them, belongs to another archive: its sets
# are not listed, its metadata is not copied and its catalog is not
# taken.  With a META disc that carries no sets there is nothing to
# compare with: the first data disc accepted defines the archive (below).
ARCHIVE_SETS=""
if [ -n "$TOOLS" ] && [ -s "$TOOLS/.lcsas-sets" ]; then
    ARCHIVE_SETS="$(cat "$TOOLS/.lcsas-sets" 2>/dev/null || true)"
fi
[ -n "$ARCHIVE_SETS" ] || ARCHIVE_SETS="$(meta_sets "$META_ROOT/metadata")"

# A retired backup set (#992, #959) is this archive's too, but its
# metadata is on no later disc and not on the META disc: the disc that
# defines the list names it in metadata/RETIRED_SETS.txt.  ARCHIVE_RETIRED
# holds its lines ("id|label|date|name"), RETIRED_IDS their ids.  The
# META disc's list (or its copy in the tools folder) when it has one,
# with the lines a newer data disc's list adds (take_retired, #1218);
# else the list of the newest data disc (below).  What a data disc gave
# is kept in the tools folder as .lcsas-retired.  A disc burned before
# the file existed has none: nothing is added, as before.
ARCHIVE_RETIRED=""
RETIRED_IDS=""
RETIRED_KNOWN=0
set_retired() {
    ARCHIVE_RETIRED="$1"
    RETIRED_IDS="$(printf '%s\n' "$1" | awk -F'|' '$1 != "" { print $1 }')"
    RETIRED_KNOWN=1
}

# is_retired ID: 0 when ID is a retired set of this archive (#992).
is_retired() {
    case "$NL$RETIRED_IDS$NL" in *"$NL$1$NL"*) return 0 ;; esac
    return 1
}

# add_retired LINES: the retired sets in LINES that are not known yet.
add_retired() {
    _ar_new="$(printf '%s\n' "$1" | while IFS= read -r _ar; do
        is_retired "${_ar%%|*}" || printf '%s\n' "$_ar"
    done)"
    if [ -n "$_ar_new" ]; then
        _ar_new="$ARCHIVE_RETIRED${ARCHIVE_RETIRED:+$NL}$_ar_new"
    fi
    set_retired "${_ar_new:-$ARCHIVE_RETIRED}"
}
if [ -f "$META_ROOT/metadata/RETIRED_SETS.txt" ]; then
    set_retired "$(retired_lines "$META_ROOT/metadata/RETIRED_SETS.txt")"
fi
if [ -n "$TOOLS" ] && [ -f "$TOOLS/.lcsas-retired" ]; then
    add_retired "$(retired_lines "$TOOLS/.lcsas-retired")"
fi

# in_archive ID: 0 when ID is one of ARCHIVE_SETS, or a retired set.
in_archive() {
    case "$NL$ARCHIVE_SETS$NL$RETIRED_IDS$NL" in *"$NL$1$NL"*) return 0 ;; esac
    return 1
}

# disc_all_retired DIR: 0 when the data disc at DIR holds backup sets
# and every one of them is retired (#992).
disc_all_retired() {
    [ -n "$RETIRED_IDS" ] || return 1
    _dr_any=0
    for _dr in "$1/metadata"/*; do
        [ -d "$_dr/keys" ] || continue
        _dr_any=1
        is_retired "${_dr##*/}" || return 1
    done
    [ "$_dr_any" = 1 ]
}

# say_retired ID: #959's sentence for the retired set ID (once a run):
# when it is chosen, or a disc that holds only retired sets is in reach.
RETIRED_SAID=""
say_retired() {
    case "$NL$RETIRED_SAID$NL" in *"$NL$1$NL"*) return 0 ;; esac
    _sy_line="$(printf '%s\n' "$ARCHIVE_RETIRED" \
                | awk -F'|' -v id="$1" '$1 == id { print; exit }')"
    [ -n "$_sy_line" ] || return 0
    RETIRED_SAID="$RETIRED_SAID$NL$1"
    _sy_rest="${_sy_line#*|}"
    _sy_lab="${_sy_rest%%|*}"
    _sy_rest="${_sy_rest#*|}"
    _sy_date="${_sy_rest%%|*}"
    _sy_name="${_sy_rest#*|}"
    # The name is text off a disc: printed as data with %s (#606).
    printf '\nA retired backup set:\n' >&2
    if [ -z "$_sy_lab" ] || [ "$_sy_lab" = - ]; then
        # "-": its discs are all out of service, or it was never burned
        # (#1217).  One may still be in the drive now, so say to use it.
        printf '  %s: retired.  The archive lists no disc in service for it.\n' \
               "$_sy_name" >&2
        printf '  If you have discs of it, use the highest-numbered one you have\n' >&2
        printf '  as the newest data disc.\n' >&2
    else
        printf '  %s: retired after %s.  Its backups are on the discs\n' \
               "$_sy_name" "$_sy_date" >&2
        # The one label of RETIRED_SETS.txt may be a disc kept at another
        # location (#1019): the estate card lists each location's (#1010).
        printf '  up to %s.  To restore it,\n' "$_sy_lab" >&2
        printf '  use %s as the newest data disc, or, if you do not\n' "$_sy_lab" >&2
        printf '  have it, the highest-numbered data disc you have that is listed for\n' >&2
        printf '  it on the estate card.\n' >&2
    fi
}

# say_retired_disc DIR: say_retired for each set on the disc at DIR.
say_retired_disc() {
    for _sd in "$1/metadata"/*; do
        [ -d "$_sd/keys" ] || continue
        say_retired "${_sd##*/}"
    done
}

# disc_retires_ours DIR: 0 when the retired-set list of the data disc at
# DIR names one of ARCHIVE_SETS (#1218): with an old META disc whose sets
# were all retired since, a newer data disc shares none with it, but
# says that they were this archive's.
disc_retires_ours() {
    [ -f "$1/metadata/RETIRED_SETS.txt" ] || return 1
    while IFS= read -r _dn; do
        case "$NL$ARCHIVE_SETS$NL" in *"$NL${_dn%%|*}$NL"*) return 0 ;; esac
    done <<EOF
$(retired_lines "$1/metadata/RETIRED_SETS.txt")
EOF
    return 1
}

# disc_foreign DIR: 0 when the data disc at DIR holds backup sets and
# none of them is this archive's (a retired set is, #992), nor does its
# own retired-set list name one that is.
disc_foreign() {
    [ -n "$ARCHIVE_SETS" ] || return 1
    _df_any=0
    for _df in "$1/metadata"/*; do
        [ -d "$_df/keys" ] || continue
        _df_any=1
        if in_archive "${_df##*/}"; then return 1; fi
    done
    [ "$_df_any" = 1 ] || return 1
    ! disc_retires_ours "$1"
}

# foreign_discs: the folders under the mount directories that hold a
# disc of another archive, one a line.
foreign_discs() {
    while IFS= read -r _fd_mnt; do
        if [ -z "$_fd_mnt" ] || [ ! -d "$_fd_mnt/metadata" ]; then continue; fi
        is_meta_mount "$_fd_mnt" && continue
        is_meta_root "$_fd_mnt" && continue
        if disc_foreign "$_fd_mnt"; then printf '%s\n' "$_fd_mnt"; fi
    done <<EOF
$(each_mount_dir)
EOF
    return 0
}

# retired_discs: the folders under the mount directories that hold a
# data disc whose sets are all retired (#992), one a line.
retired_discs() {
    [ -n "$RETIRED_IDS" ] || return 0
    while IFS= read -r _rd_mnt; do
        if [ -z "$_rd_mnt" ] || [ ! -d "$_rd_mnt/metadata" ]; then continue; fi
        is_meta_mount "$_rd_mnt" && continue
        is_meta_root "$_rd_mnt" && continue
        if disc_all_retired "$_rd_mnt"; then printf '%s\n' "$_rd_mnt"; fi
    done <<EOF
$(each_mount_dir)
EOF
    return 0
}

# say_foreign DIR: say that the disc at DIR is not this archive's (once
# a run for each disc, unless ALWAYS is given as $2).
FOREIGN_SAID=""
say_foreign() {
    case "$NL$FOREIGN_SAID$NL" in
        *"$NL$1$NL"*) [ "${2:-}" = always ] || return 0 ;;
    esac
    FOREIGN_SAID="$FOREIGN_SAID$NL$1"
    _sf_lab="$(disc_label "$1")"
    printf 'The disc labelled %s belongs to a\n' "${_sf_lab:-(no label, at $1)}" >&2
    printf 'different LCSAS archive (it has none of this archive'"'"'s backup\n' >&2
    printf 'sets).  Take it out and insert a disc of this archive.\n' >&2
    printf 'Or this META disc was made for another archive: use the META disc\n' >&2
    printf 'that was kept with these discs.\n' >&2
}

# disc_copies: every folder under the mount directories (each one itself,
# and its children) that holds a metadata/ folder, one "KEY<TAB>DIR" line
# each, best first.  A data disc ranks by its label's year, then number,
# then by its catalog.db's mtime (C2); a META disc found there ranks
# below every data disc.  Ties keep the scan order.  The meta disc this
# script came from is left out while it is in the drive, and so is a
# disc of another archive (#952).
disc_copies() {
    _disc_copies_scan | sort -r
}
_disc_copies_scan() {
    _dc_i=0
    while IFS= read -r _dc_mnt; do
        if [ -z "$_dc_mnt" ] || [ ! -d "$_dc_mnt/metadata" ]; then continue; fi
        is_meta_mount "$_dc_mnt" && continue
        _dc_i=$((_dc_i + 1))
        if is_meta_root "$_dc_mnt"; then
            _dc_key="1$(label_key '')000000000000"
        elif disc_foreign "$_dc_mnt"; then
            continue
        else
            _dc_key="2$(label_key "$(disc_label "$_dc_mnt")")"
            _dc_key="$_dc_key$(printf '%012d' "$(file_mtime "$_dc_mnt/catalog.db")")"
        fi
        printf '%s%06d%s%s\n' "$_dc_key" $((999999 - _dc_i)) "$TAB" "$_dc_mnt"
    done <<EOF
$(each_mount_dir)
EOF
    return 0
}

# data_discs: the data discs among disc_copies, newest first.
data_discs() {
    disc_copies | awk '/^2/'
}

# merge_set_metadata SET_DIR [LABEL]: make <tools>/metadata/<id>/ match
# the set's copy at SET_DIR (C2): its index/ and snapshots/ replace the
# older ones and its keys/ are added, so a resumed run, or the next set,
# with that disc out of the drive sees the same snapshots.  LABEL is the
# data disc SET_DIR is on; it is kept in <tools>/metadata/.from/<id> so
# discovery ranks the copy like that disc, and a copy from a newer disc
# is never replaced by one from an older disc (or from no disc).
# The new copy is built beside the old one (.<id>.new) and swapped in only
# when every file was copied: a scratched disc, a full disk or a disc
# taken out part-way leaves the old copy as it was, and untagged.
# 0 when the tools copy now holds what SET_DIR holds (copied, or it IS
# that copy); 1 when it was left alone or the copy failed.
merge_set_metadata() {
    _ms_id="${1##*/}"
    _ms_dst="$TOOLS/metadata/$_ms_id"
    _ms_tag="$TOOLS/metadata/.from/$_ms_id"
    _ms_new="$TOOLS/metadata/.$_ms_id.new"
    _ms_old="$TOOLS/metadata/.$_ms_id.old"
    [ "$(cd "$1" && pwd -P)" != "$(cd "$_ms_dst" 2>/dev/null && pwd -P)" ] || return 0
    if [ -f "$_ms_tag" ] && [ -d "$_ms_dst/index" ]; then
        [ -n "${2:-}" ] || return 1
        key_newer "$(label_key "$2")" "$(label_key "$(clean_text < "$_ms_tag")")" || return 1
    fi
    rm_tree "$_ms_new" "$_ms_old" || true
    _ms_ok=1
    mkdir -p "$_ms_new/keys" "$TOOLS/metadata/.from" || _ms_ok=0
    # Everything the copy has but its index/ and snapshots/, then the
    # disc's index/, snapshots/ and top-level files, and its keys/ added.
    # A run that does not relocate has no copy yet: it starts from the
    # META copy's (keys are named by their content, so a key only the
    # META copy holds is kept).
    _ms_base="$_ms_dst"
    [ -d "$_ms_base" ] || _ms_base="$META_ROOT/metadata/$_ms_id"
    for _ms_e in "$_ms_base"/*; do
        [ -e "$_ms_e" ] || continue
        case "${_ms_e##*/}" in index|snapshots) continue ;; esac
        cp -R "$_ms_e" "$_ms_new/" 2>/dev/null || _ms_ok=0
    done
    # A META copy run where it is can hold the modes of the disc it was
    # copied from (cp -R keeps them): its key and config files, copied
    # read-only, would refuse the disc's files of the same name (#1163).
    make_writable "$_ms_new"
    for _ms_e in index snapshots; do
        if [ -d "$1/$_ms_e" ]; then cp -R "$1/$_ms_e" "$_ms_new/" 2>/dev/null || _ms_ok=0; fi
    done
    cp -R "$1/keys/." "$_ms_new/keys/" 2>/dev/null || _ms_ok=0
    for _ms_e in "$1"/*; do
        if [ -f "$_ms_e" ]; then cp -p "$_ms_e" "$_ms_new/" 2>/dev/null || _ms_ok=0; fi
    done
    # #1317: the marker's left_off lines speak for the list of backups
    # they came with.  A disc with no marker of its own leaves the
    # copy's marker in place: the lines go, since the list is now the
    # disc's.
    if [ ! -f "$1/LCSAS_BACKUP_SET.txt" ] && [ -f "$_ms_new/LCSAS_BACKUP_SET.txt" ]; then
        if sed '/^left_off/d' "$_ms_new/LCSAS_BACKUP_SET.txt" \
               > "$_ms_new/.marker.new" 2>/dev/null; then
            mv -f "$_ms_new/.marker.new" "$_ms_new/LCSAS_BACKUP_SET.txt" 2>/dev/null \
                || _ms_ok=0
        else
            rm -f "$_ms_new/.marker.new"
            _ms_ok=0
        fi
    fi
    if [ "$_ms_ok" = 1 ]; then
        make_writable "$_ms_new"
        if [ -e "$_ms_dst" ]; then mv "$_ms_dst" "$_ms_old"; fi
        mv "$_ms_new" "$_ms_dst"
        rm_tree "$_ms_old" || true
        if [ -n "${2:-}" ]; then
            printf '%s\n' "$2" > "$_ms_tag"
        else
            rm -f "$_ms_tag"
        fi
        return 0
    fi
    rm_tree "$_ms_new" || true
    printf '[lcsas-restore] could not copy all of the backup set %s from %s;\n' \
           "$(set_label "$1")" "${2:-$1}" >&2
    printf '                the copy in %s stays as it was.\n' "$_ms_dst" >&2
    return 1
}

# ── The restore folder named with --restore-folder (#966) ─────────
#
# It is checked before any question: a folder that cannot be made or
# written to failed only after the password (the marker, then tier 1),
# and the resume command it printed failed the same way.
# folder_problem DIR: why the restore cannot write into the folder DIR
# (#966), in words, or nothing when it can: DIR, or the nearest folder
# above it that exists, must be a folder this user can write in.  A
# folder on the META disc (a relative --restore-folder given while
# working in the disc's folder) is said as such.
folder_problem() {
    _fp="$1"
    while [ ! -e "$_fp" ] && [ ! -L "$_fp" ] && [ "$_fp" != / ]; do
        _fp="$(dirname "$_fp")"
    done
    if [ ! -d "$_fp" ]; then
        printf '%s is a file, not a folder' "$_fp"
    elif [ ! -w "$_fp" ] || [ ! -x "$_fp" ]; then
        if [ -n "${LCSAS_RELOCATED:-}" ] && path_inside "$_fp" "$LCSAS_RELOCATED"; then
            printf 'it is on the META disc, which cannot be written to'
        elif path_inside "$_fp" "$META_ROOT"; then
            printf 'it is on the META disc, which cannot be written to'
        else
            printf 'this computer does not let you write in %s' "$_fp"
        fi
    fi
    return 0
}
if [ -n "$RESTORE_FOLDER" ] && [ "$LIST_SNAPSHOTS" != 1 ]; then
    _fp_why="$(folder_problem "$RESTORE_FOLDER")"
    if [ -n "$_fp_why" ]; then
        printf 'restore.sh: cannot restore into %s:\n' "$RESTORE_FOLDER" >&2
        printf '    %s.\n' "$_fp_why" >&2
        printf 'Name another folder with --restore-folder, for example ~/restored.\n' >&2
        exit 2
    fi
    unset _fp_why
fi

# ── Step 0: the newest data disc (#605, C2, C7, rc14 Q7a, Q10) ────
#
# Each disc holds every backup set's keys, index and snapshots as they
# were when it was made, and the restore reads them once, at the start.
# On a one-drive computer only the META disc is in at the start, and its
# copy can be older than the newest data disc (a set added later is not
# in it at all), so "latest" meant the META disc's latest.  A data disc
# already in may be an older one too.  So, before the backup set menu,
# the script asks for the highest-numbered data disc (owner, rc14 Q7a):
# - run off the META disc with no labelled data disc in yet: put it in
#   (below); one in with no label is said at the first ENTER;
# - with a labelled data disc in: its label is shown, ENTER keeps it, a
#   higher one put in is taken (highest_disc_question);
# - not run off the META disc, with a data disc in that has no label:
#   said, and the highest-numbered data disc asked for (the same
#   question).
# Owner, 2026-12-14 (#1229): a data disc in with no label was not asked
# about, and the restore went on with the copies on the META disc.
# Only when someone can answer: on a terminal (see is_interactive),
# never for a pipe or a script; LCSAS_NEWEST_DISC_PROMPT=0 skips it, and
# so do the next set's run and a resumed one (they set it).  POSIX sh
# cannot wait with a timeout, so the reader presses ENTER once the disc
# is in.
#
# #1313: an archive can keep its discs at two locations, and label
# numbers run across both.  A disc lists only the backups its own
# location's discs hold in full, so the highest-numbered disc can be one
# of a location that is behind: it lists an older backup than the other
# location's highest-numbered disc, or none.  Both questions say so in
# one sentence, and point at RESTORE.txt; a disc that lists no backup of
# the chosen set is asked about after the set menu (below).
#
# "Run off the META disc": relocated off it (META_DISC), or run where it
# is from a copy of it that can be written to, such as a USB stick or a
# folder (LCSAS_NO_RELOCATE=1), whose drive is free for the data discs.
# restore.bat does the same (#627 item 6); up to rc9 restore.sh needed
# META_DISC.  Not from the META disc itself without relocating: that
# disc cannot come out of the drive while the script runs from it.  The
# question with a data disc in does not need that: the data disc is in
# another drive, and can be changed there.
META_HERE=0
if [ -n "${META_DISC:-}" ]; then
    META_HERE=1
elif is_meta_root "$META_ROOT" && [ -w "$META_ROOT" ]; then
    META_HERE=1
fi
newest_disc_wanted() {
    [ "${LCSAS_NEWEST_DISC_PROMPT:-1}" != 0 ] || return 1
    [ "$META_HERE" = 1 ] || return 1
    is_interactive || return 1
    # No LABELLED data disc in (#1229 review): a folder with metadata/
    # and no label must not cost the reader the box's take-the-META-
    # disc-out steps.
    top_disc
    [ -z "$TOP_LABEL" ]
}
# a_tier_is_here (#1171): 0 when a restore program here may read a data
# disc: tier 1's, tier 2's, a stock restic or rustic (tier 2b), or
# python_reader.py with a Python (tier 3).  By what is there only, never
# run (the no-recovery-binary guard below learns whether a Python runs),
# so it may say yes where the guard then stops, never the other way
# round.  Tier 2 counts here even when its set's folder has no pack list
# yet: the newest data disc brings one.  The files are the guard's; keep
# the two in step.  With --list-snapshots only tier 1 and tier 3 count:
# only they list (the list step below), so with tier 2 or 2b alone a
# disc swap would end at "No reader here can list them" (#1276).
a_tier_is_here() {
    _at_bin="$RECOVERY/bin/$TARGET"
    if [ -z "$OLD_ARM" ]; then
        [ -x "$_at_bin/lcsas-restore" ] && return 0
        if [ "$LIST_SNAPSHOTS" != 1 ] && [ -x "$_at_bin/rustic-static" ]; then
            return 0
        fi
    fi
    if [ "$LIST_SNAPSHOTS" != 1 ]; then
        if [ -x "$_at_bin/restic" ] || [ -x "$_at_bin/restic.exe" ] \
           || command -v restic >/dev/null 2>&1 \
           || command -v rustic >/dev/null 2>&1; then
            return 0
        fi
    fi
    [ "${LCSAS_ALLOW_PYTHON_TIER:-1}" = 1 ] || return 1
    find_reader_script >/dev/null || return 1
    if [ -z "$OLD_ARM" ]; then
        if [ -x "$_at_bin/python/bin/python3" ] || [ -x "$_at_bin/python/python.exe" ] \
           || [ -x "$_at_bin/python/bin/python" ]; then
            return 0
        fi
    fi
    command -v python3 >/dev/null 2>&1 || command -v python >/dev/null 2>&1
}
# top_disc: TOP_LABEL, the label of the newest data disc in now, and
# TOP_DIR, where it is; TOP_LABEL is empty with no data disc in, or none
# with a label.
top_disc() {
    _tl_top="$(data_discs | sed -n 1p)"
    TOP_DIR="${_tl_top#*"$TAB"}"
    TOP_LABEL=""
    [ -z "$_tl_top" ] || TOP_LABEL="$(disc_label "$TOP_DIR")"
}
# mount_hint [INDENT]: how a disc that is in the drive comes to be open,
# on this kind of computer (#1227: a Mac was told to mount /dev/sr0,
# which it does not have).
mount_hint() {
    if [ "$OS" = Darwin ]; then
        printf '%sOn a Mac the disc opens by itself: wait until it shows in Finder\n' "${1:-}"
        printf '%s(it is a folder under /Volumes).\n' "${1:-}"
    else
        printf '%sIf the disc does not open by itself, mount it:\n' "${1:-}"
        printf '%s    sudo mount /dev/sr0 /mnt\n' "${1:-}"
    fi
}
# META_DEV: the device the META disc is mounted from, while it is in;
# META_IMAGE: 1 when that is an image file (a loop device), which is in
# no drive (#1303: the box then said to take it out with
# "eject /dev/sr0", which took the DATA disc out).
META_DEV=""
META_IMAGE=0
if meta_disc_is_live; then
    META_DEV="$(target_mount_col "$META_DISC" SOURCE)"
    case "$META_DEV" in /dev/loop*) META_IMAGE=1 ;; esac
fi
# say_eject: how to take the META disc out.  A drive is named only when
# the META disc is in it.  A Mac ejects by the folder, so that is right
# for a disc and an image alike.
say_eject() {
    if [ "$OS" = Darwin ]; then
        printf '  To take the META disc out, eject it in Finder, or type this in\n' >&2
        printf '  another terminal window:\n' >&2
        printf '      diskutil eject %s\n' "$(sh_word "$META_DISC")" >&2
        return 0
    fi
    case "$META_DEV" in
        /dev/sr[0-9]*|/dev/scd[0-9]*|/dev/cdrom*|/dev/dvd*)
            printf "  To take the META disc out, eject it: use your file manager's Eject,\n" >&2
            printf '  or type  sudo eject %s  in another terminal.\n' "$META_DEV" >&2 ;;
        *)
            printf "  To take the META disc out, use your file manager's Eject.\n" >&2 ;;
    esac
}
# say_no_data_disc [META]: why no labelled data disc was found just now.
# With META, the question that asks to take the META disc out: there a
# META disc still in is said.
say_no_data_disc() {
    _sn_top="$(data_discs | sed -n 1p)"
    if [ -n "$_sn_top" ]; then
        printf 'The disc at %s has no label in a VOLUME_INFO.txt, so\n' "${_sn_top#*"$TAB"}" >&2
        printf 'it is not an LCSAS data disc.  Put in a data disc.\n' >&2
    elif [ -n "$(foreign_discs)" ]; then
        # #952: a disc of another archive is refused.
        say_foreign "$(foreign_discs | sed -n 1p)" always
    elif [ "${1:-}" = meta ] && [ "$META_IMAGE" = 0 ] && meta_disc_is_live; then
        printf 'The META disc is still in the drive (%s).\n' "$META_DISC" >&2
        printf 'Take it out first, then put in the highest-numbered data disc.\n' >&2
    else
        printf 'No data disc found yet in %s.\n' "$LCSAS_MOUNT_DIRS_EFFECTIVE" >&2
        mount_hint >&2
    fi
}
# highest_disc_wanted: the question with a data disc in (rc14 Q10),
# with a label or without one (owner, 2026-12-14).
highest_disc_wanted() {
    [ "${LCSAS_NEWEST_DISC_PROMPT:-1}" != 0 ] || return 1
    is_interactive || return 1
    [ -n "$(data_discs)" ]
}
# highest_disc_question: a data disc is in (rc14 Q10).  Its label is
# shown, and ENTER with it still in keeps it.  One with no label is said
# to have none, and the highest-numbered data disc is asked for (owner,
# 2026-12-14).  A disc put in that is not lower-numbered than every disc
# shown so far is taken.  A
# lower-numbered one is said, and the question is asked again about it
# (ENTER then keeps it).  No labelled data disc in at an ENTER: said,
# and asked for again.  The third ENTER goes on with the disc that is
# in (with none, the copies on the META disc).  Q quits.  The end of
# the input counts as ENTER, as at the older-disc question below.
highest_disc_question() {
    top_disc
    _hd_lab="$TOP_LABEL"
    _hd_high="$_hd_lab"
    _hd_n=0
    _hd_eof=0
    # Said once, before the question (#1313): see the box below.
    printf '\n' >&2
    printf "With discs from two locations, the other location's highest-numbered\n" >&2
    printf 'disc may list a newer backup: see "WHICH DISC DO I START WITH?" in\n' >&2
    printf 'RESTORE.txt.\n' >&2
    if [ -z "$_hd_lab" ]; then
        printf '\n' >&2
        say_no_data_disc
    fi
    while :; do
        if [ -n "$_hd_lab" ]; then
            printf '\nThe disc in the drive is %s.\n' "$_hd_lab" >&2
            printf 'Use the highest-numbered disc you have: it knows every backup set.\n' >&2
            printf 'If %s is the highest, press ENTER.\n' "$_hd_lab" >&2
            printf 'Otherwise put in the higher one, then press ENTER. ' >&2
        else
            # A blank line first, as restore.bat's :newest_in_ask.
            printf '\nPut in the highest-numbered data disc you have, then press ENTER. ' >&2
        fi
        _hd_ans=""
        if [ "$_hd_eof" = 1 ] || ! IFS= read -r _hd_ans; then
            printf '\n' >&2
            _hd_ans=""
            _hd_eof=1
        fi
        case "$_hd_ans" in
            q|Q)
                printf 'Stopped at your request.\n' >&2
                exit "$EXIT_USER_ABORT" ;;
        esac
        _hd_n=$((_hd_n + 1))
        top_disc
        _hd_now="$TOP_LABEL"
        if [ -z "$_hd_now" ]; then
            if [ "$_hd_n" -ge 3 ]; then
                printf 'No data disc after three tries: the restore goes on with the\n' >&2
                printf 'copies on the META disc, and asks for the discs it needs.\n' >&2
                # #1317: as S at the newest data disc question does.
                use_meta_copies
                say_meta_caveat
                return 0
            fi
            say_no_data_disc
            _hd_lab=""
            continue
        fi
        [ "$_hd_now" != "$_hd_lab" ] || return 0
        if ! key_newer "$(label_key "$_hd_high")" "$(label_key "$_hd_now")"; then
            printf 'Found the data disc labelled %s\n' "$_hd_now" >&2
            printf '  (at %s).\n' "$TOP_DIR" >&2
            return 0
        fi
        if [ "$_hd_n" -ge 3 ]; then
            printf 'Going on with the disc labelled %s.\n' "$_hd_now" >&2
            return 0
        fi
        printf '%s is lower-numbered than %s.\n' "$_hd_now" "$_hd_high" >&2
        _hd_lab="$_hd_now"
    done
}
# say_disc_taken LABEL (#1053): a data disc put into an empty drive at
# the question for the newest (highest-numbered) one is taken: the disc
# cannot know whether higher-numbered discs exist, nor can the script.
# Said once, under its label, so a person who put in an older disc knows
# what that means and how to start again.  (A disc already in was named
# in the question, "If ... is the highest, press ENTER": not said then.)
# #1317: not when the person was sent to this disc.  A correct estate
# card says "Start with the highest-numbered disc kept at A" while B's
# discs, which are behind, carry the higher numbers; and this script
# sends them to the other location's disc when a disc leaves out newer
# backups (say_left_off).  The lines contradicted both.
say_disc_taken() {
    printf '  A backup set added after %s was made may be\n' "$1" >&2
    printf '  missing: if you have a disc numbered higher than that one, quit\n' >&2
    printf '  (Q then ENTER) and start again with that disc in, unless the estate\n' >&2
    printf "  card or this restore told you to start with another location's disc.\n" >&2
}
# use_meta_copies (#1317): S at the question for the newest data disc
# means "use the copies on the META disc".  In a run again, the tools
# folder still held each set's copy as read from a data disc (tagged in
# metadata/.from/), and that copy went on being used: the line was not
# true, and a set whose disc lists no backup (#1313) could not be
# restored from the META disc's list at all.  Each such copy is now made
# again from the META disc, whole, as the relocation makes it, and its
# tag goes.  A set the META disc does not hold keeps its copy: there is
# no other.  With the META disc out of the drive nothing can be read
# from it: the copies stay, and that is said (UM_OUT: the label of the
# data disc they were read from, for say_meta_caveat).
UM_OUT=""
use_meta_copies() {
    UM_OUT=""
    if [ -z "$TOOLS" ] || [ ! -d "$TOOLS/metadata/.from" ]; then return 0; fi
    _um_out=""
    for _um_tag in "$TOOLS/metadata/.from"/*; do
        [ -f "$_um_tag" ] || continue
        _um_id="${_um_tag##*/}"
        _um_dst="$TOOLS/metadata/$_um_id"
        _um_src=""
        # The disc itself while it is in its drive (once it is out, its
        # mount folder may show a data disc), else the copy this run
        # was started from, when that is not the tools folder's own.
        for _um_c in "${META_DISC:-}" "$META_ROOT"; do
            [ -n "$_um_c" ] || continue
            if [ "$_um_c" = "${META_DISC:-}" ] && ! meta_disc_is_live; then continue; fi
            _um_c="$_um_c/metadata/$_um_id"
            if [ ! -d "$_um_c/keys" ] || [ ! -d "$_um_c/index" ]; then continue; fi
            [ "$(cd "$_um_c" && pwd -P)" != "$(cd "$_um_dst" 2>/dev/null && pwd -P)" ] \
                || continue
            _um_src="$_um_c"
            break
        done
        if [ -n "$_um_src" ]; then
            if copy_tree "$_um_src" "$_um_dst"; then
                rm -f "$_um_tag"
                # The copy the person chose to keep (S at the
                # older-disc question, .kept-sets) is gone with it: the
                # META disc's copy must not outrank every data disc in
                # the runs after this one.
                _um_kept="$TOOLS/metadata/.kept-sets"
                if [ -f "$_um_kept" ]; then
                    if { grep -vxF -- "$_um_id" "$_um_kept" || true; } \
                           > "$_um_kept.new" 2>/dev/null; then
                        mv -f "$_um_kept.new" "$_um_kept" 2>/dev/null \
                            || rm -f "$_um_kept.new"
                    else
                        rm -f "$_um_kept.new"
                    fi
                fi
            fi
        elif [ -n "${META_DISC:-}" ] && ! meta_disc_is_live; then
            _um_out="$(clean_text < "$_um_tag")"
        fi
    done
    if [ -n "$_um_out" ]; then
        printf 'The META disc is not in the drive, so the copies read from the\n' >&2
        printf 'data disc labelled %s are used.\n' "$_um_out" >&2
    fi
    UM_OUT="$_um_out"
    unset _um_tag _um_id _um_dst _um_src _um_c _um_out _um_kept
}
# say_meta_caveat (#1317): the ending "the restore goes on with the
# copies on the META disc" is not the person's choice, as S is, and the
# META disc's copy can be older than the list a data disc gave: said,
# with the sentence of the older-disc question's S line.  Not when the
# META disc was out of the drive and the copies read from a data disc
# stayed (use_meta_copies said so).  restore.bat says the same.
say_meta_caveat() {
    [ -z "$UM_OUT" ] || return 0
    printf 'Those copies may lack the latest backups.\n' >&2
    printf "The META disc's copy may name a backup that is on no disc.\n" >&2
}
# With no restore program here (#1171), no data disc can be read: the
# newest one is not asked for, nor the highest one about a data disc in
# (labelled or not), so the reader is not sent to swap discs for
# nothing, and the no-recovery-binary guard below stops the run (exit
# 64).  restore.bat does not ask either (#631, #1274): not for the
# newest disc with neither lcsas-restore.exe nor rustic-static.exe, and
# not about a labelled disc in with no lcsas-restore.exe, as its tier 2
# keeps the disc in.  Nor is the META disc said to be free to come out
# (below): no program will ask for a data disc.
_nd_asked=0
_nd_want=0
if newest_disc_wanted; then
    _nd_want=1
    a_tier_is_here || _nd_want=none
fi
if [ "$_nd_want" = none ]; then
    _nd_asked=none
elif [ "$_nd_want" = 1 ]; then
    _nd_asked=1
    printf '\n========================================================================\n' >&2
    if [ -n "${META_DISC:-}" ] && [ "$META_IMAGE" = 0 ]; then
        cat >&2 <<'EOF'
  Take the META disc out and put in your NEWEST data disc: the
  highest-numbered one you have.  It knows every backup set.  The
  name the computer shows for a disc may be cut short; the full
  label is printed on the disc.
  With discs from two locations, the other location's highest-numbered
  disc may list a newer backup: see "WHICH DISC DO I START WITH?" in
  RESTORE.txt.

EOF
    else
        cat >&2 <<'EOF'
  Put your NEWEST data disc in the drive: the highest-numbered one
  you have.  It knows every backup set.  The name the computer shows
  for a disc may be cut short; the full label is printed on the disc.
  With discs from two locations, the other location's highest-numbered
  disc may list a newer backup: see "WHICH DISC DO I START WITH?" in
  RESTORE.txt.

EOF
    fi
    if [ -n "${META_DISC:-}" ] && [ "$META_IMAGE" = 0 ]; then say_eject; fi
    mount_hint '  ' >&2
    cat >&2 <<'EOF'

  Press ENTER when it is in; S then ENTER to skip (use the copies on
  the META disc); Q then ENTER to quit.
========================================================================
EOF
    while :; do
        printf 'ENTER, S or Q: ' >&2
        _nd_ans=""
        IFS= read -r _nd_ans || _nd_ans=q
        case "$_nd_ans" in
            s|S)
                printf 'Skipped: using the copies on the META disc.\n' >&2
                use_meta_copies
                break ;;
            q|Q)
                printf 'Stopped at your request.\n' >&2
                exit "$EXIT_USER_ABORT" ;;
            '') ;;
            *)
                printf 'Press ENTER once the disc is in, or type S or Q.\n' >&2
                continue ;;
        esac
        top_disc
        _nd_lab="$TOP_LABEL"
        if [ -n "$_nd_lab" ]; then
            printf 'Found the data disc labelled %s\n' "$_nd_lab" >&2
            printf '  (at %s).\n' "$TOP_DIR" >&2
            say_disc_taken "$_nd_lab"
            break
        fi
        say_no_data_disc meta
    done
elif highest_disc_wanted; then
    if a_tier_is_here; then
        highest_disc_question
    else
        _nd_asked=none
    fi
fi

# Relocated off the META disc and not asked for the newest data disc
# (that question says to take the META disc out): say it may come out.
# Said once (#966: it was said twice, one line apart), and only while the
# META disc is in a drive and no data disc is in (#1303: it was said with
# the data disc in the drive already).
if [ "$_nd_asked" = 0 ] && [ "${LCSAS_ANOTHER_PASS:-0}" != 1 ] \
   && [ "$META_IMAGE" = 0 ] && meta_disc_is_live && [ -z "$(data_discs)" ]; then
    printf '[lcsas-restore] when the restore asks for a data disc, you may take\n' >&2
    printf '                the META disc out.\n' >&2
fi

# A META disc with no backup sets (#952): the first data disc accepted
# defines this archive for the rest of the run, the next set's and a
# resumed one too (.lcsas-sets).
if [ -z "$ARCHIVE_SETS" ]; then
    _as_top="$(data_discs | sed -n 1p)"
    if [ -n "$_as_top" ]; then
        ARCHIVE_SETS="$(meta_sets "${_as_top#*"$TAB"}/metadata")"
        if [ -n "$TOOLS" ] && [ -n "$ARCHIVE_SETS" ]; then
            printf '%s\n' "$ARCHIVE_SETS" > "$TOOLS/.lcsas-sets" 2>/dev/null || true
        fi
    fi
    unset _as_top
fi
# No retired-set list on the META disc (#992): the newest data disc's,
# for the rest of the run and the next set's (.lcsas-retired).
if [ "$RETIRED_KNOWN" != 1 ]; then
    _as_top="$(data_discs | sed -n 1p)"
    _as_top="${_as_top#*"$TAB"}"
    if [ -n "$_as_top" ] && [ -f "$_as_top/metadata/RETIRED_SETS.txt" ]; then
        set_retired "$(retired_lines "$_as_top/metadata/RETIRED_SETS.txt")"
        if [ -n "$TOOLS" ]; then
            printf '%s\n' "$ARCHIVE_RETIRED" > "$TOOLS/.lcsas-retired" 2>/dev/null || true
        fi
    fi
    unset _as_top
fi

# ── A data disc that knows fewer backups than the copy in hand (#952) ─
#
# The newest data disc is the authority for a set's snapshot list, and
# snapshot files are never merged across discs: a backup the owner
# removed (rustic forget) is still on older discs, and a union would
# bring it back as "latest".  But the disc in the drive may be older
# than the copy in hand: the META disc's, or one read from a newer disc.
# Snapshot files are named by their content, so the two lists compare
# by name, with no password.  When the disc's list is a strict subset of
# the copy's, and the disc's copy would be used (the copy is the META
# disc's, or was read from an older disc), the person is asked: it may
# be an older disc, or a newer one from which a backup was removed, or
# one of a location whose discs are behind (#1313: a disc lists only the
# backups its own location's discs hold in full), and the script cannot
# tell which.  No key has two meanings there (#1002):
# ENTER looks again, for a newer disc put in (the same disc still in is
# said, and the question asked again); O uses the disc, and its older
# backup (OLDER_SETS, and <tools>/metadata/.older-sets, so that the
# restore says so before it starts and in its closing banner, in the
# next set's run and a resumed one too); S keeps the copy in hand for
# those sets (KEEP_IDS, and <tools>/metadata/.kept-sets for the next set
# and a resumed run).  With nobody to answer the disc is used, with a
# note, as before; so it is when the input ends.
# Labels are not compared: they are numbered across all locations, so
# the newest disc in one box may rightly be older than the META disc.
KEEP_IDS=""
KEEP_FILE=""
# "ID<TAB>LABEL" lines: the sets whose older backup on the disc LABEL the
# person chose with O.
OLDER_SETS=""
OLDER_FILE=""
if [ -n "$TOOLS" ]; then
    KEEP_FILE="$TOOLS/metadata/.kept-sets"
    if [ -f "$KEEP_FILE" ]; then KEEP_IDS="$(cat "$KEEP_FILE" 2>/dev/null || true)"; fi
    OLDER_FILE="$TOOLS/metadata/.older-sets"
    if [ -f "$OLDER_FILE" ]; then OLDER_SETS="$(cat "$OLDER_FILE" 2>/dev/null || true)"; fi
fi

# older_mark ID: the label of the disc whose older backup of set ID the
# person chose with O (the last such choice), or nothing.
older_mark() {
    printf '%s\n' "$OLDER_SETS" | OM_ID="$1" awk -F "$TAB" '
        $1 == ENVIRON["OM_ID"] { l = $2 }
        END { if (l != "") print l }'
}

# kept ID: 0 when the person chose the copy in hand of set ID.
kept() {
    case "$NL$KEEP_IDS$NL" in *"$NL$1$NL"*) return 0 ;; esac
    return 1
}

# copy_in_hand ID: the copy of set ID that a data disc would replace:
# the tools folder's, else the META disc's.
copy_in_hand() {
    if [ -n "$TOOLS" ] && [ -d "$TOOLS/metadata/$1/snapshots" ]; then
        printf '%s' "$TOOLS/metadata/$1"
    elif [ -d "$META_ROOT/metadata/$1/snapshots" ]; then
        printf '%s' "$META_ROOT/metadata/$1"
    fi
}

# fewer_backups DISC_SET COPY: 0 when every snapshot of DISC_SET is in
# COPY and COPY has more; FB_DISC and FB_COPY are the two counts.
fewer_backups() {
    FB_DISC=0; FB_COPY=0
    [ -d "$1/snapshots" ] || return 1
    for _fb in "$1/snapshots"/*; do
        [ -f "$_fb" ] || continue
        FB_DISC=$((FB_DISC + 1))
        [ -f "$2/snapshots/${_fb##*/}" ] || return 1
    done
    for _fb in "$2/snapshots"/*; do
        if [ -f "$_fb" ]; then FB_COPY=$((FB_COPY + 1)); fi
    done
    [ "$FB_COPY" -gt "$FB_DISC" ]
}

# older_sets DIR LABEL: the sets of the data disc at DIR whose copy on
# it knows fewer backups than the copy in hand, which it would replace:
# one "ID<TAB>DISC COUNT<TAB>COPY COUNT<TAB>WHERE THE COPY CAME FROM"
# line each (an empty last field: the META disc).
older_sets() {
    for _os_set in "$1/metadata"/*; do
        [ -d "$_os_set/keys" ] || continue
        _os_id="${_os_set##*/}"
        kept "$_os_id" && continue
        _os_copy="$(copy_in_hand "$_os_id")"
        [ -n "$_os_copy" ] || continue
        _os_from=""
        if [ -n "$TOOLS" ] && [ "$_os_copy" = "$TOOLS/metadata/$_os_id" ] \
           && [ -f "$TOOLS/metadata/.from/$_os_id" ]; then
            _os_from="$(clean_text < "$TOOLS/metadata/.from/$_os_id")"
            key_newer "$(label_key "$2")" "$(label_key "$_os_from")" || continue
        fi
        fewer_backups "$_os_set" "$_os_copy" || continue
        # #1317: a disc that lists no backup of the set has no older
        # backup to offer with O: the question after the set menu
        # (#1313) asks for another data disc instead.
        [ "$FB_DISC" -gt 0 ] || continue
        printf '%s\t%s\t%s\t%s\n' "$_os_id" "$FB_DISC" "$FB_COPY" "$_os_from"
    done
    return 0
}

# ── A copy read from a disc that left out newer backups (#1317) ────
#
# A disc of a location that is behind says in each set's marker how many
# newer backups its list leaves out (left_off), and the restore then
# tells the person to run it again with the highest-numbered disc kept
# at the other location.  That disc has a LOWER number, and the tools
# folder still holds the set's copy read from the first disc, which
# ranks like that disc: the run again went on with the same list.  So,
# before the older-disc question: when the newest labelled data disc in
# now is another disc than the one a set's copy was read from, that
# copy's marker says newer backups were left off it, and the disc in
# now lists every backup the copy lists and at least one more, the
# copy's tag goes.  The disc's copy then replaces it (below), whatever
# its number.  Only for a disc whose own marker says it leaves out
# nothing, or fewer backups than the copy's does: a disc that is as far
# behind is not the one the person was sent for.
# What the script cannot see without the password is the DATE of a
# backup: the disc's extra backups are taken to be newer ones.  A
# lower-numbered disc of the SAME location usually lists no more than
# the copy and changes nothing; after a prune it can list a backup the
# copy no longer does (VOLUME_INFO.txt sends the reader to such a disc
# when the newest lists none).  When it also lists every backup of the
# copy it is taken, and the note is not said again.  The backup
# restored is then the same one, unless a backup newer than it was
# removed on purpose after that disc was made: a limit of this rule.
# Not in a resumed run (resume.sh sets LCSAS_RESUME=1 whenever the copy
# is the one the stopped run used), and not for a copy the person chose
# to keep (S at the older-disc question).
if [ -n "$TOOLS" ] && [ "${LCSAS_RESUME:-0}" != 1 ] \
   && [ -d "$TOOLS/metadata/.from" ]; then
    top_disc
    for _lo_tag in "$TOOLS/metadata/.from"/*; do
        [ -n "$TOP_LABEL" ] || break
        [ -f "$_lo_tag" ] || continue
        _lo_id="${_lo_tag##*/}"
        kept "$_lo_id" && continue
        _lo_from="$(clean_text < "$_lo_tag")"
        [ "$_lo_from" != "$TOP_LABEL" ] || continue
        left_off "$TOOLS/metadata/$_lo_id"
        [ -n "$LEFT_OFF_N" ] || continue
        _lo_n="$LEFT_OFF_N"
        if [ ! -d "$TOP_DIR/metadata/$_lo_id/keys" ] \
           || [ ! -d "$TOP_DIR/metadata/$_lo_id/index" ]; then
            continue
        fi
        fewer_backups "$TOOLS/metadata/$_lo_id" "$TOP_DIR/metadata/$_lo_id" || continue
        left_off "$TOP_DIR/metadata/$_lo_id"
        if [ -n "$LEFT_OFF_N" ] && [ "$LEFT_OFF_N" -ge "$_lo_n" ]; then continue; fi
        rm -f "$_lo_tag"
        printf "\nThe list of backups of '%s' read from the disc labelled\n" \
               "$(set_label "$TOP_DIR/metadata/$_lo_id")" >&2
        printf '%s left out newer backups.  The disc labelled\n' "$_lo_from" >&2
        printf '%s lists more, and its list is used.\n' "$TOP_LABEL" >&2
    done
    unset _lo_tag _lo_id _lo_from _lo_n
fi

if [ "${LCSAS_RESUME:-0}" != 1 ]; then
    while :; do
        _od_top="$(data_discs | sed -n 1p)"
        [ -n "$_od_top" ] || break
        _od_dir="${_od_top#*"$TAB"}"
        _od_lab="$(disc_label "$_od_dir")"
        # A data disc with no label: its copy is not used (it ranks below
        # the META disc's, below), so nothing to ask (#1229 review), as
        # restore.bat's :older_check, which needs NEWEST_ROOT.
        [ -n "$_od_lab" ] || break
        _od_list="$(older_sets "$_od_dir" "$_od_lab")"
        [ -n "$_od_list" ] || break
        printf '\n' >&2
        # _od_use: what S keeps, in the words of the lines above it.
        _od_use=""
        _od_meta=0
        while IFS="$TAB" read -r _od_id _od_n _od_m _od_from; do
            [ -n "$_od_id" ] || continue
            _od_b=backups
            [ "$_od_n" != 1 ] || _od_b=backup
            if [ -n "$_od_from" ]; then
                _od_where="the copy read from the disc labelled $_od_from"
            else
                _od_where="the copy from the META disc"
                _od_meta=1
            fi
            case "$_od_use" in
                ''|"$_od_where") _od_use="$_od_where" ;;
                *) _od_use="the copies named above" ;;
            esac
            printf "This disc carries %s %s of '%s'; %s knows %s.\n" \
                   "$_od_n" "$_od_b" "$(set_label "$_od_dir/metadata/$_od_id")" \
                   "$_od_where" "$_od_m" >&2
        done <<ODEOF
$_od_list
ODEOF
        printf 'It may be an older disc, or a newer one from which a backup was removed.\n' >&2
        # #1313: or a disc of a location whose discs are behind.
        printf "Or the backups it lacks are only on another location's discs.\n" >&2
        if ! is_interactive; then
            printf 'Nobody is here to answer, so this disc (%s) is used.\n' "${_od_lab:-$_od_dir}" >&2
            break
        fi
        # Asked until an answer settles it: _od_go is "look" (another
        # disc is in: look at it) or "on" (go on with the restore).
        # #1029 item 7, as restore.bat: the third empty answer in a row
        # with this disc still in uses its OLDER backup, as O does, and
        # says so; with no data disc in, the fifth goes on with the copy
        # in hand.  restore.bat cannot tell an empty answer from the end
        # of its input, so it needs that bound, and restore.sh now keeps
        # it too: the end of the input counts as empty answers, so the
        # two scripts end the same way whether ENTER is pressed or the
        # input has ended.
        _od_go=""
        _od_same=0
        _od_none=0
        _od_eof=0
        while [ -z "$_od_go" ]; do
            # #1317: the newer backup may be on a lower-numbered disc,
            # one kept at another location.
            printf '\nIf you have a newer data disc, or the highest-numbered disc kept at\n' >&2
            printf 'another location, put it in now.\n' >&2
            printf 'ENTER: I put in another disc: look again.\n' >&2
            printf 'O then ENTER: I have neither: restore the OLDER backup on this one.\n' >&2
            # S keeps the copy in hand, which is not always the META
            # disc's: the line says which, as the lines above do.
            printf 'S then ENTER: use %s.\n' "$_od_use" >&2
            if [ "$_od_meta" = 1 ]; then
                # Owner 2026-12-14 (#1229): a META disc made before #1176
                # knows backups made after the newest data disc, whose
                # files may be on no disc; and a backup that added no
                # files is on the META disc and on no data disc.  Said
                # whenever a copy S keeps is the META disc's.
                printf "  The META disc's copy may name a backup that is on no disc.\n" >&2
            fi
            printf 'Q then ENTER: quit.\n' >&2
            printf 'ENTER, O, S or Q: ' >&2
            _od_ans=""
            if [ "$_od_eof" = 1 ] || ! IFS= read -r _od_ans; then
                # The input ended: an empty answer, as restore.bat reads
                # it (see above).
                printf '\n' >&2
                _od_ans=""
                _od_eof=1
            fi
            _od_now="$(data_discs | sed -n 1p)"
            case "$_od_ans" in
                ''|o|O)
                    if [ -z "$_od_now" ]; then
                        if [ -z "$_od_ans" ]; then
                            _od_same=0
                            _od_none=$((_od_none + 1))
                        fi
                        if [ "$_od_none" -ge 5 ]; then
                            printf 'No data disc after five tries: the restore goes on with %s,\n' "$_od_use" >&2
                            printf 'and asks for the discs it needs.\n' >&2
                            _od_go=on
                        else
                            printf 'No data disc found now in %s.\n' "$LCSAS_MOUNT_DIRS_EFFECTIVE" >&2
                            printf 'Put a data disc in, then press ENTER.\n' >&2
                        fi
                    elif [ "$_od_now" != "$_od_top" ]; then
                        # Another disc is in: it is looked at, whatever
                        # was typed (O was about the disc before it).
                        _od_go=look
                    elif [ -z "$_od_ans" ] && [ "$_od_same" -lt 2 ]; then
                        _od_none=0
                        _od_same=$((_od_same + 1))
                        printf 'No newer data disc found: this is still the disc labelled %s.\n' \
                               "${_od_lab:-$_od_dir}" >&2
                    else
                        if [ -z "$_od_ans" ]; then
                            # The third ENTER in a row: as O (see above).
                            printf 'No other disc after three tries, so the OLDER backup on this disc\n' >&2
                            printf '(%s) is used.\n' "${_od_lab:-$_od_dir}" >&2
                        fi
                        while IFS="$TAB" read -r _od_id _od_rest; do
                            [ -n "$_od_id" ] || continue
                            OLDER_SETS="$OLDER_SETS${OLDER_SETS:+$NL}$_od_id$TAB${_od_lab:-$_od_dir}"
                        done <<ODEOF
$_od_list
ODEOF
                        if [ -n "$OLDER_FILE" ]; then
                            mkdir -p "$TOOLS/metadata" 2>/dev/null || true
                            printf '%s\n' "$OLDER_SETS" > "$OLDER_FILE" 2>/dev/null || true
                        fi
                        _od_go=on
                    fi ;;
                s|S)
                    while IFS="$TAB" read -r _od_id _od_rest; do
                        [ -n "$_od_id" ] || continue
                        KEEP_IDS="$KEEP_IDS${KEEP_IDS:+$NL}$_od_id"
                    done <<ODEOF
$_od_list
ODEOF
                    if [ -n "$KEEP_FILE" ]; then
                        mkdir -p "$TOOLS/metadata" 2>/dev/null || true
                        printf '%s\n' "$KEEP_IDS" > "$KEEP_FILE" 2>/dev/null || true
                    fi
                    printf 'Using that copy: the restore asks for the discs it needs.\n' >&2
                    _od_go=on ;;
                q|Q)
                    printf 'Stopped at your request.\n' >&2
                    exit "$EXIT_USER_ABORT" ;;
                *)
                    _od_same=0
                    printf 'Press ENTER, or type O, S or Q, then ENTER.\n' >&2 ;;
            esac
        done
        [ "$_od_go" = look ] || break
    done
    unset _od_top _od_dir _od_lab _od_list _od_ans _od_go _od_now _od_use _od_meta
fi

# The newest data disc mounted now refreshes the tools folder's copy of
# every set it holds (C2): its snapshots/ and index/ replace the META
# disc's, keys/ are added, and sets it does not hold keep the META
# disc's copy.  Only on the single-drive journey (run off a META disc,
# META_HERE above), where that disc may come out of the drive before the
# next set or a resumed run needs the copy.  Never in a resumed run
# (LCSAS_RESUME, set by resume.sh): it carries on with the copy the
# stopped run used.
if [ -n "$TOOLS" ] && [ "$META_HERE" = 1 ] && [ "${LCSAS_RESUME:-0}" != 1 ]; then
    _nd_top="$(data_discs | sed -n 1p)"
    _nd_dir="${_nd_top#*"$TAB"}"
    _nd_lab=""
    [ -z "$_nd_top" ] || _nd_lab="$(disc_label "$_nd_dir")"
    if [ -n "$_nd_lab" ]; then
        _nd_copy=0
        for _nd_set in "$_nd_dir/metadata"/*; do
            if [ ! -d "$_nd_set/keys" ] || [ ! -d "$_nd_set/index" ]; then continue; fi
            kept "${_nd_set##*/}" && continue
            _nd_tag="$TOOLS/metadata/.from/${_nd_set##*/}"
            if [ ! -f "$_nd_tag" ] || key_newer "$(label_key "$_nd_lab")" \
                    "$(label_key "$(clean_text < "$_nd_tag")")"; then
                _nd_copy=1
            fi
        done
        if [ "$_nd_copy" = 1 ]; then
            printf '[lcsas-restore] copying the backup sets'"'"' metadata from the disc labelled\n' >&2
            printf '                %s to %s/metadata...\n' "$_nd_lab" "$TOOLS" >&2
            for _nd_set in "$_nd_dir/metadata"/*; do
                if [ ! -d "$_nd_set/keys" ] || [ ! -d "$_nd_set/index" ]; then continue; fi
                kept "${_nd_set##*/}" && continue
                merge_set_metadata "$_nd_set" "$_nd_lab" || true
            done
        fi
    fi
fi

# ── Repo discovery ────────────────────────────────────────────────
#
# A restic-format repository is a directory containing keys/ and
# index/ subdirs.  The historical layout placed it directly at
# ${RECOVERY}/repo (the retired legacy bash driver's).  Modern LCSAS
# archives instead carry each repository's metadata under
# metadata/<repo_id>/ on every disc — the layout where the meta disc
# and every data disc both ship the repository metadata for every
# backed-up repository.  Probe both layouts, plus any mounted disc.
#
# Every copy of a set gets a rank, and the best copy of each set is the
# one used (C2, #605): the legacy layouts first, then the data discs,
# newest label first (an older disc's copy is older), then the tools
# folder's copy ranked like the data disc it was refreshed from, and the
# META disc's copies last, as the fallback for a set that no data disc
# holds.  First-wins by scan order put the META disc's copy first, which
# can be older than the data discs, and missed a set added after it.
#
# When multiple candidate repositories are found (typical: a
# multi-repository archive), LCSAS_BACKUP_SET selects one by its id or its
# name.  If exactly one candidate exists we use it; otherwise we list
# them by name and ask.

# take_retired: when the retired-set list of the newest data disc names a
# set the META disc holds, that set was retired after the META disc was
# built (#1218).  The META disc's list cannot say so, so what this disc's
# list adds counts too, and the disc's sets are this archive's: for the
# rest of the run, the next set's and a resumed one's.
take_retired() {
    _ta_top="$(data_discs | sed -n 1p)"
    _ta_top="${_ta_top#*"$TAB"}"
    [ -n "$_ta_top" ] || return 0
    disc_retires_ours "$_ta_top" || return 0
    add_retired "$(retired_lines "$_ta_top/metadata/RETIRED_SETS.txt")"
    for _ta in "$_ta_top/metadata"/*; do
        [ -d "$_ta/keys" ] || continue
        in_archive "${_ta##*/}" || ARCHIVE_SETS="$ARCHIVE_SETS$NL${_ta##*/}"
    done
    [ -n "$TOOLS" ] || return 0
    printf '%s\n' "$ARCHIVE_RETIRED" > "$TOOLS/.lcsas-retired" 2>/dev/null || true
    printf '%s\n' "$ARCHIVE_SETS" > "$TOOLS/.lcsas-sets" 2>/dev/null || true
}
take_retired

# A disc of another archive in reach is left out (disc_copies), and
# said so here, once (#952).
while IFS= read -r _fd_dir; do
    [ -n "$_fd_dir" ] || continue
    say_foreign "$_fd_dir"
done <<EOF
$(foreign_discs)
EOF
# A disc in reach that holds only retired sets is this archive's (#992):
# #959's sentence says which disc each one is restored from.
while IFS= read -r _rd_dir; do
    [ -n "$_rd_dir" ] || continue
    say_retired_disc "$_rd_dir"
done <<EOF
$(retired_discs)
EOF

REPO=""
REPO_CANDIDATES=""
_cand_i=0
add_repo_candidate() {
    # $1: path to inspect; $2: its rank.  If it looks like a restic repo
    # (keys/ + index/), add it to REPO_CANDIDATES as a "KEY<TAB>PATH"
    # line; the key's last 6 digits keep the scan order on ties.
    [ -d "$1/keys" ] && [ -d "$1/index" ] || return 0
    _cand_i=$((_cand_i + 1))
    REPO_CANDIDATES="$REPO_CANDIDATES$2$(printf '%06d' $((999999 - _cand_i)))$TAB$1$NL"
}
_key_none="$(label_key '')000000000000"

# Direct layouts (legacy).
add_repo_candidate "$RECOVERY/repo" "3$_key_none"
add_repo_candidate "$RECOVERY" "3$_key_none"
# Any currently-mounted archive disc (the same directories the
# pack-search scan below uses), so an heir can run `sh restore.sh`
# immediately after mounting a single data disc — no manual symlink
# dance required.  The mount point itself may directly contain
# metadata/* (when /mnt is the disc root), so disc_copies probes both
# /mnt itself and any children of /mnt.
_dc_list="$(disc_copies)"
while IFS= read -r _dc_line; do
    [ -n "$_dc_line" ] || continue
    _dc_key="${_dc_line%%"$TAB"*}"
    # A data disc with no label ranks below the META disc's copy (#1229
    # review), as in restore.bat, which takes the copy beside it first:
    # nothing says how old that disc is, and after the newest data disc
    # question the restore says it goes on with the META disc's copies.
    case "$_dc_key" in
        2*) [ -n "$(disc_label "${_dc_line#*"$TAB"}")" ] \
                || _dc_key="0${_key_none}000000" ;;
    esac
    for cand in "${_dc_line#*"$TAB"}/metadata"/*; do
        [ -d "$cand" ] || continue
        add_repo_candidate "$cand" "${_dc_key%??????}"
    done
done <<EOF
$_dc_list
EOF
# The tools folder's copies (relocated, this is also <META_ROOT>/metadata):
# ranked like the data disc each was refreshed from, else as a META copy.
# A copy the person chose at the older-disc question (#952, kept) ranks
# above every disc.
_tools_md=""
if [ -n "$TOOLS" ] && [ -d "$TOOLS/metadata" ]; then
    _tools_md="$TOOLS/metadata"
    for cand in "$_tools_md"/*; do
        [ -d "$cand" ] || continue
        if kept "${cand##*/}"; then
            add_repo_candidate "$cand" "4$_key_none"
        elif [ -f "$_tools_md/.from/${cand##*/}" ]; then
            add_repo_candidate "$cand" \
                "2$(label_key "$(clean_text < "$_tools_md/.from/${cand##*/}")")000000000000"
        else
            add_repo_candidate "$cand" "1$_key_none"
        fi
    done
fi
# The meta disc's own copies come LAST: <META_ROOT>/metadata/ (the disc
# root, or the tools folder's copy), the legacy $RECOVERY/metadata/, and
# the disc itself.  The meta disc's metadata/ used to be found ONLY by
# the mount-dir walk above, so a meta disc mounted anywhere else (say
# /cdrom) with no data disc mounted found no repository at all (#616).
for _meta_md in "$META_ROOT/metadata" "$RECOVERY/metadata" \
                ${META_DISC:+"$META_DISC/metadata"}; do
    [ -d "$_meta_md" ] || continue
    if [ -n "$_tools_md" ] \
       && [ "$(cd "$_meta_md" && pwd -P)" = "$(cd "$_tools_md" && pwd -P)" ]; then
        continue
    fi
    for cand in "$_meta_md"/*; do
        [ -d "$cand" ] || continue
        if kept "${cand##*/}"; then
            add_repo_candidate "$cand" "4$_key_none"
        else
            add_repo_candidate "$cand" "1$_key_none"
        fi
    done
done

# Best copy first, then one copy per set: de-duplicate by the folder
# name (the set's id), keeping the best-ranked copy.  Every data disc
# carries metadata/<id>/ for every set, so keying on the path listed one
# set once per mounted disc and turned a single-set archive into a bogus
# "Multiple repositories" prompt (#533).
REPO_CANDIDATES="$(printf '%s' "$REPO_CANDIDATES" | sort -r | awk -F"$TAB" '
    NF >= 2 {
        p = substr($0, index($0, FS) + 1)
        n = split(p, a, "/")
        if (!seen[a[n]]++) print p
    }')"
# The sets are listed by name (then id), so a number means the same set
# on every run: the next set's list, or a resumed run's.
_by_name=""
while IFS= read -r cand; do
    [ -n "$cand" ] || continue
    _by_name="$_by_name$(set_label "$cand")$TAB${cand##*/}$TAB$cand$NL"
done <<EOF
$REPO_CANDIDATES
EOF
REPO_CANDIDATES="$(printf '%s' "$_by_name" | LC_ALL=C sort -f | cut -f3-)"

# set_match WANT: the candidate whose id is WANT; else the one candidate
# whose name, or name_cmd (the plain-letters form restore.bat shows, C1,
# C4), is WANT (#606).  Prints nothing when none, or when two sets share
# that name (then it says so: the number or the id tells them apart).
# Expects IFS to be a newline, as the menu block sets it.
set_match() {
    [ -n "$1" ] || return 0
    for _sm_c in $REPO_CANDIDATES; do
        case "${_sm_c##*/}" in "$1") printf '%s' "$_sm_c"; return 0 ;; esac
    done
    _sm_hit=""
    _sm_n=0
    for _sm_c in $REPO_CANDIDATES; do
        _sm_is=0
        case "$(set_label "$_sm_c")" in "$1") _sm_is=1 ;; esac
        if [ "$_sm_is" = 0 ]; then
            case "$(set_field "$_sm_c" name_cmd)" in "$1") _sm_is=1 ;; esac
        fi
        if [ "$_sm_is" = 1 ]; then
            _sm_hit="$_sm_c"
            _sm_n=$((_sm_n + 1))
        fi
    done
    if [ "$_sm_n" -gt 1 ]; then
        printf 'More than one backup set is called %s; choose it by its number or id.\n' \
               "$1" >&2
    elif [ "$_sm_n" -eq 1 ]; then
        printf '%s' "$_sm_hit"
    fi
    return 0
}

# set_match_loose WANT: the set a looser answer at the menu means (#966),
# tried after set_match: its name, name_cmd or id in any case; else the
# one set whose name (or name_cmd) starts with WANT, in any case.  Says
# so when the answer fits more than one.  Expects IFS to be a newline.
set_match_loose() {
    _ml_want="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
    [ -n "$_ml_want" ] || return 0
    for _ml_how in whole start; do
        _ml_hit=""
        _ml_n=0
        for _ml_c in $REPO_CANDIDATES; do
            _ml_is=0
            for _ml_s in "$(set_label "$_ml_c")" "$(set_field "$_ml_c" name_cmd)" \
                         "${_ml_c##*/}"; do
                [ -n "$_ml_s" ] || continue
                _ml_low="$(printf '%s' "$_ml_s" | tr '[:upper:]' '[:lower:]')"
                if [ "$_ml_how" = whole ]; then
                    [ "$_ml_low" != "$_ml_want" ] || _ml_is=1
                else
                    case "$_ml_low" in "$_ml_want"*) _ml_is=1 ;; esac
                fi
            done
            if [ "$_ml_is" = 1 ]; then
                _ml_hit="$_ml_c"
                _ml_n=$((_ml_n + 1))
            fi
        done
        if [ "$_ml_n" -eq 1 ]; then
            printf '%s' "$_ml_hit"
            return 0
        fi
        if [ "$_ml_n" -gt 1 ]; then
            printf 'More than one backup set fits %s; type more of its name, or its number.\n' \
                   "$1" >&2
            return 0
        fi
    done
    return 0
}

# another_pass_done: in the run that "Restore another backup set?" started
# (offer_another_set sets LCSAS_ANOTHER_PASS), Q or the end of the input
# at the set list means no other set.  The sets chosen before are
# restored, so the run ends with 0 and the tools folder goes (C5, C6), as
# restore.bat does and as Q at the folder question does.
another_pass_done() {
    [ "${LCSAS_ANOTHER_PASS:-0}" = 1 ] || return 0
    printf 'No other backup set restored.\n' >&2
    # The sets before it are restored: the closing line (#1002).
    SAY_FINISHED=1
    exit 0
}

# Count non-empty lines (printf "\n" | wc -l returns 1 — useless).
# `grep -c` exits 1 when nothing matches; under `set -e` that would
# kill the script, so wrap in `|| true` and let the count fall to 0.
REPO_COUNT="$(printf '%s\n' "$REPO_CANDIDATES" | grep -c '^.' || true)"
case "$REPO_COUNT" in
    0)
        cat >&2 <<EOF
no restic repository found.

The recovery script looked for a directory with keys/ and index/
subdirs under:

  - $RECOVERY/repo
  - $RECOVERY
  - $RECOVERY/metadata/*/    (the layout LCSAS uses)
  - /mnt/metadata/*/         and any other currently-mounted disc

If you have a data disc, insert it, then re-run this script.
$(mount_hint)
EOF
        exit 1
        ;;
    *)
        # Honour LCSAS_BACKUP_SET (or --backup-set) if it matches a candidate's id or
        # name, and stop, listing the sets, if it matches none -- with
        # one set too (#802: that one was restored whatever the name).
        # Otherwise one set is restored; more are listed by name and the
        # heir picks one.
        #
        # REPO_CANDIDATES is newline-separated and a repository path can contain
        # spaces (e.g. a disc auto-mounted at /media/user/DISC LABEL 1), so
        # split ONLY on newlines here — default IFS word-splitting would
        # shatter such a path into bogus candidates (issue #364).  The
        # `IFS= read` below is a command-scoped assignment and does not
        # disturb this block-level IFS.
        _saved_ifs=$IFS
        IFS='
'
        REPO_NAMES=""
        for cand in $REPO_CANDIDATES; do
            _rn="$(set_label "$cand")"
            [ "$_rn" = "${cand##*/}" ] || _rn="$_rn (id ${cand##*/})"
            REPO_NAMES="$REPO_NAMES${REPO_NAMES:+, }$_rn"
        done
        if [ -n "${LCSAS_BACKUP_SET:-}" ]; then
            REPO="$(set_match "$LCSAS_BACKUP_SET")"
            if [ -z "$REPO" ]; then
                printf 'LCSAS_BACKUP_SET=%s not among the available backup sets: %s\n' \
                       "$LCSAS_BACKUP_SET" "$REPO_NAMES" >&2
                exit 1
            fi
        elif [ "$REPO_COUNT" = 1 ]; then
            REPO="$REPO_CANDIDATES"
        else
            while :; do
                printf 'Several backup sets on this archive:\n' >&2
                repo_idx=0
                for cand in $REPO_CANDIDATES; do
                    repo_idx=$((repo_idx + 1))
                    # The name is untrusted text off a disc: printed as
                    # data with %s, never run or re-parsed (#606).
                    printf '  %d) %s%s%s\n' "$repo_idx" "$(set_label "$cand")" \
                           "$(set_split_text "$cand")" "$(set_restored_text "$cand")" >&2
                done
                printf 'Choose a backup set (number or name): ' >&2
                if ! IFS= read -r repo_choice; then
                    # The input ended: nobody chose, as good as Q (C5).
                    IFS=$_saved_ifs
                    printf '\nno backup set chosen\n' >&2
                    another_pass_done
                    exit "$EXIT_USER_ABORT"
                fi
                # A looser answer (#966): spaces around it, "1)" or "1.",
                # any case, the start of a name; an empty line asks again
                # (it printed "no backup set named ;").
                repo_choice="$(printf '%s' "$repo_choice" \
                               | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
                if [ -z "$repo_choice" ]; then
                    printf 'Type the number or the name of a backup set (Q then ENTER to quit).\n' >&2
                    continue
                fi
                case "$repo_choice" in
                    *[0-9].|*[0-9]')')
                        case "${repo_choice%?}" in
                            *[!0-9]*) ;;
                            *) repo_choice="${repo_choice%?}" ;;
                        esac ;;
                esac
                # Number form: positional-arg lookup avoids `eval` on input.
                case "$repo_choice" in
                    ''|*[!0-9]*) ;;
                    *)
                        # shellcheck disable=SC2086
                        set -- $REPO_CANDIDATES
                        if [ "$repo_choice" -ge 1 ] \
                           && [ "$repo_choice" -le $# ]; then
                            eval "REPO=\${$repo_choice}"
                        fi
                        ;;
                esac
                # Name form: the set's id or its name.
                [ -n "$REPO" ] || REPO="$(set_match "$repo_choice")"
                [ -z "$REPO" ] || break
                case "$repo_choice" in
                    q|Q)
                        IFS=$_saved_ifs
                        another_pass_done
                        printf 'Stopped at your request.\n' >&2
                        exit "$EXIT_USER_ABORT" ;;
                esac
                REPO="$(set_match_loose "$repo_choice")"
                [ -z "$REPO" ] || break
                printf 'no backup set named %s; choose from: %s\n' \
                       "$repo_choice" "$REPO_NAMES" >&2
                if ! is_interactive; then
                    IFS=$_saved_ifs
                    exit 1
                fi
                printf 'Type its number, its name or its id (Q then ENTER to quit).\n' >&2
            done
        fi
        IFS=$_saved_ifs
        ;;
esac
# A resumed run (resume.sh sets LCSAS_RESUME=1) carries on the SAME
# restore: the set's copy in the tools folder is the one the stopped run
# used (it was brought up to date from that run's copy, below), so its
# "latest" is the same snapshot.  A newer data disc in the drive now
# must not switch it: tier 1 skips files already restored, and a second
# snapshot would leave a mix of the two.
if [ "${LCSAS_RESUME:-0}" = 1 ] && [ -n "$TOOLS" ] \
   && [ -d "$TOOLS/metadata/${REPO##*/}/keys" ] \
   && [ -d "$TOOLS/metadata/${REPO##*/}/index" ]; then
    REPO="$TOOLS/metadata/${REPO##*/}"
fi

# ── A data disc that lists no backup of the chosen set (#1313) ────
#
# An archive can keep its discs at two locations, each meant to be a
# whole copy.  A disc lists only the backups that the discs kept at its
# own location hold in full (#1292), so while a location is behind (a
# last volume left out for its fill, a max_volumes round, a lost disc)
# its newest disc can list no backup of a set at all: the set's
# snapshots/ folder is there and empty (#657).  So can an early disc,
# made before the set's first backup was on the discs.  Label numbers
# run across the locations, so such a disc can be the highest-numbered
# one, and the copy used.  Up to rc16 the restore went on to the
# password and the reader's "no snapshot" error.
#
# Now, before the folder, the password and every tier: the disc is
# named, with the reason, and another data disc asked for.  The reason
# is one sentence that holds for a location that is behind, for an early
# disc and for a set that is not kept at that location at all.
#
# A labelled data disc in a drive that lists a backup of the set is used
# (its copy of the set, here and in the tools folder): the newest such
# disc, with no question when one is in already (two drives, or the
# discs of both locations copied to folders).  Else ENTER looks again;
# the newest disc in then, when it lists none either, is named in its
# turn.
# Q quits (65, as at the set menu; in the next set's run it means no
# other set, and that run ends with 0).  The end of the input counts as
# ENTER, as at the older-disc question: the third ENTER in a row with
# the same disc still in, or the fifth with no data disc in, ends the
# run with 1 and nothing restored.  With nobody to answer the run ends
# the same way at once.
#
# Only for a copy that is on a labelled data disc, or was read from one
# (the tools folder's, tagged in metadata/.from/): the META disc's own
# copy and a disc with no label say nothing about a location.  Not for
# --snapshot ID (the person named the backup; the reader says when the
# set has none that starts with it), not for --list-snapshots (the list
# is the answer), not in a resumed run (it carries on with the copy the
# stopped run used), and not when no restore program is here (the guard
# below stops that run with 64).

# snapshots_listed SET_DIR: 0 when the copy of a set at SET_DIR lists a
# backup: its snapshots/ holds a file.
snapshots_listed() {
    for _sl_f in "$1/snapshots"/*; do
        [ -f "$_sl_f" ] && return 0
    done
    return 1
}
# copy_disc_label SET_DIR: the label of the data disc the copy of a set
# at SET_DIR is on, or was read from (the tools folder's copy); nothing
# for any other copy.
copy_disc_label() {
    if [ -n "$TOOLS" ] && [ "$1" = "$TOOLS/metadata/${1##*/}" ]; then
        if [ -f "$TOOLS/metadata/.from/${1##*/}" ]; then
            clean_text < "$TOOLS/metadata/.from/${1##*/}"
        fi
    elif [ "$(basename "$(dirname "$1")")" = metadata ]; then
        disc_label "$(dirname "$(dirname "$1")")"
    fi
    return 0
}
# disc_listing ID: TOP_LABEL and TOP_DIR, as top_disc sets them, of the
# newest labelled data disc in now whose copy of set ID lists a backup;
# TOP_LABEL is empty when none does.
disc_listing() {
    TOP_LABEL=""
    TOP_DIR=""
    _dl_all="$(data_discs)"
    while IFS= read -r _dl_line; do
        _dl_dir="${_dl_line#*"$TAB"}"
        [ -n "$_dl_dir" ] || continue
        [ -d "$_dl_dir/metadata/$1/keys" ] || continue
        [ -d "$_dl_dir/metadata/$1/index" ] || continue
        snapshots_listed "$_dl_dir/metadata/$1" || continue
        _dl_lab="$(disc_label "$_dl_dir")"
        [ -n "$_dl_lab" ] || continue
        TOP_LABEL="$_dl_lab"
        TOP_DIR="$_dl_dir"
        break
    done <<DISCS
$_dl_all
DISCS
    return 0
}
# say_no_backup_listed LABEL NAME: the disc, and why.
say_no_backup_listed() {
    printf "\nThe data disc labelled %s lists no backup of '%s'.\n" "$1" "$2" >&2
    printf 'When it was made, the discs kept at its location did not hold a\n' >&2
    printf 'whole backup of this backup set.  Another data disc may list one.\n' >&2
}

# say_empty_next (#1317): the next step, at each ending of the question
# with nothing restored.  The run again with S reaches the META disc's
# copy since use_meta_copies (above).
say_empty_next() {
    printf 'Run the restore again with another data disc in: the highest-numbered\n' >&2
    printf 'one kept at another location or, failing that, a lower-numbered one.\n' >&2
    printf 'With no other data disc: run it again from the META disc with no data\n' >&2
    printf 'disc in, and type S then ENTER when it asks for the newest data disc.\n' >&2
    printf 'The restore then uses the copies on the META disc.\n' >&2
}

_el_lab=""
if [ "$SNAP" = latest ] && [ "$LIST_SNAPSHOTS" != 1 ] \
   && [ "${LCSAS_RESUME:-0}" != 1 ] && [ -d "$REPO/snapshots" ] \
   && ! snapshots_listed "$REPO" && a_tier_is_here; then
    _el_lab="$(copy_disc_label "$REPO")"
fi
if [ -n "$_el_lab" ]; then
    _el_id="${REPO##*/}"
    _el_name="$(set_label "$REPO")"
    _el_same=0
    _el_none=0
    _el_eof=0
    # The disc the copy is on, or was read from: the one given up when
    # another disc is taken (below).
    _el_first="$_el_lab"
    say_no_backup_listed "$_el_lab" "$_el_name"
    disc_listing "$_el_id"
    if [ -z "$TOP_LABEL" ] && ! is_interactive; then
        printf 'Nobody is here to answer, so nothing was restored.\n' >&2
        say_empty_next
        exit 1
    fi
    while [ -z "$TOP_LABEL" ]; do
        printf '\nTake it out and put in another data disc: the highest-numbered one\n' >&2
        printf 'kept at another location or, failing that, a lower-numbered one.\n' >&2
        printf 'ENTER: another disc is in: look at it.\n' >&2
        printf 'Q then ENTER: quit.\n' >&2
        printf 'ENTER or Q: ' >&2
        _el_ans=""
        if [ "$_el_eof" = 1 ] || ! IFS= read -r _el_ans; then
            # The input ended: an empty answer (see above).
            printf '\n' >&2
            _el_ans=""
            _el_eof=1
        fi
        case "$_el_ans" in
            '') ;;
            q|Q)
                # In the next set's run: no other set, as at its menu.
                another_pass_done
                printf 'Stopped at your request.\n' >&2
                exit "$EXIT_USER_ABORT" ;;
            *)
                printf 'Press ENTER, or type Q then ENTER.\n' >&2
                continue ;;
        esac
        disc_listing "$_el_id"
        [ -z "$TOP_LABEL" ] || break
        top_disc
        if [ -z "$TOP_LABEL" ]; then
            _el_same=0
            _el_none=$((_el_none + 1))
            if [ "$_el_none" -ge 5 ]; then
                printf 'No data disc after five tries: nothing was restored.\n' >&2
                say_empty_next
                exit 1
            fi
            say_no_data_disc
        elif [ "$TOP_LABEL" = "$_el_lab" ]; then
            _el_none=0
            _el_same=$((_el_same + 1))
            if [ "$_el_same" -ge 3 ]; then
                printf 'No other data disc after three tries: nothing was restored.\n' >&2
                say_empty_next
                exit 1
            fi
            printf 'This is still the disc labelled %s.\n' "$_el_lab" >&2
        else
            # Another disc that lists none either: named in its turn.
            _el_lab="$TOP_LABEL"
            _el_same=0
            _el_none=0
            say_no_backup_listed "$_el_lab" "$_el_name"
        fi
        # None of them lists a backup: asked again.
        TOP_LABEL=""
    done
    printf 'Found the data disc labelled %s\n' "$TOP_LABEL" >&2
    printf "  (at %s): it lists a backup of '%s'.\n" "$TOP_DIR" "$_el_name" >&2
    # The tools folder's copy read from the disc that lists none is no
    # longer the newest word: without its tag, the copy from this disc
    # replaces it (merge_set_metadata, below), and the next set's run
    # ranks this disc above it.
    if [ -n "$TOOLS" ] && [ -d "$TOOLS/metadata/$_el_id" ] \
       && ! snapshots_listed "$TOOLS/metadata/$_el_id"; then
        rm -f "$TOOLS/metadata/.from/$_el_id"
    fi
    # #1317: so are the other sets' copies read from the disc given up.
    # Tagged with its label, which is the higher one, they went on
    # ranking above the disc now used: "Restore another backup set"
    # restored that disc's older list of the next set with nothing
    # said.  Each is made again from the disc now used, when that disc
    # lists every backup the copy lists and at least one more.  A set
    # of which it lists the same backups, fewer, or other ones (after a
    # prune the two lists can each hold a backup the other lacks, and
    # without the password the script cannot tell which is newer) keeps
    # its copy, as the older-disc question would leave it; so does one
    # the person chose to keep, and one this disc does not hold.
    if [ -n "$TOOLS" ] && [ -d "$TOOLS/metadata/.from" ]; then
        for _el_tag in "$TOOLS/metadata/.from"/*; do
            [ -f "$_el_tag" ] || continue
            _el_other="${_el_tag##*/}"
            [ "$_el_other" != "$_el_id" ] || continue
            [ "$(clean_text < "$_el_tag")" = "$_el_first" ] || continue
            kept "$_el_other" && continue
            _el_src="$TOP_DIR/metadata/$_el_other"
            if [ ! -d "$_el_src/keys" ] || [ ! -d "$_el_src/index" ]; then continue; fi
            fewer_backups "$TOOLS/metadata/$_el_other" "$_el_src" || continue
            rm -f "$_el_tag"
            merge_set_metadata "$_el_src" "$TOP_LABEL" || true
        done
        unset _el_tag _el_other _el_src
    fi
    REPO="$TOP_DIR/metadata/$_el_id"
    unset _el_id _el_name _el_same _el_none _el_eof _el_ans _el_first
fi
unset _el_lab
printf '[restore.sh] using backup set folder %s\n' "$REPO" >&2
SET_NAME="$(set_label "$REPO")"
# OLDER_DISC (#1002): the label of the older disc the person chose with
# O at the older-disc question, when the copy of the set used here is
# the one from that disc (the disc itself, or the tools folder's copy
# read from it, in the next set's run and a resumed one too) and its
# newest backup is restored.  Empty otherwise: a newer disc read since,
# or a backup named with --snapshot, which is the person's own choice.
OLDER_DISC=""
_ol_mark="$(older_mark "${REPO##*/}")"
if [ -n "$_ol_mark" ] && [ "$SNAP" = latest ]; then
    _ol_from=""
    if [ -n "$TOOLS" ] && [ "$REPO" = "$TOOLS/metadata/${REPO##*/}" ]; then
        if [ -f "$TOOLS/metadata/.from/${REPO##*/}" ]; then
            _ol_from="$(clean_text < "$TOOLS/metadata/.from/${REPO##*/}")"
        fi
    elif [ "$(basename "$(dirname "$REPO")")" = metadata ]; then
        _ol_from="$(disc_label "$(dirname "$(dirname "$REPO")")")"
        [ -n "$_ol_from" ] || _ol_from="$(dirname "$(dirname "$REPO")")"
    fi
    [ "$_ol_from" != "$_ol_mark" ] || OLDER_DISC="$_ol_mark"
fi
unset _ol_mark _ol_from
[ "$SET_NAME" = "${REPO##*/}" ] || printf '[restore.sh] backup set: %s\n' "$SET_NAME" >&2
# A retired set (#992): where its newest files are (said once a run).
say_retired "${REPO##*/}"

# ── A disc that leaves out newer backups of the set (#1317) ───────
#
# A disc lists only the backups that the discs kept at its own location
# hold in full (#1292).  While that location is behind, its newest disc
# lists an older backup than the mirror held, and the restore said
# "Restoring the backup of DATE, the newest on this disc." and ended
# "Restore complete" with nothing more.  Since rc17 such a disc says in
# the set's marker how many newer backups its list leaves out and the
# date of the newest (FORMAT.txt, "backup set marker"; left_off above).
# Said here, when the copy is taken, before the folder and the password,
# with what to do; again in the closing banner (say_restored); and under
# the list of --list-snapshots.  The tools folder's copy read from such
# a disc carries the marker, so the next set's run and a resumed one say
# it too (a resumed run without the steps: it carries on with the same
# backup, and the closing lines say what to do next).  Not for a backup
# named with --snapshot: the person chose it.
# Limit: a location that simply got no new discs has no disc that says
# so; the estate card and the META disc's copy cover that.
LEFT_OFF_N=""
LEFT_OFF_DATE=""
LEFT_OFF_LABEL=""
if [ "$SNAP" = latest ] || [ "$LIST_SNAPSHOTS" = 1 ]; then
    left_off "$REPO"
fi
if [ -n "$LEFT_OFF_N" ]; then
    LEFT_OFF_LABEL="$(copy_disc_label "$REPO")"
    if [ "$LIST_SNAPSHOTS" != 1 ]; then
        printf '\n' >&2
        say_left_off "$LEFT_OFF_LABEL" "$SET_NAME"
    fi
    if [ "$LIST_SNAPSHOTS" != 1 ] && [ "${LCSAS_RESUME:-0}" != 1 ]; then
        printf 'To restore the newest backup: quit (Q then ENTER at the next question),\n' >&2
        printf 'take this disc out and run the restore again from the META disc.  When\n' >&2
        printf 'it asks for the newest data disc, put in the highest-numbered disc kept\n' >&2
        printf 'at the other location.  With no such disc, go on with this one.\n' >&2
    fi
fi

# ── Tiers 2 and 2b on LCSAS discs: the pack list (#1231) ──────────
#
# rustic and restic read a repository from one folder: config, keys/,
# index/, snapshots/ and data/ with EVERY pack a snapshot needs.  On
# LCSAS discs the packs of a set are spread over the data discs, and
# a pack missing from data/ makes rustic panic (exit 134).  Since rc16
# each data disc carries metadata/<id>/LCSAS_PACKS.txt (FORMAT.txt
# "PACK LIST"): every pack of the set on a disc, its size and the
# labels of the discs that hold it.  A list whose first line is
# "# lcsas-pack-list 1 complete=yes" names every pack the snapshots in
# that same folder need, so once every listed pack is in one place the
# folder is a whole repository.  t2_assemble builds it in
# <tools>/tier2-repo/<id>/ (the four metadata items copied, data/ a
# link, or a link for each pack), copying the packs on the discs in a
# drive into the pack cache first, with their SHA-256 checked, and
# asking for the other discs with tier 1's disc prompt.  No list of
# that kind (complete=no, a list of another format, a list with no
# pack, or a disc written before rc16): tiers 2 and 2b are skipped,
# and the restore goes on with tier 3.  A set whose folder holds its
# own data/ (a repository copied whole) is read where it is, as before.

T2_MARK='# lcsas-pack-list 1 complete=yes'
T2_LIST=""
T2_META=""
T2_LIST_WHY=""
T2_DIR="${STATE_DIR:+$STATE_DIR/tier2-repo}"
T2_REPO=""
# 1 when t2_assemble linked the packs where they are, unchecked
# (t2_recheck).
T2_IN_PLACE=0

# t2_list_state < FILE: what the pack list FILE is: ok (complete=yes,
# with at least one pack), empty (complete=yes, no pack), partial
# (complete=no) or unknown (any other first line, or a line that is
# not "sha256|size|labels").  The first line that is not blank decides;
# lines that start with "#" are comments.
t2_list_state() {
    awk -F'|' -v mark="$T2_MARK" '
        BEGIN { st = "" }
        /^[ \t]*$/ { next }
        !seen {
            seen = 1
            if ($0 == mark) next
            if ($0 == "# lcsas-pack-list 1 complete=no") st = "partial"
            else st = "unknown"
            exit
        }
        /^#/ { next }
        {
            if (NF != 3 || length($1) != 64 || $1 ~ /[^0-9a-f]/ \
                || $2 == "" || $2 ~ /[^0-9]/ || $3 == "" \
                || $3 ~ /[^A-Z0-9_ ]/) { st = "unknown"; exit }
            packs++
        }
        END {
            if (st != "") print st
            else if (!seen) print "unknown"
            else if (packs > 0) print "ok"
            else print "empty"
        }'
}

# t2_list_find: the pack list tiers 2 and 2b go by, for the chosen set
# ($REPO): T2_LIST (the file) and T2_META (its folder, whose config,
# keys/ and index/ go with it: the list speaks for the snapshots beside
# it, through that index, not for another disc's).  The set's own folder
# first, then each data disc in a drive, newest first; the first list
# found decides.  A list in another folder than $REPO is used only when
# that folder holds every snapshot of $REPO (t2_covers): tiers 2 and 2b
# restore $REPO's snapshots, the ones the run named, so the list must
# speak for each of them; a complete list that does not is passed over
# for the next disc's, and so, after it, is a list they may not use.
# 1 when there is none they may use, with the reason in words in
# T2_LIST_WHY (the first list that does not cover the set, if any).
t2_list_find() {
    T2_LIST=""; T2_META=""; T2_LIST_WHY=""
    _tl_id="${REPO##*/}"
    _tl_old=""
    # A tools copy taken from a data disc that had no list: an older disc.
    if [ -n "${TOOLS:-}" ] && [ -f "$TOOLS/metadata/.from/$_tl_id" ] \
       && [ ! -f "$REPO/LCSAS_PACKS.txt" ]; then
        _tl_old=1
    fi
    _tl_uncovered=""
    _tl_dirs="$REPO"
    _tl_discs="$(data_discs | cut -f2)"
    _tl_ifs="$IFS"; IFS=$NL
    for _tl_disc in $_tl_discs; do
        _tl_dirs="$_tl_dirs$NL$_tl_disc/metadata/$_tl_id"
    done
    for _tl_dir in $_tl_dirs; do
        IFS="$_tl_ifs"
        [ -d "$_tl_dir" ] || { IFS=$NL; continue; }
        if [ ! -f "$_tl_dir/LCSAS_PACKS.txt" ]; then
            [ "$_tl_dir" = "$REPO" ] || _tl_old=1
            IFS=$NL; continue
        fi
        case "$(t2_list_state < "$_tl_dir/LCSAS_PACKS.txt")" in
            ok)
                if ! t2_covers "$_tl_dir"; then
                    # The first such list is the one named, should no
                    # later disc's cover the set.
                    [ -n "$_tl_uncovered" ] \
                        || _tl_uncovered="the pack list in $_tl_dir does not cover its snapshot $T2_UNCOVERED (another data disc may carry one that does)"
                    IFS=$NL; continue
                fi
                T2_LIST="$_tl_dir/LCSAS_PACKS.txt"; T2_META="$_tl_dir"
                return 0 ;;
            empty)
                T2_LIST_WHY="its pack list names no pack of the backup set on a disc" ;;
            partial)
                T2_LIST_WHY="its pack list is not complete (the backup set's password was not at hand when the disc was made)" ;;
            *)
                T2_LIST_WHY="its pack list is not in a format this script knows" ;;
        esac
        # Past a list that does not cover the set, an older disc's list
        # may still: this one is passed over too.
        if [ -n "$_tl_uncovered" ]; then
            IFS=$NL; continue
        fi
        return 1
    done
    IFS="$_tl_ifs"
    if [ -n "$_tl_uncovered" ]; then
        T2_LIST_WHY="$_tl_uncovered"
    elif [ -n "$_tl_old" ]; then
        T2_LIST_WHY="the data discs were written before rc16 and carry no pack list"
    else
        T2_LIST_WHY="no data disc is in a drive (the pack list is on the data discs)"
    fi
    return 1
}

# t2_covers DIR: 0 when DIR is $REPO, or DIR/snapshots/ holds every
# snapshot file of $REPO/snapshots/ (they are named by their content);
# else 1, with the first one missing in T2_UNCOVERED.  A complete pack
# list speaks for the snapshots beside it (FORMAT.txt, "PACK LIST"), so
# it speaks for every snapshot of $REPO only then.
t2_covers() {
    T2_UNCOVERED=""
    [ "$1" != "$REPO" ] || return 0
    for _tc_f in "$REPO/snapshots"/*; do
        [ -e "$_tc_f" ] || continue
        if [ ! -f "$1/snapshots/${_tc_f##*/}" ]; then
            T2_UNCOVERED="${_tc_f##*/}"
            return 1
        fi
    done
    return 0
}

# t2_hasher: T2_HASH, the command that prints a file's SHA-256 (sha256sum,
# shasum -a 256 or sha256 -q), or nothing when there is none.
t2_hasher() {
    T2_HASH=""
    if command -v sha256sum >/dev/null 2>&1; then T2_HASH="sha256sum"
    elif command -v shasum >/dev/null 2>&1; then T2_HASH="shasum -a 256"
    elif command -v sha256 >/dev/null 2>&1; then T2_HASH="sha256 -q"
    fi
    return 0
}

# t2_row TEXT: one "|   TEXT   |" row of the disc prompt, as tier 1
# prints it (disc_locator.c print_search_path): a longer TEXT keeps its
# end.
t2_row() {
    _tr_t="$1"
    if [ "${#_tr_t}" -gt 54 ]; then
        _tr_t="...$(printf '%s\n' "$_tr_t" | awk '{ print substr($0, length($0) - 50) }')"
    fi
    printf '|   %-54s |\n' "$_tr_t"
}

# t2_scan PLAN: where each pack of $T2_LIST is now, one line each in
# the file PLAN: "sha256<TAB>size<TAB>labels<TAB>root<TAB>path<TAB>left",
# root and path empty when it is nowhere, and left the labels of the
# list's row less those of the discs a copy of the pack was found
# damaged on (the discs still worth asking for).  The places, in order:
# the pack cache, tier2-repo/packs (copies made where no SHA-256 tool
# was), then each data disc in a drive.  Only files named by 64 hex
# digits count: a .part copy that was cut short never does, nor does a
# link to nothing.  As at tier 1 (disc_locator.c set_aside): a copy
# found damaged holds back the pack on that disc, by its label
# ($T2_DIR/.bad, "id<TAB>label" lines), so another disc may still hold
# it; one that could not be read holds back that file only until the
# next ENTER at the prompt ($T2_DIR/.unread, "id<TAB>path"), when a
# cleaned disc may read.  A damaged copy off a disc with no label holds
# back that file for the whole run ($T2_DIR/.damaged, "id<TAB>path").  Paths go to awk through ENVIRON: -v would
# take the backslashes in them for escapes.
t2_scan() {
    _ts_src="$T2_DIR/.sources"
    : > "$_ts_src"
    : >> "$T2_DIR/.bad"
    : >> "$T2_DIR/.unread"
    : >> "$T2_DIR/.damaged"
    _ts_roots="${LCSAS_PACK_CACHE_DIR:-}$NL$T2_DIR/packs$NL$(data_discs | cut -f2)"
    _ts_ifs="$IFS"; IFS=$NL
    for _ts_root in $_ts_roots; do
        IFS="$_ts_ifs"
        if [ -n "$_ts_root" ] && [ -d "$_ts_root/data" ]; then
            _ts_label=""
            case "$_ts_root" in
                "${LCSAS_PACK_CACHE_DIR:-}"|"$T2_DIR/packs") ;;
                *) _ts_label="$(disc_label "$_ts_root")" ;;
            esac
            find "$_ts_root/data" \( -type f -o \( -type l -exec test -e {} \; \) \) \
                    -print 2>/dev/null \
                | T2_ROOT="$_ts_root" T2_LABEL="$_ts_label" awk '{
                      n = split($0, p, "/"); f = p[n]
                      if (length(f) == 64 && f !~ /[^0-9a-f]/)
                          printf "%s\t%s\t%s\t%s\n", f, ENVIRON["T2_ROOT"], $0, ENVIRON["T2_LABEL"]
                  }' >> "$_ts_src"
        fi
        IFS=$NL
    done
    IFS="$_ts_ifs"
    if ! awk -F'\t' '
        FILENAME == ARGV[1] { bad[$1 "\t" $2] = 1; next }
        FILENAME == ARGV[2] || FILENAME == ARGV[3] { unread[$1 "\t" $2] = 1; next }
        FILENAME == ARGV[4] {
            if ($4 != "" && (($1 "\t" $4) in bad)) next
            if (($1 "\t" $3) in unread) next
            if (!($1 in at)) { root[$1] = $2; at[$1] = $3 }
            next
        }
        /^[ \t]*$/ || /^#/ { next }
        {
            split($0, f, "|")
            n = split(f[3], l, " "); left = ""
            for (i = 1; i <= n; i++)
                if (!((f[1] "\t" l[i]) in bad)) left = left (left == "" ? "" : " ") l[i]
            printf "%s\t%s\t%s\t%s\t%s\t%s\n", f[1], f[2], f[3], root[f[1]], at[f[1]], left
        }' "$T2_DIR/.bad" "$T2_DIR/.unread" "$T2_DIR/.damaged" "$_ts_src" "$T2_LIST" \
            > "$1" 2>/dev/null; then
        rm -f "$_ts_src"
        return 1
    fi
    rm -f "$_ts_src"
    # The list names a pack (t2_list_find), so an empty PLAN is a list
    # that could not be read: never "every pack is here".
    [ -s "$1" ]
}

# t2_link PLAN: make data/ of the folder $T2_REPO from PLAN (t2_scan),
# where every pack is somewhere: one link to the place that holds them
# all as data/<xx>/<id>, else a link for each pack.
t2_link() {
    rm_tree "$T2_REPO/data" || true
    _tk_one="$(awk -F'\t' '
        { want = $4 "/data/" substr($1, 1, 2) "/" $1
          if ($5 != want || (r != "" && $4 != r)) { bad = 1; exit }
          r = $4 }
        END { if (!bad) print r }' "$1")"
    if [ -n "$_tk_one" ]; then
        ln -s "$_tk_one/data" "$T2_REPO/data"
        return 0
    fi
    mkdir -p "$T2_REPO/data"
    awk -F'\t' '{ print substr($1, 1, 2) }' "$1" | sort -u \
        | while IFS= read -r _tk_xx; do mkdir -p "$T2_REPO/data/$_tk_xx"; done
    while IFS="$TAB" read -r _tk_id _tk_size _tk_labels _tk_root _tk_path _tk_left; do
        ln -s "$_tk_path" "$T2_REPO/data/$(printf '%.2s' "$_tk_id")/$_tk_id"
    done < "$1"
}

# t2_copy PLAN DEST: copy each pack of PLAN that is on a disc in a drive
# (not in the pack cache or DEST already) to DEST/data/<xx>/<id>: to a
# .part file, its SHA-256 checked against its name when a tool for it
# is here ($T2_HASH), then renamed.  A copy that does not match is
# deleted, never kept, and the pack is not taken from that disc again
# (.bad, see t2_scan; off a disc with no label, that file is not used
# again: .damaged); one that cannot be read is tried again after the
# next ENTER (.unread).
t2_copy() {
    _tc_dest="$2"
    _tc_lroot=""; _tc_label=""
    while IFS="$TAB" read -r _tc_id _tc_size _tc_labels _tc_root _tc_path _tc_left; do
        # A tab is white space to read: the empty root and path of a
        # pack not found collapse, and its "left" labels land in
        # _tc_root.  Such a row has no path.
        if [ -z "$_tc_root" ] || [ -z "$_tc_path" ]; then continue; fi
        [ "$_tc_root" != "${LCSAS_PACK_CACHE_DIR:-}" ] || continue
        [ "$_tc_root" != "$T2_DIR/packs" ] || continue
        [ "$_tc_root" != "$_tc_dest" ] || continue
        _tc_dir="$_tc_dest/data/$(printf '%.2s' "$_tc_id")"
        mkdir -p "$_tc_dir" 2>/dev/null || true
        _tc_part="$_tc_dir/$_tc_id.part"
        if [ "$_tc_root" != "$_tc_lroot" ]; then
            _tc_lroot="$_tc_root"; _tc_label="$(disc_label "$_tc_root")"
        fi
        rm -f "$_tc_part"
        if ! cp "$_tc_path" "$_tc_part" 2>/dev/null; then
            rm -f "$_tc_part"
            printf '%s\t%s\n' "$_tc_id" "$_tc_path" >> "$T2_DIR/.unread"
            printf '[tier 2] could not read a pack from the disc %s; it is not used\n' \
                   "${_tc_label:-in $_tc_root}" >&2
            continue
        fi
        if [ -n "$T2_HASH" ]; then
            # shellcheck disable=SC2086  # T2_HASH is a command and its flags
            _tc_sum="$($T2_HASH < "$_tc_part" 2>/dev/null | awk '{ print $1; exit }')"
            if [ "$_tc_sum" != "$_tc_id" ]; then
                rm -f "$_tc_part"
                if [ -n "$_tc_label" ]; then
                    printf '%s\t%s\n' "$_tc_id" "$_tc_label" >> "$T2_DIR/.bad"
                else
                    printf '%s\t%s\n' "$_tc_id" "$_tc_path" >> "$T2_DIR/.damaged"
                fi
                printf '[tier 2] a pack copied from the disc %s is damaged (its SHA-256 does\n' \
                       "${_tc_label:-in $_tc_root}" >&2
                printf '         not match its name); the copy is deleted, not used\n' >&2
                continue
            fi
        fi
        mv "$_tc_part" "$_tc_dir/$_tc_id"
    done < "$1"
}

# t2_unread: the plan could not be made (t2_scan failed).
t2_unread() {
    printf '[tier 2] skipped: could not read the pack list %s, or write its\n' "$T2_LIST" >&2
    printf '         plan in %s\n' "$T2_DIR" >&2
}

# t2_dead PLAN: 0 when every pack of PLAN not found may still be on a
# disc not yet tried; 1, with the reason said, when one was found
# damaged on every disc that holds it.
t2_dead() {
    _td="$(awk -F'\t' '$4 == "" && $6 == "" {
            n++; m = split($3, l, " "); for (i = 1; i <= m; i++) s[l[i]] = 1 }
        END {
            if (!n) exit
            t = ""; for (k in s) t = t (t == "" ? "" : ", ") k
            printf "%d\t%s\n", n, t
        }' "$1")"
    [ -n "$_td" ] || return 0
    printf '[tier 2] skipped: %s pack(s) of the backup set are damaged on every disc\n' \
           "${_td%%"$TAB"*}" >&2
    printf '         that holds them (%s): tiers 2 and 2b cannot read the set.\n' \
           "${_td#*"$TAB"}" >&2
    return 1
}

# t2_tier3_here: 0 when tier 3 can run here (its script and a Python
# that runs it), as the tier-3 dispatch finds them.
t2_tier3_here() {
    [ "${LCSAS_ALLOW_PYTHON_TIER:-1}" = 1 ] && [ "${_have_tier3_script:-0}" = 1 ] \
        || return 1
    [ -n "${TIER3_PYBIN:-}" ] || find_tier3_python
    [ -n "$TIER3_PYBIN" ]
}

# t2_assemble: build the repository folder tiers 2 and 2b read, for the
# chosen set, in T2_REPO (see the start of this section).  1, with the
# reason said, when they cannot read the set: no pack list they may
# use, not enough free space for the copies, a pack damaged on every
# disc that holds it, the answer s at the disc prompt, or no one here
# to answer it.  q at the prompt stops the run (exit 75), as at tier
# 1's: a resumed run finds the copies made so far.
t2_assemble() {
    if ! t2_list_find; then
        printf '[tier 2] skipped: tiers 2 and 2b cannot read this backup set:\n' >&2
        printf '         %s.\n' "$T2_LIST_WHY" >&2
        return 1
    fi
    if [ -z "$T2_DIR" ] || ! mkdir -p "$T2_DIR" 2>/dev/null; then
        printf '[tier 2] skipped: there is no folder to put the backup set together in\n' >&2
        return 1
    fi
    T2_REPO="$T2_DIR/${REPO##*/}"
    rm_tree "$T2_REPO" || true
    mkdir -p "$T2_REPO"
    # The list goes with them: the disc it is on may be taken out at the
    # disc prompt.  snapshots/ is $REPO's: tiers 2 and 2b restore the
    # snapshot the run named (t2_list_find checked that the list's folder
    # holds each of them, so its index has what they need).
    for _ta_e in config keys index snapshots LCSAS_PACKS.txt; do
        _ta_from="$T2_META"
        [ "$_ta_e" != snapshots ] || _ta_from="$REPO"
        if ! cp -R "$_ta_from/$_ta_e" "$T2_REPO/" 2>/dev/null; then
            printf '[tier 2] skipped: could not copy %s of the backup set from %s\n' \
                   "$_ta_e" "$_ta_from" >&2
            return 1
        fi
    done
    # Writable first: keys/ copied off a disc can be read-only, and the
    # keys added below would then be refused.
    make_writable "$T2_REPO"
    if [ "$T2_META" != "$REPO" ]; then
        # The list speaks for the snapshots beside it through the index
        # beside it, so the index comes from its folder; the snapshots
        # are $REPO's (each of them is there too, t2_covers); the keys of
        # the folder in use are added (keys are only ever added), so the
        # password checked still opens it.
        printf '[tier 2] the pack list is in %s: tiers 2 and 2b read the\n' "$T2_META" >&2
        printf '         backup set'"'"'s index from there, not from %s\n' \
               "$REPO" >&2
        [ ! -d "$REPO/keys" ] || cp -R "$REPO/keys/." "$T2_REPO/keys/" 2>/dev/null || true
        make_writable "$T2_REPO"
    fi
    T2_LIST="$T2_REPO/LCSAS_PACKS.txt"
    t2_hasher
    # The pack cache gets only copies whose SHA-256 was checked: tiers 1
    # and 3 trust what is in it.
    if [ -n "${LCSAS_PACK_CACHE_DIR:-}" ] && [ -n "$T2_HASH" ]; then
        _ta_dest="$LCSAS_PACK_CACHE_DIR"
    else
        _ta_dest="$T2_DIR/packs"
    fi
    _ta_plan="$T2_DIR/.plan"
    rm -f "$T2_DIR/.bad" "$T2_DIR/.unread" "$T2_DIR/.damaged"
    t2_scan "$_ta_plan" || { t2_unread; return 1; }
    # Every pack in the cache or on a disc in a drive: read in place, not
    # checked first (it would read every disc twice); see t2_recheck.
    T2_IN_PLACE=1
    if ! awk -F'\t' '$4 == "" { exit 1 }' "$_ta_plan"; then
        T2_IN_PLACE=0
        # Some are on discs not in a drive.  With no one to put them in,
        # nothing is copied.
        if ! is_interactive; then
            t2_ask "$_ta_plan" || true
            return 1
        fi
        _ta_n="$(awk 'END { print NR }' "$_ta_plan")"
        # The packs not in the cache yet, all copied there: room for
        # them.  %.0f, not %d: busybox awk's %d wraps above 2^31.  The
        # set's own size (every pack) is the least the restored files
        # take.
        _ta_kb="$(T2_C="${LCSAS_PACK_CACHE_DIR:-}" T2_O="$T2_DIR/packs" awk -F'\t' '
            { all += ($2 + 1023) / 1024 }
            $4 == "" || ($4 != ENVIRON["T2_C"] && $4 != ENVIRON["T2_O"]) {
                kb += ($2 + 1023) / 1024; n++ }
            END { printf "%.0f %.0f %.0f\n", kb, n, all }' "$_ta_plan")"
        _ta_set_kb="${_ta_kb##* }"; _ta_kb="${_ta_kb% *}"
        _ta_copy_n="${_ta_kb#* }"; _ta_kb="${_ta_kb% *}"
        if [ "${LCSAS_SKIP_SPACE_CHECK:-0}" != 1 ]; then
            _ta_free="$(free_kb_for "$_ta_dest")"
            case "$_ta_free" in
                ''|*[!0-9]*) ;;
                *)
                    if [ "$_ta_free" -lt "$_ta_kb" ]; then
                        printf '[tier 2] skipped: tiers 2 and 2b need about %s free at %s\n' \
                               "$(human_kb "$_ta_kb")" "$_ta_dest" >&2
                        printf '         to copy %s pack(s) of the backup set off the discs; only %s\n' \
                               "$_ta_copy_n" "$(human_kb "$_ta_free")" >&2
                        printf '         is free.\n' >&2
                        return 1
                    fi
                    # The restore folder on the same disk (as #660 sees
                    # it): the copies and the restored files share it.
                    _ta_t_dev="$(fs_dev_for "$RESTORE_FOLDER")"
                    if [ -n "$_ta_t_dev" ] && [ "$_ta_t_dev" = "$(fs_dev_for "$_ta_dest")" ] \
                       && [ "$_ta_free" -lt $(( _ta_kb + _ta_set_kb )) ]; then
                        printf '[tier 2] warning: the copies leave about %s free at %s,\n' \
                               "$(human_kb "$(( _ta_free - _ta_kb ))")" "$_ta_dest" >&2
                        printf '         the disk the restore folder is on too.  The restored files\n' >&2
                        printf '         take at least the size of the backup set (about %s), often\n' \
                               "$(human_kb "$_ta_set_kb")" >&2
                        printf '         more: if the disk fills up, the restore stops part-way.\n' >&2
                    fi ;;
            esac
        fi
        if [ -z "$T2_HASH" ]; then
            printf '[tier 2] no sha256sum, shasum or sha256 here: the packs copied off the\n' >&2
            printf '         discs are not checked, and go to %s only\n' "$_ta_dest" >&2
        fi
        printf '[tier 2] rustic and restic need all %s pack(s) of the backup set in one\n' "$_ta_n" >&2
        printf '         place: copying them off the discs (about %s) into %s\n' \
               "$(human_kb "$_ta_kb")" "$_ta_dest" >&2
        while :; do
            t2_copy "$_ta_plan" "$_ta_dest"
            t2_scan "$_ta_plan" || { t2_unread; return 1; }
            awk -F'\t' '$4 == "" { exit 1 }' "$_ta_plan" && break
            t2_dead "$_ta_plan" || return 1
            t2_ask "$_ta_plan" || return 1
            : > "$T2_DIR/.unread"
            t2_scan "$_ta_plan" || { t2_unread; return 1; }
        done
    fi
    t2_link "$_ta_plan"
    rm -f "$_ta_plan" "$T2_DIR/.bad" "$T2_DIR/.unread" "$T2_DIR/.damaged"
    printf '[tier 2] the backup set is put together in %s\n' "$T2_REPO" >&2
    return 0
}

# t2_recheck: after rustic or restic failed on a set read in place
# (#1321): check the SHA-256 of every pack linked, set each copy that is
# damaged or cannot be read aside by its path (.damaged, see t2_scan: a
# second disc of the same label may hold a good one), and link again.  0
# when every pack now has a good copy and a link changed: worth running
# once more.  1 when nothing was bad, when a pack has no good copy in a
# drive, or when it cannot tell.  Once a run: tier 2b gets the new links.
t2_recheck() {
    [ "$T2_IN_PLACE" = 1 ] && [ -n "$T2_HASH" ] || return 1
    T2_IN_PLACE=0
    printf '[tier 2] checking every pack on the discs for damage (SHA-256).  This reads\n' >&2
    printf '         them all again and can take long.\n' >&2
    _tn_plan="$T2_DIR/.plan"; _tn_done="$T2_DIR/.checked"; _tn_todo="$T2_DIR/.tocheck"
    rm -f "$T2_DIR/.bad" "$T2_DIR/.unread" "$T2_DIR/.damaged" "$_tn_done"
    _tn_rc=1; _tn_bad=0
    # Another copy linked instead is checked too, in the next round.
    while t2_scan "$_tn_plan"; do
        awk -F'\t' '$4 == "" { exit 1 }' "$_tn_plan" || break
        printf '' >> "$_tn_done"
        awk -F'\t' 'FILENAME == ARGV[1] { seen[$0] = 1; next }
            !(($1 "\t" $5) in seen) { print $1 "\t" $5 }' \
            "$_tn_done" "$_tn_plan" > "$_tn_todo"
        if [ ! -s "$_tn_todo" ]; then
            [ "$_tn_bad" -eq 0 ] || _tn_rc=0
            break
        fi
        while IFS="$TAB" read -r _tn_id _tn_path; do
            # shellcheck disable=SC2086  # T2_HASH is a command and its flags
            _tn_sum="$($T2_HASH 2>/dev/null < "$_tn_path" | awk '{ print $1; exit }')"
            [ "$_tn_sum" != "$_tn_id" ] || continue
            _tn_bad=$((_tn_bad + 1))
            printf '%s\t%s\n' "$_tn_id" "$_tn_path" >> "$T2_DIR/.damaged"
        done 2>/dev/null < "$_tn_todo"
        cat "$_tn_todo" >> "$_tn_done"
    done
    if [ "$_tn_bad" -eq 0 ]; then
        printf '[tier 2] no damaged pack was found\n' >&2
    else
        printf '[tier 2] damaged or unreadable copies of packs: %s.  ' "$_tn_bad" >&2
        if [ "$_tn_rc" -eq 0 ]; then
            printf 'Each has a good copy too.\n' >&2
            t2_link "$_tn_plan"
        else
            printf 'Not all have a good\n         copy on the discs in the drives.\n' >&2
        fi
    fi
    rm -f "$_tn_plan" "$_tn_done" "$_tn_todo" \
          "$T2_DIR/.bad" "$T2_DIR/.unread" "$T2_DIR/.damaged"
    return "$_tn_rc"
}

# T2_ASK_MAX: about the most disc labels the prompt names.  The labels
# are pooled from every pack not found, so with two collections they are
# of two kinds (PREFIX_MEDIA, the label less its _YYYY_NNNN).  Each kind
# gets its share of T2_ASK_MAX, at least 2, and the slots a kind leaves
# go to the next ones: every kind is named however many discs the
# others have (#1295).  The rest of a kind are counted on a row of their
# own, after every label.
T2_ASK_MAX=8

# t2_ask_rows: the rows of the prompt's label list, one per line, from
# the labels on stdin (sorted, one each): the first labels of each kind,
# then for each kind with more "and N more discs labelled KIND_*".  The
# labels come first, one to a row, as tier 1 has them: the restore
# drivers read the labels up to the first row that is not one.
t2_ask_rows() {
    awk -v max="$T2_ASK_MAX" '
        function kind(l,  k) {
            k = l
            if (sub(/_[0-9]+_[0-9]+$/, "", k)) return k
            return l
        }
        $0 != "" {
            k = kind($0)
            if (!(k in n)) { order[++g] = k; n[k] = 0 }
            n[k]++; lab[k, n[k]] = $0; total++
        }
        END {
            per = int(max / (g ? g : 1)); if (per < 2) per = 2
            spare = max
            for (i = 1; i <= g; i++) {
                k = order[i]; show[k] = (n[k] < per) ? n[k] : per
                spare -= show[k]
            }
            for (i = 1; i <= g && spare > 0; i++) {
                k = order[i]; while (show[k] < n[k] && spare > 0) { show[k]++; spare-- }
            }
            for (i = 1; i <= g; i++) {
                k = order[i]
                for (j = 1; j <= show[k]; j++) print lab[k, j]
            }
            for (i = 1; i <= g; i++) {
                k = order[i]; m = n[k] - show[k]
                if (m == 1) print "and 1 more disc labelled " k "_*"
                else if (m > 1) print "and " m " more discs labelled " k "_*"
            }
        }'
}

# t2_ask PLAN: ask for the discs that hold the packs of PLAN not found,
# with tier 1's disc prompt (disc_locator.c print_prompt: the restore
# drivers read it).  The discs named are those still worth trying (the
# "left" column: not one a copy was found damaged on).  0 at ENTER
# (look again); 1 at s, at the end of the input, or with no one to
# answer (is_interactive).  q stops the run.
t2_ask() {
    _tq_labels="$(awk -F'\t' '$4 == "" {
            n = split($6, l, " "); for (i = 1; i <= n; i++) print l[i] }' "$1" \
        | sort -u)"
    _tq_n="$(awk -F'\t' '$4 == "" { n++ } END { print n + 0 }' "$1")"
    if ! is_interactive; then
        printf '[tier 2] skipped: %s pack(s) of the backup set are on discs not in a drive\n' "$_tq_n" >&2
        printf '         (%s), and no one is here to put them in.\n' \
               "$(printf '%s\n' "$_tq_labels" | awk 'NR > 1 { printf ", " } { printf "%s", $0 }')" >&2
        return 1
    fi
    # #1317: from here on the disc in a drive may be another one
    # (repo_from_copy).
    T2_ASKED=1
    printf '\n[tier 2] %s pack(s) of the backup set are on discs not in a drive.  A disc\n' "$_tq_n" >&2
    printf '         named below that you do not have, or that was never made (a burn\n' >&2
    printf '         session stopped before it was burned), can be skipped with s.\n' >&2
    printf '         A pack may be on more than one disc: any one of them is enough\n' >&2
    printf '         for that pack.  Put in the discs named below that you have; the\n' >&2
    printf '         box asks again for any still needed.\n' >&2
    {
        printf '\n'
        printf '+----------------------------------------------------------+\n'
        printf '| A disc is required for the next file.                    |\n'
        printf '| It is on any disc labelled:                              |\n'
        printf '%s\n' "$_tq_labels" | t2_ask_rows | while IFS= read -r _tq_l; do
            t2_row "$_tq_l"
        done
        printf '|                                                          |\n'
        printf '| Currently searching:                                     |\n'
        _tq_any=""
        _tq_ifs="$IFS"; IFS=":"
        for _tq_p in $LCSAS_MOUNT_DIRS_EFFECTIVE; do
            IFS="$_tq_ifs"
            if [ -n "$_tq_p" ] && [ -d "$_tq_p" ]; then t2_row "$_tq_p"; _tq_any=1; fi
            IFS=":"
        done
        IFS="$_tq_ifs"
        [ -n "$_tq_any" ] || t2_row "(no disc found)"
        printf '|                                                          |\n'
        if [ "$META_IMAGE" = 0 ] && meta_disc_is_live; then
            printf '| Single-drive restore: if your machine has only ONE       |\n'
            printf '| optical drive, eject the META disc first, then           |\n'
            printf '| insert the disc named above into the SAME drive.         |\n'
            printf '|                                                          |\n'
        fi
        printf '| Insert the right disc and press ENTER to retry.          |\n'
        printf '| If you do not have it: type '"'"'s'"'"' then ENTER.  The restore |\n'
        if t2_tier3_here; then
            printf '| goes on with the Python reader (tier 3), which asks for  |\n'
            printf '| the discs file by file.                                  |\n'
        else
            printf '| stops: no other restore program here can read this set.  |\n'
        fi
        printf "| Type 'q' then ENTER to stop for now.                     |\n"
        printf '+----------------------------------------------------------+\n'
        printf '> '
    } >&2
    _tq_ans=""
    IFS= read -r _tq_ans || _tq_ans=s
    case "$_tq_ans" in
        q|Q)
            write_session_log 2 stopped
            printf '[tier 2] stopped at the disc prompt at your request.\n' >&2
            exit 75 ;;
        s|S)
            printf '[tier 2] skipped at your request: tiers 2 and 2b do not run.\n' >&2
            return 1 ;;
    esac
    return 0
}

# ── No-recovery-binary guard (issue #225) ─────────────────────────
#
# Surface the dead-end error BEFORE we prompt for a
# password (otherwise the heir types a secret into the void) and
# BEFORE we walk the rest of the discovery code.  The message lists
# exactly which tier is missing what, includes a distinct exit code
# (64), and points at the manual-restore docs.

EXIT_NO_RECOVERY_BIN=64

# Compute paths the same way the tier-dispatch block does so the
# diagnostic shows the heir the EXACT path the script looked at.
# a_tier_is_here (the newest data disc question, #1171) looks for the
# same files as the probes below: keep the two in step.
# $TARGET is the rust-triple at this point; the caller-supplied target
# directory was renamed to $RESTORE_FOLDER earlier.
_RESTORE_BIN_PROBE="$RECOVERY/bin/$TARGET/lcsas-restore"
_RUSTIC_BIN_PROBE="$RECOVERY/bin/$TARGET/rustic-static"
# On ARMv6 (#803) both stop with an illegal instruction: as if absent.
if [ -n "$OLD_ARM" ]; then _RESTORE_BIN_PROBE=""; _RUSTIC_BIN_PROBE=""; fi

# tier3_python_runs CMD...: 0 when CMD (an interpreter, or the bundled
# musl loader followed by one) starts and is Python 3.10 or newer, the
# oldest Python the tier-3 reader runs on: python_reader.py stops
# at once on an older one (its `sys.version_info < (3, 10)` check in
# src/lcsas/restore/standalone_builder.py; CI compiles the reader with
# Python 3.10, #804).  Otherwise CMD's exit code: 1 when it started but
# is older, else the shell's code for a program that did not start
# (see tier3_py_why).  Being executable is not enough (#714): the bundled
# Linux CPython needs the musl loader (/lib/ld-musl-<arch>.so.1), which
# stock Debian, Ubuntu and Fedora lack, so there it fails with "not
# found".  stdin is closed so a probed program can never eat the
# password line.
tier3_python_runs() {
    "$@" -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
        </dev/null >/dev/null 2>&1
}

# tier3_py_why RC: why an interpreter that tier3_python_runs rejected
# with exit code RC did not do, in words (#804).
tier3_py_why() {
    case "$1" in
        1)   printf 'it is older than Python 3.10' ;;
        126) printf 'this computer cannot run it: a program for another kind of computer, or a damaged file' ;;
        127) case "$TARGET" in
                 *-musl) printf 'the musl loader it needs is missing on this host' ;;
                 *)      printf 'a loader or library it needs is missing on this host' ;;
             esac ;;
        132) printf 'this processor cannot run it (illegal instruction)' ;;
        *)   printf 'it stopped with exit code %s' "$1" ;;
    esac
}

# find_tier3_python: tier 3's interpreter.  In order: the bundled
# CPython on its own (it works on hosts with no Python packaged); the
# bundled CPython through the musl loader the disc carries next to it
# (python/lib/ld-musl-<arch>.so.1, on the musl targets only: musl's
# loader runs the program named as its first argument, so this needs no
# root and nothing installed, #714); then python3 / python on PATH.  The
# first that runs wins.  Sets TIER3_PYBIN (the interpreter; empty: none
# runs), TIER3_PYLOADER (the loader to run it through, else empty),
# TIER3_PY_SKIPPED (a bundled interpreter that is there but did not run,
# else empty), TIER3_PY_WHY (why it did not, in words) and
# TIER3_HOST_OLD (a python3 on PATH that runs but is older than 3.10,
# with its version, else empty).  Used by both the probe below and the
# tier-3 dispatch, so the two always agree.
find_tier3_python() {
    TIER3_PYBIN=""
    TIER3_PYLOADER=""
    TIER3_PY_SKIPPED=""
    TIER3_PY_WHY=""
    TIER3_HOST_OLD=""
    for _t3_cand in \
        "$RECOVERY/bin/$TARGET/python/bin/python3" \
        "$RECOVERY/bin/$TARGET/python/python.exe" \
        "$RECOVERY/bin/$TARGET/python/bin/python"; do
        [ -e "$_t3_cand" ] || continue
        if [ -n "$OLD_ARM" ]; then
            # Built for ARMv7: on ARMv6 it stops with an illegal
            # instruction (#803).  Not even tried.
            _t3_why="it needs an ARMv7 or newer processor"
        elif [ ! -x "$_t3_cand" ]; then
            _t3_why="it is not executable here: no run permission, or a folder mounted noexec"
        else
            _t3_rc=0
            tier3_python_runs "$_t3_cand" || _t3_rc=$?
            if [ "$_t3_rc" -eq 0 ]; then
                TIER3_PYBIN="$_t3_cand"; return 0
            fi
            _t3_why="$(tier3_py_why "$_t3_rc")"
            for _t3_ld in "$RECOVERY/bin/$TARGET/python/lib/"ld-musl-*.so.1; do
                [ -e "$_t3_ld" ] || continue
                if [ ! -x "$_t3_ld" ]; then
                    _t3_why="$_t3_why; its bundled musl loader $_t3_ld is not executable here"
                    continue
                fi
                if tier3_python_runs "$_t3_ld" "$_t3_cand"; then
                    TIER3_PYBIN="$_t3_cand"; TIER3_PYLOADER="$_t3_ld"; return 0
                fi
                _t3_why="not even through its bundled musl loader"
            done
        fi
        if [ -z "$TIER3_PY_SKIPPED" ]; then
            TIER3_PY_SKIPPED="$_t3_cand"; TIER3_PY_WHY="$_t3_why"
        fi
    done
    for _t3_cand in python3 python; do
        command -v "$_t3_cand" >/dev/null 2>&1 || continue
        _t3_rc=0
        tier3_python_runs "$_t3_cand" || _t3_rc=$?
        if [ "$_t3_rc" -eq 0 ]; then
            TIER3_PYBIN="$_t3_cand"; return 0
        fi
        if [ "$_t3_rc" -eq 1 ] && [ -z "$TIER3_HOST_OLD" ]; then
            _t3_ver="$("$_t3_cand" -c 'import sys; print("%d.%d" % sys.version_info[:2])' \
                        </dev/null 2>/dev/null || true)"
            TIER3_HOST_OLD="$_t3_cand${_t3_ver:+ (Python $_t3_ver)}"
        fi
    done
    return 0
}

# tier3_none_why: say, one line each, why no Python can run tier 3:
# the bundled one (when it is there) and the one on PATH.  PREFIX
# starts each line.
tier3_none_why() {
    if [ -n "$TIER3_PY_SKIPPED" ]; then
        printf '%sthe bundled Python %s cannot run on this host\n' "$1" "$TIER3_PY_SKIPPED"
        printf '%s(%s), and no working python3 on PATH.\n' "$1" "$TIER3_PY_WHY"
    else
        printf '%sno bundled Python at %s/bin/%s/python/,\n' "$1" "$RECOVERY" "$TARGET"
        printf '%sand no working python3 on PATH.\n' "$1"
    fi
    if [ -n "$TIER3_HOST_OLD" ]; then
        printf '%s%s is there, but the reader needs Python 3.10 or newer.\n' \
               "$1" "$TIER3_HOST_OLD"
    fi
}

# Probe tier 3 (CPython + python_reader.py) availability using
# the same search rules as the tier-3 dispatch block far below (the
# interpreter through find_tier3_python, after the tier-2b probe; the
# script through find_reader_script).
_have_tier3_python=0
_have_tier3_script=0
_tier3_pybin_probe=""
_tier3_script_probe=""
TIER3_PY_SKIPPED=""
TIER3_PY_WHY=""
TIER3_HOST_OLD=""
if [ "${LCSAS_ALLOW_PYTHON_TIER:-1}" = "1" ]; then
    if _tier3_script_probe="$(find_reader_script)"; then _have_tier3_script=1; fi
fi

# Probe tier 2b (stock restic / rustic) availability -- the per-target
# bundled binary, then any restic/rustic on PATH.  Counted by presence
# (like tier 2) so the "no recovery binary" guard never fires when a
# stock reader is available to drive the restore.  Tiers 2 and 2b count
# only when they can read the set (#1231): its folder holds its own
# data/, or a data disc's pack list says where every pack is
# (t2_list_find, as t2_assemble looks for it).
_have_stdtool=0
_stdtool_probe=""
for cand in "$RECOVERY/bin/$TARGET/restic" "$RECOVERY/bin/$TARGET/restic.exe"; do
    if [ -x "$cand" ]; then _stdtool_probe="$cand"; _have_stdtool=1; break; fi
done
if [ "$_have_stdtool" = "0" ]; then
    for c in restic rustic; do
        if command -v "$c" >/dev/null 2>&1; then
            _stdtool_probe="$(command -v "$c")"; _have_stdtool=1; break
        fi
    done
fi

_t2_reads=0
if [ -d "$REPO/data" ] || t2_list_find; then _t2_reads=1; fi
_have_t2=0
if [ -x "$_RUSTIC_BIN_PROBE" ] && [ "$_t2_reads" = 1 ]; then _have_t2=1; fi
_have_t2b=0
if [ "$_have_stdtool" = 1 ] && [ "$_t2_reads" = 1 ]; then _have_t2b=1; fi

# Tier 3's interpreter is started only when no other tier is here, so
# the guard below depends on it: a restore that tier 1 can do never
# starts Python.
if [ "${LCSAS_ALLOW_PYTHON_TIER:-1}" = "1" ] \
   && [ ! -x "$_RESTORE_BIN_PROBE" ] && [ "$_have_t2" = "0" ] \
   && [ "$_have_t2b" = "0" ]; then
    find_tier3_python
    if [ -n "$TIER3_PYBIN" ]; then
        _tier3_pybin_probe="$TIER3_PYBIN"; _have_tier3_python=1
    fi
fi

if [ ! -x "$_RESTORE_BIN_PROBE" ] \
   && [ "$_have_t2" = "0" ] \
   && [ "$_have_t2b" = "0" ] \
   && { [ "$_have_tier3_python" = "0" ] || [ "$_have_tier3_script" = "0" ]; }
then
    if [ -n "$OLD_ARM" ]; then
        {
            # #803: the disc is fine; this computer is too old for it.
            printf 'ERROR: nothing on this disc can run on this computer.\n'
            printf 'Its ARMv6 processor (%s) is too old for the recovery programs,\n' "$MACHINE"
            printf 'which need ARMv7 or newer (a Raspberry Pi 2 or newer will do).\n'
            if [ "${LCSAS_ALLOW_PYTHON_TIER:-1}" != "1" ]; then
                printf 'The Python reader (tier 3) is turned off: LCSAS_ALLOW_PYTHON_TIER=0.\n'
            elif [ "$_have_tier3_script" = "0" ]; then
                printf 'The Python reader python_reader.py is not found near %s.\n' "$RECOVERY"
            else
                printf 'The Python reader (tier 3) needs Python 3.10 or newer on this\n'
                printf 'computer: install python3, then run this again.\n'
                tier3_none_why '  '
            fi
            printf 'Or restore on a newer computer.\n'
            printf '\n'
            printf 'Exit code %d = no_recovery_binary_available.\n' \
                   "$EXIT_NO_RECOVERY_BIN"
        } >&2
        exit "$EXIT_NO_RECOVERY_BIN"
    fi
    if [ -s "$_RESTORE_BIN_PROBE" ] \
       || { [ -s "$_RUSTIC_BIN_PROBE" ] && [ ! -x "$_RUSTIC_BIN_PROBE" ]; }; then
        {
            # #496: the binaries are here but this computer won't run
            # them from this folder (FAT/exFAT copy without executable
            # bits, or a noexec mount, with no runnable copy possible).
            printf 'ERROR: the recovery programs are on this disc, but this computer\n'
            printf 'will not run them from %s\n' "$RECOVERY/bin/$TARGET"
            printf '(a USB-stick copy without "executable" permissions, or a folder\n'
            printf 'mounted "noexec").  The disc itself is fine.  Copy the disc to\n'
            printf 'your home folder and run the copy:\n\n'
            printf '    cp -R <this disc> ~/lcsas-meta\n'
            printf '    chmod -R u+x ~/lcsas-meta/recovery/bin\n'
            printf '    sh ~/lcsas-meta/restore.sh\n\n'
            printf 'Exit code %d = no_recovery_binary_available.\n' \
                   "$EXIT_NO_RECOVERY_BIN"
        } >&2
        exit "$EXIT_NO_RECOVERY_BIN"
    fi
    if [ "$LIST_SNAPSHOTS" = 1 ] \
       && { [ -x "$_RUSTIC_BIN_PROBE" ] || [ "$_have_stdtool" = 1 ]; }; then
        # #1276: rustic or restic is here, but neither lists snapshots,
        # so no data disc would help: the list step's words, and its exit
        # (restore.bat's too), not the advice to put one in.
        printf 'No reader here can list them (see RESTORE.txt, LIST AVAILABLE SNAPSHOTS).\n' >&2
        exit 1
    fi
    {
        if [ -x "$_RUSTIC_BIN_PROBE" ] || [ "$_have_stdtool" = 1 ]; then
            printf 'ERROR: no restore program here can read this backup set.\n'
        else
            printf 'ERROR: META disc lacks all recovery binaries -- check disc integrity.\n'
        fi
        printf '\n'
        printf 'Missing components (no tier is runnable on this host):\n'
        printf '  tier 1: %s -- not executable\n' "$_RESTORE_BIN_PROBE"
        if [ -x "$_RUSTIC_BIN_PROBE" ]; then
            printf '  tier 2: %s cannot read this backup set:\n' "$_RUSTIC_BIN_PROBE"
            printf '          %s\n' "$T2_LIST_WHY"
        else
            printf '  tier 2: %s -- not executable\n' "$_RUSTIC_BIN_PROBE"
        fi
        if [ "$_have_stdtool" = 1 ]; then
            printf '  tier 2b: %s cannot read this backup set:\n' "$_stdtool_probe"
            printf '           %s\n' "$T2_LIST_WHY"
        else
            printf '  tier 2b: no stock restic/rustic (bundled or on PATH)\n'
        fi
        if [ "${LCSAS_ALLOW_PYTHON_TIER:-1}" != "1" ]; then
            printf '  tier 3: disabled by LCSAS_ALLOW_PYTHON_TIER=0\n'
        else
            if [ "$_have_tier3_python" = "0" ]; then
                printf '  tier 3:\n'
                tier3_none_why '    '
            fi
            if [ "$_have_tier3_script" = "0" ]; then
                printf '  tier 3: python_reader.py not found near '
                printf '%s\n' "$RECOVERY"
            fi
        fi
        printf '\n'
        if [ -x "$_RUSTIC_BIN_PROBE" ] || [ "$_have_stdtool" = 1 ]; then
            # #1231: rustic or restic is here, but they need the set's
            # pack list, which is on the data discs written since rc16.
            printf 'Tiers 2 and 2b go by the backup set'"'"'s pack list, which is on the\n'
            printf 'data discs written since rc16.  Put in the newest data disc and run\n'
            printf 'this again, or make tier 3 work here (Python 3.10 or newer).  See\n'
            printf '%s/docs/RESTORE.txt for manual restore instructions.\n' "$RECOVERY"
        else
            printf 'This META disc cannot be used to restore.  Try another\n'
            printf 'META disc: the newest one first, then the one burned\n'
            printf 'closest in date to the data discs.  If none works, see\n'
            printf '%s/docs/RESTORE.txt for manual restore instructions.\n' "$RECOVERY"
        fi
        printf '\n'
        printf 'Exit code %d = no_recovery_binary_available.\n' \
               "$EXIT_NO_RECOVERY_BIN"
    } >&2
    exit "$EXIT_NO_RECOVERY_BIN"
fi

# (NL, the separator of the tier argument lists below, is set with the
# discovery helpers above.)

# Optional --catalog if a catalog.db is present somewhere reachable.
# Used for human-readable volume hints in prompts, and by the free-
# space preflight below [FMA-09] (which is why this block runs BEFORE
# the password prompt).
#
# The meta disc deliberately carries NO catalog.db (it would always be
# stale at burn time -- see src/lcsas/meta/builder.py).  So we scan
# every currently-mounted data disc and pick the FRESHEST catalog by
# mtime, falling back to the recovery tree if nothing better is found.
CATALOG_ARG=""
catalog_pick=""
catalog_pick_mtime=0
catalog_consider() {
    # Note the explicit `return 0` -- under `set -e` an implicit
    # return after a failed test would propagate as a non-zero exit.
    [ -f "$1" ] || return 0
    mt="$(file_mtime "$1")"
    if [ "$mt" -gt "$catalog_pick_mtime" ]; then
        catalog_pick="$1"
        catalog_pick_mtime="$mt"
    fi
    return 0
}
# Local recovery-tree candidates (last resort).  The copy an earlier
# run left in the tools folder comes first: a resumed run with no disc
# in the drive still names the discs in its prompts.
for cand in ${STATE_DIR:+"$STATE_DIR/catalog.db"} "$RECOVERY/catalog.db" \
            "$REPO/catalog.db" "$RECOVERY/../catalog.db"; do
    catalog_consider "$cand"
done
# Mounted discs: the walk repo discovery does.  This used its own fixed
# list (/Volumes/* /media/$USER/* /media/* /mnt/*), so it missed
# /run/media/$USER/* (udisks2 automounts on Fedora, Arch, ...) and a
# disc at /mnt itself (#412): no catalog, so no disc-swap hints and no
# size for the free-space preflight.
while IFS= read -r mnt; do
    [ -n "$mnt" ] || continue
    disc_foreign "$mnt" && continue
    catalog_consider "$mnt/catalog.db"
done <<EOF
$(each_mount_dir)
EOF
# #610: tier 1 keeps its --catalog file open for the whole run, so a
# catalog.db on a disc held that disc in the drive.  Tier 1 gets a COPY
# in the tools folder instead, never a path on a disc.  cp -p keeps the
# mtime: tier 1 never swaps to a catalog older than this one, and the
# stale-locator check below compares it.
catalog_local=""
if [ -n "$catalog_pick" ] && [ -n "$STATE_DIR" ]; then
    catalog_local="$(cd "$STATE_DIR" && pwd -P)/catalog.db"
    _cat_src="$(cd "$(dirname "$catalog_pick")" && pwd -P)/$(basename "$catalog_pick")"
    if [ "$_cat_src" != "$catalog_local" ]; then
        _cat_kb="$(du -sk "$catalog_pick" 2>/dev/null | awk '{print $1}')"
        printf '[lcsas-restore] copying the catalog (about %s) from %s\n' \
               "$(human_kb "${_cat_kb:-0}")" "$catalog_pick" >&2
        rm -f "$catalog_local"
        cp -p "$catalog_pick" "$catalog_local" 2>/dev/null \
            || { rm -f "$catalog_local"; catalog_local=""; }
    fi
fi
if [ -n "$catalog_local" ]; then
    CATALOG_ARG="--catalog$NL$catalog_local"
    printf '[lcsas-restore] using catalog %s (a copy in %s)\n' "$catalog_pick" "$STATE_DIR" >&2
elif [ -n "$catalog_pick" ]; then
    printf '[lcsas-restore] could not copy the catalog %s, so the\n' "$catalog_pick" >&2
    printf '                disc prompts will not name the discs.\n' >&2
fi

# If the heir is using a persistent (non-auto) pack cache, the
# locator-catalog cached there may be stale when the source catalog
# advances (e.g. a new data disc was added to the archive).  Delete
# the stale copy so the binary re-derives it from the fresh catalog.
if [ -n "${LCSAS_PACK_CACHE_DIR:-}" ] && [ -n "$catalog_pick" ]; then
    _loc_cache="$LCSAS_PACK_CACHE_DIR/.locator-catalog.db"
    if [ -f "$_loc_cache" ]; then
        if [ "$catalog_pick_mtime" -gt "$(file_mtime "$_loc_cache")" ]; then
            printf '[lcsas-restore] catalog advanced; discarding stale locator cache\n' >&2
            rm -f "$_loc_cache"
        fi
    fi
fi

# ram_warning FOLDER FSTYPE [ASKED]: the box that says FOLDER is in RAM
# (BOOT-05).  ASKED: at the folder question, where another folder is
# asked for next: the box does not tell how to run the script again.
ram_warning() {
    {
        printf '==========================================================\n'
        printf '  WARNING: the restore target\n'
        printf '      %s\n' "$1"
        printf '  is on a RAM-backed filesystem (%s).  Restored files\n' "$2"
        printf '  WILL BE LOST when this computer powers off or reboots.\n'
        if [ -z "${3:-}" ]; then
            printf '  Choose a real disk instead, e.g.:\n'
            printf '      sh restore.sh --restore-folder /media/<your-usb-drive>/restored\n'
        fi
        printf '==========================================================\n'
    } >&2
}
# RAM_OK_DIR: a folder in RAM the reader said yes to at ask_folder.
RAM_OK_DIR=""

# ── The restore folder (#926) ─────────────────────────────────────
#
# typed_path ANSWER: the path an answer means (#1227).  A folder dragged
# into the terminal window comes in quotes, or with a backslash before
# each space and sign, and with a space after it.
typed_path() {
    _tp="$(printf '%s\n' "$1" | LC_ALL=C sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
    case "$_tp" in
        "'"*"'"|'"'*'"')
            _tp="${_tp#?}"
            _tp="${_tp%?}"
            # Inside single quotes a terminal types a ' as '\''.
            printf '%s\n' "$_tp" | LC_ALL=C sed "s/'\\\\''/'/g" ;;
        *)
            printf '%s\n' "$_tp" | LC_ALL=C sed 's/\\\(.\)/\1/g' ;;
    esac
}

# ask_folder QUESTION DEFAULT QUIT: ask for a folder until the answer is
# a full path outside the tools folder.  ENTER is DEFAULT; ~ and ~/...
# are the home folder; quotes and backslashes of a dragged folder go
# (typed_path).  Sets ASK_DIR; returns 1 on Q or the end of the input
# (QUIT says what Q does).
ask_folder() {
    while :; do
        printf '%s (ENTER: %s; Q then ENTER: %s): ' "$1" "$2" "$3" >&2
        ASK_DIR=""
        IFS= read -r ASK_DIR || return 1
        ASK_DIR="$(typed_path "$ASK_DIR")"
        # shellcheck disable=SC2088  # a typed "~/": the text, not a path
        case "$ASK_DIR" in
            q|Q)  return 1 ;;
            '')   ASK_DIR="$2" ;;
            '~')  ASK_DIR="${HOME:-}" ;;
            '~/'*) ASK_DIR="${HOME:-}/${ASK_DIR#'~/'}" ;;
        esac
        case "$ASK_DIR" in
            /?*) ;;
            *)
                printf 'Type the full path of the folder, starting with / or ~/.\n' >&2
                continue ;;
        esac
        _af_probe="$(space_probe_dir "$ASK_DIR")"
        if [ -n "$STATE_DIR" ] && [ -n "$_af_probe" ] \
           && path_inside "$_af_probe" "$STATE_DIR"; then
            printf 'That folder is inside the tools folder %s, which is\n' "$STATE_DIR" >&2
            printf 'deleted at the end.  Choose a folder outside it.\n' >&2
            continue
        fi
        _af_why="$(folder_problem "$ASK_DIR")"
        if [ -n "$_af_why" ]; then
            printf 'Cannot restore into %s: %s.\n' "$ASK_DIR" "$_af_why" >&2
            printf 'Choose another folder.\n' >&2
            continue
        fi
        # #1195: a folder in RAM is said here, where another can be
        # typed, not after the password.  (LCSAS_ALLOW_ and
        # LCSAS_FORBID_TMPFS_RESTORE_FOLDER are for runs with nobody to
        # ask: the guard below.)
        _af_ram=""
        [ -z "$_af_probe" ] || _af_ram="$(ram_fstype "$_af_probe")"
        if [ -n "$_af_ram" ] \
           && [ "${LCSAS_ALLOW_TMPFS_RESTORE_FOLDER:-0}" != 1 ] \
           && [ "${LCSAS_FORBID_TMPFS_RESTORE_FOLDER:-0}" != 1 ]; then
            ram_warning "$ASK_DIR" "$_af_ram" asked
            printf 'Continue restoring into RAM anyway? [y/N] ' >&2
            _af_ans=""
            IFS= read -r _af_ans || _af_ans=""
            case "$_af_ans" in
                y|Y|yes|YES|Yes) RAM_OK_DIR="$ASK_DIR" ;;
                *)
                    printf 'Choose another folder.\n' >&2
                    continue ;;
            esac
        fi
        return 0
    done
}

# With no --restore-folder, the set is known now, so the folder is
# settled before the space check and the password, where restore.bat
# asks it.  The default is ~/restored, not /tmp/restored: /tmp is in RAM
# on many live systems, and the files would go at the next reboot.
LIST_DIR=""
if [ "$LIST_SNAPSHOTS" = 1 ]; then
    # --list-snapshots (#966): nothing is restored, so no folder is
    # asked for; an empty temporary one stands in, and goes at the end.
    LIST_DIR="$(mktemp -d "${TMPDIR:-/tmp}/lcsas-list.XXXXXX" 2>/dev/null)" || LIST_DIR=""
    if [ -z "$LIST_DIR" ]; then
        printf 'Cannot make a temporary folder in %s.\n' "${TMPDIR:-/tmp}" >&2
        exit 1
    fi
    RESTORE_FOLDER="$LIST_DIR"
    LCSAS_SKIP_SPACE_CHECK=1
fi
if [ -z "$RESTORE_FOLDER" ]; then
    if [ -n "${HOME:-}" ]; then
        _rf_default="${HOME%/}/restored"
    else
        _rf_default="/tmp/restored"
    fi
    if [ "${LCSAS_ANOTHER_PASS:-0}" = 1 ] && [ -n "${LCSAS_NEXT_FOLDER:-}" ]; then
        # The next backup set, chosen above (#984): by default a NEW
        # folder beside the first one, named after the set (#1008:
        # <first folder>-<set>, as restore.bat's <folder>-<set>; it was
        # <first folder>-2).  Q, or the end of the input, restores no
        # other set.
        _rf_default="$LCSAS_NEXT_FOLDER-$(set_folder_name "$REPO")"
        if is_interactive; then
            if ! ask_folder 'Folder to restore it into' "$_rf_default" 'no other set'; then
                another_pass_done
            fi
            RESTORE_FOLDER="$ASK_DIR"
        else
            RESTORE_FOLDER="$_rf_default"
        fi
    elif is_interactive; then
        if ! ask_folder 'Restore to which folder?' "$_rf_default" 'stop'; then
            printf 'Stopped at your request.\n' >&2
            exit "$EXIT_USER_ABORT"
        fi
        RESTORE_FOLDER="$ASK_DIR"
    else
        RESTORE_FOLDER="$_rf_default"
    fi
    printf '[restore.sh] restore folder: %s\n' "$RESTORE_FOLDER" >&2
fi

# ── Free-space preflight [FMA-09] ─────────────────────────────────
#
# The burn side checks staging-area space before writing a byte; mirror
# that on the restore side BEFORE the password / disc prompts so a
# too-small target fails in one obvious line, not via ENOSPC after a
# long disc-swapping session.  Required bytes come from the catalog,
# through tier 1's --list-pending-packs --repo-id on every computer
# (#951: one answer, whether or not it has a sqlite3 command): the
# chosen set's packs, each counted once however many discs hold it
# (#798: the set's metadata/<id> folder name is its packs.repo_id).
# When tier 1 knows no pack of that id (an older disc names its folders
# by set name), it sizes the whole archive, every set on the discs.
# When tier 1 cannot read the catalog, the script says it could not work
# out the size; with no catalog or no tier 1 the check is SKIPPED --
# never block a restore on a missing convenience tool.
# Any size is an estimate, so a short disk asks the reader, when there
# is one, whether to carry on; with nobody to ask, or any answer but y,
# the run stops (exit 1), as restore.bat does.  The pack cache needs
# about that size too: packs
# accumulate in it while the restore writes the target.  When the
# target and the cache share a filesystem (the default: both under
# the home folder) that filesystem needs the SUM of the two (#660);
# on two filesystems each needs its own share.  A restore that carries
# on counts what it already wrote: the packs in the cache, and the
# files in a target that holds the marker of an earlier restore.
# LCSAS_SKIP_SPACE_CHECK=1 bypasses the whole check.

free_kb_for() {
    # Available KB on the filesystem holding "$1"; empty if unknown.
    _fk_dir="$(space_probe_dir "$1")"
    [ -n "$_fk_dir" ] || return 0
    df -Pk "$_fk_dir" 2>/dev/null | awk 'NR==2 { print $4 }'
    return 0
}

fs_dev_for() {
    # df mount point of "$1": the target and the cache are on the same
    # filesystem when df names the same mount point for both.  Not the
    # device column, which is "tmpfs" for every tmpfs (#660).
    _fd_dir="$(space_probe_dir "$1")"
    [ -n "$_fd_dir" ] || return 0
    df -Pk "$_fd_dir" 2>/dev/null \
        | awk 'NR==2 { for (i = 1; i <= 5; i++) sub(/^[^ ]+ +/, ""); print }'
    return 0
}

used_kb_in() {
    # KB already used under "$1" (0 when it does not exist).
    _uk=0
    if [ -d "$1" ]; then
        _uk="$(du -sk "$1" 2>/dev/null | awk 'NR==1 { print $1 }')"
        case "$_uk" in ''|*[!0-9]*) _uk=0 ;; esac
    fi
    printf '%s\n' "$_uk"
}

# pending_kb [--repo-id ID]: KB of the packs tier 1's --list-pending-packs
# counts (of set ID, or of the whole archive): "none" when it counts no
# pack, nothing when it prints no total (it could not read the catalog).
# The total line: "Total: 4 packs, 0.2 MB. They are on 2 discs; ..." (MB
# of 1000000 bytes).  Its output is captured: it must not reach the
# reader's terminal.  Tier 1 wants --repo and --password-file even here,
# where it reads neither (#535); the password is not asked for yet, so
# /dev/null.
pending_kb() {
    "$_RESTORE_BIN_PROBE" --repo "$REPO" --password-file /dev/null \
            --catalog "${catalog_local:-$catalog_pick}" \
            --list-pending-packs "$@" 2>/dev/null </dev/null \
        | awk '/^Total:/ {
              if ($2 + 0 <= 0) { print "none"; exit }
              for (i = 3; i < NF; i++)
                  if ($(i+1) ~ /^MB/) { printf "%.0f\n", $i * 1000000 / 1024; exit }
          }' || true
}

still_needed_kb() {
    # required_kb less the "$1" KB already there, never below 0.
    if [ "$1" -ge "$required_kb" ]; then echo 0
    else echo $(( required_kb - $1 )); fi
}

space_short() {
    # space_short DIR NEED_KB: say so and set space_fail when the
    # filesystem holding DIR has less than NEED_KB free.  Returns 1
    # when it is short.  Free space that cannot be read is not short.
    _ss_free="$(free_kb_for "$1")"
    case "$_ss_free" in ''|*[!0-9]*) return 0 ;; esac
    [ "$_ss_free" -lt "$2" ] || return 0
    printf 'restore.sh: Need about %s free at %s; only %s available.\n' \
           "$(human_kb "$2")" "$1" "$(human_kb "$_ss_free")" >&2
    space_fail=1
    return 1
}

if [ "${LCSAS_SKIP_SPACE_CHECK:-0}" != "1" ]; then
    required_kb=0
    # 1 when the size counts every backup set on the discs.
    _sp_whole=""
    _tenant="$(basename "$REPO")"
    if [ -n "$catalog_pick" ] && [ -x "$_RESTORE_BIN_PROBE" ]; then
        _sp_kb="$(pending_kb --repo-id "$_tenant")"
        if [ "$_sp_kb" = "none" ]; then
            _sp_kb="$(pending_kb)"
            case "$_sp_kb" in
                none) _sp_kb=0 ;;
                ?*) _sp_whole=1 ;;
            esac
        fi
        if [ -z "$_sp_kb" ]; then
            printf 'restore.sh: could not work out the size of this restore: the\n' >&2
            printf 'catalog cannot be read.  The free space is not checked.\n' >&2
        fi
        required_kb="${_sp_kb:-0}"
    fi
    if [ "$required_kb" -gt 0 ]; then
        mkdir -p "$RESTORE_FOLDER" 2>/dev/null || true
        space_fail=0
        # What each still needs: the restored files (less those an
        # earlier restore into this folder already wrote) and the pack
        # cache (less the packs already in it).
        _sp_t_used=0
        if [ -f "$RESTORE_FOLDER/.lcsas-restore-marker" ]; then
            _sp_t_used="$(used_kb_in "$RESTORE_FOLDER")"
        fi
        _sp_t_need="$(still_needed_kb "$_sp_t_used")"
        _sp_c_dir="${LCSAS_PACK_CACHE_DIR:-}"
        _sp_c_need=0
        if [ -n "$_sp_c_dir" ]; then
            _sp_c_need="$(still_needed_kb "$(used_kb_in "$_sp_c_dir")")"
        fi
        _sp_t_dev="$(fs_dev_for "$RESTORE_FOLDER")"
        _sp_c_dev=""
        [ -z "$_sp_c_dir" ] || _sp_c_dev="$(fs_dev_for "$_sp_c_dir")"
        if [ -n "$_sp_c_dir" ] && [ -n "$_sp_t_dev" ] \
           && [ "$_sp_t_dev" = "$_sp_c_dev" ]; then
            # One filesystem holds both: it needs the sum (#660).
            if ! space_short "$RESTORE_FOLDER" "$(( _sp_t_need + _sp_c_need ))"; then
                printf '    (%s for the restored files and %s for the pack\n' \
                       "$(human_kb "$_sp_t_need")" "$(human_kb "$_sp_c_need")" >&2
                printf '    cache at %s, on the same disk.)\n' "$_sp_c_dir" >&2
            fi
        else
            space_short "$RESTORE_FOLDER" "$_sp_t_need" || true
            if [ -n "$_sp_c_dir" ]; then
                space_short "$_sp_c_dir" "$_sp_c_need" || true
            fi
        fi
        if [ "$space_fail" = "1" ]; then
            {
                if [ -n "$_sp_whole" ]; then
                    printf 'That size counts every backup set on these discs, not only\n'
                    printf '%s, so the set you chose may need less.\n' "$SET_NAME"
                else
                    printf 'That size is an estimate from the catalog, and the restore\n'
                    printf 'may need less.\n'
                fi
            } >&2
            _sp_ans=""
            if is_interactive; then
                printf 'You can carry on, but if the disk fills up the restore stops\n' >&2
                printf 'part-way.  Carry on anyway? [y/N] ' >&2
                IFS= read -r _sp_ans || _sp_ans=""
            fi
            case "$_sp_ans" in
                y|Y|yes|YES|Yes) ;;
                *)
                    printf 'Not enough free space for this restore; nothing of this backup set was restored.\n' >&2
                    printf 'Free space or choose a different --restore-folder, then re-run.\n' >&2
                    printf '(set LCSAS_SKIP_SPACE_CHECK=1 to bypass this check.)\n' >&2
                    exit 1 ;;
            esac
        fi
    fi
fi

# ── Non-empty-target guard [UX-07] ────────────────────────────────
#
# Writing into a folder that already holds the heir's OWN files (same
# names) silently overwrites live data with decades-old archive
# content -- the one place in the journey where a confused heir
# loses CURRENT data rather than just failing a restore.  Warn here,
# BEFORE the password prompt, so the heir is stopped before typing a
# secret.
#
# A hard refusal would be wrong: re-running into the SAME target is the
# supported way to resume an interrupted restore (RESTORE.txt RETRY
# SAFETY -- idempotent resume).  So we warn only when the target is
# non-empty AND lacks our marker file.  After confirmation/creation we
# drop a hidden marker, so every subsequent re-run is silent.  The
# marker names the backup sets restored into the folder, one id a line:
# another set restored on top of one would keep (same size) or overwrite
# (other size) the first set's files with no word, so a folder that
# holds ANOTHER set's restore is warned about too.  An empty marker (an
# older restore.sh, or restore.bat) names no set and stays silent.
# (EXIT_USER_ABORT, 65, is set with the discovery helpers above.)
SET_ID="${REPO##*/}"
MARKER="$RESTORE_FOLDER/.lcsas-restore-marker"

# The tools folder (or this run's temporary one) is deleted when the
# restore is done, so the restored files must not go inside it (C6).
_tg_probe="$(space_probe_dir "$RESTORE_FOLDER")"
if [ -n "$STATE_DIR" ] && [ -n "$_tg_probe" ] && path_inside "$_tg_probe" "$STATE_DIR"; then
    {
        printf 'restore.sh: the folder to restore into,\n'
        printf '    %s\n' "$RESTORE_FOLDER"
        printf 'is inside the tools folder %s,\n' "$STATE_DIR"
        printf 'which is deleted when the restore is done.  Choose a folder\n'
        printf 'outside it, for example %s/restored.\n' "$(dirname "$STATE_DIR")"
    } >&2
    exit "$EXIT_USER_ABORT"
fi
unset _tg_probe

# #1321: restore.bat's rustic-static.exe writes straight into the folder,
# and leaves this note there until it ends well.  Tiers 1 and 3 would
# take a file it left with holes for a finished one.
if [ -f "$RESTORE_FOLDER/LCSAS_NOT_FINISHED.txt" ]; then
    {
        printf 'restore.sh: rustic-static.exe (restore.bat) did not finish a restore into\n'
        printf '    %s\n' "$RESTORE_FOLDER"
        printf 'Files it left there may be incomplete although their size and date look\n'
        printf 'right, and this restore would keep them.  Restore into a new, empty\n'
        printf 'folder instead.\n'
    } >&2
    exit "$EXIT_USER_ABORT"
fi

_tg_other=0
if [ -s "$MARKER" ] && ! grep -qxF -- "$SET_ID" "$MARKER" 2>/dev/null; then
    _tg_other=1
fi
# Only files other than the marker count: a folder emptied but for it
# (rm -rf restored/* leaves the dot-file) has nothing to overwrite.
# Globs, not `ls -A | grep` (SC2010); -L also counts a dangling link.
holds_more_than_marker() {
    for _hm in "$1"/* "$1"/.[!.]* "$1"/..?*; do
        [ -e "$_hm" ] || [ -L "$_hm" ] || continue
        [ "${_hm##*/}" = .lcsas-restore-marker ] && continue
        return 0
    done
    return 1
}
if [ -d "$RESTORE_FOLDER" ] \
   && holds_more_than_marker "$RESTORE_FOLDER" \
   && { [ ! -f "$MARKER" ] || [ "$_tg_other" = 1 ]; } \
   && [ "${LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER:-0}" != "1" ]; then
    {
        printf '==========================================================\n'
        printf '  WARNING: the folder\n'
        printf '      %s\n' "$RESTORE_FOLDER"
        if [ "$_tg_other" = 1 ]; then
            printf '  already holds the restore of ANOTHER backup set.  Files\n'
            printf '  of %s with the same names as that set'"'"'s\n' "$SET_NAME"
            printf '  would be mixed in with them: some OVERWRITE them, and\n'
            printf '  some are skipped as already restored.\n'
            printf '\n'
            printf '  Safest choice: stop, and restore this set into a NEW,\n'
            printf '  empty folder instead.\n'
        else
            printf '  already contains files that do not look like a previous\n'
            printf '  LCSAS restore.  Restored files with the same names will\n'
            printf '  OVERWRITE what is there now.\n'
            printf '\n'
            printf '  Safest choice: stop, and restore into a NEW, empty\n'
            printf '  folder instead.\n'
        fi
        printf '==========================================================\n'
    } >&2
    if [ -t 0 ]; then
        printf 'Type YES to overwrite, anything else to stop: ' >&2
        # Ctrl-D is "anything else" (#1079): it ended the run with exit 1
        # and no word.
        IFS= read -r ans || ans=""
        if [ "$ans" != "YES" ]; then
            printf 'Aborting; nothing was written.\n' >&2
            exit "$EXIT_USER_ABORT"
        fi
    else
        printf 'No terminal to confirm on; refusing to overwrite.\n' >&2
        printf 'Set LCSAS_FORCE_NONEMPTY_RESTORE_FOLDER=1 to proceed non-interactively.\n' >&2
        exit "$EXIT_USER_ABORT"
    fi
fi
unset _tg_other
mkdir -p "$RESTORE_FOLDER"

# ── RAM-backed-target guard [BOOT-05] ─────────────────────────────
#
# On many mainstream distros (Fedora, Arch, openSUSE) and on nearly
# every live-USB session, /tmp -- and a live system's home directory
# -- is in RAM: a tmpfs, or the overlay a live system's root is
# (ram_fstype, #1195).  The default restore folder was
# /tmp/restored up to rc10, and is ~/restored since #926; on a live
# system both are in RAM, so an heir who accepts it gets a "successful"
# restore that evaporates at poweroff.  Warn loudly; when a human is
# reachable (TTY), default to aborting.  Non-interactive automation
# keeps working (warn-and-continue) unless LCSAS_FORBID_TMPFS_RESTORE_FOLDER=1.
# It runs before the password and the share cards (#1195; it ran after
# them, and N meant typing them all again).  A folder typed at
# ask_folder was asked about there (RAM_OK_DIR).  --list-snapshots
# restores nothing, so it is not asked.

_tgt_fstype=""
if [ "$LIST_SNAPSHOTS" != 1 ] && [ "$RESTORE_FOLDER" != "$RAM_OK_DIR" ]; then
    _tgt_fstype="$(ram_fstype "$RESTORE_FOLDER")"
fi
if [ -n "$_tgt_fstype" ]; then
    ram_warning "$RESTORE_FOLDER" "$_tgt_fstype"
    if [ "${LCSAS_FORBID_TMPFS_RESTORE_FOLDER:-0}" = "1" ]; then
        printf 'aborting: LCSAS_FORBID_TMPFS_RESTORE_FOLDER=1 forbids RAM-backed targets.\n' >&2
        exit 1
    fi
    _tmpfs_ans=""
    if [ "${LCSAS_ALLOW_TMPFS_RESTORE_FOLDER:-0}" = "1" ]; then
        printf '[restore.sh] LCSAS_ALLOW_TMPFS_RESTORE_FOLDER=1 -- continuing into RAM.\n' >&2
    elif [ -t 0 ]; then
        printf 'Continue restoring into RAM anyway? [y/N] ' >&2
        IFS= read -r _tmpfs_ans || _tmpfs_ans=""
    elif ( exec </dev/tty ) 2>/dev/null; then
        # stdin is redirected but a controlling terminal exists --
        # a human is still reachable; prompt there.
        printf 'Continue restoring into RAM anyway? [y/N] ' >&2
        IFS= read -r _tmpfs_ans </dev/tty || _tmpfs_ans=""
    else
        printf '[restore.sh] no TTY -- continuing into the RAM-backed target.\n' >&2
        printf '[restore.sh] set LCSAS_FORBID_TMPFS_RESTORE_FOLDER=1 to make this fatal.\n' >&2
        _tmpfs_ans="y"
    fi
    if [ "${LCSAS_ALLOW_TMPFS_RESTORE_FOLDER:-0}" != "1" ]; then
        case "$_tmpfs_ans" in
            y|Y|yes|YES|Yes) ;;
            *)
                # The reader said no: a quit at a question (C5).
                printf 'aborted: pick a directory on a real disk and re-run.\n' >&2
                exit "$EXIT_USER_ABORT" ;;
        esac
    fi
fi
if [ ! -s "$MARKER" ] || ! grep -qxF -- "$SET_ID" "$MARKER" 2>/dev/null; then
    printf '%s\n' "$SET_ID" >> "$MARKER" 2>/dev/null || true
fi
# The target as a full path: resume.sh and the next set need it from
# any folder (tier 1 runs from / when the META disc is known).
TARGET_ABS="$(cd "$RESTORE_FOLDER" && pwd)"

# ── resume.sh (#609) ──────────────────────────────────────────────
#
# The set and the target are known now, so write <tools>/resume.sh: it
# runs this restore again from the tools folder, with no META disc and
# no question but the password.  Tier 1 skips every file that is
# already complete (#92) and the pack cache keeps the discs already
# read.  resume.sh NEVER holds the password.
# REPO_COPY (#1317, review R1): the tools folder's copy of the chosen
# set, once it holds what $REPO holds (below); empty until then.  $REPO
# may be a folder on a data disc's mount, and with one drive mounted by
# hand at one folder (the script's own advice) that path shows whichever
# disc is in.  The first restore program reads the set's lists when it
# starts, with the starting disc in.  A program started LATER (tier 2
# after tier 1, tier 3 after tier 1 or after tiers 2 and 2b asked for
# discs, T2_ASKED) read the list of the disc in by then: "latest" could be
# another backup, and with LCSAS_TIER_FALLBACK=1 a second backup was
# restored over the first one's files.  repo_from_copy points $REPO at
# the copy before any such program starts, as a resumed run reads it.
# Not for a set whose folder holds its own data/ (a repository copied
# whole, read where it is: the copy has no data/).
REPO_COPY=""
T2_ASKED=0
repo_from_copy() {
    if [ -n "$REPO_COPY" ] && [ ! -d "$REPO/data" ] \
       && [ -d "$REPO_COPY/keys" ] && [ -d "$REPO_COPY/index" ]; then
        REPO="$REPO_COPY"
    fi
    return 0
}
if [ -n "$TOOLS" ] && [ "$LIST_SNAPSHOTS" != 1 ]; then
    # The chosen set's copy in the tools folder is brought to match the
    # one used (merge_set_metadata, above; it is that copy when
    # relocated).  When it does, resume.sh carries on with that copy
    # (LCSAS_RESUME=1), so "latest" stays the same snapshot whatever
    # disc is in the drive then.
    _rs_frozen=0
    case "$(basename "$(dirname "$REPO")")" in
        metadata)
            _rs_lab="$(disc_label "$(dirname "$(dirname "$REPO")")")"
            if merge_set_metadata "$REPO" "$_rs_lab"; then
                _rs_frozen=1
            fi
            # #1317 (REPO_COPY, above): the tools folder's copy holds
            # what $REPO holds when it was just made from it, or was
            # read from a disc of the same label (the same volume).
            _rs_copy="$TOOLS/metadata/${REPO##*/}"
            if [ -d "$_rs_copy/keys" ] && [ -d "$_rs_copy/index" ]; then
                if [ "$_rs_frozen" = 1 ]; then
                    REPO_COPY="$_rs_copy"
                elif [ -n "$_rs_lab" ] && [ -f "$TOOLS/metadata/.from/${REPO##*/}" ] \
                     && [ "$(clean_text < "$TOOLS/metadata/.from/${REPO##*/}")" = "$_rs_lab" ]; then
                    REPO_COPY="$_rs_copy"
                    # The copy already holds what $REPO holds, so
                    # resume.sh is tied to it here too.  On the
                    # one-drive journey this is the usual case (the
                    # newest disc's copy was made before the set was
                    # chosen, so the merge just above left it alone),
                    # and resume.sh had no LCSAS_RESUME=1: a restore
                    # carried on with another disc in the drive took
                    # that disc's list, and "latest" could change in
                    # the middle of a restore into one folder.
                    _rs_frozen=1
                fi
            fi
            unset _rs_lab _rs_copy ;;
    esac
    _rs_env="" _rs_set="" _rs_val=""
    for _rs_var in LCSAS_RELOCATED LCSAS_META_DISC LCSAS_MOUNT_DIRS \
                   LCSAS_PACK_CACHE_DIR LCSAS_PLATFORM LCSAS_INTERACTIVE \
                   LCSAS_TIER_FALLBACK LCSAS_ANOTHER_SET; do
        eval "_rs_set=\${$_rs_var+x}"
        [ -n "$_rs_set" ] || continue
        eval "_rs_val=\$$_rs_var"
        if [ "$_rs_var" = LCSAS_TIER_FALLBACK ]; then
            # The person's LCSAS_TIER_FALLBACK=1 in front of resume.sh wins
            # (the advice after a crash, #1069).
            _rs_env="$_rs_env$_rs_var=\${$_rs_var:-$(sh_quote "$_rs_val")}; export $_rs_var$NL"
            continue
        fi
        _rs_env="$_rs_env$_rs_var=$(sh_quote "$_rs_val"); export $_rs_var$NL"
    done
    if [ "$_rs_frozen" = 1 ]; then
        _rs_env="${_rs_env}LCSAS_RESUME=1; export LCSAS_RESUME$NL"
    fi
    unset _rs_frozen
    # "# asks:": what the resumed run asks for, for the stop text
    # (a split set asks for its share cards, ask_typed).
    _rs_asks=password
    [ -z "$(set_split "$REPO")" ] || _rs_asks="share cards"
    # LCSAS_NEWEST_DISC_PROMPT=0: the tools folder already holds the
    # newest disc's copy of the sets, if this run saw one.
    cat > "$TOOLS/resume.sh" <<EOF
#!/bin/sh
# Carries on the LCSAS restore that stopped.  Written by restore.sh;
# it holds no password (the restore asks for it again).  Flags such as
# --password-file FILE are passed on.
# asks: $_rs_asks
${_rs_env}LCSAS_TOOLS_DIR=$(sh_quote "$TOOLS"); export LCSAS_TOOLS_DIR
LCSAS_BACKUP_SET=$(sh_quote "$(basename "$REPO")"); export LCSAS_BACKUP_SET
LCSAS_NEWEST_DISC_PROMPT=0; export LCSAS_NEWEST_DISC_PROMPT
exec sh $(sh_quote "$SCRIPT") --restore-folder $(sh_quote "$TARGET_ABS") --snapshot $(sh_quote "$SNAP") "\$@" $(sh_quote "$RECOVERY")
EOF
    chmod 700 "$TOOLS/resume.sh"
fi

# ── The password (now that we know which backup set) ──────────────
#
# In this order: LCSAS_PASSWORD_FILE (or --password-file FILE), LCSAS_PASSWORD, the share
# card files in LCSAS_SHARES_DIR, and otherwise ask (#607, #608): for the
# share cards when the set's marker says its password is split, else
# for the password.  An empty answer asks again, and Q (or the end of
# the input) stops with exit 77.  Asked on a terminal, a password that a
# repository key rejects is caught before tier 1 starts and asked for
# again (C7).  So is one given in LCSAS_PASSWORD_FILE, LCSAS_PASSWORD or
# LCSAS_SHARES_DIR (#627 item 2, as restore.bat): when a person is there
# (is_interactive) the script says so and asks; in a script it is not
# checked, tier 1 rejects it and the run ends with 77.  Cards in
# LCSAS_SHARES_DIR that do not rebuild a password end the same way: the
# questions when a person is there, 77 in a script (#627 item 3).

# signal_words RC: what exit code RC (128 and up) says of how the
# program ended, in a few words.
signal_words() {
    case "$1" in
        129) echo "the terminal was closed" ;;
        130) echo "stopped with Ctrl-C" ;;
        143) echo "stopped by a TERM signal" ;;
        132) echo "it crashed: an instruction this processor does not have" ;;
        134) echo "it crashed: it aborted" ;;
        135) echo "it crashed: a bus error" ;;
        136) echo "it crashed: an arithmetic error" ;;
        137) echo "it was killed, perhaps for lack of memory" ;;
        139) echo "it crashed: a memory fault" ;;
        159) echo "it crashed: a system call this system does not have" ;;
        *)   echo "it was stopped by signal $(( $1 - 128 ))" ;;
    esac
}

# bin_preflight_ok PATH -- see "Issue #223" at the tier dispatch below:
# 0 iff PATH is non-empty and a `--help` dry-run does not fail with an
# exec-format error (rc 126/127) or a signal (rc 128 and up): an illegal
# instruction (132: a program for a newer processor, such as an ARMv7
# one on ARMv6, #803), a crash (139 segfault, 135 bus error, 134
# abort), or a system call a newer kernel took away (159, #1069).  A
# program that cannot even print its help would only crash the same way
# on the restore, and with LCSAS_TIER_FALLBACK=0 that ended the run with
# the next tier never tried.
bin_preflight_ok() {
    [ -s "$1" ] || return 1
    _bp_rc=0
    "$1" --help >/dev/null 2>&1 </dev/null || _bp_rc=$?
    case "$_bp_rc" in
        126|127) return 1 ;;
    esac
    [ "$_bp_rc" -lt 128 ]
}

# The share card combiner for this computer (lcsas-shares).  Checked
# like the tier binaries (bin_preflight_ok): a zero-byte (bit-rotted)
# file would run as an empty script, exit 0 and "accept" every card.
KEYSHARE_BIN=""
for _ks in "$RECOVERY/bin/$TARGET/lcsas-shares" \
           "$RECOVERY/bin/$TARGET/lcsas-shares.exe"; do
    [ -z "$OLD_ARM" ] || break   # built for ARMv7 (#803)
    if [ -x "$_ks" ] && bin_preflight_ok "$_ks"; then KEYSHARE_BIN="$_ks"; break; fi
done

# keyshare_broken RC: lcsas-shares gave an answer it never gives (exit
# RC, or no password at all), so it does not work on this computer: the
# cards are not to blame.
keyshare_broken() {
    printf 'The share combiner %s does not work on\n' "$KEYSHARE_BIN" >&2
    printf 'this computer (exit %s); the cards are not to blame.  Rebuild the\n' "$1" >&2
    printf 'password as RESTORE.txt "SHARE CARDS" says, then type it.\n' >&2
}

# quit_password: the reader typed Q, or the input ended, at the password
# or share card prompt.
quit_password() {
    # Not "no password was given": one may have been typed, and refused
    # (#1029 item 1).  The exit handler says what was restored.
    printf 'Stopped at your request.\n' >&2
    STOPPED_AT_PASSWORD=1
    exit 77
}

# read_hidden VAR PROMPT: read one line into VAR with the terminal's echo
# off (#363), so the password is not shown on screen or left in the
# scrollback.  Not a terminal (stty -g fails): an ordinary read.
read_hidden() {
    _stty_saved="$(stty -g 2>/dev/null)" || _stty_saved=""
    [ -z "$_stty_saved" ] || stty -echo 2>/dev/null || true
    # The prompt after echo is off: a fast typist's first keys are hidden.
    printf '%s' "$2" >&2
    _rh_rc=0
    IFS= read -r "$1" || _rh_rc=$?
    if [ -n "$_stty_saved" ]; then
        stty "$_stty_saved" 2>/dev/null || true
        _stty_saved=""
        printf '\n' >&2
    fi
    return "$_rh_rc"
}

# stdtool_bin: the stock restic or rustic tier 2b would run (the one
# bundled for this computer, else one on PATH), or nothing.
stdtool_bin() {
    for _sb in "$RECOVERY/bin/$TARGET/restic" "$RECOVERY/bin/$TARGET/restic.exe"; do
        if [ -x "$_sb" ]; then printf '%s\n' "$_sb"; return 0; fi
    done
    for _sb in restic rustic; do
        if command -v "$_sb" >/dev/null 2>&1; then command -v "$_sb"; return 0; fi
    done
    return 0
}

# stdtool_kind BIN: rustic or restic, by the BINARY NAME, not the whole
# path: a stock restic installed under e.g. /opt/rustic-tools/bin/restic
# must NOT be driven with rustic's CLI (issue #368).
stdtool_kind() {
    case "$(basename "$1")" in
        rustic*) echo rustic ;;
        *)       echo restic ;;
    esac
}

# stool_run KIND BIN ARGS...: run rustic or restic (KIND), BIN, on the
# chosen set with the password file; ARGS are its command (restore,
# snapshots).  The set is $STOOL_REPO when it is set (the folder
# t2_assemble put together, #1231), else $REPO.  restic runs without a
# lock: the set is on read-only discs.  Neither keeps a cache (--no-cache):
# nothing of the set is left in ~/.cache.
STOOL_REPO=""
stool_run() {
    _sr_kind="$1"; _sr_bin="$2"; shift 2
    _sr_repo="${STOOL_REPO:-$REPO}"
    if [ "$_sr_kind" = rustic ]; then
        "$_sr_bin" --repository "$_sr_repo" --password-file "$PWFILE" --no-cache "$@"
    else
        RESTIC_PASSWORD_FILE="$PWFILE" "$_sr_bin" -r "$_sr_repo" --no-cache "$@" --no-lock
    fi
}

# rejects_password KIND BIN: 0 when the rustic or restic BIN says the
# password in $PWFILE opens no key of $REPO (#805).  It lists the
# snapshots, which opens the keys first and reads no pack.  rustic
# exits 1 and says "No suitable key found"; restic exits 12 (0.17 and
# newer) and says "wrong password or no key found".
rejects_password() {
    _rp_rc=0
    _rp_out="$(stool_run "$1" "$2" snapshots 2>&1 </dev/null)" || _rp_rc=$?
    [ "$_rp_rc" -ne 0 ] || return 1
    [ "$1" = restic ] && [ "$_rp_rc" -eq 12 ] && return 0
    case "$_rp_out" in
        *"No suitable key found"*|*"wrong password or no key found"*) return 0 ;;
    esac
    return 1
}

# password_ok: 1 when a repository key of the set rejects the password
# in $PWFILE.  It asks the tier that will restore (#805): tier 1 lists
# the snapshots, which opens the keys first and exits 77 on a wrong
# password (main.c); rustic (tier 2) and restic (tier 2b) are asked by
# rejects_password (listing the snapshots needs no pack, so the set's
# folder will do: #1231).  Tier 3 is not asked here: it exits 77 itself before
# it writes anything, and the tier-3 dispatch then asks again.  Only
# asked on a terminal, where the password can be asked for again; any
# other answer is left for the restore itself to report.  Tier 1 killed
# by a signal (exit 128 and up, #1069) could not check it: that is said,
# never taken for "accepted" in silence, and the next program that can
# check it is asked.
password_ok() {
    is_interactive || return 0
    if [ -x "$_RESTORE_BIN_PROBE" ] && bin_preflight_ok "$_RESTORE_BIN_PROBE"; then
        printf '[restore.sh] checking the password...\n' >&2
        _po_rc=0
        LCSAS_PACK_CACHE_DIR='' "$_RESTORE_BIN_PROBE" --repo "$REPO" \
            --password-file "$PWFILE" --list-snapshots >/dev/null 2>&1 || _po_rc=$?
        if [ "$_po_rc" -lt 128 ]; then return $(( _po_rc == 77 )); fi
        printf '[restore.sh] could not check the password: lcsas-restore stopped with\n' >&2
        printf '             exit code %s (%s).\n' "$_po_rc" "$(signal_words "$_po_rc")" >&2
    fi
    if [ -x "$_RUSTIC_BIN_PROBE" ] && bin_preflight_ok "$_RUSTIC_BIN_PROBE"; then
        printf '[restore.sh] checking the password...\n' >&2
        if rejects_password rustic "$_RUSTIC_BIN_PROBE"; then return 1; fi
        return 0
    fi
    _po_std="$(stdtool_bin)"
    if [ -n "$_po_std" ] && bin_preflight_ok "$_po_std"; then
        printf '[restore.sh] checking the password...\n' >&2
        if rejects_password "$(stdtool_kind "$_po_std")" "$_po_std"; then return 1; fi
        return 0
    fi
    return 0
}

# say_password_card: where the set's password is (#1227), for a set
# whose password is not split.  (PASSWORD_INFO.txt prints the owner's
# note of where the password is kept.)
say_password_card() {
    [ -z "$_pw_split" ] || return 0
    printf 'It is written on the password card for %s.  PASSWORD_INFO.txt on a\n' "$SET_NAME" >&2
    printf 'data disc says where that password is kept.\n' >&2
}

# ask_password [cards]: the password prompt, until a password is
# accepted.  With "cards" (the set's password is split, and the person
# typed P at the share cards): C goes back to the cards, and returns 1
# (#966).
ask_password() {
    printf 'Type the password for %s, then ENTER (Q then ENTER to quit).\n' \
           "$SET_NAME" >&2
    say_password_card
    # #1002: nothing said that the typing is invisible.  Only on a
    # terminal, where read_hidden turns the echo off.
    if stty -g >/dev/null 2>&1; then
        printf 'Nothing shows on the screen while you type the password: that is normal.\n' >&2
    fi
    while :; do
        _ap_pw=""
        read_hidden _ap_pw 'Password: ' || quit_password
        case "$_ap_pw" in
            '')
                printf 'No password typed.  Type the password, or Q then ENTER to quit.\n' >&2
                continue ;;
            q|Q) quit_password ;;
            c|C) [ "${1:-}" != cards ] || return 1 ;;
        esac
        printf '%s\n' "$_ap_pw" > "$PWFILE"
        password_ok && return 0
        printf 'That password was not accepted for %s.\n' "$SET_NAME" >&2
        say_password_card
        if [ "${1:-}" = cards ]; then
            printf 'Type it again (check the letters and the caps lock), C then ENTER to type the share cards instead, or Q then ENTER to quit.\n' >&2
        else
            printf 'Type it again (check the letters and the caps lock), or Q then ENTER to quit.\n' >&2
        fi
    done
}

# drop_shares: remove the typed share cards (they are also removed on
# any exit).
drop_shares() {
    [ -z "$SHARE_DIR" ] || rm -rf "$SHARE_DIR"
    SHARE_DIR=""
}

# share_words: the words of a typed share card (standard input),
# lowercased, one space apart, without the numbers a card prints beside
# them (digits, with an optional . or ), #955), as lcsas-shares reads
# them.
share_words() {
    tr '[:upper:]' '[:lower:]' | awk '{
        for (i = 1; i <= NF; i++)
            if ($i !~ /^[0-9]+[.)]?$/) printf "%s%s", (n++ ? " " : ""), $i
    } END { print "" }'
}

# share_key: a typed share card's words (standard input) as share_words
# gives them, each cut to its first four letters.  lcsas-shares reads a
# word by its first four letters, so one card typed in full and in four
# letters has one key (#966).
share_key() {
    share_words | awk '{
        for (i = 1; i <= NF; i++) printf "%s%s", (i > 1 ? " " : ""), substr($i, 1, 4)
    } END { print "" }'
}

# ask_shares K N: the share card prompts (C7).  Each card is typed on one
# line (with or without the numbers the card prints, #955: lcsas-shares
# skips them), checked alone with lcsas-shares (a typo is named and that card
# asked again), and kept in its own file in a private temporary folder,
# never the tools folder.  Exactly K cards are combined into $PWFILE.
# Returns 1 when the reader types P: they will type the password.
ask_shares() {
    _as_k="${1% *}"
    _as_n="${1#* }"
    _as_sid="$(set_field "$REPO" split_id | tr -cd '0-9')"
    printf '\nThe password for %s is split into %s share cards;\n' \
           "$SET_NAME" "$_as_n" >&2
    printf 'you need any %s of them%s.\n' "$_as_k" "${_as_sid:+ (Split ID $_as_sid)}" >&2
    printf 'Type the words of each card on one line; they show as you type.\n' >&2
    # #1029 item 4: the same sentence as restore.bat.
    printf 'If you have already rebuilt the password, type P then ENTER instead\n' >&2
    printf 'of a card, then type the password.\n' >&2
    while :; do
        drop_shares
        SHARE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/lcsas-shares.XXXXXX" 2>/dev/null || true)"
        if [ -z "$SHARE_DIR" ] || ! chmod 700 "$SHARE_DIR"; then
            SHARE_DIR=""
            printf 'Cannot make a private temporary folder in %s for the cards;\n' \
                   "${TMPDIR:-/tmp}" >&2
            printf 'rebuild the password first (see RESTORE.txt) and type it.\n' >&2
            return 1
        fi
        _as_i=1
        _as_again=0   # 1: the card just typed had a mistake
        set --   # the card files typed so far
        while [ "$_as_i" -le "$_as_k" ]; do
            # #1002: no card is asked for by a number (the question said
            # "Share card 1 of 2" to a person holding the card headed
            # "Share : 3 of 3"); only how many are typed.  restore.bat
            # asks in the same words.  #1029 item 2: after a card with a
            # mistake, the line that says so is the only question ("Type
            # that card again." was followed by "any share card you have
            # not typed yet").
            if [ "$_as_again" = 1 ]; then
                _as_again=0
            else
                printf 'Share cards typed so far: %d of the %d needed.\n' \
                       "$((_as_i - 1))" "$_as_k" >&2
                printf 'Type the words of any share card you have not typed yet, on one line,\n' >&2
                printf 'then ENTER (or Q to quit).\n> ' >&2
            fi
            _as_line=""
            IFS= read -r _as_line || quit_password
            case "$_as_line" in
                q|Q) quit_password ;;
                p|P) drop_shares; return 1 ;;
                # Start again, with any card (#966).
                r|R) continue 2 ;;
                *[!' 	']*) ;;
                *)
                    printf 'No words typed.\n' >&2
                    continue ;;
            esac
            _as_f="$(mktemp "$SHARE_DIR/share.XXXXXX")"
            chmod 600 "$_as_f"
            printf '%s\n' "$_as_line" > "$_as_f"
            # The same card twice counts once, so the cards could not
            # be combined; say so now.  Typed with or without the
            # card's numbers (#955), in any case, in full or in four
            # letters (#966), it is the same card.
            _as_norm="$(printf '%s\n' "$_as_line" | share_key)"
            _as_dup=0
            for _as_g in "$@"; do
                if [ "$(share_key < "$_as_g")" = "$_as_norm" ]; then
                    _as_dup=1
                fi
            done
            if [ "$_as_dup" = 1 ]; then
                rm -f "$_as_f"
                printf 'That is a card you already typed.  Type a different card.\n' >&2
                continue
            fi
            _as_rc=0
            "$KEYSHARE_BIN" "$_as_f" >/dev/null 2>"$SHARE_DIR/check.err" || _as_rc=$?
            # The first two words of a card are its split's (the split's
            # id and settings): every card of one split begins with the
            # same two, so a card of another split is named as it is
            # typed (#966), not at the end.
            _as_two="$(printf '%s\n' "$_as_norm" | awk '{ print $1, $2 }')"
            _as_shown="$(printf '%s\n' "$_as_line" | share_words | awk '{ print $1, $2 }')"
            case "$_as_rc" in
                0|1)
                    if [ "$_as_i" -gt 1 ] && [ "$_as_two" != "$_as_first" ]; then
                        rm -f "$_as_f"
                        # No card is named by the order it was typed
                        # in: the card's own heading has a number
                        # (pre-tag review D1-1, as #1002 for the question).
                        printf 'This card is not from the same split as the first card you typed: the cards of one split all begin with the same two words.\n' >&2
                        printf "The first card you typed begins '%s'; this card begins '%s'.\n" \
                               "$_as_first_shown" "$_as_shown" >&2
                        printf 'Type another card of that split, or R then ENTER to start again with any card.\n' >&2
                        continue
                    fi
                    if [ "$_as_i" -eq 1 ]; then
                        _as_first="$_as_two"
                        _as_first_shown="$_as_shown"
                        _as_first_nw="$(printf '%s\n' "$_as_line" | share_words | awk '{ print NF }')"
                    fi
                    # Valid on its own (1: it cannot rebuild the password
                    # alone, as expected below K).  #1008: said, so the
                    # reader knows the card was taken.
                    set -- "$@" "$_as_f"
                    printf 'Card accepted.\n' >&2
                    _as_i=$((_as_i + 1)) ;;
                3)
                    # lcsas-shares names the bad word in a line
                    # "share (FILE): word 5 'x' ...": shown as "The
                    # card you just typed: word 5 ..." (no card is named
                    # by the order it was typed in, pre-tag review
                    # D1-1).  Its "failed individual validation" line is
                    # left out: the lines below say what to do (rc13
                    # final heir review).  Any other line names the file
                    # as "the card you just typed".
                    SC_FILE="$_as_f" SC_CARD="the card you just typed" awk '{
                        if (index($0, "failed individual validation")) next
                        f = ENVIRON["SC_FILE"]; p = " (" f "): "; i = index($0, p)
                        if (i && substr($0, 1, 6) == "share ") {
                            $0 = "The card you just typed: " substr($0, i + length(p))
                        } else if ((i = index($0, f)) > 0) {
                            $0 = substr($0, 1, i - 1) ENVIRON["SC_CARD"] substr($0, i + length(f))
                        }
                        print "  " $0 }' "$SHARE_DIR/check.err" >&2
                    rm -f "$_as_f"
                    # #1008: every card of one split has as many words
                    # as the first card typed.
                    _as_nw="$(printf '%s\n' "$_as_line" | share_words | awk '{ print NF }')"
                    # rc14 Q2: "the lines above" when the word count
                    # of the first card is said too.
                    _as_where="the line above says where"
                    if [ "$_as_i" -gt 1 ] && [ "$_as_nw" != "$_as_first_nw" ]; then
                        printf '  The first card you typed has %s words.\n' "$_as_first_nw" >&2
                        _as_where="the lines above say where"
                    fi
                    # The same words as restore.bat.
                    printf 'That share card was not typed right: %s.\n' "$_as_where" >&2
                    printf 'Check each word against the card and type it again, on one line,\n' >&2
                    printf 'then ENTER (or Q to quit).\n> ' >&2
                    _as_again=1 ;;
                *)
                    # 2 (usage), 126/127 (cannot run), a crash: never a
                    # card's fault.
                    drop_shares
                    keyshare_broken "$_as_rc"
                    return 1 ;;
            esac
        done
        _as_rc=0
        "$KEYSHARE_BIN" "$@" > "$PWFILE" 2>"$SHARE_DIR/check.err" || _as_rc=$?
        if [ "$_as_rc" -eq 0 ] && [ ! -s "$PWFILE" ]; then
            _as_rc="0, no password"
        fi
        case "$_as_rc" in
            0)
                drop_shares
                password_ok && return 0
                printf 'The password rebuilt from these cards was not accepted for %s.\n' \
                       "$SET_NAME" >&2
                printf 'The cards may belong to another backup set: compare the Split ID.\n' >&2 ;;
            1|3)
                # #1029 item 5: lcsas-shares' lines are not shown: they
                # said "share 1 (card 1): OK", numbering the cards by the
                # order they were typed in, and each card was accepted.
                # The same words as restore.bat.
                printf 'Those share cards do not fit together, so they do not rebuild the\n' >&2
                printf 'password.  Every card must have the same Split ID and belong to\n' >&2
                printf '%s, and no card may be typed twice.\n' "$SET_NAME" >&2 ;;
            *)
                drop_shares
                keyshare_broken "$_as_rc"
                return 1 ;;
        esac
        printf 'Start again with any card, or Q then ENTER to quit.\n' >&2
    done
}

# shares_from_dir: rebuild the password from every card file in
# LCSAS_SHARES_DIR, with no questions.  1 when it cannot.
shares_from_dir() {
    if [ ! -d "$LCSAS_SHARES_DIR" ]; then
        printf 'LCSAS_SHARES_DIR=%s is not a folder.\n' "$LCSAS_SHARES_DIR" >&2
        return 1
    fi
    if [ -z "$KEYSHARE_BIN" ]; then
        printf 'LCSAS_SHARES_DIR is set, but there is no share combiner here\n' >&2
        printf '(%s/bin/%s/lcsas-shares).\n' "$RECOVERY" "$TARGET" >&2
        return 1
    fi
    set --
    for _sd_f in "$LCSAS_SHARES_DIR"/*; do
        if [ -f "$_sd_f" ]; then set -- "$@" "$_sd_f"; fi
    done
    if [ $# -eq 0 ]; then
        printf 'LCSAS_SHARES_DIR=%s holds no card files.\n' "$LCSAS_SHARES_DIR" >&2
        return 1
    fi
    printf '[restore.sh] rebuilding the password for %s from the %d card files in %s\n' \
           "$SET_NAME" $# "$LCSAS_SHARES_DIR" >&2
    _sd_rc=0
    "$KEYSHARE_BIN" "$@" > "$PWFILE" || _sd_rc=$?
    if [ "$_sd_rc" -eq 3 ]; then
        # A card file has a mistake.  Typed, that card would be asked for
        # again; here it is left out, and the others are combined if
        # enough of them are left.
        _sd_n=$#
        for _sd_f in "$@"; do
            shift
            _sd_one=0
            "$KEYSHARE_BIN" "$_sd_f" >/dev/null 2>&1 || _sd_one=$?
            case "$_sd_one" in
                0|1) set -- "$@" "$_sd_f" ;;
                3)   printf '[restore.sh] leaving out %s: it has a mistake (see above)\n' \
                            "$_sd_f" >&2 ;;
                *)   keyshare_broken "$_sd_one"
                     return 1 ;;
            esac
        done
        if [ $# -gt 0 ] && [ $# -lt "$_sd_n" ]; then
            printf '[restore.sh] combining the other %d card files\n' $# >&2
            _sd_rc=0
            "$KEYSHARE_BIN" "$@" > "$PWFILE" || _sd_rc=$?
        fi
    fi
    if [ "$_sd_rc" -eq 0 ]; then
        if [ -s "$PWFILE" ]; then return 0; fi
        keyshare_broken "0, no password"
        return 1
    fi
    case "$_sd_rc" in
        1|3)
            printf 'Could not rebuild the password from the cards in %s\n' "$LCSAS_SHARES_DIR" >&2
            printf '(lcsas-shares exit %d: see above).\n' "$_sd_rc" >&2 ;;
        *)  keyshare_broken "$_sd_rc" ;;
    esac
    return 1
}

# new_pwfile: PWFILE becomes a new private temporary file (removed on
# every exit), never the reader's own LCSAS_PASSWORD_FILE.
new_pwfile() {
    # In the tools folder first (#966): private, and removed with it.  A
    # file left by a run that was killed (kill -9 cannot be trapped) is
    # removed by the next run (below, with the tools folder).
    PWFILE_TMP=""
    if [ -n "$STATE_DIR" ]; then
        PWFILE_TMP="$(mktemp "$STATE_DIR/lcsas-pw.XXXXXX" 2>/dev/null)" || PWFILE_TMP=""
        [ -z "$PWFILE_TMP" ] || chmod 600 "$PWFILE_TMP" 2>/dev/null || true
    fi
    if [ -z "$PWFILE_TMP" ] && ! PWFILE_TMP="$(tmp_file lcsas-pw)"; then
        printf 'Cannot make a private temporary file for the password in %s or /tmp.\n' \
               "${TMPDIR:-/tmp}" >&2
        exit 1
    fi
    PWFILE="$PWFILE_TMP"
}

# ask_typed: the questions: the share cards when the set's password is
# split and the combiner is here, else (or after P) the password.
ask_typed() {
    if [ -n "$_pw_split" ] && [ -n "$KEYSHARE_BIN" ]; then
        # P at the cards: the password; C there: the cards again (#966).
        while :; do
            ask_shares "$_pw_split" && return 0
            ask_password cards && return 0
        done
    fi
    if [ -n "$_pw_split" ]; then
        printf 'The password for %s is split into share cards, but the share\n' "$SET_NAME" >&2
        printf 'combiner (lcsas-shares) is missing here.  Rebuild the password\n' >&2
        printf 'as RESTORE.txt "SHARE CARDS" says, then type it.\n' >&2
    fi
    ask_password
}

_pw_split="$(set_split "$REPO")"
# Where a password that was not typed came from, for the line that says
# it was not accepted.
_pw_given=""
PWFILE="${LCSAS_PASSWORD_FILE:-}"
if [ -n "$PWFILE" ]; then
    _pw_given="the password file $PWFILE"
else
    new_pwfile
    if [ -n "${LCSAS_PASSWORD:-}" ]; then
        printf '%s\n' "$LCSAS_PASSWORD" > "$PWFILE"
        _pw_given="LCSAS_PASSWORD"
    elif [ -n "${LCSAS_SHARES_DIR:-}" ]; then
        if shares_from_dir; then
            _pw_given="the share cards in LCSAS_SHARES_DIR"
        elif is_interactive; then
            printf 'Type the cards or the password instead.\n' >&2
            ask_typed
        else
            exit 77
        fi
    else
        ask_typed
    fi
fi
if [ -n "$_pw_given" ] && ! password_ok; then
    printf 'The password from %s was not accepted for %s.\n' "$_pw_given" "$SET_NAME" >&2
    [ -n "$PWFILE_TMP" ] || new_pwfile
    ask_typed
fi
unset _pw_given

# --list-snapshots (#966): the set's snapshots, with their dates, from
# tier 1, else tier 3; then stop.
if [ "$LIST_SNAPSHOTS" = 1 ]; then
    printf 'The snapshots of %s (give one to --snapshot ID):\n' "$SET_NAME" >&2
    _ls_rc=0
    if [ -x "$_RESTORE_BIN_PROBE" ] && bin_preflight_ok "$_RESTORE_BIN_PROBE"; then
        "$_RESTORE_BIN_PROBE" --repo "$REPO" --password-file "$PWFILE" \
            --list-snapshots </dev/null || _ls_rc=$?
    else
        find_tier3_python
        if [ -n "$TIER3_PYBIN" ] && [ -n "$_tier3_script_probe" ]; then
            # (Tier 3 wants a --restore-folder even to list: the empty one.)
            ${TIER3_PYLOADER:+"$TIER3_PYLOADER"} "$TIER3_PYBIN" "$_tier3_script_probe" \
                --repo "$REPO" --password-file "$PWFILE" --list-snapshots \
                --restore-folder "$LIST_DIR" </dev/null || _ls_rc=$?
        else
            printf 'No reader here can list them (see RESTORE.txt, LIST AVAILABLE SNAPSHOTS).\n' >&2
            _ls_rc=1
        fi
    fi
    # #1317: the list is this disc's: what it leaves out, under it.
    if [ -n "$LEFT_OFF_N" ]; then
        printf '\n' >&2
        say_left_off "$LEFT_OFF_LABEL" "$SET_NAME"
        printf 'To list them, put in the highest-numbered disc kept at the other\n' >&2
        printf 'location and list the snapshots again.\n' >&2
    fi
    # The tools folder stays as it was (#1193; the exit handler).
    exit "$_ls_rc"
fi

mkdir -p "$RESTORE_FOLDER"

# ── Auto-discover other mounted discs for multi-disc restore ──────
#
# When packs are split across multiple LCSAS volumes, the heir may
# have several discs mounted simultaneously.  We scan the usual mount
# points on macOS, Linux, and BSD and pass each as --pack-search to
# the recovery binary.

PACK_SEARCH_ARGS=""
add_pack_search() {
    # $1: a path that might contain restic data.
    # Skip anything under the meta disc while it is still in the drive
    # -- a single-drive heir cannot rely on the meta disc as a pack
    # source AND eject it.  Once it is out, the same mount point may
    # hold a data disc, and that one is searched (#616).
    if meta_disc_is_live; then
        case "$1" in
            "$META_DISC"|"$META_DISC"/*) return ;;
        esac
    fi
    # Not a disc of another archive (#952).
    disc_foreign "$1" && return
    # A data disc holds its packs in data/.
    if [ -d "$1/data" ]; then
        PACK_SEARCH_ARGS="$PACK_SEARCH_ARGS${PACK_SEARCH_ARGS:+$NL}--pack-search$NL$1"
    fi
}

# Walk LCSAS_MOUNT_DIRS_EFFECTIVE (same list the repo-discovery loop
# above honours) so tests and unusual setups can constrain the scan.
# Not each_mount_dir: the tiers search in the order given, and here the
# folders in a mount directory come before it.
OLD_IFS="$IFS"; IFS=":"
for parent in $LCSAS_MOUNT_DIRS_EFFECTIVE; do
    IFS="$OLD_IFS"
    if [ -z "$parent" ] || [ ! -d "$parent" ]; then IFS=":"; continue; fi
    for mnt in "$parent"/*; do
        [ -d "$mnt" ] || continue
        # Don't list the recovery folder itself again.
        [ "$mnt" = "$RECOVERY" ] && continue
        add_pack_search "$mnt"
    done
    # The disc may be mounted AT the mount dir itself (the documented
    # single-drive journey mounts the data disc at /media), in which
    # case data/ lives directly under $parent and no child matches.
    # Without this, a catalog-less restore has NO pack source at all
    # and even packs on the inserted disc are invisible (#412).  The
    # function's META_DISC guard + data/-existence check keep this safe.
    [ "$parent" = "$RECOVERY" ] || add_pack_search "$parent"
    IFS=":"
done
IFS="$OLD_IFS"

# Hard-error when no data discs were discovered AND the resolved
# $REPO doesn't itself carry a data/ subdir (i.e. it's not a legacy
# self-contained repo).  Without this, the recovery binary will
# eventually fail with a less actionable "no packs found" message
# after the heir has already typed a password.
#
# EXCEPTION (single-drive flow): when META_DISC is set, the heir
# started by mounting the meta disc.  They are about to be asked to
# swap to a data disc -- that hand-off is the recovery binary's job
# via its framed "Insert the right disc and press ENTER to retry."
# prompt.  Hard-exiting here would short-circuit that loop with the
# unactionable error of "you need a data disc mounted to even reach
# the point where I would have told you to swap discs."  Fall through
# and let the binary drive the swap loop.
if [ -z "$PACK_SEARCH_ARGS" ] && [ ! -d "$REPO/data" ] \
   && [ -z "${META_DISC:-}" ] \
   && [ "${LCSAS_ALLOW_NO_PACK_SEARCH:-0}" != "1" ]; then
    cat >&2 <<EOF
ERROR: no data discs detected at any of: $LCSAS_MOUNT_DIRS_EFFECTIVE
       The recovery binary will be unable to find any packs.

       Insert a data disc and re-run this script.
$(mount_hint '       ')

       To suppress this check (advanced / scripted environments)
       set LCSAS_ALLOW_NO_PACK_SEARCH=1.
EOF
    exit 1
fi

# Pass the meta disc path through so the C-side locator excludes it
# from its own search list and drops cwd outside of it before prompts.
META_DISC_ARG=""
if [ -n "${META_DISC:-}" ]; then
    META_DISC_ARG="--meta-disc$NL$META_DISC"
fi
# 1: the META disc is an image file, in no drive, so tier 1's disc box
# does not say to eject it (#1303).
LCSAS_META_IMAGE="$META_IMAGE"
export LCSAS_META_IMAGE

# LCSAS_INTERACTIVE=on|off|auto is passed to tier 1 as --interactive, as
# restore.bat does (#617).  auto, tier 1's own default, asks at the disc
# prompt only when its input is a terminal; on lets a test rig with a
# piped stdin play the reader there.  Any other value is ignored.
INTERACTIVE_ARG=""
case "${LCSAS_INTERACTIVE:-}" in
    on|off|auto) INTERACTIVE_ARG="--interactive$NL$LCSAS_INTERACTIVE" ;;
    '') ;;
    *)  printf '[restore.sh] ignoring LCSAS_INTERACTIVE=%s (use on, off or auto)\n' \
               "$LCSAS_INTERACTIVE" >&2 ;;
esac

# ── Session log helper ───────────────────────────────────────────
#
# Append one ISO-8601 UTC line to $HOME/.lcsas-restore-log so a
# returning heir can see what worked last time.  The line is written
# when a tier has run, with its outcome (result=, #805): ok, not-all-
# restored, wrong-password, stopped, disk-full or failed-<exit code>.
# platform= is the rust-triple of the programs that ran (#1008: it is
# not on the screen any more).
# Silently skipped
# when $HOME is unset/empty or not writable -- the log is a
# convenience, never a precondition for restore success.
#
# Disc count is best-effort: we count --pack-search dirs that
# existed at start time.  The tier-1 binary may handle additional
# swaps internally; that delta is not visible here.

session_disc_count() {
    # Count `--pack-search` flag tokens in $PACK_SEARCH_ARGS.  The list is
    # newline-delimited (one token per line), so each flag is its own line;
    # awk on whole-line equality avoids `set -- $PACK_SEARCH_ARGS`, which
    # would clobber the caller's positional parameters.
    printf '%s\n' "$PACK_SEARCH_ARGS" \
        | awk '$0 == "--pack-search" { n++ } END { print n + 0 }'
}

write_session_log() {
    # $1 = tier (1|2|2b|3), $2 = its outcome.  All other context comes
    # from the script's environment ($REPO, $RESTORE_FOLDER, $SNAP, etc.).
    _tier="$1"
    [ -n "${HOME:-}" ] || return 0
    [ -d "$HOME" ] || return 0
    [ -w "$HOME" ] || return 0
    _logfile="$HOME/.lcsas-restore-log"
    _ts="$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || true)"
    [ -n "$_ts" ] || return 0
    _tenant="$(basename "$REPO" 2>/dev/null || printf 'unknown')"
    _discs="$(session_disc_count)"
    _line="$_ts  backup_set=$_tenant  restore_folder=$RESTORE_FOLDER  snapshot=$SNAP  platform=$TARGET"
    _line="$_line  tier=$_tier  discs=$_discs  result=$2"
    printf '%s\n' "$_line" >> "$_logfile" 2>/dev/null || true
}

# ── Another backup set (C6) ───────────────────────────────────────
#
# After a restore that succeeds, a reader who chose the set from the
# list may want another set from the same discs (documents, then
# photos).  Asking here, before the exit handler deletes the tools
# folder, keeps its copies and its pack cache for that set: the script
# starts again from the set list with no META disc.  Only when there is
# another set not restored yet, and someone can answer (is_interactive);
# LCSAS_ANOTHER_SET=0 skips it.  N, Q or the end of the input ends the
# run, and the tools folder goes; an empty answer asks again (#966).  The next set goes into
# a NEW folder by default, <first set's folder>-<set> (#1008): restored on
# top of this one, the two sets' files would be mixed (the target guard
# says so too).
offer_another_set() {
    [ "${LCSAS_ANOTHER_SET:-1}" != 0 ] || return 0
    [ "$REPO_COUNT" -gt 1 ] || return 0
    # The sets this run (and the runs before it, LCSAS_SETS_RESTORED) have
    # restored: with none left, no question (#966).
    LCSAS_SETS_RESTORED="${LCSAS_SETS_RESTORED:-}${LCSAS_SETS_RESTORED:+$NL}$SET_ID"
    _os_left=0
    _os_ifs="$IFS"; IFS="$NL"
    for _os_c in $REPO_CANDIDATES; do
        case "$NL$LCSAS_SETS_RESTORED$NL" in
            *"$NL${_os_c##*/}$NL"*) ;;
            *) _os_left=1 ;;
        esac
    done
    IFS="$_os_ifs"
    [ "$_os_left" = 1 ] || return 0
    is_interactive || return 0
    # The password is not needed any more (#966).
    [ -z "${PWFILE_TMP:-}" ] || rm -f "$PWFILE_TMP"
    # An empty answer asks again (#966): an ENTER pressed late, after a
    # disc mounted by itself, ended the run and deleted the tools folder
    # and the pack cache.  Only n (or Q) ends; so does the end of the
    # input, so a run nobody answers cannot loop.
    while :; do
        printf '\nRestore another backup set from these discs? [y/N] ' >&2
        _os_ans=""
        IFS= read -r _os_ans || return 0
        case "$_os_ans" in
            y|Y|yes|Yes|YES) break ;;
            n|N|no|No|NO|q|Q) return 0 ;;
            *) printf 'Please type y or n, then ENTER.\n' >&2 ;;
        esac
    done
    # The folder is asked after the next run's set list, as restore.bat
    # asks it (#984): pick the set, then where it goes.  Its default is
    # this base, a dash and the set's name (#1008).  The base is the
    # first set's folder, kept for a third set; a resumed run (resume.sh
    # does not carry it) restored into <base>-<this set> finds it again.
    if [ -z "${LCSAS_NEXT_FOLDER:-}" ]; then
        LCSAS_NEXT_FOLDER="$TARGET_ABS"
        _os_own="-$(set_folder_name "$REPO")"
        case "$LCSAS_NEXT_FOLDER" in
            ?*"$_os_own") LCSAS_NEXT_FOLDER="${LCSAS_NEXT_FOLDER%"$_os_own"}" ;;
        esac
    fi
    # This run's own files go now (exec skips the exit handler); the
    # tools folder stays for the next set.
    [ -z "${PWFILE_TMP:-}" ] || rm -f "$PWFILE_TMP"
    [ -z "${TIER_ERR:-}" ] || rm -f "$TIER_ERR"
    drop_shares
    [ -z "${RUN_TMP:-}" ] || rm_tree "$RUN_TMP" || true
    # A pack cache this run put in its own temporary folder (which is
    # gone now) is not handed on: the next run picks its own.
    if [ "$_cache_auto" = 1 ]; then unset LCSAS_PACK_CACHE_DIR; fi
    unset LCSAS_BACKUP_SET LCSAS_PASSWORD LCSAS_PASSWORD_FILE LCSAS_SHARES_DIR LCSAS_RESUME
    LCSAS_NEWEST_DISC_PROMPT=0
    # Q at the next run's set list then ends with 0 (another_pass_done).
    LCSAS_ANOTHER_PASS=1
    export LCSAS_NEWEST_DISC_PROMPT LCSAS_ANOTHER_PASS LCSAS_SETS_RESTORED \
           LCSAS_NEXT_FOLDER
    if [ -n "$TOOLS" ]; then
        LCSAS_TOOLS_DIR="$TOOLS"
        export LCSAS_TOOLS_DIR
    fi
    printf '[restore.sh] starting again for the next backup set\n' >&2
    cd / 2>/dev/null || true
    exec sh "$SCRIPT" --snapshot latest -- "$RECOVERY"
}

# restore_done: the set is restored.  resume.sh would carry on a
# restore that finished, so it goes; and from here any exit, Ctrl-C at
# the "another set?" questions too, removes the tools folder.
restore_done() {
    RESTORE_DONE=1
    if [ -n "$TOOLS" ]; then rm -f "$TOOLS/resume.sh"; fi
}

# restore_succeeded TIER: the restore is done; log it, offer another
# set, and exit 0.
restore_succeeded() {
    write_session_log "$1" ok
    restore_done
    say_restored
    offer_another_set
    # The run ends here after a complete restore: the exit handler says
    # so, once the tools folder is gone (#1002).
    SAY_FINISHED=1
    exit 0
}

# say_restored: the end of a restore that worked says where the files
# are and how many (#966).  (The backup's date is the reader's to print.)
#
# #1303: it counts what the restore program's own lines count, every item
# that is not a folder (a link is one), and not the list of items the
# program itself wrote.  The dot: the folder named may be a link to one.
say_restored() {
    _sr_n="$(find "$TARGET_ABS/." ! -type d ! -name .lcsas-restore-marker 2>/dev/null \
             | wc -l | tr -d ' ')"
    _sr_line=""
    if [ -f "$TARGET_ABS/RESTORE_FAILURES.txt" ]; then
        IFS= read -r _sr_line < "$TARGET_ABS/RESTORE_FAILURES.txt" 2>/dev/null || true
    fi
    case "$_sr_line" in "LCSAS "*) _sr_n=$((_sr_n - 1)) ;; esac
    _sr_f=files
    [ "$_sr_n" != 1 ] || _sr_f="file"
    printf '\n============================================================\n' >&2
    printf ' Restore complete.  %s %s restored to:\n' "${_sr_n:-0}" "$_sr_f" >&2
    printf '    %s\n' "$TARGET_ABS" >&2
    if [ -n "$OLDER_DISC" ]; then
        # #1002: nothing after the choice said an older backup was restored.
        printf ' This was an OLDER backup (disc %s).  If you find\n' "$OLDER_DISC" >&2
        printf ' a data disc with a later label, or the discs kept at another\n' >&2
        printf ' location, run the restore again with them.\n' >&2
    fi
    if [ -n "$LEFT_OFF_N" ]; then
        # #1317: the disc said that it leaves out newer backups: said
        # when its copy was taken, and again here, with what to do.
        say_left_off "$LEFT_OFF_LABEL" "$SET_NAME" ' '
        printf ' To restore the newest backup, run the restore again from the META\n' >&2
        printf ' disc, into a new, empty folder: when it asks for the newest data\n' >&2
        printf ' disc, put in the highest-numbered disc kept at the other location.\n' >&2
    fi
    printf '============================================================\n' >&2
}

# EXIT_NOT_ALL_RESTORED: the restore finished, but some items could not
# be restored (#799).  Kept apart from a failed run (1) and from 2,
# restore.sh's usage error.  Tier 1 (#872) and tier 3 (#875) exit 4 for
# the same.
EXIT_NOT_ALL_RESTORED=4

# The restore's list of the items it could not restore (#783).
FAILURES_FILE="$RESTORE_FOLDER/RESTORE_FAILURES.txt"

# drop_old_failures: remove a RESTORE_FAILURES.txt an earlier restore
# left in the target (only one that starts with the tiers' header), so
# that one there after a tier has run was written by this run.  The
# tiers remove it themselves only when they have nothing to list.
drop_old_failures() {
    [ -f "$FAILURES_FILE" ] && [ ! -L "$FAILURES_FILE" ] || return 0
    _dof_line=""
    IFS= read -r _dof_line < "$FAILURES_FILE" 2>/dev/null || true
    case "$_dof_line" in
        "LCSAS "*) rm -f "$FAILURES_FILE" ;;
    esac
    return 0
}

# TIER_ERR (set with the exit handler): a copy of what the running
# tier prints, made by run_tier.  Empty: no copy could be made (no
# temporary file), so the messages are only shown.

# run_tier CMD...: run one tier's program (#799).  Its messages show as
# they come, and a copy goes to $TIER_ERR; TIER_RC is its exit code.
# The exit code comes back through a pipe, not a file: on a full disk a
# file could not hold it, and 74 is the code that says the disk is full.
#
# Portability: restore.sh is #!/bin/sh, so no `tee >(...)`.  The
# program's stderr goes into the pipe to tee, its stdout back to the
# real stdout through fd 3 (opened around the assignment), and its exit
# code to fd 4, which the command substitution reads.  POSIX sh has no
# PIPESTATUS or pipefail, hence fd 4.  stdin is not touched: the disc
# prompt of tiers 1 and 3 still reads it in real time.
run_tier() {
    _rt_log="${TIER_ERR:-/dev/null}"
    {
        TIER_RC="$(
            {
                { _rt_rc=0; "$@" 4>&- || _rt_rc=$?; echo "$_rt_rc" >&4; } \
                    2>&1 1>&3 3>&- | tee "$_rt_log" >&2 3>&- 4>&- || true
            } 4>&1
        )"
    } 3>&1
    case "$TIER_RC" in ''|*[!0-9]*) TIER_RC=1 ;; esac
}

# tier_said TEXT: the running tier printed TEXT (in the copy run_tier
# kept).
tier_said() {
    [ -n "$TIER_ERR" ] && grep -qF -- "$1" "$TIER_ERR" 2>/dev/null
}

# say_wrong_password TIER: a key rejected the password at TIER.
say_wrong_password() {
    printf '[tier %s] wrong password: the key of this backup set rejected it, and\n' "$1" >&2
    printf '        other tiers use the same keys, so not retrying.\n'         >&2
    printf '        Check the password (and any share cards).\n'               >&2
}

# failures_missing: how many rows of RESTORE_FAILURES.txt say "pack not
# found": data on a disc that was not in a drive while the reader could
# not ask for it (no terminal, #909).
failures_missing() {
    awk -F "$TAB" '
        { sub(/\r$/, "") }
        body && $2 ~ /^pack not found: / { n++ }
        $0 == "path" FS "reason" FS "blob_id" { body = 1 }
        END { print n + 0 }' "$FAILURES_FILE" 2>/dev/null || echo 0
}

# not_all_restored TIER: the restore finished, but some items could not
# be restored; they are listed in RESTORE_FAILURES.txt (#799).  Exit 4.
# When none of them is "pack not found", nothing is left to carry on:
# running resume.sh would only skip the same items again.  So it is the
# end of this set: log it, offer another set, and exit 4.
# A "pack not found" row is a disc that was not there (#887): the same
# restore, run again with that disc in, restores it.  Then resume.sh and
# the tools folder stay (no restore_done), and no other set is offered:
# its run would write over this set's resume.sh.
not_all_restored() {
    _nr_missing="$(failures_missing)"
    write_session_log "$1" not-all-restored
    {
        # #1002: "entries", and what one can be: a row of the list may
        # be a whole folder.  rc14 Q3: no count here: the restore
        # program's own count of files, just above, is the only number.
        printf '\n[restore.sh] The restore finished, but some entries could not be restored.\n'
        printf '[restore.sh] An entry can be a whole folder: the files inside it are missing too.\n'
        printf '[restore.sh] Everything else was restored to %s\n' "$RESTORE_FOLDER"
        printf '[restore.sh] The items, and why, are listed in\n'
        printf '                 %s\n' "$FAILURES_FILE"
        printf '[restore.sh] See "ITEMS NOT RESTORED" in RESTORE.txt for what to do.\n'
    } >&2
    NOT_ALL_SAID=1
    if [ "$_nr_missing" -gt 0 ] 2>/dev/null; then
        DISCS_MISSING=1
        {
            printf '\nSome of them could not be read: a data disc was not in a drive\n'
            printf '("pack not found" in that list).  Insert the data disc(s), then\n'
            printf 'run the same restore again, into the same folder:\n'
            if [ -n "$TOOLS" ] && [ -f "$TOOLS/resume.sh" ]; then
                printf '    sh %s\n' "$(sh_word "$TOOLS/resume.sh")"
                printf 'The META disc is not needed for that.  '
            else
                printf '    restore.sh from the META disc, into %s\n' "$RESTORE_FOLDER"
            fi
            printf 'It skips the files already restored.\n'
            printf 'Run in a terminal window, it asks for each disc it needs by\n'
            printf 'its label.  If you do not have one of them, type s at its\n'
            printf 'question: that disc is skipped and the restore finishes.\n'
        } >&2
        exit "$EXIT_NOT_ALL_RESTORED"
    fi
    restore_done
    offer_another_set
    exit "$EXIT_NOT_ALL_RESTORED"
}

# tier_ended TIER KIND: act on TIER_RC, the exit code of tier TIER, whose
# program is KIND: lcsas (tier 1), python (tier 3), rustic or restic
# (tiers 2 and 2b, whose program is $STOOL).  Every outcome but a
# failure ends the run here: success (0), not all items restored (4),
# the disk full (74), q at a disc prompt (75), a wrong password (77).
# A failure returns, and the caller falls through to the next tier
# (LCSAS_TIER_FALLBACK=1) or exits.
tier_ended() {
    _te_rc="$TIER_RC"
    [ "$_te_rc" -ne 0 ] || restore_succeeded "$1"
    case "$2" in
        lcsas|python)
            # --snapshot named no snapshot of the set (#966), or more
            # than one (#1219): an argument error, so no resume.sh (it
            # would carry the same id).
            if [ "$SNAP" != latest ] && tier_said "snapshot not found"; then
                write_session_log "$1" "failed-$_te_rc"
                if [ -n "$TOOLS" ]; then rm -f "$TOOLS/resume.sh"; fi
                if tier_said "snapshots start with it)"; then
                    printf 'More than one snapshot of %s starts with %s.  List them with\n' "$SET_NAME" "$SNAP" >&2
                else
                    printf 'No snapshot of %s starts with %s.  List them with\n' "$SET_NAME" "$SNAP" >&2
                fi
                printf '    sh restore.sh --list-snapshots\n' >&2
                printf 'and give one with --snapshot ID (or leave --snapshot out: the latest).\n' >&2
                exit 1
            fi
            if [ "$_te_rc" -eq 77 ]; then
                write_session_log "$1" wrong-password
                say_wrong_password "$1"
                exit 77
            fi
            if [ "$_te_rc" -eq 75 ]; then
                # q at the disc prompt (#615), or tier 3's input ended
                # there: a pause, not a failure.  The exit handler keeps
                # the tools folder and says how to carry on.
                write_session_log "$1" stopped
                printf '[tier %s] stopped at the disc prompt at your request.\n' "$1" >&2
                exit 75
            fi
            if [ "$_te_rc" -eq 74 ]; then
                # The disk filled up.  Files restored so far stay.
                write_session_log "$1" disk-full
                printf '[tier %s] the disk is full.  Free some space (or restore to a\n' "$1" >&2
                printf '         bigger disk), then carry on as below.\n' >&2
                _te_dev=""
                if [ -n "${LCSAS_PACK_CACHE_DIR:-}" ] \
                        && [ -d "$LCSAS_PACK_CACHE_DIR/data" ]; then
                    # #1219: often the biggest thing on that disk.  Only
                    # when it is on the disk that filled up, the restore
                    # folder's: elsewhere, deleting it makes no room.
                    _te_dev="$(fs_dev_for "$RESTORE_FOLDER")"
                    if [ "$_te_dev" != "$(fs_dev_for "$LCSAS_PACK_CACHE_DIR")" ]; then
                        _te_dev=""
                    fi
                fi
                if [ -n "$_te_dev" ]; then
                    printf '         The pack cache, the copies of the discs read so far, is in\n' >&2
                    printf '           %s\n' "$LCSAS_PACK_CACHE_DIR" >&2
                    printf '         What is in it can be deleted to make room; the restore then\n' >&2
                    printf '         asks for those discs again.\n' >&2
                fi
                exit 74
            fi
            # The tier finished, but some items were not restored: tier
            # 1 (#872) and tier 3 (#875) exit 4 for that, as this script
            # does, and list them in RESTORE_FAILURES.txt.  Since #909
            # that includes data they could not read: a damaged pack, or
            # a disc that was not there ("pack not found", for which
            # not_all_restored keeps resume.sh).  Exit 1 is a walk that
            # stopped early, which needs a resume.
            if [ "$_te_rc" -eq "$EXIT_NOT_ALL_RESTORED" ]; then
                not_all_restored "$1"
            fi
            # Only for an older disc's tier 3 (before rc10, #875): it
            # said the same with exit 2, which is also its usage error,
            # so its words and this run's list (drop_old_failures) must
            # be there too.
            if [ -f "$FAILURES_FILE" ]; then
                if [ "$2" = python ] && [ "$_te_rc" -eq 2 ] \
                   && { tier_said "item(s) were NOT restored." \
                        || tier_said "could NOT be restored"; }; then
                    not_all_restored "$1"
                fi
            fi
            ;;
        rustic|restic)
            # #805: rustic and restic say "wrong password" in their own
            # words (rustic exits 1, restic 12): ask them again.
            if rejects_password "$2" "$STOOL"; then
                write_session_log "$1" wrong-password
                say_wrong_password "$1"
                exit 77
            fi
            ;;
    esac
    write_session_log "$1" "failed-$_te_rc"
    return 0
}

# say_crashed TIER PROGRAM: tier TIER's PROGRAM was killed by a
# signal (TIER_RC is 128 or more, #1069), and with LCSAS_TIER_FALLBACK=0
# the run ends here: the next tiers are tried only with
# LCSAS_TIER_FALLBACK=1, so this names it, and the exit handler puts it
# in front of the resume.sh command (TIER_CRASHED).  Not for Ctrl-C,
# TERM or a closed terminal (130, 143, 129): those stopped it on purpose.
say_crashed() {
    case "$TIER_RC" in 129|130|143) return 0 ;; esac
    [ "$TIER_RC" -ge 128 ] || return 0
    TIER_CRASHED=1
    printf '\n[tier %s] %s stopped with exit code %s (%s).\n' \
           "$1" "$2" "$TIER_RC" "$(signal_words "$TIER_RC")" >&2
    printf 'Running it again would only crash the same way.  The disc has other\n' >&2
    printf 'restore programs, which are tried only with LCSAS_TIER_FALLBACK=1:\n' >&2
    printf 'then the next one is tried when one fails.\n' >&2
    if [ -z "${TOOLS:-}" ] || [ ! -f "$TOOLS/resume.sh" ]; then
        printf 'Run the same command again with LCSAS_TIER_FALLBACK=1 in front, for example\n' >&2
        printf '    LCSAS_TIER_FALLBACK=1 sh %s\n' "$(sh_word "$SCRIPT")" >&2
    fi
}

# say_failed: the tier failed in another way, and with
# LCSAS_TIER_FALLBACK=0 the run ends with other tiers untried.  Nothing
# named that switch, so the reader ran the same tier again and again
# (#1224).  The exit handler says it, after the resume.sh command
# (TIER_FAILED); with no resume.sh it is said here.  Not after a crash
# (say_crashed), nor for a code of 128 and up: a signal stopped it.  The
# codes tier_ended reports itself (4, 74, 75, 77) do not come here.
say_failed() {
    [ "$TIER_RC" -lt 128 ] || return 0
    TIER_FAILED=1
    if [ -z "${TOOLS:-}" ] || [ ! -f "$TOOLS/resume.sh" ]; then
        printf '\nRun the same command again.  If it stops the same way again, put\n' >&2
        printf 'LCSAS_TIER_FALLBACK=1 in front, for example\n' >&2
        printf '    LCSAS_TIER_FALLBACK=1 sh %s\n' "$(sh_word "$SCRIPT")" >&2
        printf 'That tries the other restore programs on the disc.\n' >&2
    fi
}

# tier_exit: end the run after a failed last tier, with its exit code,
# unless that code means something else here: 4 (not all restored) and
# 2 (this script's usage error; a tier's 2 is its own usage error, owner
# decision on #887) end it with 1, a failure that can be carried on.
tier_exit() {
    [ "$TIER_RC" -ne "$EXIT_NOT_ALL_RESTORED" ] || exit 1
    [ "$TIER_RC" -ne 2 ] || exit 1
    exit "$TIER_RC"
}

# tier_err_file: a new file for the copy of a tier's messages, in
# TIER_ERR; none when no temporary file can be made (then the messages
# are only shown, and a restore that finished without some items is
# reported as a failure).
tier_err_file() {
    [ -z "$TIER_ERR" ] || rm -f "$TIER_ERR"
    TIER_ERR="$(tmp_file lcsas-tier-err)" || TIER_ERR=""
    [ -n "$TIER_ERR" ] \
        || printf '[restore.sh] cannot make a temporary file in %s or /tmp; going on without one\n' \
                  "${TMPDIR:-/tmp}" >&2
}

# tier3_replay: after a tier-3 failure, show its messages again under a
# labelled separator (#240), so the cause is not lost among the lines
# before it.  Not after an outcome tier_ended reports itself.
tier3_replay() {
    case "$TIER_RC" in 0|4|74|75|77) return 0 ;; esac
    [ -n "$TIER_ERR" ] && [ -s "$TIER_ERR" ] || return 0
    # An older disc's tier 3 said "finished, not all restored" with
    # exit 2 (before rc10, #875); see tier_ended.
    if [ "$TIER_RC" -eq 2 ] && [ -f "$FAILURES_FILE" ] \
       && { tier_said "item(s) were NOT restored." \
            || tier_said "could NOT be restored"; }; then
        return 0
    fi
    printf '\n[tier 3] FAILED (rc=%d)\n' "$TIER_RC" >&2
    printf '[tier 3] -------------- captured stderr --------------\n' >&2
    sed 's/^/[tier 3] /' "$TIER_ERR" >&2
    printf '[tier 3] --------------------------------------------\n' >&2
}

# ── Where rustic and restic write (#1321) ─────────────────────────
#
# On a damaged pack restic ends with 1, but leaves the files it could not
# finish at their names, with holes, and with the size and date of the
# whole file.  Tiers 1 and 3 keep a file with the right size and date
# unread: right for their own files, which get their name only when they
# are finished.  So rustic and restic get the same rule: they write into
# a folder of their own in the restore folder, $STAGE/files, and what is
# in it is moved into place only when the program ended with 0.  Nothing
# they left half-done is ever at its name, whatever stopped them (a power
# cut too) and whatever runs next.  Up to rc16 they wrote straight into
# the restore folder, and a restore ended 0 with wrong files.
STAGE="$RESTORE_FOLDER/LCSAS_NOT_FINISHED"
STAGE_NOTE="LCSAS: the files in this folder are of a restore that did not finish."

# stage_drop: remove $STAGE, if it is there and ours (its note says so,
# or it is empty: stopped before the note).  1 when it is still there.
stage_drop() {
    [ -e "$STAGE" ] || [ -L "$STAGE" ] || return 0
    [ -d "$STAGE" ] && [ ! -L "$STAGE" ] || return 1
    if [ -n "$(ls -A "$STAGE" 2>/dev/null)" ]; then
        _sd_line=""
        [ ! -f "$STAGE/READ_ME.txt" ] \
            || IFS= read -r _sd_line < "$STAGE/READ_ME.txt" || true
        # An empty note: a power cut can lose what was just written.
        [ "$_sd_line" = "$STAGE_NOTE" ] \
            || { [ -f "$STAGE/READ_ME.txt" ] && [ ! -s "$STAGE/READ_ME.txt" ]; } \
            || return 1
    fi
    # The note goes last: a removal that is stopped can be done again.  A
    # restored folder can be read-only, or closed to its owner.
    rm -rf "$STAGE/files" 2>/dev/null \
        || { chmod -R u+rwx "$STAGE/files" 2>/dev/null || true
             rm -rf "$STAGE/files" 2>/dev/null; } || return 1
    rm -rf "$STAGE" 2>/dev/null || return 1
}

# stage_new: make $STAGE/files, empty.
stage_new() {
    stage_drop && mkdir "$STAGE" 2>/dev/null || return 1
    {
        printf '%s\n' "$STAGE_NOTE"
        printf 'rustic or restic wrote them.  Some may be incomplete, although their\n'
        printf 'size and date look right.  When every file is right, restore.sh moves\n'
        printf 'them all into the folder above this one and removes this folder.\n'
        printf 'If it is still here and no restore is running, run the restore again:\n'
        printf 'it removes this folder and restores the files from the discs.\n'
    } 2>/dev/null > "$STAGE/READ_ME.txt" || return 1
    mkdir "$STAGE/files" 2>/dev/null
}

# stage_merge FROM TO: move everything in the folder FROM into the folder
# TO, on the same disk: each file is renamed, not copied, a hundred to
# one mv.  A folder that is in both is merged; whatever else is in the
# way is replaced, a link never followed, but a folder where the backup
# has a file is left, as at tiers 1 and 3.  STAGE_BAD=1 when something
# could not be moved.
stage_merge() {
    for _sm_e in "$1"/* "$1"/.[!.]* "$1"/..?*; do
        _sm_to="$2/${_sm_e##*/}"
        if [ ! -d "$_sm_e" ] || [ -L "$_sm_e" ]; then continue; fi
        if [ ! -d "$_sm_to" ] || [ -L "$_sm_to" ]; then continue; fi
        # A backup that holds a folder of this very name at its top.
        if [ "$_sm_to" = "$STAGE" ]; then STAGE_BAD=1; continue; fi
        stage_merge_folder "$_sm_e" "$_sm_to"
    done
    # The folders in both are done; from here on nothing recurses, so
    # the names can go into "$@".
    _sm_from="$1"; _sm_dst="$2"
    set --
    for _sm_e in "$_sm_from"/* "$_sm_from"/.[!.]* "$_sm_from"/..?*; do
        [ -e "$_sm_e" ] || [ -L "$_sm_e" ] || continue
        _sm_to="$_sm_dst/${_sm_e##*/}"
        _sm_dir=0
        if [ -d "$_sm_e" ] && [ ! -L "$_sm_e" ]; then _sm_dir=1; fi
        if [ -d "$_sm_to" ] && [ ! -L "$_sm_to" ]; then
            if [ "$_sm_dir" = 0 ]; then
                printf '[restore.sh] not put in place, a folder with this name is already there:\n' >&2
                printf '    %s\n' "$_sm_to" >&2
                STAGE_BAD=1
            fi
            continue
        fi
        if [ -L "$_sm_to" ] || { [ "$_sm_dir" = 1 ] && [ -e "$_sm_to" ]; }; then
            rm -f "$_sm_to" || { STAGE_BAD=1; continue; }
        fi
        if [ "$_sm_dir" = 1 ] && [ ! -w "$_sm_e" ]; then
            # A read-only folder cannot be moved to another folder.
            if chmod u+w "$_sm_e" && mv -f "$_sm_e" "$_sm_dst/"; then
                chmod u-w "$_sm_to" || true
            else
                STAGE_BAD=1
            fi
            continue
        fi
        set -- "$@" "$_sm_e"
        if [ "$#" -ge 100 ]; then
            mv -f "$@" "$_sm_dst/" || STAGE_BAD=1
            set --
        fi
    done
    [ "$#" -eq 0 ] || mv -f "$@" "$_sm_dst/" || STAGE_BAD=1
}

# stage_merge_folder FROM TO: stage_merge for a folder in both: TO also
# gets FROM's owner (as root), mode and times.  ($3 and $4 stay this
# call's own while stage_merge calls it again.)
stage_merge_folder() {
    _sm_n=$((_sm_n + 1))
    set -- "$1" "$2" "$(stat -c '%u:%g %a' "$1" 2>/dev/null \
                        || stat -f '%u:%g %Mp%Lp' "$1" 2>/dev/null || true)" \
           "$STAGE/.time$_sm_n"
    touch -r "$1" "$4" 2>/dev/null || true
    chmod u+rwx "$1" "$2" 2>/dev/null || true
    stage_merge "$1" "$2"
    if [ -n "$3" ]; then
        if [ "$(id -u 2>/dev/null)" = 0 ]; then chown "${3% *}" "$2" 2>/dev/null || true; fi
        chmod "${3#* }" "$2" 2>/dev/null || true
    fi
    if [ -e "$4" ]; then touch -r "$4" "$2" 2>/dev/null || true; fi
}

# stock_run KIND BIN ARGS...: run rustic or restic (stool_run), whose
# ARGS name $STAGE/files as the folder to restore into, and put the
# files in place when it ended with 0.  TIER_RC is its exit code, or 1
# when the files could not be put in place.
stock_run() {
    TIER_RC=0
    if ! stage_new; then
        printf '[restore.sh] cannot make the folder %s,\n' "$STAGE" >&2
        printf '             which %s needs for the files it restores\n' "$1" >&2
        TIER_RC=1
        return 0
    fi
    STAGE_BUSY="$1"
    stool_run "$@" || TIER_RC=$?
    if [ "$TIER_RC" -eq 0 ]; then
        STAGE_BAD=0; _sm_n=0
        stage_merge "$STAGE/files" "$RESTORE_FOLDER"
        # (Every pack was read then: none to look for, t2_recheck.)
        [ "$STAGE_BAD" = 0 ] || { TIER_RC=1; T2_IN_PLACE=0; }
    fi
    STAGE_BUSY=""
    [ "$TIER_RC" -ne 0 ] || stage_drop || true
}

# stage_failed TIER KIND NEXT: rustic or restic did not restore the set.
# What it wrote is removed: tier NEXT restores the files again.  When no
# other program can run here it is all there is, so it is kept, apart.
stage_failed() {
    if [ "$3" = 3 ] && ! t2_tier3_here \
       && [ -n "$(ls -A "$STAGE/files" 2>/dev/null)" ]; then
        printf '\n[tier %s] %s did not restore everything, and no other restore program can\n' "$1" "$2" >&2
        printf '         run here.  What it restored is kept in\n' >&2
        printf '             %s\n' "$STAGE/files" >&2
        printf '         A file it named in an error above may be incomplete, although its\n' >&2
        printf '         size and date look right.  Copy what you need from there: the next\n' >&2
        printf '         restore into this folder removes it and starts again.\n' >&2
        return 0
    fi
    stage_drop || printf '[restore.sh] could not remove %s; do not use the files in it\n' "$STAGE" >&2
}

# try_tier TIER KIND NEXT CMD...: run tier TIER's program, CMD (KIND as
# for tier_ended), and act on its exit code (tier_ended).  A failure
# falls through to tier NEXT with LCSAS_TIER_FALLBACK=1, or when tier 1
# never ran (T1_RAN: tiers 2 and 2b are then the first tiers, #1231);
# otherwise, or with no NEXT, it ends the run with the tier's exit code.
#
# Tiers 1 and 3 (lcsas, python) run through run_tier, which keeps a copy
# of their messages for tier_ended.  Tier 3 asks for the password again
# when a key rejects it and someone is there (#805; tier 1 never sees a
# wrong password: the check before it asks again).  Tiers 2 and 2b keep
# the terminal as their stderr for their progress bars, so nothing is
# copied: tier_ended finds a wrong password by asking them again.  They
# write into $STAGE first (stock_run, #1321).
try_tier() {
    _tt_tier="$1"; _tt_kind="$2"; _tt_next="$3"; shift 3
    TIER_STARTED=1
    if [ -e "$STAGE" ]; then
        printf '[restore.sh] removing what an earlier, unfinished run of rustic or restic left in\n' >&2
        printf '    %s\n' "$STAGE" >&2
        # Left there, it does no harm: no reader looks in it.
        stage_drop || printf '[restore.sh] could not remove it; do not use the files in it\n' >&2
    fi
    case "$_tt_kind" in
        lcsas|python)
            tier_err_file
            while :; do
                drop_old_failures
                run_tier "$@"
                if [ "$_tt_kind" != python ] || [ "$TIER_RC" -ne 77 ] \
                   || ! is_interactive; then
                    break
                fi
                printf 'That password was not accepted for %s.\n' "$SET_NAME" >&2
                _tt_old="$PWFILE"
                [ -n "$PWFILE_TMP" ] || new_pwfile
                ask_typed
                if [ "$PWFILE" != "$_tt_old" ]; then
                    # #1194: the password came from the reader's own
                    # file, and the one typed is in a new temporary file:
                    # the program is given that one.  It went on reading
                    # the old file, and refused every right password.
                    _tt_prev=""
                    for _tt_arg do
                        shift
                        if [ "$_tt_prev" = --password-file ]; then
                            set -- "$@" "$PWFILE"
                        else
                            set -- "$@" "$_tt_arg"
                        fi
                        _tt_prev="$_tt_arg"
                    done
                fi
            done
            [ "$_tt_kind" != python ] || tier3_replay ;;
        *)
            STOOL="$1"
            stock_run "$_tt_kind" "$@"
            if [ "$TIER_RC" -ne 0 ] && ! rejects_password "$_tt_kind" "$STOOL" \
               && t2_recheck; then
                printf '[tier %s] running %s once more, on the good copies\n' \
                       "$_tt_tier" "$_tt_kind" >&2
                stock_run "$_tt_kind" "$@"
            fi
            [ "$TIER_RC" -eq 0 ] || stage_failed "$_tt_tier" "$_tt_kind" "$_tt_next" ;;
    esac
    tier_ended "$_tt_tier" "$_tt_kind"
    if [ -n "$_tt_next" ] && { [ "$FALLBACK" = "1" ] || [ "$T1_RAN" = 0 ]; }; then
        printf '[tier %s] exited %d, falling through to tier %s\n' \
               "$_tt_tier" "$TIER_RC" "$_tt_next" >&2
    else
        if [ -n "$_tt_next" ]; then
            say_crashed "$_tt_tier" "$(basename "$1")"
            say_failed
        fi
        tier_exit
    fi
}

# ── Tier dispatch ─────────────────────────────────────────────────
#
# Each tier is tried in priority order, and the first one that can run
# is the restore: by default its exit code ends the run (try_tier).
# That matches the bare-minimum restore story: tier 1 IS the restore,
# and it has to work.  Tiers are run, not exec'd, so the EXIT trap
# still shreds the temporary password file (#363).
#
# Opt-in fallback (LCSAS_TIER_FALLBACK=1): a tier that fails falls
# through to the next one.  Useful when the heir suspects a bug in a
# higher tier and wants the script to walk the cascade for them.  With
# no tier 1 here (missing, or it cannot run), tiers 2 and 2b fall
# through without it (#1231): see the tier 2 section.  A
# wrong password (77), q at a disc prompt (75), a full disk (74) and a
# restore that finished without some items (4) end the run even then
# (tier_ended): the next tier would only do the same, or redo a
# finished restore.  The session log line is written once a tier has
# run (#805).

RESTORE_BIN="$RECOVERY/bin/$TARGET/lcsas-restore"
RUSTIC_BIN="$RECOVERY/bin/$TARGET/rustic-static"
FALLBACK="${LCSAS_TIER_FALLBACK:-0}"
# 1 once tier 1 has run: after that, only LCSAS_TIER_FALLBACK=1 lets a
# failed tier fall through.  With no tier 1, tiers 2 and 2b fall through
# anyway (#1231, see try_tier).
T1_RAN=0

# The person chose an older disc at the older-disc question (#1002): say
# so before the restore starts.  The reader then says "Restoring the
# backup of DATE, the newest on this disc" (#1008), so the two lines
# agree.
if [ -n "$OLDER_DISC" ]; then
    # #1317: "a later disc holds a newer one" was false when the newer
    # backup is on another location's lower-numbered discs.
    printf '\nYou chose an older disc.  The backup restored next is the newest on THIS\n' >&2
    printf 'disc; a newer data disc, or the highest-numbered disc kept at another\n' >&2
    printf 'location, may hold a newer one.\n' >&2
fi
# #1303: the reader says that it copies the discs, and where to; that the
# copies do not stay is this script's to say (a folder the person named in
# LCSAS_PACK_CACHE_DIR does stay).
if [ "$_cache_auto" = 1 ] && [ -n "$LCSAS_PACK_CACHE_DIR" ]; then
    printf '[lcsas-restore] what is copied off the discs goes to %s\n' "$LCSAS_PACK_CACHE_DIR" >&2
    printf '                and is deleted once the restore has finished.\n' >&2
fi
if [ -n "$OLD_ARM" ]; then
    # #803: built for ARMv7, they stop with an illegal instruction here.
    printf '[tier 1] skipped: lcsas-restore needs an ARMv7 or newer processor\n' >&2
    printf '[tier 2] skipped: rustic-static needs an ARMv7 or newer processor\n' >&2
    RESTORE_BIN=""
    RUSTIC_BIN=""
fi

# Issue #223 -- present-but-corrupted tier binaries.  `[ -x BIN ]` only
# checks the executable bit.  A zero-byte file would run as an empty
# script that exits 0 (a restore that "succeeded" with nothing), and a
# wrong-arch binary exits 126.  bin_preflight_ok (with the password
# helpers above) runs `--help` first: it fails on an empty file, an
# exec-format error (126, 127) or an illegal instruction (132); any
# other exit code means the program loads, and it is run for real.

# ── Tier 1: prebuilt lcsas-restore (C89, static, no Python) ───────

if [ -x "$RESTORE_BIN" ] && ! bin_preflight_ok "$RESTORE_BIN"; then
    printf '[tier 1] %s is present but failed pre-flight ' "$RESTORE_BIN" >&2
    printf '(zero-byte / wrong arch / corrupted binary); skipping\n' >&2
elif [ -s "$RESTORE_BIN" ] && [ ! -x "$RESTORE_BIN" ]; then
    printf '[tier 1] %s is present but this computer will not run it ' "$RESTORE_BIN" >&2
    printf '(no executable permission, or a noexec mount); skipping.  See ' >&2
    printf 'START_HERE.txt "IF THE COMPUTER REFUSES TO RUN IT".\n' >&2
elif [ -x "$RESTORE_BIN" ]; then
    # #1008: the heir's words; the rust-triple goes to the session log.
    printf '[tier 1] starting the restore program (lcsas-restore)\n' >&2
    T1_RAN=1
    # Leave the meta disc, so this shell does not keep it busy.
    if [ -n "${META_DISC:-}" ]; then cd / 2>/dev/null || true; fi
    # The pack-search / catalog / meta-disc flags as positional params.
    # The lists are newline-delimited, so splitting on $NL (not the
    # default IFS) keeps a spaced path -- e.g. a disc mounted at
    # /media/user/DISC LABEL 1 -- as a single argument (issue #364).
    _oifs=$IFS; IFS=$NL
    # shellcheck disable=SC2086
    set -- $PACK_SEARCH_ARGS $CATALOG_ARG $META_DISC_ARG $INTERACTIVE_ARG
    IFS=$_oifs
    try_tier 1 lcsas 2 "$RESTORE_BIN" --repo "$REPO" --password-file "$PWFILE" \
             --restore-folder "$RESTORE_FOLDER" --snapshot "$SNAP" "$@"
    # #1317: tier 1 asked for discs: the tiers after it read the set
    # from the tools folder's copy, not from whichever disc is in now.
    repo_from_copy
fi

# ── Tier 2: vendored rustic-static, then tier 2b: stock restic ────
#
# Tier 2 is the vendored rustic-static (no Python).  Tier 2b is a fully
# independent, widely-audited reader of the SAME repository format
# (restic is the cryptographically-audited Go original; it restores a
# rustic-written repo byte-identically -- proven by
# tests/recovery_hardening/test_stock_restic_compat.py), so a heir who
# cannot run -- or does not trust -- the binaries we shipped still gets
# an AUTOMATIC, no-LCSAS-code restore before the Python last resort.
# It prefers the per-target stock restic bundled on the meta disc
# (recovery/bin/<arch>/restic), then any restic or rustic on the heir's
# PATH (stdtool_bin).  The bundled restic for armv7 is built by Go for
# ARMv6 too, and runs there (#803).  The fully manual equivalent is
# recovery/docs/RESTORE_STANDARD_TOOLS.txt.
#
# Both read the set from one folder with every pack in it, and cannot
# drive LCSAS's disc swaps (issue #227).  A set whose folder holds its
# own data/ is read where it is; otherwise t2_assemble puts it together
# from the discs, by the set's pack list (#1231), and asks for the
# discs not in a drive.  With no pack list it may use (a disc written
# before rc16, say), or at the answer s, both are skipped and tier 3
# restores, asking for the discs file by file.
#
# With tier 1 here, a failed tier 1 falls through to them only with
# LCSAS_TIER_FALLBACK=1, as before.  With no tier 1 (missing, or it
# cannot run here) they are the first tiers: a failed tier 2 goes on to
# tier 2b, and a failed tier 2b to tier 3, without that variable
# (#1231): rustic and restic are not this archive's own programs.
#
# They run with the terminal as their stderr (their progress bars need
# it), so their messages are not copied: a wrong password is found by
# asking them again (rejects_password, in tier_ended).  Their files go to
# $STAGE/files, and into place when they end with 0 (#1321).

_t2_bin=""
if [ -x "$RUSTIC_BIN" ] && ! bin_preflight_ok "$RUSTIC_BIN"; then
    printf '[tier 2] %s is present but failed pre-flight ' "$RUSTIC_BIN" >&2
    printf '(zero-byte / wrong arch / corrupted binary); skipping\n' >&2
elif [ -x "$RUSTIC_BIN" ]; then
    _t2_bin="$RUSTIC_BIN"
fi
STDTOOL_BIN="$(stdtool_bin)"
_t2b_bin=""
if [ -n "$STDTOOL_BIN" ] && [ -x "$STDTOOL_BIN" ] && bin_preflight_ok "$STDTOOL_BIN"; then
    _t2b_bin="$STDTOOL_BIN"
fi
if [ -n "$_t2_bin$_t2b_bin" ]; then
    if [ -d "$REPO/data" ]; then
        STOOL_REPO="$REPO"
    elif t2_assemble; then
        STOOL_REPO="$T2_REPO"
    else
        _t2_bin=""; _t2b_bin=""; T2_SKIPPED=1
        printf '         Trying the next tool.\n' >&2
    fi
    # #1317: when t2_assemble asked for discs (t2_ask), another disc
    # may be in by now: tier 3 then reads the tools folder's copy.
    # Not otherwise: with no tier 1 and no disc asked for, tier 3 is
    # the first program to read the set, from its own folder.
    if [ "${T2_ASKED:-0}" = 1 ]; then repo_from_copy; fi
fi
if [ -n "$_t2_bin" ]; then
    printf '[tier 2] using vendored rustic-static (%s)\n' "$TARGET" >&2
    _t2_next=3
    [ -z "$_t2b_bin" ] || _t2_next=2b
    try_tier 2 rustic "$_t2_next" "$_t2_bin" restore "$SNAP" "$STAGE/files"
fi
if [ -n "$_t2b_bin" ]; then
    _stdtool_kind="$(stdtool_kind "$_t2b_bin")"
    printf '[tier 2b] using stock %s (%s)\n' "$_stdtool_kind" "$_t2b_bin" >&2
    if [ "$_stdtool_kind" = rustic ]; then
        try_tier 2b rustic 3 "$_t2b_bin" restore "$SNAP" "$STAGE/files"
    else
        try_tier 2b restic 3 "$_t2b_bin" restore "$SNAP" --target "$STAGE/files"
    fi
fi

# ─────────────────────────────────────────────────────────────────
# BARE-MINIMUM PATH ENDS HERE.  Everything above is statically-linked
# C/Rust + POSIX sh, with NO Python dependency at any step.
# ─────────────────────────────────────────────────────────────────

# ── Tier 3: Python fallback (LAST RESORT, off the bare path) ─────

if [ "${LCSAS_ALLOW_PYTHON_TIER:-1}" = "1" ]; then
    # Prefer the per-target bundled CPython (from python-build-standalone)
    # over whatever happens to be on $PATH.  This keeps tier 3 working on
    # hosts that don't have python3 packaged.  Only an interpreter that
    # actually runs counts (#714): see find_tier3_python.
    find_tier3_python
    PYBIN="$TIER3_PYBIN"
    PYREST="$(find_reader_script || true)"
    if [ -n "$PYBIN" ] && [ -n "$PYREST" ]; then
        if [ -n "$TIER3_PYLOADER" ]; then
            printf '[tier 3] the bundled Python cannot start on its own here (no musl loader on this host); running it through the bundled loader %s\n' \
                   "$TIER3_PYLOADER" >&2
        elif [ -n "$TIER3_PY_SKIPPED" ]; then
            printf '[tier 3] the bundled Python cannot run on this host (%s); using the host %s\n' \
                   "$TIER3_PY_WHY" "$PYBIN" >&2
        fi
        printf '[tier 3] falling back to Python (%s + %s)\n' \
               "$PYBIN" "$PYREST" >&2
        # python_reader.py CLI is flag-based:
        #   --repo DIR --password-file FILE --restore-folder DIR [--snapshot ID]
        #   [--mount-point DIR ...] [--interactive on|off|auto]
        # See src/lcsas/restore/_python_reader_cli.py.
        # The pack cache reaches it as the exported LCSAS_PACK_CACHE_DIR
        # (set above; empty: off), as for tier 1 (#602).  A file a
        # stopped run finished is kept, so running again carries on
        # (#729).  --meta-disc: while the meta disc is mounted, tier 3
        # searches nothing on it, as tier 1; each --mount-point is also
        # searched one level down (/media/<user>/<LABEL>), as tier 1
        # walks its mount parents.
        # The non-"latest" sentinel is passed straight through.
        TIER3_SNAP_ARGS=""
        if [ -n "$SNAP" ] && [ "$SNAP" != "latest" ]; then
            TIER3_SNAP_ARGS="--snapshot$NL$SNAP"
        fi
        # Issue #234 -- pass every currently-known data-disc root AND
        # every mount-parent dir as --mount-point so tier 3 can drive
        # the LCSAS disc-swap protocol exactly as tier 1 does: the
        # "--pack-search <root>" pairs of PACK_SEARCH_ARGS (one per data
        # disc found above), then each LCSAS_MOUNT_DIRS entry, where the
        # discs inserted after the prompt are mounted.  The list is
        # newline-delimited with each flag on its own line, so the
        # whole `--pack-search` line is rewritten (a value line with a
        # spaced path is left untouched -- issue #364).
        TIER3_MOUNT_ARGS=""
        if [ -n "$PACK_SEARCH_ARGS" ]; then
            TIER3_MOUNT_ARGS="$(printf '%s\n' "$PACK_SEARCH_ARGS" \
                | sed 's/^--pack-search$/--mount-point/')"
        fi
        OLD_IFS3="$IFS"; IFS=":"
        for parent in $LCSAS_MOUNT_DIRS_EFFECTIVE; do
            IFS="$OLD_IFS3"
            [ -n "$parent" ] || { IFS=":"; continue; }
            # Skip if we already covered this via PACK_SEARCH_ARGS.  Match a
            # whole newline-delimited value line so a spaced parent still
            # compares exactly.
            case "$NL$TIER3_MOUNT_ARGS$NL" in
                *"$NL$parent$NL"*) IFS=":"; continue ;;
            esac
            TIER3_MOUNT_ARGS="$TIER3_MOUNT_ARGS${TIER3_MOUNT_ARGS:+$NL}--mount-point$NL$parent"
            IFS=":"
        done
        IFS="$OLD_IFS3"
        # Issue #239 -- wire PYTHONPATH to the bundled zstandard.
        #
        # `python_reader.py` does `import zstandard` at module top
        # (guarded by try/ImportError: without it the reader uses its
        # slow built-in zstd decoder, #967).  `MetaVolumeBuilder`
        # bundles the package at <META>/tools/lib/python3.X/zstandard/;
        # the bundled per-target CPython at $RECOVERY/bin/$TARGET/
        # python/ has no zstandard of its own, nor has a host python3.
        #
        # #1130: only the zstandard package goes on PYTHONPATH, never
        # the folder it sits in.  That folder is the META builder's
        # whole standard library (bundled for tools/bin/python3, which
        # tier 3 does not run; every Python tier 3 runs has its own),
        # and a Python of another minor version that found it first
        # died at `import re` ("SRE module mismatch") before the reader
        # started.  The package is linked (or copied) into a folder of
        # its own in this run's tools folder, and that folder is used
        # only when zstandard loads from it.
        for _zstd_libdir in "$META_ROOT"/tools/lib/python*; do
            [ -d "$_zstd_libdir/zstandard" ] || continue
            _zstd_path="${STATE_DIR:+$STATE_DIR/tools/python-path}"
            if [ -n "$_zstd_path" ]; then
                rm_tree "$_zstd_path" || true
                if ! mkdir -p "$_zstd_path" 2>/dev/null \
                   || { ! ln -s "$_zstd_libdir/zstandard" "$_zstd_path/zstandard" 2>/dev/null \
                        && ! cp -R "$_zstd_libdir/zstandard" "$_zstd_path/zstandard" 2>/dev/null; }; then
                    rm_tree "$_zstd_path" || true
                    _zstd_path=""
                fi
            fi
            # #967: say it is used only when it loads.  One built for
            # another Python is not used: the reader then uses its slow
            # built-in zstd decoder.
            if [ -n "$_zstd_path" ] \
               && PYTHONPATH="$_zstd_path${PYTHONPATH:+:$PYTHONPATH}" \
                  ${TIER3_PYLOADER:+"$TIER3_PYLOADER"} "$PYBIN" \
                  -c 'import zstandard' >/dev/null 2>&1 </dev/null; then
                PYTHONPATH="$_zstd_path${PYTHONPATH:+:$PYTHONPATH}"
                export PYTHONPATH
                printf '[tier 3] using the bundled zstandard at %s\n' \
                       "$_zstd_libdir" >&2
            else
                [ -z "$_zstd_path" ] || rm_tree "$_zstd_path" || true
                printf '[tier 3] the bundled zstandard at %s does not load in this Python: the slower built-in zstd decoder is used\n' \
                       "$_zstd_libdir" >&2
            fi
            break
        done
        unset _zstd_libdir _zstd_path

        # --interactive: LCSAS_INTERACTIVE when it is set (on, off or
        # auto, as for tier 1, #805), else on: the blind harness
        # redirects stdin, so isatty() would return false and 'auto'
        # would suppress the prompt.  We want the prompt FIRED so the
        # agent (or heir) can swap discs via the canonical LCSAS
        # protocol.
        case "${LCSAS_INTERACTIVE:-}" in
            on|off|auto) _t3_interactive="$LCSAS_INTERACTIVE" ;;
            *)           _t3_interactive=on ;;
        esac
        # The catalog (#248: the disc prompt names volume labels, as
        # tier 1's does; without it the reader prints "(no catalog
        # available)"), mount points and snapshot as positional params,
        # split on newlines so spaced paths survive (issue #364).
        _oifs=$IFS; IFS=$NL
        # shellcheck disable=SC2086
        set -- $CATALOG_ARG $TIER3_MOUNT_ARGS $TIER3_SNAP_ARGS $META_DISC_ARG
        IFS=$_oifs
        # The bundled loader, if find_tier3_python chose one (#714), runs
        # the interpreter named after it.  Tier 3 is the last tier.
        try_tier 3 python "" ${TIER3_PYLOADER:+"$TIER3_PYLOADER"} "$PYBIN" "$PYREST" \
                 --repo "$REPO" \
                 --password-file "$PWFILE" \
                 --restore-folder "$RESTORE_FOLDER" \
                 --interactive "$_t3_interactive" \
                 "$@"
    fi
    if [ -n "$PYREST" ] && [ -z "$PYBIN" ]; then
        printf '[tier 3] cannot run:\n' >&2
        tier3_none_why '[tier 3]   ' >&2
    fi
fi

NO_METHOD=1
if [ "${T2_SKIPPED:-0}" = 1 ]; then
    # #1231: rustic or restic is here, but could not read the set, and
    # tier 3 cannot run.  Not the "needs ONE of" text below: the
    # programs are here.
    if [ "${LCSAS_ALLOW_PYTHON_TIER:-1}" = "1" ]; then
        _nm_t3="The Python tier (tier 3) needs Python 3.10 or newer that
runs on this computer (the bundled one or python3 on PATH) and
python_reader.py."
    else
        _nm_t3="The Python tier (tier 3) is turned off here:
LCSAS_ALLOW_PYTHON_TIER=$LCSAS_ALLOW_PYTHON_TIER."
    fi
    cat >&2 <<EOF
ERROR: no recovery method available.

Rustic or restic is here, but tiers 2 and 2b were skipped (the reason
is above).  $_nm_t3

See $RECOVERY/docs/RESTORE.txt for manual restore instructions, and
$RECOVERY/docs/RESTORE_STANDARD_TOOLS.txt for restoring with rustic
or restic by hand.
EOF
    exit 1
fi
cat >&2 <<EOF
ERROR: no recovery method available.

The bare-minimum restore path (tiers 1-2) needs ONE of:
  * a prebuilt $RECOVERY/bin/$TARGET/lcsas-restore
  * a prebuilt $RECOVERY/bin/$TARGET/rustic-static
(on an ARMv7 or newer processor)

The optional Python tier (tier 3) needs Python 3.10 or newer that runs
on this computer (the bundled one or python3 on PATH) and
python_reader.py.

See $RECOVERY/docs/RESTORE.txt for manual restore instructions.
EOF
exit 1
