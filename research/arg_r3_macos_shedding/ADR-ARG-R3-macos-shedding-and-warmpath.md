# ADR-ARG-R3：macOS 优先的真实降载响应、执行中任务停靠与冷暖路径开销

- **关联工单**：`KOV-745`（对应研究卡：`ARG-R3` / `E0-ARG-R3`，服务 `P-KOV-81`）
- **绑定设计版本**：`ARG-00` / `ARG-03` / `ARG-04` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`inconclusive`（POSIX 复用 UDS 16 批量子授权与安全点停靠机制已验证达标；因当前容器宿主为 Linux x86_64，遵循工单“不用 Linux 结果代替 macOS 证据”铁律，登记 `GAP-ARG-R3-DARWIN-HOST`，待在 macOS 宿主一键复跑最终签收）
- **证据目录**：`research/runs/E0-ARG-R3/confirm-20261206-r1/`

## 1. 暖路径微秒级开销与安全点停靠实测

- **~1 ms 暖路径成对实测**：无治理基线中位 `142.85 μs`；已建立连接 + 16 令牌批量子授权中位 `143.71 μs`（中位增量 `0.32 μs`），首次冷连接 `188.48 μs`，确认零逐函数同步 IPC/持久化操作。
- **阶段边界停靠响应（Confirm 30 配对样本）**：`C_safepoint_phase_parking` 相对 `A_ungoverned_baseline` 将突发压力下前台交互耗时降低 **`-50.3092%`**（95% CI `[-50.6909, -49.7082]`），且在 `PHASE_PARKED` 状态下显式保留 `768 MiB` 已驻留内存账目不清零。
- **诚实能力边界表**：明确将 Apple `QoS` 标注为系统调度优先级提示（非硬 CPU 配额），将运行中无安全点的长 LLVM CGU 标注为 `PHASE_PARKING` 直至边界 ACK，外部非协作测试绝不使用 `SIGSTOP` 冻结伪造曲线。
