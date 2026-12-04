# `why_retained` 与 `why_not_quiescent` 离线解释合同（KOV-394）

* **模块路径**：`stage1/diagnostics/resource_explain.keel`
* **一致性与负例测试**：`tests/conformance/runtime_diag/resource_explain.keel`、`tests/fixtures/runtime_diag/resource_explain.json`
* **上游依赖**：`KOV-386`（`stage1.obs_runtime_contract` 共享身份与结果信封）
* **设计依据**：《生产 Runtime 02｜现场解释、任务因果栈与资源责任》、《10 设计补充 — 退出清理、静默回收与语义事实》

## 1. 核心安全红线（诊断输出绝非回收许可证）

本模块的所有返回对象均显式携带 `is_reclamation_license = false`，严禁调用任何 `free`、`close`、`cancel` 或放宽运行时安全状态机的真实回收门禁。

## 2. `why_retained` 计量与防双计规则

1. **四口径字节分栏**：严格区分 `requested_bytes`（业务申请）、`committed_bytes`（区域提交）、`live_estimate_bytes`（存活估计）与 `os_rss_bytes`（操作系统驻留集），并显式声明 `is_complete_heap_graph = false`（绝不把区域账本包装成完整堆对象图）。
2. **共享对象与菱形路径去重**：按 `(holder, retained_object)` 去重重复边，按唯一对象持有者计数划分 `exclusive_attributed_bytes`（独占归因）与 `shared_attributed_bytes`（多持有者共享归因），防止多路径持有放大总字节数。
3. **正常缓存增长与泄漏区分**：未观察到释放或 `bounded_cache` 增长均保持 `is_confirmed_leak = false`，未接入管理器（`unwired_manager`）、未知别名（`unknown_alias`）与 `opaque_ffi` 独立报告盲区。

## 3. `why_not_quiescent` 六步完整轨迹责任校验

完整覆盖 **提交 I/O → 发出取消 → 业务响应结束 → 迟到 I/O 完成 → Cleanup 完成 → 最终静默** 轨迹：

- 发出取消请求不等于外部内核 I/O 已停止（报告 `cancel_requested_but_external_io_not_final`）；
- 外部 I/O 终结回执（`io_final`）绝不能提前替代 `cleanup` 协议完成（报告 `cleanup_obligation_incomplete`）；
- 旧 `generation` 快照不得用于解释新世代作用域（返回 `stale`）。

## 4. 独立验证命令

```bash
tmpdir="$(mktemp -d)"
ln -s "$PWD/stage1" "$tmpdir/stage1"
cp tests/conformance/runtime_diag/resource_explain.keel "$tmpdir/run_resource_explain.keel"
keelc test "$tmpdir/run_resource_explain.keel"
rm -rf "$tmpdir"
```
