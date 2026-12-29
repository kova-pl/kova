#!/bin/sh
# From the worktree root on macOS. Set ZIG to the Zig executable if needed.
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
for file in rt_io kova_pal_io; do
    set -- -std=c11 -Werror -Iruntime/abi/include -c "runtime/native/$file.c" -o "$tmp/$file.o"
    clang "$@"
    "${ZIG:-zig}" cc -target x86_64-linux-gnu "$@"
    x86_64-w64-mingw32-gcc "$@"
done
