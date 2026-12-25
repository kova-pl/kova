#!/usr/bin/env bash
# verify_cmd: bash -n scripts/verify_bootstrap.sh && python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && python3 -B scripts/check_arch_ratchet.py && python3 -B scripts/check_cpp_loc_guard.py && python3 -m unittest tests/tooling/test_ci_telemetry_rss_ratchet.py && git diff --check
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

raise_stack_headroom() {
    local hard_kib soft_kib target_kib=32768
    hard_kib="$(ulimit -Hs)" || return 0
    soft_kib="$(ulimit -Ss)" || return 0
    if [[ "$hard_kib" =~ ^[0-9]+$ ]] && (( hard_kib < target_kib )); then
        target_kib="$hard_kib"
    fi
    if [[ "$soft_kib" =~ ^[0-9]+$ ]] && (( soft_kib < target_kib )); then
        ulimit -Ss "$target_kib" 2>/dev/null || true
    fi
}

if [[ "${1:-}" == "--test-stack-headroom" ]]; then
    (
        ulimit -Ss 4096
        ulimit -Hs 8192
        raise_stack_headroom
        test "$(ulimit -Ss)" = 8192
    )
    exit 0
fi

if [[ "${1:-}" == "--test-publication-recovery" ]]; then
    exec python3 - "$ROOT_DIR" "$BASH" <<'PY'
import hashlib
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
    for name in ("extract_bootstrap_seed.sh", "verify_bootstrap.sh", "fetch_bootstrap_seeds.py"):
        shutil.copy2(Path(source_root) / "scripts" / name, scripts)

    seed = bootstrap / "stage1_seed.cbpir"
    bitcode = bootstrap / "stage1_seed.bc"
    manifest = bootstrap / "SEED_MANIFEST.txt"
    previous = root / "previous.cbpir"
    candidate = root / "candidate.cbpir"
    previous_bc = root / "previous.bc"
    previous_bc.write_bytes(b"previous bitcode\n")
    candidate_bc = root / "candidate.bc"
    candidate_bc.write_bytes(b"candidate bitcode\n")
    previous.write_bytes(b"previous seed\n")
    candidate.write_bytes(b"candidate seed\n")
    publish = [bash, "-c", 'source "$1"; shift; seed_publication "$@"',
               "publish", str(scripts / "extract_bootstrap_seed.sh"), str(bootstrap)]
    subprocess.run([*publish, str(previous), str(previous_bc), "0.0.0", "0" * 40],
                   check=True, stdout=subprocess.DEVNULL)
    previous_manifest = root / "previous-manifest.txt"
    shutil.copy2(manifest, previous_manifest)

    def check_rollback(extra_paths=()):
        if (seed.read_bytes() != previous.read_bytes() or bitcode.read_bytes() != previous_bc.read_bytes()
                or manifest.read_bytes() != previous_manifest.read_bytes()):
            raise SystemExit("expected the previous seed and manifest after rollback")
        if set(bootstrap.iterdir()) != {seed, bitcode, manifest, *extra_paths}:
            raise SystemExit("publication left temporary files behind")

    # Inject failures at the checksum and the active file replacements.
    (root / "sitecustomize.py").write_text("""\
import hashlib
import os
from pathlib import Path
import signal

fault = os.environ["KEEL_TEST_PUBLICATION_FAULT"]
replace = os.replace

def replace_with_fault(source, target):
    source, target = Path(source), Path(target)
    candidate = (target.name in ("stage1_seed.cbpir", "stage1_seed.bc", "SEED_MANIFEST.txt")
                 and source.name != ".seed-publication.restore")
    if candidate and source.parent != target.parent:
        raise OSError("candidate is outside the target directory")
    if candidate and target.name == "SEED_MANIFEST.txt" and fault == "rename":
        raise OSError("injected manifest replacement failure")
    replace(source, target)
    if candidate and target.name == "stage1_seed.bc" and fault in ("SIGTERM", "SIGKILL"):
        os.kill(os.getpid(), getattr(signal, fault))

def fail_checksum(data):
    raise OSError("injected checksum failure")

os.replace = replace_with_fault
if fault == "checksum":
    hashlib.sha256 = fail_checksum
""", encoding="utf-8")

    git = root / "git"
    git.write_text("#!/bin/sh\nexit 43\n", encoding="utf-8")
    git.chmod(0o700)
    test_path = f"{root}:{os.environ['PATH']}"
    failed_git = subprocess.run(
        [bash, "-c", 'source "$1"; shift; publish_bootstrap_seed "$@"',
         "publish", str(scripts / "extract_bootstrap_seed.sh"), str(root), str(candidate), str(candidate_bc), "0.1.0"],
        env={**os.environ, "PATH": test_path},
    )
    if failed_git.returncode != 43:
        raise SystemExit("expected Git lookup to fail before publication")
    check_rollback()

    def publish_candidate(fault=None, expected_status=0):
        env = os.environ.copy()
        if fault:
            env.update(PYTHONPATH=str(root), KEEL_TEST_PUBLICATION_FAULT=fault)
        result = subprocess.run([*publish, str(candidate), str(candidate_bc), "0.1.0", "1" * 40],
                                env=env, capture_output=True, text=True)
        if result.returncode != expected_status:
            raise SystemExit(f"unexpected publication status for {fault}: {result.stderr}")
        return result.stdout.strip()

    legacy_candidates = {bootstrap / f".{active.name}.tmp": active for active in (seed, bitcode, manifest)}
    for path, active in legacy_candidates.items():
        path.symlink_to(active)
    for fault in ("checksum", "rename"):
        publish_candidate(fault, 1)
        check_rollback(legacy_candidates)
        if any(not path.is_symlink() or os.readlink(path) != str(active)
               for path, active in legacy_candidates.items()):
            raise SystemExit("publication modified a pre-existing candidate symlink")
    for path in legacy_candidates:
        path.unlink()

    publish_candidate("SIGTERM", 128 + signal.SIGTERM)
    check_rollback()

    publish_candidate("SIGKILL", 128 + signal.SIGKILL)
    if (seed.read_bytes() != candidate.read_bytes() or bitcode.read_bytes() != candidate_bc.read_bytes()
            or manifest.read_bytes() != previous_manifest.read_bytes()):
        raise SystemExit("expected the candidate seed beside the previous manifest after SIGKILL")

    # Stop at CMake after checking the files it would read during the build.
    cmake = root / "cmake"
    cmake.write_text("""\
#!/bin/sh
set -eu
root=$(dirname "$0")
cmp "$root/previous.cbpir" "$root/bootstrap/stage1_seed.cbpir"
cmp "$root/previous.bc" "$root/bootstrap/stage1_seed.bc"
cmp "$root/previous-manifest.txt" "$root/bootstrap/SEED_MANIFEST.txt"
exit 42
""", encoding="utf-8")
    cmake.chmod(0o700)
    verification = subprocess.run([bash, str(scripts / "verify_bootstrap.sh"), str(build)],
                                  env={**os.environ, "PATH": test_path})
    if verification.returncode != 42:
        raise SystemExit("verification did not restore the previous seed generation before CMake")
    check_rollback()

    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    if publish_candidate() != digest or seed.read_bytes() != candidate.read_bytes():
        raise SystemExit("retry did not publish the candidate seed")
    fields = dict(line.split("=", 1) for line in manifest.read_text().splitlines())
    if (fields["cbpir_sha256"], fields["cbpir_bytes"], fields["base_commit"]) != (
        digest, str(candidate.stat().st_size), "1" * 40
    ):
        raise SystemExit("retry published incorrect seed metadata")
    if (bitcode.read_bytes() != candidate_bc.read_bytes() or
            fields["bitcode_sha256"] != hashlib.sha256(candidate_bc.read_bytes()).hexdigest()):
        raise SystemExit("retry published incorrect bitcode")
    if set(bootstrap.iterdir()) != {seed, bitcode, manifest}:
        raise SystemExit("successful publication left temporary files behind")
    print("Bootstrap publication verified with stale symlinks, metadata failures, failed rename, SIGTERM, and SIGKILL")
PY
fi

BUILD_DIR="$(cd "${1:-$ROOT_DIR/build}" && pwd -P)"
source "$ROOT_DIR/scripts/extract_bootstrap_seed.sh"

# Self-hosted compiler binaries embed a 32 MiB Mach-O stack (-stack_size 0x2000000)
# and raise RLIMIT_STACK at startup, so no manual ulimit -Ss wrapper is needed.

# Bash holds this lock across CMake and both self-builds.
exec 9>> "$BUILD_DIR/.verify-bootstrap.lock"
python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'

# Keep Stage-2 and Stage-3 at the same optimization level as the Stage-1 seed
# produced by CMake. Release/RelWithDebInfo seeds are built with --release.
OPT_FLAG="--release"
from_seed="ON"
prebuilt_compiler=""
if [[ -f "$BUILD_DIR/CMakeCache.txt" ]]; then
    build_type="$(sed -n 's/^CMAKE_BUILD_TYPE:STRING=//p' "$BUILD_DIR/CMakeCache.txt")"
    if [[ "$build_type" == "Debug" ]]; then
        OPT_FLAG="--opt=0"
    fi
    static_tc="$(sed -n 's/^KOVA_STATIC_TOOLCHAIN:BOOL=//p' "$BUILD_DIR/CMakeCache.txt")"
    obs_lite="$(sed -n 's/^KOVA_COMPILER_OBS_LITE:BOOL=//p' "$BUILD_DIR/CMakeCache.txt")"
    musl_root="$(sed -n 's/^KOVA_MUSL_SYSROOT:PATH=//p' "$BUILD_DIR/CMakeCache.txt")"
    cgu_count="$(sed -n 's/^KOVA_BOOTSTRAP_CGU_COUNT:STRING=//p' "$BUILD_DIR/CMakeCache.txt")"
    from_seed="$(sed -n 's/^KEEL_BOOTSTRAP_FROM_SEED:BOOL=//p' "$BUILD_DIR/CMakeCache.txt")"
    prebuilt_compiler="$(sed -n 's/^KEEL_PREBUILT_STAGE1_COMPILER:FILEPATH=//p' "$BUILD_DIR/CMakeCache.txt")"
    if [[ -z "$prebuilt_compiler" ]]; then
        prebuilt_compiler="$(sed -n 's/^KOVA_BOOTSTRAP:FILEPATH=//p' "$BUILD_DIR/CMakeCache.txt")"
    fi
fi
OPT_FLAG="${2:-$OPT_FLAG}"
cgu_count="${KEEL_CGU_COUNT:-${cgu_count:-4}}"
if [[ ! "$cgu_count" =~ ^(auto|[1-9]|[1-5][0-9]|6[0-4])$ ]]; then
    echo "KEEL_CGU_COUNT must be an integer from 1 to 64 or auto" >&2
    exit 1
fi

# Recover any pending seed publication before checking the seed manifest and bytes.
if [[ "${from_seed:-ON}" == "ON" && -z "$prebuilt_compiler" ]]; then
    seed_publication "$ROOT_DIR/bootstrap" -- python3 "$ROOT_DIR/scripts/fetch_bootstrap_seeds.py" --manifest "$ROOT_DIR/bootstrap/SEED_MANIFEST.txt"
else
    seed_publication "$ROOT_DIR/bootstrap"
fi

echo "[1/5] Build public kova (Stage-1)"
seed_publication "$ROOT_DIR/bootstrap" -- cmake --build "$BUILD_DIR" --target kova
if [[ "${obs_lite:-}" == "ON" && -f "$BUILD_DIR/self-hosted-bin/kova" ]]; then
    cmp "$BUILD_DIR/kova" "$BUILD_DIR/self-hosted-bin/kova"
else
    cmp "$BUILD_DIR/kova" "$BUILD_DIR/stage1-bin/kova"
fi

WORK_DIR="$(mktemp -d "$BUILD_DIR/bootstrap.XXXXXXXX")"
trap 'rm -rf -- "$WORK_DIR"' EXIT
export TMPDIR="$WORK_DIR"
export KEEL_BACKEND_RSP="$BUILD_DIR/keel_backend_libs.rsp"
export KEEL_SOURCE_ROOT="$ROOT_DIR" KOVA_STD_DIR="$ROOT_DIR/std" KEEL_STD_DIR="$ROOT_DIR/std"
cd "$WORK_DIR"

hello="$ROOT_DIR/examples/hello.kova"
source="compiler/kova_s1.kova"
if [[ "${static_tc:-}" == "ON" && -n "$musl_root" && -d "$musl_root/lib" ]]; then
    export KOVA_STATIC_TOOLCHAIN_SYSROOT="$musl_root/lib"
fi
export KEEL_CGU_COUNT="$cgu_count"
# Deeply nested expressions in an unoptimized compiler need the caller's
# stack. A single worker still emits and compares every requested CGU.
if [[ "$OPT_FLAG" == "--opt=0" || "${build_type:-}" == "Debug" ]]; then
    export KEEL_CGU_JOBS="${KEEL_CGU_JOBS:-1}"
fi

echo "[2/5] Functional check of public kova"
"$BUILD_DIR/kova" --version | grep -E '^kova [0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.+-]+)? \(stage1 self-hosted\)$'
"$BUILD_DIR/kova" check "$hello" --emit-sema-json | python3 -c '
import json, sys
snapshot = json.load(sys.stdin)
assert snapshot["schema_version"] == 1 and not snapshot["diagnostics"]
assert any(symbol["kind"] == "fn" and symbol["name"] == "main" for symbol in snapshot["symbols"])
'
test "$("$BUILD_DIR/kova" run "$hello")" = "Hello, World!"

# Mach-O signatures include the executable basename, and Debug maps record
# the absolute archive path. Link both stages through the same paths and leave
# the final archive at the linked path for the debugger.
link_output="$WORK_DIR/kova"
link_archive="$BUILD_DIR/stage3.a"
build_stage() {
    local compiler="$1" stage="$2"
    local report="$WORK_DIR/$stage.jsonl"
    (cd "$ROOT_DIR" && KOVA_KEEP_SELF_LINK_ARCHIVE=1 KEEL_CGU_CACHE=0 KEEL_FRONTEND_CACHE=0 \
        "$compiler" build "$source" \
        -o "$link_output" \
        --emit-cbpir="$WORK_DIR/bootstrap.cbpir" \
        --keep-obj="$link_archive" \
        "$OPT_FLAG" \
        --self-link --timings --format=json > "$report" 2>&1) || { tail -n 80 "$report"; return 1; }
    python3 - "$ROOT_DIR" "$WORK_DIR/bootstrap.cbpir" <<'PYTHON'
from pathlib import Path
import sys

root, artifact = (Path(value) for value in sys.argv[1:])
data = artifact.read_bytes()
needle = str(root).encode()
if needle in data:
    artifact.write_bytes(data.replace(needle, b"." * len(needle)))
PYTHON
    python3 - "$report" "$KEEL_CGU_COUNT" "$link_archive" <<'PYTHON'
import json
from pathlib import Path
import subprocess
import sys

report, requested, archive = sys.argv[1:]
records = [json.loads(line) for line in Path(report).read_text().splitlines() if line.startswith("{")]
timing_records = [record for record in records if "cgu_total" in record]
listing = subprocess.check_output(["ar", "t", archive], text=True).splitlines()
# Some ar implementations include the Mach-O archive symbol table in the listing.
symbol_tables = {"__.SYMDEF", "__.SYMDEF SORTED", "__.SYMDEF_64", "__.SYMDEF_64 SORTED"}
members = sum(name not in symbol_tables for name in listing)
if not 1 <= members:
    sys.exit("self-link archive contains no object members")
if timing_records:
    timings = timing_records[0]
    total = timings["cgu_total"]
    if members != max(1, total):
        sys.exit(f"requested {requested} CGUs, emitted {members} archive members (cgu_total={total})")
    print(f"CGUs: {members}, object cache hits: {timings['cgu_hits']}")
else:
    print(f"CGU timing record unavailable, archive members: {members}")
PYTHON
    mv -f -- "$WORK_DIR/bootstrap.cbpir" "$BUILD_DIR/$stage.cbpir"
    mv -f -- "$link_output" "$BUILD_DIR/kova-$stage"
}

echo "[3/5] public kova (Stage-1) -> kova-stage2"
build_stage "$BUILD_DIR/kova" stage2
mv -f -- "$link_archive" "$BUILD_DIR/stage2.a"

echo "[4/5] kova-stage2 -> kova-stage3"
build_stage "$BUILD_DIR/kova-stage2" stage3
test "$("$BUILD_DIR/kova-stage3" run "$hello")" = "Hello, World!"

echo "[5/5] Fixed-point SHA-256 and byte comparison"
if command -v sha256sum >/dev/null 2>&1; then
    SHA256_CMD=(sha256sum)
else
    SHA256_CMD=(shasum -a 256)
fi
"${SHA256_CMD[@]}" "$BUILD_DIR/stage2.cbpir" "$BUILD_DIR/stage3.cbpir" \
    "$BUILD_DIR/stage2.a" "$BUILD_DIR/stage3.a" "$BUILD_DIR/kova-stage2" "$BUILD_DIR/kova-stage3"
cmp "$BUILD_DIR/stage2.cbpir" "$BUILD_DIR/stage3.cbpir"
cmp "$BUILD_DIR/stage2.a" "$BUILD_DIR/stage3.a"
cmp "$BUILD_DIR/kova-stage2" "$BUILD_DIR/kova-stage3"
echo "Bootstrap fixed point verified: Stage-2 and Stage-3 CBPIR, object archives, and executables are byte-identical"
