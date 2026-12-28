# KOV-1997 — GooseDB numeric comparison kernel benchmark (immutable corpus)

Scope: **fixture + benchmark evidence only**. This directory records an independent
comparison-kernel corpus and baseline for the GooseDB columnar evaluation path. It
does **not** edit `compiler/`, `std/`, `runtime/`, or add C++.

Reused assets: the fixture shape follows `tests/kov1990/families/generic.kova`
(handwritten / generic / bounded arms over the four GooseDB element widths) and the
schema envelope follows `tools/baselines/numeric-boundaries/schema-v1.json`
plus the KOV-1990 `reference.json` / budget-record fields
(`KOVA_MONO_MAX_SPECS`, `--emit-analysis` specialization counts). The FastLanes
conversion hot loop is deliberately **out of scope** here; it belongs to KOV-284.

## Layout

| path | purpose |
| --- | --- |
| `corpus.kova` | Immutable hand-authored corpus. Prints canonical rows via `print_i64`; the runner records the `--r14` replay metadata and the batch inputs from the table at the bottom of the file. |
| `kernel.kova` | Drop-in GooseDB numeric comparison kernel (batch loop → `std.math.arith.<lt>` leaf), used for compile-time / code-size / throughput measurement. |
| `baseline-v1.json` | Frozen, machine-readable record (`kova.goosedb.numeric-compare.v1`). Refresh only with `--record` after review. |
| `test_goosedb_numeric.py` | Fast deterministic suite: rebuilds corpus + kernel, checks R14/R21 handoff fields and the throughput/error envelope against the frozen baseline. |

## R14 handoff (recorded in `baseline-v1.json` → `r14`)

Each benchmark row carries, per invocation, the exact batch parameters that a
downstream selector (KOV-211) needs to reproduce the measurement:

- `batch_rows` — number of logical rows in a batch (`3`, `4`, `8`, or `0` for the empty batch).
- `selection` — a selection-vector state in `all` / `none` / `sparse`.
- `null_distribution` — `dense` / `sparse` / `all_null` / `none`, applying to the *values* array only
  (GooseDB null bitmap semantics: a null slot is not a value).
- `conversion_site` — where an i32→i64 widening occurs: `none`, `in_loop`, or `loop_header`.
  Any `in_loop` site is an explicit KOV-284 boundary and is not benchmarked here.
- `replay` — a deterministic object with `seed`, `warmup`, `runs`, `target`, `backend`,
  `optimizer` (opt level), and `filter`, such that two runs with the same object produce the
  same logical rows. The runner never compare-fails on sub-ms throughput noise; see below.

## R21 handoff (recorded in `baseline-v1.json` → `r21`)

Reuses the KOV-1990 compile-budget record shape:

- `compile_budget.env` / `env_default` / `std_baseline_specs`,
- `version` = `kova --version` text,
- `benchmark_schema` = `kova.goosedb.numeric-compare.v1` and the measured phases
  (`parse_us`, `llir_lower_us`, `lld_link_us`, `total_wall_us`).

KOV-284 can read `r21.measurements` offline; it is not required to re-run this suite.

## Measurement protocol

The harness runs the **kernel** (`kernel.kova`) via `kova bench` — the same driver
interface used by GooseDB: rows are produced by `std.testing.bench`, so output is the
standard `bench <name>: <iterations> iterations, <total> ns total, <per_op> ns/op`
syntax. Because `kova bench --json` is *instrumented* (it also samples allocator counters)
the harness reports two numbers:

- `process_ns` — full process wall time from the driver (includes startup; useful for cold start).
- `iterations`, `total_ns` — the in-program batch loop (throughput source of truth).

The comparison rows are also verified by `corpus.kova` output against an **independent
Python oracle** in the test (no compiler coverage code involved). Any mismatch is an
error/delta failure, not a pass.

## Honest gaps

- Windows-only host here: the recorded `target` is `x86_64-pc-windows-msvc`. The runner still
  records a `target` field so another host can append its own row without overwriting this one.
- `--track-alloc` counters are reported by the driver, but the baseline only freezes the
  `heap_alloc_total` field; it is a *release-mode* observation. `--opt=0` measurements
  deliberately omit the counters block.
- The `direct` and `direct-strict` backends were smoke-built but not benchmarked here; that
  cross-backend matrix belongs to KOV-2025.

## Replay

```powershell
$env:KOVA_BIN="C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"
$env:KOVA_STD_DIR="$pwd\std"; $env:KEEL_STD_DIR="$pwd\std"
python -B tests/goosedb-numeric/test_goosedb_numeric.py
python -B tests/goosedb-numeric/test_goosedb_numeric.py --record   # accepted-change only
```

CTest name: `kova_kov1997_goosedb_numeric_benchmark`
