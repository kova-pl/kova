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

if [ -n "${KEELC:-}" ]; then
    if ! KEELC=$(resolve_compiler "$KEELC"); then
        printf 'error: KEELC does not name an executable: %s\n' "$KEELC" >&2
        exit 1
    fi
elif [ -x "$ROOT/build/keelc" ]; then
    KEELC="$ROOT/build/keelc"
elif [ -x "/Users/jihuayu/code/keel/build/keelc" ]; then
    KEELC="/Users/jihuayu/code/keel/build/keelc"
elif KEELC=$(command -v keelc 2>/dev/null); then
    :
else
    printf 'error: keelc not found; build ./build/keelc, add it to PATH, or set KEELC\n' >&2
    exit 1
fi

BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-045.XXXXXX")

cleanup() {
    if [ -d "$BUILD_TMP" ]; then
        find "$BUILD_TMP" -mindepth 1 -delete
        rmdir "$BUILD_TMP"
    fi
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"
export TMPDIR="$BUILD_TMP"

"$KEELC" fmt --check \
    std/sync/rwlock/rwlock.keel \
    tests/dwu/045/admission_cancel.keel \
    tests/dwu/045/admission_deadline_test.keel \
    tests/dwu/045/basic_guard_test.keel \
    tests/dwu/045/cancel_poison_test.keel \
    tests/dwu/045/fairness_test.keel \
    tests/dwu/045/noncopy_guard.keel \
    tests/dwu/045/stress_test.keel \
    tests/dwu/045/upgradable_test.keel

"$KEELC" check std/sync/rwlock/rwlock.keel

run_fixture() {
    fixture=$1
    name=$(basename "$fixture" .keel)
    printf '== %s\n' "$name"
    "$KEELC" check "$fixture"
    "$KEELC" build "$fixture" -o "$BUILD_TMP/$name"
    "$BUILD_TMP/$name"
}

for fixture in tests/dwu/045/*_test.keel; do
    run_fixture "$fixture"
done

# Compile the same implementation with cancellation injected as the gate is
# acquired. The fixture uses separate tasks because cancellation is sticky.
{
    printf 'package std.sync.rwlock\n\n'
    sed -n '/^import /p' tests/dwu/045/admission_cancel.keel
    awk '
        /^package / { next }
        { print }
        /^    lock[.]gate[.]lock[(][)]$/ { print "    cancel_current()" }
    ' std/sync/rwlock/rwlock.keel
    sed '/^package /d; /^import /d' tests/dwu/045/admission_cancel.keel
} >"$BUILD_TMP/admission_cancel.keel"
run_fixture "$BUILD_TMP/admission_cancel.keel"

reject_log="$BUILD_TMP/noncopy_guard.log"
if "$KEELC" check tests/dwu/045/noncopy_guard.keel >"$reject_log" 2>&1; then
    printf 'error: guard copy was accepted\n' >&2
    exit 1
fi
if ! grep -q 'implicit copy.*@unique' "$reject_log"; then
    printf 'error: negative copy gate failed for an unexpected reason\n' >&2
    cat "$reject_log" >&2
    exit 1
fi

cleanup
trap - EXIT HUP INT TERM
printf 'DWU 045 RwLock PASS\n'
printf 'dirty_files=0\n'
