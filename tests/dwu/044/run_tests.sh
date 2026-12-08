#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd)

resolve_compiler() {
    candidate=$1
    case "$candidate" in
        */*)
            if [ -x "$candidate" ]; then
                printf '%s\n' "$candidate"
                return 0
            fi
            return 1
            ;;
        *)
            command -v "$candidate" 2>/dev/null
            ;;
    esac
}

if [ -n "${KOVA:-}" ]; then
    if ! KOVA=$(resolve_compiler "$KOVA"); then
        printf 'error: KOVA does not name an executable: %s\n' "$KOVA" >&2
        exit 1
    fi
elif [ -x "$ROOT/build/kova" ]; then
    KOVA="$ROOT/build/kova"
elif KOVA=$(command -v kova 2>/dev/null); then
    :
else
    printf 'error: kova not found; build ./build/kova, add it to PATH, or set KOVA\n' >&2
    exit 1
fi

BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-044.XXXXXX")

cleanup() {
    rm -rf "$BUILD_TMP"
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"

for fixture in tests/dwu/044/*_test.keel; do
    printf '== %s\n' "$fixture"
    TMPDIR="$BUILD_TMP" "$KOVA" check "$fixture"
    TMPDIR="$BUILD_TMP" "$KOVA" run "$fixture"
done

reject_log="$BUILD_TMP/evacuable_gate_reject.log"
if TMPDIR="$BUILD_TMP" "$KOVA" check tests/dwu/044/evacuable_gate_reject.keel \
    >"$reject_log" 2>&1; then
    printf 'error: non-evacuable value was accepted by put_evacuated\n' >&2
    exit 1
fi
if ! grep -q 'evacuate' "$reject_log"; then
    printf 'error: negative gate failed for an unexpected reason\n' >&2
    cat "$reject_log" >&2
    exit 1
fi

printf 'dwu/044: all fixtures passed\n'
