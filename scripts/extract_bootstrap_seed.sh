#!/usr/bin/env bash
# scripts/extract_bootstrap_seed.sh
# Extracts bootstrap/stage1_seed.kir from a verified Stage-2 == Stage-3 fixed point,
# and publishes it with its manifest after isolated Stage-0-free validation.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
BUILD_DIR="$(cd "${1:-$ROOT_DIR/build}" && pwd -P)"
SKIP_BLIND_CMAKE="${KEEL_SKIP_BLIND_CMAKE:-0}"

echo "[1/5] Running full Stage-0 -> Stage-1 -> Stage-2 == Stage-3 fixed-point gate..."
bash "$ROOT_DIR/scripts/verify_bootstrap.sh" "$BUILD_DIR"

if [[ ! -f "$BUILD_DIR/stage2.kir" || ! -f "$BUILD_DIR/stage2.o" ]]; then
    echo "error: expected $BUILD_DIR/stage2.kir and $BUILD_DIR/stage2.o from verify_bootstrap.sh" >&2
    exit 1
fi

sha256_file() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

echo "[2/5] Staging and checking the deterministic KIR bootstrap seed..."
WORK_DIR="$(mktemp -d "$BUILD_DIR/seed-blind.XXXXXXXX")"
trap 'rm -rf -- "$WORK_DIR"' EXIT
STAGED_KIR="$WORK_DIR/stage1_seed.kir"
STAGED_MANIFEST="$WORK_DIR/SEED_MANIFEST.txt"
cp "$BUILD_DIR/stage2.kir" "$STAGED_KIR"

# Reclaim large Stage-2 / Stage-3 binaries once stage2.kir is captured.
rm -f "$BUILD_DIR/keelc-stage2" "$BUILD_DIR/keelc-stage3" "$BUILD_DIR/stage3.kir" "$BUILD_DIR/stage3.o"

# Guard against host checkout paths leaking into the committed seed.
if grep -Fq "$ROOT_DIR" "$STAGED_KIR"; then
    echo "error: bootstrap/stage1_seed.kir unexpectedly contains host checkout path $ROOT_DIR" >&2
    exit 1
else
    test "$?" -eq 1
fi

KIR_SHA="$(sha256_file "$STAGED_KIR")"
KIR_BYTES="$(wc -c < "$STAGED_KIR" | tr -d '[:space:]')"
VERSION_LINE="$("$BUILD_DIR/keelc" --version)"
COMPILER_VER="$(printf '%s\n' "$VERSION_LINE" | awk '{print $2}')"
BASE_COMMIT="$(git -C "$ROOT_DIR" rev-parse HEAD)"

echo "[3/5] Staging the seed manifest..."
cat > "$STAGED_MANIFEST" <<EOF
seed_file=stage1_seed.kir
seed_format=kir-v1
compiler_version=${COMPILER_VER}
base_commit=${BASE_COMMIT}
stage1_entry=stage1/keelc_s1.keel
seed_bytes=${KIR_BYTES}
seed_sha256=${KIR_SHA}
llvm_major=23
EOF

echo "[4/5] Direct Stage-0-free blind materialization via keelc-seed-boot..."
export TMPDIR="$WORK_DIR"

cmake --build "$BUILD_DIR" --target keelc-seed-boot

KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$BUILD_DIR/keelc-seed-boot" "$STAGED_KIR" \
    "$WORK_DIR/keelc-from-seed" --release

(cd "$ROOT_DIR" && KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp" \
    "$WORK_DIR/keelc-from-seed" build "stage1/keelc_s1.keel" \
    -o "$WORK_DIR/keelc-rebuilt" \
    --emit-kir="$WORK_DIR/rebuilt.kir" \
    --release \
    --self-link)
rm -f "$WORK_DIR/keelc-from-seed"

cmp -s "$STAGED_KIR" "$WORK_DIR/rebuilt.kir" || {
    echo "error: clean-room rebuild from stage1_seed.kir did not reproduce byte-identical KIR!" >&2
    exit 1
}
test "$("$WORK_DIR/keelc-rebuilt" run "$ROOT_DIR/examples/hello.keel")" = "Hello, World!"
rm -f "$WORK_DIR/keelc-rebuilt" "$WORK_DIR/rebuilt.kir"

if [[ "$SKIP_BLIND_CMAKE" == "1" ]]; then
    echo "[5/5] Skipped secondary CMake configure check (KEEL_SKIP_BLIND_CMAKE=1)."
else
    echo "[5/5] Verifying CMake -DKEEL_BOOTSTRAP_FROM_SEED=ON builds without keelc-bootstrap..."
    BLIND_BUILD="$WORK_DIR/cmake-seed-build"
    CXX_BIN="$(sed -n 's/^CMAKE_CXX_COMPILER:FILEPATH=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
    CC_BIN="$(sed -n 's/^CMAKE_C_COMPILER:FILEPATH=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
    CXX_BIN="${CXX_BIN:-${CXX:-c++}}"
    CC_BIN="${CC_BIN:-${CC:-cc}}"
    CMAKE_GEN="$(sed -n 's/^CMAKE_GENERATOR:INTERNAL=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
    LLVM_DIR_CFG="$(sed -n 's/^LLVM_DIR:PATH=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
    LLD_DIR_CFG="$(sed -n 's/^LLD_DIR:PATH=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
    C_FLAGS_CFG="$(sed -n 's/^CMAKE_C_FLAGS:STRING=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
    CXX_FLAGS_CFG="$(sed -n 's/^CMAKE_CXX_FLAGS:STRING=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
    EXE_LDFLAGS="$(sed -n 's/^CMAKE_EXE_LINKER_FLAGS:STRING=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
    LLVM_TARGETS_CFG="$(sed -n 's/^KEEL_LLVM_TARGETS:STRING=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
    LLVM_DYLIB_CFG="$(sed -n 's/^KEEL_LINK_LLVM_DYLIB:BOOL=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
    EXTRA_CMAKE_ARGS=()
    [[ -z "$CMAKE_GEN" ]] || EXTRA_CMAKE_ARGS+=(-G "$CMAKE_GEN")
    [[ -z "$LLVM_DIR_CFG" ]] || EXTRA_CMAKE_ARGS+=("-DLLVM_DIR=$LLVM_DIR_CFG")
    [[ -z "$LLD_DIR_CFG" ]] || EXTRA_CMAKE_ARGS+=("-DLLD_DIR=$LLD_DIR_CFG")
    [[ -z "$C_FLAGS_CFG" ]] || EXTRA_CMAKE_ARGS+=("-DCMAKE_C_FLAGS=$C_FLAGS_CFG")
    [[ -z "$CXX_FLAGS_CFG" ]] || EXTRA_CMAKE_ARGS+=("-DCMAKE_CXX_FLAGS=$CXX_FLAGS_CFG")
    [[ -z "$EXE_LDFLAGS" ]] || EXTRA_CMAKE_ARGS+=("-DCMAKE_EXE_LINKER_FLAGS=$EXE_LDFLAGS")
    [[ -z "$LLVM_TARGETS_CFG" ]] || EXTRA_CMAKE_ARGS+=("-DKEEL_LLVM_TARGETS=$LLVM_TARGETS_CFG")
    [[ -z "$LLVM_DYLIB_CFG" ]] || EXTRA_CMAKE_ARGS+=("-DKEEL_LINK_LLVM_DYLIB=$LLVM_DYLIB_CFG")

    CC="$CC_BIN" CXX="$CXX_BIN" cmake -S "$ROOT_DIR" -B "$BLIND_BUILD" \
        "${EXTRA_CMAKE_ARGS[@]}" \
        -DCMAKE_BUILD_TYPE=Release \
        -DKEEL_BOOTSTRAP_FROM_SEED=ON \
        -DKEEL_LEGACY_STAGE0=OFF \
        -DKEEL_BOOTSTRAP_SEED="$STAGED_KIR"
    cmake --build "$BLIND_BUILD" --target keelc
    if [[ -e "$BLIND_BUILD/keelc-bootstrap" || -e "$BLIND_BUILD/keelc-bootstrap.exe" ]]; then
        echo "error: keelc-bootstrap should NOT be built when KEEL_BOOTSTRAP_FROM_SEED=ON!" >&2
        exit 1
    fi
    "$BLIND_BUILD/keelc" --version | grep -Fq "(stage1 self-hosted)"
    test "$("$BLIND_BUILD/keelc" run "$ROOT_DIR/examples/hello.keel")" = "Hello, World!"
fi

# Serialize publishers and keep replacement files and backups on the same
# filesystem as the active pair. Each rename leaves a complete file visible.
python3 - "$ROOT_DIR/bootstrap" "$STAGED_KIR" "$STAGED_MANIFEST" <<'PY'
import os
from pathlib import Path
import shutil
import sys

bootstrap, *staged = map(Path, sys.argv[1:])
publication = bootstrap / ".seed-publication"
publication.mkdir(mode=0o700)
published = []
keep_backups = False
try:
    for candidate in staged:
        active = bootstrap / candidate.name
        if os.path.lexists(active):
            shutil.copy2(active, publication / (candidate.name + ".previous"), follow_symlinks=False)
        shutil.copy2(candidate, publication / candidate.name)
    for candidate in staged:
        active = bootstrap / candidate.name
        os.replace(publication / candidate.name, active)
        published.append(active)
except BaseException:
    for active in reversed(published):
        backup = publication / (active.name + ".previous")
        try:
            if os.path.lexists(backup):
                os.replace(backup, active)
            else:
                active.unlink()
        except OSError as error:
            keep_backups = True
            print(f"error: could not restore {active}: {error}; recovery files are in {publication}",
                  file=sys.stderr)
    raise
finally:
    if not keep_backups:
        shutil.rmtree(publication)
PY

echo "Bootstrap seed extracted and blind-verified: $ROOT_DIR/bootstrap/stage1_seed.kir (SHA-256: $KIR_SHA)"
