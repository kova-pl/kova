# ADR-H-06：Cacheable 资源语义验证与 UI 派生值缓存对比裁决

- **关联工单**：`KOV-374`（对应研究卡：`H-06` / `E0-H06-CACHEABLE`）
- **绑定设计版本**：`03-ui-hot-reload#H-06` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（普通组件保持 `A_recompute_all_derived`；大列表/视图模型提供显式 `B_bounded_explicit_cacheable`，不引入细粒度逐行依赖图 `C` 或 Chordata trace `D`）
- **证据目录**：`research/runs/E0-H06-CACHEABLE/confirm-20261206-r1/`

## 1. 配额失败等价性与 8 维环境失效证据

- **`@pure != Cacheable` 配额等价硬门禁**：将用户配额从 64 KiB 降至 1 KiB 时，重算与 `B_bounded_explicit_cacheable` 缓存命中均确定性抛出 `USER_QUOTA_EXCEEDED`（绝不因命中缓存掩盖本应发生的配额失败）。
- **8 维环境变异零漏失效**：依次变异函数正文、数据版本、字体、DPI、`locale`、`theme`、窗口尺寸与资源版本，旧条目误命中数为 **`0`**。
- **Confirm 30 配对样本（600 行表格 12 帧 UI 演化）**：
  - `B_bounded_explicit_cacheable` vs `A_recompute_all_derived`：派生阶段 `wall_ms` 中位变化 **`-73.1672%`**（95% CI `[-73.4965, -73.033]`）。
  - `C_fine_grained_row_dep_graph` vs `A_recompute_all_derived`：受逐行依赖哈希维护拖累变化 `115.5855%`，性价比不如简洁有界的 `B`。
