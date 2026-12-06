# ADR-R-25：冷热 Admission、淘汰成本与跨项目容量公平性裁决

- **关联工单**：`KOV-382`（对应研究卡：`R-25`）
- **绑定设计版本**：`04-release-llvm-cache#R-25` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`inconclusive`（机制验证通过：`B_size_cost_doorkeeper` 与 `C_freq_cost_tenant_fair` 在合成多租户留出集上分别降低净重算成本 `-68.8521%` 与 `-68.6929%`；严格按工单纪律“缺少真实长期 trace 时只交合成可行性/证据不足”，保持 `KOV-335` 现行默认不变）
- **证据目录**：`research/runs/R-25/confirm-20261206-r1/`

## 1. 安全门禁与留出集可行性摘要

- **安全与隔离门禁**：活跃 `lease/pin` 误驱逐数 `0`，跨租户同 `obj_id` 存在性探测泄露数 `0`，模拟器与真实文件物化回放命中数 100% 一致。
- **0.5x 容量多租户突发大对象冲刷（Confirm 30 配对样本）**：
  - `B_size_cost_doorkeeper` vs `A_simple_byte_lru`：净重算关键路径变化 **`-68.8521%`**（95% CI `[-69.3733, -68.366]`），且无需每次读取重写索引（低写放大）。
  - `C_freq_cost_tenant_fair` vs `A_simple_byte_lru`：净重算关键路径变化 **`-68.6929%`**，但每次命中更新频率增加索引写放大，故实验候选优先推荐更简洁的 `B_size_cost_doorkeeper`。
