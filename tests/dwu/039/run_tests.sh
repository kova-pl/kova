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

if [[ -n "${KEELC:-}" ]]; then
    if ! KEELC="$(resolve_compiler "$KEELC")"; then
        printf 'error: KEELC does not name an executable: %s\n' "$KEELC" >&2
        exit 1
    fi
elif KEELC="$(resolve_compiler "$ROOT/build/kova")"; then
    :
elif KEELC="$(resolve_compiler kova)"; then
    :
else
    printf 'error: kova not found; set KEELC, build ./build/kova, or add kova to PATH\n' >&2
    exit 1
fi

export KEELC
export PYTHONDONTWRITEBYTECODE=1
exec python3 -B "$SCRIPT_DIR/run_tests.py" "$@"
