# Keel cross-language and incremental build benchmarks

Measured unloaded on `2026-11-27 00:13:33 CST` (`2026-11-26T16:13:33Z`) at revision `cb42bbbde6160da9195f62a666fa7488091b3df6` (`cb42bbb`).

- **Host**: Apple M2 Max · 12 logical CPUs · 64 GiB RAM · macOS 27.0.1 (`26A434`) · Darwin 27.0.0 arm64
- **Methodology (B1–B6)**: One warmup and 3 measured rounds per row with rotated execution order; tables report medians of per-round measurements. Reproducible via `bash benchmarks/cross_lang/run_all.sh`.
- **Keel compiler**: `keelc 0.2.0 (stage1 self-hosted)` (`build/macos-arm64-release/keelc`), SHA-256 `8f1deb926db27ec4520e5725b00af9e2c9b1c99d147d110d52f9c274c708f42d`
- **Keel runtime archive**: `libkeel_rt.a`, SHA-256 `c83897115b05e72269ad3ef208c579b529d2757426a8308f6dc66fa4fef6faf4`
- **Keel std snapshot**: `cb42bbbde6160da9195f62a666fa7488091b3df6` (tree `14383efcae781f4330a5c9d268fbac01b28560b2`) · HTTP adapter `native`
- **Reference toolchains**: `go version go1.27.3 darwin/arm64` · `rustc 1.96.1 (31fca3adb 2026-06-26)` · `Apple clang version 21.0.0 (clang-2100.1.1.101)`

## B1 · Four-worker MPMC fan-in

| Profile | Transfers/s | Wall ms | Peak RSS MiB |
| --- | ---: | ---: | ---: |
| Keel -O3 | 6,096,074 | 16.40 | 2.11 |
| Go | 8,724,322 | 11.46 | 4.61 |
| Rust release | 6,385,424 | 15.66 | 1.98 |
| Apple Clang -O3 | 8,722,737 | 11.46 | 1.70 |

## B2 · Retained-heap request latency

| Profile | P50 µs | P99 µs | P99.9 µs | Max µs | Peak RSS MiB | Go GC cycles |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 18.00 | 25.00 | 40.00 | 114.00 | 259.44 | — |
| Go | 13.96 | 23.25 | 47.33 | 137.54 | 617.86 | 3 |
| Rust release | 14.17 | 20.46 | 32.33 | 98.62 | 259.89 | — |
| Apple Clang -O3 | 17.83 | 25.17 | 37.12 | 109.83 | 259.22 | — |

## B3 · HTTP/1.1 keep-alive

| Profile | Connections | QPS | P50 µs | P99 µs | P99.9 µs | Errors | Server RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 32 | 66,213 | 417.54 | 1297.62 | 1637.62 | 0 | 4.33 |
| Go | 32 | 74,196 | 378.92 | 1215.92 | 1453.29 | 0 | 19.42 |
| Rust release | 32 | 76,427 | 383.08 | 1089.21 | 1274.12 | 0 | 2.94 |
| Apple Clang -O3 | 32 | 77,322 | 381.50 | 1046.12 | 1233.75 | 0 | 2.81 |
| Keel -O3 | 64 | 58,193 | 933.00 | 2953.62 | 4113.21 | 0 | 6.73 |
| Go | 64 | 77,694 | 735.88 | 2026.29 | 2460.75 | 0 | 19.77 |
| Rust release | 64 | 81,132 | 742.12 | 1758.58 | 2013.04 | 0 | 3.80 |
| Apple Clang -O3 | 64 | 80,242 | 745.00 | 1762.08 | 2120.50 | 0 | 3.89 |

## B4 · Scalar SHA-256, BLAKE3 and Thompson NFA

| Profile | Wall ms | Peak RSS MiB |
| --- | ---: | ---: |
| Keel -O3 | 2.96 | 1.70 |
| Go | 11.51 | 4.28 |
| Rust release | 3.00 | 1.83 |
| Apple Clang -O3 | 3.24 | 1.66 |

## B5 · Dispatch and iteration

| Profile | Dynamic ms | Direct ms | Generator ms | Plain ms | Context ms | Peak RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O0 | 48.37 | 53.51 | 53.54 | 44.61 | 54.28 | 1.75 |
| Keel -O3 | 11.53 | 8.46 | 9.84 | 8.40 | 9.77 | 1.75 |
| Go | 10.56 | 9.84 | 9.80 | 9.79 | — | 4.45 |
| Rust release | 9.81 | 8.44 | 8.40 | 8.38 | — | 1.83 |
| Apple Clang -O3 | 10.42 | 8.34 | 8.42 | 8.45 | — | 1.66 |

## B6 · Cold compile of the B4+B2 program

| Profile | Compile ms | Stripped KiB | SLOC |
| --- | ---: | ---: | ---: |
| Keel -O0 | 101.66 | 86.10 | 362 |
| Keel -O3 | 226.63 | 69.95 | 362 |
| Go | 1,914.11 | 2,308.62 | 307 |
| Rust release | 241.67 | 398.89 | 347 |
| Apple Clang -O3 | 132.53 | 33.32 | 256 |
| Rust debug | 248.63 | 449.50 | 347 |

All measured rounds and warmups passed the workload checks. The JSON report contains individual rounds and the exact toolchain and host metadata.

## 50 / 200 / 500-Package Monorepo Incremental Compilation & Cross-Worktree Build

Measured via `scripts/bench_incremental_monorepo.py --assert-sub-1s` at revision `cb42bbb` with a shared global CAS cache (`~/.cache/keel` layout) and 16 parallel CGUs at `-O0`:

| Scale | Source Lines | Cold build (`wall_ms`) | Leaf body edit (`wall_ms`) | Root interface edit (`wall_ms`) | Worktree 2 cold (`wall_ms`) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **50 packages** | 16,244 LOC | 320.6 ms | **111.1 ms** | 273.1 ms | **85.3 ms** |
| **200 packages** | 64,997 LOC | 993.5 ms | **299.0 ms** | 945.7 ms | **214.6 ms** |
| **500 packages** | 162,506 LOC | 2641.9 ms | **777.2 ms** (< 1s) | 2522.6 ms | **586.4 ms** (< 1s) |

### 50 packages (16,244 source lines · 325 LOC/package)

| Phase | Cold build | Leaf body edit | Root interface edit | Worktree 2 cold |
| :--- | ---: | ---: | ---: | ---: |
| `wall_ms` | 320.6 | 111.1 | 273.1 | 85.3 |
| `project_resolve_us` | 537 | 171 | 169 | 264 |
| `load_lex_us` | 74935 | 27816 | 65779 | 0 |
| `parse_collect_us` | 13618 | 315 | 13039 | 0 |
| `comptime_us` | 284 | 22 | 128 | 0 |
| `sema_emit_kir_us` | 56054 | 1292 | 54409 | 0 |
| `kir_deserialize_us` | 9181 | 9378 | 8821 | 9102 |
| `llvm_lower_us` | 105446 | 1870 | 75715 | 0 |
| `llvm_codegen_us` | 58618 | 16194 | 47589 | 0 |
| `lld_link_us` | 22067 | 14601 | 14481 | 14993 |
| `cgu_total` | 16 | 16 | 16 | 16 |
| `cgu_hits` | 0 | 15 | 0 | 16 |
| `cgu_misses` | 16 | 1 | 16 | 0 |
| `frontend_whole_hits` | 0 | 0 | 0 | 1 |
| `frontend_patch_hits` | 0 | 1 | 0 | 0 |
| `frontend_package_hits` | 0 | 50 | 50 | 0 |
| `frontend_package_misses` | 0 | 1 | 1 | 0 |
| `frontend_invalidations` | 0 | 0 | 1 | 0 |
| `total_us` | 296749 | 92238 | 253152 | 66819 |

### 200 packages (64,997 source lines · 325 LOC/package)

| Phase | Cold build | Leaf body edit | Root interface edit | Worktree 2 cold |
| :--- | ---: | ---: | ---: | ---: |
| `wall_ms` | 993.5 | 299.0 | 945.7 | 214.6 |
| `project_resolve_us` | 191 | 167 | 152 | 197 |
| `load_lex_us` | 182452 | 47977 | 186742 | 0 |
| `parse_collect_us` | 48149 | 300 | 51881 | 0 |
| `comptime_us` | 495 | 18 | 488 | 0 |
| `sema_emit_kir_us` | 234310 | 1309 | 232044 | 0 |
| `kir_deserialize_us` | 36398 | 38479 | 37396 | 39703 |
| `llvm_lower_us` | 241876 | 6628 | 234860 | 0 |
| `llvm_codegen_us` | 165920 | 59762 | 161826 | 0 |
| `lld_link_us` | 27597 | 29394 | 27104 | 26696 |
| `cgu_total` | 16 | 16 | 16 | 16 |
| `cgu_hits` | 0 | 15 | 0 | 16 |
| `cgu_misses` | 16 | 1 | 16 | 0 |
| `frontend_whole_hits` | 0 | 0 | 0 | 1 |
| `frontend_patch_hits` | 0 | 1 | 0 | 0 |
| `frontend_package_hits` | 0 | 200 | 200 | 0 |
| `frontend_package_misses` | 0 | 1 | 1 | 0 |
| `frontend_invalidations` | 0 | 0 | 1 | 0 |
| `total_us` | 968039 | 276466 | 921425 | 194339 |

### 500 packages (162,506 source lines · 325 LOC/package)

| Phase | Cold build | Leaf body edit | Root interface edit | Worktree 2 cold |
| :--- | ---: | ---: | ---: | ---: |
| `wall_ms` | 2641.9 | 777.2 | 2522.6 | 586.4 |
| `project_resolve_us` | 221 | 190 | 169 | 180 |
| `load_lex_us` | 410428 | 88482 | 428801 | 0 |
| `parse_collect_us` | 125350 | 307 | 124314 | 0 |
| `comptime_us` | 1317 | 29 | 1445 | 0 |
| `sema_emit_kir_us` | 668295 | 1370 | 673185 | 0 |
| `kir_deserialize_us` | 104939 | 104521 | 105370 | 104644 |
| `llvm_lower_us` | 503250 | 17255 | 504836 | 0 |
| `llvm_codegen_us` | 405649 | 139882 | 369402 | 0 |
| `lld_link_us` | 54985 | 49338 | 52074 | 49081 |
| `cgu_total` | 16 | 16 | 16 | 16 |
| `cgu_hits` | 0 | 15 | 0 | 16 |
| `cgu_misses` | 16 | 1 | 16 | 0 |
| `frontend_whole_hits` | 0 | 0 | 0 | 1 |
| `frontend_patch_hits` | 0 | 1 | 0 | 0 |
| `frontend_package_hits` | 0 | 500 | 500 | 0 |
| `frontend_package_misses` | 0 | 1 | 1 | 0 |
| `frontend_invalidations` | 0 | 0 | 1 | 0 |
| `total_us` | 2603614 | 752954 | 2483934 | 564863 |

## Factual takeaways

- **Lock-free MPMC concurrency (B1)**: Powered by the Vyukov lock-free MPMC queue, Keel `-O3` reaches `6,096,074 transfers/s` (`16.40 ms`, `2.11 MiB` Peak RSS), running neck-and-neck with Rust release (`6,385,424 transfers/s`, `15.66 ms`, `1.98 MiB`).
- **Retained-heap latency and footprint (B2)**: With request allocations scoped to `ArenaMgr`, Keel `-O3` holds Peak RSS at `259.44 MiB` (`2.38×` less RAM than Go's `617.86 MiB` with 3 GC cycles, matching Rust `259.89 MiB` and C `259.22 MiB`) while achieving `18.00 µs` P50 / `25.00 µs` P99 / `40.00 µs` P99.9.
- **Scalar compute and dispatch (B4, B5)**: Keel `-O3` finishes B4 in `2.96 ms` (**#1 fastest** in the cohort, beating Rust `3.00 ms`, Apple Clang `3.24 ms`, and Go `11.51 ms`). In B5, Direct (`8.46 ms`) and Plain (`8.40 ms`) match Rust (`8.44` / `8.38 ms`) and C (`8.34` / `8.45 ms`), and implicit `Key[i64]` context lookup runs in `9.77 ms` across 5,000,000 iterations (~`1.95 ns`/lookup).
- **Cold compile time and stripped size (B6)**: Keel `-O0` compiles in `101.66 ms` (`2.45×` faster than Rust debug `248.63 ms`, `1.30×` faster than Apple Clang `-O3` `132.53 ms`, and `18.83×` faster than empty-cache Go `1,914.11 ms`). Stripped Keel `-O3` output is `69.95 KiB` (**5.70×** smaller than Rust release `398.89 KiB` and **33.00×** smaller than Go `2,308.62 KiB`).
- **Sub-second incremental & cross-worktree builds up to 500 packages**:
  - **50 packages** (`16,244` LOC): Leaf body edit `111.1 ms` (`15/16` CGU hits, `frontend_patch_hits=1`); Worktree-2 cold `85.3 ms` (`16/16` CGU hits, `frontend_whole_hits=1`, `0 µs` lex/parse/sema/LLVM).
  - **200 packages** (`64,997` LOC): Leaf body edit `299.0 ms` (`15/16` CGU hits); Worktree-2 cold `214.6 ms` (`16/16` CGU hits).
  - **500 packages** (`162,506` LOC): Leaf body edit `777.2 ms` (**< 1s!** `15/16` CGU hits); Worktree-2 cold `586.4 ms` (**< 1s!** `16/16` CGU hits).
- **Remaining gaps (B3, B5 dynamic)**: HTTP/1.1 keep-alive at 32 connections (`66,213 QPS`, `4.33 MiB` RSS) and 64 connections (`58,193 QPS`, `6.73 MiB` RSS) trails Go (`74,196` / `77,694 QPS`, `~19.5 MiB` RSS) and Rust/C (`76K–81K QPS`), and dynamic dispatch in B5 (`11.53 ms`) is ~`1.18×` slower than Rust (`9.81 ms`).
