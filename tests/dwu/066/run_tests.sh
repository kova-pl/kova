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

scratch="$(mktemp -d "${TMPDIR:-/tmp}/kovar-dwu-066.XXXXXX")"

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

mkdir -p "$scratch/root/data/nested" "$scratch/root/move-dir" "$scratch/outside"
mkdir -p "$scratch/root/data/nested/snapshot/b-long-dir-name-that-exceeds-inline-string-storage"
touch "$scratch/root/data/nested/snapshot/a-long-file-name-that-exceeds-inline-string-storage"
printf 'hello' >"$scratch/root/data/hello.txt"
printf 'original' >"$scratch/root/move-dir/input"
touch "$scratch/root/data/nested/zero-size"
touch "$scratch/root/data/write-only"
chmod 200 "$scratch/root/data/write-only"
printf 'outside\n' >"$scratch/outside/secret.txt"
ln -s ../outside "$scratch/root/escape"
ln -s ../outside/secret.txt "$scratch/root/file-escape"

case "$(uname -s)" in
    Darwin) syscall_hooks=(-Drenameatx_np=dwu066_renameatx_np -Dopenat=dwu066_openat) ;;
    Linux) syscall_hooks=(-Dsyscall=dwu066_syscall) ;;
    *) printf 'unsupported host\n' >&2; exit 1 ;;
esac
"${CC:-cc}" -std=c11 -Wall -Wextra -Werror -pthread \
    -Dreaddir=dwu066_readdir -Dpread=dwu066_pread -Dfsync=dwu066_fsync \
    -Drealloc=dwu066_realloc -Dclose=dwu066_close "${syscall_hooks[@]}" \
    -c "$root/std/fs/os/native.c" -o "$scratch/os.o"
"${CC:-cc}" -std=c11 -Wall -Wextra -Werror -I "$root/include" \
    -c "$here/test_hooks.c" -o "$scratch/test_hooks.o"

cd "$root"
"$compiler" fmt --check \
    "$root/std/fs/os/os.keel" \
    "$here/main.keel"
"$compiler" check "$here/main.keel"
(
    cd "$scratch"
    umask 000
    DWU066_ROOT=root TMPDIR="$scratch" \
        "$compiler" run "$here/main.keel" --sanitize=mem \
        "--link-lib=$scratch/os.o" "--link-lib=$scratch/test_hooks.o"
) | tee "$scratch/stdout"
diff -u "$here/main.stdout" "$scratch/stdout"
[[ "$(ls -ld "$scratch/root/stable.txt" | cut -c1-10)" == "-rw-------" ]]
[[ "$(cat "$scratch/outside/secret.txt")" == "outside" ]]
[[ "$(cat "$scratch/outside/moved-dir/input")" == "original" ]]
