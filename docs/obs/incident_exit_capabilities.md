# Kovar 自动事故窗口零分配落盘与退出能力回执规范（KOV-399）

## 1. 纯 Kovar 消费边界与 256 KiB 预留区原子落盘

- `compiler/diagnostics/incident_consumer_adapter.keel` 严格作为 `KOV-295` 已提交事件环的只读消费者，绝不篡改 ring 布局、writer 或丢弃策略。
- `runtime/obs/incident_sink.keel`（`@repr(.c) @no_suspend`）在启动期预留内存块上核算单包硬上限（`256 KiB`）与每小时总字节预算：超限或遇磁盘 I/O 背压时立即转入 `DroppedBudget` / `DroppedIoBackpressure` 并递增丢弃计数，绝不阻塞业务线程。
- 落盘统一调用 `rt.sys` 原始原子系统调用（POSIX `openat / write / fsync / renameat`、Windows `FlushFileBuffers + MoveFileExW` + VEH `@no_suspend` 回调），零 C 信号处理器与零 C 录制器。

## 2. 五态退出/崩溃恢复能力回执（`ExitRecoveryClass`）

| 恢复等级 | 触发条件 | 可信边界说明 |
| :--- | :--- | :--- |
| `running_snapshot` | 进程存活在线读取 | 已提交事件前缀 + 现场只读快照槽可读 |
| `normal_exit` | 优雅退出并完成封包冲刷 | 已提交窗口落盘，未提交尾部显式排除 |
| `fatal_packet` | 致命故障触发定长 `FatalPacketV1` / 预留包落盘 | 仅保证定长崩溃包与已提交前缀，标 `Partial` |
| `post_exit_shared_retention` | 进程终止但存在外部共享映射保留页 | 仅可恢复共享映射内已提交槽位，私有内存不可恢复 |
| `unsupported` | `SIGKILL` / 掉电且无共享映射，或致命崩溃未产出包 | 明确返回 `Unsupported` / `Unavailable`，**严禁伪报成功** |
