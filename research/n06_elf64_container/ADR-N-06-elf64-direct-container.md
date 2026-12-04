# ADR-N-06：零依赖标准 ELF64 `.o` 直出、双向 C/LLVM 交叉链接与容器对照（`KOV-362`）

- **状态**：`Adopted`（切片 `G2` 通过：采纳「标准可链接 ELF64 `.o` 直出 + 轻量 `.fmeta` sidecar」，否决链接期转 `.o` 的自定义中间容器；不自动切换 `v0.5.1` 默认 `--debug` 后端）
- **关联工单**：`KOV-362`（`N-06`，承接 `KOV-343` `ADR-D1` 切片 `G2`）
- **关联设计文档**：`02`（原生 Debug 后端、ABI 与函数级增量设计）、`05 §7`、`07`、`08`
- **基线源码修订**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 研究目标与切片 `G2` 交叉链接门禁

`ADR-D1 §8` 提出待验证问题：`FunctionArtifact` 在本地缓存与磁盘上应直接存为标准目标文件（ELF64 `.o`）附带轻量 sidecar，还是存为自定义聚合容器在链接阶段才物化为 `.o`？

`research/n06_elf64_container/elf64_direct_writer.py` 实现了零外部依赖的 x86_64 SysV ELF64 `ET_REL` 目标文件直出器（含 `.text`、`.rela.text`、`.note.GNU-stack`、`.symtab`、`.strtab`、`.shstrtab`），并通过了与 `clang++-22 -O2` 的三项双向交叉链接实测（`cross_link_report.json`）：

1. **跨模块外部调用重定位（`R_X86_64_PLT32`）**：原生生成的 `kov_call_host_mul_add` 调用 C++ 编译的 `host_c_helper`，返回精确值 `78`。
2. **24 字节聚合 `HiddenSret` 返回**：原生生成的 `kov_make_triple24` 通过 `RDI` 隐藏指针写回 24B 结构体并置 `RAX = RDI`，C++ 调用方按值接收三字段逐比特一致。
3. **有符号整数溢出硬件标志路由**：`kov_checked_add_i64` 在 `INT64_MAX + 1` 上精确触发 `JO` 溢出分支。

## 2. `confirm-20261204-r1` 64 函数增量编译+链接实测（`15` 会话块，`n=30` 配对事件）

在 60 个缓存未变函数 + 4 个修改函数并调用系统链接器产出可执行文件的全链路下对比：

| 对照方案（相对 `A_llvm_ir_clang_o0_baseline`） | 增量编译+链接 `wall_ms` 变化 (`95% CI`) | 中间写入字节 `os_write_bytes` | 临时盘块 `scratch_allocated_bytes` |
| :--- | :---: | :---: | :---: |
| **`B_direct_elf64_obj_plus_sidecar`** | **`-47.65%`** (`[-48.26%, -46.30%]`, **`-55.64 ms`**) | **`-13.32%`** (`-456 B`) | `0.00%` |
| `C_custom_envelope_unpack_at_link` | `-44.60%` (`[-45.22%, -44.09%]`, `-52.10 ms`) | **`+1096.26%`** (`+37,536 B`) | **`+400.00%`** (`+229,376 B`) |

## 3. 裁决结论

1. **采纳 `B_direct_elf64_obj_plus_sidecar`**：绕开单次失配时的 LLVM `TargetMachine`/`FastISel` 冷启动后，即便计入最终可执行文件系统链接耗时，增量「改 4 函数 + 重链」端到端延迟仍直接砍半（**`-47.65%`**，跨过 `-40.0%` 门禁）。
2. **否决链接前解包的自定义容器 `C`**：自定义容器迫使每次增量链接都做 $O(\text{总函数数})$ 的临时 `.o` 解包物化，导致中间磁盘写入暴涨近 **`12x`**（`+1096%`），既浪费 SSD 寿命又拖慢大工程链接。标准 `.o` 直接躺进松散 CAS（与 `F-05` 结论完美闭环：`.o` 不封包、`.fmeta` 可由离线 GC 归档）是唯一最优解。
