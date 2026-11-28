#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"

if [[ -n "${KEELC:-}" ]]; then
    compiler="$KEELC"
elif [[ -x "$root/build/keelc" ]]; then
    compiler="$root/build/keelc"
elif [[ -x "/Users/jihuayu/code/keel/build/keelc" ]]; then
    compiler="/Users/jihuayu/code/keel/build/keelc"
else
    compiler="$(command -v keelc || true)"
fi

if [[ -z "$compiler" || ! -x "$compiler" ]]; then
    printf 'compiler not executable: %s\n' "${compiler:-keelc}" >&2
    exit 1
fi
compiler="$(cd "$(dirname "$compiler")" && pwd)/$(basename "$compiler")"

scratch="$(mktemp -d "${TMPDIR:-/tmp}/kovar-dwu-072.XXXXXX")"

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
trap cleanup EXIT HUP INT TERM

mkdir -p "$scratch/root" "$scratch/outside"
printf 'outside' >"$scratch/outside/secret.txt"
ln -s ../outside/secret.txt "$scratch/root/escape"
ln -s ../outside "$scratch/root/dir"

"${CC:-cc}" -std=c11 -pthread -c "$root/std/fs/os/native.c" -o "$scratch/os.o"

cd "$root"
"$compiler" fmt --check \
    "$root/std/archive/zip_extract/zip_extract.keel" \
    "$here/main.keel"
"$compiler" check "$here/main.keel"
(
    cd "$scratch"
    DWU072_ROOT=root DWU072_OUTSIDE=outside TMPDIR="$scratch" \
        "$compiler" run "$here/main.keel" --sanitize=mem \
        "--link-lib=$scratch/os.o"
) | tee "$scratch/stdout"
diff -u "$here/main.stdout" "$scratch/stdout"

[[ "$(cat "$scratch/outside/secret.txt")" == "outside" ]]
[[ ! -e "$scratch/outside/pwn" ]]
[[ ! -e "$scratch/outside/file.txt" ]]
[[ "$(cat "$scratch/root/one.txt")" == "one" ]]
[[ "$(cat "$scratch/root/two.txt")" == "$(printf 'real-%.0s' {1..20})" ]]

git diff --check
