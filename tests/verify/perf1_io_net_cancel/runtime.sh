#!/bin/sh
# Build the worktree's Kova ABI objects instead of testing the installed registry.
set -eu
export KOVA_STD_DIR="$PWD/std"
K=${KOVA_BIN:-${KOVA:-kova}}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
dir=$(dirname "$0")
"$K" print-link-args --json > "$tmp/link.json"
python3 -c 'import json, shlex, sys
print(shlex.join(json.load(sys.stdin)["args"]))' < "$tmp/link.json" > "$tmp/link.rsp"
"${RUNTIME_KOVA:-$K}" build runtime/io/c_abi_exports.kova --release --emit-obj --export-only --shared -o "$tmp/io.o"
"${RUNTIME_KOVA:-$K}" build runtime/sync/c_abi_exports.kova --release --emit-obj --export-only --shared -o "$tmp/sync.o"
clang -std=c11 -O2 -Iruntime/abi/include "$dir/cancel.c" "$tmp/sync.o" @"$tmp/link.rsp" -o "$tmp/cancel"
"$tmp/cancel"
"${RUNTIME_KOVA:-$K}" build runtime/http/c_abi_exports.kova --release --emit-obj --export-only --shared -o "$tmp/http.o"
clang -std=c11 -O2 -Iruntime/abi/include "$dir/http.c" "$tmp/sync.o" "$tmp/http.o" @"$tmp/link.rsp" -o "$tmp/http"
"$tmp/http"
