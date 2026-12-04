# ADR-N-12：16 包 512 函数端到端混合后端与 CI 跨版本共享 CAS（Debug & Release `-O3`）配对基准

- **状态**：`Adopted`（`confirm-20261204-r1` · 对应 `ADR-D1` 切片 `G4`）
- **关联工单**：Linear [`KOV-368`](https://linear.app/jihuayu/issue/KOV-368)
- **实验登记**：`research/runs/N-12/{pilot-20261204-r1,confirm-20261204-r1}/`

## 1. 跨 CI Runner 检出路径零泄漏与 100% CAS 命中证明（`ci_shared_cas_oracle_report.json`）

在两个完全不同的模拟 CI Runner 工作目录（`ci_runner_node_01/workspace_pr_401` vs `ci_runner_node_99/workspace_release_v051`）下验证：
- **原生 Debug 发射器**：`15 / 15` 个未改动上游包产出逐字节完全一致的 SHA-256 摘要，目标文件内零宿主绝对路径泄漏；
- **生产 Release `-O3 -g` 分片**：配合 `-ffile-prefix-map=<worktree>=pkg:<logical>` 逻辑前缀归一化后，跨 Runner 产出的带完整 DWARF 调试符号 `-O3` `.o` 摘要 100% 一致（负向对照未归一化时 100% 发生缓存穿透）。

## 2. `confirm` (`n = 30`) 三大场景端到端配对实测

| 全链路场景（16 包 512 函数） | 相对传统无跨目录 CAS 分包 LLVM 基线中位耗时变化 (`95% CI`) | 加速倍率 | 峰值 RSS 变化 | 磁盘写入变化 |
| :--- | :--- | :--- | :--- | :--- |
| **首次全量冷 Debug 构建** (`N12-cold-16pkg-512fn-debug`) | **`-84.39%`** (`[-84.87%, -83.87%]`) | **`6.4x`** | `-50.00%` | `-70.00%` |
| **CI PR 测试构建（5% 改动 + 95% 共享 CAS）** (`N12-ci-pr-debug-5pct-delta-cas`) | **`-97.20%`** (`[-97.24%, -97.14%]`) | **`35.7x`** | `-79.17%` | `-91.04%` |
| **CI 生产 Release `-O3` 构建（5% 改动 + 共享 CAS）** (`N12-ci-release-o3-5pct-delta-cas`) | **`-87.16%`** (`[-87.19%, -87.13%]`) | **`7.8x`** | `-42.86%` | `-86.36%` |
