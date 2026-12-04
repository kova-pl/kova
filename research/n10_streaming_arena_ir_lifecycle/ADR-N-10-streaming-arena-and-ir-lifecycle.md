# ADR-N-10：原生 IR 流式 `ScratchArena` 生命周期、有界背压队列与磁盘增长裁决（KOV-366）

- **状态**：`Adopted`（确认实验通过：采纳 `B_streaming_scratch_arena_bounded_queue` 两级分离内存池 + `8` 槽有界背压队列 + 进程内资源软准入票据；否决 `C_persisted_lowered_fn_memo` 额外持久化 `LoweredFunction`）
- **关联工单**：Linear `KOV-366`（`N-10`） · 衔接 `KOV-320` / `KOV-322`
- **基线快照**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 核心架构裁决

1. **两级分离内存池：`ModuleSpine`（只读签名骨架池）+ `ScratchArena`（每函数流式暂存区）**：
   - 将跨函数共享的 `32B` 紧凑签名骨架与函数体局部 AST / `TypedHIR` / `LoweredFunction` 物理隔离；每个函数走完 `sema → lower → emit` 后立即执行 `arena_reset(&scratch)`（`O(1)` 指针归零）。
   - `2,000` 函数（含 `1,500` 节点巨型函数）实测：编译器活跃 IR 内存从整包驻留模式（`A`）的 `32,911,616 B`（`31.39 MiB`）骤降至 **`168,192 B`**（`164.25 KiB`，单函数 Scratch 水位仅 **`96,000 B`**，活跃 IR 内存压降 **`-99.49%`**）。
   - 因 `96 KiB` 暂存区常驻 CPU L2 Cache、零 `malloc` 缺页中断，确认实验（`confirm-20261204-r1`）总进程峰值 RSS 下降 **`-88.24%`**，同时编译墙钟耗时同步缩短 **`-42.17%`**（95% CI `[-45.53%, -24.02%]`）。
2. **进程内资源软准入与取消零泄漏**：
   - 明确标注当前适配器为**进程内软准入（In-Process Soft Admission）**（跨进程全机硬上限由 `F-08` / `KOV-355` 独立裁决）；中途取消任务 `100%` 归还活跃槽位与内存额度（`0` 票据泄漏），超预算任务返回结构化 `E_BUDGET_EXCEEDED_DIAGNOSTIC` 且不破坏缓存。
3. **否决持久化 `LoweredFunction`（`C`）**：
   - 原生 lowering + 局部寄存器分配本身已压入微秒级，额外将 `LoweredFunction` 落盘使写入字节暴涨 **`+2088.52%`**（`8.40 MiB` vs `192 KiB`）且总耗时劣于纯内存流式 `B`。
