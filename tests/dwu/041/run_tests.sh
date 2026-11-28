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
socket_work=$(mktemp -d "${DWU041_SOCKET_ROOT:-/tmp}/dwu-041.XXXXXX")
cleanup() {
    if [ -d "$socket_work" ]; then
        find "$socket_work" -mindepth 1 -delete
        rmdir "$socket_work"
    fi
    if [ -d "$work" ]; then
        find "$work" -mindepth 1 -delete
        rmdir "$work"
    fi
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
    if [ "$name" != error_test ]; then
        DWU041_TMPDIR="$socket_work" "$work/$name"
        continue
    fi
    case $(uname -s) in
        Darwin)
            printf 'DWU 041 Unix errors (optimized)\n'
            TMPDIR="$work" "$compiler" build tests/dwu/041/error_test.keel -O2 -o "$work/error_test_opt"
            DWU041_TMPDIR="$socket_work" "$work/error_test_opt"
            "${CC:-cc}" -dynamiclib tests/dwu/041/staging_faults.c -o "$work/faults.dylib"
            preload="DYLD_INSERT_LIBRARIES=$work/faults.dylib"
            helper_faults=1
            procfs_modes=available
            ;;
        Linux)
            "${CC:-cc}" -shared -fPIC tests/dwu/041/staging_faults.c -ldl -o "$work/faults.so"
            preload="LD_PRELOAD=$work/faults.so"
            helper_faults=0
            procfs_modes='available missing denied'
            ;;
        *)
            DWU041_TMPDIR="$socket_work" "$work/$name"
            continue
            ;;
    esac
    for sigchld in default ignore no-cld-wait; do
        for procfs in $procfs_modes; do
            if [ "$procfs" = available ]; then
                printf 'DWU 041 Unix errors (SIGCHLD %s)\n' "$sigchld"
            else
                printf 'DWU 041 Unix errors (SIGCHLD %s, procfs %s)\n' "$sigchld" "$procfs"
            fi
            env "$preload" DWU041_TMPDIR="$socket_work" DWU041_FAULTS=1 \
                DWU041_HELPER_FAULTS="$helper_faults" DWU041_SIGCHLD="$sigchld" \
                DWU041_PROCFS_MODE="$procfs" "$work/$name"
        done
    done
done

printf 'DWU 041 Unix sockets PASS\n'
