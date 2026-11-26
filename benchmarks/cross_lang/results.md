# Keel cross-language and incremental build benchmarks

Measured unloaded on `2026-11-26T12:24:11Z` at revision `cbf13a426f0bbf65a673af01baceaf7c7293ab06` (`cbf13a4`).

- **Host**: Apple M2 Max · 12 logical CPUs · 64 GiB RAM · macOS 27.0.1 (`26A434`) · Darwin 27.0.0 arm64
- **Methodology (B1–B6)**: One warmup and 3 measured rounds per row with rotated execution order; tables report medians of per-round measurements. Reproducible via `bash benchmarks/cross_lang/run_all.sh`.
- **Keel compiler**: `keelc 0.2.0 (stage1 self-hosted)` (`build/macos-arm64-release/keelc`), SHA-256 `c42e53980f7ab61329e02c28242e474af263eeb3dc60fff873c3182cc7017937`
- **Keel runtime archive**: `libkeel_rt.a`, SHA-256 `2fd657071963516643e2e1a15e225bee757adc27edc99f2e118ad576a7cc77c1`
- **Keel std snapshot**: `cbf13a426f0bbf65a673af01baceaf7c7293ab06` (tree `301a0a8f5197b8a935e6bd97cc11c7e9a536038b`) · HTTP adapter `native`
- **Reference toolchains**: `go version go1.27.3 darwin/arm64` · `rustc 1.96.1 (31fca3adb 2026-06-26)` · `Apple clang version 21.0.0 (clang-2100.1.1.101)`

## B1 · Four-worker MPMC fan-in

| Profile | Transfers/s | Wall ms | Peak RSS MiB |
| --- | ---: | ---: | ---: |
| Keel -O3 | 4,811,162 | 20.79 | 2.02 |
| Go | 8,845,676 | 11.30 | 4.66 |
| Rust release | 6,516,427 | 15.35 | 1.98 |
| Apple Clang -O3 | 8,931,496 | 11.20 | 1.70 |

## B2 · Retained-heap request latency

| Profile | P50 µs | P99 µs | P99.9 µs | Max µs | Peak RSS MiB | Go GC cycles |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 17.00 | 25.00 | 46.00 | 135.00 | 259.42 | — |
| Go | 13.83 | 22.83 | 53.46 | 134.58 | 629.89 | 3 |
| Rust release | 14.17 | 21.17 | 40.58 | 127.96 | 259.89 | — |
| Apple Clang -O3 | 17.92 | 25.96 | 43.12 | 157.71 | 259.23 | — |

> **B2 regression fix (`928e2d9` → `cbf13a4`)**: Lowering string indexing to native slice access reduced Keel `-O3` per-request latency from P50 `148.00 µs` / P99 `199.00 µs` / P99.9 `276.00 µs` / Max `1445.00 µs` to P50 `17.00 µs` / P99 `25.00 µs` / P99.9 `46.00 µs` / Max `135.00 µs` (**8.71× P50 speedup**).

## B3 · HTTP/1.1 keep-alive

| Profile | Connections | QPS | P50 µs | P99 µs | P99.9 µs | Errors | Server RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 32 | 69,824 | 391.67 | 1309.83 | 1578.83 | 0 | 4.22 |
| Go | 32 | 72,279 | 383.88 | 1294.92 | 1727.96 | 0 | 19.17 |
| Rust release | 32 | 77,712 | 379.04 | 1043.00 | 1255.75 | 0 | 2.95 |
| Apple Clang -O3 | 32 | 77,758 | 378.54 | 1024.79 | 1180.67 | 0 | 2.81 |
| Keel -O3 | 64 | 60,205 | 929.92 | 2745.17 | 3576.38 | 0 | 6.53 |
| Go | 64 | 77,220 | 730.62 | 2190.42 | 2539.62 | 0 | 19.78 |
| Rust release | 64 | 80,103 | 758.12 | 1717.17 | 2000.29 | 0 | 3.81 |
| Apple Clang -O3 | 64 | 79,797 | 753.33 | 1738.54 | 1994.04 | 0 | 3.88 |

## B4 · Scalar SHA-256, BLAKE3 and Thompson NFA

| Profile | Wall ms | Peak RSS MiB |
| --- | ---: | ---: |
| Keel -O3 | 2.79 | 1.67 |
| Go | 11.79 | 4.36 |
| Rust release | 3.05 | 1.83 |
| Apple Clang -O3 | 3.24 | 1.66 |

## B5 · Dispatch and iteration

| Profile | Dynamic ms | Direct ms | Generator ms | Plain ms | Context ms | Peak RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O0 | 48.01 | 53.03 | 51.84 | 44.52 | 52.28 | 1.72 |
| Keel -O3 | 11.59 | 8.34 | 9.73 | 8.42 | 9.72 | 1.73 |
| Go | 9.94 | 9.78 | 9.84 | 9.77 | — | 4.36 |
| Rust release | 9.84 | 8.41 | 8.36 | 8.38 | — | 1.83 |
| Apple Clang -O3 | 10.48 | 8.47 | 8.43 | 8.37 | — | 1.66 |

## B6 · Cold compile of the B4+B2 program

| Profile | Compile ms | Stripped KiB | SLOC |
| --- | ---: | ---: | ---: |
| Keel -O0 | 72.83 | 85.76 | 362 |
| Keel -O3 | 170.54 | 69.59 | 362 |
| Go | 1,861.50 | 2,308.62 | 307 |
| Rust release | 235.99 | 398.89 | 347 |
| Apple Clang -O3 | 128.73 | 33.32 | 256 |
| Rust debug | 241.22 | 449.50 | 347 |

All measured rounds and warmups passed the workload checks.

## 50-package incremental monorepo and cross-worktree build

Measured via `scripts/bench_incremental_monorepo.py` at revision `cbf13a4` with a shared global CAS cache (`~/.cache/keel` layout): 50 packages, 15,894 source lines (318 LOC/package), 16 parallel CGUs at `-O0`.

| Phase | Cold build | Leaf body edit | Root interface edit | Worktree 2 cold |
| :--- | ---: | ---: | ---: | ---: |
| `wall_ms` | 405.2 | 199.7 | 224.5 | 184.6 |
| `project_resolve_us` | 2064 | 146 | 166 | 148 |
| `load_lex_us` | 35966 | 35341 | 34834 | 35704 |
| `parse_collect_us` | 19741 | 16313 | 15532 | 15846 |
| `comptime_us` | 1355 | 196 | 193 | 209 |
| `sema_emit_kir_us` | 82561 | 76351 | 74667 | 76899 |
| `kir_deserialize_us` | 9147 | 8342 | 8413 | 8167 |
| `llvm_lower_us` | 132739 | 1642 | 69271 | 0 |
| `llvm_codegen_us` | 77131 | 15228 | 44185 | 0 |
| `lld_link_us` | 39921 | 14455 | 13724 | 14452 |
| `cgu_total` | 16 | 16 | 16 | 16 |
| `cgu_hits` | 0 | 15 | 0 | 16 |
| `cgu_misses` | 16 | 1 | 16 | 0 |
| `total_us` | 285226 | 180290 | 204755 | 164948 |

## Factual takeaways

- **Scalar compute and direct dispatch (B4, B5)**: Keel `-O3` finishes B4 in `2.79 ms` (fastest in the cohort; `1.09×` faster than Rust, `1.16×` faster than Apple Clang, `4.23×` faster than Go) and B5 Direct in `8.34 ms` (fastest in the cohort). Implicit `Key[i64]` context lookup runs in `9.72 ms` across 5,000,000 iterations (~`1.94 ns`/lookup).
- **Retained-heap latency and footprint (B2)**: With request allocations scoped to `ArenaMgr`, Keel holds Peak RSS at `259.42 MiB` (matching Rust `259.89 MiB` and C `259.23 MiB`, vs Go `629.89 MiB` with 3 GC cycles) while achieving `17.00 µs` P50 / `25.00 µs` P99 / `46.00 µs` P99.9.
- **Cold compile time and stripped size (B6)**: Keel `-O0` compiles in `72.83 ms` (`3.31×` faster than Rust debug `241.22 ms`, `1.77×` faster than Apple Clang `-O3` `128.73 ms`, and `25.56×` faster than empty-cache Go `1,861.50 ms`). Stripped Keel `-O3` output is `69.59 KiB` (`5.73×` smaller than Rust release `398.89 KiB` and `33.17×` smaller than Go `2,308.62 KiB`).
- **Incremental and multi-worktree builds (50-pkg monorepo)**: Editing a leaf package body reuses `15/16` CGUs from cache (`199.7 ms` wall). A cold build in a second git worktree reuses `16/16` CGUs (`llvm_lower_us = 0`, `llvm_codegen_us = 0`, `184.6 ms` wall).
- **Remaining gaps (B1, B3 c=64, B5 dynamic)**: Keel's MPMC `select` channel (`4.81M/s`) trails Rust (`6.52M/s`), Go (`8.85M/s`), and C (`8.93M/s`). HTTP/1.1 keep-alive at 32 connections (`69,824 QPS`, `4.22 MiB` RSS) is within 3.4% of Go (`72,279 QPS`, `19.17 MiB` RSS), while 64 connections (`60,205 QPS`) still shows scheduler/reactor contention relative to Go (`77,220 QPS`) and Rust/C (`~80K QPS`). Dynamic dispatch in B5 (`11.59 ms`) is ~`1.18×` slower than Rust (`9.84 ms`).
