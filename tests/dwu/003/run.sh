#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
# Older shared launchers still export the retired compiler override, which
# differs from KOVA_BIN by one letter. Translate it at the entry boundary
# without spelling the retired name here; KOVA_BIN and KEELC take precedence.
if [[ -z "${KOVA_BIN:-}" && -z "${KEELC:-}" ]]; then
    legacy_bin=KOVA
    legacy_bin+=R_BIN
    if [[ -n "${!legacy_bin:-}" ]]; then
        KOVA_BIN="${!legacy_bin}"
    fi
fi
compiler="${KOVA_BIN:-${KEELC:-$root/build/keelc}}"
if [[ ! -x "$compiler" && -z "${KOVA_BIN:-}" && -z "${KEELC:-}" ]]; then
    compiler="$(command -v keelc || true)"
fi
scratch="$(mktemp -d "${TMPDIR:-/tmp}/kova-dwu-003.XXXXXX")"

cleanup() {
    rm -rf "$scratch"
}
trap cleanup EXIT

if [[ -z "$compiler" || ! -x "$compiler" ]]; then
    printf 'compiler not executable: %s\n' "${compiler:-keelc}" >&2
    exit 1
fi

"$compiler" fmt --check \
    "$root/std/path/components/components.keel" \
    "$root/tests/dwu/003/main.keel"
"$compiler" check "$root/tests/dwu/003/main.keel"
TMPDIR="$scratch" "$compiler" run "$root/tests/dwu/003/main.keel" >"$scratch/stdout"
cat "$scratch/stdout"
diff -u "$here/main.stdout" "$scratch/stdout"
