# ADR-F-06：语义 Memo 的保留、压缩、淘汰与重算策略裁决

- **关联工单**：`KOV-353`（对应研究卡：`F-06`）
- **绑定设计版本**：`01-shared-foundation#F-06` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（采用定点数 `C_cost_frequency_gdsf` 作为受限内存预算策略，保留 `B_byte_lru_pinned` 为零参数回退）
- **证据目录**：`research/runs/F-06/confirm-20261206-r1/`

## 1. 背景与待回答问题

- **可被否决的研究问题**：在固定查询粒度与 `PinGuard` 安全语义的前提下，按访问频次与实测重算代价的定点数 `GDSF` 淘汰（`C`）或冷事实压缩（`D`）能否在未见过的保留（holdout）LSP 会话上较简单字节 LRU（`B`）降低至少 10% 的查询延迟且零 UAF？
- **基线方案（Default Candidate）**：`B_byte_lru_pinned`（96 KiB 字节上限近似 LRU，活跃 `pin_count > 0` 免疫），锁定纯 Kovar 内核 `research/f06_semantic_memo_eviction/semantic_memo_policy.keel`（零 C++）。
- **支持分母与显式排除**：`4 / 4`（100% 覆盖）；明确排除修改查询粒度（归属 `F-01`）与磁盘 `.kpack` 布局（归属 `F-05`）。

## 2. 候选方案与消融设计

| 候选 ID | 核心变量变化 | 固定控制变量 | 原型写集范围 |
| :--- | :--- | :--- | :--- |
| `B_byte_lru_pinned` | 字节上限近似 LRU + `pin` 保护 | 96 KiB 预算、相同依赖图与 `blake2b` 校验 | `research/f06_semantic_memo_eviction/` |
| `A_bounded_retain_ref` | 有界短会话全保留对照 | 同查询流，用于度量全驻留内存上界 | 同上 |
| `C_cost_frequency_gdsf` | `clock + (hits+1) * recompute_us / bytes` 定点数淘汰 | 严格在 15 组未见过的 holdout 会话评估 | 同上 |
| `D_cold_compress_fingerprint` | 冷条目 `zlib-1` 压缩 + `blake2b` 指纹校验 | 同 96 KiB 预算 | 同上 |

## 3. 已获证据摘要

- **阶段 A（正确性与故障硬门禁）**：`F1`（32 KiB 极端压力活跃 pin 零驱逐）、`F2`（取消异常栈展开 pin 清零）、`F3`（淘汰后重算与全保留逐字节等价）、`F4`（冷压缩载荷位翻转损坏自动检出并重算）全部通过（`uaf_or_pin_violations = 0`）。
- **阶段 B（Pilot 校准）**：`research/runs/F-06/pilot-20261206-r1/`（8 会话 × 2 事件，仅用于校准样本量与方差，未混入确认集）。
- **阶段 C（Confirm 保留会话确认集，15 会话 × 2 事件 = 30 配对样本，`stable_confirm_eligible`）**：
  - `C_cost_frequency_gdsf` vs `B_byte_lru_pinned`：主指标 `wall_ms` 中位变化 **`-52.4084%`**，95% 会话分块置信区间 **`[-52.6379, -51.6408]`**；`memo_allocated_bytes` 中位变化 **`0.0%`**（严格守住 96 KiB 预算上限）。
  - `D_cold_compress_fingerprint` vs `B_byte_lru_pinned`：`wall_ms` 中位变化 `-39.2306%`（压缩/解压 CPU 管理开销抵消了部分驻留率收益）。
  - `A_bounded_retain_ref` vs `B_byte_lru_pinned`：虽省去重算（`wall_ms` `-58.5683%`），但 `memo_allocated_bytes` 膨胀 **`+336.4583%`**，不可用于长驻多工作区 LSP。

## 4. 采用理由与边界

- 在流式词法扫描与核心类型检查交错的保留测试轨迹中，大体积低重算成本的 `front.lex_buffer_*`（12 KiB/条）会迅速冲刷 `B_byte_lru_pinned` 中的高代价小摘要 `sema.typecheck_core_*`（1 KiB/条，140 轮哈希/约束求解）。`C_cost_frequency_gdsf` 仅需纯 Kovar `i64` 定点算术即可稳定保住高重算密度条目，显著超越 `-10%` 门槛且不突破 96 KiB 内存上限。
- 低内存档位相对无限内存全保留（`A`）存在明确重算代价，绝不将低内存模式包装为“比无限内存更快”。

## 5. 后果、回滚与后续产品 `TaskSpec`

- **一键回滚**：环境变量 `KEEL_MEMO_EVICTION=byte_lru` 立即切回 `B_byte_lru_pinned`。

```text
TaskSpec {
  problem_and_user_effect: Long-running stage1/LSP semantic memo eviction without thrashing high-cost typecheck facts
  implementation_commit_base: 8bea5cd6179acd7510cce291e7e3dad055606f1b
  design_document_and_sections: 01-shared-foundation#F-06
  upstream_contract_versions: kovar.research.experiment-manifest.v1
  write_set_and_explicit_non_goals: stage1/memo_evict.keel (pure Kovar, zero C++); non-goal: disk CAS packing
  default_algorithm_and_parameters: Fixed-point i64 GDSF (scale=1024) with active pin_count immunity; default 256 MiB, low-mem 64 MiB
  supported_target_and_language_subset: All pure-Kovar stage1 targets
  input_output_examples: MemoEntryMeta -> memo_touch_gdsf -> deterministic eviction order
  failure_and_cancellation_semantics: RAII/defer unpin on error or LSP cancel; blake2b check on cold restore
  tests_and_failure_injection_cases: F1-F4 pin immunity, cancel unwind, recompute equivalence, corruption fallback
  experiment_id_and_preregistered_thresholds: F-06 (wall_ms <= -10% vs byte_lru on holdout, 0 UAF)
  rollout_flag_and_rollback: --memo-policy=gdsf|byte-lru
  expected_receipt: CapabilityReceipt(id=stage1.semantic_memo_gdsf, state=experimental)
}
```
