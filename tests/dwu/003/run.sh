#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
compiler="${KOVA_BIN:-$root/build/kova}"
if [[ ! -x "$compiler" && -z "${KOVA_BIN:-}" ]]; then
    compiler="$(command -v kova || true)"
fi
scratch="$(mktemp -d "${TMPDIR:-/tmp}/kova-dwu-003.XXXXXX")"

cleanup() {
    rm -rf "$scratch"
}
trap cleanup EXIT

if [[ -z "$compiler" || ! -x "$compiler" ]]; then
    printf 'compiler not executable: %s\n' "${compiler:-kova}" >&2
    exit 1
fi

"$compiler" fmt --check \
    "$root/std/path/components/components.keel" \
    "$root/tests/dwu/003/main.keel"
"$compiler" check "$root/tests/dwu/003/main.keel"
TMPDIR="$scratch" "$compiler" run "$root/tests/dwu/003/main.keel" >"$scratch/stdout"
cat "$scratch/stdout"
diff -u "$here/main.stdout" "$scratch/stdout"
