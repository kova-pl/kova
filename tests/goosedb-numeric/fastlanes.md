# KOV-2116 · FastLanes conversion and closure allocation

Run from the checkout with a native stage1 built from this branch and its matching
runtime archives. The harness prints JSON per variant and optimization level.

```sh
KOVA_BIN=/path/to/kova KEEL_FRONTEND_CACHE=0 KEEL_CGU_CACHE=0 \
  python3 -B tests/goosedb-numeric/test_fastlanes.py
```

## Scope and decision

GooseDB checkout `5a99258`, `x/goose/format/fastlanes_pfor.kova:707–852`,
has three `conv` sites in `decode_fastlanes_1024[T]` for zero width,
64 × 16 full blocks and the tail. Its i64 entry already uses a separate
slice decoder. The fixture isolates full-block conversion after unpacking,
with synthetic deltas and indexed writes to a prefilled output. It excludes
bit extraction, push/growth checks and the other two sites. These rates
measure the kernel only.

For RFC-0004/0050/0055 and R21, the comparison uses the same compiler
(`c366653d7`) before and after adding `scoped` to the fixture's generic
callback parameter. Both use a local closure capturing bias. The dynamic
control passes a function value across the outer driver boundary as well.
All callback types require nonallocating, nonsuspending bodies.

KOV-1994 already supplies the proof. In `compiler/kova_hir_model.kova`,
`hir_closure_may_escape` accepts immediate calls, verified scoped arguments
and simple uncaptured locals whose uses all qualify. The parameter mask
checks the original declaration even for monomorphizations. It excludes
externs, mutable slots and receivers. The existing exact-package fallback
for two contracts and eight parallel APIs is recorded in
[`scope_audit.json`](../fixtures/kov1994/scope_audit.json).
Effects and `compiler/pir/hir_to_cbpir_stmt.kova` share this decision.
Only capturing, potentially escaping, non-env-only lowering emits NEW.
Otherwise it emits ALLOCA. Binding stays internal.

No redundant heap allocation was found on the proven path. Removing NEW
without escape evidence would bypass the contract. No compiler, public API,
specialization policy or package exceptions changed. Ordinary-package
`@no_alloc` probes pass for literals and locals in scoped slots. Removing
`scoped` or allocating in the callback body produces E0219.

## IR and allocation evidence

Selected LLVM instructions from `run_block` at -O0 follow.

```llvm
; before, unscoped
%1 = call ptr @keel_arena_alloc(ptr null, i64 8)
store %"struct.$closure_env_0.0" %0, ptr %1, align 8
; after, scoped
%alloca = alloca %"struct.$closure_env_0.0", align 8
store %"struct.$closure_env_0.0" %0, ptr %alloca, align 8
```

| Variant | -O0 NEW / env alloca | -O2 NEW / env alloca | Arena live-object deltas at creation / invocation / return, both levels | Indirect sites on loop path -O0 / -O2 |
|---|---:|---:|---:|---:|
| Direct | 0 / 0 | 0 / 0 | 0 / 0 / 0 | 0 / 0 |
| Unscoped | 1 / 0 | 1 / 0 | 1 / 0 / 0 | 2 / 0 |
| Scoped | 0 / 1 | 0 / 0 | 0 / 0 / 0 | 2 / 0 |
| Dynamic | 1 / 0 | 1 / 0 | 1 / 0 / 0 | 2 / 2 |

Each -O0 driver calls one block-loop site. At -O2 the loop was folded into
the driver in all four builds. The two indirect instructions are alternative
ABI arms with and without an environment. Only one executes per indirect
conversion (2,097,152 conversions per run). Inlining is observational.
The unscoped case shows why eliminating dispatch alone cannot establish
zero creation cost.

`keel_chunk_mgr_stats` measures net live objects in the current arena,
not process malloc traffic. One NEW remains live after return until arena
reclamation. No separate closure destructor allocation was observed.
Each run reserves one 1,024-element Vec buffer (8,192 payload bytes),
checks unchanged capacity and incurs zero growth. This count follows from
`Vec.with_capacity` on an empty vector and the verified capacity. Its default
buffer uses malloc outside the arena. Initialization and final Vec drop
are outside the closure snapshots and timing window.

## Native sample

Apple M2 Max, macOS 27.0.1, self-linked -O0 stage1, LLVM. Median of five
processes per row, 2,048 blocks each. Timing includes a checksum read per
block. The harness checks that sum and every final lane. Build time is one
wall-clock build with LLVM verification after separate IR emission. Sizes
cover the executable and its Mach-O `__text` section. Runtime linkage can
differ by optimization level. No timing threshold or cross-host claim.

| Variant | Opt | ns/block | M rows/s | Build ms | Binary B | Code B |
|---|---|---:|---:|---:|---:|---:|
| Direct | O0 | 5095.2 | 201.0 | 743.4 | 140240 | 31700 |
| Unscoped | O0 | 7271.0 | 140.8 | 797.1 | 140400 | 31848 |
| Scoped | O0 | 7355.5 | 139.2 | 980.8 | 140336 | 31836 |
| Dynamic | O0 | 7690.4 | 133.2 | 762.5 | 140400 | 31844 |
| Direct | O2 | 643.1 | 1592.4 | 878.2 | 188752 | 49640 |
| Unscoped | O2 | 643.1 | 1592.4 | 800.0 | 188880 | 50160 |
| Scoped | O2 | 642.6 | 1593.6 | 885.8 | 188752 | 49640 |
| Dynamic | O2 | 1295.9 | 790.2 | 830.9 | 188976 | 50288 |

Both new CTests passed in an isolated registration run. KOV-2109 passed
16/16 and the KOV-1994 scoped contract passed. KOV-1994 Python passed 6/7.
The RFC0011 cancellation probe reproduced SIGSEGV in task-group admission
at `pthread_mutex_lock`. The existing numeric suite passed 2/6. E0203 at
`kernel.kova:59,71` and E0713 at `std/fs/capability/capability.kova:351,428`
blocked three tests and left the baseline test without `compile_budget`.
These inputs and compiler sources are unchanged from the base.
No full GooseDB run, other OS/CPU, Wasm, direct AArch64 backend, sanitizer,
PMU or remote CI coverage.
