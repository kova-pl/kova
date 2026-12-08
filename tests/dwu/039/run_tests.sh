#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd -P)"

resolve_compiler() {
    local candidate="$1"
    if [[ -x "$candidate" ]]; then
        (
            cd "$(dirname "$candidate")"
            printf '%s/%s\n' "$PWD" "$(basename "$candidate")"
        )
        return 0
    fi
    if command -v "$candidate" >/dev/null 2>&1; then
        command -v "$candidate"
        return 0
    fi
    return 1
}

if [[ -n "${KOVA:-}" ]]; then
    if ! KOVA="$(resolve_compiler "$KOVA")"; then
        printf 'error: KOVA does not name an executable: %s\n' "$KOVA" >&2
        exit 1
    fi
elif KOVA="$(resolve_compiler "$ROOT/build/kova")"; then
    :
elif KOVA="$(resolve_compiler kova)"; then
    :
else
    printf 'error: kova not found; set KOVA, build ./build/kova, or add kova to PATH\n' >&2
    exit 1
fi

export KOVA
export PYTHONDONTWRITEBYTECODE=1
exec python3 -B "$SCRIPT_DIR/run_tests.py" "$@"
