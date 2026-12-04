# 物理栈、任务因果视图与阶段耗时分析合同（KOV-393）

* **模块路径**：`stage1/diagnostics/causal_view.keel`
* **一致性与负例测试**：`tests/conformance/runtime_diag/causal_view.keel`、`tests/fixtures/runtime_diag/causal_view.json`
* **上游依赖**：`KOV-386`（`stage1.obs_runtime_contract` 公共身份与结果信封）
* **设计依据**：《生产 Runtime 02｜现场解释、任务因果栈与资源责任》

## 1. 物理调用栈与逻辑因果 DAG 分离

1. **某时刻物理调用栈（`PhysicalStackSnapshot`）**：按帧携带 `(symbol, body_revision, code_epoch, site_id, inline_unrecoverable_reason)`。内联消除或尾调用缺失精确帧时显式输出不可恢复原因；**跨 `CodeEpoch` 或 `BodyRevision` 的同名函数绝不静默合并**（`distinct_epoch_homonyms` 独立计数）。
2. **逻辑因果有向无环图（`VerifiedCausalEdge`）**：仅由显式语义关系（`spawned_by`、`suspended_at`、`resumed_by`、`joined_by`、`cancelled_by`）构造，**严禁根据相邻时间戳或共享 `span_parent_id` 自动臆造因果边**；内置有界可达性检查隔离输入环，对同一 `suspend_epoch` 重复唤醒自动去重，并精确标注跨 Worker 恢复（`cross_worker_resume`）与取消后迟到完成（`late_after_cancel`）。

## 2. 阶段耗时归因与时钟/并发护栏

- 阶段划分为 `running | runnable | resource_wait | external_wait | cleanup | unknown`；
- **并发分支禁直接相加**：同一 `parallel_group_id` 内的并行子等待取最大分支计入 `critical_path_wall_ns`，与 `raw_parallel_wait_sum_ns` 严格分栏；
- **跨时钟域与负时长保护**：起止时钟域不一致或 `end_ns < start_ns` 时归入 `unknown_intervals`，绝不伪造精确毫秒；
- **缺口禁宣称完整临界路径**：一旦存在丢包、乱序、栈截断或环隔离，`unconditional_critical_path_valid` 强制置为 `false`，顶层信封返回 `partial`。

## 3. 独立验证命令

```bash
tmpdir="$(mktemp -d)"
ln -s "$PWD/stage1" "$tmpdir/stage1"
cp tests/conformance/runtime_diag/causal_view.keel "$tmpdir/run_causal_view.keel"
keelc test "$tmpdir/run_causal_view.keel"
rm -rf "$tmpdir"
```
