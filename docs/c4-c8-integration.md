# C4 + C8 integration on dev/0.4.6

The local integration branch is `int/c4-c8-dev046`, based on
`462fa7b246dba8210101cd6dc382976e6996a9a3`.

## Approved inputs and merge checkpoints

| Input | Approved revision | Merge checkpoint |
| --- | --- | --- |
| KOV-1444 C8 DMA/capsule/D3 | `23e08c7db06283bdca9a94462de33b31d44b2d28` | `e3e736e50` |
| KOV-1443 C4 scoped mutable callbacks | `bf7db001ca4f92f0810ba39fb31d44dcd42038d5` | `0efef8d8c` |

Both approved revisions and the base are ancestors of the final integration.
No push was performed. All repository edits and commits were confined to this
worktree. The other worktree's CMakeCache was read only for configure settings.

## Conflict resolutions

* `std/bytes/verified_frame.keel`: kept the C8 pointer, release callback, claim
  registry, consuming operations and `@unique` capsule. Kept KOV-1463's
  `StringView16` byte access and capsule state constants. Adapted `release_once`
  to consume the capsule and use the same registry claim as C8 `release` and
  `into_shared_buffer`, returning `CapsuleAlreadyReleased` on a stale claim.
  The release callback runs exactly once. A duplicate-claim regression exercises
  the merged operation under memory sanitization.
* `compiler/parser.keel`: retained C4 scoped mutable parameter registration,
  flow-region handling and scoped cleanup together with C8 borrowed-parameter
  tracking. The scoped callback placement check keeps E0707 while ordinary
  borrowed parameter returns retain E0712.
* `compiler/driver_effect_reports.keel`: retained C8 E0936/E0948 repair cards and
  C4's E0943 explanation card.
* `std/io/io.keel` merged automatically: the only delta from the base is the
  `transfer` import. The base `BufFileReader` and `BufFileWriter` remain intact.

`std/collections/map.keel` and `std/bytes/shared_bridge.keel` are byte-identical
with the base: O(1) HashMap removal, `clear_with`/`destroy_with`, unique PageLease
and unique SuspendFrameCancelLedger are preserved.

The old three-argument capsule fixture API was migrated to C8's
`import_immutable(base, length, writable, cookie, callback)`. `destroy` now
releases the owned foreign range. Tests retain base ownership assertions using
that approved ownership contract.

## Integration corrections required by the combined gates

* Shared atomics and task context live in `core`; legacy `rt` entry points remain
  compatibility facades. Stage-0 staging and canonical provenance preserve seed
  compatibility and intrinsic/effect trust without allowing std-to-rt edges.
* JSON readers holding cursor views require synchronous callbacks; synchronous
  runtime/helper declarations agree across compiler and std, including duplicate
  bindings in path, diagnostic and URL helpers. An unannotated duplicate would
  downgrade a synchronous helper to unknown suspension under a larger import
  closure. Yielding readers are rejected at both decoding entry points.
* Unqualified KIR reference types no longer promise LLVM `readonly` or
  `nocapture`. Their erased type cannot justify these attributes for mutable
  references. Optimized IR still infers readonly for an actually read-only
  source, and an O3 runtime mutation regression verifies stores survive.
* LSP/lint overlays carry loader provenance and import visibility checks.
  Borrow-verifier diagnostics use the loader path map to restore source display
  paths even when ordinary checks omit optional source snapshots. Existing exact
  diagnostic parity and lint-fix assertions remain.
* Syntax-only parsing supports repeated arrays, wider tuples and while-let
  patterns, explicit `mut` call arguments, and C4 scoped mutable callback types
  already used by semantic compilation and the standard library.
  Generated validators use builtin string lengths without unmodeled foreign
  effects. The internal mutex uses `builtin.assert` to avoid collisions with user functions.
* Older fixtures use public std APIs, explicit effect/cast rules, valid trace
  IDs and canonical macOS paths. Retired `@view` cases assert E0936; active
  borrow/capture checks retain their ownership diagnostics. Metadata tests compare
  L1 public contracts and L3 ABI while checking L2 private fingerprints separately. Deferred aggregate
  lifetimes are checked with current inline cleanup lowering. The coroutine
  manifest counts both native carrier wrappers introduced by the public mutex
  fixture, while retaining stackless frame and perf-lock checks.

Every correction has a separate Conventional Commit checkpoint.

## Configure and build

```sh
cmake -S . -B build/c4-c8 -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_C_COMPILER=/opt/homebrew/opt/llvm/bin/clang \
  -DCMAKE_CXX_COMPILER=/opt/homebrew/opt/llvm/bin/clang++ \
  -DCMAKE_OSX_ARCHITECTURES=arm64 \
  -DLLVM_DIR=/opt/homebrew/opt/llvm/lib/cmake/llvm \
  -DKEEL_BOOTSTRAP_FROM_SEED=ON -DKEEL_CACHE_STAGE1_OBJECTS=OFF \
  -DKEEL_ENABLE_SLOW_BOOTSTRAP_TEST=OFF -DKEEL_LINK_LLVM_DYLIB=OFF \
  -DKEEL_LLVM_RELEASE=OFF -DKEEL_NATIVE_SANITIZER_TESTS=ON \
  -DKEEL_USE_CCACHE=OFF -DKOVA_BOOTSTRAP_CGU_COUNT=4

while [ "$(pgrep -f 'cmake --build' | wc -l | tr -d ' ')" -ge 2 ]; do sleep 15; done
nice -n 10 cmake --build build/c4-c8 -j4 > /tmp/c4-c8-build-complete.log 2>&1
```

The build directory was configured afresh for this integration. Full default
builds include Stage-1, native tests, the shared harness and the O0 diagnostic
compiler. The build guard ran in a script so its own command line would not
inflate the pgrep count. Other concurrent worktrees were not modified.

## Final verification receipts

The verified implementation revision is `df22e1cee07454d02dd5c9dad9e1c814bf41ed0c`.
The final report commit changes documentation only.

Release compiler SHA-256: `a545d4a80b35568e5635aea133913bcd05d480f0f0d8d1366def752a6c15618e`.
O0 diagnostic compiler SHA-256: `0b17e2180e853a4a57ed46acb89942f5bd088a9cc133b0714b352af3ebabe0fa`.

| Gate | Result | Full local log |
| --- | --- | --- |
| Stage-1 boundary audit | PASS; 329 modules, 1,523 edges; zero violations | `/tmp/c4-c8-audit-complete.log` |
| Full default build | PASS; Stage-1 and O0 diagnostic compiler | `/tmp/c4-c8-build-complete.log` |
| CTest, including DMA reclaim ASan/UBSan | 147/147 PASS; 1,223.45 seconds | `/tmp/c4-c8-ctest-complete.log` |
| Combined CLI pytest | 89 PASS | `/tmp/c4-c8-cli-complete.log` |
| Memory-sanitized conformance | 5/5 PASS | `/tmp/c4-c8-conformance-complete.log` |
| External std imports | 92/92 PASS: 88 compiled, 4 expected E0925 | `/tmp/c4-c8-external-imports-complete.log` |
| Boundary/cache tooling | 69 PASS, 82 subtests PASS | `/tmp/c4-c8-tooling-complete.log` |

CTest includes these native sanitizer gates:

* `kova_runtime_native_sanitizers`: PASS (0.57 seconds).
* `kova_issue071_err_guard_fault_native_sanitizers`: PASS (1.67 seconds).
* `kova_rt_arena_dma_reclaim_sanitizers`: PASS (0.53 seconds).

Every CTest result, command, duration, conformance log and compiler artifact hash is recorded in [the machine-readable receipt](c4-c8-integration-receipts.json).

Memory-sanitized conformance receipts:

* `c4-scoped-mut-fn`: PASS; `/tmp/c4-c8-c4-scoped-mut-fn.log`.
* `c4-entity-store`: PASS; `/tmp/c4-c8-c4-entity-store.log`.
* `c8-iotransfer-capsule`: PASS; `/tmp/c4-c8-c8-iotransfer-capsule.log`.
* `stdlib-p0-3`: PASS; `/tmp/c4-c8-stdlib-p0-3.log`.
* `rt-atomic-compat`: PASS; `/tmp/c4-c8-rt-atomic-compat.log`.

The combined CLI pytest command is self-contained through
`tests/cli/conftest.py`; no temporary pytest plugin is required.

## Reproduce the combined gates

Run from this worktree after the build succeeds:

```sh
python3 scripts/audit_stage1_boundaries.py > /tmp/c4-c8-audit-complete.log 2>&1

KOVA_BIN="$PWD/build/c4-c8/kova" \
uv run --no-project --with pytest --python /opt/homebrew/bin/python3.14 \
  python -m pytest -q \
  tests/cli/test_c4_scoped_mut_fn.py tests/cli/test_c8_d3_diag.py \
  tests/cli/test_diag_agent_format.py \
  tests/cli/test_stdlib_self_discovery_diag.py \
  tests/cli/test_stdlib_internal_visibility.py \
  tests/cli/test_stdlib_p0_3_hardening.py > /tmp/c4-c8-cli-complete.log 2>&1

build/c4-c8/kova run tests/conformance/c4_scoped_mut_fn_p0.keel --sanitize=mem > /tmp/c4-c8-c4-scoped-mut-fn.log 2>&1
build/c4-c8/kova run tests/conformance/c4_entity_store_lease.keel --sanitize=mem > /tmp/c4-c8-c4-entity-store.log 2>&1
build/c4-c8/kova run tests/conformance/c8_iotransfer_capsule_p0.keel --sanitize=mem > /tmp/c4-c8-c8-iotransfer-capsule.log 2>&1
build/c4-c8/kova test tests/conformance/stdlib_p0_3_a0_baseline.keel --sanitize=mem > /tmp/c4-c8-stdlib-p0-3.log 2>&1
build/c4-c8/kova test tests/conformance/rt_atomic_nosuspend.keel --sanitize=mem > /tmp/c4-c8-rt-atomic-compat.log 2>&1

uv run --no-project --with pytest --python /opt/homebrew/bin/python3.14 \
  python tests/test_std_external_import_gate.py build/c4-c8/kova \
  > /tmp/c4-c8-external-imports-complete.log 2>&1

KEEL_RT_LIB="$PWD/build/c4-c8/libkeel_rt.a" \
KEEL_WASM_RUNTIME_DIR="$PWD/build/c4-c8" \
ctest --test-dir build/c4-c8 -j2 --output-on-failure \
  > /tmp/c4-c8-ctest-complete.log 2>&1

KOVA_TEST_BUILD_DIR="$PWD/build/c4-c8" \
uv run --no-project --with pytest --python /opt/homebrew/bin/python3.14 \
  python -m pytest -q tests/tooling/test_stage1_boundaries.py \
  tests/tooling/test_ci_cache_helper.py tests/test_wave1_to_wave3_kov_1314_1327.py \
  > /tmp/c4-c8-tooling-complete.log 2>&1
```

The runtime and WASM environment variables select this build's artifacts.
`test_stdlib_p0_3_hard_defects.py` is absent in these revisions; the equivalent
hardening module and the P0-3 baseline under `--sanitize=mem` are both included.
The external import gate is a standalone Python driver, run through the same
required `uv` Python environment.
