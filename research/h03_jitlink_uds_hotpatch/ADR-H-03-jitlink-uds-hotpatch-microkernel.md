# ADR-H-03：宿主侧裸 `LLVMJITLink` 双地址重定位与 `~300` 行零依赖 `keel_hotpatch_rt` 跨 UDS 热补丁微内核

- **状态**：`Adopted`（实验验证通过，`confirm-20261204-r1`）
- **关联工单**：GitHub Issue [`#141`](https://github.com/jihuayu/keel/issues/141) · Linear [`KOV-370`](https://linear.app/jihuayu/issue/KOV-370)
- **所属栈位置**：`lane/compile-research` -> Track A（`#117 KOV-348` -> `#118 KOV-343` -> `#121 KOV-351` -> `#122 KOV-352` -> `#123 KOV-300` -> `#124 KOV-369` -> `#125 KOV-372` -> **本 PR**）
- **实验登记路径**：`research/runs/H-03/pilot-20261204-r1/` · `research/runs/H-03/confirm-20261204-r1/`

## 1. 背景与决策问题

在 `v0.5.1` 引入「按函数混合编译（Per-Function Hybrid）」之后，一次开发态保存可能同时产出两类标准重定位目标文件（`.o`）：
1. **自研极速 Debug 后端（`--experimental-native-debug`）直出的精简 `.o`**（`KOV-362` / `KOV-364`）；
2. **Clang / LLVM `-O0` 兜底后端产出的复杂多节 `.o`**（包含 `.rodata` 常量池、跨模块 C ABI 辅助调用、GOT/PLT 重定位及完整 `.eh_frame` 展开表，`KOV-358`）。

若采用标准 LLVM ORC 进程外方案（`LLJIT` + `ExecutionSession` + 目标侧 `orc-rt`），目标 `keel-ui` 应用进程将被迫链接庞大的 C++ 运行时胶水并与特定 LLVM 大版本绑定；若仅在目标进程手写平台重定位器（如 `KOV-345` 同进程原型），又需要自行维护 Mach-O `arm64_reloc`、COFF x64、ELF64 `GOTPCRELX` 与超距分支跳岛合成逻辑。

**核心架构命题**：能否彻底绕开 `LLJIT`、`ExecutionSession` 与 `orc-rt`，仅在本来就携带 LLVM 的宿主 `keelc dev` 守护进程静态链接底层 `LLVMJITLink`，而在目标 `keel-ui` 进程仅嵌入约 `300` 行纯 C11 零依赖补丁微内核（`keel_hotpatch_rt`），通过进程外 `AF_UNIX` Unix Domain Socket 完成跨进程热更新？

## 2. 核心架构切分与四原语 UDS 协议

### 2.1 双进程职责边界
- **宿主侧 `keelc dev`（`jitlink_host_daemon.cpp`）**：
  - 仅使用 `llvm::jitlink::createLinkGraphFromObject`、`BasicLayout`、`JITLinkMemoryManager` 与 `llvm::jitlink::link`（静态体积增量约 `4.1 MiB`，零 `LLJIT` / `ExecutionSession` / `orc-rt`）。
  - 利用 `LinkGraph` 原生的 **`WorkingMem`（宿主进程页对齐写指针）** 与 **`ExecutorAddr`（目标进程真实虚拟地址）** 双地址解耦模型，在宿主内存中一次性算完 ELF / Mach-O / COFF 重定位、64 位 GOT/PLT 桩合成与 `.eh_frame` PC 相对偏移。
- **目标侧 `keel-ui`（`keel_hotpatch_rt.h` `109` 行 + `keel_hotpatch_rt.c` **`292` 行**纯 C11）**：
  - 编译后整包目标二进制仅 `26.1 KiB`，动态库仅依赖系统 `libc.so.6` 与 `libgcc_s.so.1`（`0` `libLLVM`、`0` `libstdc++`、`0` `orc-rt`）。
  - 直接拼合 Track A 前序成果：`KOV-369 (H-01)` 的 `keel_dev_ctx_t` 原子函数槽位表、`KOV-372 (H-04)` 的 `scc_refcount` 引用计数有界回收，以及跨世代持久化的 `keel_ui_state_root_t`。

### 2.2 `KLHP` 四原语协议
1. `QUERY_SYMBOLS (op=1)`：守护进程握手时拉取目标进程导出的运行时符号（如 `keel_rt_scale_bias`、`keel_rt_capture_unwind_depth`）真实 `ExecutorAddr`。
2. `RESERVE_SLAB (op=2)`：按 `BasicLayout::getContiguousPageBasedLayoutSizes(4096)` 请求单块连续 `mmap(..., PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS)` 虚拟区间，返回 `(slab_id, remote_base)`。
3. `COMMIT_SLAB (op=3)`：宿主将重定位完毕的页镜像、段权限描述符（`RO` / `RW` / `RX`）、入口符号地址与 `.eh_frame` 区间一次性发往微内核；微内核临时切 `RW` 拷入字节后立即按段 `mprotect` 为 `RX` / `RO`、刷新指令缓存（`__builtin___clear_cache`）、注册 `.eh_frame`、原子更新 `fn_slots[slot]`，并对被替换旧世代执行 `H-04` SCC 减引用（归零即刻注销 `.eh_frame` 并 `munmap`）。
4. `RETIRE_SLAB (op=4)` / `keel_hp_release_slab_scc`：当后台长任务释放旧世代 SCC 守卫使 `scc_refcount` 归零时，确定性完成延迟退役与页回收。

## 3. 五条跨平台微内核不变量（实证踩坑与工程护栏）

1. **单补丁连续 Slab 分配保障跳岛局部性**：同一补丁的 `.text`、`.rodata`、合成 GOT/PLT 桩与 `.eh_frame` 共享同一次 `RESERVE_SLAB` 连续虚拟区间，确保 `.text -> Stub` 永远满足 `±2 GiB`（x86_64）与 `±128 MiB`（ARM64）近距寻址，而 `Stub -> 主程序符号` 通过 64 位绝对地址跨越任意虚拟地址距离。
2. **宿主 `WorkingMem` 与远端 `ExecutorAddr` 严格页模同余**：`BasicLayout::apply()` 会按段内块对齐要求微调地址；宿主 `WorkingMem` 必须通过 `mmap`（或 `aligned_alloc(PageSize, ...)`）按页对齐分配，杜绝普通堆缓冲模 `4096` 不同余引发的页内偏移错位。
3. **平台分化的 `.eh_frame` 注册契约**：GNU `libgcc_s`（Linux）要求对 `LLVMJITLink` 自动补齐 `4B` 零终止符的 `.eh_frame` 节首地址调用一次 `__register_frame(eh_frame_addr)`；Apple `libunwind`（macOS）则按单条 FDE 迭代注册；Windows x64 对应 `RtlAddFunctionTable`。
4. **严格 `W^X` 零 `RWX` 页生命周期**：全程遵循 `PROT_NONE -> PROT_READ|PROT_WRITE -> PROT_READ|PROT_EXEC / PROT_READ` 单向状态机，无需 macOS `MAP_JIT` 特权。
5. **存活根保留与 `COFF_aarch64` 显式门禁**：`JITLinkContext::getMarkLivePass` 显式绑定 `markAllSymbolsLive` 防止补丁入口符号被 GC 裁剪；由于上游 LLVM 22 尚未内置 `COFF_aarch64` JITLink 后端，Windows ARM64 目标在能力矩阵中显式登记回退路径，绝不静默误判。

## 4. Stage A 六项端到端证明（`jitlink_uds_oracle_report.json`）

| 证明编号 | 验证维度 | 实测结果 |
| :--- | :--- | :--- |
| `P1` | 目标 GUI 进程零 LLVM 污染与代码体量 | `PASS`（`keel_hotpatch_rt.c = 292` 行，`keel_ui_target = 26.1 KiB`，`/proc/pid/maps` 中 `llvm=0, orc_rt=0`） |
| `P2` | 自研直出 ELF64 `.o` 与 Clang `-O0` `.o` 混合热更新 | `PASS`（4 个世代交替热更，`UiStateRoot` 累加器精确演进 `3 -> 23 -> 73 -> 81 -> 87 -> 119`，`badge = 4111`） |
| `P3` | 超距（`> 4 GiB`）64 位 GOT/PLT 跳板桩合成 | `PASS`（主程序 `0x5add4fa97ce0` 至补丁 `0x300010001000` 跨距 **`43,892.99 GiB`**，无 `PC32` 溢出） |
| `P4` | 实时 `.eh_frame` 栈展开与 `H-04` SCC 引用计数回收 | `PASS`（补丁帧内 `_Unwind_Backtrace` 深度 `6`、精确命中的补丁 PC `0x300010001021`；SCC 钉住期间保留 `2` 块 `RX` Slab，释放后立即 `munmap` 降回 `1` 块） |
| `P5` | 全周期 `/proc/pid/maps` 严格 `W^X` 审计 | `PASS`（全部采样点 `rwxp` 页数恒为 **`0`**） |
| `P6` | 守护进程半途 `SIGKILL` 崩溃隔离与重连恢复 | `PASS`（`HOLD_INFLIGHT` 预留未提交页后对守护进程发 `SIGKILL`，`keel_ui_target` 自动回滚未提交页、零中断响应 `STEP`，并接受新守护进程重连在 `254.2 µs` 内完成第 4 代热更新） |

## 5. `confirm` 阶段配对实测对比（`n = 30`，`seed = 20261204970`）

| 负载场景 | `A` (`clang -shared + dlopen`) | `C` (冷启动单次 `JITLink` + UDS) | `B` (常驻 `JITLink` 守护 + UDS 微内核) | `B vs A` 中位变化 (`95% CI`) |
| :--- | :--- | :--- | :--- | :--- |
| `H03-native-elf64-leaf-patch` | `25.51 ms` (`p95 27.97 ms`) | `8.40 ms` (`-67.07%`) | **`0.2472 ms`** (`p95 0.40 ms`) | **`-99.04%`** (`[-99.10%, -98.63%]`, **`103.2x`**) |
| `H03-llvm-hybrid-got-ehframe-patch` | `26.67 ms` (`p95 28.65 ms`) | `8.92 ms` (`-66.97%`) | **`0.3367 ms`** (`p95 0.47 ms`) | **`-98.73%`** (`[-98.97%, -98.47%]`, **`79.2x`**) |

## 6. 结论与 `v0.5.1` 演进衔接

实验充分证实：**宿主常驻裸 `LLVMJITLink` + 跨 UDS `292` 行零依赖 `keel_hotpatch_rt` 微内核**在不向 `keel-ui` 目标进程引入任何 LLVM 依赖的前提下，把跨进程混合后端热更新激活延迟压缩至 **`0.25–0.34 ms`**（超越预设 `-90%` 门禁达 `-98.73% ~ -99.04%`），并天然统一了自研极速 Debug 后端 `.o` 与 LLVM 兜底 `.o` 的重定位与栈展开契约，正式采纳为 `v0.5.1` 开发态热更新目标架构。


## 7. 架构锁定裁决与 `07 §10` 产品实施 `TaskSpec`（2026-12-04 拍板）

- **正式裁决**：锁定本方案（宿主侧常驻裸 `LLVMJITLink` + 目标侧 `~300` 行零依赖 `keel_hotpatch_rt` 跨 UDS 微内核）作为 `v0.5.1` `keelc dev` 热补丁装载的唯一主路线，正式替代原「目标进程内手写多平台重定位加载器」备选方案（[`#133`](https://github.com/jihuayu/keel/pull/133) `KOV-345` 保留为同进程延迟下界对照记录）。
- **机器可读收据草案**：`research/h03_jitlink_uds_hotpatch/capability_receipt_draft.json`

### 产品落地 `TaskSpec`（供 `v0.5.1` 实施阶段排期）

- **目标写集（`write_set`）**：
  - 宿主守护侧：`src/codegen/hotpatch_jitlink_host.{hpp,cpp}`、`CMakeLists.txt`（仅给 `keel_codegen` 追加 `JITLink`、`OrcTargetProcess`、`OrcShared` 组件，严禁引入 `OrcJIT` / `orc-rt`）；
  - 目标微内核侧：`runtime/hotpatch/keel_hotpatch_rt.{h,c}`（仅在 `--dev-hotpatch` 模式下链接进开发态目标可执行文件，Release 构建 `0` 字节注入）。
- **明确非目标（`explicit_non_goals`）**：不在目标 GUI 进程链接任何 LLVM/C++ 库；不在 `COFF_aarch64` 上游就绪前自行手写 Windows ARM64 JITLink 后端（Windows ARM64 固定走双缓冲 `.dll` 回退）。
- **默认参数与灰度开关（`rollout_flag`）**：`keelc dev --hotpatch-engine=jitlink-uds`（支持 `KEEL_DISABLE_UDS_HOTPATCH=1` 一键回退）。
- **失败与取消语义**：`keelc dev` 重定位报错、ABI 不兼容或守护进程异常断开时，微内核自动执行 `drop_client_and_rollback` 释放未提交 `PROT_NONE` 预留页，保持旧世代 `DevCtx` 函数表继续无损服务 UI 事件。
