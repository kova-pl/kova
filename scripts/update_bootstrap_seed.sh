#!/usr/bin/env bash
# scripts/update_bootstrap_seed.sh
# Rolling seed updater ("Bridge -> Roll Seed -> Clean-Room Blind Verify") for breaking
# bootstrap/KIR updates after Stage-0 retirement.
# Reminder per docs/design/stage0-retirement.md §2:
#   Any change requiring a bootstrap seed refresh is a BREAKING bootstrap change
#   and MUST bump the minor version (0.x.0 -> 0.(x+1).0).

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
BUILD_DIR="$(cd "${1:-$ROOT_DIR/build}" && pwd -P)"
source "$ROOT_DIR/scripts/extract_bootstrap_seed.sh"
seed_publication "$ROOT_DIR/bootstrap"

if [[ ! -f "$ROOT_DIR/bootstrap/stage1_seed.kir" ]]; then
    echo "error: missing $ROOT_DIR/bootstrap/stage1_seed.kir; run scripts/extract_bootstrap_seed.sh first." >&2
    exit 1
fi

echo "[1/4] Materializing current seed compiler via keelc-seed-boot..."
seed_publication "$ROOT_DIR/bootstrap" -- cmake --build "$BUILD_DIR" --target keelc-seed-boot
python3 "$ROOT_DIR/scripts/gen_backend_rsp.py" "$BUILD_DIR"

WORK_DIR="$(mktemp -d "$BUILD_DIR/update-seed.XXXXXXXX")"
trap 'rm -rf -- "$WORK_DIR"' EXIT
export TMPDIR="$WORK_DIR"

seed_publication "$ROOT_DIR/bootstrap" -- env KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$BUILD_DIR/keelc-seed-boot" "$ROOT_DIR/bootstrap/stage1_seed.kir" \
    "$WORK_DIR/keelc-prev-seed" --release

echo "[2/4] Compiling updated stage1/*.keel -> Stage-1 -> Stage-2 -> Stage-3..."
(cd "$ROOT_DIR" && KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$WORK_DIR/keelc-prev-seed" build "stage1/keelc_s1.keel" \
    -o "$WORK_DIR/keelc-s1" --release --self-link)
rm -f "$WORK_DIR/keelc-prev-seed"

# Match Mach-O link signatures and object paths across both stages.
link_output="$WORK_DIR/keelc"
link_object="$WORK_DIR/keelc.o"
(cd "$ROOT_DIR" && KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$WORK_DIR/keelc-s1" build "stage1/keelc_s1.keel" \
    -o "$link_output" \
    --emit-kir="$WORK_DIR/stage2.kir" \
    --keep-obj="$link_object" \
    --release --self-link)
mv -f -- "$link_output" "$WORK_DIR/keelc-s2"
mv -f -- "$link_object" "$WORK_DIR/stage2.o"
rm -f "$WORK_DIR/keelc-s1"

(cd "$ROOT_DIR" && KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$WORK_DIR/keelc-s2" build "stage1/keelc_s1.keel" \
    -o "$link_output" \
    --emit-kir="$WORK_DIR/stage3.kir" \
    --keep-obj="$link_object" \
    --release --self-link)
mv -f -- "$link_output" "$WORK_DIR/keelc-s3"
mv -f -- "$link_object" "$WORK_DIR/stage3.o"

cmp -s "$WORK_DIR/stage2.kir" "$WORK_DIR/stage3.kir" || {
    echo "error: Stage-2 and Stage-3 KIR outputs differ!" >&2
    exit 1
}
cmp -s "$WORK_DIR/stage2.o" "$WORK_DIR/stage3.o" || {
    echo "error: Stage-2 and Stage-3 object outputs differ!" >&2
    exit 1
}
cmp -s "$WORK_DIR/keelc-s2" "$WORK_DIR/keelc-s3" || {
    echo "error: Stage-2 and Stage-3 executables differ!" >&2
    exit 1
}
COMPILER_VER="$("$WORK_DIR/keelc-s2" --version | awk '{print $2}')"
rm -f "$WORK_DIR/keelc-s2" "$WORK_DIR/keelc-s3" "$WORK_DIR/stage3.kir" "$WORK_DIR/stage3.o" "$WORK_DIR/stage2.o"

echo "[3/4] Clean-room blind verification of candidate seed..."
KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$BUILD_DIR/keelc-seed-boot" "$WORK_DIR/stage2.kir" \
    "$WORK_DIR/keelc-candidate" --release

(cd "$ROOT_DIR" && KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$WORK_DIR/keelc-candidate" build "stage1/keelc_s1.keel" \
    -o "$WORK_DIR/keelc-candidate-rebuilt" \
    --emit-kir="$WORK_DIR/candidate_rebuilt.kir" \
    --release --self-link)
rm -f "$WORK_DIR/keelc-candidate"

cmp -s "$WORK_DIR/stage2.kir" "$WORK_DIR/candidate_rebuilt.kir"
test "$("$WORK_DIR/keelc-candidate-rebuilt" run "$ROOT_DIR/examples/hello.keel")" = "Hello, World!"
rm -f "$WORK_DIR/keelc-candidate-rebuilt" "$WORK_DIR/candidate_rebuilt.kir"

echo "[4/4] Publishing the verified seed and manifest..."
KIR_SHA="$(publish_bootstrap_seed "$ROOT_DIR" "$WORK_DIR/stage2.kir" "$COMPILER_VER")"
echo "Updated bootstrap/stage1_seed.kir (SHA-256: $KIR_SHA)."
echo "NOTE: Breaking bootstrap updates MUST increment the minor version (0.x.0) before release."
