# ADR-N-08：原生 `.eh_frame` 栈展开与 DWARF 行表/局部变量直出及符号化验证（`KOV-364`）

- **状态**：`Adopted`（切片 `G3` 通过：原生直出 `.eh_frame` + DWARF v4 子集零错误通过 `llvm-dwarfdump --verify`、`_Unwind_Backtrace` 实时展开与 `llvm-symbolizer` 精确行号还原，增量构建+链接提速 `-54.85%`；不自动切换 `v0.5.1` 默认路径）
- **关联工单**：`KOV-364`（`N-08`，承接 `KOV-343` `ADR-D1` 切片 `G3`）
- **关联设计文档**：`02`（原生 Debug 后端、ABI 与函数级增量设计）、`05 §7`、`07`、`08`
- **基线源码修订**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 切片 `G3` 盲测门禁与关键工具链发现（`debug_unwind_oracle_report.json`）

`research/n08_dwarf_ehframe/dwarf_ehframe_writer.py` 在 `elf64_direct_writer.py` 之上直接编码了 `.eh_frame`（`zR` `DW_EH_PE_pcrel | DW_EH_PE_sdata4` CIE/FDE）及 `.debug_abbrev` / `.debug_line` / `.debug_info`（含 `DW_TAG_subprogram` 与 `DW_OP_fbreg` 栈槽局部变量描述符），通过三项官方工具链实测门禁：

1. **结构完整性校验**：`llvm-dwarfdump-22 --verify` 对单文件 `kov_traced.o` 与多编译单元链接后的可执行文件 `unwind_exe` 均输出 **`No errors.`**（包含多 TU 链接时 `.debug_abbrev` 节偏移重定位 `R_X86_64_32` 验证）。
2. **实时异常/Trap 栈展开与符号化**：Kovar 原生函数 `kov_traced_compute` 调用 C++ `<unwind.h>` `_Unwind_Backtrace` 成功跨帧回溯全部 `6` 层调用栈，`llvm-symbolizer-22` 将回溯 PC 精确解析为 **`kov_traced_compute` @ `/workspace/src/math_trap.kova:27:0`**。
3. **栈槽局部变量观察与 DWARF 版本兼容性发现**：`llvm-dwarfdump --debug-info` 准确读出局部变量 `local_sum` 位于 `DW_OP_fbreg -8`（与 `N-04` 块内寄存器缓存在边界落槽的设计完全咬合）；同时实测发现宿主 GNU `ld`（binutils 2.40）合并 DWARF5 `.debug_str_offsets` 时存在字符串尾合并偏移告警，而**自包含内联字符串的 DWARF v4 编码同时兼容 GNU `ld` 与 `lld` 零告警**，建议首版直出器默认发射 DWARF v4 编译单元头。

## 2. `confirm-20261204-r1` 48 函数增量 Debug 构建+链接实测（`n=30` 配对事件）

| 对照方案（相对 `A_llvm_ir_clang_g_o0`） | `wall_ms` 中位相对变化 (`95% CI`) | 绝对耗时节省 | `.o` 写出字节 `os_write_bytes` | 临时盘块 `scratch_allocated_bytes` |
| :--- | :---: | :---: | :---: | :---: |
| **`B_native_elf64_dwarf_ehframe`** | **`-54.85%`** (`[-55.22%, -54.44%]`) | **`-78.39 ms`** | **`-71.80%`** (`-17,760 B`) | **`-43.48%`** (`-40,960 B`) |
| `C_native_elf64_stripped_ref`（无调试节参照） | `-55.68%` (`[-56.56%, -55.34%]`) | `-79.57 ms` | `-89.52%` (`-22,144 B`) | `-52.17%` (`-49,152 B`) |

## 3. 裁决结论

**采纳 `B_native_elf64_dwarf_ehframe`**：原生直出紧凑 `.eh_frame` + DWARF 行表与 `DW_OP_fbreg` 局部变量仅比无调试符号版多花 **`1.18 ms`**（4 个函数合计仅多写约 `4.4 KiB`），却比 `clang -g -O0` 快 **`-54.85%`**、目标文件体积小 **`-71.80%`**，完整打通了原生 Debug 后端的栈回溯与行级调试闭环。
