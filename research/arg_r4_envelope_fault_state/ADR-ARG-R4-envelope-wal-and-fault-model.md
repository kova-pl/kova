# ADR-ARG-R4：预算信封先持久化与全局协调故障状态模型裁决

- **关联工单**：`KOV-746`（对应研究卡：`ARG-R4` / `E0-ARG-R4`，回流 `P-KOV-81`）
- **绑定设计版本**：`ARG-02` / `ARG-03` / `ARG-04` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（采用 `C_coarse_envelope_wal_subgrant`：粗粒度预算信封先 `WAL + fsync` 持久化 + 信封内内存快速子授权 + 重启按最坏上限保守保留；彻底否决异步补日志 `A_async_log_unsafe`）
- **证据目录**：`research/runs/E0-ARG-R4/confirm-20261206-r1/`

## 1. 状态模型穷举与 10 类故障注入证据

- **异步补日志最小安全反例**：证明先发授权后异步刷盘在协调器崩溃切换至 `epoch 2` 后必然造成 `8 CPU > 4 CPU` 双倍超发，已在阶段 A 永久封禁。
- **30 组状态枚举 × 10 类故障注入**：`unpersisted_grant_executions = 0`、`double_granted_on_recovery = 0`、`duplicate_release_overcredit = 0`、`(pid, proc_start_ticks, boot_epoch_lo)` 防 PID 复用误认 `0`、旧 `grant_revision` 迟到 `park ACK` 误处理 `0`、`parked` 内存误清零 `0`。
- **真实 `os.fsync` 延迟对比（Confirm 30 配对样本）**：`C_coarse_envelope_wal_subgrant` 相对每次子授权同步落盘 `B_per_subgrant_sync_fsync` 将 24 次子授权周期 `wall_ms` 降低 **`-58.73%`**（95% CI `[-59.2773, -58.2569]`），写出字节减少 `-88.5047%`。

## 2. 后续产品 `TaskSpec`

```text
TaskSpec {
  problem_and_user_effect: Crash-safe coordinator budget persistence without per-CGU fsync latency bottlenecks
  implementation_commit_base: 8bea5cd6179acd7510cce291e7e3dad055606f1b
  design_document_and_sections: ARG-02, ARG-03, ARG-04
  upstream_contract_versions: kovar.research.experiment-manifest.v1
  write_set_and_explicit_non_goals: stage1/envelope_wal_protocol.keel (pure Kovar, zero C++); non-goal: SQLite dependency or TTL auto-reclaim
  default_algorithm_and_parameters: Length+blake2b32 framed append-only WAL + fsync before envelope grant; worst-case ceiling retention until (pid, start_ticks, boot_id) exit verified
  supported_target_and_language_subset: macOS/Linux/Windows local single-user coordinator
  input_output_examples: PersistedEnvelope -> arg_r4_can_subgrant_in_memory -> bool
  failure_and_cancellation_semantics: Halt new grants immediately on WAL ENOSPC/EIO; idempotent op_id on duplicate RELEASE
  tests_and_failure_injection_cases: 10 crash/race points including truncated CRC, stale park ACK, and PID reuse
  experiment_id_and_preregistered_thresholds: E0-ARG-R4 (0 safety violations, wall_ms <= -50% vs per-subgrant fsync)
  rollout_flag_and_rollback: --coordinator-wal=coarse-envelope|strict-every-grant
  expected_receipt: CapabilityReceipt(id=driver.persist_before_use_envelope_wal, state=experimental)
}
```
