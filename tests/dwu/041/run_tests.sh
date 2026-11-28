#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../../.." && pwd)

if [ -n "${KEELC:-}" ]; then
    compiler=$KEELC
elif [ -x "$root/build/keelc" ]; then
    compiler="$root/build/keelc"
elif [ -x /Users/jihuayu/code/keel/build/keelc ]; then
    compiler=/Users/jihuayu/code/keel/build/keelc
else
    compiler=$(command -v keelc 2>/dev/null || true)
fi

if [ -z "$compiler" ]; then
    printf 'compiler not found\n' >&2
    exit 1
fi
if [ ! -x "$compiler" ]; then
    printf 'compiler not executable: %s\n' "$compiler" >&2
    exit 1
fi

work=$(mktemp -d "${TMPDIR:-/tmp}/dwu-041.XXXXXX")
cleanup() {
    if [ -d "$work" ]; then
        find "$work" -mindepth 1 -delete
        rmdir "$work"
    fi
    rm -f -- /tmp/keel-dwu041-*.sock
    for directory in /tmp/keel-dwu041-perm-*; do
        [ -d "$directory" ] && rmdir "$directory" 2>/dev/null || true
    done
}
trap cleanup EXIT HUP INT TERM

cd "$root"
"$compiler" fmt --check \
    std/net/unix/addr.keel \
    std/net/unix/socket.keel \
    std/net/unix/unix.keel \
    tests/dwu/041/addr_test.keel \
    tests/dwu/041/socket_test.keel \
    tests/dwu/041/error_test.keel
"$compiler" check std/net/unix/unix.keel

for name in addr_test socket_test error_test; do
    TMPDIR="$work" "$compiler" build "tests/dwu/041/$name.keel" -o "$work/$name"
    "$work/$name"
done

printf 'DWU 041 Unix sockets PASS\n'
