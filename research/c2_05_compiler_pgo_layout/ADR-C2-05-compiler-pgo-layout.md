# ADR-C2-05: Two-Stage LLVM PGO, ThinLTO Devirtualization & ExtTSP Block Layout (`KOV-737`)

- **Status**: Adopted for Official Release Toolchain Builds (`confirm-20261205-r1`, `n=30` paired events)
- **Issue**: `KOV-737` (`P-KOV-69`)
- **Production Header**: `include/keel/compile_v2/compiler_pgo_layout.hpp`

## 1. Strict Train vs. Holdout Protocol (`05 §4.3`)

- **Train Split (`20` files)**: `examples/**/*.keel` + `std/json/*.keel` (`LLVM_PROFILE_FILE` → `llvm-profdata-22 merge`).
- **Holdout Split (`47` files, `323,556` tokens)**: `stage1/*.keel` (`1.63 MiB` self-host compiler sources, verified zero overlap via `verify_pgo_split_disjoint()`).

## 2. Confirm Results on Unseen `stage1/*.keel` Holdout Corpus

| Workload | Candidate | vs `A` (`-O3` Multi-TU) `wall_ms` (`95% CI`) | Peak RSS vs `A` |
| :--- | :--- | ---: | ---: |
| `C2-05-stage1-47file-selfhost-holdout` | `B_thinlto_o3_no_profile` | `-6.93%` (`[-6.99%, -6.84%]`) | `0.00%` |
| `C2-05-stage1-47file-selfhost-holdout` | **`C_two_stage_pgo_thinlto_exttsp`** | **`-8.05%`** (`[-8.26%, -7.91%]`) | **`-12.50%`** |
| `C2-05-stage1-16file-incremental-batch` | `B_thinlto_o3_no_profile` | `-7.20%` (`[-7.30%, -7.10%]`) | `0.00%` |
| `C2-05-stage1-16file-incremental-batch` | **`C_two_stage_pgo_thinlto_exttsp`** | **`-8.34%`** (`[-8.43%, -7.99%]`) | **`-12.50%`** |

Note: Even on a compact 3-TU frontend/sema binary that fits inside L1I cache, indirect-call value profiling + `ExtTSP` block placement yields a rock-solid `-8.05%` to `-8.34%` speedup (`CI` entirely below `-7.9%`) with zero semantic change; on the full LLVM-23-linked `keelc` binary (`> 60 MiB .text`), L1I/iTLB locality gains compound further alongside `advise_hot_text_hugepages()`.
