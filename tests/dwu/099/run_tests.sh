#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"

scratch="$(mktemp -d "${TMPDIR:-/tmp}/kovar-dwu-099.XXXXXX")"
race_pid=""

stop_race() {
    if [[ -n "$race_pid" ]]; then
        touch "$scratch/stop-race"
        wait "$race_pid" 2>/dev/null || true
        race_pid=""
    fi
    if [[ -e "$scratch/root/race.txt" ]]; then
        rm -f "$scratch/root/race.txt"
    fi
    if [[ -d "$scratch/root" ]]; then
        printf 'inside' >"$scratch/root/race.txt"
    fi
    rm -f "$scratch/stop-race" "$scratch/root/race.new"
}

cleanup() {
    local code=$?
    stop_race
    rm -rf "$scratch"
    if [[ -e "$scratch" ]]; then
        code=1
    elif [[ $code -eq 0 ]]; then
        printf 'dirty_files=0\n'
    fi
    exit $code
}
trap cleanup EXIT

copy_runtime_assets() {
    local source_dir="$1"
    local destination="$2"
    local file
    for file in "$source_dir"/libkeel_rt*.a "$source_dir"/keel_backend_libs.rsp; do
        if [[ -f "$file" ]]; then
            cp "$file" "$destination/"
        fi
    done
    if [[ -d "$source_dir/../lib" ]]; then
        for file in "$source_dir"/../lib/libkeel_rt*.a; do
            if [[ -f "$file" ]]; then
                cp "$file" "$destination/"
            fi
        done
    fi
}

stage_compiler() {
    local candidate="$1"
    local index="$2"
    local stage="$scratch/toolchain-$index"
    mkdir -p "$stage/build"
    cp "$candidate" "$stage/build/keelc"
    chmod +x "$stage/build/keelc"
    copy_runtime_assets "$(cd "$(dirname "$candidate")" && pwd)" "$stage/build"
    cp -R "$root/std" "$stage/std"
    printf '%s\n' "$stage/build/keelc"
}

cat >"$scratch/probe.keel" <<'EOF'
package tests.dwu_099_probe

import std.bytes.{Bytes}
import std.fs.capability.{FsError}
import std.http.file_server.{FileServerConfig, NeverCancel}

fn main() {
    let buffer = Bytes.owned_with_capacity(3) catch |_| { return }
    defer buffer.destroy()
    buffer.push_byte(97) catch |_| {}
    let _missing = FsError.NotFound
    let _config = FileServerConfig.defaults()
    let _cancel = NeverCancel {}
    println("probe")
}
EOF

mkdir -p "$scratch/tmp"

probe_compiler() {
    local candidate="$1"
    TMPDIR="$scratch/tmp" "$candidate" run "$scratch/probe.keel" >/dev/null 2>&1
}

compiler=""
candidates=()
if [[ -n "${KEELC:-}" ]]; then
    if [[ ! -x "$KEELC" ]]; then
        printf 'compiler not executable: %s\n' "$KEELC" >&2
        exit 1
    fi
    candidates+=("$KEELC")
fi
if [[ -x "$root/build/keelc" ]]; then
    candidates+=("$root/build/keelc")
fi
if [[ -x "/Users/jihuayu/code/keel/build/keelc" ]]; then
    candidates+=("/Users/jihuayu/code/keel/build/keelc")
fi
if command -v keelc >/dev/null 2>&1; then
    while IFS= read -r found; do
        candidates+=("$found")
    done < <(command -v keelc)
fi
for candidate in /tmp/keel-wt-*/build/keelc; do
    if [[ -x "$candidate" ]]; then
        candidates+=("$candidate")
    fi
done

if [[ ${#candidates[@]} -eq 0 ]]; then
    printf 'no keelc candidates found\n' >&2
    exit 1
fi
index=0
for candidate in "${candidates[@]}"; do
    index=$((index + 1))
    if probe_compiler "$candidate"; then
        compiler="$candidate"
        break
    fi
    staged="$(stage_compiler "$candidate" "$index")"
    if probe_compiler "$staged"; then
        compiler="$staged"
        break
    fi
done
if [[ -z "$compiler" ]]; then
    printf 'no compiler could run the worktree std probe\n' >&2
    printf 'tried:\n' >&2
    printf '  %s\n' "${candidates[@]}" >&2
    exit 1
fi

mkdir -p \
    "$scratch/root/docs" \
    "$scratch/root/docs space" \
    "$scratch/root/needle%dir" \
    "$scratch/root/listing" \
    "$scratch/root/empty" \
    "$scratch/outside" \
    "$scratch/tmp"
printf '<h1>root</h1>' >"$scratch/root/index.html"
printf '0123456789' >"$scratch/root/hello.txt"
printf 'docs index' >"$scratch/root/docs/index.html"
printf 'space index' >"$scratch/root/docs space/index.html"
printf 'percent index' >"$scratch/root/needle%dir/index.html"
printf 'space' >"$scratch/root/listing/a b.txt"
printf 'escape' >"$scratch/root/listing/<x>.txt"
printf 'fallback' >"$scratch/root/fallback.html"
printf 'abc' >"$scratch/root/same-a.txt"
printf 'xyz' >"$scratch/root/same-b.txt"
printf '0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ' >"$scratch/root/big.txt"
: >"$scratch/root/empty.txt"
: >"$scratch/root/oversized.bin"
printf 'body{}' >"$scratch/root/style.css"
printf '{"ok":true}' >"$scratch/root/data.json"
printf 'wasm' >"$scratch/root/app.wasm"
printf '\377\000A' >"$scratch/root/binary.bin"
printf 'plain' >"$scratch/root/noext"
printf 'inside' >"$scratch/root/race.txt"
printf '0123456789' >"$scratch/root/shrink-read.txt"
printf '0123456789' >"$scratch/root/shrink-stream.txt"
printf 'TOP-SECRET' >"$scratch/outside/secret.txt"
ln -s ../outside/secret.txt "$scratch/root/escape.txt"
ln -s ../outside "$scratch/root/escape-dir"

cc_bin="${CC:-cc}"
"$cc_bin" -std=c11 -pthread -Wall -Wextra -Werror \
    -c "$root/std/fs/os/native.c" -o "$scratch/os.o"

(
    cd "$root"
    "$compiler" fmt --check \
        "$root/std/fs/capability/capability.keel" \
        "$root/std/fs/os/os.keel" \
        "$root/std/fs/embed/embed.keel" \
        "$root/std/http/file_server/path.keel" \
        "$root/std/http/file_server/range.keel" \
        "$root/std/http/file_server/server.keel" \
        "$root/std/http/file_server/file_server.keel" \
        "$here/main.keel"
    "$compiler" check "$here/main.keel"
)

start_race() {
    rm -f "$scratch/stop-race" "$scratch/root/race.new"
    printf 'inside' >"$scratch/root/race.txt"
    printf 'old' >"$scratch/root/swap.txt"
    printf '0123456789' >"$scratch/root/swap-new.txt"
    (
        while [[ ! -e "$scratch/stop-race" ]]; do
            ln -sfn ../outside/secret.txt "$scratch/root/race.txt"
            printf 'inside' >"$scratch/root/race.new"
            mv -f "$scratch/root/race.new" "$scratch/root/race.txt"
        done
    ) &
    race_pid=$!
    sleep 0.05
}

run_suite() {
    local mode="$1"
    local output="$2"
    start_race
    (
        cd "$scratch"
        DWU099_ROOT="$scratch/root" DWU099_RACE=1 TMPDIR="$scratch/tmp" \
            "$compiler" run "$here/main.keel" $mode --link-lib="$scratch/os.o"
    ) >"$output"
    stop_race
    cat "$output"
    diff -u "$here/main.stdout" "$output"
    grep -Fq 'skipped=0' "$output"
}

run_suite "" "$scratch/stdout"
run_suite "--sanitize=mem" "$scratch/sanitized.stdout"

[[ "$(cat "$scratch/outside/secret.txt")" == "TOP-SECRET" ]]

(
    cd "$root"
    git diff --check -- std/http/file_server tests/dwu/099
)
if grep -RInE '[[:blank:]]+$' "$root/std/http/file_server" "$here"; then
    printf 'trailing whitespace in new sources\n' >&2
    exit 1
fi
