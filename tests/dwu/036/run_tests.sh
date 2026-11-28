#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"

if [[ -n "${KEELC:-}" && -x "${KEELC}" ]]; then
    COMPILER="${KEELC}"
elif [[ -x "${ROOT}/build/keelc" ]]; then
    COMPILER="${ROOT}/build/keelc"
elif [[ -x "/Users/jihuayu/code/keel/build/keelc" ]]; then
    COMPILER="/Users/jihuayu/code/keel/build/keelc"
elif command -v keelc >/dev/null 2>&1; then
    COMPILER="$(command -v keelc)"
else
    echo "error: keelc not found (set KEELC or build ${ROOT}/build/keelc)" >&2
    exit 127
fi

TMP="$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-036.XXXXXX")"
cleanup() {
    cmake -E rm -r "${TMP}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

export TMPDIR="${TMP}/tmp"
mkdir -p "${TMPDIR}"

echo "== building zstd_stream tests =="
"${COMPILER}" build "${ROOT}/tests/dwu/036/zstd_stream_tests.keel" \
    -o "${TMP}/zstd_stream_tests"
"${COMPILER}" build "${ROOT}/tests/dwu/036/interop_tool.keel" \
    -o "${TMP}/interop_tool"

echo "== deterministic vectors and state-machine tests =="
(
    cd "${ROOT}"
    "${TMP}/zstd_stream_tests"
)

if command -v zstd >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then
    echo "== zstd CLI interoperability =="
    WORK="${TMP}/cli"
    mkdir -p "${WORK}"
    python3 - "${WORK}" <<'PY'
import pathlib
import random
import sys

root = pathlib.Path(sys.argv[1])
(root / "small.bin").write_bytes(
    (b"hello hello hello hello\n" * 256) + (b"prime-sized-chunk-" * 31)
)

rng = random.Random(20261129)
(root / "large_raw.bin").write_bytes(bytes(rng.randrange(256) for _ in range(400000)))

parts = []
for index in range(24000):
    if index % 3 == 0:
        parts.append(b'{"id":' + str(index).encode() + b',"name":"widget","tags":["alpha","beta"]}\n')
    elif index % 3 == 1:
        parts.append((b"The quick brown fox jumps over the lazy dog. " * 2) + str(index).encode() + b"\n")
    else:
        parts.append(b"run-length-" + bytes([65 + index % 4]) * (index % 23 + 1) + b"\n")
(root / "large_text.bin").write_bytes(b"".join(parts)[:300000])
(root / "runs.bin").write_bytes(b"A" * 200000)
PY

    zstd -q -c "${WORK}/small.bin" > "${WORK}/small.check.zst"
    zstd -q -c --no-check "${WORK}/small.bin" > "${WORK}/small.zst"
    zstd -q -c "${WORK}/large_raw.bin" > "${WORK}/large_raw.check.zst"
    zstd -q -c --no-check -19 "${WORK}/large_text.bin" > "${WORK}/large_text.zst"
    zstd -q -c -15 "${WORK}/runs.bin" > "${WORK}/runs.check.zst"

    (
        cd "${WORK}"
        "${TMP}/interop_tool" decode small.check.zst small.bin
        "${TMP}/interop_tool" decode small.zst small.bin
        "${TMP}/interop_tool" decode large_raw.check.zst large_raw.bin
        "${TMP}/interop_tool" decode large_text.zst large_text.bin
        "${TMP}/interop_tool" decode runs.check.zst runs.bin
    )

    cat "${WORK}/small.check.zst" "${WORK}/large_text.zst" > "${WORK}/concat.zst"
    cat "${WORK}/small.bin" "${WORK}/large_text.bin" > "${WORK}/concat.bin"
    (
        cd "${WORK}"
        "${TMP}/interop_tool" decode-concat concat.zst concat.bin
    )

    (
        cd "${WORK}"
        "${TMP}/interop_tool" encode large_text.bin keel_text.zst
        "${TMP}/interop_tool" encode runs.bin keel_runs.zst
    )
    zstd -q -d -c "${WORK}/keel_text.zst" > "${WORK}/keel_text.bin"
    zstd -q -d -c "${WORK}/keel_runs.zst" > "${WORK}/keel_runs.bin"
    cmp -s "${WORK}/large_text.bin" "${WORK}/keel_text.bin"
    cmp -s "${WORK}/runs.bin" "${WORK}/keel_runs.bin"
else
    echo "== zstd CLI interoperability skipped (zstd or python3 missing) =="
fi

echo "dwu w3-036 zstd_stream PASS"
