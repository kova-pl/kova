#!/bin/sh
set -eu

sanitize=
case "${1:-}" in
    --sanitize=mem) sanitize=$1; shift ;;
esac
if [ "$#" -ne 0 ]; then
    printf 'usage: %s [--sanitize=mem]\n' "$0" >&2
    exit 2
fi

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

BUILD_TMP=$(mktemp -d "${ROOT}/std/keel-dwu-045.XXXXXX")

cleanup() {
    if [ -d "$BUILD_TMP" ]; then
        find "$BUILD_TMP" -mindepth 1 -delete
        rmdir "$BUILD_TMP"
    fi
}
trap cleanup EXIT HUP INT TERM

cd "$ROOT"
export TMPDIR="$BUILD_TMP"

"$KOVA" fmt --check \
    std/sync/rwlock/rwlock.kova \
    tests/dwu/045/admission_cancel.kova \
    tests/dwu/045/admission_deadline_test.kova \
    tests/dwu/045/basic_guard_test.kova \
    tests/dwu/045/cancel_poison_test.kova \
    tests/dwu/045/constructor_rollback.kova \
    tests/dwu/045/fairness_test.kova \
    tests/dwu/045/noncopy_guard.kova \
    tests/dwu/045/stress_test.kova \
    tests/dwu/045/try_upgrade_gate.kova \
    tests/dwu/045/upgradable_test.kova \
    tests/dwu/045/wait_setup_failure.kova

"$KOVA" check std/sync/rwlock/rwlock.kova

run_fixture() {
    fixture=$1
    name=$(basename "$fixture" .kova)
    printf '== %s\n' "$name"
    "$KOVA" check "$fixture"
    if [ -n "$sanitize" ]; then
        "$KOVA" run "$fixture" "$sanitize"
    else
        "$KOVA" build "$fixture" -o "$BUILD_TMP/$name"
        "$BUILD_TMP/$name"
    fi
}

for fixture in tests/dwu/045/*_test.kova; do
    run_fixture "$fixture"
done

# Combine the implementation with a fixture that needs package-private access.
run_private_fixture() {
    source=$1
    instrumentation=$2
    target="$BUILD_TMP/$(basename "$source")"
    {
        printf 'package std.sync.rwlock\n\n'
        sed -n '/^import /p' "$source"
        awk "$instrumentation" std/sync/rwlock/rwlock.kova
        sed '/^package /d; /^import /d' "$source"
    } >"$target"
    run_fixture "$target"
}

# Inject cancellation as the gate is acquired, after any pre-gate check.
run_private_fixture tests/dwu/045/admission_cancel.kova '
    /^package / { next }
    { print }
    /^    lock[.]gate[.]lock[(][)]$/ { print "    cancel_current()" }
'
run_private_fixture tests/dwu/045/try_upgrade_gate.kova '/^package / { next } { print }'

# Fail the probe completion allocation and track the lock's raw allocations.
run_private_fixture tests/dwu/045/constructor_rollback.kova '
    /^package / { next }
    {
        replaced += sub(/unsafe [{] keel_sync_completion_create[(][)] [}]/, "test_completion(counter)")
        sub(/fn create[(][)] -> (SpinGate|AdmissionProbe)/, "fn create(counter: i64) -> " (index($0, "SpinGate") ? "SpinGate" : "AdmissionProbe"))
        sub(/fn new[(]move initial: T[)]/, "fn new(move initial: T, counter: i64)")
        sub(/RwLock\[T\][.]new[(]move initial[)]/, "RwLock[T].new(move initial, 0)")
        sub(/SpinGate[.]create[(][)]/, "SpinGate.create(counter)")
        sub(/AdmissionProbe[.]create[(][)]/, "AdmissionProbe.create(counter)")
        if ($0 ~ /__alloc_state[(]sizeof\[(GateWords|AdmissionProbe|SelectCompletionArm|RwLockState)\]/) {
            sub(/__alloc_state[(]/, "track_state_alloc(counter, ")
        } else {
            gsub(/__alloc_state[(]/, "track_state_alloc(0, ")
        }
        gsub(/__free_state[(]/, "track_state_free(")
        print
    }
    END { if (replaced != 1) exit 1 }
'

# Inject the status the runtime returns when it cannot set up a wait frame.
run_private_fixture tests/dwu/045/wait_setup_failure.kova '
    /^package / { next }
    {
        replaced += sub(/record[.]completion[.]wait_until[(]deadline_ns[)]/,
                        "fail_wait_setup(record.completion, deadline_ns)")
        print
    }
    END { if (replaced != 2) exit 1 }
'

reject_log="$BUILD_TMP/noncopy_guard.log"
if "$KOVA" check tests/dwu/045/noncopy_guard.kova >"$reject_log" 2>&1; then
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
