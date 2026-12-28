#!/bin/sh
# check_vendored.sh -- is recovery/vendored/ what sqlite and zstd released?
#
# VENDORED.sha256 pins the third-party C we compile into tier 1, but a pin
# only says that the files did not change since they were pinned.  This
# downloads the release each README.txt names, checks it against the
# SHA-256 there, makes zstddeclib.c again with zstd's own script, and
# compares every vendored source file with the result, byte for byte.
#
# Needs a network, curl, tar, unzip and python3.  The weekly
# upstream-canary workflow runs it; it does not go on the META disc.

set -eu

VENDORED="$(cd "$(dirname "$0")/../vendored" && pwd -P)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
trap 'exit 1' HUP INT TERM

# readme_value LIBRARY NAME: the "NAME: value" line of its README.txt.
readme_value() {
    sed -n "s/^$2: //p" "$VENDORED/$1/README.txt"
}

# fetch LIBRARY FILE: download its release to $WORK/FILE and check it.
fetch() {
    _url="$(readme_value "$1" Source)"
    _want="$(readme_value "$1" SHA-256)"
    printf '[fetch]  %s\n' "$_url" >&2
    curl -fsSL -o "$WORK/$2" "$_url"
    _got="$(sha256sum "$WORK/$2" | cut -d' ' -f1)"
    if [ "$_got" != "$_want" ]; then
        printf '[error]  %s\n         README.txt says %s\n         it is           %s\n' \
            "$_url" "$_want" "$_got" >&2
        exit 1
    fi
}

failures=0

# same UPSTREAM-FILE VENDORED-FILE
same() {
    if cmp "$1" "$VENDORED/$2" >&2; then
        printf '[ok]     vendored/%s\n' "$2" >&2
    else
        printf '[error]  vendored/%s is not the released file\n' "$2" >&2
        failures=$((failures + 1))
    fi
}

fetch sqlite sqlite.zip
mkdir "$WORK/sqlite"
unzip -q -j "$WORK/sqlite.zip" -d "$WORK/sqlite"
same "$WORK/sqlite/sqlite3.c" sqlite/sqlite3.c
same "$WORK/sqlite/sqlite3.h" sqlite/sqlite3.h

fetch zstd zstd.tar.gz
mkdir "$WORK/zstd"
tar -xzf "$WORK/zstd.tar.gz" -C "$WORK/zstd" --strip-components=1
(
    cd "$WORK/zstd/build/single_file_libs"
    LC_ALL=C.UTF-8 python3 -I combine.py -r ../../lib \
        -x legacy/zstd_legacy.h -o zstddeclib.c zstddeclib-in.c 2>/dev/null
)
same "$WORK/zstd/build/single_file_libs/zstddeclib.c" zstd/zstddeclib.c
same "$WORK/zstd/lib/zstd.h" zstd/zstd.h
same "$WORK/zstd/LICENSE" zstd/LICENSE

if [ "$failures" -gt 0 ]; then
    printf '%d vendored file(s) differ from the release.\n' "$failures" >&2
    exit 1
fi
printf 'every vendored source file is the released one.\n' >&2
