# ADR-ARG-R2：资源成本估计、历史画像与异质测试预算裁决

- **关联工单**：`KOV-744`（对应研究卡：`ARG-R2` / `E0-ARG-R2`，服务 `P-KOV-81`）
- **绑定设计版本**：`ARG-01` / `ARG-02` / `ARG-04` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（采用 `D_class_historical_quantiles` 分类 P90 历史画像 + 显式线程/组声明，冷启动与版本变更强制回退 `C_fixed_conservative_weights`；不引入复杂特征或 ML 服务）
- **证据目录**：`research/runs/E0-ARG-R2/confirm-20261206-r1/`

## 1. 关键证据摘要

- **完整方案非凸防截断验证**：`(4 CPU, 1024 MiB)` 与 `(1 CPU, 3072 MiB)` 非法逐维截断合成 `(1 CPU, 1024 MiB)` 被纯 Kovar 选择器确定性拦截；工具链 `epoch` 升级与父保留内存（`parent_retained_mib`）防重复计费 100% 通过。
- **独立留出集（Confirm 30 配对样本）**：
  - `D_class_historical_quantiles` vs `C_fixed_conservative_weights`：批次完成耗时中位变化 **`-27.2727%`**（95% CI `[-28.2636, -26.2788]`），消除单线程测试被过度预留导致的槽位空置。
  - `D_prestart_light_features` vs `C_fixed_conservative_weights`：中位变化 `-27.2727%`，较简单分类 P90 画像无额外显著优势，遵循奥卡姆剃刀仅保留分类历史统计 `D_class_historical_quantiles`。

## 2. 后续产品 `TaskSpec`

```text
TaskSpec {
  problem_and_user_effect: Prevent 1-thread tests from wasting CPU slots while guarding multi-thread/DB RAM spikes
  implementation_commit_base: 8bea5cd6179acd7510cce291e7e3dad055606f1b
  design_document_and_sections: ARG-01, ARG-02, ARG-04
  upstream_contract_versions: kovar.research.experiment-manifest.v1
  write_set_and_explicit_non_goals: stage1/cost_estimator.keel (pure Kovar, zero C++); non-goal: ML predictor
  default_algorithm_and_parameters: Per-(category, toolchain_epoch) rolling P90 ExecutionProfile with mandatory fixed fallback
  supported_target_and_language_subset: All kovar build/check/test phases
  input_output_examples: (test_1t, epoch=1) -> ExecutionProfile(1000m, 320MiB)
  failure_and_cancellation_semantics: Fallback to C_fixed_conservative_weights on missing/corrupt stats or version change
  tests_and_failure_injection_cases: Non-convex tuple synthesis rejection, epoch bump invalidation, parent RAM accounting
  experiment_id_and_preregistered_thresholds: E0-ARG-R2 (makespan <= -15% vs fixed weights on holdout)
  rollout_flag_and_rollback: --cost-model=class-p90|fixed
  expected_receipt: CapabilityReceipt(id=driver.class_p90_cost_profile, state=experimental)
}
```
