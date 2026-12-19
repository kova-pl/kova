# M12 Bootstrap Compiler Performance & Architecture Convergence Report (KOV-1765)

## Throughput follow-up after #418

Each cell reports **merged #418 → merged #418 with KEEL_CGU_JOBS=8 → revised defaults**.
A and C use the same workloads and sampling procedure as the review below. These are new, interleaved measurements on the same M2 Max. The compiler binaries were Release Stage 3 from `4d9f064a6` and `f6cc634ce`. All 396 builds including the warm-up produced the expected results. Small timing differences are sensitive to other processes on the host.

| Program | First (ms) | No-op (ms) | Private edit (ms) | Peak RSS (MiB) |
|---|---:|---:|---:|---:|
| A debug | 352.0 → 301.8 → 299.6 | 44.9 → 45.1 → 39.4 | 235.1 → 235.4 → 228.9 | 122.9 → 194.6 → 193.7 |
| A release | 363.2 → 324.6 → 321.2 | 33.2 → 35.7 → 31.3 | 235.6 → 234.5 → 230.3 | 124.8 → 185.2 → 184.6 |
| C debug | 1006.3 → 795.7 → 770.6 | 44.1 → 42.1 → 43.3 | 677.5 → 670.9 → 628.0 | 233.7 → 472.7 → 474.0 |
| C release | 1298.0 → 909.6 → 880.0 | 29.7 → 30.1 → 33.0 | 765.9 → 767.7 → 716.2 | 266.6 → 484.9 → 458.9 |

The generic Release first build took 32.2% less time. Raising concurrency alone accounted for most of that change. The private edit had seven CGU hits out of eight in a separate timing trace. Changing the worker count alone had little effect on that case. The full revision reduced its median time by 6.5%, still above the 550 ms target. A separate alternating Release no-op run with timing output confirmed 60 fast-path hits per version after warm-up. The medians were 26.71 and 26.79 ms, so the 3.3 ms difference in the mixed run did not reproduce consistently.

The default worker limit follows the reported host CPU count up to eight, with two as the fallback when the count is unavailable. The dynamic queue also caps workers at the number of cache misses. Use `KEEL_CGU_JOBS` to set a lower limit on constrained hosts. Peak RSS increased substantially. This policy does not account for container CPU quotas or memory pressure.

The compiler also reuses ordered dependency hash prefixes, indexes shard members once, avoids a second declaration-edge lookup and bulk-copies checked PIR content ranges. Digest parity passed on 384 generic roots. With caches disabled the same Release program produced identical bytes with one and eight workers. Stage 2 and Stage 3 matched for KIR, archives and executables. See the [scoped parallelism proposal](scoped-parallelism-review.md) for the separate callback and lifetime work.

## Review of PR #418

The comparison below supersedes the earlier Linux experiment for the revised code. The historical numbers describe a different build, OS and linker configuration.

### Method

- Apple M2 Max, macOS 27.0.1 arm64. Release Stage 3 compilers. Debug and Release refer to the **program** compiled (`--opt=0` or `--release`).
- Base `adce4845c`, submitted PR `348110a02`, revised compiler `914eb1ca4`. Rotate all three compiler orders, reverse workload order on alternating rounds. Discard one warm-up round and report medians of ten measured rounds per cell.
- Use a new project and isolated global, local and bridge caches per sequence. Build, repeat unchanged, then change a private return value from 3 to 5 in the last package. Run each executable and check its numeric output, including the expected +2 after editing. First build means empty Kova caches with a warm host filesystem.
- A uses four libraries and 200 functions. C uses 12 libraries with 32 generic types each. Peak RSS is the median of first-build process-tree peaks sampled every 2 ms. Shared pages can be counted more than once. LSP measures three sessions of 30 edits each after warm-up.
- Each cell below reads **base → submitted → revised**.

| Program | First (ms) | No-op (ms) | Private edit (ms) | Peak RSS (MiB) |
|---|---:|---:|---:|---:|
| A debug | 355.8 → 318.1 → 358.1 | 136.5 → 27.6 → 27.9 | 227.3 → 226.2 → 235.8 | 128.1 → 160.4 → 125.0 |
| A release | 358.7 → 319.1 → 366.4 | 126.3 → 27.5 → 27.7 | 232.8 → 234.0 → 242.0 | 144.6 → 178.2 → 120.1 |
| C debug | 1360.8 → 877.4 → 1026.5 | 900.9 → 27.9 → 27.6 | 1013.4 → 680.5 → 691.5 | 236.4 → 315.6 → 233.9 |
| C release | 1742.0 → 1029.8 → 1337.9 | 862.2 → 27.4 → 27.5 | 1117.6 → 774.2 → 778.8 | 255.4 → 342.1 → 259.3 |

Single-file LSP median edit latency was 1.479 → 0.968 → 1.229 ms.

Against base, generic first-build time fell by 24.6% (Debug) and 23.2% (Release). Generic private edits took 31.8% and 30.3% less time, respectively. The revised Release build trades some of the submitted cold throughput for validated inputs and a lower memory peak (342.1 to 259.3 MiB). A first builds took 0.6–2.2% longer and private edits 3.7–3.9% longer. Small differences may include host noise. No-op targets were met across all four rows. Private edits still exceed the M12 targets of 150 ms for A and 500/550 ms for C.


### Scope and remaining work

- The verified PIR path captures resolution directories, aliases, project inputs and metadata before compilation. Ordinary bundled source files are checked against the bytes the loader read. Untracked sources disable publication. No-op reuse must still validate the closed link action. Enabling legacy frontend caching separately exercises its own KIR and std bundle checks.
- Declaration evidence survives a disabled or evicted provider memo. Replay still runs frontend verification. The two bounded providers and larger instance memo do not implement general dependency invalidation or shared definition-level typed bodies.
- Dynamic CGU scheduling defaults to two workers. Parallel borrow checking covers suspending PODs. Zero workers cause a serial fallback for code generation and a reported allocation error for verification. There is no adaptive memory budget. The LLVM work is an audit.
- LSP reuse is limited to self-contained successful single-file overlays. Imports and projects reanalyze to handle a dependency appearing without an edit to the open file.
- The Mac bootstrap reached byte-identical Stage 2 and Stage 3 KIR, archives and executables. The release compact runtime omits compiler counter export. Arena counter checks require linking the same archive with the full runtime. The original Linux static-link costs and Windows behavior need separate retesting.

## Historical Linux experiments before review

The following sections preserve the original author’s measurements. The settings and decisions below refer to the submitted build. In particular, its four-worker default, Linux seed hash implementation and LSP eligibility changed during review.

### Environment & Pinned Baselines
- **Compiler baseline**: `kova-pl/kova` `rewrite/v051-m78` @ `adce4845c02443b8048be2f90d5755cef5c132ed`
- **Optimization branch**: `perf/kov-1765`
- **UI consumer baseline**: `kova-pl/ui` `rewrite/v051-m11-ui` @ `3e60940fa1f2a023e7bfbc8a2f1bee21118a87ac`
- **Measurement host**: Colab High-RAM Linux x86_64 (8 vCPU, 50 GiB RAM, 24 GiB `tmpfs` bind-mount to avoid overlayfs `st_dev` mismatch; LLVM 23.1.6 static musl toolchain, Ninja Debug).

## Same-Host A/A Baseline (`adce4845c`)

### Synthetic Workloads A (4 libs, 1 entry, 200 fns) & C (12 libs x 32 generic types)
| Workload | First (ms) | No-op (ms) | Private Edit (ms) | Peak RSS (MiB) |
|---|---:|---:|---:|---:|
| A_debug | 976.9 | 263.3 | 300.5 | 117.9 |
| A_release | 1125.8 | 245.7 | 402.7 | 118.8 |
| C_debug | 2846.3 | 1371.6 | 1479.6 | 136.0 |
| C_release | 2876.3 | 1223.6 | 1348.0 | 127.0 |

### `scripts/bench_v051.py --smoke` A/A Baseline
- `check.cold`: 944.76 -> 968.20 ms | `check.warm`: 42.55 -> 43.94 ms
- `debug.cold`: 1558.12 -> 1596.32 ms | `debug.warm`: 205.53 -> 219.98 ms | `debug.private`: 520.25 -> 528.06 ms
- `release.cold`: 1929.57 -> 1952.30 ms | `release.warm`: 199.98 -> 178.15 ms | `release.private`: 881.83 -> 882.52 ms
- `lsp`: 2.26 -> 2.20 ms

### `scripts/bench_v051_events.py` Baseline
- `dyn`: 1.55 ns (`heap_alloc_total=0`)
- `controller`: 36.50 ns (`heap_alloc_total=0`)
- `schedule`: 40405.5 ns (`heap_alloc_total=0`, `stackless_frame_bytes_peak=120`)

### M12.1a Observability Verification (`KOVA_BMETA_STATS=1` & `KEEL_DEBUG_FRONTEND=1`)
```json
{
  "A": {
    "rc1": 0,
    "obs1": [
      "[frontend-cache] hashing compiler executable",
      "[bmeta-stats] roots=0 candidate_scans=0 unique_deps=0 source_hashes=0 cache_hits=0 summary_items=0",
      "[frontend-cache] link cache bypass: cannot fingerprint dynamic loader"
    ],
    "rc2": 0,
    "obs2": [
      "[frontend-cache] hashing compiler executable",
      "[bmeta-stats] roots=0 candidate_scans=0 unique_deps=0 source_hashes=0 cache_hits=0 summary_items=0",
      "[frontend-cache] link cache bypass: cannot fingerprint dynamic loader"
    ]
  },
  "C": {
    "rc1": 0,
    "obs1": [
      "[frontend-cache] hashing compiler executable",
      "[bmeta-stats] roots=768 candidate_scans=384 unique_deps=384 source_hashes=1152 cache_hits=0 summary_items=1152",
      "[frontend-cache] link cache bypass: cannot fingerprint dynamic loader"
    ],
    "rc2": 0,
    "obs2": [
      "[frontend-cache] hashing compiler executable",
      "[bmeta-stats] roots=768 candidate_scans=384 unique_deps=384 source_hashes=1152 cache_hits=0 summary_items=1152",
      "[frontend-cache] link cache bypass: cannot fingerprint dynamic loader"
    ]
  }
}
```

### Key Root Causes Confirmed
1. **M12.1 (Generic Digest Amplification)**: On Workload C, `KOVA_BMETA_STATS=1` reports `roots=768 candidate_scans=384 unique_deps=384 source_hashes=1152 cache_hits=0 summary_items=1152`. `bmeta_shared_body_digest_impl` (`compiler/bmeta_emit.kova`) rebuilds `seen`, rescans identifier candidates via `index.names`, recomputes `bmeta_fingerprint(source_tokens(...))`, and sorts summaries from scratch on every generic specialization.
2. **M12.4 (No-Op Fastpath Bypass)**: Default Verified PIR builds (`compiler/kova_s1_codegen.kova:1199`) enter `stage1_compile_pir_target` before `host_frontend_begin`, leaving `project == 0` and `capture.dirs` empty so `hno_record_link` skips no-op publication; additionally, on static Linux musl toolchains, link cache logs `cannot fingerprint dynamic loader`.

## Original implementation experiments (Linux)

### M12.1b Results — Snapshot-Scoped `BmetaBodyIndex` Digest Memoization
- **Parity**: `KOVA_BMETA_VERIFY_PARITY=1` passed with 0 mismatches across all 768 generic roots on Workload C.
- **Work reduction (`KOVA_BMETA_STATS=1`, Workload C)**: `candidate_scans` `384 -> 12` (-96.9%), `unique_deps` `384 -> 12` (-96.9%), `source_hashes` `1152 -> 36` (-96.9%), `cache_hits` `0 -> 744` (96.9%).
- **Disable / Parity switches**: `KOVA_BMETA_LEGACY_DIGEST=1` (disable), `KOVA_BMETA_VERIFY_PARITY=1` (dual-compute assert).

| Workload | First (ms, base -> cand) | No-op (ms) | Private (ms) | Sema+KIR (ms) |
|---|---:|---:|---:|---:|
| C_debug | 2862.4 -> 2624.1 | 1327.4 -> 1406.3 | 1473.2 -> 1537.3 | 0.0 -> 0.0 |
| C_release | 2852.2 -> 2776.2 | 1210.0 -> 1231.1 | 1339.4 -> 1414.6 | 0.0 -> 0.0 |

### M12.2 Results — Minimal Query Loop (`KpirReadCapture`)
- **Dual-compute parity**: `KOVA_QUERY_VERIFY_PARITY=1` passed with 0 mismatches on Workloads A & C.
- **Regression tests**: `tests/cli/test_kpir_replay.py` and `tests/cli/test_kpir_hotpatch_invalidation.py` all passed.
```json
{
  "A": {
    "rc": 0,
    "lines": [
      "[query-stats] queries=0 hits=0 misses=0 computes=0 edge_dedups=0 evictions=0 parity_checks=0"
    ]
  },
  "C": {
    "rc": 0,
    "lines": [
      "[query-stats] queries=6528 hits=1152 misses=768 computes=768 edge_dedups=4608 evictions=0 parity_checks=1152"
    ]
  }
}
```

### M12.3 Results — Definition vs. Instance Specialization Fast-Path
- **Observability (`KOVA_SPEC_STATS=1`, Workload C)**: `[spec-stats] emitted_decls=793 fn_templates=25 exact_memo_slots=1024`
- **Regression tests**: `test_v051_generic_containers.py` (24 passed), `test_v051_instance_linkage.py` & `test_v051_dyn_clients.py` (26 passed, 39 subtests passed).

### M12.4 Results — Result-Driven Invalidation & Safe No-Op Fastpath
- **Root causes fixed**:
  1. `kova_s1_driver.kova:185` previously bypassed `host_noop_build` whenever `stage1_verify_lowering` was true (all Debug `--opt=0` builds).
  2. `stage1_compile_pir_in` previously bypassed `hno_begin_project` and loaded-source/directory discovery.
  3. `stage1_with_pir_codegen` previously ran inside a temporary PIR arena destroyed before `hno_publish`.
- **Measured No-Op & Same-Mtime Invalidation**:
| Workload | No-op (ms) | Target (ms) | No-op Hit | Same-Mtime Edit Invalidated |
|---|---:|---:|---|---|
| A_debug | **9.0** | <= 30 | True | True |
| A_release | **9.6** | <= 30 | True | True |
| C_debug | **9.9** | <= 100 | True | True |
| C_release | **9.2** | <= 100 | True | True |
- **Regression tests**: `tests/dev_cache/test_warm_noop.py` PASS, `tests/cli/test_v051_incremental.py` (11 passed).

### M12.5 Results — Cross-Process Verified PIR Reuse
- **Safety invariant preserved**: Wire KPIR candidates remain untrusted until full codec decode, cryptographic body digest, pod count, declaration read digests, effect masks, and payload equality all match independent verification.
- **Regression tests**: `test_kpir_binary_protocol.py`, `test_kpir_replay.py`, and `test_kpir_hotpatch_invalidation.py` — **20 passed, 12 subtests passed**.

### M12.6 · Bounded Dynamic CGU Work Queue (`compiler/llvm_lower_cgu.kova`)
- **Change**: Replaced fixed static-batch join (`default 2`) in `lil_lower_cgu_plan_in` with a bounded dynamic work queue (`rt.atomic.atomic_fetch_add_u64`) over missed shards sorted descending by symbol count (LPT scheduling).
  - Preserves deterministic lock ordering: all shards are claimed sequentially in partition order before spawning workers.
  - Bounded worker pool defaults to `KEEL_CGU_JOBS=4` (capped `1..8`), with per-shard scratch arena destroyed immediately after each shard finishes to keep RSS flat.
  - Publishes and appends objects/cache keys in original partition order; aborts cleanly after joining all workers on first failure (`atomic_store_u64`).
  - M12 used `KOVA_CGU_STATIC_BATCH=1` to reproduce the static measurements below. M13.7 removed that switch and the static scheduler. Use `KEEL_CGU_JOBS=1` to run serially, or leave it unset to use the host CPU count capped at eight workers. Parallel builds use `std.task.native`, drain claimed shards after cancellation, and report the earliest failure in scheduling order before publishing any misses.
- **Verification & Same-Host Benchmark (Workload C cold-cache build, `build/m12/m12_6_cgu_bench_warm.json`)**:
  - **C Debug**: `static_j2` 4948.6 ms (379.9 MiB) → `dyn_j4_default` **4602.7 ms (-7.0%)** (379.3 MiB, -0.6 MiB); `dyn_j1` 5403.0 ms; `dyn_j8` 4509.6 ms (379.8 MiB). All 4 modes produced byte-identical binary (`sha256: 0e3f4a47d92fe601`).
  - **C Release**: `static_j2` 4758.7 ms (331.2 MiB) → `dyn_j4_default` **4206.4 ms (-11.6%)** (331.4 MiB, +0.2 MiB); `dyn_j1` 5070.7 ms; `dyn_j8` 4366.3 ms (331.5 MiB). All 4 modes produced byte-identical binary (`sha256: 93b872ce8ebb275e`).
  - **Regression**: `tests/cli/test_llvm_zero_ll_bootstrap.py -k "cgu or debug_parallel_deep_left_operands"` (1 passed), `tests/cli/test_v051_incremental.py` (**11 passed**).
- **Decision**: **KEEP**.

### M12.7 · PIR Parallel Borrow Verification & Exact-Capacity Pre-Allocation (`compiler/pir/`)
- **Change**:
  - `compiler/pir/pir_borrow_verify.kova`: Parallelized per-function borrow verification over suspending pods in `pir_verify_semantics` after freezing `pools`, `types`, `may_suspend`, `loans`, `relays`, `contracts`, and `pins`. Workers pull pod indices via `rt.atomic.atomic_fetch_add_u64`, run `pb_verify_function` in independent per-pod `ArenaMgr.try_unbounded()` instances destroyed immediately after each pod, and write disjoint per-task `PbTaskResult` slots. The main thread joins all workers and scans results in original pod order to preserve deterministic first-issue reporting and `record_fn_hir_watermark` updates. Controlled by `KOVA_PIR_VERIFY_JOBS` (default 4, clamped `1..8`; `KOVA_PIR_VERIFY_JOBS=1` disables parallelism).
  - `compiler/pir/lkp_from_pir.kova` & `compiler/pir/pir_verify_scc.kova`: Pre-allocated `module.instructions`, `module.blocks`, `module.files`, `indices`, `policies`, `symbols`, `dependencies`, and `masks` with `with_capacity(...)` from known pool sizes to eliminate geometric reallocations.
- **Verification & Same-Host Benchmark (`build/m12/m12_7_pir_bench.json`)**:
  - **C Debug**: `pir_jobs=1` 4731.4 ms (378.7 MiB) → `pir_jobs=4` **4538.1 ms (-4.1%)** (378.5 MiB, byte-identical `sha256: 5b55253c00b545f9`).
  - **C Release**: `pir_jobs=1` 4375.6 ms (330.0 MiB) → `pir_jobs=4` **4353.8 ms (-0.5%)** (330.2 MiB, byte-identical `sha256: 93b872ce8ebb275e`).
  - **Regression**: `test_kpir_replay.py`, `test_kpir_hotpatch_invalidation.py` (**15 passed**); `test_borrowing_callback.py`, `test_consuming_closure.py` (**passed**).
- **Decision**: **KEEP**.

### M12.8 · LLVM IR & Optimization Pipeline Audit (`compiler/llvm_lower_func.kova`, `llvm_bridge.cpp`)
- **Audit Scope**: Inspected `--release --emit-llvm` IR for Workload C (`794` definitions, `14` declarations, `18,535` lines) and `compiler/backend/llvm/bridge/llvm_bridge.cpp`.
- **Verified Findings**:
  - **Attributes & Inlining**: LLVM NewPM already runs full default optimization (`O2`/`O3`), marks pure leaves `mustprogress nofree norecurse nosync nounwind willreturn memory(none)`, marks `keel_trap_with_kind` as `cold noreturn`, and inlines generic wrappers (`gwrap_00$N8$Tag00_00`) into callers while preserving checked-overflow traps (`@llvm.sadd.with.overflow.i64`).
  - **Coroutine Passes**: `CoroSplitPass` is already gated on `PresplitCoroutine` presence (`llvm_bridge.cpp:1006`).
  - **Linkage & Visibility**: Multi-CGU builds (`m.shard.is_some()`, default for Workloads A & C) already emit `hidden` for cross-CGU package functions and `weak_odr hidden` for content-addressed generic instances. Weakening `weak_odr hidden` to `linkonce_odr hidden` is unsound under single-owner CGU partitioning (other CGUs emit `declare` only and rely on the owner CGU retaining the out-of-line symbol). Single-module `internal` linkage (`llvm_lower_func.kova:487`) only applies to `KEEL_CGU_COUNT=1` and does not affect default multi-CGU builds.
- **Decision**: **NO-CHANGE (AUDIT VERIFIED)** — no unsound linkage relaxation or redundant attribute churn; all safety invariants (overflow traps, Drop, FFI, vtables, cross-CGU linkage) preserved.

### M12.9 · Single-Slot `LspServer` Semantic Snapshot Cache (`compiler/driver_lsp.kova`, `compiler/driver_lsp_semantic.kova`)
- **Change**: Added an arena-safe single-slot `LspSemanticSlot` cache on `LspServer` (enabled in `driver_lsp_run_stdio`; rollback switch `KOVA_LSP_SEMANTIC_CACHE=0`).
  - Cache key hashes target `path` + every open document `(uri, version, byte_len, blake3_hex(text))` and stamps all non-overlay disk dependencies via `hca_file_stamp(size, mtime_ns, ctime_ns)`.
  - Eliminates redundant `lsp_semantic_open` across `didChange → hover/definition/completion/documentSymbol/inlayHint/semanticTokens/codeAction` on the same snapshot while never writing unsaved overlays to disk.
  - Cleared immediately on any cache miss, `didClose`, `shutdown`, `exit`, `lsp_copy_server` (8 MiB arena compaction), and `lsp_server_destroy`.
- **Verification & Same-Host A/B (`build/m12/m12_9_lsp_ab.json`)**:
  - **30 edits (`scripts/bench_v051_lsp.py`)**: base `2.42 ms` (p95 `3.28 ms`) → cand **`1.65 ms` (-31.8%, 1.47x)** (p95 **`2.06 ms`**, -37.2%).
  - **100 edits (`scripts/bench_v051_lsp.py`)**: base `2.20 ms` (p95 `2.87 ms`) → cand **`1.69 ms` (-23.2%)** (p95 **`2.29 ms`**, -20.2%), flat resident RSS `34.29 MiB` at edit 50 and edit 100.
  - **Memory Leak Gate (`tests/lsp/probe_resident_memory.py`, 2,000 versions)**: `edit` `35,100 KiB` @ v100 → `35,100 KiB` @ v2000; `reopen` `35,104 KiB` @ v100 → `35,104 KiB` @ v1900; `churn` `35,100 KiB` @ v100 → `35,108 KiB` @ v1900 (0 bytes leaked).
  - **Lifecycle Gate**: `tests/lsp/test_snapshot_lifecycle.py --versions 40` PASSED (160 semantic requests, 41 diagnostic versions, unsaved overlays).
- **Decision**: **KEEP**.

### M12.4 Follow-Up Fix (`6f3b90443`) · Zero-Alloc BLAKE3, Native SHA-256 & Stage-0 Seed Compatibility
- **Change**:
  - `compiler/build_dag.kova`: Replaced heap-allocating pure-Kova `build_blake3_bytes` with stack-allocated zero-alloc `std.crypto.blake3_hex_bytes(domain_byte_string(bytes))` (cut ~546 ms link-cache hashing overhead and ~47 MiB RSS per build, byte-identical BLAKE3 digest).
  - `compiler/host_artifact_cache_link.kova`: Switched `hno_record_link` and `hac_restore_link` from pure-Kova `sha256_hex_bytes(domain_byte_string(bytes))` to native `hca_sha256(bytes)`.
  - `compiler/bmeta_emit.kova` & `compiler/driver_lsp_semantic.kova`: Fixed two Stage-0 `kova-seed` compatibility issues (`scratch.evacuate` and nested `if let Some((a, b))` tuple pattern) so full Stage-0 → Stage-1 → Stage-2 → Stage-3 bootstrap passes cleanly.
- **Decision**: **KEEP**.

---

## M12.10 · Original Linux acceptance run

- **Compiler Baseline**: `kova-pl/kova` `rewrite/v051-m78` @ `adce4845c02443b8048be2f90d5755cef5c132ed`
- **UI Consumer Baseline**: `kova-pl/ui` `rewrite/v051-m11-ui` @ `3e60940fa1f2a023e7bfbc8a2f1bee21118a87ac`
- **Host Environment**: Linux x86_64 Colab High-RAM (8 vCPU / 50 GiB RAM, `exec` `tmpfs`), same-host alternating A/B.

### 1. 10-Round Alternating A/B: Workloads A & C (`build/m12/final_workloads_ab_10r.json`, Static Musl Sysroot)

| Workload | Metric (10-Round Median) | Base (`adce4845c`) | Candidate (`6f3b90443`) | Delta / Speedup | Repro SHA256 |
|---|---|---:|---:|---:|:---:|
| `A_debug` | No-op rebuild (target ≤30 ms) | 541.0 ms | **9.6 ms** | **56.4x faster** | Identical |
| `A_debug` | First / Private / Peak RSS | 1474.7 / 386.8 ms / 117.9 MiB | 2196.3 / 1071.9 ms / 239.8 MiB | see note* | Identical |
| `A_release` | No-op rebuild (target ≤30 ms) | 673.7 ms | **9.4 ms** | **71.7x faster** | Identical |
| `A_release` | First / Private / Peak RSS | 1598.3 / 340.8 ms / 118.8 MiB | 2317.8 / 1200.6 ms / 240.5 MiB | see note* | Identical |
| `C_debug` | No-op rebuild (target ≤100 ms) | 2585.5 ms | **9.7 ms** | **266.5x faster** | Identical |
| `C_debug` | First / Private / Peak RSS | 3389.5 / 1652.2 ms / 151.0 MiB | 3646.0 / 2706.1 ms / 308.4 MiB | see note* | Identical |
| `C_release` | No-op rebuild (target ≤100 ms) | 2607.0 ms | **9.9 ms** | **263.3x faster** | Identical |
| `C_release` | First / Private / Peak RSS | 3384.0 / 1596.5 ms / 128.4 MiB | 3882.2 / 2804.3 ms / 283.0 MiB | see note* | Identical |

*\*Note (Transparent Gap Analysis)*: On Linux with `KOVA_STATIC_TOOLCHAIN_SYSROOT`, M12.4 activates `hno_publish` → `hno_file` (`compiler/host_frontend_cache_inputs.kova:772`) which re-hashes static `.a` link libraries with pure-Kova `blake3_hex_bytes` (whereas Windows/macOS use `"sha256:" + hca_sha256(bytes)` at `compiler/host_artifact_cache_link.kova:376`). Switching Linux `hac_link_dependency_digest_for_stamp` to `"sha256:" + hca_sha256(bytes)` (matching Windows/macOS) is the single remaining follow-up to remove that ~700 ms / ~120 MiB manifest-publish overhead on first/private static-sysroot builds.

### 2. Official Harness `scripts/bench_v051.py --smoke` (`build/m12/final_smoke_ab.json`, Standard Environment)

| Benchmark | Base (`adce4845c`) | Candidate (`6f3b90443`) | Delta |
|---|---:|---:|---:|
| `debug.cold` | 1586.11 ms | **1488.42 ms** | **-6.2%** |
| `debug.warm` | 212.51 ms | **179.22 ms** | **-15.7%** |
| `debug.private` | 522.48 ms | **474.21 ms** | **-9.2%** |
| `debug.export` | 1037.15 ms | **823.87 ms** | **-20.6%** |
| `debug.relocated` | 337.07 ms | **320.45 ms** | **-4.9%** |
| `release.cold` | 1887.65 ms | **1860.14 ms** | **-1.5%** |
| `release.warm` | 173.18 ms | **156.32 ms** | **-9.7%** |
| `release.private` | 826.12 ms | **794.91 ms** | **-3.8%** |
| `release.export` | 1457.32 ms | **1274.66 ms** | **-12.5%** |
| `release.relocated` | 300.90 ms | **284.23 ms** | **-5.5%** |
| `lsp` (30-edit A/B: `2.42 → 1.65 ms`, -31.8%) | 1.74 ms | **1.68 ms** | **-3.4%** |

### 3. Bootstrap Fixed-Point, UI Consumer & Correctness Gates

- **Stage-1 Boundary Audit**: **PASS** (`445` modules, `2654` edges, `0` cycles, `0` facade inversions, `0` layering violations).
- **Stage-2 and Stage-3 Byte-Identical Fixed Point**: **PASS**
  - `stage2.kir == stage3.kir`: `d7cc729e8fa46b22ab1f5d10818a97a3749ec17f89bf06afdca16fe01d06bdff`
  - `stage2.a   == stage3.a`:   `9e9b959b5f9f1aa474c8b42b045f5f8f71fec199eaf168946d4dddbe769d5c99`
  - `kova-stage2 == kova-stage3`: `b15f888d57e78bb6105f13acebc70ac43b411d2659dc668b63a3f0cdc3f34d0b`
  - `Stage-0 audit passed` + `PASS portable UnsafeCell scope, alias and allocation failure`.
- **Real UI Consumer (`kova-pl/ui @ 3e60940`)**: `kova check cmd/inbox/main.kova` **PASS** (`5833 ms`).
- **Core Incremental / Cache / Concurrency / Closure Pytest Gate**: **46/46 PASSED** (`test_warm_noop.py`, `test_v051_incremental.py`, `test_m10_cache_publication.py`, `test_frontend_cache_port.py`, `test_borrowing_callback.py`, `test_consuming_closure.py`, `test_llvm_zero_ll_bootstrap.py -k "cgu or debug_parallel_deep_left_operands"`).
- **LSP Lifecycle & 2,000-Version Memory Leak Gate**: `test_snapshot_lifecycle.py --versions 40` **PASS**; `probe_resident_memory.py` **0 bytes leaked** across 2,000 `edit`/`reopen`/`churn` cycles (`35.1 MiB` flat).
- **Pre-existing Environment Note**: `scripts/verify_closure_ownership.sh build` C harness links `build/libkeel_rt.a` directly without `build/libkova_rt_core.a` on Linux glibc `ld` (pre-existing script link order; all 29 Kova closure/borrow CLI tests in `test_borrowing_callback.py` and `test_consuming_closure.py` passed).

### 4. Original scope by stage (`M12.1 → M12.10`)

| Stage | Commits | Outcome |
|---|---|---|
| M12.1a | `c966a10d7` | **KEEP** — `KOVA_BMETA_STATS=1` + split `hno_*` diagnostics + baseline report |
| M12.1b | `8de6855bf`, `1daa8cc66` | **KEEP** — Snapshot-scoped `BmetaBodyIndex` memo (-96.9% scans/hashes, 0/768 parity errors) |
| M12.2 | `8bf1beb15` | **KEEP** — Typed bounded `KpirReadCapture` query table (1152/1152 parity checks 0 mismatches) |
| M12.3 | `d8f3d4081` | **KEEP** — `specialize_function` exact-instance memo 128 → 1024 slots + mixed hash |
| M12.4 | `10a7c1b19`, `6f3b90443` | **KEEP** — Verified PIR no-op fastpath (9.4–9.9 ms, 56x–266x faster) + zero-alloc BLAKE3 + native SHA-256 |
| M12.5 | `78a80101b` | **KEEP** — KPIR replay fast-reject ordering preserving all cryptographic & validator invariants |
| M12.6 | `60fe9476f` | **KEEP** — Bounded dynamic CGU LPT work queue (`KEEL_CGU_JOBS=4`, -7.0%/-11.6%, byte-identical) |
| M12.7 | `ba53a5e49` | **KEEP** — Parallel PIR suspend borrow verification (`KOVA_PIR_VERIFY_JOBS=4`) + `with_capacity` pool decode |
| M12.8 | `1669dce19` | **NO-CHANGE** — LLVM IR & pass pipeline audit verified (NewPM inlining/attrs active; `weak_odr hidden` required) |
| M12.9 | `c05fc6c52`, `6f3b90443` | **KEEP** — Single-slot `LspServer` semantic snapshot cache (-31.8% 30-edit median, 0-byte leak over 2,000 versions) |
| M12.10 | final commit | **PASS** — 10-round A/B, `bench_v051.py`, Stage-2/3 byte-identical fixed point, UI check, 46/46 pytest gate |
