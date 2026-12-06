# ADR-H-05：受限 IR 自然边界、检查点与活动函数迁移（OSR）裁决

- **关联工单**：`KOV-373`（对应研究卡：`H-05` / `E0-H05-OSR`）
- **绑定设计版本**：`03-ui-hot-reload#H-05` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`rejected`（**否决引入活动函数栈迁移 Active DSU / OSR `C`**；维持默认自然事件边界 `A_wait_natural_boundary`，长循环场景仅提供所有权清空边界的受控检查点分段 `B_safepoint_task_chunking`）
- **证据目录**：`research/runs/E0-H05-OSR/confirm-20261206-r1/`

## 1. 全程序点枚举与对照结果

- **同栈帧大小变量互换反例**：`[acc_sum: i64, loop_i: i64]` 与 `[loop_i: i64, acc_sum: i64]` 帧大小同为 16 字节，证明仅靠栈大小或暂停线程做栈替换必然破坏语义，100% 由显式映射检查拦截；40 个枚举程序点实现零半迁移状态、零重复/遗漏析构。
- **Confirm 30 配对样本**：
  - 受控检查点分段 `B_safepoint_task_chunking` vs `A_wait_natural_boundary`：更新生效等待耗时变化 **`-96.0286%`**（仅 128 B 状态摘要）。
  - 活动栈迁移 `C_active_osr_ir_migration` vs `A_wait_natural_boundary`：计入逐指令映射表构建与校验后变化 `-73.0812%`，比 `B` 更慢且元数据高出百倍、一半活跃作用域点位仍因清理义务无法即时迁移。因此维持默认关闭 `C`。
