#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-074.XXXXXX")"

cleanup() {
    local code=$?
    if [ -d "$scratch" ]; then
        find "$scratch" -mindepth 1 -delete
        rmdir "$scratch"
    fi
    exit "$code"
}
trap cleanup EXIT HUP INT TERM

candidates=()
seen=" "

add_candidate() {
    local candidate="$1"
    [ -n "$candidate" ] || return 0
    [ -x "$candidate" ] || return 0
    case "$seen" in
        *" $candidate "*) return 0 ;;
    esac
    seen="$seen$candidate "
    candidates+=("$candidate")
}

shopt -s nullglob
add_candidate "${KEELC:-}"
for candidate in "$root"/build/keelc "$root"/build/*/keelc; do
    add_candidate "$candidate"
done
add_candidate "/Users/jihuayu/code/keel/build/keelc"
path_compiler="$(command -v keelc || true)"
add_candidate "$path_compiler"
for candidate in \
    "$(dirname "$root")"/keel-wt-*/build/keelc \
    "$(dirname "$root")"/keel-wt-*/build/*/keelc; do
    add_candidate "$candidate"
done
shopt -u nullglob

if [ "${#candidates[@]}" -eq 0 ]; then
    printf 'error: no candidate keelc found\n' >&2
    exit 1
fi

make_shim() {
    local candidate="$1"
    local name="$2"
    local candidate_dir
    candidate_dir="$(cd "$(dirname "$candidate")" && pwd)"
    local shim="$scratch/toolchain-$name"
    mkdir -p "$shim/build"
    cp "$candidate" "$shim/build/keelc"
    chmod +x "$shim/build/keelc"
    ln -s "$root/std" "$shim/std"
    ln -s "$root/src" "$shim/src"
    ln -s "$root/include" "$shim/include"
    shopt -s nullglob
    local libraries=("$candidate_dir"/*.a)
    shopt -u nullglob
    if [ "${#libraries[@]}" -gt 0 ]; then
        local library
        for library in "${libraries[@]}"; do
            ln -s "$library" "$shim/build/$(basename "$library")"
        done
    fi
    printf '%s\n' "$shim/build/keelc"
}

probe_compiler() {
    local compiler="$1"
    local log="$2"
    local output
    if ! output="$(
        cd "$root"
        TMPDIR="$scratch/probe-tmp" "$compiler" run "$here/entry_test.keel" 2>"$log"
    )"; then
        return 1
    fi
    [ "$output" = "$(cat "$here/entry.stdout")" ]
}

compiler=""
last_probe="$scratch/last-probe.log"
index=0
for candidate in "${candidates[@]}"; do
    if ! shim="$(make_shim "$candidate" "$index")"; then
        index=$((index + 1))
        continue
    fi
    mkdir -p "$scratch/probe-tmp"
    if probe_compiler "$shim" "$last_probe"; then
        compiler="$shim"
        break
    fi
    index=$((index + 1))
done

if [ -z "$compiler" ]; then
    printf 'error: no candidate compiler can link this tree and runtime\n' >&2
    if [ -f "$last_probe" ]; then
        printf '%s\n' '--- last compiler probe ---' >&2
        cat "$last_probe" >&2
    fi
    exit 1
fi

cd "$root"
export TMPDIR="$scratch/work-tmp"
mkdir -p "$TMPDIR"

"$compiler" fmt --check \
    "$root/std/err/request_isolation/request_isolation.keel" \
    "$root/std/err/request_isolation/entry.keel" \
    "$root/std/err/request_isolation/any_error.keel" \
    "$here/main.keel" \
    "$here/entry_test.keel"
"$compiler" check "$here/main.keel"
"$compiler" check "$here/entry_test.keel"

run_case() {
    local label="$1"
    local source="$2"
    local expected="$3"
    shift 3
    local output="$scratch/$label.stdout"
    "$compiler" run "$source" "$@" >"$output"
    diff -u "$expected" "$output"
}

run_case main-regular "$here/main.keel" "$here/main.stdout"
run_case main-mem "$here/main.keel" "$here/main.stdout" --sanitize=mem
run_case entry-regular "$here/entry_test.keel" "$here/entry.stdout"
run_case entry-mem "$here/entry_test.keel" "$here/entry.stdout" --sanitize=mem

git diff --check
if rg -n '[[:blank:]]+$' \
    "$root/std/err/request_isolation/request_isolation.keel" \
    "$root/std/err/request_isolation/entry.keel" \
    "$root/std/err/request_isolation/any_error.keel" \
    "$root/std/err/request_isolation/README.md" \
    "$here/main.keel" \
    "$here/entry_test.keel" \
    "$here/main.stdout" \
    "$here/entry.stdout" \
    "$here/run_tests.sh" \
    "$here/README.md"; then
    printf 'trailing whitespace found\n' >&2
    exit 1
fi

printf 'dirty_files=0\n'
