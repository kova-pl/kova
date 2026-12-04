# ADR-N-11：第二架构 `AArch64`（ELF64 + Mach-O arm64）零依赖直出验证与 `core-debug-lite` 分包实测

- **状态**：`Adopted`（`confirm-20261204-r1` · 对应 `ADR-D1` 切片 `G5`）
- **关联工单**：Linear [`KOV-367`](https://linear.app/jihuayu/issue/KOV-367)
- **实验登记**：`research/runs/N-11/{pilot-20261204-r1,confirm-20261204-r1}/`

## 1. 双格式 `AArch64` 原生机器码与重定位盲测（`aarch64_direct_writer.py`）

无需加载任何 LLVM 库，直接发射标准 AAPCS64 函数序言/尾声（`stp x29, x30, [sp, #-16]!`、`mov x29, sp`、`add x0, x0, #imm`、`bl callee`、`ldp x29, x30, [sp], #16`、`ret`）并封装为两种平台目标格式：
- **Linux `ELF64 EM_AARCH64 (183)`**：`llvm-objdump -d` 与 `llvm-readobj --relocations` 100% 校验通过 `R_AARCH64_CALL26 (283)` 外部调用重定位与 `.note.GNU-stack`；
- **Apple Silicon `Mach-O 64 CPU_TYPE_ARM64`**：100% 校验通过 `LC_SEGMENT_64 (__TEXT,__text)`、`LC_SYMTAB` 与 `ARM64_RELOC_BRANCH26` 重定位。

## 2. 发行包体积拆解与 `confirm` (`n = 30`) 编译性能

- **实测宿主 LLVM 组件体积审计**：完整 `libLLVM-22.so` 动态库达 **`142.75 MiB`**（仅裸 `LLVMJITLink` 静态子集为 `4.09 MiB`），而零 LLVM 的原生直出驱动核心二进制仅 **`14.5 KiB`**（gzip 后 `1.68 KiB`），证实 `core-debug-lite` 可剥离 `> 140 MiB` LLVM 发行体积，仅在用户首次触发 `--release` 或无栈协程兜底时按需拉取 `llvm-release-plugin`。
- **`confirm` 32 函数批次发射耗时**：
  - `N11-32fn-aarch64-elf-emit`：中位耗时下降 **`-68.20%`**（`95% CI [-70.06%, -66.96%]`），峰值 RSS 下降 **`-84.42%`**；
  - `N11-32fn-arm64-macho-emit`：中位耗时下降 **`-77.28%`**（`95% CI [-77.98%, -74.26%]`），峰值 RSS 下降 **`-84.42%`**（注：按函数独立 `.o` 头使逻辑写入增加 `6.9–20.1 KiB`，在包冷编路径合并为单包 `.o` 即可消除）。
