# Kovar 生产 Runtime 共享诊断合同规范（KOV-386）

* **合同版本**：`kov.runtime-capabilities.v1` / `kov.runtime-result.v1`
* **固定审计基线 SHA**：`8bea5cd6179acd7510cce291e7e3dad055606f1b`（`jihuayu/keel`）
* **实现模块**：`stage1/obs_runtime_contract.keel`
* **一致性与负例测试**：`tests/conformance/obs_runtime_contract.keel`、`tests/fixtures/obs_runtime_contract.json`
* **设计依据**：《生产 Runtime 00｜战略、总体设计与关键取舍》、《生产 Runtime 01｜共享合同：配置、身份、证据与能力发现》

## 1. 定位与职责边界

本合同冻结生产现场查询（`KOV-392`/`393`/`394`）、在线条件捕获会话（`KOV-390`）与离线事故包（`KOV-395`）共用的最小身份、能力发现、结果信封、证据分型与分页游标语义。

1. **绝不重造上游权威**：构建与源码/契约/Fact/CGCap 关联消费 `KOV-294` 与既有 `ObsManifest`（`keel.obs-manifest.v1`）；TypedHIR/CFG 语义事实消费 `KOV-108` / `KOV-324`；默认常驻语义事件与资源账本由 `KOV-295` 唯一生产；`CodeEpoch` 仅引用既有权威（静态单进程映射为 `static_single_epoch`，热更新消费 `KOV-344`）。
2. **诚实降级**：当前二进制尚未合流的高级 Fact、`CodeEpoch` 多代管理或编译期安全投影，一律显式返回 `unsupported` 或 `unavailable`，绝不用空结果伪装成功。

## 2. 实体身份与代次校验（`EntityRef`）

`EntityRef` 统一由四元组 `(process_incarnation, kind, local_id, generation)` 组成：

- `process_incarnation`：进程启动实例唯一标识，阻断进程重启后短 ID 复用导致的跨实例误关联（返回 `incarnation_mismatch`）；
- `kind`：`task | scope | mutex | permit | channel | io_op | manager | island | timer | ffi_call | code_epoch | capture_session | incident`；
- `local_id` / `generation`：槽位重用后 `generation` 单调递增，旧引用访问新对象确定性返回 `stale_generation`；
- **非权限句柄红线**：`EntityRef` 仅用于关联诊断证据，不承载裸内存地址，亦不授予业务读取、释放或取消权限。

## 3. 能力发现回执（`kov.runtime-capabilities.v1`）

| 维度 | 取值集合 | 约束规则 |
| :--- | :--- | :--- |
| `stage`（实现阶段） | `design_only \| code_exists \| executable_probed \| production_supported` | 区分仅有 RFC/结构体、代码存在、可执行探针通过与生产认证 |
| `availability`（技术可用性） | `available \| partial \| unsupported \| not-tested` | 声明 `available` **必须同时具备真实已注册 Provider 与非空可执行探针入口**；未测平台标 `not-tested` |
| `adoption`（采用状态） | `default \| controlled \| deferred \| rejected` | 与 `availability` 独立分栏，默认启用由 `KOV-330` 签收 |
| `build_profile`（构建档位） | `minimal \| production`（附加布尔能力 `inspectable_enabled`） | 禁止新建相互重叠的第三套构建档位 |

## 4. 公共查询结果信封（`kov.runtime-result.v1`）

1. **采集范围（`scope`）与一致性（`consistency`）正交**：`scope`（`per_shard | single_entity | offline_bundle | process_local`）与 `consistency`（`best_effort | entity_consistent | point_in_time_offline`）独立表达，不把跨分片快照伪装为全局 stop-the-world 原子一致。
2. **采集生命周期、操作状态与覆盖完整性分离**：`lifecycle`（`requested | admitted | collecting | sealed | expired`）、`status`（`ok | partial | unavailable | unsupported | expired | stale | conflict | denied | error`）与 `coverage`（`missing`、`dropped_ranges`、`truncation`）各自表达；只要存在缺口或截断，顶层严禁返回无条件 `ok`。

## 5. 证据与验证阶段分型（禁用单一 `verified` 位）

`EvidenceRecord` 强制区分证据种类（`assertion | observation | test | replay | static_check | proof`）与验证阶段（`unverified_claim | prepared | reference_resolved | review_accepted | validation_record | reproduced_for_model | static_check | proof`）。`validation_record` / `reproduced_for_model` / `static_check` / `proof` 强制要求非空 `rule_id`、`rule_version > 0` 与 `fact_ids`；已准备但未执行的工件必须标记 `prepared`。

## 6. 绑定预算的分页游标与原协议映射

1. `BoundQueryCursor` 绑定 `(process_incarnation, build_id, snapshot_or_session_id, selector_digest, window_start_ns, window_end_ns, schema, subject, initial_budget, cumulative_spent)`；任何在续页时刷新总额的请求立即返回 `denied`（`cursor_budget_refresh_forbidden`）。
2. 解析前执行 `scan_json_bounds` 校验字节上限、括号嵌套深度、列表数量与工作步数；容忍未知可选字段，拒绝未知 `required_features`，支持 `v0 -> v1` 旧客户端协商子集。
3. 复用 `include/keel/runtime/rt_obs_stub.h` 既有 `KeelObsWire v1` 七个操作码（`GET_MANIFEST=1`、`OVERVIEW=2`、`OPEN_LEASE=3`、`DRILL_DOWN=4`、`CAUSAL_SLICE=5`、`CLOSE_LEASE=6`、`POLL_RING=7`），不新增进程内二进制操作码。
