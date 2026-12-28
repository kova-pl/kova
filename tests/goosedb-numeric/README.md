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


## KOV-2043 (211) · compact batch replay

The external reference is `goosedb-kova` at
`5a9925895e51a4769bb2794a267fee3e59006c4d`,
`x/goose/vector/batch.kova` lines 454–506. The standalone [batch fixture](batch.kova)
models the ordered `[]u32` input of `RowVector.take`, `take_shared` and
`gather_selected`. Physical length is `num_rows: usize`. Output length is the
number of entries, including duplicates. The separate `SelectivityVector`
filter API and storage engine are outside this test. No external checkout is
needed or modified. This evidence covers the local fixed-width model only.

Conversion sites and invariants

- Setup checks signed row count → `usize` and selected positions → `u32`
  with `builtin.try_to`. Only positions need to fit in 32 bits.
- Validation checks slice lengths → `usize`, validity length, logical length →
  `i64` for hit accounting and each widened index against physical length.
  `checked_mul` guards physical and gathered i64 byte spans (8 bytes each)
  and compact index storage (4 bytes each). These span guards are local
  checks for the fixed-width fixture.
- The loop borrows the validated buffers. Each lookup widens `u32` →
  `usize` losslessly. A physical validity flag gates the comparison.
  Trace output additionally widens the index to `i64`.
- Boundary assertions cover empty input, selection on empty input, mismatched
  masks, duplicate null and valid rows, a late index equal to length and a
  maximum index. Synthetic counts exercise negative input, the u32 limit,
  the next count on wide targets, signed overflow and the last safe and
  first overflowing 8-byte spans without allocating large buffers.

### Replay and observed results

From the repository root with `KOVA_BIN` pointing at the stage1 executable

```sh
export KOVA_SOURCE_ROOT="$PWD" KOVA_STD_DIR="$PWD/std"
export KEEL_FRONTEND_CACHE=0 KEEL_CGU_CACHE=0
python3 -B tests/goosedb-numeric/test_goosedb_numeric.py
python3 -B tests/goosedb-numeric/test_goosedb_batch.py
```

CTest names are `kova_kov1997_goosedb_numeric_perf` and
`kova_kov2043_goosedb_batch`. The second runner prints JSON with raw timings.
On macOS 27.0.1 arm64, Kova 0.5.0 stage1, Python 3.9.6, the original six
tests passed. The new test compared 18,432 ordered (index, signed value,
result) triples with zero differences across the fixture, a temporary
instrumented copy of KOV-1997 and Python. Result codes are -1 for null,
0 for false and 1 for true. All twelve hit totals also matched.

| Selection | Rows per mask | No nulls | Dense | Sparse | All null |
| --- | ---: | ---: | ---: | ---: | ---: |
| all | 4096 | 2042 | 1022 | 1917 | 0 |
| none | 0 | 0 | 0 | 0 | 0 |
| sparse | 512 | 252 | 252 | 127 | 0 |

Both measured binaries used `--opt=2`, seed `0x5eed1234`, 4096 rows,
all selected, no nulls, signed comparison against zero. Compile wall time
includes linking with separate fresh global cache directories. After one
warmup, each of three processes timed 64 batches. Throughput uses the median
total. Peak RSS is the maximum child high-water mark across those processes
via `wait4` on macOS/Linux (JSON null elsewhere).

| Series | Compile ms | Three totals (µs) | Rows/s | Peak RSS bytes |
| --- | ---: | --- | ---: | ---: |
| goosedb.compare.i64 | 850.1 | 4217, 3047, 4221 | 62,163,623 | 2,146,304 |
| goosedb.batch.i64 | 857.9 | 1508, 435, 1186 | 221,032,040 | 2,162,688 |

The original kernel evaluates selection and null modes in the loop. The
gather benchmark prepares and validates indices and flags before timing.
RSS includes setup and all series in each executable, including the original
unsigned and trait series. Short samples vary substantially. These numbers
cannot isolate conversion cost or predict engine performance.
