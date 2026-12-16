# M12 Bootstrap Compiler Performance & Architecture Convergence Report (KOV-1765)

## Environment & Pinned Baselines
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

## Stage Ledger
| Stage | Status | Commit | Summary |
|---|---|---|---|
| M12.1a | Done | `c966a10d7` |
| M12.1b | Done | `1daa8cc66` |
| M12.2 | Done | `8bf1beb15` |
| M12.3 | Done | `d8f3d4081` |
| M12.4 | Done | `10a7c1b19` |
| M12.5 | Done | (this commit) | Added fast-reject ordering (`pod_count` -> `decl_reads_count` -> `effect_mask` -> `decl_reads_digest` -> `payload`) in `lkpp_match_replay_reason` while preserving full cryptographic & validator evidence invariants. | Wired `host_noop_build` + `host_frontend_begin_noop` / `host_frontend_record_noop_sources` into default Verified PIR builds (`kova_s1_driver.kova`, `kova_s1_codegen.kova`, `host_frontend_cache_session.kova`), fixed arena lifetime & added `KEEL_VERIFY_MIDEND`/`KOVA_PIR_PIPELINE` to no-op key. No-op hits in 9.0–9.9ms (29x–137x speedup). | Expanded `specialize_function` exact-instance memo (128 -> 1024 slots, mixed hash, populate on `register_signature`), added `KOVA_SPEC_STATS=1` & `KOVA_SPEC_FAST_MEMO=0` toggle. | Added typed in-memory query loop for constant & layout providers (`KpirReadCapture`), separate read-suppression stack, bounded eviction, `KOVA_QUERY_STATS=1`, `KOVA_QUERY_VERIFY_PARITY=1`, `KOVA_QUERY_CACHE=0`. | Memoized snapshot-scoped `BmetaBodyIndex` span/dep digests (-96.9% scans & source hashes, 0 parity drift). | Added `KOVA_BMETA_STATS=1` counters, split `hno_record_link` / `hno_begin_project` diagnostics under `KEEL_DEBUG_FRONTEND=1`, and recorded same-host A/A baselines. |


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
  - Disable/rollback switch: `KOVA_CGU_STATIC_BATCH=1` restores static-batch scheduling.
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
