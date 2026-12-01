#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ "${1:-}" == "--test-publication-recovery" ]]; then
    exec python3 - "$ROOT_DIR" "$BASH" <<'PY'
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

source_root, bash = sys.argv[1:]
with TemporaryDirectory(prefix="keel-seed-recovery-") as temp:
    root = Path(temp).resolve()
    scripts = root / "scripts"
    bootstrap = root / "bootstrap"
    build = root / "build"
    for directory in (scripts, bootstrap, build):
        directory.mkdir()
    for name in ("extract_bootstrap_seed.sh", "verify_bootstrap.sh"):
        shutil.copy2(Path(source_root) / "scripts" / name, scripts)

    seed = bootstrap / "stage1_seed.kir"
    manifest = bootstrap / "SEED_MANIFEST.txt"
    previous = root / "previous.kir"
    candidate = root / "candidate.kir"
    previous.write_bytes(b"previous seed\n")
    candidate.write_bytes(b"candidate seed\n")
    publish = [bash, "-c", 'source "$1"; shift; seed_publication "$@"',
               "publish", str(scripts / "extract_bootstrap_seed.sh"), str(bootstrap)]
    subprocess.run([*publish, str(previous), "0.0.0", "0" * 40],
                   check=True, stdout=subprocess.DEVNULL)
    previous_manifest = root / "previous-manifest.txt"
    shutil.copy2(manifest, previous_manifest)

    # Interrupt the actual publisher immediately after its first active rename.
    (root / "sitecustomize.py").write_text("""\
import os
from pathlib import Path
import signal

replace = os.replace

def replace_then_kill(source, target):
    replace(source, target)
    if Path(source).parts[-2:] == (".seed-publication", "stage1_seed.kir"):
        os.kill(os.getpid(), signal.SIGKILL)

os.replace = replace_then_kill
""", encoding="utf-8")
    interrupted = subprocess.run([*publish, str(candidate), "0.1.0", "1" * 40],
                                 env={**os.environ, "PYTHONPATH": str(root)},
                                 capture_output=True, text=True)
    if interrupted.returncode != 128 + signal.SIGKILL:
        raise SystemExit(f"expected SIGKILL during publication: {interrupted.stderr}")
    if seed.read_bytes() != candidate.read_bytes() or manifest.read_bytes() != previous_manifest.read_bytes():
        raise SystemExit("expected the candidate seed beside the previous manifest after SIGKILL")

    # Stop at CMake after checking the files it would read during the build.
    cmake = root / "cmake"
    cmake.write_text("""\
#!/bin/sh
set -eu
root=$(dirname "$0")
cmp "$root/previous.kir" "$root/bootstrap/stage1_seed.kir"
cmp "$root/previous-manifest.txt" "$root/bootstrap/SEED_MANIFEST.txt"
test ! -e "$root/bootstrap/.seed-publication"
test ! -e "$root/bootstrap/.seed-publication.tmp"
exit 42
""", encoding="utf-8")
    cmake.chmod(0o700)
    verification = subprocess.run([bash, str(scripts / "verify_bootstrap.sh"), str(build)],
                                  env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}"})
    if verification.returncode != 42:
        raise SystemExit("verification did not restore the previous seed pair before CMake")
    print("Bootstrap publication recovery verified after SIGKILL between replacements")
PY
fi

BUILD_DIR="$(cd "${1:-$ROOT_DIR/build}" && pwd -P)"
source "$ROOT_DIR/scripts/extract_bootstrap_seed.sh"

# Bash holds this lock across CMake and both self-builds.
exec 9>> "$BUILD_DIR/.verify-bootstrap.lock"
python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'

echo "[1/5] Build public keelc (Stage-1)"
seed_publication "$ROOT_DIR/bootstrap" -- cmake --build "$BUILD_DIR" --target keelc
cmp "$BUILD_DIR/keelc" "$BUILD_DIR/keelc-stage1"

WORK_DIR="$(mktemp -d "$BUILD_DIR/bootstrap.XXXXXXXX")"
trap 'rm -rf -- "$WORK_DIR"' EXIT
export TMPDIR="$WORK_DIR"
export KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp"
cd "$WORK_DIR"

hello="$ROOT_DIR/examples/hello.keel"
source="stage1/keelc_s1.keel"

# Keep Stage-2 and Stage-3 at the same optimization level as the Stage-1 seed
# produced by CMake. Release/RelWithDebInfo seeds are built with --release.
OPT_FLAG="--release"
if [[ -f "$BUILD_DIR/CMakeCache.txt" ]]; then
    build_type="$(sed -n 's/^CMAKE_BUILD_TYPE:STRING=//p' "$BUILD_DIR/CMakeCache.txt")"
    if [[ "$build_type" == "Debug" ]]; then
        OPT_FLAG="--opt=0"
    fi
fi

echo "[2/5] Functional check of public keelc"
"$BUILD_DIR/keelc" --version | grep -E '^keelc [0-9]+\.[0-9]+\.[0-9]+ \(stage1 self-hosted\)$'
"$BUILD_DIR/keelc" check "$hello" --emit-sema-json | python3 -c '
import json, sys
snapshot = json.load(sys.stdin)
assert snapshot["schema_version"] == 1 and not snapshot["diagnostics"]
assert any(symbol["kind"] == "fn" and symbol["name"] == "main" for symbol in snapshot["symbols"])
'
test "$("$BUILD_DIR/keelc" run "$hello")" = "Hello, World!"

echo "[3/5] public keelc (Stage-1) -> keelc-stage2"
# Mach-O signatures include the executable basename, and Debug maps record
# the absolute object path. Reuse both paths and keep the final object so
# the debug maps can resolve it after verification.
link_output="$WORK_DIR/keelc"
link_object="$BUILD_DIR/stage3.o"
(cd "$ROOT_DIR" && "$BUILD_DIR/keelc" build "$source" \
    -o "$link_output" \
    --emit-kir="$BUILD_DIR/stage2.kir" \
    --keep-obj="$link_object" \
    "$OPT_FLAG" \
    --self-link)
mv -f -- "$link_output" "$BUILD_DIR/keelc-stage2"
mv -f -- "$link_object" "$BUILD_DIR/stage2.o"

echo "[4/5] keelc-stage2 -> keelc-stage3"
(cd "$ROOT_DIR" && "$BUILD_DIR/keelc-stage2" build "$source" \
    -o "$link_output" \
    --emit-kir="$BUILD_DIR/stage3.kir" \
    --keep-obj="$link_object" \
    "$OPT_FLAG" \
    --self-link)
mv -f -- "$link_output" "$BUILD_DIR/keelc-stage3"
test "$("$BUILD_DIR/keelc-stage3" run "$hello")" = "Hello, World!"

echo "[5/5] Fixed-point SHA-256 and byte comparison"
if command -v sha256sum >/dev/null 2>&1; then
    SHA256_CMD=(sha256sum)
else
    SHA256_CMD=(shasum -a 256)
fi
"${SHA256_CMD[@]}" "$BUILD_DIR/stage2.kir" "$BUILD_DIR/stage3.kir" \
    "$BUILD_DIR/stage2.o" "$BUILD_DIR/stage3.o" "$BUILD_DIR/keelc-stage2" "$BUILD_DIR/keelc-stage3"
cmp "$BUILD_DIR/stage2.kir" "$BUILD_DIR/stage3.kir"
cmp "$BUILD_DIR/stage2.o" "$BUILD_DIR/stage3.o"
cmp "$BUILD_DIR/keelc-stage2" "$BUILD_DIR/keelc-stage3"
echo "Bootstrap fixed point verified: Stage-2 and Stage-3 KIR, objects, and executables are byte-identical"
