# KOV-1893 · Fixed-width numeric trap cross-backend matrix

This directory is a **test-only** differential matrix. It does not change compiler, runtime, `std/`, or C++ semantics.

Run:

```powershell
$env:PATH="C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;$env:PATH"
$env:KOVA_BIN="C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"
python -B -m unittest tests/cli/fixed-width-numeric-trap-matrix/test_matrix.py
```

The default suite checks the oracle/fixtures/reference model in under a second. Set `KOV1893_RUN_MATRIX=1` to execute the full backend matrix through `tools/baselines/fixed-width-numeric-trap-matrix/run_matrix.py`.

## Final evidence (`origin/main` at `f179de85`, Stage-1 `kova 0.5.0`)

- Cases: **48**, records: **288** (`48 × 6` target rows)
- The floating-point vectors now distinguish separate `a * b + c` from explicit fused `fma`: f32 separate `0` vs fused `2826960896`, f64 separate `0` vs fused `13362180094408261632`.
- PASS: **177**, MISMATCH: **0**, KNOWN_DISCREPANCY: **0**, SKIPPED: **111**
- Backends/status: `llvm`, `llvm-rel`, `direct-strict`, and `wasm32` executed; `direct` was probed but transparently fell back to LLVM (`partial`); the independent Python reference executed.
- The earlier f32 explicit-FMA discrepancy was a fixture conversion bug (`to[u64]` on a float rather than a bitcast); the fixture now bitcasts explicitly and its expected fused bits are `2826960896`.
- `direct` is recorded as `partial`, not executed: its probe silently built through LLVM. No row is treated as direct evidence.
- `direct-strict` executed 12 native trap rows (arithmetic overflow, div/rem by zero, and i64 MIN negation). The remaining 36 rows are explicitly `SKIPPED` with the compiler's Win64 direct-strict fallback reason.
- `wasm32` executes value fixtures through import-free `numeric_value` companions: **21 PASS**. The plain `println` fixtures still fail Wasm linking on `snprintf`; that is a runtime/stdlib availability gap, not an inferred pass. **27 Wasm rows are SKIPPED**: 26 trap rows expose `unreachable` but no `kova_wasm_last_trap_kind`/message symbol, and `i128_min_rem_minus_one_value` cannot link `__modti3`.

The machine-readable report is written as `fixed-width-numeric-trap-matrix.v1.json` by the runner; the committed `oracle-v1.json` and `schema-v1.json` define the matrix and report contract.

## Honest coverage notes

- Native trap behavior (`101`/trap text) agrees for LLVM, release LLVM, and the executable direct-strict cases.
- `direct` intentionally falls back to LLVM when an opcode is unsupported; the runner records that as `partial`, not direct execution.
- `direct-strict` rejects specific Win64 opcode families (including most `.kova` fixtures that introduce helper functions or COMIDAT globals, and all i128 cases). Those rows carry explicit availability reasons.
- Wasm value companions avoid `std.io` but retain the same numeric function and export. Wasm trap companions call `kova_fn_main`; their artifacts trap, but the SDK's exported build lacks runtime trap-kind/message symbols, so their trap class is reported `SKIPPED`. The originating `println` fixtures remain native evidence and are not silently rewritten.
- `a * b + c` and `fma` are intentionally both present: the separate vector rounds `(1±u)` to `1.0`, while fused evaluation retains `-u²`. The paired values demonstrate the rounding distinction instead of assuming it.

## Downstream handoff

For ticket **206 / KOV-2038**, start with native integer rows: `i8`/`i32`/`i64`/`i128` `MIN` negation, division, remainder, shifts, narrowing, and width-one shift behavior. The matrix provides minimal fixtures and first-failure classifications.

For ticket **207 / KOV-2039**, start with the floating-point rows: `±0.0`, minimum subnormals, quiet NaN, and the discriminated separate-vs-explicit-FMA vectors. The Wasm `snprintf`/`std.io` gap remains visible in the report and should be resolved before treating native `println` fixtures as Wasm evidence.

Do not infer a backend pass from a skipped row, a fallback build, or a compiled-but-unexecuted Wasm artifact.
