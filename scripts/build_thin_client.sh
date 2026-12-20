#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_BIN="${1:-${ROOT_DIR}/build/kova-thin}"
SRC_FILE="${ROOT_DIR}/runtime/native/kova_thin_client.c"
KOVA_THIN_SOURCE="${ROOT_DIR}/runtime/thin/client.kova"

CC_BIN="${CC:-cc}"
UNAME_S="$(uname -s 2>/dev/null || echo unknown)"
LINK_ARGS=()
case "${UNAME_S}" in
    MINGW*|MSYS*|CYGWIN*)
        case "${OUT_BIN}" in
            *.exe|*.EXE) ;;
            *) OUT_BIN="${OUT_BIN}.exe" ;;
        esac
        LINK_ARGS+=(-lws2_32)
        ;;
esac

mkdir -p "$(dirname "${OUT_BIN}")"

if [[ -n "${KOVA_BIN:-}" && -x "${KOVA_BIN}" ]]; then
    "${KOVA_BIN}" check "${KOVA_THIN_SOURCE}"
fi

"${CC_BIN}" -std=c11 -O2 -Wall -Wextra -Werror -Wpedantic \
    "${SRC_FILE}" -o "${OUT_BIN}" ${LINK_ARGS[@]+"${LINK_ARGS[@]}"}

echo "Built ${OUT_BIN}"
