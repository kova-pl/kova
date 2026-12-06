# ADR-N-05：Copy-and-Patch 第二后端的收益与维护成本裁决

- **关联工单**：`KOV-84`（对应研究卡：`N-05`）
- **绑定设计版本**：`02-native-debug#N-05` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`rejected`（**否决引入 Copy-and-Patch 作为第二后端**，坚定保留纯 Kovar 直接机器码发射主路线 `B_pure_kovar_stack_slot` / `C_pure_kovar_linear_scan`）
- **证据目录**：`research/runs/N-05/confirm-20261206-r1/`

## 1. 同口径 W^X 真机执行与全成本对照证据

- **正确性与安全边界**：`B`（稳定栈槽直出：`142 B`）、`C`（线性扫描寄存器直出：`83 B`）与 `E`（Copy-and-Patch 模板拼接：`83 B`）在 `mmap + mprotect(PROT_READ|PROT_EXEC)` 实机执行中与 64 位有符号算术基准 100% 逐位一致；越界 `PC32`（`> 2 GiB`）、schema 不匹配与越界补丁偏移全部在执行前拦截。
- **Confirm 30 配对样本（含进程内热 `libLLVM-23.so -O0` 对照）**：
  - 进程内热 `A_llvm_o0_inproc_c_abi` vs `B_pure_kovar_stack_slot`：LLVM `-O0` 耗时高出 **`+7002.1235%`**，证实“绕开 LLVM 本身”即已拿走绝大部分编译提速红利！
  - `C_pure_kovar_linear_scan` vs `B_pure_kovar_stack_slot`：`wall_ms` 变化 `5.1616%`，且生成代码体积从 `142 B` 缩小至 **`83 B`**。
  - `E_copy_and_patch_stencil` vs `B_pure_kovar_stack_slot`：计入模板库完整性校验与补丁范围检查后，`wall_ms` 变化 **`+35.7263%`**（不仅未达到较直出快 `>= 20%` 的晋级门槛，反而更慢，且离线生成耗费 `34.0731 ms` 并使编译器构建阶段继续耦合离线 Clang/LLVM 工具链）。
- **结论**：果断否决维护 Copy-and-Patch 第二套后端，将工程预算集中在纯 Kovar 直接编码后端（`B/C`）。
