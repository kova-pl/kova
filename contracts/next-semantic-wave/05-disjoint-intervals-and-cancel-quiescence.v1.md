# 正式语言合同 C5：不相交区间权限与 `TaskScope` 取消静默并行契约（v1.0）

- **合同编号**：`kova.contract.disjoint-interval-taskscope.v1`
- **关联专题与工单**：PSC 02 `T6` · `P-KOV-129`（`KOV-1153`–`1157`）
- **裁决状态**：**Adopt（$O(1)$ 常量索引判不等 + $O(k)$ `partition_mut` 线性令牌 + 取消静默屏障）**；**Reject** 默认 SMT 求解器

## 1. 四条并发安全红线（`E0950`–`E0953`）

- `E0950`：重叠区间同时请求可变写令牌拒绝；
- `E0951`：`PartitionMut[T]` 存活期间父容器锁定（`ParentBufferLocked`），禁止 `push`/`reserve`/`clear`/`drop`；
- `E0952`：分区令牌禁止逃逸出 `task.scope`；
- `E0953`：**取消静默铁律**——发生 `Err`/trap/`cancel` 后，`task.scope` 必须等待全部持有分区的子任务退出并达到终态静默（quiescent）后，才允许恢复父作用域对原缓冲区的读写与析构权限。
