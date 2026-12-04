# ADR-H-05：多函数改签名/互递归 SCC 原子双缓冲切表、常驻结构体投影热迁移与后端并发零断连验证

- **状态**：`Adopted`（`confirm-20261204-r1`）
- **关联工单**：Linear [`KOV-344`](https://linear.app/jihuayu/issue/KOV-344) · 承接 [`#141`](https://github.com/jihuayu/keel/issues/141) / [`#145`](https://github.com/jihuayu/keel/pull/145)
- **实验登记**：`research/runs/H-05/{pilot-20261204-r1,confirm-20261204-r1}/`

## 1. 核心架构设计

1. **多 `.o` 互递归与改签名 Continuation 挂起协同重定位（`jitlink_batch_daemon.cpp`）**：
   - 在不引入 `ExecutionSession`、`LLJIT` 或外部 `ld -r` 子进程的前提下，利用 `JITLinkAsyncLookupContinuation` 的非阻塞延续特性：先将同一受波及闭包内全部 `.o`（含业务 `.o` 与自动合成的状态迁移器 `.o`）分配至同一块连续远端 `Slab`，待全批次内部符号均获得最终 `ExecutorAddr` 后一次性唤醒全部外部查找，实现跨 `.o` 互递归与新签名调用单次重定位完成。
2. **不可变世代快照环（`keel_epoch_snap_t` Ring）与后端 In-Flight 请求零撕裂**：
   - 每次 `COMMIT_BATCH` 在后台构造包含全量槽位表与新状态缓冲区的不可变快照，最后通过单条 `atomic_store(&ctx->active_snap, next)` 原子切换；正在执行中的后端 `pthread` 工作线程继续持有旧快照 `pin_rc` 安全跑完旧 ABI 调用链，归零后自动注销 `.eh_frame` 并 `munmap`。
3. **常驻状态结构体（`UiStateRoot` / `ServiceState`）三态分类门禁（`abi_state_classifier.py`）**：
   - **`TIER1_IN_PLACE`**：仅函数体或请求内临时 DTO 变更，零状态搬迁；
   - **`TIER2_PROJECTED_MIGRATE`**：新增带默认值字段、字段重排或安全拓宽（`i32 -> i64`），宿主自动合成 `keel_state_projector` 机器码随同批次 Slab 下发，在切表瞬间完成内存投影；
   - **`TIER3_FAIL_CLOSED_REJECT`**：新增无默认值的底层 OS 裸句柄（如 `raw_handle_t`）或不兼容缩窄，在发送 UDS 前静态拦截并返回 `E_HOTPATCH_NON_DEFAULT_RESOURCE_FIELD`，自动引导回退至 `~22–36 ms` 极速温重启。

## 2. Stage A 五项证明与 `confirm` (`n = 30`) 实测结论

- **`M1` 互递归与改签名多 `.o` 单次重定位**：连续完成 `13` 个世代热切换（`PASS`）。
- **`M2` 后端 4 线程并发请求压测**：在 12 次标量与 48B 结构体指针签名交替切换期间连续处理 **`339,635` 次** In-Flight 请求，**原子批次方案 `0` 撕裂、`0` 崩溃**；非原子逐槽更新对照组当场触发 `SIGSEGV (rc=-11)`（`PASS`）。
- **`M3` 常驻状态重排扩容热迁移**：`16B` 状态平滑演进至字段重排后的 `32B` 状态（`tenant_id=9001`、`checksum=4242`、累计请求计数 `339,640` 从偏移 `@0` 精确迁至 `@16`、`flags=7`，`PASS`）。
- **`M4` 最小重编波及闭包**：`514` 函数工程改 1 个函数签名 + 新增 1 个函数仅重编受波及的 **`K = 7`** 个函数（`PASS`）。
- **`M5` 不兼容裸句柄静态拦截**：`E_HOTPATCH_NON_DEFAULT_RESOURCE_FIELD` 精确阻断且目标服务零中断存活（`PASS`）。
- **`confirm` 中位切换延迟（`n = 30`）**：
  - 多函数改签名批次切换：相对温重启基线降低 **`-98.83%`**（`~36.6 ms -> ~0.43 ms`，`95% CI [-98.84%, -98.80%]`，**`85.5x` 加速**）；
  - 含结构体投影迁移批次切换：相对温重启基线降低 **`-98.69%`**（`~36.3 ms -> ~0.48 ms`，`95% CI [-98.70%, -98.66%]`，**`76.3x` 加速**）。
