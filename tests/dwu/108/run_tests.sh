#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/../../.."
suite="tests/dwu/108"

if [[ -z ${KEELC:-} ]]; then
    if [[ -x build/keelc ]]; then
        KEELC="$PWD/build/keelc"
    elif [[ -x "$HOME/code/keel/build/keelc" ]]; then
        KEELC="$HOME/code/keel/build/keelc"
    else
        KEELC="$(command -v keelc)" || {
            echo "Set KEELC to a Stage-1 keelc binary." >&2
            exit 1
        }
    fi
fi

"$KEELC" fmt --check "$suite/hints.keel" "$suite/call_boundaries.keel"
for source in "$suite/hints.keel" "$suite/call_boundaries.keel"; do
    "$KEELC" run "$source" --sanitize=mem
done
python3 -B "$suite/replay.py" "$KEELC"
