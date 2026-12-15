#!/usr/bin/env bash
# Alternate seed-adapted-source experiment only; does not certify the original sources.
set -euo pipefail
BASE="$(cd "$(dirname "$0")" && pwd -P)"
REPO="$(cd "$BASE/../.." && pwd -P)"
if [[ $# -lt 1 || $# -gt 2 || ${2:---bootstrap} != --bootstrap && ${2:-} != --lsp ]]; then
  echo "usage: $0 <stage1-executable> [--bootstrap|--lsp]" >&2; exit 2
fi
STAGE1="$(cd "$(dirname "$1")" && pwd -P)/$(basename "$1")"
[[ -x "$STAGE1" ]] || { echo "not executable: $STAGE1" >&2; exit 2; }
BUILD="${KEEL_COMPAT_BUILD_DIR:-$REPO/build}"
BUILD="$(cd "$BUILD" && pwd -P)"
RSP="${KEEL_BACKEND_RSP:-$BUILD/keel_backend_libs.rsp}"
RT="${KEEL_RT_LIB:-$BUILD/libkeel_rt.a}"
CONTEXT="${KEEL_COMPAT_CONTEXT_LIB:-$BUILD/libkeel_seed_context_compat.a}"
[[ -f "$RSP" && -f "$RT" && -f "$CONTEXT" ]] || { echo "missing backend response or runtime archive" >&2; exit 2; }
RUN="$(mktemp -d "$BUILD/adapted.XXXXXXXX")"
ROOT="$RUN/root"
printf 'Alternate compatibility experiment (not original-source fixed point)\nrun: %s\nstage1: %s\n' "$RUN" "$STAGE1"
python3 "$REPO/cmake/prepare_stage0_std.py" "$REPO" "$ROOT" mem.kova --portable-seed
python3 - "$REPO" "$ROOT" <<'PY'
import importlib.util,sys,zipfile
from pathlib import Path
repo,root=map(Path,sys.argv[1:]); spec=importlib.util.spec_from_file_location('stage',repo/'cmake/prepare_stage0_std.py'); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
with zipfile.ZipFile(repo/'cmake/stage0_std.zip') as z:
    text=z.read('std/bytes/bytes.kova').decode('utf-8')
assert 'words: [3]u64,' in text and 'snapshot.words[0..3]' in text
(root/'std/bytes/bytes.kova').write_text(m.seed_std_source(text),encoding='utf-8')
PY
[[ -f "$ROOT/compiler/kova_s1.kova" && -f "$ROOT/std/bytes/bytes.kova" ]] || { echo 'missing prepared sources' >&2; exit 2; }
rg -q 'words: \[3\]u64,' "$ROOT/std/bytes/bytes.kova" || { echo 'prepared source does not use the words ABI' >&2; exit 2; }
mkdir -p "$ROOT/bin" "$RUN/tmp" "$ROOT/examples"
cp "$STAGE1" "$ROOT/bin/stage1"
cp "$REPO/examples/hello.kova" "$ROOT/examples/hello.kova"
shasum -a 256 "$ROOT/bin/stage1" "$ROOT/std/bytes/bytes.kova" "$RSP" "$RT" "$CONTEXT"
export TMPDIR="$RUN/tmp" KEEL_BACKEND_RSP="$RSP" KEEL_RT_LIB="$RT"
export KEEL_INSTALLED_ROOT="$ROOT" KEEL_SOURCE_ROOT="$ROOT" KOVA_STD_DIR="$ROOT/std" KEEL_STD_DIR="$ROOT/std"
export KEEL_CGU_COUNT="${KEEL_CGU_COUNT:-$(sed -n 's/^KOVA_BOOTSTRAP_CGU_COUNT:STRING=//p' "$BUILD/CMakeCache.txt")}"
KEEL_CGU_COUNT="${KEEL_CGU_COUNT:-4}"
[[ "$KEEL_CGU_COUNT" =~ ^(auto|[1-9]|[1-5][0-9]|6[0-4])$ ]] || { echo 'invalid CGU count' >&2; exit 2; }
OPT_FLAG="${KEEL_COMPAT_OPT:---opt=0}"
export KEEL_CGU_JOBS="${KEEL_CGU_JOBS:-1}"
if [[ "$(uname -s)" == Darwin ]]; then
  hard="$(ulimit -Hs)"; soft="$(ulimit -Ss)"; target=32768
  if [[ "$hard" =~ ^[0-9]+$ ]] && (( hard < target )); then target="$hard"; fi
  if [[ "$soft" =~ ^[0-9]+$ ]] && (( soft < target )); then ulimit -Ss "$target" 2>/dev/null || true; fi
fi
"$ROOT/bin/stage1" --version | grep -E '^kova [0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.+-]+)? \(stage1 self-hosted\)$'
"$ROOT/bin/stage1" check "$ROOT/examples/hello.kova" --emit-sema-json | python3 -c 'import json,sys; j=json.load(sys.stdin); assert j["schema_version"] == 1 and not j["diagnostics"]; assert any(s["kind"] == "fn" and s["name"] == "main" for s in j["symbols"])'
test "$("$ROOT/bin/stage1" run "$ROOT/examples/hello.kova")" = 'Hello, World!'
if [[ ${2:-} == --lsp ]]; then
  # Replace the entry point only in this private copy of the compiler.
  python3 - "$REPO" "$ROOT" <<'PYTHON'
from pathlib import Path
import sys
repo, root = map(Path, sys.argv[1:])
sys.path.insert(0, str(repo / "cmake"))
from prepare_stage0_std import seed_compiler_source

entry = root / "compiler/kova_s1.kova"
prefix, marker, _ = entry.read_text().partition("fn main()")
if not marker:
    sys.exit("cannot find the CLI entry point")
entry.unlink()
entry.write_text(prefix)
fixture = repo / "tests/stage1_conformance/driver_lsp_test.kova"
(entry.parent / fixture.name).write_text(seed_compiler_source(fixture.name, fixture.read_text()))
PYTHON
  (cd "$ROOT" && KEEL_CGU_CACHE=0 KEEL_FRONTEND_CACHE=0 \
    "$ROOT/bin/stage1" build compiler/driver_lsp_test.kova -o "$ROOT/bin/native-lsp" \
    --emit-kir="$RUN/test.kir" "$OPT_FLAG" --self-link "--link-lib=$CONTEXT" --timings --format=json)
  (cd "$ROOT" && "$ROOT/bin/native-lsp")
  echo 'Adapted-source native LSP suite passed'
  exit 0
fi
build_stage() {
  local compiler="$1" stage="$2" report="$RUN/$2.jsonl"
  printf 'Building %s from adapted sources\n' "$stage"
  (cd "$ROOT" && KEEL_KEEP_SELF_LINK_ARCHIVE=1 KEEL_CGU_CACHE=0 KEEL_FRONTEND_CACHE=0 \
    "$compiler" build compiler/kova_s1.kova -o "$ROOT/bin/kova" \
    --emit-kir="$RUN/bootstrap.kir" --keep-obj="$RUN/stage3.a" "$OPT_FLAG" \
    --self-link "--link-lib=$CONTEXT" --timings --format=json > "$report" 2>&1) || { tail -c 12000 "$report"; return 1; }
  python3 - "$report" "$KEEL_CGU_COUNT" "$RUN/stage3.a" <<'PY'
import json,subprocess,sys
report,requested,archive=sys.argv[1:]
records=[json.loads(line) for line in open(report) if line.startswith('{')]
timings,=[r for r in records if 'cgu_total' in r]
listing=subprocess.check_output(['ar','t',archive],text=True).splitlines()
symbol_tables={'__.SYMDEF','__.SYMDEF SORTED','__.SYMDEF_64','__.SYMDEF_64 SORTED'}
members=sum(n not in symbol_tables for n in listing); total=timings['cgu_total']
if members != max(1,total) or not 1 <= members <= 64 or (requested != 'auto' and members != int(requested)):
    sys.exit(f'requested {requested} CGUs, emitted {members} archive members (cgu_total={total})')
if timings['cgu_hits'] != 0:
    sys.exit('unexpected cache hit during bootstrap')
print(f"CGUs: {members}, object cache hits: {timings['cgu_hits']}")
PY
  mv "$RUN/bootstrap.kir" "$RUN/$stage.kir"
  mv "$ROOT/bin/kova" "$ROOT/bin/$stage"
}
build_stage "$ROOT/bin/stage1" stage2
mv "$RUN/stage3.a" "$RUN/stage2.a"
build_stage "$ROOT/bin/stage2" stage3
test "$("$ROOT/bin/stage3" run "$ROOT/examples/hello.kova")" = 'Hello, World!'
shasum -a 256 "$RUN/stage2.kir" "$RUN/stage3.kir" "$RUN/stage2.a" "$RUN/stage3.a" "$ROOT/bin/stage2" "$ROOT/bin/stage3"
cmp "$RUN/stage2.kir" "$RUN/stage3.kir"
cmp "$RUN/stage2.a" "$RUN/stage3.a"
cmp "$ROOT/bin/stage2" "$ROOT/bin/stage3"
echo 'Adapted-source compatibility fixed point verified (not original-source fixed point)'
