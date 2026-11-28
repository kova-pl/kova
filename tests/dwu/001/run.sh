#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
root="$(cd "$here/../../.." && pwd -P)"
compiler="${KEELC:-/Users/jihuayu/code/keel/build/keelc}"
mode="${1:-both}"

if [[ "$mode" != bootstrap && "$mode" != standard && "$mode" != both ]]; then
    echo "usage: $0 [bootstrap|standard|both]" >&2
    exit 2
fi

work="$(mktemp -d "${TMPDIR:-/tmp}/dwu-001.XXXXXXXX")"
trap 'rm -rf -- "$work"' EXIT
export TMPDIR="$work"
cd "$work"

if [[ "$mode" == bootstrap || "$mode" == both ]]; then
    mkdir bootstrap
    cp "$root"/std/semver/kernel/*.keel "$here"/bootstrap.keel "$here"/*_cases.keel bootstrap/
    "$compiler" test bootstrap/bootstrap.keel
fi

if [[ "$mode" == standard || "$mode" == both ]]; then
    "$compiler" test "$here/standard.keel"
fi
