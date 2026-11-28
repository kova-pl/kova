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

scratch="$(mktemp -d "${TMPDIR:-/tmp}/kovar-dwu-067.XXXXXX")"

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

cd "$root"
"$compiler" fmt --check \
    "$root/std/fs/capability/capability.keel" \
    "$root/std/fs/mem/mem.keel" \
    "$here/main.keel" \
    "$here/read_dir_copy.keel" \
    "$here/mem_fs_copy.keel"
"$compiler" check "$here/main.keel"
if "$compiler" check "$here/read_dir_copy.keel" >"$scratch/read-dir-copy.log" 2>&1 ||
    ! grep -Fq 'error[E0713]: implicit copy of `@unique` value `snapshot`' "$scratch/read-dir-copy.log"; then
    cat "$scratch/read-dir-copy.log" >&2
    printf 'expected the compiler to reject copying ReadDir\n' >&2
    exit 1
fi
if "$compiler" check "$here/mem_fs_copy.keel" >"$scratch/mem-fs-copy.log" 2>&1 ||
    ! grep -Fq 'error[E0713]: implicit copy of `@unique` value `fs`' "$scratch/mem-fs-copy.log"; then
    cat "$scratch/mem-fs-copy.log" >&2
    printf 'expected the compiler to reject copying MemFs\n' >&2
    exit 1
fi
TMPDIR="$scratch" "$compiler" run "$here/main.keel" >"$scratch/stdout"
cat "$scratch/stdout"
diff -u "$here/main.stdout" "$scratch/stdout"

if "$compiler" run --help 2>&1 | grep -Fq -- '--sanitize=mem'; then
    TMPDIR="$scratch" "$compiler" run "$here/main.keel" --sanitize=mem \
        >"$scratch/stdout-sanitized"
    diff -u "$here/main.stdout" "$scratch/stdout-sanitized"
fi
