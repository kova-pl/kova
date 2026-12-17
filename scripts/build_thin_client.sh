#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_BIN="${1:-${ROOT_DIR}/build/kova-thin}"
SRC_FILE="${ROOT_DIR}/runtime/native/kova_thin_client.c"

CC_BIN="${CC:-cc}"
mkdir -p "$(dirname "${OUT_BIN}")"

"${CC_BIN}" -std=c11 -O2 -Wall -Wextra -Werror -Wpedantic \
    "${SRC_FILE}" -o "${OUT_BIN}"

echo "Built ${OUT_BIN}"
