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

# The shared build ships an older std tree and runtime archive.
# Run its compiler against this worktree's std and native runtime.
if [[ "$compiler" == "/Users/jihuayu/code/keel/build/keelc" ]]; then
    mkdir "$scratch/bin" "$scratch/lib"
    cp -p "$compiler" "$scratch/bin/keelc"
    ln -s "$root/std" "$scratch/std"
    if ! {
        cmake -S "$root" -B "$scratch/build" -DCMAKE_BUILD_TYPE=Release &&
        cmake --build "$scratch/build" --target keel_rt --parallel 4
    } >"$scratch/runtime-build.log" 2>&1; then
        cat "$scratch/runtime-build.log" >&2
        exit 1
    fi
    ln -s "$scratch/build/libkeel_rt.a" "$scratch/lib/libkeel_rt.a"
    compiler="$scratch/bin/keelc"
fi

mkdir -p "$scratch/root" "$scratch/outside"
printf 'outside' >"$scratch/outside/secret.txt"
ln -s ../outside/secret.txt "$scratch/root/escape"
ln -s ../outside "$scratch/root/dir"
ln "$scratch/outside/secret.txt" "$scratch/root/hardlink"

"${CC:-cc}" -std=c11 -pthread -c "$root/std/fs/os/native.c" -o "$scratch/os.o"
"${CC:-cc}" -std=c11 -c "$here/file_size_limit.c" -o "$scratch/file_size_limit.o"
bash "$here/run_native_smoke.sh"

cd "$root"
"$compiler" fmt --check \
    "$root/std/archive/zip_extract/zip_extract.keel" \
    "$here/main.keel"
"$compiler" check "$here/main.keel"
(
    cd "$scratch"
    TMPDIR="$scratch" KEEL_GLOBAL_CACHE_DIR="$scratch/cache" \
        "$compiler" run "$here/main.keel" --sanitize=mem \
        "--link-lib=$scratch/os.o" "--link-lib=$scratch/file_size_limit.o"
) | tee "$scratch/stdout"
diff -u "$here/main.stdout" "$scratch/stdout"

[[ "$(cat "$scratch/outside/secret.txt")" == "outside" ]]
[[ "$scratch/root/hardlink" -ef "$scratch/outside/secret.txt" ]]
[[ ! -e "$scratch/root/before-hardlink.txt" ]]
[[ ! -e "$scratch/outside/pwn" ]]
[[ ! -e "$scratch/outside/file.txt" ]]
[[ "$(cat "$scratch/root/one.txt")" == "one" ]]
[[ "$(cat "$scratch/root/two.txt")" == "$(printf 'real-%.0s' {1..20})" ]]
[[ "$(cat "$scratch/root/before-write-failure.txt")" == "ok" ]]
[[ ! -e "$scratch/root/failed-write.txt" ]]
[[ -z "$(find "$scratch/root" -name '.keel-stage-*' -print)" ]]

git diff --check
