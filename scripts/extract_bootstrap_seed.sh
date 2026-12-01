#!/usr/bin/env bash
# scripts/extract_bootstrap_seed.sh
# Extracts bootstrap/stage1_seed.kir from a verified Stage-2 == Stage-3 fixed point,
# and publishes it with its manifest after isolated Stage-0-free validation.

# Recover any interrupted publication before using the active seed. A command
# after -- runs with the publication lock held.
seed_publication() {
    python3 - "$@" <<'PY'
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import signal
import sys

bootstrap = Path(sys.argv[1])
staging = bootstrap / ".seed-publication.tmp"
journal = bootstrap / ".seed-publication"
seed_name = "stage1_seed.kir"
manifest_name = "SEED_MANIFEST.txt"
names = (seed_name, manifest_name)


def recover():
    if journal.exists():
        previous = journal / "previous"
        if not previous.is_dir():
            raise OSError(f"older publication backups in {journal}; restore the saved files before retrying")
        for name in reversed(names):
            if (journal / name).exists():
                continue  # This candidate was never installed.
            backup = previous / name
            active = bootstrap / name
            if os.path.lexists(backup):
                restore = journal / "restore"
                restore.unlink(missing_ok=True)
                shutil.copy2(backup, restore, follow_symlinks=False)
                os.replace(restore, active)
            else:
                active.unlink(missing_ok=True)
        os.replace(journal, staging)
    if staging.exists():
        shutil.rmtree(staging)


def interrupt(signum, _frame):
    raise SystemExit(128 + signum)


for signum in (signal.SIGHUP, signal.SIGTERM):
    signal.signal(signum, interrupt)

# Lock the directory inode across recovery and publication. Unlocked readers
# can see the interval between renames. The journal supports rollback.
lock = os.open(bootstrap, os.O_RDONLY)
try:
    fcntl.flock(lock, fcntl.LOCK_EX)
    recover()
    if sys.argv[2:3] == ["--"]:
        os.set_inheritable(lock, True)
        os.execvp(sys.argv[3], sys.argv[3:])
    if len(sys.argv) > 2:
        source, version, commit = sys.argv[2:]
        try:
            staging.mkdir(mode=0o700)
            previous = staging / "previous"
            previous.mkdir()
            for name in names:
                active = bootstrap / name
                if os.path.lexists(active):
                    shutil.copy2(active, previous / name, follow_symlinks=False)

            candidate = staging / seed_name
            shutil.copy2(source, candidate)
            data = candidate.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            (staging / manifest_name).write_text(
                f"seed_file={seed_name}\n"
                "seed_format=kir-v1\n"
                f"compiler_version={version}\n"
                f"base_commit={commit}\n"
                "stage1_entry=stage1/keelc_s1.keel\n"
                f"seed_bytes={len(data)}\n"
                f"seed_sha256={digest}\n"
                "llvm_major=23\n",
                encoding="utf-8",
            )
            # Mark the backups complete before the first active replacement.
            os.replace(staging, journal)
            for name in names:
                os.replace(journal / name, bootstrap / name)
            # Mark publication complete before deleting any backups.
            os.replace(journal, staging)
        except BaseException:
            recover()
            raise
        try:
            shutil.rmtree(staging)
        except OSError as error:
            print(f"warning: seed published, but cleanup of {staging} failed: {error}",
                  file=sys.stderr)
        print(digest)
except OSError as error:
    print(f"error: seed publication failed: {error}", file=sys.stderr)
    if journal.is_dir():
        print(f"error: publication backups retained in {journal}", file=sys.stderr)
    sys.exit(1)
finally:
    os.close(lock)
PY
}

if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
    return
fi

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
BUILD_DIR="$(cd "${1:-$ROOT_DIR/build}" && pwd -P)"
SKIP_BLIND_CMAKE="${KEEL_SKIP_BLIND_CMAKE:-0}"
seed_publication "$ROOT_DIR/bootstrap"

echo "[1/5] Verifying the Stage-1 -> Stage-2 == Stage-3 fixed point..."
bash "$ROOT_DIR/scripts/verify_bootstrap.sh" "$BUILD_DIR"

if [[ ! -f "$BUILD_DIR/stage2.kir" || ! -f "$BUILD_DIR/stage2.o" ]]; then
    echo "error: expected $BUILD_DIR/stage2.kir and $BUILD_DIR/stage2.o from verify_bootstrap.sh" >&2
    exit 1
fi

echo "[2/5] Staging and checking the deterministic KIR bootstrap seed..."
WORK_DIR="$(mktemp -d "$BUILD_DIR/seed-blind.XXXXXXXX")"
trap 'rm -rf -- "$WORK_DIR"' EXIT
STAGED_KIR="$WORK_DIR/stage1_seed.kir"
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

echo "[3/5] Direct Stage-0-free blind materialization via keelc-seed-boot..."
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
    echo "[4/5] Skipped secondary CMake configure check (KEEL_SKIP_BLIND_CMAKE=1)."
else
    echo "[4/5] Verifying CMake -DKEEL_BOOTSTRAP_FROM_SEED=ON builds without keelc-bootstrap..."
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

echo "[5/5] Publishing the verified seed and manifest..."
COMPILER_VER="$("$BUILD_DIR/keelc" --version | awk '{print $2}')"
BASE_COMMIT="$(git -C "$ROOT_DIR" rev-parse HEAD)"
KIR_SHA="$(seed_publication "$ROOT_DIR/bootstrap" "$STAGED_KIR" "$COMPILER_VER" "$BASE_COMMIT")"
echo "Bootstrap seed extracted and blind-verified: $ROOT_DIR/bootstrap/stage1_seed.kir (SHA-256: $KIR_SHA)"
