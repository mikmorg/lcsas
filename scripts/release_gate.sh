#!/usr/bin/env bash
# release_gate.sh -- the gates of a release that no CI job runs (#1223).
#
#   scripts/release_gate.sh STEP COMMIT OUTPUT-FOLDER [...]
#
# docs/development/maintaining.md, "Releasing v1.0.x", says when each step
# runs.  Every step works on a clean checkout of COMMIT in OUTPUT-FOLDER/src
# (a git worktree, made by the first step and used by the later ones), so
# nothing in your own checkout can reach a disc or a result.  No step builds
# the recovery programs: the committed ones are used, which bin-parity.yml
# rebuilds and compares.  Each step stops at the first thing that fails and
# exits non-zero.  Logs, and a line per run in summary.txt, go to
# OUTPUT-FOLDER.
#
#   sweep COMMIT OUT [VARIANT...]
#       The blind restores: every variant that can run, split-key-docs
#       twice.  Each one starts a real Claude sub-agent, about USD 2 in all,
#       so it needs LCSAS_BLIND_ACK_COST=1.  With VARIANTs, only those: to
#       go on after a stop.  Needs CDEmu and sudo.
#   cdemu COMMIT OUT
#       The burn read-back proof and the single-drive smoke test.  Needs
#       CDEmu and sudo.
#   meta COMMIT OUT
#       The release's META disc: OUT/meta and the image OUT/LCSAS_META.iso.
#   kit COMMIT OUT [PROFILE...]
#       The drill kits, OUT/kit-windows and OUT/kit-posix.
#   kitcheck COMMIT OUT [PROFILE...]
#       Restores both backup sets of each kit with its restore.sh, and
#       compares every file.
#   image COMMIT OUT NAME
#       The Docker image NAME (lcsas:1.0.1, say), and its smoke test.
#
# meta, kit and cdemu read the pinned upstream files from
# $LCSAS_RECOVERY_CACHE (default ~/.cache/lcsas/recovery-binaries); `make
# fetch-recovery` fills it.  python3 must have pytest and zstandard.
#
# Two hooks, for a machine that is shared.  Both are split into words, with
# no quoting:
#   LCSAS_GATE_BEFORE  a command run before each run, with the run's name
#                      after it; if it fails, the step stops.
#   LCSAS_GATE_WRAP    words put before each run's command: a lock, a
#                      timeout.
#
# When you are done: git worktree remove OUTPUT-FOLDER/src

set -euo pipefail

# The sweep.  `default` is single-key by another name, and `windows` was
# never built; tests/unit/test_release_gate_1223.py compares the rest with
# run_variant.sh.
SWEEP_VARIANTS="
single-key
tier1-missing
tier1-tier2-missing
no-catalog
single-tenant
5-tenant
split-key-2of5
split-key-docs
split-key-docs
mixed-split
split-alike
two-copies
"
KIT_PROFILES="windows posix"

usage() {
    sed -n '4s/^# *//p' "$0" >&2
    printf 'STEP: sweep, cdemu, meta, kit, kitcheck or image (see the top of %s)\n' \
        "$0" >&2
    exit 2
}

die() {
    printf 'release_gate: %s\n' "$*" >&2
    exit 1
}

say() {
    printf '%s\n' "$*" | tee -a "$OUT/summary.txt"
}

# checkout: a clean worktree of $COMMIT in $OUT/src.
checkout() {
    local repo want
    repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
    want="$(git -C "$repo" rev-parse --verify --quiet "$COMMIT^{commit}")" \
        || die "no commit $COMMIT in $repo"
    mkdir -p "$OUT"
    SRC="$OUT/src"
    if [ ! -e "$SRC" ]; then
        git -C "$repo" worktree add -q --detach "$SRC" "$want"
    fi
    [ "$(git -C "$SRC" rev-parse HEAD)" = "$want" ] \
        || die "$SRC is a checkout of another commit; use another output folder"
    [ -z "$(git -C "$SRC" status --porcelain)" ] \
        || die "$SRC has changes; remove it: git worktree remove --force $SRC"
    cd "$SRC"
    export PYTHONPATH="$SRC/src" PYTHONDONTWRITEBYTECODE=1
    export LCSAS_RECOVERY_CACHE="${LCSAS_RECOVERY_CACHE:-$HOME/.cache/lcsas/recovery-binaries}"
    # An owner's config or catalog on this computer has no part in it.
    unset LCSAS_CONFIG
    export XDG_CONFIG_HOME="$OUT/no-config"
    say "== $STEP: $want, $(date -u +%FT%TZ)"
}

# run NAME COMMAND...: one run, with the hooks, its log in $OUT/NAME.log.
# Stops the script when it fails.
run() {
    local name="$1" rc=0 start
    shift
    if [ -n "${LCSAS_GATE_BEFORE:-}" ]; then
        # shellcheck disable=SC2086 # split into words on purpose
        $LCSAS_GATE_BEFORE "$name" || die "LCSAS_GATE_BEFORE stopped $name"
    fi
    start="$(date +%s)"
    # shellcheck disable=SC2086 # split into words on purpose
    ${LCSAS_GATE_WRAP:-} "$@" > "$OUT/$name.log" 2>&1 < /dev/null || rc=$?
    say "$name: exit $rc, $(($(date +%s) - start)) s"
    if [ "$rc" -ne 0 ]; then
        tail -n 20 "$OUT/$name.log" >&2
        die "$name failed; its log is $OUT/$name.log"
    fi
}

# as_root COMMAND...: sudo with the variables a step needs.  By name, since
# sudo-rs ignores -E (#1055).
as_root() {
    local name pass=()
    for name in PATH PYTHONPATH PYTHONDONTWRITEBYTECODE LCSAS_RECOVERY_CACHE \
        LCSAS_BLIND_ACK_COST LCSAS_BLIND_TMPDIR LCSAS_BLIND_KEEP_RUN \
        LCSAS_BLIND_KEEP_DAYS LCSAS_VARIANT_XFAIL BLIND_MODEL MAX_TURNS \
        CDEMU_USER; do
        if [ -n "${!name+set}" ]; then
            pass+=("$name=${!name}")
        fi
    done
    ROOT_COMMAND=(sudo env "${pass[@]}" "$@")
}

step_sweep() {
    local variant known n=0 log harness=tests/e2e/cdemu_blind_restore
    if [ "${LCSAS_BLIND_ACK_COST:-}" != 1 ]; then
        die "sweep starts a real Claude sub-agent for each variant (about USD 2 in all).  Run it with LCSAS_BLIND_ACK_COST=1 to accept that."
    fi
    known=" $(printf '%s' "$SWEEP_VARIANTS" | tr '\n' ' ') "
    for variant in "$@"; do
        case "$known" in
            *" $variant "*) ;;
            *) die "no variant $variant in the sweep" ;;
        esac
    done
    # shellcheck disable=SC2086 # one word for each variant
    [ $# -gt 0 ] || set -- $SWEEP_VARIANTS
    checkout
    # Keep every run's folder: the results are logged from it.
    export LCSAS_BLIND_KEEP_RUN="${LCSAS_BLIND_KEEP_RUN:-1}"
    # A stop part way must not leave the virtual drive loaded.
    trap 'sudo bash "$SRC/tests/e2e/cdemu_blind_restore/teardown.sh" >/dev/null 2>&1 || true' EXIT
    for variant in "$@"; do
        n=$((n + 1))
        log="sweep-$(date -u +%Y%m%dT%H%M%SZ)-$n-$variant"
        as_root bash "$harness/run_variant.sh" "$variant"
        run "$log" "${ROOT_COMMAND[@]}"
        grep -aE '^(RUN_DIR|SCORE|RESULT):' "$OUT/$log.log" \
            | tee -a "$OUT/summary.txt" || true
        sudo bash "$harness/teardown.sh" >/dev/null 2>&1 || true
    done
}

step_cdemu() {
    checkout
    run burn-e2e env LCSAS_BURN_E2E=1 python3 -m pytest -v \
        -p no:cacheprovider --basetemp="$OUT/tmp-burn-e2e" \
        tests/e2e/test_burn_verify_disc.py
    as_root python3 scripts/smoke_single_drive.py
    run smoke-single-drive "${ROOT_COMMAND[@]}"
}

step_meta() {
    local sum
    checkout
    run meta-cache sh recovery/scripts/fetch_upstream.sh --verify-only
    # --iso runs `meta verify --strict` before it makes the image.
    run meta-build python3 -m lcsas meta build --project-root "$SRC" \
        --output "$OUT/meta" --iso "$OUT/LCSAS_META.iso"
    run meta-contents env LCSAS_META_BUILT_DIR="$OUT/meta" python3 -m pytest \
        -v -p no:cacheprovider --basetemp="$OUT/tmp-meta" \
        tests/recovery_hardening/test_meta_bundling_completeness.py::test_built_meta_volume_satisfies_required_contents
    sum="$(cd "$OUT" && sha256sum LCSAS_META.iso)" || die "no ISO image in $OUT"
    say "$sum"
}

step_kit() {
    local profile
    # shellcheck disable=SC2086 # one word for each profile
    [ $# -gt 0 ] || set -- $KIT_PROFILES
    checkout
    for profile in "$@"; do
        [ ! -e "$OUT/kit-$profile" ] || die "$OUT/kit-$profile is already there"
        mkdir "$OUT/kit-$profile"
        run "kit-$profile" python3 tests/e2e/drill_kit/build_kit.py \
            --workdir "$OUT/kit-$profile" --profile "$profile"
    done
}

# As the heir does it, except that the discs are folders: photos from two
# share cards, documents from its password.
step_kitcheck() {
    local profile kit work iso disc backup_set
    # shellcheck disable=SC2086 # one word for each profile
    [ $# -gt 0 ] || set -- $KIT_PROFILES
    checkout
    for profile in "$@"; do
        kit="$OUT/kit-$profile"
        [ -f "$kit/manifest.json" ] || die "no finished kit in $kit"
        work="$OUT/kitcheck-$profile"
        [ ! -e "$work" ] || die "$work is already there"
        mkdir -p "$work/discs" "$work/home" "$work/shares"
        for iso in "$kit"/iso/*.iso; do
            disc="$work/discs/$(basename "$iso" .iso)"
            run "kitcheck-$profile-unpack-$(basename "$iso" .iso)" \
                xorriso -osirrox on -indev "$iso" -extract / "$disc"
            chmod -R u+rwX "$disc"
        done
        cp "$kit"/cards/photos-shares/photos-share-[12]-card.txt "$work/shares/"
        run "kitcheck-$profile-documents" env HOME="$work/home" \
            LCSAS_MOUNT_DIRS="$work/discs" LCSAS_INTERACTIVE=off \
            LCSAS_NEWEST_DISC_PROMPT=0 LCSAS_BACKUP_SET=documents \
            sh "$work/discs/LCSAS_META/restore.sh" \
            --password-file "$kit/secrets/documents.pw" \
            --restore-folder "$work/documents"
        run "kitcheck-$profile-photos" env HOME="$work/home" \
            LCSAS_MOUNT_DIRS="$work/discs" LCSAS_INTERACTIVE=off \
            LCSAS_NEWEST_DISC_PROMPT=0 LCSAS_BACKUP_SET=photos \
            LCSAS_SHARES_DIR="$work/shares" \
            sh "$work/discs/LCSAS_META/restore.sh" \
            --restore-folder "$work/photos"
        for backup_set in documents photos; do
            run "kitcheck-$profile-verify-$backup_set" \
                python3 tests/e2e/drill_kit/verify_restore.py \
                "$kit/manifest.json" "$work/$backup_set" --repo "$backup_set"
        done
    done
}

step_image() {
    local id
    [ $# -eq 1 ] || die "image needs the image's name, such as lcsas:1.0.1"
    checkout
    run image-build docker build --progress=plain -t "$1" \
        -f docker/Dockerfile.host-a .
    mkdir -p "$OUT/tmp-image"
    run image-smoke env -u XDG_CONFIG_HOME TMPDIR="$OUT/tmp-image" \
        docker/smoke-test "$1"
    id="$(docker image inspect --format '{{.Id}}' "$1")" || die "no image $1"
    say "image $1: $id"
}

[ $# -ge 3 ] || usage
STEP="$1" COMMIT="$2" OUT="$3"
shift 3
case "$OUT" in
    /*) ;;
    *) OUT="$PWD/$OUT" ;;
esac
case "$STEP" in
    sweep | cdemu | meta | kit | kitcheck | image) "step_$STEP" "$@" ;;
    *) usage ;;
esac
say "== $STEP: passed"
