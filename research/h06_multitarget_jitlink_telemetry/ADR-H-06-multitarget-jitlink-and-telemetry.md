# ADR-H-06：六大跨平台目标裸 `LLVMJITLink` 双地址重定位实测与热更新五时点遥测闭环

- **状态**：`Adopted`（`confirm-20261204-r1`）
- **关联工单**：Linear [`KOV-376`](https://linear.app/jihuayu/issue/KOV-376) · 承接 [`#141`](https://github.com/jihuayu/keel/issues/141) / [`#145`](https://github.com/jihuayu/keel/pull/145)
- **实验登记**：`research/runs/H-06/{pilot-20261204-r1,confirm-20261204-r1}/`

## 1. 六大目标跨架构重定位实证矩阵（`multitarget_and_telemetry_report.json`）

通过在宿主侧 `multitarget_jitlink_probe.cpp` 对 Clang 22 交叉编译产出的六大平台 `.o`/`.obj` 执行真实 `llvm::jitlink::link` 双地址重定位（远端 Slab 定址于 `0x300010000000`、主程序辅助函数定址于 `0x100004000`，跨距超 `42 TiB`），完整锁定平台行为与不变量：

| 目标平台 Triple | `LLVMJITLink` 状态 | 跳岛 / 展开表行为 | 关键平台工程不变量 |
| :--- | :--- | :--- | :--- |
| `x86_64-unknown-linux-gnu` | `jitlink_ok` | 自动合成 ELF64 GOT/PLT 64 位跳岛 + `.eh_frame` | 零终止符由 `EHFrameNullTerminator` 自动补齐 |
| `aarch64-unknown-linux-gnu` | `jitlink_ok` | 自动突破 `±128 MiB` `CALL26` 合成 AArch64 PLT Veneer | 提交后必须执行双缓存清理 |
| `arm64-apple-macosx14.0.0` | `jitlink_ok` | 自动生成 `__TEXT,__stubs` 与 `__DATA_CONST,__got` | macOS `libunwind` 需按单条 FDE 迭代注册 |
| `x86_64-apple-macosx14.0.0` | `jitlink_ok` | 自动生成 Mach-O RIP 相对 GOT/Stub | 同上 |
| `x86_64-pc-windows-msvc` | `jitlink_ok` | 生成有效 `.pdata` / `.xdata` SEH 表 | **关键发现**：PE/COFF 无 `PLT32` 重定位且 `.pdata` 为相对 `__ImageBase` 的 32 位 RVA；必须将 `__ImageBase` 绑定为 `RemoteSlabBase`，并配合 `VirtualAlloc2` `±2 GiB` 近距预留或 `-mcmodel=large` |
| `aarch64-pc-windows-msvc` | `fallback_required` | 上游 LLVM 22 暂缺 `COFF_aarch64` 图构建器 | 100% 确定性输出 `HOTPATCH_FALLBACK_DOUBLE_BUFFERED_DLL` |

## 2. 热更新五时点（`compiled..retired`）遥测拆解与 `confirm` (`n = 30`) 结论

- **单次热更新微秒级耗时拆解**：原生 `.o` 发射后，`LLVMJITLink + UDS 传输 + W^X 赋权 + .eh_frame 注册` 仅占 **`132.79 µs`**，事件步进验证 `21.39 µs`，内联旧世代退役审计 `0.18 µs`。
- **`confirm` 遥测开销对比**：40B 定长内存环形缓冲（`B_ringbuf_5point_binary_telemetry`）相比逐阶段同步刷写 JSONL（`A`）将连续 12 次热更新会话总耗时降低 **`-76.89%`**（磁盘写入减少 `-83.24%`），与无拆解裸跑（`C`）耗时完全持平（零可测开销）。
