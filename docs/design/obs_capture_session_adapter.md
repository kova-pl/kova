# `next-hit` 捕获会话状态机与既有单租约适配合同（KOV-390）

* **模块路径**：`stage1/obs_capture_session.keel`
* **一致性与交错测试**：`tests/conformance/obs_capture_session.keel`、`tests/obs_capture/session_sequences.json`
* **上游依赖**：`KOV-386`（`stage1.obs_runtime_contract`）与 `KOV-387`（`docs/experiments/obs_capture_c1_results.md` 底座实测结论）
* **设计依据**：《生产 Runtime 03｜在线条件捕获、类型化投影与动态探针》

## 1. 会话状态机与“下一次命中”并发定义

1. **五阶段状态迁移**：`Validated → Arming → Armed → Draining → Closed`，准入失败进入 `Rejected`。
2. **关闭原因与证据完整性正交**：`terminal_reason`（`completed | expired | canceled | budget_exhausted | breaker_open | failed`）与 `KOV-386` 顶层 `status`（`ok | partial | unavailable | denied`）独立返回。例如 `max_hits = 1` 已命中但分片 3 未确认激活时，合法输出 `terminal_reason = "completed"` 且 `status = "partial"`。
3. **`max_hits = 1` 精确语义（封堵 `KOV-387` 缺口 G1）**：定义为已激活覆盖分片内首个在预算扣费与谓词求值通过后原子认领预留槽（`claim_seq = 1`）的执行，不承诺跨核墙钟全局最早；认领满额后立即转入 `Draining` 阻断后续并发认领。

## 2. 既有 `rt_obs_stub` 租约终止、会话终止与物理回收映射表（封堵 `KOV-387` 缺口 G2/G3）

| 会话状态 / 事件 | 底层 `rt_obs_stub` 租约状态 | 物理槽位与 `reserved_pool_bytes` 责任 | 新会话准入行为 |
| :--- | :--- | :--- | :--- |
| `Validated / Arming / Armed` | `open_active`（`active_site != 0`） | 预留槽已分配并计入实例池预算 | 相同幂等键回放原会话（不延长 TTL）；不同键返回 `CAP_BUSY_SINGLE_DETAILED_LEASE` |
| `Draining`（已满额或请求关闭，但 `in_flight_writers > 0`） | `retired_waiting_quiescence`（`active_site = 0`，等待 `reading_plan == false`） | `retirement_pending = true`，**持续计入实例预算，严禁超时强制释放** | 拒绝新会话（`CAP_BUSY_RETIREMENT_PENDING_SLOT_NOT_QUIESCENT`） |
| `Closed`（所有认领写者已完成静默交接） | `reclaimed`（`workers_quiescent` 成立，`madvise` 归还物理页） | `retirement_pending = false`，释放预留额度 | 允许下一世代（`session_generation + 1`）准入 |
| 多详细租约扇出请求（`requests_multi_lease_fanout`） | 不支持 | 零分配直接拒绝 | 明确返回 `CAP_UNSUPPORTED_MULTI_LEASE_FANOUT` |

## 3. 空结果消歧与独立验证

针对 `KOV-387` 缺口 G2（`POLL_RING` 未导出剩余 `attempts`），`poll_session_envelope` 强制区分 `zero_captures_predicate_unmatched_in_window`（全分片激活且预算充足下条件未出现）与 `zero_captures_due_to_budget_or_partial_coverage`（额度耗尽或部分分片未激活），绝不以空结果掩盖覆盖不足。

```bash
tmpdir="$(mktemp -d)"
ln -s "$PWD/stage1" "$tmpdir/stage1"
cp tests/conformance/obs_capture_session.keel "$tmpdir/run_obs_capture_session.keel"
keelc test "$tmpdir/run_obs_capture_session.keel"
rm -rf "$tmpdir"
```
