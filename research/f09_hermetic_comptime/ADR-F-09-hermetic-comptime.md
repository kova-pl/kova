# ADR-F-09：Hermetic Comptime 的输入闭包、缓存与批量求值验证裁决

- **关联工单**：`KOV-356`（对应研究卡：`F-09`）
- **绑定设计版本**：`01-shared-foundation#F-09` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（默认采用 `B_explicit_closure_batch` 显式能力白名单 + `InputReceipt` 持久复用；`C_observed_replay_batch` 仅作 `--verify-comptime-hermetic` 审计模式）
- **证据目录**：`research/runs/F-09/confirm-20261206-r1/`

## 1. 正交消融与防漏依赖证据

- **零漏依赖门禁**：文件正文、目录成员列表、`TargetLayout`（`x86_64-le-64` vs `wasm32-le-32`）、确定性 `seed` 五类变异产生 `5 / 5` 个独立哈希键（`missed_dependency_false_hits = 0`）；未声明文件、环境变量密钥、系统时钟与外连 socket 四类负例 100% 拦截拒绝写入共享 CAS。
- **求值复用 vs 进程批量启动拆账（Confirm 30 配对样本）**：
  - 逐进程启动惩罚（`A_no_cache_per_proc` vs `A_no_cache_batch_proc`）：子进程拉起使耗时膨胀 **`+1279.0338%`**。
  - 在同样已开启单进程批量的公平基线下，`B_explicit_closure_batch` 较 `A_no_cache_batch_proc` 进一步降低 `wall_ms` **`-77.3896%`**（95% CI `[-78.2104, -77.3268]`）；`C_observed_replay_batch` 降低 **`-71.3187%`**。

## 2. 后续产品 `TaskSpec`

```text
TaskSpec {
  problem_and_user_effect: Safe cross-worktree CAS reuse for hermetic comptime without silent stale hits
  implementation_commit_base: 8bea5cd6179acd7510cce291e7e3dad055606f1b
  design_document_and_sections: 01-shared-foundation#F-09
  upstream_contract_versions: kovar.research.experiment-manifest.v1
  write_set_and_explicit_non_goals: stage1/comptime_receipt.keel (pure Kovar, zero C++); non-goal: caching wall-clock or secret env
  default_algorithm_and_parameters: Explicit capability whitelist (declared_files, declared_dirs, TargetLayout, seed) + blake2b InputReceipt
  supported_target_and_language_subset: Stage1 pure-Kovar comptime VM (16/18 registered classes; 2 non-hermetic explicitly unsupported)
  input_output_examples: ComptimeInputReceipt -> comptime_is_shareable_in_cas -> bool
  failure_and_cancellation_semantics: Immediate rejection from shared CAS on any undeclared capability bit
  tests_and_failure_injection_cases: 5 input mutations + 4 adversarial non-hermetic capability injections
  experiment_id_and_preregistered_thresholds: F-09 (0 missed-dep false hits, wall_ms <= -25% vs batch no-cache)
  rollout_flag_and_rollback: --comptime-cache=explicit|off
  expected_receipt: CapabilityReceipt(id=stage1.hermetic_comptime_cas, state=experimental)
}
```
