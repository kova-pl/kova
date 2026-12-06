# ADR-R-20：CGU 稳定分组、跨项目复用与优化质量对照裁决

- **关联工单**：`KOV-377`（对应研究卡：`R-20`）
- **绑定设计版本**：`04-release-llvm-cache#R-20` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（采用 `C_hot_call_affinity_bounded` 保留热调用关联的有界稳定分组，`partition_version` 强制入键）
- **证据目录**：`research/runs/R-20/confirm-20261206-r1/`

## 1. 100 次修改重排率与真实 `clang-23 -O2` 增量证据

- **100 次函数增删/移动/正文修改的桶失效重排率**：
  - `A_decl_index_round_robin`：`53.12%`（声明插入导致全模块连锁重排）
  - `B_stable_symbol_bucket`：`9.38%`
  - `C_hot_call_affinity_bounded`：`9.38%`
- **Confirm 30 配对真实 `clang-23 -x ir -O2` 增量编译对比**：
  - `C_hot_call_affinity_bounded` vs `A_decl_index_round_robin`：`wall_ms` 中位变化 **`-83.2292%`**（95% CI `[-83.7431, -82.2663]`），对象落盘字节减少 **`-82.2034%`**。
  - `B_stable_symbol_bucket` vs `A_decl_index_round_robin`：`wall_ms` 中位变化 `-83.1072%`。
