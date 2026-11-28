#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/kovar-dwu-072-native.XXXXXX")"
trap 'rm -rf "$scratch"' EXIT

mkdir "$scratch/root"
hooks=(-Dfsync=dwu_072_observe_fsync)
if [[ "$(uname -s)" == Darwin ]]; then
    hooks+=(-Dfstatat=dwu_072_observe_fstatat -Dunlinkat=dwu_072_observe_unlinkat)
fi
"${CC:-cc}" -std=c11 -Wall -Wextra -Werror -pthread \
    "${hooks[@]}" -c "$root/std/fs/os/native.c" -o "$scratch/os.o"
"${CC:-cc}" -std=c11 -Wall -Wextra -Werror -pthread \
    "$here/native_staging.c" "$scratch/os.o" -o "$scratch/native_staging"
"$scratch/native_staging" "$scratch/root"
