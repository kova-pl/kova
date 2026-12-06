# ADR-KOV-332：LLVM Lowering/Pass 上移与极薄 C ABI 的分阶段边界裁决

- **关联工单**：`KOV-332`（对应研究标识：`E0-LLVM-THIN-ABI`）
- **绑定设计版本**：`11-agent-support-matrix#9` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（按职责分切片采用：`KIR -> LLVM IR`、`NewPM (LLVMRunPasses)` 与 `DWARF DIBuilder` 由纯 Kovar 通过 `extern "c"` 直连上游 `llvm-c` 稳定接口，实现 **0 行自定义 C++ 胶水**；`CoroSplit`/`AliasAnalysis` 仅在纯 Kovar 层发射标准 intrinsic/metadata 而把底层变换留在 LLVM；`LLD` 独立进程或 `~60 LOC` 极薄入口隔离）
- **证据目录**：`research/runs/E0-LLVM-THIN-ABI/confirm-20261206-r1/`

## 1. `libLLVM-22.so` 纯 `llvm-c` 实测证据（零 C++）

- **符号与错误处理核验**：实测验证 `libLLVM-22.so` 原生导出 `LLVMCreateBuilderInContext`、`LLVMRunPasses`、`LLVMCreateDIBuilder`、`LLVMCreateSymbolizer`、`LLVMTargetMachineEmitToMemoryBuffer`；注入非法 pass 名触发 `LLVMErrorRef` 后通过 `LLVMGetErrorMessage` + `LLVMDisposeErrorMessage` 零泄漏安全回收。
- **Confirm 30 配对样本（12 函数 `-O2` 生成 ELF64 对象）**：
  - `C_inproc_llvm_c_builder_api` vs `A_cli_textual_ir_subprocess`：`wall_ms` 中位变化 **`-77.9788%`**（95% CI `[-79.2749, -77.6664]`），消除子进程与文本 `.ll` 磁盘落盘。
  - `B_inproc_llvm_c_textual_parse` vs `A_cli_textual_ir_subprocess`：`wall_ms` 中位变化 `-78.4541%`；对比 `C` 与 `B` 可见直接调 `LLVMIRBuilder` C API 进一步省去了文本 IR 拼接与词法解析开销。
