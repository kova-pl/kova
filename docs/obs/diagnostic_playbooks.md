# Kovar 有限诊断 Playbook 与 Swarm 协议适配规范（KOV-400）

## 1. 无循环白名单配方与实例级累计配额

`compiler/diagnostics/diagnostic_playbook.kova` 以 100% 纯 Kovar 实现三套确定性无循环初诊配方：

1. `SlowWaitTriage`：联动 `KOV-392 / KOV-393` 等待链与 `KOV-397` 标量 `watch-next` 捕获。
2. `PostCancelRetentionTriage`：联动 `KOV-394` `why_retained` 与 `KOV-399` 事故窗口引用。
3. `CleanupNotQuiescentTriage`：联动 `KOV-394` `why_not_quiescent` 与 `KOV-399` 事故窗口引用。

- **严格操作白名单**：仅允许 `query / snapshot / capture / incident_ref / rule_explain / emit_handoff`；任何 `shell / eval` 或内存 `release / free` 指令在提交期立即被 `FORBIDDEN_PLAYBOOK_OPERATION` 拒绝。
- **实例级累计额度（`InstancePlaybookQuota`）**：更换 `plan_id` 绝不刷新实例剩余工作量、字节、捕获次数或交接额度；证据不足时结论严格保持 `"unknown"`。

## 2. Swarm 交接去重与运行时最终否决权

`compiler/diagnostics/swarm_diagnostic_adapter.kova` 负责生成去重交接事件并校验授权：

- 按 `(process_incarnation, incident_id, revision)` 三元组幂等去重，抑制告警风暴。
- 严格隔离确定性观测事实 ID（`observed_fact_ids`）与后续候选建议（`next_step_candidates`），LLM 推断永不混入观测事实层。
- 诊断授权绝不等于修复或上线授权（`requests_repair_or_patch_deploy` 一律由 `RepairOrReleaseForbidden` 否决）；不发送外部通知、不建远端工单、不自动应用补丁。
