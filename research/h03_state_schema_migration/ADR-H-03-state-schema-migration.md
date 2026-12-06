# ADR-H-03：显式 StateSchema 状态保留、局部 Reset 与受限状态迁移裁决

- **关联工单**：`KOV-371`（对应研究卡：`H-03` / `E0-H03-SCHEMA`）
- **绑定设计版本**：`03-ui-hot-reload#H-03` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（默认采用 `A_compat_retain_else_local_reset`，并对纯数据记录启用显式字段身份与 `semantic_version` 校验的 `C_declarative_field_map`）
- **证据目录**：`research/runs/E0-H03-SCHEMA/confirm-20261206-r1/`

## 1. 120 组正负例与逐分配点故障回滚证据

- **毫秒改秒同为 `i64` 反例**：`timeout_ms: i64 (semantic_version=1)` -> `timeout_sec: i64 (semantic_version=2)` 在缺少显式转换函数时 100% 拒绝盲目按内存布局保留，果断触发局部 reset。
- **60 正例 + 60 负例 + 逐分配点 OOM/Trap 注入**：旧状态逐字节不变，暂存对象逆序析构且仅执行 1 次，全部状态清理严格先于旧 `TypeOps` `CodeEpochGuard` 释放。
- **Confirm 30 配对样本**：`C_declarative_field_map` 在表单增补字段演化轨迹上较 `A` 降低状态恢复总开销 **`-78.4614%`**（95% CI `[-78.5075, -78.4061]`）。
