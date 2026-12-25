# ADR: `direct` Backend Architectural Boundary

- **Status:** Accepted
- **Scope:** `compiler/direct_backend.kova`, `compiler/direct_common/`, `compiler/direct_aarch64/`, `compiler/direct_x86_64/`, `compiler/direct_wasm32.kova`, `compiler/opt/{elf64_direct_writer,coff_x86_64_writer,wasm32_direct_emitter}.kova`, and their dispatch boundary in `compiler/llvm_lower_cgu.kova` and `compiler/kova_query_build.kova`.

## Context

Kova maintains two code-generation backends consuming the same serialized `CBPIR v1` IR:

1. The **direct native/Wasm backend** (`direct_*`), written in pure self-hosted Kova with zero external compiler dependencies.
2. The **LLVM backend** (`compiler/llvm_*` + `compiler/backend/llvm/bridge/`), backed by LLVM/LLD.

Without a hard architectural boundary between the two, `direct_*` risks slowly re-implementing an LLVM-class optimizing compiler in parallel—multiplying maintenance cost, bug surface, and ABI/semantics divergence while degrading the very compile-time latency `direct_*` exists to deliver.

## Decision

The compiler enforces a strict division of labor between `direct_*` and `llvm`:

### 1. `direct_*` — Zero-External-Dependency Fast Dev Backend (`-O0` / Dev)

`direct_*` exists strictly for **fast, zero-external-dependency development compilation**:

- **Activation gate:** Only eligible for unoptimized (`opt_level == 0`), unsanitized (`sanitizer == 0`), non-shared builds (`--backend=direct`, `--backend=direct-strict`, `KOVA_DEBUG_BACKEND`, or `--hot-reload`) on supported targets (`aarch64-apple-darwin`, `aarch64-unknown-linux-*`, `x86_64-unknown-linux-*`, `x86_64-pc-windows-msvc`, and `wasm32` via `direct_wasm32`).
- **Scope of work inside `direct_*`:**
  - Single-pass / linear lowering from `CBPIR v1` (`direct_common/direct_cbpir.kova`) to target machine code (`direct_aarch64/`, `direct_x86_64/`, `direct_wasm32.kova`).
  - Simple local / linear-scan register allocation (`arm64_regalloc.kova`, `x64_abi.kova`) and minimal ABI-correct prologue/epilogue and call lowering.
  - Direct object-file serialization (Mach-O, ELF64, COFF, Wasm32) and hot-reload relocation support (`direct_common/direct_obj.kova`, `direct_hotpatch_reloc.kova`).
  - Fast, explicit `DirectError.Fallback(...)` handoff to LLVM in `DirectMode.DirectFallback` whenever a CGU requires an unsupported feature (and hard failure only in `DirectMode.DirectStrict`).
- **Layering invariant:** `direct_*` resides in package layer 2 (`kova_pir`) and MUST NEVER depend on `kova_llvm` (layer 3) or `kova_driver` (layer 4).

### 2. `llvm` — Optimizing Release & Full-Feature AOT Backend

The `llvm` backend owns **all optimizing, release, and advanced codegen workloads**:

- All optimization levels `opt_level > 0` (`--release`, `--opt=2|3|s|z`), LTO/ThinLTO, ICF, and function merging.
- Profile-guided optimization (`--obs=train`, `--pgo-use`), which explicitly forces `DirectMode.Off` in `qbuild_direct_mode`.
- Sanitizers (`--sanitize=*`), shared library emission (`--shared`), release symbol sidecars (`--release-symbols`), split-DWARF, and any target not covered by `direct_*`.
- Vectorization, global register allocation, instruction scheduling, and target-specific microarchitectural tuning (`--cpu=*`).

### 3. Hard Boundary: No Global Optimizer Duplication in `direct_*`

To prevent architectural drift:

1. **No LLVM-grade global optimization passes in `direct_*`:** Do NOT add GVN, LICM, SROA, interprocedural inlining, alias analysis, auto-vectorization, loop unrolling/polyhedral transforms, or multi-pass SSA IR optimizers under `compiler/direct_*`.
2. **Upstream shared passes belong in `compiler/pir/`:** Any language-level or IR-level simplification that is cheap, deterministic, and beneficial to both backends (such as reachability pruning, constant folding, or bounds-check/range analysis) belongs in `compiler/pir/` *before* `CBPIR v1` serialization—never re-implemented inside `direct_*`.
3. **ABI parity over cleverness:** `direct_*` MUST prioritize exact ABI and semantic parity with `llvm` (struct layout, calling convention, unwind/cleanup semantics, and deterministic object bytes) over code quality. Peephole fixes inside `direct_*` are acceptable only when local, O(1) per instruction, and justified by correctness, ABI compliance, or compile-time/hotpatch requirements.
4. **Clean fallback contract:** New language or runtime intrinsics SHOULD land in `CBPIR v1` + `llvm` first; `direct_*` may return `DirectError.Fallback` until direct lowering is implemented, keeping release correctness decoupled from dev-backend coverage.

## Consequences

- **Compile latency stays predictable:** `direct_*` remains linear-time, easy to audit, and viable as a zero-LLVM dev/hotpatch backend.
- **Optimization investment compounds in one place:** Performance engineering focuses on `compiler/pir/` and `compiler/backend/llvm/bridge/` rather than splitting effort across two optimizers.
- **Review rule:** Any PR proposing new optimization passes under `compiler/direct_*` must demonstrate either that the pass is strictly required for ABI/correctness or move the optimization upstream to `compiler/pir/` or `llvm`.
