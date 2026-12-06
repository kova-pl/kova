# ADR-F-08：全局资源锁、反馈控制与公平调度实验裁决

- **关联工单**：`KOV-355`（对应研究卡：`F-08`，回流 `P-KOV-81`）
- **绑定设计版本**：`ARG-00` / `ARG-02` / `ARG-04` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（采用 `C_lock_dynamic_safe_backfill`：实时压力反馈 + 完整 `execution_profile` 资源锁准入 + 老化队列与保守安全回填）
- **证据目录**：`research/runs/F-08/confirm-20261206-r1/`

## 1. 核心发现摘要

- 在 4-CPU 池并发到达 16 个 4-CPU 阶段（`S1`）时，全员摊薄（`C_share`）因同时常驻内存超额颠簸，首个完整结果时间（`TTFR`）高达 `2114.0 ms`，而完整锁准入（`C_lock`）在 **`12.0 ms`** 即交付首个完整用户结果，平均流转时间从 `2114.0 ms` 降至 **`102.0 ms`**。
- 在 15 组混合争用确认集（`confirm-20261206-r1`，30 配对样本）中，`C_lock_dynamic_safe_backfill` 相对 `B_share_static_dilution` 的平均流转延迟中位变化为 **`-86.913%`**（95% CI `[-86.9248, -86.9069]`），显著优于仅动态摊薄（`C_share`：`2.449%`）。
- 预算守恒违例 `0`、父子内存等待环路 `0`、取消泄漏 `0`。

## 2. 后续产品 `TaskSpec`

```text
TaskSpec {
  problem_and_user_effect: Cross-worktree build/test admission without RAM thrashing or multi-process gaming
  implementation_commit_base: 8bea5cd6179acd7510cce291e7e3dad055606f1b
  design_document_and_sections: ARG-02, ARG-04
  upstream_contract_versions: kovar.research.experiment-manifest.v1
  write_set_and_explicit_non_goals: stage1/resource_governor.keel (pure Kovar, zero C++); non-goal: ML cost daemon
  default_algorithm_and_parameters: Full-profile lock admission + linear wait aging (0.15) + Slurm-style conservative safe backfill
  supported_target_and_language_subset: macOS/Linux/Windows local single-user coordinator
  input_output_examples: PhaseRequest -> f08_can_safe_backfill -> admit/defer
  failure_and_cancellation_semantics: Immediate ledger release on cancel; min-1 progress floor under extreme external load
  tests_and_failure_injection_cases: S1 16x4CPU wave, S2 short LSP backfill, parent-child RAM reservation
  experiment_id_and_preregistered_thresholds: F-08 (mean_flow_ms <= -25% vs static dilution, 0 budget violations)
  rollout_flag_and_rollback: --resource-governor=lock-backfill|lock-strict
  expected_receipt: CapabilityReceipt(id=driver.global_resource_lock_governor, state=experimental)
}
```
