#!/bin/sh
# fetch_upstream.sh -- POSIX-sh downloader for cross-platform recovery binaries.
#
# Reads recovery/UPSTREAM.sha256 (the pinned upstream manifest) and downloads
# every listed artifact into ~/.cache/lcsas/recovery-binaries/, verifying each
# file's SHA-256 against the manifest hash.  Idempotent: a warm cache produces
# no network traffic.  Air-gapped owners can rsync the cache directory
# between machines.
#
# Layout of the cache:
#
#   ~/.cache/lcsas/recovery-binaries/
#       rustic/<target>/<rustic-archive>.tar.gz        ← downloaded archive
#       rustic/<target>/rustic                          ← extracted binary
#       python/<target>/<python-archive>.tar.gz         ← downloaded archive
#       python/<target>/python/                         ← extracted prefix
#       dvdisaster/src/<dvdisaster-archive>.tar.gz       ← downloaded (not extracted)
#       musl/<target>/alpine-minirootfs-<v>-<arch>.tar.gz  ← downloaded archive
#       musl/<target>/ld-musl-<arch>.so.1                  ← extracted loader (only)
#
# Override the cache root with $LCSAS_RECOVERY_CACHE.
# Override the manifest path with $LCSAS_UPSTREAM_MANIFEST (default:
# the file next to this script, ../UPSTREAM.sha256).

set -eu

# ── Argument handling ─────────────────────────────────────────────

usage() {
    cat >&2 <<EOF
usage: $0 [--manifest PATH] [--cache PATH] [--no-extract] [--verify-only]

  --manifest PATH   Path to UPSTREAM.sha256 (default: <script-dir>/../UPSTREAM.sha256)
  --cache PATH      Cache root (default: \$LCSAS_RECOVERY_CACHE or
                    ~/.cache/lcsas/recovery-binaries)
  --no-extract      Download + verify only; skip tarball extraction.
  --verify-only     Audit the cache against the manifest.  Never downloads
                    and never extracts.  Exits non-zero on any mismatch or
                    missing artifact.  Used by \`make verify-recovery\`.
  -h, --help        Show this message.

Idempotent: re-runs are no-ops on a warm cache.
EOF
}

MANIFEST=""
CACHE=""
EXTRACT=1
VERIFY_ONLY=0
while [ $# -gt 0 ]; do
    case "$1" in
        --manifest) MANIFEST="$2"; shift 2 ;;
        --cache)    CACHE="$2";    shift 2 ;;
        --no-extract) EXTRACT=0;   shift   ;;
        --verify-only) VERIFY_ONLY=1; EXTRACT=0; shift ;;
        -h|--help)  usage; exit 0 ;;
        *)          printf 'unknown argument: %s\n' "$1" >&2; usage; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" 2>/dev/null && pwd -P)"
: "${MANIFEST:=${SCRIPT_DIR}/../UPSTREAM.sha256}"
: "${CACHE:=${LCSAS_RECOVERY_CACHE:-${HOME}/.cache/lcsas/recovery-binaries}}"

if [ ! -r "$MANIFEST" ]; then
    printf 'manifest not readable: %s\n' "$MANIFEST" >&2
    exit 1
fi

# ── Tool detection (curl preferred, wget fallback) ────────────────

if command -v curl >/dev/null 2>&1; then
    DL_CMD="curl -fsSL -o"
elif command -v wget >/dev/null 2>&1; then
    DL_CMD="wget -q -O"
else
    printf 'neither curl nor wget available; cannot fetch\n' >&2
    exit 1
fi

if command -v sha256sum >/dev/null 2>&1; then
    SHA_CMD="sha256sum"
elif command -v shasum >/dev/null 2>&1; then
    SHA_CMD="shasum -a 256"
else
    printf 'neither sha256sum nor shasum available; cannot verify\n' >&2
    exit 1
fi

# ── Upstream source URLs ──────────────────────────────────────────
#
# The version in each URL is read from the pinned file's name (#1223), so
# a row of UPSTREAM.sha256 is the only place a version stands.  To take a
# new release: download the file, run sha256sum on it, edit its row, and
# run this script.

RUSTIC_RELEASES="https://github.com/rustic-rs/rustic/releases/download"
# Stock upstream restic (the audited Go original) -- bundled so the
# "restore with standard tools" tier (recovery/docs/RESTORE_STANDARD_TOOLS.txt)
# is fully offline.  restic ships one compressed binary per platform.
RESTIC_RELEASES="https://github.com/restic/restic/releases/download"
PYTHON_RELEASES="https://github.com/astral-sh/python-build-standalone/releases/download"
# dvdisaster has no source-tarball release asset; GitHub serves a stable
# per-tag source archive from codeload.  The manifest filename embeds the
# tag, so we strip the leading "dvdisaster-" and trailing ".tar.gz" to
# get the tag back (e.g. dvdisaster-0.79.10-pl6.tar.gz → v0.79.10-pl6).
DVDISASTER_CODELOAD="https://codeload.github.com/speed47/dvdisaster/tar.gz/refs/tags"
# musl's dynamic loader for the Linux musl CPython (#714), taken from the
# minirootfs of a fixed Alpine point release.  The arch is the last
# "-" field of the filename (alpine-minirootfs-3.24.4-x86_64.tar.gz).
ALPINE_CDN="https://dl-cdn.alpinelinux.org/alpine"

# minirootfs_arch FILENAME: the Alpine arch a minirootfs filename names.
minirootfs_arch() {
    _a="${1%.tar.gz}"
    printf '%s\n' "${_a##*-}"
}

resolve_url() {
    # $1: category (rustic | restic | python | dvdisaster | musl)
    # $2: filename (basename of the artifact)
    case "$1" in
        rustic)
            # rustic-v0.11.2-<target>.tar.gz
            tag="${2#rustic-}"
            printf '%s/%s/%s\n' "$RUSTIC_RELEASES" "${tag%%-*}" "$2" ;;
        restic)
            # restic_0.19.0_linux_amd64.bz2
            tag="${2#restic_}"
            printf '%s/v%s/%s\n' "$RESTIC_RELEASES" "${tag%%_*}" "$2" ;;
        python)
            # cpython-3.12.13+20260510-<target>-install_only_stripped.tar.gz
            tag="${2#*+}"
            printf '%s/%s/%s\n' "$PYTHON_RELEASES" "${tag%%-*}" "$2" ;;
        dvdisaster)
            tag="${2#dvdisaster-}"
            tag="v${tag%.tar.gz}"
            printf '%s/%s\n' "$DVDISASTER_CODELOAD" "$tag" ;;
        musl)
            # alpine-minirootfs-3.24.4-<arch>.tar.gz is in branch v3.24
            tag="${2#alpine-minirootfs-}"
            tag="${tag%%-*}"
            printf '%s/v%s/releases/%s/%s\n' "$ALPINE_CDN" "${tag%.*}" \
                "$(minirootfs_arch "$2")" "$2" ;;
        *) printf 'unknown category: %s\n' "$1" >&2; return 1 ;;
    esac
}

# ── Per-line processor ────────────────────────────────────────────

mkdir -p "$CACHE"

failures=0
total=0

process_line() {
    # $1: expected SHA-256
    # $2: relative path like "rustic/<target>/<filename>"
    expected_sha="$1"
    relpath="$2"

    # Split relpath into category, target, filename.
    category="${relpath%%/*}"
    rest="${relpath#*/}"
    target="${rest%%/*}"
    filename="${rest#*/}"

    dest_dir="$CACHE/$category/$target"
    dest_file="$dest_dir/$filename"
    mkdir -p "$dest_dir"

    total=$((total + 1))

    # If the file already exists and matches the expected hash, skip.
    if [ -f "$dest_file" ]; then
        actual_sha="$($SHA_CMD "$dest_file" | awk '{print $1}')"
        if [ "$actual_sha" = "$expected_sha" ]; then
            printf '[cached] %s\n' "$relpath" >&2
        elif [ "$VERIFY_ONLY" -eq 1 ]; then
            printf '[error]  SHA mismatch for %s\n         expected %s\n         got      %s\n' \
                "$relpath" "$expected_sha" "$actual_sha" >&2
            failures=$((failures + 1))
            return
        else
            printf '[stale]  %s — removing and re-downloading\n' "$relpath" >&2
            rm -f "$dest_file"
        fi
    fi

    if [ ! -f "$dest_file" ]; then
        if [ "$VERIFY_ONLY" -eq 1 ]; then
            printf '[error]  missing from cache: %s\n' "$relpath" >&2
            failures=$((failures + 1))
            return
        fi
        url="$(resolve_url "$category" "$filename")"
        printf '[fetch]  %s\n' "$url" >&2
        if ! $DL_CMD "$dest_file" "$url"; then
            printf '[error]  download failed: %s\n' "$url" >&2
            rm -f "$dest_file"
            failures=$((failures + 1))
            return
        fi
        actual_sha="$($SHA_CMD "$dest_file" | awk '{print $1}')"
        if [ "$actual_sha" != "$expected_sha" ]; then
            printf '[error]  SHA mismatch for %s\n         expected %s\n         got      %s\n' \
                "$relpath" "$expected_sha" "$actual_sha" >&2
            rm -f "$dest_file"
            failures=$((failures + 1))
            return
        fi
        printf '[ok]     %s\n' "$relpath" >&2
    fi

    # ── Extraction step ───────────────────────────────────────────
    if [ "$EXTRACT" -eq 0 ]; then
        return
    fi

    marker="$dest_dir/.extracted"
    if [ -f "$marker" ] && [ "$(cat "$marker")" = "$expected_sha" ]; then
        return
    fi

    case "$category" in
        rustic)
            # rustic tarballs unpack to a single `rustic` binary (sometimes
            # inside a subdirectory; tar --strip-components=0 with --wildcards
            # is portable enough).
            tar -xzf "$dest_file" -C "$dest_dir"
            # Locate the rustic binary (named "rustic" or "rustic.exe").
            for cand in "$dest_dir/rustic" "$dest_dir/rustic.exe"; do
                if [ -f "$cand" ]; then
                    chmod +x "$cand" 2>/dev/null || true
                    break
                fi
            done
            # If the archive nests under a subdir, flatten it.
            for sub in "$dest_dir"/*/rustic "$dest_dir"/*/rustic.exe; do
                if [ -f "$sub" ]; then
                    mv "$sub" "$dest_dir/"
                    chmod +x "$dest_dir/rustic"* 2>/dev/null || true
                fi
            done
            ;;
        restic)
            # restic ships ONE compressed binary per platform: <name>.bz2
            # (unix) or <name>.zip (windows, single .exe entry).  Decompress
            # to a stable name so the bundler finds it regardless of version.
            case "$filename" in
                *.bz2)
                    bunzip2 -c "$dest_file" > "$dest_dir/restic"
                    chmod +x "$dest_dir/restic" 2>/dev/null || true
                    ;;
                *.zip)
                    unzip -p "$dest_file" > "$dest_dir/restic.exe"
                    chmod +x "$dest_dir/restic.exe" 2>/dev/null || true
                    ;;
            esac
            ;;
        python)
            # PBS tarballs unpack to a "python/" prefix tree.
            tar -xzf "$dest_file" -C "$dest_dir"
            ;;
        musl)
            # Only musl's dynamic loader is wanted from the Alpine
            # minirootfs; extract that one member and nothing else.
            ld_name="ld-musl-$(minirootfs_arch "$filename").so.1"
            rm -rf "${dest_dir:?}/lib"
            tar -xzf "$dest_file" -C "$dest_dir" "./lib/$ld_name"
            mv -f "$dest_dir/lib/$ld_name" "$dest_dir/$ld_name"
            rmdir "$dest_dir/lib"
            chmod 755 "$dest_dir/$ld_name"
            ;;
    esac
    printf '%s' "$expected_sha" > "$marker"
}

# ── Walk the manifest ─────────────────────────────────────────────

# A pin's row: 64 hex digits, two spaces, <category>/<target>/<file>.
# src/lcsas/meta/upstream.py has the same rule.
is_pin_row() {
    printf '%s\n' "$1" \
        | LC_ALL=C grep -Eq '^[0-9a-f]{64}  [^/ ]+/[^/ ]+/[^/ ]+$'
}

# `|| [ -n "$line" ]`: a last line with no newline is a row too.
while IFS= read -r line || [ -n "$line" ]; do
    # Skip blanks and comments.
    case "$line" in
        ""|"#"*) continue ;;
    esac
    # #1223: a mistyped row was skipped and the run could still exit 0.
    if ! is_pin_row "$line"; then
        printf '[error]  malformed manifest line: %s\n' "$line" >&2
        total=$((total + 1))
        failures=$((failures + 1))
        continue
    fi
    process_line "${line%% *}" "${line#*  }"
done < "$MANIFEST"

printf '\n' >&2
if [ "$failures" -gt 0 ]; then
    printf '%d of %d artifacts failed.  Cache root: %s\n' "$failures" "$total" "$CACHE" >&2
    exit 1
fi
printf 'all %d artifacts verified and cached at %s\n' "$total" "$CACHE" >&2
exit 0
