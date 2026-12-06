# ADR-R-22：ThinLTO 缓存键、强计划绑定与跨应用复用验证裁决

- **关联工单**：`KOV-379`（对应研究卡：`R-22`）
- **绑定设计版本**：`04-release-llvm-cache#R-22` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（显式 `--lto=thin` 模式采用 `D_kovar_strong_plan_cache` 强计划绑定缓存；默认 Release 维持普通非 LTO 方案 `A`）
- **证据目录**：`research/runs/R-22/confirm-20261206-r1/`

## 1. 强制碰撞负例与真实 `llvm-lto2-22` 增量结果

- **强制负例通过**：构造两个不同 `StrongPlanDigest`（动态导出 `px` vs 内部化 `pl`）碰撞同一 mock opaque key `llvmcache-MOCKCOLLISION`，Kovar side-table 100% 触发隔离重算，错对象提升数为 **`0`**。
- **Confirm 30 配对样本（6 模块修改 1 叶模块）**：
  - `C_upstream_lto2_cache` vs `B_thinlto_no_cache`：`wall_ms` 中位变化 **`-33.2471%`**（95% CI `[-55.7048, -28.4206]`）。
  - `D_kovar_strong_plan_cache` vs `B_thinlto_no_cache`：`wall_ms` 中位变化 **`-48.8425%`**（95% CI `[-59.7169, -23.6729]`），兼具 `StrongPlanDigest` 防串应用安全保障与缓存命中提速。
