#!/bin/sh
# Run the collections conformance tests against an existing compiler.
set -eu

if [ "$#" -lt 1 ]; then
    printf 'Usage: %s <absolute-path-to-kova> [compiler-options...]\n' "$0" >&2
    exit 2
fi

kova=$1
shift
root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/keel-collections.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM
export KEEL_SOURCE_ROOT="$root" TMPDIR="$work"
cd -- "$root"

verify() {
    command=$1
    fixture=$2
    expected=$3
    shift 3
    status=0
    "$kova" "$command" "tests/conformance/$fixture.kova" "$@" >"$work/$fixture.log" 2>&1 || status=$?
    if [ -n "$expected" ]; then
        if [ "$status" -ne 0 ] && grep -Fq -- "$expected" "$work/$fixture.log"; then
            return
        fi
    elif [ "$status" -eq 0 ]; then
        return
    fi
    printf '%s failed verification (status %s)\n' "$fixture" "$status" >&2
    tail -n 80 "$work/$fixture.log" >&2
    exit 1
}

verify run col_05_slices '' "$@"
verify run col_05_into_each_mutation_rejected 'collection mutation while iterator is pinned' "$@"
verify check col_05_projection_escape_rejected 'error[E0712]' "$@"
verify run col_05_projection_mutation_rejected 'collection mutation while iterator is pinned' "$@"
verify run col_10_keys '' "$@"
verify check col_10_key_effects_rejected 'error[E0724]' "$@"
verify check col_10_key_external_state_rejected 'error[E0219]' "$@"
verify run col_10_map_clear '' "$@"
verify run col_16_resource_events '' "$@"
printf 'Collections conformance passed (9 fixtures).\n'
