# ADR-E0-REL-THINLTO: Semantic Optimization Summary Cutoff for `--release` (`-O3` ThinLTO), Post-Opt Machine-Code ICF, and `linkat()` CAS

- **Status**: Proposed (`confirm` validated under `KOV-348` E0 Compilation Research)
- **Experiment ID**: `E0-REL-THINLTO` (`confirm-20261205-r1`, `n=30` paired events across `15` session blocks)
- **Parent Layer**: `E0-SPEC-SHADOW` (`75aa57e`, PR `#164`)

## 1. Bringing Incremental & CAS Limits into Production `--release` (`-O3`)

While `N-03`..`N-12` and `E0-SIMD-OUTLINE`..`E0-SPEC-SHADOW` drive Debug/Dev latency to `0.012–21 ms`, production `--release` (`-O3 -flto=thin`) in CI still suffers when upstream package edits alter `.bc` module hashes and trigger redundant `-O3` backend optimization passes across downstream importing packages, followed by physical file copies out of CAS.

## 2. Architecture & Oracle Verification (`release_thinlto_summary_icf_oracle_report.json`)

- **Per-Export `SemanticOptSummary` Cutoff**:
  - Exports `{ inline_eligible, effects (readonly|nounwind), canonical_inline_ir_sha256 }` alongside `.kbm3`.
  - **Non-inlined edit (`heavy_biz_p0` `17 -> 99`)**: `summary_digest` remains identical (`non_inlined_edit_summary_cutoff_hit = true`); only `pkg_0.o` runs `clang -O3` (`1 / 8` modules), `pkg_1..7.o` materialize in `O(1)` via POSIX `linkat()` (`7` shared physical inodes verified), and runtime output (`d06e3be462a195b2`) matches clean full `clang -O3 -flto=thin` bit-for-bit.
  - **Inlined edit (`fast_scale_p0` `* 3 -> * 7`)**: `canonical_inline_ir_sha256` immediately changes (`inlined_edit_invalidates_callers_accurately = true`), invalidating callers so cross-package `-O3` constant folding updates to `384a848e6a4490d2` with zero stale inlining.
- **Post-Opt `.text` Machine-Code ICF**: Hashing `.text` via `llvm-objcopy` after `-O3` instruction selection coalesces `16` structurally equivalent adapter functions into **`4` unique CAS machine-code blobs (`-75.00%` deduplication)**.

## 3. Confirm-Phase Results (`confirm-20261205-r1`, Real LLVM 22 `clang -O3`, `n=30` Paired Events)

| Workload | Candidate | vs `A` `wall_ms` (`95% CI`) | Peak RSS vs `A` | `os_write_bytes` vs `A` |
| :--- | :--- | ---: | ---: | ---: |
| `E0-REL-noninlined-edit-8pkg-o3` | `B_naive_bc_hash_thinlto_copy` | **`-23.29%`** (`[-23.89%, -22.32%]`) | **`-25.00%`** | `-5.28%` |
| `E0-REL-noninlined-edit-8pkg-o3` | **`C_semantic_opt_summary_icf_linkat`** | **`-82.86%`** (`[-83.50%, -82.33%]`, **`5.83x`**) | **`-52.78%`** | **`-51.02%`** |
| `E0-REL-ci-worktree-icf-linkat` | `B_naive_bc_hash_thinlto_copy` | **`-22.69%`** (`[-23.44%, -21.92%]`) | **`-25.00%`** | `-5.28%` |
| `E0-REL-ci-worktree-icf-linkat` | **`C_semantic_opt_summary_icf_linkat`** | **`-91.68%`** (`[-92.43%, -91.43%]`, **`12.02x`**) | **`-63.89%`** | **`-54.58%`** |
