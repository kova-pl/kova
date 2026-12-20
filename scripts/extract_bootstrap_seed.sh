#!/usr/bin/env bash
# scripts/extract_bootstrap_seed.sh
# Publishes portable LLVM bitcode, its matching CBPIR, and the seed manifest
# after an isolated Stage-2 == Stage-3 fixed-point check.

# Recover any interrupted publication before using the active seed. A command
# after -- runs with the publication lock held.
seed_publication() {
    python3 - "$@" <<'PY'
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import tempfile

bootstrap = Path(sys.argv[1])
staging = bootstrap / ".seed-publication.tmp"
journal = bootstrap / ".seed-publication"
seed_name = "stage1_seed.cbpir"
bitcode_name = "stage1_seed.bc"
manifest_name = "SEED_MANIFEST.txt"
names = (seed_name, bitcode_name, manifest_name)
restore = bootstrap / ".seed-publication.restore"
prepared_prefix = "candidates-"


def candidate_path(prepared, name):
    return bootstrap / f".{name}.{prepared.name}.tmp"


def candidate_is_staged(prepared, name):
    try:
        return os.path.samestat(
            (prepared / name).lstat(), candidate_path(prepared, name).lstat()
        )
    except FileNotFoundError:
        return False


def recover():
    if journal.exists():
        previous = journal / "previous"
        if not previous.is_dir():
            raise OSError(f"older publication backups in {journal}; restore the saved files before retrying")
        prepared = next(journal.glob(f"{prepared_prefix}*"), None)
        for name in reversed(names):
            if prepared is not None:
                if candidate_is_staged(prepared, name):
                    continue
            elif os.path.lexists(bootstrap / f".{name}.tmp") or os.path.lexists(journal / name):
                continue  # The candidate is still staged in an older publication.
            backup = previous / name
            active = bootstrap / name
            if os.path.lexists(backup):
                restore.unlink(missing_ok=True)
                shutil.copy2(backup, restore, follow_symlinks=False)
                os.replace(restore, active)
            else:
                active.unlink(missing_ok=True)
        os.replace(journal, staging)
    if staging.exists():
        prepared = next(staging.glob(f"{prepared_prefix}*"), None)
        for name in names:
            if prepared is None:
                (bootstrap / f".{name}.tmp").unlink(missing_ok=True)
            elif candidate_is_staged(prepared, name):
                candidate_path(prepared, name).unlink(missing_ok=True)
        restore.unlink(missing_ok=True)
        shutil.rmtree(staging)


def interrupt(signum, _frame):
    raise SystemExit(128 + signum)


for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
    signal.signal(signum, interrupt)

# Lock the directory inode across recovery and publication. Each file rename
# is atomic. Readers outside the lock can observe a mixed generation between
# renames. After a process interruption, the next locked invocation uses the
# journal to roll back an unfinished publication.
lock = os.open(bootstrap, os.O_RDONLY)
try:
    fcntl.flock(lock, fcntl.LOCK_EX)
    recover()
    if sys.argv[2:3] == ["--"]:
        os.set_inheritable(lock, True)
        os.execvp(sys.argv[3], sys.argv[3:])
    if len(sys.argv) > 2:
        source, bitcode, version, commit = sys.argv[2:]
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
            raise ValueError("expected a full Git commit SHA for the seed manifest")
        if not version or "\r" in version or "\n" in version:
            raise ValueError("expected a single compiler version for the seed manifest")
        try:
            staging.mkdir(mode=0o700)
            prepared = Path(tempfile.mkdtemp(prefix=prepared_prefix, dir=staging))
            previous = staging / "previous"
            previous.mkdir()
            for name in names:
                active = bootstrap / name
                if os.path.lexists(active):
                    shutil.copy2(active, previous / name, follow_symlinks=False)

            candidate = prepared / seed_name
            # Use a fresh mtime so incremental builds notice the new seed.
            shutil.copy(source, candidate)
            shutil.copy(bitcode, prepared / bitcode_name)
            bc_data = (prepared / bitcode_name).read_bytes()
            data = candidate.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            (prepared / manifest_name).write_text(
                f"seed_tag=bootstrap-v{version}-{commit}\n"
                "seed_url_template=https://github.com/kova-pl/kova/releases/download/{tag}/{filename}\n"
                "release_status=publish verified seed assets before removing tracked seeds\n"
                f"seed_file={seed_name}\n"
                "seed_format=cbpir-v1\n"
                f"bitcode_file={bitcode_name}\n"
                "bitcode_format=llvm-bc-portable-native64\n"
                f"bitcode_bytes={len(bc_data)}\n"
                f"bitcode_sha256={hashlib.sha256(bc_data).hexdigest()}\n"
                f"compiler_version={version}\n"
                f"base_commit={commit}\n"
                "stage1_entry=compiler/kova_s1.kova\n"
                f"seed_bytes={len(data)}\n"
                f"seed_sha256={digest}\n"
                "llvm_major=23\n",
                encoding="utf-8",
            )
            # The journal records the temporary paths through the prepared directory
            # name. Linking creates each path exclusively in the destination directory
            # and lets recovery identify our files even during interrupted preparation.
            for name in names:
                os.link(prepared / name, candidate_path(prepared, name))
            # Candidates and backups must be complete before the first replacement.
            os.replace(staging, journal)
            for name in names:
                os.replace(candidate_path(prepared, name), bootstrap / name)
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
except (OSError, ValueError) as error:
    print(f"error: seed publication failed: {error}", file=sys.stderr)
    if journal.is_dir():
        print(f"error: publication backups retained in {journal}", file=sys.stderr)
    sys.exit(1)
finally:
    os.close(lock)
PY
}

publish_bootstrap_seed() {
    local root="$1" candidate="$2" bitcode="$3" version="$4" commit
    commit="$(git -C "$root" rev-parse --verify 'HEAD^{commit}')" || return
    seed_publication "$root/bootstrap" "$candidate" "$bitcode" "$version" "$commit"
}

verify_bootstrap_seed_externs() {
    python3 - "$1" <<'PYTHON'
from pathlib import Path
import re
import sys

# Native host APIs belong behind a runtime or backend entry point. Keep the
# accepted C library surface explicit, including the approved math functions.
portable_libc = set("""
    malloc calloc realloc free memcpy memmove memset memcmp memchr strlen strcmp
    strncmp strchr strrchr fopen fclose fread fwrite fseek ftell fflush fputs getenv
    exit abort copysign ilogb ldexp sqrt fabs floor ceil round trunc sin cos
    tan exp log pow fmod fma fmin fmax isnan isinf
""".split())
owned_symbol = re.compile(r"(?:keel|kova|rt)_[A-Za-z0-9_]+")
rejected = {}
with Path(sys.argv[1]).open(encoding="utf-8") as seed:
    for line_number, line in enumerate(seed, 1):
        fields = line.split()
        if not fields or fields[0] != "EXT":
            continue
        symbol = fields[1] if len(fields) > 1 else "<missing symbol>"
        if symbol not in portable_libc and not owned_symbol.fullmatch(symbol):
            rejected.setdefault(symbol, line_number)

if rejected:
    print(f"error: {sys.argv[1]} contains non-portable bootstrap externs:", file=sys.stderr)
    for symbol, line_number in sorted(rejected.items()):
        print(f"  {symbol} (line {line_number})", file=sys.stderr)
    sys.exit(1)
PYTHON
}

# Remove the producer's target directives and its native object ABI marker
# before target-independent SSA promotion. The bridge applies the host ABI.
neutralize_bootstrap_seed_ir() {
    python3 - "$1" <<'PYTHON'
from pathlib import Path
import re
import sys

ir = Path(sys.argv[1]).read_text(encoding="utf-8")
ir = re.sub(r"^target (datalayout|triple) = [^\n]*\n", "", ir, flags=re.M)
abi_marker = re.search(r'^(!\d+) = !\{i32 \d+, !"keel\.abi\.fingerprint", [^\n]*\n', ir, re.M)
if abi_marker:
    marker = abi_marker[1]
    ir = ir[:abi_marker.start()] + ir[abi_marker.end():]
    flags = re.search(r"^!llvm\.module\.flags = !\{([^\n]*)\}", ir, re.M)
    if flags is None or marker not in flags[1].split(", "):
        sys.exit("error: seed's ABI marker is missing from the LLVM module flags")
    remaining = ", ".join(flag for flag in flags[1].split(", ") if flag != marker)
    ir = ir[:flags.start(1)] + remaining + ir[flags.end(1):]
sys.stdout.write(ir)
PYTHON
}

if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
    return
fi

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
BUILD_DIR="$(cd "${1:-$ROOT_DIR/build}" && pwd -P)"
seed_publication "$ROOT_DIR/bootstrap"

echo "[1/5] Verifying the Stage-1 -> Stage-2 == Stage-3 fixed point..."
bash "$ROOT_DIR/scripts/verify_bootstrap.sh" "$BUILD_DIR"

if [[ ! -f "$BUILD_DIR/stage2.cbpir" || ! -f "$BUILD_DIR/stage2.a" ]]; then
    echo "error: expected $BUILD_DIR/stage2.cbpir and $BUILD_DIR/stage2.a from verify_bootstrap.sh" >&2
    exit 1
fi

echo "[2/5] Emitting and auditing the portable seed..."
WORK_DIR="$(mktemp -d "$BUILD_DIR/seed-blind.XXXXXXXX")"
trap 'rm -rf -- "$WORK_DIR"' EXIT
STAGED_CBPIR="$WORK_DIR/stage1_seed.cbpir"
STAGED_BC="$WORK_DIR/stage1_seed.bc"
SEED_LL_DIR="$WORK_DIR/seed_ll"
mkdir -p "$SEED_LL_DIR"

LLVM_DIR_CFG="$(sed -n 's/^LLVM_DIR:[^=]*=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
LLVM_OPT="${LLVM_DIR_CFG:+$LLVM_DIR_CFG/../../../bin/opt}"
if [[ ! -x "$LLVM_OPT" ]]; then
    LLVM_OPT="$(command -v opt)"
fi
LLVM_DIS="$(dirname "$LLVM_OPT")/llvm-dis"
LLVM_LINK="$(dirname "$LLVM_OPT")/llvm-link"
if [[ ! -x "$LLVM_LINK" || ! -x "$LLVM_DIS" ]]; then
    echo "error: llvm-link and llvm-dis are required beside $LLVM_OPT" >&2
    exit 1
fi
if ! (cd "$ROOT_DIR" && \
    KOVA_EMIT_LLVM_DIR="$SEED_LL_DIR" \
    KOVA_BOOTSTRAP_WITHOUT_RT_CORE=1 \
    KOVA_STD_DIR="$ROOT_DIR/std" \
    KEEL_STD_DIR="$ROOT_DIR/std" \
    KEEL_SOURCE_ROOT="$ROOT_DIR" \
    "$BUILD_DIR/kova-stage2" check compiler/kova_s1.kova \
        --opt=0 --obs=off --self-link --emit-cbpir="$STAGED_CBPIR" --emit-llvm \
    > "$WORK_DIR/stage1-emit.log" 2>&1); then
    tail -n 80 "$WORK_DIR/stage1-emit.log"
    exit 1
fi
cp "$BUILD_DIR/stage2.cbpir" "$STAGED_CBPIR"
cmp "$BUILD_DIR/stage2.cbpir" "$STAGED_CBPIR"
RUNTIME_ENTRY="$WORK_DIR/seed_runtime_entry.kova"
RUNTIME_LL_DIR="$WORK_DIR/runtime_ll"
RUNTIME_SOURCE_DIR="$WORK_DIR/runtime_sources"
mkdir -p "$RUNTIME_LL_DIR"
python3 - "$ROOT_DIR" "$RUNTIME_ENTRY" "$RUNTIME_SOURCE_DIR" <<'PYTHON'
from pathlib import Path
import shutil
import sys

root, output, runtime_dir = map(Path, sys.argv[1:])
packages = []
for directory in (root / "runtime", root / "core"):
    for source in sorted(directory.rglob("*.kova")):
        if source.name.endswith("_wasm.kova") or source.name == "reactor_windows.kova":
            continue
        for line in source.read_text(encoding="utf-8").splitlines()[:20]:
            if line.startswith("package "):
                package = line.split()[1]
                if package not in packages:
                    packages.append(package)
                if package.startswith("rt."):
                    alias = runtime_dir / Path(*package[3:].split("."))
                    alias = alias.with_suffix(".kova")
                    alias.parent.mkdir(parents=True, exist_ok=True)
                    if not alias.exists():
                        shutil.copyfile(source, alias)
                elif package == "core.atomic":
                    alias = runtime_dir / "atomic.kova"
                    if not alias.exists():
                        shutil.copyfile(source, alias)
                break
output.write_text(
    "package kova_seed_runtime\n" +
    "".join(f"import {package}\n" for package in packages) +
    "\nfn main() {}\n",
    encoding="utf-8",
)
PYTHON
if ! (cd "$ROOT_DIR" && \
    KOVA_EMIT_LLVM_DIR="$RUNTIME_LL_DIR" \
    KOVA_BOOTSTRAP_WITHOUT_RT_CORE=1 \
    KOVA_RUNTIME_DIR="$RUNTIME_SOURCE_DIR" \
    KOVA_STD_DIR="$ROOT_DIR/std" \
    KEEL_STD_DIR="$ROOT_DIR/std" \
    KEEL_SOURCE_ROOT="$ROOT_DIR" \
    "$BUILD_DIR/kova-stage2" check "$RUNTIME_ENTRY" \
        --opt=0 --obs=off --self-link --emit-llvm \
    > "$WORK_DIR/runtime-emit.log" 2>&1); then
    tail -n 80 "$WORK_DIR/runtime-emit.log"
    exit 1
fi
shopt -s nullglob
PACKAGE_LL=("$SEED_LL_DIR"/*.ll)
RUNTIME_PACKAGE_LL=("$RUNTIME_LL_DIR"/*.ll)
shopt -u nullglob
if (( ${#PACKAGE_LL[@]} == 0 || ${#RUNTIME_PACKAGE_LL[@]} == 0 )); then
    echo "error: compiler emitted no package LLVM modules" >&2
    exit 1
fi
package_offset=${#PACKAGE_LL[@]}
python3 - "$SEED_LL_DIR" "$RUNTIME_LL_DIR" <<'PYTHON'
from pathlib import Path
import re
import sys

main_dir, runtime_dir = map(Path, sys.argv[1:])
defined = set()
definition = re.compile(r"^define .*@([\"A-Za-z0-9_.$-]+)\(", re.MULTILINE)
for module in main_dir.glob("*.ll"):
    defined.update(definition.findall(module.read_text(encoding="utf-8")))
for module in runtime_dir.glob("*.ll"):
    module_defined = definition.findall(module.read_text(encoding="utf-8"))
    if defined.intersection(module_defined):
        module.unlink()
    else:
        defined.update(module_defined)
PYTHON
shopt -s nullglob
RUNTIME_PACKAGE_LL=("$RUNTIME_LL_DIR"/*.ll)
shopt -u nullglob
runtime_index=0
for package_ll in "${RUNTIME_PACKAGE_LL[@]}"; do
    mv "$package_ll" "$SEED_LL_DIR/pkg_$(printf '%04d' "$((package_offset + runtime_index))").ll"
    runtime_index=$((runtime_index + 1))
done
PACKAGE_LL=("$SEED_LL_DIR"/*.ll)
NEUTRALIZED_LL=()
for package_ll in "${PACKAGE_LL[@]}"; do
    neutralized="$WORK_DIR/neutralized_$(basename "$package_ll")"
    neutralize_bootstrap_seed_ir "$package_ll" > "$neutralized"
    NEUTRALIZED_LL+=("$neutralized")
done
"$LLVM_LINK" "${NEUTRALIZED_LL[@]}" -o "$WORK_DIR/linked.bc"
"$LLVM_OPT" -passes='function(mem2reg,simplifycfg),strip-dead-prototypes' -strip-debug \
    "$WORK_DIR/linked.bc" -o "$STAGED_BC"
"$LLVM_DIS" -o "$WORK_DIR/portable.ll" < "$STAGED_BC"
python3 - "$ROOT_DIR" "$STAGED_CBPIR" "$WORK_DIR/portable.ll" <<'PYTHON'
from pathlib import Path
import re
import sys

root = sys.argv[1].encode()
# These declarations are runtime ABI boundaries. The snapshot functions use
# the aggregate-return contract declared by rt_types.h, and the observation
# sinks use the uint16_t/uint8_t scalar contract from kova_obs.h and the
# matching pure-Kova export. They are deliberately kept separate from the
# target-independent package declarations resolved by llvm-link.
runtime_aggregate_abi = {"keel_bytes_snapshot_text", "keel_str_copy_snapshot", "kova_core_build_id"}
runtime_observation_scalars = {"kova_obs_emit", "kova_obs_manager"}
owned_symbol = re.compile(r"(?:keel|kova|rt)_[A-Za-z0-9_]+")
for name in sys.argv[2:]:
    if root in Path(name).read_bytes():
        sys.exit(f"error: checkout path leaked into {name}")
# The native C ABI may pass aggregate arguments differently across the seed
# hosts. The compiler/runtime boundary of this module uses scalars and pointers.
with Path(sys.argv[3]).open(encoding="utf-8") as portable:
    for line in portable:
        if line.startswith(("target triple ", "target datalayout ")):
            sys.exit(f"error: seed retains a target directive: {line}")
        if re.match(r'^!\d+ = !\{i32 \d+, !"keel\.abi\.fingerprint", ', line):
            sys.exit(f"error: seed retains a native ABI marker: {line}")
        if re.match(r'^declare .*@keel_fn_', line):
            sys.exit(f"error: seed retains an undefined Kova function: {line}")
        if line.startswith("declare ") and "@llvm." not in line:
            symbol_match = re.search(r"@([A-Za-z0-9_]+)\(", line)
            symbol = symbol_match[1] if symbol_match else ""
            if owned_symbol.fullmatch(symbol):
                continue
            signature = line.split(" #", 1)[0]
            # C bool carries one bit on all seed hosts. Other extensions
            # and by-value aggregates can depend on the original C ABI.
            signature = re.sub(r"\bzeroext i1\b", "i1", signature)
            signature = re.sub(r"\bi1(?: noundef)? zeroext\b", "i1", signature)
            signature = re.sub(r"\bzeroext (i(?:8|16))\b", r"\1", signature)
            signature = re.sub(r"\b(i(?:8|16))(?: noundef)? zeroext\b", r"\1", signature)
            if re.search(r"\b(byval|sret|inalloca|signext|zeroext)\b|[%{}\[\]]", signature):
                sys.exit(f"error: target-dependent seed declaration: {line}")
PYTHON

echo "[3/5] Configuring a clean build with the candidate bitcode seed..."
STAGED_MANIFEST="$WORK_DIR/SEED_MANIFEST.txt"
python3 - "$ROOT_DIR/bootstrap/SEED_MANIFEST.txt" "$STAGED_BC" "$STAGED_MANIFEST" <<'PYTHON'
import hashlib
from pathlib import Path
import sys

manifest, bitcode, output = map(Path, sys.argv[1:])
data = bitcode.read_bytes()
replacements = {"bitcode_bytes": str(len(data)),
                "bitcode_sha256": hashlib.sha256(data).hexdigest()}
lines = []
for line in manifest.read_text(encoding="utf-8").splitlines():
    key, sep, _ = line.partition("=")
    lines.append(f"{key}={replacements[key]}" if sep and key in replacements else line)
output.write_text("\n".join(lines) + "\n", encoding="utf-8")
PYTHON
BLIND_BUILD="$WORK_DIR/cmake-seed-build"
CXX_BIN="$(sed -n 's/^CMAKE_CXX_COMPILER:FILEPATH=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
CC_BIN="$(sed -n 's/^CMAKE_C_COMPILER:FILEPATH=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
CXX_BIN="${CXX_BIN:-${CXX:-c++}}"
CC_BIN="${CC_BIN:-${CC:-cc}}"
CMAKE_GEN="$(sed -n 's/^CMAKE_GENERATOR:INTERNAL=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
LLVM_DIR_CFG="$(sed -n 's/^LLVM_DIR:[^=]*=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
LLD_DIR_CFG="$(sed -n 's/^LLD_DIR:[^=]*=//p' "$BUILD_DIR/CMakeCache.txt" | head -n 1)"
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
    -DKEEL_BOOTSTRAP_SEED="$STAGED_BC" \
    -DKOVA_BOOTSTRAP_SEED_MANIFEST="$STAGED_MANIFEST" \
    -DKEEL_PREBUILT_STAGE1_COMPILER= \
    -DKOVA_AUTO_BOOTSTRAP_CACHE=OFF \
    -DKEEL_CACHE_STAGE1_OBJECTS=OFF \
    -DKOVA_COMPILER_OBS_LITE=OFF

echo "[4/5] Verifying the blind Stage-2 == Stage-3 fixed point..."
bash "$ROOT_DIR/scripts/verify_bootstrap.sh" "$BLIND_BUILD"
cmp "$STAGED_CBPIR" "$BLIND_BUILD/stage2.cbpir"

echo "[5/5] Publishing the verified seed and manifest..."
COMPILER_VER="$("$BUILD_DIR/kova" --version | awk '{print $2}')"
CBPIR_SHA="$(publish_bootstrap_seed "$ROOT_DIR" "$STAGED_CBPIR" "$STAGED_BC" "$COMPILER_VER")"
echo "Published and blind-verified stage1_seed.bc and stage1_seed.cbpir (CBPIR SHA-256 $CBPIR_SHA)"
