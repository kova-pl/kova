#!/usr/bin/env bash
set -euo pipefail

root="$(git rev-parse --show-toplevel)"
cd "$root"

if [[ -n "${KEELC:-}" ]]; then
  compiler="$KEELC"
elif [[ -x "$root/build/keelc" ]]; then
  compiler="$root/build/keelc"
elif command -v keelc >/dev/null 2>&1; then
  compiler="$(command -v keelc)"
else
  echo "error: keelc not found; set KEELC or build $root/build/keelc" >&2
  exit 1
fi

build_dir="$(mktemp -d "${TMPDIR:-/tmp}/dwu-w1-007.XXXXXX")"
cleanup() {
  rm -rf -- "$build_dir"
}
trap cleanup EXIT

tests=(
  header_test
  pax_test
  reader_test
  writer_test
  rejection_test
)

for name in "${tests[@]}"; do
  source="tests/dwu/007/${name}.keel"
  binary="${build_dir}/${name}"
  echo "==> ${source}"
  "$compiler" build "$source" -o "$binary"
  "$binary"
done

echo "dwu w1-007 acceptance PASS"
