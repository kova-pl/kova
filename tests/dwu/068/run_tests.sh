#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"

if [[ -n "${KOVA:-}" ]]; then
    compiler="$KOVA"
elif [[ -x "$root/build/kova" ]]; then
    compiler="$root/build/kova"
else
    compiler="$(command -v kova || true)"
fi

if [[ -z "$compiler" || ! -x "$compiler" ]]; then
    printf 'compiler not executable: %s\n' "${compiler:-kova}" >&2
    exit 1
fi

scratch="$(mktemp -d "${TMPDIR:-/tmp}/kova-dwu-068.XXXXXX")"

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
    "$root/std/fs/capability/capability.kova" \
    "$root/std/fs/embed/embed.kova" \
    "$here/main.kova" \
    "$here/read_dir_copy.kova" \
    "$here/builder_ownership.kova"
"$compiler" check "$here/main.kova"
if "$compiler" check "$here/read_dir_copy.kova" >"$scratch/read-dir-copy.log" 2>&1 ||
    ! grep -Fq 'error[E0713]: implicit copy of `@unique` value `snapshot`' "$scratch/read-dir-copy.log"; then
    cat "$scratch/read-dir-copy.log" >&2
    printf 'expected the compiler to reject copying ReadDir\n' >&2
    exit 1
fi
if "$compiler" check "$here/builder_ownership.kova" >"$scratch/builder-ownership.log" 2>&1 ||
    ! grep -Fq 'error[E0713]: implicit copy of `@unique` value `copied_builder`' "$scratch/builder-ownership.log" ||
    ! grep -Fq 'error[E0208]: use of moved value `built_builder`' "$scratch/builder-ownership.log" ||
    ! grep -Fq 'error[E0208]: use of moved value `destroyed_builder`' "$scratch/builder-ownership.log"; then
    cat "$scratch/builder-ownership.log" >&2
    printf 'expected the compiler to reject copying or reusing EmbedFsBuilder\n' >&2
    exit 1
fi
TMPDIR="$scratch" "$compiler" run "$here/main.kova" >"$scratch/stdout"
cat "$scratch/stdout"
diff -u "$here/main.stdout" "$scratch/stdout"
TMPDIR="$scratch" "$compiler" run "$here/main.kova" --sanitize=mem >"$scratch/sanitized.stdout"
diff -u "$here/main.stdout" "$scratch/sanitized.stdout"
