# Kovar 编译研究开工检查表（E0 标准入口）

每张 `research:experiment` / `research:design` 工单（`F-01..F-10`、`N-01..N-12`、`H-01..H-08`、`R-20..R-28`）在编写原型或启动测量前，必须逐项核对以下检查单。本检查表遵循 [05 研究协议](https://linear.app/jihuayu/document/05研究参考证据边界与实验登记-a476af4e6353)、[07 路线与验收](https://linear.app/jihuayu/document/07远期交付路线跨模块契约与验收门禁-d34b2dbc14c5) 与 [08 研究开工索引](https://linear.app/jihuayu/document/08编译研究开工索引issue-映射与实验交付-7609ced16abe)。

## 一、开工前事实与写集检查（Pre-Flight）

- [ ] **1. 工单占位与防撞车**：已核查 Linear `KOV` 团队全部 `In Progress` / `In Review` 工单写集，确认无路径重叠，且绝不触碰进行中的产品实施任务。
- [ ] **2. 锁定真实代码与工具链版本**：已在 `manifest.json` 中填入精确 `keel_sha`（及必要的本地合流 `swarm_lane_sha`）、语料仓 commit、实际宿主 OS/内核、LLVM 版本与 `target_tuple`；未出现任何 `TBD` 占位符。
- [ ] **3. 核对现有能力与缺口**：已查阅 `research/registry/evidence_audit_kov320_334.md` 与 `baseline_environment.json`；若某 CLI 子命令或宿主工具链尚未合流/不匹配，已在 `toolchain_gap_records` 如实登记缺口，不把拟议 CLI 写成已完成能力。
- [ ] **4. 单一主指标与可证伪假设**：仅设 **1 个** `primary_metric`，明确可被否决的问题、默认基线候选、消融组及非目标组 `guardrail_metrics`。
- [ ] **5. 原型变量隔离与支持分母**：原型仅变动 1–2 个核心变量；明确列出 `support_denominator`（共同支持子集与显式 `unsupported` 列表），严禁用静默 LLVM fallback 冒充原生或新路径成功。

## 二、阶段 A：正确性与故障夹具门禁（进入性能测量前必过）

- [ ] **6. 正例与确定性负例齐全**：已覆盖 `C0` 语义/ABI 正例、预期拒绝负例，以及本卡对应的 `05 §8` 并发/崩溃/权限/失效边界夹具。
- [ ] **7. 零语义退化验证**：clean / incremental / cache-hit / parallel 在受支持集合上的输出产物与诊断完全一致；存在错误命中、UAF、越权或半产物复活时禁止进入阶段 B/C。

## 三、阶段 B：有界 Pilot 与预算冻结（不混入最终确认集）

- [ ] **8. 有界初始预算**：已在 `resource_budget` 设定明确的 `max_cpu_hours`、`max_wall_minutes`、`max_process_tree_rss_mib`、`max_scratch_mib`、`max_remote_bytes`、`max_variant_count` 与 `max_tuning_rounds`（默认 ≤ 2 轮）。
- [ ] **9. 独立 Pilot 采样**：默认每配置至少 8 组随机配对运行（`dataset_phase: "pilot"`），校验测量噪声、采样间隔（进程树同时 RSS/PSS vs OS 单子进程 `ru_maxrss`）、磁盘物理分配字节（`st_blocks * 512` + 去重 inode）与 `/proc/<pid>/io` 读写口径（不可测项填 `"unsupported"`，严禁填 `0`）。
- [ ] **10. 确认前参数与样本冻结**：根据 Pilot 实测成本冻结正式 `confirm` 样本量、配对随机种子 `paired_randomization_seed` 与选型阈值；后续若修改参数或成功标准，必须递增 `experiment_revision` 并保留旧版数据。

## 四、阶段 C：确认集执行与统计纪律

- [ ] **11. 训练 / 验证 / 留出严格按工程或会话隔离**：调参仅使用 `train`/`validation` 语料；`holdout` 留出集仅在参数冻结后运行一次；`real` 与 `generated` 语料分开汇报，禁止混成单一平均值。
- [ ] **12. 会话分块统计与低样本尾部分位保护**：编辑轨迹按独立启动会话（`session_id`）分块重采样（Block Bootstrap）；当有效样本或会话块不足（`< 20` 样本或 `< 10` 会话块）时，`p95` 仅标记为 `descriptive_low_sample_only`，禁止作为稳定统计裁决依据。
- [ ] **13. 失败样本与无效环境运行严格区分**：
  - 候选自身 OOM、超时、崩溃、错误输出或 GC 停顿必须记为 `candidate_failed`，保留在可靠性分母中，禁止按异常值剔除；
  - 仅命中运行前预登记 `ENV_*` 条件的外部环境故障可记为 `invalid_environment`，且必须保留原始样本与错误原因。
- [ ] **14. 可重放校验**：运行 `python3 research/harness/schema_validator.py` 与 `python3 research/harness/analyze_runs.py` 全绿，原始样本可确定性重算出 `analysis_summary.json`。

## 五、收尾、四态裁决与产品交接边界

- [ ] **15. 四态裁决与 ADR 归档**：结论明确归入 `adopted` / `rejected` / `inconclusive` / `unsupported` 之一，产出中文 ADR，记录未覆盖条件与 `revisit_trigger`。
- [ ] **16. 严守产品默认边界**：**研究工单进入 `In Review` / `Done` 绝不自动启用产品默认开关，也不自动并入 `v0.5.1` 交付范围**；仅当结论为 `adopted` 时，按 `07 §10` 填写独立产品实施 `TaskSpec` 与 `CapabilityReceipt` 草案并交由后续版本讨论排期。
