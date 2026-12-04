# ADR-<研究编号>：<中文决策标题>

- **关联工单**：`KOV-xxx`（对应研究卡：`<F/N/H/R-xx>`）
- **绑定设计版本**：`01/02/03/04/05/07 @ YYYY-MM-DD`
- **实验修订号**：`r1`
- **四态裁决**：`adopted` | `rejected` | `inconclusive` | `unsupported`
- **证据目录**：`research/runs/<ID>/confirm-YYYYMMDD-r1/`

## 1. 背景与待回答问题

- **可被否决的研究问题**：<一句明确问题，包含相同语义/检查配置、目标负载与资源预算>
- **基线方案（Default Candidate）**：<当前合流代码中的既有方案、精确 SHA 与开关>
- **支持分母与显式排除**：<共同支持子集数量 / 总登记用例数；列出 `unsupported` 项，禁止用静默 LLVM 兜底冒充成功>

## 2. 候选方案与消融设计

| 候选 ID | 核心变量变化 | 固定控制变量 | 原型写集范围 |
| :--- | :--- | :--- | :--- |
| `baseline` | 既有默认实现 | 同 SHA、同 target、同检查与调试级别 | 无新增 |
| `cand_a` | 仅改变单一机制变量 A | 同上 | `<隔离写集>` |

## 3. 已获证据摘要

- **阶段 A（正确性与故障硬门禁）**：<正例、负例、并发/恢复夹具通过情况与失败计数>
- **阶段 B（Pilot 校准）**：`research/runs/<ID>/pilot-...`（仅用于校准方差、样本量与预算，不混入确认集）
- **阶段 C（Confirm 确认集）**：
  - 主指标 `<primary_metric>`：配对比率中位数 `<ratio>`，95% 会话分块置信区间 `[<low>, <high>]`
  - Guardrail 指标：`<wall_ms / simultaneous_tree_peak_rss_kib / allocated_bytes / os_io>`
  - 候选失败样本数（`candidate_failed`）：`<count>`（保留在分母中）
  - 预登记环境无效运行数（`invalid_environment`）：`<count>`（附 `ENV_*` 原因码与原始日志）

## 4. 采用 / 否决 / 证据不足 / 不支持理由

- <逐条对照预登记门槛（如延迟 ≥10%、内存 ≥15%、磁盘/IO ≥20%，且非目标组 guardrail 退化 ≤5%）与维护面生命周期成本解释结论，禁止仅写“更快所以采用”>

## 5. 后果、兼容性、迁移与回滚

- **若 `adopted`**：
  - 选定默认参数与适用边界（工件规模 / target / 冷热档位）：
  - 兼容与 schema 升级策略（含 golden vectors 与旧版本隔离）：
  - 独立开关与一键回滚步骤：
  - 关联 `CapabilityReceipt` 草案路径：
  - 下一产品实施 `TaskSpec`（见第 6 节，归回对应实施项目，不在研究单内直接扩写无限实现）：
- **若 `rejected` / `inconclusive` / `unsupported`**：
  - 保留的默认基线路径：
  - 未来重新打开本研究的明确触发条件（`revisit_trigger`）：

## 6. 未关闭问题与后续产品 `TaskSpec`（仅 `adopted` 填写）

```text
TaskSpec {
  problem_and_user_effect: ...
  implementation_commit_base: ...
  design_document_and_sections: ...
  upstream_contract_versions: ...
  write_set_and_explicit_non_goals: ...
  default_algorithm_and_parameters: ...
  supported_target_and_language_subset: ...
  input_output_examples: ...
  failure_and_cancellation_semantics: ...
  tests_and_failure_injection_cases: ...
  experiment_id_and_preregistered_thresholds: ...
  rollout_flag_and_rollback: ...
  expected_receipt: ...
}
```
