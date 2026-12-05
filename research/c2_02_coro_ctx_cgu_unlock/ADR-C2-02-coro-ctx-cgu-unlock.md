# ADR-C2-02: Signature-Level `may_suspend` SCC Coloring & `ContextSlot` CGU Unlock (`KOV-734`)

- **Status**: Adopted (`confirm-20261205-r1`, `n=30` paired events)
- **Issue**: `KOV-734` (`P-KOV-69`)
- **Production Header**: `include/keel/compile_v2/coro_ctx_cgu_contract.hpp`

## 1. Bottleneck Eliminated

`src/codegen/llvm_backend.cpp:9368-9371` previously disabled sharded CGUs whenever `stackless_enabled` was active, and line `9073` performed full-module substring scans for `ctx_get` / `WITH_CTX`.

## 2. Confirm Results (`128` Stackless Coroutines, Real `clang-22 -O2` + `ld.gold` on 2-vCPU Host)

| Workload | Candidate | vs `A` `wall_ms` (`95% CI`) | Peak RSS vs `A` | `os_write_bytes` vs `A` |
| :--- | :--- | ---: | ---: | ---: |
| `C2-02-coro-128fn-single-edit` | `B_full_body_ctx_scan_uncached_cgu` | `-57.80%` (`[-59.63%, -57.21%]`) | `-23.53%` | `-41.64%` |
| `C2-02-coro-128fn-single-edit` | **`C_sig_may_suspend_ctx_contract_cgu`** | **`-90.45%`** (`[-90.91%, -90.32%]`, **`10.47x`**) | **`-55.88%`** | **`-54.32%`** |
| `C2-02-coro-128fn-cold-sharded` | `B_full_body_ctx_scan_uncached_cgu` | `+17.80%` (`[+17.46%, +18.48%]`) | `-23.53%` | `-3.20%` |
| `C2-02-coro-128fn-cold-sharded` | **`C_sig_may_suspend_ctx_contract_cgu`** | **`-48.34%`** (`[-48.54%, -48.25%]`, **`1.94x`**) | **`-35.29%`** | **`-10.73%`** |
