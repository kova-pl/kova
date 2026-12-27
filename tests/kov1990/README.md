# KOV-1990 — bounded comptime/generic specialization budget (reference fixtures)

Baseline: `origin/main` = `822fd338f` (Kova 0.5.0 self-hosted Stage-1). Scope is evidence
only: no edits to `compiler/`, `std/`, `runtime/`, or C++ were made, and no keywords or
safety checks were added or relaxed. Everything here is fixture, benchmark, and reference
material for downstream tickets `KOV-2028` and `180`.

## What the real budget mechanism is

There is no language-level `@impl_budget` or "comptime budget" annotation on this ref.
The only existing knob is the environment variable `KOVA_MONO_MAX_SPECS`, read in the
monomorphization pass at `compiler/kova_hir_mono.kova:2497` and enforced at
`compiler/kova_hir_mono.kova:2657-2668`:

```
monomorphization specialization limit (N) exceeded while instantiating `f`   [E0202]
```

Facts measured on this ref (see `reference.json`):

- **One global counter per compile.** `spec_count` is a single counter for the whole
  build, not a per-function quota. `std.math`'s own `encode_be`/`decode_be` at widths
  4/8/16 are `6` specializations charged before any user kernel. `budget/std_baseline.kova`
  pins this: it fails at `KOVA_MONO_MAX_SPECS=5` and passes at `6`.
- **0 is the default sentinel, not zero.** `mono_parse_pos_i64`
  (`compiler/kova_hir_mono.kova:703-716`) maps `0` back to `65536`; the tightest effective
  budget is `1`.
- **The limit error is deterministic.** Two fresh runs at the same budget produce
  byte-identical output, the failure publishes no partial `--emit-analysis` document, and
  it never mentions an overlapping impl or a host read.

## Families (`families/`) — results, instances, size, time

All four arms compute the same 24 rows and agree exactly: ordered batches give 3, empty
batches and equal min/max runs give 0, and the equality rows are `1,0,1,0,1,0,1,0`. Values
use each type's exact signed/unsigned extremes (`std/math/math.kova:1596-1603`), mirrored
as exact literals.

| family | kernel style | family specializations | first build budget that passes |
| --- | --- | --- | --- |
| `generic.kova` (A) | one `lt[T]` monomorphized at i32/i64/u32/u64 | **4** | 4 |
| `bounded.kova` (B) | closed `impl BoundedCmp` for the four types (`self.lt(other)`) | **0** | 1 |
| `handwritten.kova` (C) | four monomorphic `lt_i32`/… functions | **0** | 1 |
| `comptime.kova` (D) | per-width `comptime fn` kernels, ctor via comptime dispatch | **0** | 1 |

The bounded table's 12 methods (`{lt,le,eq}` × 4 types) are all `synthetic=false` in the
analysis export: the table resolves through trait dispatch and adds nothing to the
monomorphization counter. The comptime arm is likewise `0`: per-width `comptime fn` calls
are evaluated by the comptime evaluator, and a comptime-generated constructor selects a
concrete struct before runtime, so no generic instance is created.

**Build time and artifact size — a negative result.** All three benchmarked arms
(`generic`, `bounded`, `handwritten`) build to the *same* `696832`-byte artifact under
`--opt=0`, and wall time differs only within process noise. There is no artifact-size or
build-time win to report for this workload on this ref; the meaningful difference is
instance count and budget consumption, not bytes or milliseconds.

`equal_pair.kova` shows the counter is by distinct instance, not call site: two `lt[i32]`
call sites collapse to one, so the program needs `2` instances and passes at budget `2`
while failing at `1`. `budget/annotated_bounded.kova` shows `@budget(max_heap_allocs: 0)`
and `@budget(max_stack_bytes: 512)` coexist with the closed table and add no instances.

## Negatives and counterfactuals

- `negatives/cross_type.kova`: `a.lt(b)` with `i32` vs `u32` fails with E0202
  ``argument 1 of method `lt` expects `i32`, got `u32` `` — no implicit widening.
- `negatives/overlap.kova`: a generic and a concrete impl of the same trait overlap and
  fail with E0721 `duplicate implementation`.
- `negatives/missing_type.kova`: a type with no impl fails with E0201
  ``no method `lt` found for type `bool` `` — no fallback to a hidden default.
- `negatives/heap_budget.kova`: zero-heap `@budget` rejects an allocating generic body
  with E0290 `potential allocating call`, before any codegen.
- `counterfactuals/host_import.kova`: an *unused* extern host-read is still reported with
  `is_extern = true`, and the specialization bodies contain no host symbol — host reads
  are explicit and traceable, never implicit.
- `counterfactuals/host_read_called.kova`: a generic body that actually calls an
  *undeclared* host read is build-rejected (`E0200 unresolved identifier`), so
  specialization cannot launder a host read.

## Reference output (`reference.json`)

Machine-readable inputs and conclusions for `KOV-2028` / `180`:

- `families.rows` — the 24 results per arm with an independent oracle;
  `families.family_specializations` — `{generic:4, bounded:0, handwritten:0, comptime:0}`;
  `families.bounded_impl_methods` — `{count:12, synthetic:0}`.
- `budgets` — the reproducible overflow diagnostic, thresholds, the `std` baseline of 6,
  the global-counter note, and the `0`-is-default note.
- `negatives` / `counterfactuals` — the exact diagnostic lines.
- `traceability` — fixture package/source, budget input `KOVA_MONO_MAX_SPECS` at
  `compiler/kova_hir_mono.kova:2497`, diagnostic at `:2663-2665`, and bounds sources.

## Running

```powershell
$env:PATH = "C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;$env:PATH"
$env:KOVA_BIN = "C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"
$env:KOVA_SOURCE_ROOT = $pwd.Path
$env:KOVA_STD_DIR = "$pwd\std"
python -B tests/kov1990/test_kov1990_bounded_budget.py            # 19 tests
python -B tests/kov1990/test_kov1990_bounded_budget.py --record   # refresh reference.json
```

CTest target: `kova_kov1990_bounded_comptime_budget` (registered in
`cmake/KovaTestSuites.cmake` and whitelisted for the zero-KIR CTest set).

## Honest gaps recorded (not fixed here; fixture-only scope)

1. `unittest` rejects `--record`; invoke the script directly, or set `KOV1990_RECORD=1`.
2. A *declared* usable host env API (`std.os.env.EnvSnapshot`) is legal; when a
   specialization calls it (`EnvSnapshot.new`/`get`), those calls appear in the
   specialization's KIR body. The hard negative uses the undeclared-`keel_env_get`
   rejection path because no ref rule forbids an explicit host call; the "host call
   embedded in a specialization" case is observable and documented, not asserted as a
   rejection.
3. The pinned compiler binary predates several `origin/main` source checks. Example:
   `fn byte(n: u8){} byte(256)` is accepted and wraps here, while `origin/main`'s
   `bc04_rejections` fixture expects E0202. This ticket does not change those checks.
4. `check` without `--emit-analysis` does not demand every unreachable generic body,
   whereas `build --opt=0` does; budget runs here therefore use `build`.
