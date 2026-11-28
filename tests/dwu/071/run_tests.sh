#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"

compiler_works() {
    "$1" check "$here/main.keel" >/dev/null 2>&1
}

compiler=""
shopt -s nullglob
siblings=("$(dirname "$root")"/keel-wt-*/build/keelc)
shopt -u nullglob
for candidate in \
    "${KEELC:-}" \
    "$root/build/keelc" \
    "/Users/jihuayu/code/keel/build/keelc" \
    "$(command -v keelc || true)" \
    "${siblings[@]}"; do
    if [[ -n "$candidate" && -x "$candidate" ]] && compiler_works "$candidate"; then
        compiler="$candidate"
        break
    fi
done

if [[ -z "$compiler" || ! -x "$compiler" ]]; then
    printf 'no compiler can check the current tree; set KEELC to a matching build\n' >&2
    exit 1
fi
compiler="$(cd "$(dirname "$compiler")" && pwd)/$(basename "$compiler")"

scratch="$(mktemp -d "${TMPDIR:-/tmp}/kovar-dwu-071.XXXXXX")"

cleanup() {
    local code=$?
    rm -rf "$scratch"
    if [[ -e "$scratch" ]]; then
        code=1
    elif [[ $code -eq 0 ]]; then
        printf 'dirty_files=0\n'
    fi
    exit $code
}
trap cleanup EXIT

mkdir -p "$scratch/outside"
printf 'outside\n' >"$scratch/outside/secret.txt"

"${CC:-cc}" -std=c11 -Wall -Wextra -Werror -pthread -I "$root/include" \
    -DKEEL_ATOMIC_TEMP_TEST_HOOKS \
    -c "$root/std/fs/atomic_temp/native.c" -o "$scratch/atomic_temp.o"
"${CC:-cc}" -std=c11 -Wall -Wextra -Werror \
    -c "$here/test_hooks.c" -o "$scratch/test_hooks.o"
"${CC:-cc}" -std=c11 -Wall -Wextra -Werror -pthread \
    -c "$root/std/fs/os/native.c" -o "$scratch/os.o"
"${CC:-cc}" -std=c11 -Wall -Wextra -Werror -pthread \
    "$here/native_test.c" "$scratch/atomic_temp.o" "$scratch/test_hooks.o" \
    -o "$scratch/native_test"
mkdir -m 700 "$scratch/native-root"
"$scratch/native_test" "$scratch/native-root"

cd "$root"
"$compiler" fmt --check \
    "$root/std/fs/atomic_temp/atomic_temp.keel" \
    "$here/main.keel"
"$compiler" check "$here/main.keel"

run_mode() {
    local label="$1"
    shift
    local case_root="$scratch/root-$label"
    mkdir -m 700 "$case_root"
    (
        cd "$scratch"
        umask 022
        DWU071_ROOT="$case_root" DWU071_OUTSIDE="$scratch/outside" \
            "$compiler" run "$here/main.keel" "$@" \
            "--link-lib=$scratch/atomic_temp.o" \
            "--link-lib=$scratch/test_hooks.o" \
            "--link-lib=$scratch/os.o"
    ) >"$scratch/$label.stdout"
    diff -u "$here/main.stdout" "$scratch/$label.stdout"
    if find "$case_root" -name '.keel-atomic-*' -print -quit | grep -q .; then
        printf '%s mode left an atomic staging file\n' "$label" >&2
        exit 1
    fi
}

run_mode regular
run_mode mem --sanitize=mem

[[ "$(cat "$scratch/outside/secret.txt")" == "outside" ]]
[[ ! -e "$scratch/outside/owned.txt" ]]
[[ -d "$scratch/outside" ]]

git diff --check
if rg -n '[[:blank:]]+$' \
    "$root/std/fs/atomic_temp/atomic_temp.keel" \
    "$root/std/fs/atomic_temp/native.c" \
    "$root/std/fs/atomic_temp/README.md" \
    "$here/main.keel" \
    "$here/native_test.c" \
    "$here/test_hooks.c" \
    "$here/run_tests.sh" \
    "$here/README.md"; then
    printf 'trailing whitespace found\n' >&2
    exit 1
fi
