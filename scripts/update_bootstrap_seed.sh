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

if [[ ! -f "$ROOT_DIR/bootstrap/stage1_seed.kir" ]]; then
    echo "error: missing $ROOT_DIR/bootstrap/stage1_seed.kir; run scripts/extract_bootstrap_seed.sh first." >&2
    exit 1
fi

echo "[1/4] Materializing current seed compiler via keelc-seed-boot..."
cmake --build "$BUILD_DIR" --target keelc-seed-boot
python3 "$ROOT_DIR/scripts/gen_backend_rsp.py" "$BUILD_DIR"

WORK_DIR="$(mktemp -d "$BUILD_DIR/update-seed.XXXXXXXX")"
trap 'rm -rf -- "$WORK_DIR"' EXIT
export TMPDIR="$WORK_DIR"

KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$BUILD_DIR/keelc-seed-boot" "$ROOT_DIR/bootstrap/stage1_seed.kir" \
    "$WORK_DIR/keelc-prev-seed" --release

echo "[2/4] Compiling updated stage1/*.keel -> Stage-1 -> Stage-2 -> Stage-3..."
(cd "$ROOT_DIR" && KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$WORK_DIR/keelc-prev-seed" build "stage1/keelc_s1.keel" \
    -o "$WORK_DIR/keelc-s1" --release --self-link)
rm -f "$WORK_DIR/keelc-prev-seed"

(cd "$ROOT_DIR" && KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$WORK_DIR/keelc-s1" build "stage1/keelc_s1.keel" \
    -o "$WORK_DIR/keelc-s2" \
    --emit-kir="$WORK_DIR/stage2.kir" \
    --keep-obj="$WORK_DIR/stage2.o" \
    --release --self-link)
rm -f "$WORK_DIR/keelc-s1"

(cd "$ROOT_DIR" && KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$WORK_DIR/keelc-s2" build "stage1/keelc_s1.keel" \
    -o "$WORK_DIR/keelc-s3" \
    --emit-kir="$WORK_DIR/stage3.kir" \
    --keep-obj="$WORK_DIR/stage3.o" \
    --release --self-link)

cmp -s "$WORK_DIR/stage2.kir" "$WORK_DIR/stage3.kir" || {
    echo "error: Stage-2 and Stage-3 KIR outputs differ!" >&2
    exit 1
}
cmp -s "$WORK_DIR/stage2.o" "$WORK_DIR/stage3.o" || {
    echo "error: Stage-2 and Stage-3 object outputs differ!" >&2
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

sha256_file() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

echo "[4/4] Atomically updating bootstrap/stage1_seed.kir and SEED_MANIFEST.txt..."
cp -f "$WORK_DIR/stage2.kir" "$ROOT_DIR/bootstrap/stage1_seed.kir"
KIR_SHA="$(sha256_file "$ROOT_DIR/bootstrap/stage1_seed.kir")"
KIR_BYTES="$(wc -c < "$ROOT_DIR/bootstrap/stage1_seed.kir" | tr -d '[:space:]')"
BASE_COMMIT="$(git -C "$ROOT_DIR" rev-parse HEAD)"

cat > "$ROOT_DIR/bootstrap/SEED_MANIFEST.txt" <<EOF
seed_file=stage1_seed.kir
seed_format=kir-v1
compiler_version=${COMPILER_VER}
base_commit=${BASE_COMMIT}
stage1_entry=stage1/keelc_s1.keel
seed_bytes=${KIR_BYTES}
seed_sha256=${KIR_SHA}
llvm_major=23
EOF

echo "Updated bootstrap/stage1_seed.kir (SHA-256: $KIR_SHA)."
echo "NOTE: Breaking bootstrap updates MUST increment the minor version (0.x.0) before release."
