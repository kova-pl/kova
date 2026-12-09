# Kovar 纯 Kovar 运行时有界语义事件流与资源账本规范（KOV-295）

## 1. 唯一下沉底座与去 C 边界

`runtime/obs/{events,event_ring,ledger}.kova` 是 Kovar 运行时语义事件与 owner 资源账本的**唯一纯 Kovar 生产者底座**：

- 100% 运行在顶层 `rt.obs.*` 包内，所有数据结构均声明 `@repr(.c)`，所有热路径函数均受 `@no_alloc @no_suspend` 静态门禁约束（`E0219` 禁止隐式堆分配、`E0925` 禁止反向导入 `std.*` / `stage1.*`）。
- 零 `.c` / `.cpp` 实现代码；不锁外部采集器、不做同步磁盘/网络 I/O。

## 2. 语义事件族与默认隐私门禁

`RtSemanticEvent` 固定为 64 字节（单缓存行对齐），覆盖 7 类语义事件族：

1. `TaskLifecycle`：`TaskAdmit / TaskCommit / TaskCancelRequest / TaskCleanupBegin / TaskCleanupDone / TaskQuiescent / TaskDestroy`
2. `WaitProtocol`：`WaitEpochEnter / WaitCommit / WaitTerminalWake / WaitTerminalTimeout / WaitTerminalCanceled`
3. `ResourceOwnership`：`ResourceBindOwner / ResourceTransferOwner / ResourceClose`
4. `IslandBudget`：`IslandBudgetGrant / IslandRetain / IslandEvacuate`
5. `IoLifecycle`：`IoSubmit / IoProgress / IoOrphaned / IoFinalComplete`
6. `LockContention`：`LockWaitBegin / LockAcquireHold / LockRelease`
7. `PauseAttribution`：`PauseSystemStack / PauseDrainBarrier / PauseEpochSwitch`

所有事件携带 `PrivacyClass`，默认拒绝 `ForbiddenSensitive`（仅记 `dropped_privacy_denied` 计数，不占用环形槽位）。

## 3. 有界非阻塞环与缺口可见性

- 每个生产者独享 2 的幂次容量槽位（页对齐物理字节预算受 `global_cap_bytes` 硬封顶）。
- 采集器掉线（`collector_online == 0`）或环满（`occupied >= capacity_slots`）时热路径**永不阻塞业务线程**，立即执行 `drop-newest` 并精确记录 `dropped_ring_full`、`gap_intervals_count` 与 `[first_gap_start_seq, last_gap_end_seq]` 缺口区间。

## 4. 资源账本与 L2 静默回收铁律

- `OwnerResourceLedger` 按 `(owner_id, owner_gen, region_id)` 积分计算 `retained_byte_ns_accum`（导出 `retained_byte_seconds`）及 `max_observed_pause_ns`。
- `known_dead_lower_bound_bytes` 严格作为已证死亡字节下界（`exact_live_known == 0`），绝不冒充或伪造真实存活字节数 `live_bytes`。
- L2 取消仅在 `can_reclaim_canceled_region`（`cleanup_debt_items == 0 && external_borrows_active == 0 && in_flight_io_count == 0 && cleanup_completed == 1`）成立后允许物理回收。
- 默认开启范围交由 E14/E16 实测与 `KOV-330` 采用门独立签收。
