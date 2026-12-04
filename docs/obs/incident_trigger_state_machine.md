# 事故触发状态机、合并冷却与前后窗口设计契约（KOV-391）

## 1. 定位与职责边界

本文档定义 `stage1/diagnostics/incident_trigger_model.keel`（对应工单 `KOV-391`，里程碑 `v0.5.1 — 事故格式与窗口状态模型`）的状态迁移、指纹合并冷却、前后捕获窗口以及多维预算控制语义。

- **纯模型与虚拟时钟边界**：模块仅依赖注入的 `VirtualClock`、`FakeEventSource` 与 `BudgetMeter`，不触碰 `KOV-295` 物理分片 Ring、不执行真实磁盘/网络 I/O、不注册操作系统信号处理器，也不冻结 `KOV-386` 对外 Wire Schema。
- **意图驱动输出**：引擎将每次输入确定性地转化为 `StepReceipt` 与有序 `TriggerIntent` 流（如 `freeze_pre_window`、`start_post_window`、`append_post_evidence`、`coalesce_hit`、`request_seal`、`queue_export`、`release_refs`），供后续 `KOV-399` 真实消费者适配器对接。

## 2. 会话与导出双状态机

采集会话生命周期（`SessionState`）与导出生命周期（`ExportState`）严格正交分离：导出失败绝不篡改已封包的采集状态，亦不触发无限重试。

```mermaid
stateDiagram-v2
    [*] --> armed: "arm_session()"
    [*] --> triggered: "on_trigger() 直接命中"
    armed --> triggered: "on_trigger() 命中匹配"
    armed --> expired: "on_tick() >= armed_expire_ns"
    armed --> cancelled: "cancel_session() / shutdown"

    triggered --> collecting_post: "requested_post_ns > 0 且非 fatal"
    triggered --> sealing: "is_fatal 或 requested_post_ns == 0"
    triggered --> cancelled: "cancel_session()"
    triggered --> degraded: "on_instance_shutdown()"

    collecting_post --> sealing: "到达 post_deadline_ns / 配额截断"
    collecting_post --> cancelled: "cancel_session()"
    collecting_post --> degraded: "on_instance_shutdown()"

    sealing --> ready: "complete_seal() 且 degraded_mask == 0 且有事件"
    sealing --> degraded: "complete_seal() 且存在缺口/截断/无事件"
    sealing --> cancelled: "complete_seal() 前收到 cancel_session()"
    sealing --> expired: "on_tick() >= seal_deadline_ns"
```

### 导出子状态机（`ExportState`）

| 当前状态 | 触发条件 | 下一状态 | 副作用与不变量 |
| :--- | :--- | :--- | :--- |
| `not_queued` | `complete_seal()` 进入 `ready` / `degraded` | `queued` | `export_attempts = 1`，发出 `queue_export` 意图，释放并发会话槽位但保留证据引用直至导出收敛 |
| `queued` | `on_export_result(success = true)` | `exported` | 发出 `mark_exported` 与 `release_refs`，归还全部持有引用 |
| `queued` | `on_export_result(success = false)` 且 `export_attempts <= max_export_retries` | `queued` | `export_attempts += 1`，发出有限重试 `queue_export`，采集状态保持 `ready` / `degraded` |
| `queued` | `on_export_result(success = false)` 且超过 `max_export_retries` | `failed` | 停止重试，发出 `mark_export_failed` 与 `release_refs`，采集状态仍保持 `ready` / `degraded` |

## 3. 核心确定性不变量

1. **同指纹合并与固定截止期**：
   - 在活跃会话（`triggered` / `collecting_post` / `sealing`）或封包后的冷却窗口（`now_ns < cooldown_until_ns`）内命中相同 `fingerprint` 时，统一返回 `coalesced_active` / `coalesced_cooldown`；
   - 保留首次时间 `first_seen_ns`、末次时间 `last_seen_ns` 与饱和递增计数 `total_hits`（以 `max_hit_count` 为上界防止有符号整数溢出）；
   - **持续命中绝不延长 `post_deadline_ns`，亦不无限推迟 `cooldown_until_ns`**；冷却结束不会抹去已累计的异常计数。
2. **前窗口真实边界与零事件反伪装**：
   - 同时记录请求窗口 `[req_pre_start_ns, req_pre_end_ns]` 与 `FakeEventSource` 实际可提供的 `[actual_pre_start_ns, actual_pre_end_ns]` 及 `missing_pre_ns`；
   - 当保留起点晚于请求起点或存在 `DroppedSeqInterval` 丢包缺口时，置位 `DEGRADED_PRE_WINDOW_INSUFFICIENT`；
   - 当 `pre_event_count + post_event_count == 0` 时，`complete_seal` 强制置位 `DEGRADED_NO_EVENTS_AVAILABLE` 并进入 `degraded`，禁止空事件源伪装为 `ready`。
3. **诊断风暴两级降级序**：
   - 第一级：当累计体积超过 `detail_drop_threshold_bytes` 时，剥离 `detail_bytes` 仅保留基础摘要字节，并置位 `DEGRADED_DETAIL_PAYLOAD_DROPPED`；
   - 第二级：当基础字节或引用数触及会话/实例上限（`max_captured_bytes_*` / `max_held_refs_*`）时，置位 `DEGRADED_POST_WINDOW_TRUNCATED` 与对应配额标志，立即提前切入 `sealing`。
4. **幂等与跨会话 Epoch 隔离**：
   - 重复 `(producer_id, event_id)` 触发返回 `duplicate_idempotent`；对终态会话重复执行 `complete_seal` 或 `cancel_session` 返回 `already_terminal`；
   - 每个会话绑定单调递增的 `(session_id, session_epoch)`，迟到事件或携带旧 `session_epoch` 的输入统一被拒绝并计入 `late_events_ignored`，绝不污染新会话。

## 4. 降级位掩码速查表

| 常量名 | 位值 | 触发条件 |
| :--- | :--- | :--- |
| `DEGRADED_PRE_WINDOW_INSUFFICIENT` | `1` | 可用历史晚于请求起点，或前窗口存在已记录序列缺口 |
| `DEGRADED_NO_EVENTS_AVAILABLE` | `2` | 前后窗口总捕获事件数为 `0` |
| `DEGRADED_POST_WINDOW_TRUNCATED` | `4` | 后窗口因字节/引用/工作量上限或显式提前封包被截断 |
| `DEGRADED_POST_WINDOW_TIMEOUT` | `8` | 虚拟时钟跨过封包超时期限才完成推进 |
| `DEGRADED_INSTANCE_SHUTDOWN` | `16` | 实例关闭触发活跃会话强制提前封包 |
| `DEGRADED_BYTE_BUDGET_EXHAUSTED` | `32` | 触及单会话或全局捕获字节硬上限 |
| `DEGRADED_REF_QUOTA_EXHAUSTED` | `64` | 触及单会话或全局持有证据引用硬上限 |
| `DEGRADED_DETAIL_PAYLOAD_DROPPED` | `128` | 风暴降级剥离详细载荷但保留基础事件边界 |
| `DEGRADED_OUT_OF_ORDER_INPUT` | `256` | 输入事件时间戳回退或同一生产者序列号乱序 |

## 5. 独立一致性验证说明

写集保持 100% 独立，不修改顶层 `CMakeLists.txt` 或共享 CLI/MCP 入口。在具备 `keelc` 的宿主环境中，可将测试入口置于包含 `stage1/` 软链或副本的临时工作根下执行：

```bash
tmpdir="$(mktemp -d)"
ln -s "$PWD/stage1" "$tmpdir/stage1"
cp tests/conformance/runtime_diag/incident_trigger_model.keel "$tmpdir/run_trigger_conformance.keel"
keelc test "$tmpdir/run_trigger_conformance.keel"
rm -rf "$tmpdir"
```
