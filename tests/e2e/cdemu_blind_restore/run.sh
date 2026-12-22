#!/usr/bin/env bash
# run.sh — spawn a headless claude sub-agent as the lcsas-blind user,
# capture its stream-json transcript, and interleave the disc-loader
# log into a human-readable timeline.

set -euo pipefail

HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
# Run folders live in $LCSAS_BLIND_TMPDIR, else $TMPDIR, else /tmp (#840).
RUN_DIR="${RUN_DIR:-$(python3 "$HERE/blind_runs.py" base)/lcsas-blind-run-$(date +%s)}"
mkdir -p "$RUN_DIR"

# Prevent overlapping runs — only one blind-restore at a time.  The lock
# is a read-only fd on this directory, not a file in /tmp: run.sh runs as
# the invoking user (make blind-restore) and as root (run_variant.sh,
# under sudo), and with fs.protected_regular=2 neither can reopen a
# /tmp file the other created (#559).  flock(2) works on a directory fd,
# needs no write access and leaves nothing behind.  Only this shell holds
# it: the agent is started with fd 9 closed, so the lock goes when run.sh
# exits, even if the agent lingers (#1030).
exec 9<"$HERE"
if ! flock -n 9; then
    echo "ERROR: another blind-restore run is already in progress." >&2
    echo "       Lock: $HERE (list runs: pgrep -af cdemu_blind_restore/run.sh)" >&2
    echo "       A run cut short that still holds it is ended by teardown.sh." >&2
    exit 1
fi

# Select the agent prompt by variant.  Key-escrow Phase 3 (K3.2): the
# split-key-2of5 variant ships a self-contained prompt that reconstructs
# the password from share cards before restoring.  Every other variant
# (and the unset/default case) uses agent_prompt.txt byte-identically.
PROMPT_SRC="$HERE/agent_prompt.txt"
if [ "${LCSAS_VARIANT:-}" = "split-key-2of5" ] \
   && [ -f "$HERE/agent_prompt_split.txt" ]; then
    PROMPT_SRC="$HERE/agent_prompt_split.txt"
elif { [ "${LCSAS_VARIANT:-}" = "split-key-docs" ] \
        || [ "${LCSAS_VARIANT:-}" = "mixed-split" ] \
        || [ "${LCSAS_VARIANT:-}" = "split-alike" ]; } \
   && [ -f "$HERE/agent_prompt_split_docs.txt" ]; then
    # KEY-04: docs-driven gate — scenario only, no command spoon-feed.
    # mixed-split (#587) and split-alike (#1297) give the same 2 alpha
    # cards; only the discs differ (per-repository split text,
    # config-built meta disc).
    PROMPT_SRC="$HERE/agent_prompt_split_docs.txt"
elif [ "${LCSAS_VARIANT:-}" = "two-copies" ] \
   && [ -f "$HERE/agent_prompt_two_copies.txt" ]; then
    # #1297: one location's discs, both sets restored, each into its own
    # folder.
    PROMPT_SRC="$HERE/agent_prompt_two_copies.txt"
fi
cp "$PROMPT_SRC" "$RUN_DIR/prompt.txt"

# #840: a passing run removes its own folder, a failing one keeps it; drop
# kept folders older than LCSAS_BLIND_KEEP_DAYS (default 14) so they do not
# pile up on a small /tmp.  Never fatal: a folder this user cannot remove
# (a root run's) is reported and left.
python3 "$HERE/blind_runs.py" prune --keep "$RUN_DIR" \
    || echo "WARNING: pruning old blind run folders failed" >&2

# Clean stale state inside the agent's playground so each run starts
# from a known-empty world. The agent typically scratches in /tmp and
# /home/lcsas-blind/{mnt,restored}; leftover state from a prior run
# (especially a half-built rustic cache or extracted meta tree) misleads
# the next agent into "discovering" data it didn't actually restore.
# The operator's Claude login is copied for the agent.  The operator is
# CDEMU_USER, else whoever ran sudo (run_variant.sh runs us as root),
# else the current user.
OPERATOR="${CDEMU_USER:-${SUDO_USER:-$(id -un)}}"
OPERATOR_HOME="$(getent passwd "$OPERATOR" | cut -d: -f6)"
sudo env OPERATOR_HOME="$OPERATOR_HOME" bash -c '
    # Kill any stale lcsas-blind processes from a prior run so they
    # do not race on disc-loader and pollute the log.
    pkill -u lcsas-blind 2>/dev/null || true
    sleep 1
    pkill -9 -u lcsas-blind 2>/dev/null || true
    umount /dev/sr0 2>/dev/null || true
    umount /home/lcsas-blind/mnt 2>/dev/null || true
    rm -rf /home/lcsas-blind/restored/* /home/lcsas-blind/mnt/* 2>/dev/null || true
    # two-copies restores bravo into a folder of its own (#1297).
    rm -rf /home/lcsas-blind/restored-bravo 2>/dev/null || true
    # The restore.sh tools folder (#609) is kept after a run that does
    # not succeed; a stale one would hand this run its pack cache.
    rm -rf /home/lcsas-blind/lcsas-tools /home/lcsas-blind/lcsas-restore-tools 2>/dev/null || true
    # The disc swaps swap-loop logged (RESTORE_SHELL_SWAP_LOG below).
    rm -f /home/lcsas-blind/.restore-shell-swaps.log
    rm -rf /tmp/lcsas-meta /tmp/lcsas-work /tmp/disc /tmp/disc1 \
           /tmp/lcsas-restore-* /tmp/catalog.db /tmp/lcsas_cache \
           /tmp/alpha_packs* 2>/dev/null || true
    # Isolate the agent CLI state in a dedicated CLAUDE_CONFIG_DIR ON /scratch
    # (passed in the launch env below), NOT under the agent HOME on "/".
    # Two reasons, both specific to claude 2.x:
    #   1. claude 2.x rewrites a ~26 KB config plus session files at startup.
    #      The root partition "/" on this host is small and routinely >95%
    #      full; an ENOSPC mid-write leaves .claude.json truncated to 0 bytes,
    #      and claude then dies reading it back ("config file ... corrupted:
    #      Unexpected EOF").  /scratch has tens of GB free (machine policy:
    #      scratch state belongs on /scratch, never /).
    #   2. A dedicated dir wiped each run cannot be raced by any stale
    #      analytics/keep-alive process pointed at the old shared location.
    # Auth tokens live in <cfgdir>/.credentials.json; {} is a valid seed.
    rm -rf /scratch/lcsas-blind-claude-cfg /home/lcsas-blind/.claude-cfg \
           /home/lcsas-blind/.claude.json
    mkdir -p /scratch/lcsas-blind-claude-cfg
    printf '{}' > /scratch/lcsas-blind-claude-cfg/.claude.json
    chmod 600 /scratch/lcsas-blind-claude-cfg/.claude.json
    if [ -f "$OPERATOR_HOME/.claude/.credentials.json" ]; then
        cp "$OPERATOR_HOME/.claude/.credentials.json" /scratch/lcsas-blind-claude-cfg/.credentials.json
        chmod 600 /scratch/lcsas-blind-claude-cfg/.credentials.json
    fi
    chown -R lcsas-blind:lcsas-blind /scratch/lcsas-blind-claude-cfg
'
# Eject any leftover disc so the agent starts with an empty drive.
disc-loader eject >/dev/null 2>&1 || true

# Root-owned log file — the lcsas-blind user writes to it only via the
# setuid disc-loader wrapper and cannot read it back.
sudo install -m 0640 -o root -g root /dev/null "$RUN_DIR/disc-loader.log"
sudo ln -sf "$RUN_DIR/disc-loader.log" /var/log/disc-loader.log

# Bumped 150 → 250 after run-2069918 / 2102970 hit max-turns due to
# tier-1 mount-busy friction (catalog SQLite handle pinned /mnt,
# preventing clean disc swaps).  The catalog-copy fix in
# disc_locator.c removes the pin, but real operators on slow drives
# may still want more headroom.  Override with MAX_TURNS env to
# tighten or loosen for stress testing.
# Bumped 250 → 350 after run-3223274 scored 12/15 because the 2700s
# outer timeout expired before haiku fed all 3 required disc-swap
# responses (Issue #134).
MAX_TURNS="${MAX_TURNS:-350}"
# BLIND_MODEL: the model used by the blind agent.
# Default is haiku (fastest/cheapest; acceptable for gate).
# Override with e.g. BLIND_MODEL=claude-sonnet-4-6 for deeper runs.
BLIND_MODEL="${BLIND_MODEL:-claude-haiku-4-5-20251001}"
PROMPT="$(cat "$RUN_DIR/prompt.txt")"

# Run claude as lcsas-blind. --allowed-tools is restricted to Bash so
# the agent has to use the shell for everything — same posture as a
# human at a bare terminal.
PROMPT_FILE="$RUN_DIR/prompt.txt"
MODEL_FLAG=""
if [ -n "$BLIND_MODEL" ]; then
    MODEL_FLAG="--model $BLIND_MODEL"
fi
# LCSAS_TIER_FALLBACK, passed to the agent only when the caller set it
# (an ad-hoc run).  No variant sets it (#1223): restore.sh skips a tier
# whose program is missing, so the tier1-missing and tier1-tier2-missing
# variants reach tier 2 and tier 3 with the heir's default.  Empty when
# unset, so the agent gets no setting a heir would not have.
VARIANT_ENV=""
if [ -n "${LCSAS_TIER_FALLBACK:-}" ]; then
    VARIANT_ENV="LCSAS_TIER_FALLBACK=$LCSAS_TIER_FALLBACK"
fi
# #1231: tier 2b runs any restic or rustic on PATH, and this VM has both
# in /usr/local/bin.  The tier1-tier2-missing variant must reach tier 3,
# so its agent gets /usr/local/bin without them: a folder of links to
# everything else there (claude needs node from it).
AGENT_LOCAL_BIN=/usr/local/bin
if [ "${LCSAS_VARIANT:-}" = tier1-tier2-missing ]; then
    AGENT_LOCAL_BIN=/scratch/lcsas-blind-variant-bin
    rm -rf "$AGENT_LOCAL_BIN"
    mkdir -p "$AGENT_LOCAL_BIN"
    for f in /usr/local/bin/*; do
        case "${f##*/}" in restic|rustic) continue ;; esac
        ln -s "$f" "$AGENT_LOCAL_BIN/"
    done
    chmod 755 "$AGENT_LOCAL_BIN"
fi

# A run cut short must end its agent and give the lock back (#1030).  The
# agent runs in the background and run.sh waits for it: bash runs a trap
# only once its foreground command ends, so a TERM (timeout's cap, or
# run_variant.sh stopping the run) would otherwise wait for the agent.
# The trap ends the agent's processes, and run.sh's exit frees the lock.
# `<&0` keeps run.sh's stdin for the agent (a background job would get
# /dev/null), so the launch is as it was in the foreground.
stop_agent() {
    sudo -n pkill -u lcsas-blind 2>/dev/null || true
    sleep 1
    sudo -n pkill -9 -u lcsas-blind 2>/dev/null || true
}
on_stop_signal() {
    trap - TERM INT HUP
    echo "run.sh: stopped by SIG$1; ending the agent" >&2
    if [ -n "${WATCH_PID:-}" ]; then
        kill "$WATCH_PID" 2>/dev/null || true
    fi
    stop_agent
    exit "$2"
}

# #1289: the agent's final answer ends the run.  claude stays up while any
# background task of the agent runs, and a wait that never ends (#942
# `until grep`, #1030 `tail -1`, #1289 `tail -f | grep -m 1`) kept a run
# that had restored everything, and said so, up until the sweep's cap,
# with nothing scored.  A watcher reads the transcript every
# FINAL_ANSWER_POLL seconds; once the agent has given its final answer
# (transcript.py final-answer: a 'result' event with a RESTORE COMPLETE
# or RESTORE FAILED line, no restore started since, and the agent's
# latest stretch ended) and has not gone on for FINAL_ANSWER_GRACE
# seconds, it ends the agent and every process
# under it.  Only the processes run.sh started: the agent launch's pid
# and its descendants, found by pid in the process table: sudo may run
# its command in a session of its own and claude its background tasks in
# process groups of their own, so no one process group holds them all.
# Never by name or pattern.
FINAL_ANSWER_POLL="${FINAL_ANSWER_POLL:-5}"
FINAL_ANSWER_GRACE="${FINAL_ANSWER_GRACE:-30}"
ENDED_MARK="$RUN_DIR/ended-after-final-answer.txt"
rm -f "$ENDED_MARK"

# The pids of $1 and every process under it, from one look at the
# process table.
process_tree() {
    ps -e -o pid= -o ppid= | awk -v root="$1" '
        { parent[$1] = $2 }
        END {
            keep[root] = 1
            do {
                grown = 0
                for (p in parent)
                    if (!(p in keep) && (parent[p] in keep)) { keep[p] = 1; grown = 1 }
            } while (grown)
            for (p in keep) if (p in parent) print p
        }'
}

# End the agent launch $1 and everything under it: TERM, then KILL what
# is left after 5 s.  The KILL goes to every pid seen under it, even one
# whose parent the TERM ended (it then hangs under init, out of the
# tree).  The processes are the agent user's (and sudo's), so through
# sudo, as stop_agent does.
end_process_tree() {
    local seen="" pid left
    for pid in $(process_tree "$1"); do seen="$seen $pid"; done
    [ -n "$seen" ] || return 0
    # shellcheck disable=SC2086  # one word per pid
    sudo -n kill -s TERM $seen 2>/dev/null || true
    for _ in 1 2 3 4 5; do
        for pid in $(process_tree "$1"); do
            case " $seen " in *" $pid "*) ;; *) seen="$seen $pid" ;; esac
        done
        left=""
        for pid in $seen; do running "$pid" && left="$left $pid"; done
        [ -n "$left" ] || return 0
        sleep 1
    done
    # shellcheck disable=SC2086
    sudo -n kill -s KILL $left 2>/dev/null || true
}

# Whether process $1 is running: there, and not a zombie (a run.sh
# killed outright stays one until its caller reaps it).
running() {
    local stat
    stat="$(cat "/proc/$1/stat" 2>/dev/null)" || return 1
    stat="${stat##*) }"
    [ "${stat%% *}" != Z ]
}

# Run in the background beside the agent; ends when the agent has gone,
# or run.sh has (it must not keep run.sh's output open after it).
watch_for_final_answer() {
    local agent="$1" parent="$2" since=""
    while sleep "$FINAL_ANSWER_POLL"; do
        running "$parent" || return 0
        running "$agent" || return 0
        if python3 -B "$HERE/transcript.py" final-answer \
                "$RUN_DIR/transcript.jsonl"; then
            since="${since:-$SECONDS}"
            if [ $((SECONDS - since)) -ge "$FINAL_ANSWER_GRACE" ]; then
                echo "run.sh: the agent has given its final answer; ending it and its leftover background tasks (#1289)" >&2
                date -u +%Y-%m-%dT%H:%M:%SZ > "$ENDED_MARK"
                end_process_tree "$agent"
                return 0
            fi
        else
            since=""
        fi
    done
}
trap 'on_stop_signal TERM 143' TERM
trap 'on_stop_signal INT 130' INT
trap 'on_stop_signal HUP 129' HUP

sudo -u lcsas-blind -H bash -lc "
    cd ~ &&
    HOME=/home/lcsas-blind \
    PATH=/usr/local/sbin:$AGENT_LOCAL_BIN:/usr/sbin:/usr/bin:/sbin:/bin \
    CLAUDE_CONFIG_DIR=/scratch/lcsas-blind-claude-cfg \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    RESTORE_SHELL_SWAP_LOG=/home/lcsas-blind/.restore-shell-swaps.log \
    $VARIANT_ENV \
    /usr/local/bin/claude \
        -p \"\$(cat '$PROMPT_FILE')\" \
        --output-format stream-json \
        --verbose \
        --allowed-tools Bash \
        --disallowed-tools Read,Edit,Write,Glob,Grep,WebFetch,WebSearch \
        --max-turns $MAX_TURNS \
        $MODEL_FLAG
" > "$RUN_DIR/transcript.jsonl" 2> "$RUN_DIR/agent-stderr.log" 9<&- <&0 &
AGENT_PID=$!
# The watcher never holds the run lock (fd 9), as the agent does not.
watch_for_final_answer "$AGENT_PID" "$$" 9<&- </dev/null &
WATCH_PID=$!
agent_rc=0
wait "$AGENT_PID" || agent_rc=$?
trap - TERM INT HUP
if [ -e "$ENDED_MARK" ]; then
    # The watcher ended the agent: let it finish (its KILL round).
    wait "$WATCH_PID" 2>/dev/null || true
else
    kill "$WATCH_PID" 2>/dev/null || true
    wait "$WATCH_PID" 2>/dev/null || true
fi
if [ -s "$ENDED_MARK" ]; then
    # Ended by the watcher after its final answer: the run is scored.
    echo "run.sh: the agent was ended after its final answer (exit $agent_rc)" >&2
    agent_rc=0
elif [ "$agent_rc" -ne 0 ]; then
    echo "claude exited non-zero (see agent-stderr.log)" >&2
fi

# The merged timeline is a diagnostic: its failure is reported, never
# fatal (#835).  The disc-loader log is root-owned 0640, so it is read
# through sudo, as verify.sh does.
if ! sudo cat "$RUN_DIR/disc-loader.log" \
     | python3 "$HERE/merge_timeline.py" \
         "$RUN_DIR/transcript.jsonl" /dev/stdin \
         > "$RUN_DIR/timeline.txt" 2> "$RUN_DIR/timeline-errors.log"; then
    echo "WARNING: the merged timeline could not be built; the run goes on." >&2
    echo "         See $RUN_DIR/timeline-errors.log" >&2
fi

echo "run artifacts: $RUN_DIR"
echo "  transcript:  $RUN_DIR/transcript.jsonl"
echo "  disc log:    $RUN_DIR/disc-loader.log"
echo "  timeline:    $RUN_DIR/timeline.txt"
