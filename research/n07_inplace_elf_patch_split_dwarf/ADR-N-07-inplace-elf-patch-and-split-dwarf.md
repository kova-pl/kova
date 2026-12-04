# ADR-N-07: Reserved-Slack In-Place `pwrite()` ELF64 Binary Patching, Split DWARF (`.dwo`), and Final Delivery Adjudication

- **Status**: Proposed (`confirm` validated, `KOV-363`)
- **Experiment ID**: `N-07` (`confirm-20261204-r1`, `n=30` paired events across `15` session blocks)
- **Linear Issue**: [`KOV-363`](https://linear.app/jihuayu/issue/KOV-363/研究实验-n-07-分别评估完整链接增量文件链接与运行时装载)
- **Parent Baseline**: `N-12` (`KOV-368`, PR `#151`) + `N-10` (`KOV-366`)

## 1. Context & Problem Statement

Even after per-package logical function packs (`N-03`), symbol-level early cutoff (`F-01`), zero-copy `KBM3` SoA (`F-02`), and streaming `ScratchArena` IR lowering (`N-10`), cold or restarted CLI/test workflows (`kovar test`, `kovar run` on a fresh process) still pay a full system linker invocation (`ld.bfd` / `ld.gold` / `lld`) plus inline `.debug_info` / `.debug_str` copying across 500+ functions (~`30 ms` and `122.8 KiB`–`tens of MiB` of disk writes). Meanwhile, long-running backend/UI daemons already use out-of-process `LLVMJITLink` + `keel_hotpatch_rt` over UDS (`KOV-370` / PR `#145`).

`N-07` evaluates four distinct final-delivery mechanisms under an explicit **consumer-separated contract** (never conflating on-disk runnable executable consumers with live in-memory process consumers):

1. **`A_full_link_inline_dwarf_bfd`** (Baseline): Traditional full ELF64 link (`-fuse-ld=bfd -g`) rewriting merged `.debug_*` sections into the output executable on every edit.
2. **`B_fast_link_split_dwarf_gold`**: Fast incremental-friendly full link (`-fuse-ld=gold -gsplit-dwarf`) keeping `.dwo` DWARF sidecars out of the linker input/output stream (used for cold Debug builds and fallback re-links when reserved slack overflows).
3. **`C_inplace_elf_pwrite_split_dwarf`**: Reserved-slack ELF64 layout (64-byte aligned function slots + dedicated `.text.kovar_slop` arena + `-gsplit-dwarf` per-pack `.dwo` sidecars) updated in place via `pwrite()` without invoking any system linker:
   - **In-slot edit (`new_size <= slot_cap`)**: Direct `pwrite()` into the function's existing `.text` file offset (`64 B` write) padded with `INT3` (`0xCC`).
   - **Grown function (`new_size > slot_cap`)**: Bump-allocates `new_size` inside `.text.kovar_slop`, writes the new machine code via `pwrite()`, and overwrites the original function entry with a `9`-byte CET-compatible `endbr64 + JMP rel32` (`F3 0F 1E FA E9 <rel32>`) trampoline (`176 B` total write).
4. **`D_uds_jitlink_runtime_loader`**: Out-of-process `LLVMJITLink` + `keel_hotpatch_rt` UDS live memory patcher (`KOV-370`), evaluated strictly for already-running daemon/UI sessions where no runnable on-disk executable is required.

## 2. LiveELF64 + Split DWARF Oracle Verification (`inplace_elf_split_dwarf_oracle_report.json`)

All mechanical invariants were verified against real runnable x86_64 ELF64 binaries and `/usr/lib/llvm-22/bin/llvm-dwarfdump`:

- **Initial execution**: Cold ELF64 binary linked with `-gsplit-dwarf` executes natively with exit code **`42`**.
- **In-slot `pwrite()` (`64 B`)**: Overwrites `target_fn` in place without invoking `ld`; patched ELF64 binary executes natively with exit code **`77`**.
- **Grown-function `.text.kovar_slop` + `JMP rel32` (`176 B`)**: Places grown `128 B` body into `.text.kovar_slop` and patches `9 B` `endbr64 + JMP rel32` at original entry; patched ELF64 binary executes natively with exit code **`113`**.
- **Transactional `prepare` failure safety**:
  - `.text.kovar_slop` capacity exhaustion returns `rc = 30` (`E_SLOP_EXHAUSTED`) during `prepare` before any `pwrite()`, preserving the existing executable SHA-256 bit-for-bit (`prepare_failure_preserves_running_binary_sha256 = true`) and triggering clean fallback to `B_fast_link_split_dwarf_gold`.
  - Out-of-range `> 2 GiB` signed 32-bit displacement returns `rc = 31` (`E_REL32_OVERFLOW`) during `prepare` with zero bytes written.
- **Native Split DWARF (`.dwo`)**: `llvm-dwarfdump` confirms the executable carries only `DW_TAG_skeleton_unit` (`DW_AT_dwo_name`), while full `DW_TAG_subprogram` symbols reside in the `992 B` `.dwo` sidecar untouched by the linker.

## 3. Confirm-Phase Quantitative Results (`confirm-20261204-r1`, `n=30` Paired Events)

| Workload | Candidate | Median `wall_ms` (`p95`) | vs `A` (`95% CI`) | Peak RSS (`KiB`) | `os_write_bytes` | Consumer Contract |
| :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| `N07-cli-inc-512fn-inslot-edit` | `A_full_link_inline_dwarf_bfd` | `29.96 ms` (`39.77 ms`) | Baseline | `49,152` | `122,848 B` | On-disk ELF64 |
| `N07-cli-inc-512fn-inslot-edit` | `B_fast_link_split_dwarf_gold` | `22.44 ms` (`23.78 ms`) | **`-25.97%`** (`[-27.56%, -24.02%]`) | `28,672` (**`-41.67%`**) | `91,576 B` (**`-25.46%`**) | On-disk ELF64 (Cold / Fallback) |
| `N07-cli-inc-512fn-inslot-edit` | **`C_inplace_elf_pwrite_split_dwarf`** | **`0.0309 ms`** (`0.0443 ms`) | **`-99.90%`** (`[-99.92%, -99.89%]`) | **`4,096`** (**`-91.67%`**) | **`64 B`** (**`-99.95%`**) | **On-disk ELF64 (Incremental Default)** |
| `N07-cli-inc-512fn-inslot-edit` | `D_uds_jitlink_runtime_loader` | `0.1681 ms` (`0.1792 ms`) | **`-99.45%`** (`[-99.47%, -99.43%]`) | `6,144` (**`-87.50%`**) | `64 B` (**`-99.95%`**) | Live running process only |
| `N07-cli-inc-512fn-grown-fn-slop` | **`C_inplace_elf_pwrite_split_dwarf`** | **`0.0312 ms`** (`0.0410 ms`) | **`-99.90%`** (`[-99.91%, -99.89%]`) | **`4,096`** (**`-91.67%`**) | **`176 B`** (**`-99.86%`**) | **On-disk ELF64 (Grown Fn)** |

## 4. Architectural Decision

1. **Adopt Tiered Consumer-Aware Final Delivery for `kovar build --profile dev` / `kovar test`**:
   - **Cold Debug Build & Slack-Exhaustion Re-link (`B`)**: Emit Split DWARF (`.dwo` inside `N-03` package pack) and link once with fast linker (`lld` / `gold`), reserving configurable function alignment padding (`64 B` minimum) plus a `.text.kovar_slop` arena (`max(256 KiB, 12.5% of .text)`).
   - **Incremental On-Disk CLI / Test Rebuild (`C`)**: Bypass the system linker entirely via transactional `prepare` + `pwrite()` in-slot overwrite or `.text.kovar_slop` + `endbr64 + JMP rel32` trampoline, updating only the touched `.dwo` sidecar (`~0.03 ms` link step, `64–176 B` disk write). If `.text.kovar_slop` fills up or new external dynamic symbols (`PLT`/`GOT`) are introduced, fall back cleanly to `B` and reset the slop watermark.
   - **Live Running Backend / UI Hot-Patch (`D`)**: Continue routing `--watch` / `--hot` sessions through out-of-process `LLVMJITLink` + `keel_hotpatch_rt` UDS (`KOV-370`), optionally mirroring the patch to disk via `C` asynchronously so crash restarts also pick up the latest binary without re-linking.
   - **Release / Production CI**: Never enable `.text.kovar_slop` or in-place patching in `--release`; use deterministic full link (`ThinLTO` + `--build-id=sha1` + optional `llvm-dwp` `.dwp` bundle).
