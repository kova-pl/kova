# 研究：固定工作负载调度车道（`Foreground/Normal/Background/CleanupReserve`）反优先级反转实验（KOV-1328 · S3-2）

## 背景与动机

本实验为严格**条件触发研究**（阻塞于 `KOV-1325` GooseDB 实测与 `KOV-1327` 单轨纯 Kova 调度核）：仅当应用层“分批 Compaction 让出 + `PermitPool` + `CleanupReserve`”仍无法同时压住前台短查询 P99.9 与后台清理饥饿时，才评估在 `runtime/sched/core.keel` 内引入固定 4 条车道；**坚决禁止引入用户可插拔 `pick_next` 调度 SPI**。

## 核心设计方案

1. **固定 4 车道与确定性配额轮转（无动态插件 SPI）**：
   - `CleanupReserve`（最高保底份额：取消排空与 FFI/锁释放永不饿死）；
   - `Foreground`（短延迟查询车道，配额权重 `8`）；
   - `Normal`（常规请求车道，配额权重 `4`）；
   - `Background`（Compaction / 批量整理车道，保底进度配额权重 `1`，防止 `0%` 饿死）。
2. **反优先级反转协议（Ticket Lock Boost）**：
   - 当低优先级 `Background` 任务持有共享元数据锁且 `Foreground` 任务在 `WaitSlotCore` 上等待该锁时，调度核通过保底 `Background` 配额槽 + 持锁期间临时继承 `Foreground` 派发槽位，确保持锁 `Background` 任务在有界步数内完成临界区并释放锁。

## 影响仓库与写集范围

- `repo:kovar`：`docs/rfcs/fixed_scheduler_lanes_research.md`、`tests/research/sched_lanes_priority_inversion.keel`。

## 备选方案与否决理由

- **否决方案 A**：严格静态优先级抢占（`Foreground` 非空时永不调度 `Background`）。否决理由：在 `Background` 持有 SSTable 元数据锁且 `Foreground` 持续涌入时，必定引发经典优先级反转死锁。
- **否决方案 B**：向业务层暴露自定义 `SchedulerPolicy::pick_next` trait。否决理由：破坏单轨调度器缓存局部性与公平性不变量，引入不可验证的线上饥饿故障面。

## 验收门禁与开放问题

- 在 `KOV-1325` GooseDB 参考负载上，应用层分批让出已将前台 P99.9 控制在 `420us`；本实验保留完整 4 车道 + 反优先级反转确定性仿真模型作为 v0.6+ 储备对照，默认维持 `runtime/sched/core.keel` 单队列 + `CleanupReserve` 零多队列探测开销。
