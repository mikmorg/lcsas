#!/usr/bin/env bash
# Shared by lcsas-fetch, lcsas-burn and lcsas-send-receipts, which source it.
set -euo pipefail

me=$(basename "$0")
conf=${LCSAS_BURNER_CONF:-$HOME/.config/lcsas-burner.conf}
if [ ! -f "$conf" ]; then
    {
        echo "$me: there is no settings file $conf. Copy the example there and fill it in:"
        echo "  mkdir -p '$(dirname "$conf")'"
        echo "  cp /usr/share/lcsas/examples/lcsas-burner.conf '$conf'"
    } >&2
    exit 2
fi
# shellcheck disable=SC1090
. "$conf"
for setting in SERVER SERVER_STAGING SERVER_RECEIPTS BURN_DIR; do
    case "${!setting:-}" in
        ""|*"EDIT ME"*)
            echo "$me: $setting is not set in $conf." >&2
            exit 2 ;;
    esac
done
# shellcheck disable=SC2034
DEVICE=${DEVICE:-/dev/sr0}
# shellcheck disable=SC2034
LCSAS=${LCSAS:-lcsas}
# shellcheck disable=SC2034
SERVER_IMPORT=${SERVER_IMPORT:-lcsas-receipts --from $(printf '%q' "$SERVER_RECEIPTS")}
mkdir -p "$BURN_DIR/receipts" "$BURN_DIR/receipts-kept"
# Said first, so that two archives with two settings files are not mixed up.
echo "$me: server $SERVER:$SERVER_STAGING, here $BURN_DIR (settings: $conf)"

# gb BYTES: the size in GB with one decimal, as discs are sold.
gb() {
    printf '%d.%d GB' "$(( $1 / 1000000000 ))" "$(( $1 % 1000000000 / 100000000 ))"
}

# passed LABEL: true when a receipt here says that a disc of LABEL was
# burned and read back correctly.
passed() {
    _passed "$1" "$BURN_DIR/receipts" "$BURN_DIR/receipts-kept"
}

# recorded LABEL: the same, and the server has taken that receipt.
recorded() {
    _passed "$1" "$BURN_DIR/receipts-kept"
}

_passed() {
    python3 - "$@" <<'PY'
import json, pathlib, sys
label, folders = sys.argv[1], sys.argv[2:]
for folder in folders:
    for path in pathlib.Path(folder).glob("*.json"):
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(receipt, dict):
            continue
        if receipt.get("volume_label") == label and receipt.get("verify_passed") is True:
            sys.exit(0)
sys.exit(1)
PY
}

# waiting: true when a receipt here was not sent to the server yet.
waiting() {
    [ -n "$(find "$BURN_DIR/receipts" -maxdepth 1 -name '*.json' -print -quit)" ]
}

# The lot of the blanks (lcsas-burn --media-batch), kept until it is sent.
# shellcheck disable=SC2034
batch_file=$BURN_DIR/receipts/media-batch.txt

# send_waiting: send the waiting receipts, if any; false when they still wait.
send_waiting() {
    waiting || return 0
    "$(dirname "$(readlink -f "$0")")/lcsas-send-receipts" || return 1
}

# staged FILE KEY: one value of an ISO image's .iso.staged file.
staged() {
    python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get(sys.argv[2]) or "")' "$1" "$2"
}

# local_isos: the ISO images in BURN_DIR that lcsas-fetch copied (each has its
# .iso.staged file; any other ISO is not ours to burn), oldest label first.
local_isos() {
    find "$BURN_DIR" -mindepth 2 -maxdepth 2 -name '*.iso.staged' -printf '%f\t%p\n' | sort | cut -f2- |
        while IFS= read -r s; do [ ! -f "${s%.staged}" ] || printf '%s\n' "${s%.staged}"; done
}
