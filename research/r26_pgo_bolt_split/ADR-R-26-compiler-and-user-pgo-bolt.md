# ADR-R-26：编译器自身与用户程序 PGO/BOLT 的分离评估裁决

- **关联工单**：`KOV-383`（对应研究卡：`R-26`）
- **绑定设计版本**：`04-release-llvm-cache#R-26` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`inconclusive`（用户默认 Release 保持无 PGO 锁定基线 `A_locked_release_no_pgo`；插桩 PGO 作为显式 `--pgo=instr` 模式保留；硬件采样 PGO 与 `BOLT` 在无 PMU LBR 容器环境诚实标 `unsupported`）
- **证据目录**：`research/runs/R-26/confirm-20261206-r1/`

## 1. 双轨独立留出实测与全生命周期构建账本

- **工具链与 Profile 卫生门禁**：损坏 `.profdata` 100% 非零退出码拦截（绝不静默吞错报成功）；编译器自身 PGO 摘要进入 `CompilerBuildIdentity`，用户程序 PGO 摘要独立进入 `UserReleaseActionKey`。
- **轨道 I（编译器自身模拟核，留出输入 Confirm 30 配对样本）**：
  - 无 PGO 构建耗时 `56.132 ms` vs 插桩采集+合并+二阶段重编全周期 `132.784 ms`。
  - 留出集运行耗时变化：**`-5.5003%`**（95% CI `[-6.6945, -4.3935]`）。
- **轨道 II（用户 Release 程序，留出输入 Confirm 30 配对样本）**：
  - 无 PGO 构建耗时 `52.522 ms` vs 插桩全周期 `131.801 ms`。
  - 留出集运行耗时变化：**`-0.0951%`**（95% CI `[-0.2723, 0.8592]`）。
