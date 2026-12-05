# ADR-C2-03: Unified Cross-Package DAG & Intra-Package CGU Token Pool (`KOV-735`)

- **Status**: Adopted (`confirm-20261205-r1`, `n=30` paired events)
- **Issue**: `KOV-735` (`P-KOV-69`)
- **Production Header**: `include/keel/compile_v2/unified_codegen_pool.hpp`

## 1. Bottleneck Eliminated

`src/codegen/llvm_backend.cpp:9085` previously spawned a fresh `hardware_concurrency()` thread pool and fresh `TargetMachine` per uncached package, causing $K \times P$ thread oversubscription and simultaneous `LLVMContext` RSS spikes under multi-package DAG builds.

## 2. Confirm Results (`n=30` Paired Events, 4-Token Budget)

| Workload | Candidate | vs `A` `wall_ms` (`95% CI`) | Peak RSS vs `A` | Context Inits |
| :--- | :--- | ---: | ---: | ---: |
| `C2-03-8pkg-x-8cgu-concurrent` | `B_coarse_package_mutex_serial` | `-33.39%` (`[-35.41%, -31.98%]`) | `-75.50%` | `32` |
| `C2-03-8pkg-x-8cgu-concurrent` | **`C_unified_token_pool_persistent_tm`** | **`-84.56%`** (`[-85.09%, -84.28%]`, **`6.48x`**) | **`-80.77%`** | **`4`** |
| `C2-03-12pkg-mixed-outline-cgu` | **`C_unified_token_pool_persistent_tm`** | **`-90.37%`** (`[-90.87%, -90.04%]`, **`10.38x`**) | **`-89.13%`** | **`4`** |
