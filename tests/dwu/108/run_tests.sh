#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/../../.."
suite="tests/dwu/108"

if [[ -z ${KOVA:-} ]]; then
    if [[ -x build/kova ]]; then
        KOVA="$PWD/build/kova"
    elif [[ -x "$HOME/code/keel/build/kova" ]]; then
        KOVA="$HOME/code/keel/build/kova"
    else
        KOVA="$(command -v kova)" || {
            echo "Set KOVA to a Stage-1 kova binary." >&2
            exit 1
        }
    fi
fi

"$KOVA" fmt --check "$suite/hints.keel" "$suite/call_boundaries.keel"
for source in "$suite/hints.keel" "$suite/call_boundaries.keel"; do
    "$KOVA" run "$source" --sanitize=mem
done
python3 -B "$suite/replay.py" "$KOVA"
