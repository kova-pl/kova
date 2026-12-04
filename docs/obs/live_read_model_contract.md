# 有界现场读模型与 `why_waiting` 离线解释合同（KOV-392）

* **模块路径**：`stage1/diagnostics/live_read_model.keel`
* **一致性与负例测试**：`tests/conformance/runtime_diag/live_read_model.keel`、`tests/fixtures/runtime_diag/live_read_model.json`
* **上游依赖**：`KOV-386`（`stage1.obs_runtime_contract` 冻结身份、结果信封与预算游标）
* **设计依据**：《生产 Runtime 02｜现场解释、任务因果栈与资源责任》

## 1. 范围与非侵入边界

本模块提供无副作用的离线快照读模型（`LiveSnapshotModel`）、绑定预算与快照身份的分页器（`paginate_snapshot_entities`）及 `why_waiting` 解释器（`explain_why_waiting`）。模块仅消费调用方注入的不可变快照或测试夹具，不连接生产运行时 Socket、不维护第二份 owner 状态机，亦不宣称实时在线 Provider 已接通（在线路由统一由 `KOV-396` 集成）。

## 2. 核心语义与安全护栏

1. **观测事实与派生规则严格区分**：第 0 跳直接等待边保留 `provenance = "observation"` 与原始 `fact_id`；沿资源 `known_owner` 向上追踪的后续跳显式标记 `provenance = "derivation"` 与规则版本 `kov392.why_waiting.v1`。
2. **缺失完成事件反伪装**：当存在 Ring 丢包（`dropped_events > 0`）、未记录来源或挂起任务缺少等待边时，一律返回 `status = "partial"` 并列出 `unknown_items`，严禁输出 `never_completes_claimed = true`（不把“未观测到完成”推论为“永远不会完成”）。
3. **等待环保守裁决**：迭代式有界环检测发现 `Task A -> Mutex 1 -> Task B -> Mutex 2 -> Task A` 时，仅报告 `cycle_candidate_detected = true`（`observed_wait_cycle_candidate`），保持 `is_proven_deadlock = false`，绝不在逐分片非原子快照上宣称已证明死锁。
4. **未知 Owner 与 Opaque FFI**：未适配 C 调用显式归类为 `opaque_ffi` 并附加 `opaque_ffi_internal_wait_unobservable` 盲区说明。
5. **有界预算与游标防刷新**：严格限制实体数、边数、最大追踪跳数与扫描步数；复用 `BoundQueryCursor` 阻断跨快照游标、实体 `generation` 漂移与翻页刷新总额；任何校验失败绝不退化为空结果 `ok`。

## 3. 独立验证命令

```bash
tmpdir="$(mktemp -d)"
ln -s "$PWD/stage1" "$tmpdir/stage1"
cp tests/conformance/runtime_diag/live_read_model.keel "$tmpdir/run_live_read_model.keel"
keelc test "$tmpdir/run_live_read_model.keel"
rm -rf "$tmpdir"
```
