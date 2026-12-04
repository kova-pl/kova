# ADR-E0-SIMD-OUTLINE: AVX2 + PCLMULQDQ Structural Tape, Lazy Body Skipping, and Outline-First Pipelined Package DAG

- **Status**: Proposed (`confirm` validated under `KOV-348` E0 Compilation Research)
- **Experiment ID**: `E0-SIMD-OUTLINE` (`confirm-20261205-r1`, `n=30` paired events across `15` session blocks)
- **Parent Layer**: `N-07` (`KOV-363`, PR `#161`)

## 1. Bottleneck Audited in `stage1/lexer.keel` & `src/build/step_dag.cpp`

1. **Per-Token Heap String & Full-File Parsing Tax (`stage1/lexer.keel:37-44`)**: `push_tok` pushes into `6` separate vectors (`tok_kinds`, `tok_texts`, `tok_files`, `tok_lines`, `tok_cols`, `tok_offsets`) and allocates a heap `String` for every token across 100% of a source file, even when `575 / 576` function bodies are untouched.
2. **Deep-Chain Package Serialization (`src/build/step_dag.cpp:89-103`)**: Level-by-level topological batching blocks downstream package `P_k` until upstream `P_{k-1}` finishes all function-body typechecking and machine-code generation, leaving multi-core CPUs idle on deep dependency chains (`core <- db <- domain <- service <- api <- app`).

## 2. Architecture & Oracle Verification (`simd_outline_oracle_report.json`)

- **Stage-1 Hardware Structural Scanner (`C_avx2_pclmul_outline_pipelined_dag`)**:
  - Scans `64` bytes/iteration via x86_64 AVX2 (`_mm256_cmpeq_epi8` + `_mm256_movemask_epi8`) and masks string interiors branchlessly via carryless multiplication (`_mm_clmulepi64_si128` prefix-XOR), falling back to exact stateful escape/comment tracking only on chunks containing `\` or `//` / `/*`.
  - Extracts `ModuleSpine` declaration headers and `{ body_start, body_end, body_hash }` spans while **skipping untouched `{ ... }` function bodies in `O(1)`**: across `12` packages / `576` functions with escaped quotes (`\"`) and nested comment braces, `C` processes **`1,452` tokens vs. `170,520` tokens in `A` (`-99.15%` token reduction)** and shrinks frontend heap from `693,758 B` to **`10,240 B` (`-98.52%`)** with `100%` span & hash equivalence.
- **Outline-First Pipelined DAG**: Splits each package into `outline -> .kbm3` (`< 0.1 ms` per package) and `body_check_codegen`, unblocking all `12` packages concurrently across worker threads with bit-identical output digests.

## 3. Confirm-Phase Results (`confirm-20261205-r1`, `n=30` Paired Events)

| Workload | Candidate | vs `A` `wall_ms` (`95% CI`) | Peak RSS vs `A` | Key Mechanism |
| :--- | :--- | ---: | ---: | :--- |
| `E0-SIMD-front-scan-576fn-1edit` | `B_compact_12b_slice_level_dag` | **`-76.47%`** (`[-76.72%, -76.26%]`) | **`-57.46%`** | `12 B` slice token + newline binary search (`0` heap strings) |
| `E0-SIMD-front-scan-576fn-1edit` | **`C_avx2_pclmul_outline_pipelined_dag`** | **`-89.92%`** (`[-89.98%, -89.86%]`) | **`-79.03%`** | **AVX2+PCLMUL structural tape + `99.15%` body token skip** |
| `E0-SIMD-deep-12pkg-chain-cold` | `B_compact_12b_slice_level_dag` | **`-53.83%`** (`[-53.97%, -53.58%]`) | **`-60.22%`** | Faster lexer, still serialized across 12-pkg chain |
| `E0-SIMD-deep-12pkg-chain-cold` | **`C_avx2_pclmul_outline_pipelined_dag`** | **`-77.48%`** (`[-78.06%, -74.83%]`) | **`-83.20%`** | **`.kbm3` outline cascade unblocks all 12 pkgs across cores (`4.44x`)** |
