#!/bin/sh
set -eu

cd "$(dirname "$0")/../../.."
compiler=${KEELC:-keelc}
work=$(mktemp -d "${TMPDIR:-/tmp}/w1-011.XXXXXX")
trap 'rm -rf "$work"' EXIT
trap 'exit 1' HUP INT TERM
export KEEL_CACHE_DIR="$work/cache"

positive=tests/dwu/011/acceptance.keel
negative=tests/dwu/011/arena_escape_negative.keel
for optimization in -O0 -O2; do
    "$compiler" build "$positive" "$optimization" --verify-llvm -o "$work/acceptance"
    "$work/acceptance"
    "$compiler" test "$positive" "$optimization" --verify-llvm

    for command in build test; do
        if "$compiler" "$command" "$negative" "$optimization" --verify-llvm -o "$work/escape" >"$work/diagnostic" 2>&1; then
            echo "Arena escape unexpectedly passed keelc $command $optimization" >&2
            exit 1
        fi
        if ! grep -Fq 'error[E0814]: comptime returned Err: FixedVec elements must be scalars' "$work/diagnostic"; then
            cat "$work/diagnostic" >&2
            exit 1
        fi
        echo "Arena escape rejected by keelc $command $optimization"
    done
done
