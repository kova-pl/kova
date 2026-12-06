# ADR-H-01：事件级固定版本上下文一致性与显式 `DevContext` vs TLS 分派成本裁决

- **关联工单**：`KOV-369`（`https://linear.app/jihuayu/issue/KOV-369`）
- **实验编号与阶段**：`H-01`（Stage A 暂停屏障/重入/跨线程任务恢复一致性门禁 + Stage B `pilot` + Stage C `confirm` 真实 `clang-23 -fPIC` 跨编译单元机器码基准）
- **关联设计依据**：`03｜函数级热更新、UI 状态保持与有界回收设计`、`05｜研究参考、证据边界与实验登记`、`docs/rfcs/0005-stateful-fast-refresh.md`
- **固定源码审计基线**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`
- **边界声明**：本单锁定普通函数与合成任务句柄的事件版本分派契约，不涵盖活动协程栈帧迁移，**亦不自动扩张 `v0.5.1` 产品承诺**。

## 1. 最小所有权台账与 Stage A 确定性屏障门禁

从 `03 §8/9` 抽出的四类句柄职责已固定于 `research/h01_event_version_ctx/barrier_oracle_report.json`：

- **`EventViewGuard`**：仅在单次同步事件周期内强持有 `ProgramView(state_generation, code_epoch)`，严禁逃逸进异步队列或 `StateRoot`；
- **`CodeEpochGuard`**：仅强持有不可变 `CodeTable(code_epoch)`，不反向引用 `ProgramView` 或 `StateRoot`；
- **`DevContext`（显式借用栈参）**：通过首参寄存器（SysV64 `rdi`）在 `A -> B` 调用链间传递；
- **`SyntheticTaskHandle`**：仅持有 `CodeEpochGuard` + 显式值捕获 + 提交目标代际标签。

在“进入 `A@v1` -> 屏障暂停 -> 发布 `v2` -> 同线程嵌套重入新事件 -> 恢复旧事件调用 `B` -> 新起事件”受控序列下：
- **`A_explicit_dev_ctx`、`B_tls_with_raii_save_restore`、`C_explicit_ctx_pinned_table_ptr`** 均精确输出期望序列 `["A@v1", "nested:A@v2->B@v2", "B@v1", "fresh:A@v2->B@v2"]`；
- **反例 `X_mutable_global_slots_unpinned`** 发生 `A@v1 -> B@v2` 跨代撕裂（否决）；
- **反例 `Y_tls_missing_worker_hop_restore`** 在合成任务跨工作线程恢复时漏恢复 TLS，错误读到全局 `B@v2`（否决，证明隐式 TLS 对调度器胶水遗漏高度脆弱）。

## 2. Stage C (`confirm-20261204-r1`) 真实 `x86_64 -fPIC` 跨编译单元实测（`n=30` 配对事件）

使用 `/usr/lib/llvm-23/bin/clang++` 将调用方与被调方编译为独立 PIC `.o` 再链接（阻断跨 TU 内联作弊），对比 `2,000,000` 次（`-O0`）与 `4,000,000` 次（`-O2`）`A -> B` 间接表分派与任务切换：

| 编译档位与工作负载 | 对比候选 vs `A_explicit_dev_ctx` | 主指标 `wall_ms` 中位变化（95% Block CI） | 机器码级机制归因 |
| :--- | :--- | :--- | :--- |
| `H01-debug-o0-2m-calls` (`-O0 -fPIC`) | `B_tls_raii_context` | **`+12.21%`** (`[+11.43%, +13.48%]`) | PIC 跨 TU `thread_local` 解析 + 任务切换压栈恢复慢于寄存器传参 |
| `H01-debug-o0-2m-calls` (`-O0 -fPIC`) | **`C_explicit_ctx_pinned_table`** | **`-28.17%`** (`[-29.52%, -27.35%]`) | 在 `DevContext` 顶层直钉 `CodeTable*`，省去 `-O0` 下 `ctx->view_guard->code_table` 二级访存 |
| `H01-release-o2-4m-calls` (`-O2 -fPIC`) | `B_tls_raii_context` | **`+77.48%`** (`[+76.33%, +79.21%]`) | `-O2` 下间接调用无法外提跨 TU `__tls_get_addr`/TLS 读取，而显式 `rdi` 全程驻留通用寄存器 |
| `H01-release-o2-4m-calls` (`-O2 -fPIC`) | **`C_explicit_ctx_pinned_table`** | **`-3.94%`** (`[-4.63%, -2.52%]`) | 减少热循环内一级指针链加载，稳定快于基线 `A` |

## 3. 四态裁决结论

- **`A_explicit_dev_ctx` + `C_explicit_ctx_pinned_table` 扩展：`adopted`（采纳）**——同时具备类型系统显式可见性（彻底杜绝工作线程切换漏传 TLS 的静默错代）与最优机器码分派延迟（`-O0` 快 `28.2%`、`-O2` 比 TLS 快 `45%+`）。
- **`B_tls_raii_context`：`rejected`（否决作为热更新主分派机制）**——在 `-fPIC` 动态模块边界存在显著 `__tls_get_addr` 与保存/恢复开销，且对异步任务跨线程迁移存在易错隐式耦合。

## 4. r2 零 C++ (`decpp`) LLVM 23 IR 跨编译单元与多跳任务链增量夹具验证

为彻底对齐主分支 `decpp` 零 C++ 约束，我们在 `r2` 中新增纯 Kovar 内核 `research/h01_event_version_ctx/event_epoch_kernel.keel`，并将 `native_dispatch_bench.py` 中的跨编译单元基准从 C++20 迁移为 **100% 纯 LLVM 23 IR（`clang-23 -x ir -fPIC`，使用 LLVM 23 IR `_Thread_local` 与 `clock_gettime(CLOCK_MONOTONIC)`）**，同时补充三代版本（`v1 -> v2 -> v3`）双跳合成任务链一致性门禁（`r2_multihop_task_chain_consistent = true`），完成 `pilot-20261206-r2`（`n=8` 配对事件/负载）与 `confirm-20261206-r2`（`n=30` 配对事件/负载）：

- **`H01-debug-o0-2m-calls`（LLVM 23 IR `-O0 -fPIC`）**：
  - `B_tls_raii_context vs A_explicit_dev_ctx`：`wall_ms` 中位相对变化 **`+15.07%`**（95% CI `[+12.2914%, +17.5834%]`）；
  - `C_explicit_ctx_pinned_table vs A_explicit_dev_ctx`：`wall_ms` 中位相对变化 **`-27.95%`**（95% CI `[-28.4291%, -24.8693%]`）。
- **`H01-release-o2-4m-calls`（LLVM 23 IR `-O2 -fPIC`）**：
  - `B_tls_raii_context vs A_explicit_dev_ctx`：`wall_ms` 中位相对变化 **`+49.93%`**（95% CI `[+49.2834%, +50.4539%]`）；
  - `C_explicit_ctx_pinned_table vs A_explicit_dev_ctx`：`wall_ms` 中位相对变化 **`-3.51%`**（95% CI `[-3.8399%, -2.3894%]`）。
