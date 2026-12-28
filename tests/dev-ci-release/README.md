# KOV-2025 — Dev / CI / Release semantics & resource measurement

Scope: **fixture + measurement evidence only**. No edits to `compiler/`, `std/`,
`runtime/`, and no new C++ or keywords. The suite records what the pre-built
`kova.exe` actually does in the three modes and the two native backends available
on this host (`llvm`, `direct`), not what a design doc claims.

Reused assets:

- `KOV-2019` (`tests/cli/test_cross_worktree_singleflight.py`) — cross-worktree
  singleflight/publication recovery, reused here only as the *shape* of a
  warm-cache, shared-CAS build measurement. This suite does not re-run that test.
- `KOV-1957` (`tests/object_storage/test_pir_storage.py` and
  `kov1957_pir_drop_storage_test.kova`) — CBPIR drop obligation / storage.dead /
  partial-init fixtures. This suite **does** execute those fixtures verbatim in all
  three modes, and additionally uses the plain `@unique` drop-counter in
  `cleanup.kova`.
- `bench_v051.py` — sample accounting (`p95`, median) for the repeated tiers.

## Modes and what they mean here

| mode | how we run it | what it claims |
| --- | --- | --- |
| Dev | `--opt=0`, `KEEL_FRONTEND_CACHE=1`, `KEEL_CGU_CACHE=1`, `--compiler-dev=fast` (when supported) | edit-loop latency: cold start + single-function edit |
| CI | `--opt=0`, `--format=json` build with fresh `--global-cache-dir` per tier, `KEEL_NAV=1` | deterministic semantics + honest failure |
| Release | `--release` (O3) | optimized semantics, cold start, edit latency |

Neither "Dev" nor "CI" is a distinct binary on this host: the same `kova.exe` runs
all three, so semantics are expected to agree. **Every mismatch is a real failure**
recorded in `matrix.json`; only the performance columns differ.

## Semantics matrix (same commit, identical fixtures)

`semantics.kova` is one fixed program that runs all of the following under every
mode/backend and prints one canonical integer per case:

1. ordinary overflow — `i64.MAX + 1` is expected to trap `arithmetic_overflow`.
2. explicit wrapping — `std.math.arith.wrapping_add` returns the two's-complement
   wrap.
3. negative zero — `-0.0 == 0.0` is true, `1.0 / -0.0 < 0.0`, bit pattern is
   the IEEE-754 sign bit, not `+0`.
4. floating-point reassociation — `(0.1 + 0.2) + 0.3` vs `0.1 + (0.2 + 0.3)`
   are compared bit-for-bit; the test records which one the compiler emits.

The corpus is anchored to `fixed-int-semantics` (`tests/cli/fixed-int-semantics/`) for the
overflow/wrapping pair so downstream can diff it against that authority.

## Resource matrix

Rows are recorded for `(mode, backend)` pairs. Targets are `1 / 8 / 32 / 64`
concurrent *worktree* builds. On this 20-core host:

- 1 and 8 always run.
- 32 and 64 are **attempted** with the same fixed fixtures; a tier that the host
  cannot satisfy (ENOMEM / spawn failure / timeout) is reported as `skipped`
  with the exact reason, never laundered into a cache hit.
- `cold_start` = median wall time of a fresh-cache build of `workload.kova`.
- `single_function_edit` = median wall time for a 1-line edit in `helper.kova`.
- `interface_edit` = median wall time for a signature change that touches one
  caller.
- `concurrent_worktrees` = median wall time of that tier, one project per worktree
  rooted at a separate temporary dir, all sharing one CAS.

This suite **never** substitutes cache-hit rates for semantic equivalence. Distinct
`cache_hit_rate` fields are recorded purely as evidence of the mechanism.

## Baseline + replay

`baseline-v1.json` is refreshed only with `--record`. Each row records
`target_triple`, compiler flags, CPU count, and the exact fixture hashes so
another host can append.

```powershell
$env:KOVA_BIN="C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"
$env:KOVA_STD_DIR="$pwd\std"; $env:KEEL_STD_DIR="$pwd\std"
python -B tests/dev-ci-release/test_matrix.py
python -B tests/dev-ci-release/test_matrix.py --record
```

CTest name: `kova_kov2025_dev_ci_release_matrix`

## Honest gaps

- Tier 32/64 are recorded as skipped when the host refuses them; they are not
  extrapolated.
- The binary reports `x86_64-pc-windows-msvc`; cross-triple rows are absent by design.
- `--compiler-dev` requires a cache directory that the current `--global-cache-dir`
  argument may override; the harness records which one was actually used, not
  which one was requested.
- Persistently failing fixtures (103–109) are recorded with `first_failure`
  instead of `PASS`; the test fails loudly if a fixture that should pass does not.
