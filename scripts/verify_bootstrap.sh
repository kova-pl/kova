#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$(realpath "${1:-$ROOT_DIR/build}")"

cd "$ROOT_DIR"
python3 scripts/gen_backend_rsp.py "$BUILD_DIR"

LINK_ARGS=()
while IFS= read -r lib; do
    [ -n "$lib" ] && LINK_ARGS+=("--link-lib=$lib")
done < "$BUILD_DIR/keel_backend_libs.rsp"

echo "[1/5] Stage-0 (C++) -> Stage-1 (Pure Keel)"
"$BUILD_DIR/keelc" build stage1/keelc_s1.keel -o "$BUILD_DIR/keelc-stage1" "${LINK_ARGS[@]}"

echo "[2/5] Functional check: Stage-1 -> examples/hello.keel"
"$BUILD_DIR/keelc-stage1" build examples/hello.keel -o "$BUILD_DIR/.s1_hello"
OUT1="$("$BUILD_DIR/.s1_hello")"
[ "$OUT1" = "Hello, World!" ] || { echo "Unexpected Stage-1 hello output: $OUT1"; exit 1; }

echo "[3/5] Stage-1 -> Stage-2 (self-hosting)"
"$BUILD_DIR/keelc-stage1" build stage1/keelc_s1.keel \
    -o "$BUILD_DIR/keelc-stage2" \
    --emit-kir="$BUILD_DIR/stage2.kir" \
    --keep-obj="$BUILD_DIR/stage2.o" \
    --self-link

echo "[4/5] Stage-2 -> Stage-3 (fixed point)"
"$BUILD_DIR/keelc-stage2" build stage1/keelc_s1.keel \
    -o "$BUILD_DIR/keelc-stage3" \
    --emit-kir="$BUILD_DIR/stage3.kir" \
    --keep-obj="$BUILD_DIR/stage3.o" \
    --self-link

echo "[5/5] Fixed-Point SHA-256 Verification"
if command -v sha256sum >/dev/null 2>&1; then
    SHA256_CMD=(sha256sum)
else
    SHA256_CMD=(shasum -a 256)
fi
"${SHA256_CMD[@]}" "$BUILD_DIR/stage2.kir" "$BUILD_DIR/stage3.kir"
"${SHA256_CMD[@]}" "$BUILD_DIR/stage2.o" "$BUILD_DIR/stage3.o"
cmp "$BUILD_DIR/stage2.kir" "$BUILD_DIR/stage3.kir"
cmp "$BUILD_DIR/stage2.o" "$BUILD_DIR/stage3.o"

"$BUILD_DIR/keelc-stage3" build examples/hello.keel -o "$BUILD_DIR/.s3_hello"
OUT3="$("$BUILD_DIR/.s3_hello")"
[ "$OUT3" = "Hello, World!" ] || { echo "Unexpected Stage-3 hello output: $OUT3"; exit 1; }

rm -f "$BUILD_DIR/.s1_hello" "$BUILD_DIR/.s3_hello"
echo "Bootstrap fixed point verified: stage2.kir == stage3.kir and stage2.o == stage3.o!"
