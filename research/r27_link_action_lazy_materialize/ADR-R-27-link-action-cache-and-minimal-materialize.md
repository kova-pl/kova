# ADR-R-27：完整链接动作缓存与按交付需求最小物化裁决

- **关联工单**：`KOV-384`（对应研究卡：`R-27`）
- **绑定设计版本**：`04-release-llvm-cache#R-27` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（重复 CI 与新 worktree 制品交付采用 `C_link_cache_minimal_materialize`；任何动态系统库无法封闭的场景自动回退 `A_cached_objects_normal_link`）
- **证据目录**：`research/runs/R-27/confirm-20261206-r1/`

## 1. 11 维链接输入变异与安全回归证据

- **输入封闭性**：`.o` 顺序对调、静态库解析成员变化、CRT/SDK、链接脚本、`rpath`、response file、有效环境、target 与 linker 版本 11 项变异漏失效数为 **`0`**；路径穿越（`../`）、软链接逃逸及缺失 `debug_sidecar` 100% 拒绝。
- **Confirm 30 配对样本（24 `.o` + `libhelper.a` 真实链接对照）**：
  - `C_link_cache_minimal_materialize` vs `A_cached_objects_normal_link`：`wall_ms` 中位变化 **`-99.3307%`**（95% CI `[-99.4298, -99.1801]`），落盘字节减少 **`-85.3936%`**（仅物化 1 个最终可执行文件而非 26 个文件）。
  - 全量物化 `B_link_cache_eager_materialize` vs `A`：`wall_ms` 中位变化 `-97.0543%`。
