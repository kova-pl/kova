# KOV-2062 comparison parity

Run both modes with an absolute path to the stage1 compiler. Use the native
runtime and Wasm archive directory matching that compiler.

```sh
python3 -B tests/kov2062/parity.py "$KOVA_BIN" check
python3 -B tests/kov2062/parity.py "$KOVA_BIN" run
```

The float oracle reads the **spec** column of KOV-2054. The negative tests use
KOV-2056's non-const methods. The native drivers print results and Node calls
the same functions through Wasm exports. LLVM runs at O0 and O2 on every host. Direct strict runs at O0 on arm64
and Windows x86_64. Other hosts report Direct as uncovered and continue to
Wasm. The exported float operands come
from JS, including negative zero. A missing Wasm toolchain or Node is reported
as uncovered. Other build, link and execution failures fail the test.

## Dispatch audit

* In `kova_hir_check_expr.kova`, `bind_comparison` precedes the intrinsic
  fallback. An arbitrary record or payload enum cannot qualify just by being
  Copy. The Option/Result/tuple/array check recurses through intrinsic leaves.
  Testing against a nullary variant needs only the tag. The deferred
  `assert_ne` specialization repeats the intrinsic check in `kova_hir_mono.kova`.
* In `pir/hir_to_cbpir_expr.kova`, method calls remain calls. The test checks
  resolved targets and rejects raw EQ/NE in the nested dispatch bodies.
  The backend has no trait lookup at this point. LLVM's
  `backend/llvm/bridge/pir_lower_expr.cpp` uses ordered float equality,
  negates it for inequality, and branches to active payloads after tag checks.
  Direct AArch64's `compare_fields` uses FCMP and skips inactive payloads.
  Its scalar lowering uses MI/LS/GT/GE for ordered predicates.
* In CTFE, aggregate cells hold indices. Comparing indices would make separate
  empty options unequal and an aliased NaN payload equal to itself.
  The fixture also checks signed zero in a tuple. Non-const methods and
  unsupported ordering matches must produce E0202 in constant initializers.

## Reading the traces

Digits 1, 2 and 3 mark Key.eq, Key.partial_cmp and Key.cmp. Digit 4 marks
entry to the Full branch of Slot.eq and 5 marks Pair.eq. Thus 54141 visits
both keys, 541 stops at the first unequal key, and 54 stops at a tag mismatch.
23232323 is four reversed orders with exactly one cmp each. The direct cmp
case gives 3 and the short-circuited OR gives 1.

Const methods cannot write the runtime counter. The check mode pins four
resolved Token.eq sites and the two skipped operands assert if reached.
For an independent count with a temporary instrumented compiler, insert
this probe in `ct_call` immediately before loading `next.hir.bodies` and run
check mode with `KOV2062_TRACE_CTFE=1`. Keep the probe out of release builds.

```kova
if (e.flags & HIR_EFLAG_COMPARISON) != 0 {
    println("CTFE dispatch " + next.hir.pool.sym_text(f.name_sym))
}
```
