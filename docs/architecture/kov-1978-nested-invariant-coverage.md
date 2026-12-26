# KOV-1978: Nested Invariant Coverage & Branch Guards

Scope: `origin/main@0a3345a8f` (includes KOV-1690 and KOV-1903).

## Deliverables

- `tests/cli/test_kov1978_nested_invariant_coverage.py` — reproducible CLI matrix test.
- `tests/verify/kov1978_nested_invariant_matrix.json` — structured expected/live matrix.
- `tests/verify/kov1978_*.kova` — isolated depth, recursive, `Option`, and `Result` fixtures.
- `cmake/KovaTestRegistration.cmake` — CTest entry `kova_kov1978_nested_invariant_coverage`.

## Reproduction

The test drives the requested CLI directly:

```powershell
$env:PATH = "C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;" + $env:PATH
$env:KOVA_BIN = "C:/Users/jihua/.gemini/antigravity/scratch/kova/build/win-rel/kova.exe"
$env:KOVA_SOURCE_ROOT = (Get-Location).Path
$env:KOVA_STD_DIR = Join-Path (Get-Location).Path "std"
python -B -m unittest -v tests/cli/test_kov1978_nested_invariant_coverage.py
```

The solver-backed assertions require Z3. The required SDK bin does not contain
`z3.exe`; set `Z3_BIN` to a local solver to run them. When omitted, those
assertions are skipped explicitly, while the emit-only matrix still runs.

## Matrix Summary

| Case | Case shape | Expected origin | Observed emit-only | Solver observation |
|------|------------|-----------------|---------------------|--------------------|
| depth 5 | invalid `Leaf.value=-1` | `struct_invariant_inner_inner_inner_inner_inner_1` | 1 goal, `not_checked` | `failed`, exit 10 |
| depth 6 | invalid `Leaf.value=-1` | `struct_invariant_inner_inner_inner_inner_inner_inner_1` | 1 goal, `not_checked` | `failed`, exit 10 |
| depth 7 | invalid `Leaf.value=-1` | none | 0 goals, `no_goals` | `no_goals`, exit 0 |
| depth 8 | invalid `Leaf.value=-1` | none | 0 goals, `no_goals` | `no_goals`, exit 0 |
| depth 9 floor | invalid `Leaf.value=-1` | none | 0 goals, `no_goals` | not solved |
| recursive | `next: Option[ref RecNode]` | `struct_invariant_inner_1` | 1 immediate goal | `failed`, exit 10 |
| `Option` | `Some` / `None` | `.val` guarded origin | 1 goal for `Some`, 0 for `None` | `Some` fails; `None` has no goals |
| `Result` | `Ok` / `Err` | `.val` / `.err` guarded origins | 1 goal for each selected payload | invalid `Ok`/`Err` fail; clean `Ok`/`Err` prove |

All invalid cases deliberately contain a locally invalid inner value, so a
fully verified result would be dishonest. Depth 5/6 produce a real
counterexample. Depth 7/8 do not produce a goal at all.

## Findings

**KOV1978-F1 (gap): depth > 6 is silently truncated.**
`hir_to_smt` caps aggregate/invariant walking at depth 6. On this baseline,
depth 7, 8, and 9 fixtures return `NO_GOALS` with
`goals_unsupported=0`, `skipped_targets=0`, and empty `results`. The CLI
therefore does not expose partial coverage for this truncation. The test
records this as an observed gap; it does not treat `NO_GOALS` as a proof.

**KOV1978-F2 (positive): depth 5/6 is covered.**
Both emit one nested `struct_invariant` goal at the expected origin. Z3 finds
the injected `Leaf.value=-1` counterexample.

**KOV1978-F3 (positive): Option/Result branch guards are distinct.**
`Option` uses the `.val` payload guard, and `Result` uses `.val` for `Ok`
and `.err` for `Err`. Clean branch values prove; invalid payloads fail.

**KOV1978-F4 (gap): recursive types are not recursively traversed.**
The recursive fixture emits only its immediate `inner` invariant. The
self-referential `Option[ref RecNode]` field has no recursive traversal or
explicit cycle/depth truncation marker.

## Change Boundary

No C++ or shared SMT semantic edits are part of this change. The fixture,
matrix, test, report, and CTest registration are isolated additions.
