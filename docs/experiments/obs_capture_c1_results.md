# C1 实验报告：既有标量探针预算、并发与未命中成本实测（KOV-387）

* **实验编号**：`KOV-387-C1-SCALAR-PROBE-BASELINE`
* **固定审计与编译 SHA**：`8bea5cd6179acd7510cce291e7e3dad055606f1b`（`jihuayu/keel`）
* **实测宿主与工具链**：`linux` `x86_64` · `gcc (Debian 12.2.0-14+deb12u1) 12.2.0`（`-std=c11 / -std=c++23 -O2 -pthread`）
* **四态实验裁决**：**`supported`（有条件支持作为 `KOV-390` next-hit 底座，存在 3 项必须由会话适配层封堵的边界缺口）**
* **声明**：本报告仅实测既有公开接口 `include/keel/runtime/rt_obs_stub.h` / `src/runtime/rt_obs_stub.c`，未修改任何活跃运行时文件，亦不代表生产 `watch-next` 已发布。

## 1. 锁定配置与计时器开销

- **静态配置额度（与实测时间严格分栏）**：`worker_count = 4`、`ring_capacity = 64 records/worker`（64B/record）、`attempts_per_worker = 4096`（基准组为测分布设为 `200000`，耗尽组设为 `32`）、`page_units_per_worker = 512`、`pool_bytes = 1 MiB`、每样本批次 `1024` 次调用 × `40` 组配对采样。
- **计时器自身开销校准**：单次 `std::chrono::steady_clock::now()` 实测均值 **`26.546 ns`**；因此配对延迟采用每批 `1024` 次（命中轮询组每批 `32` 次含 `POLL_RING`）分摊计时，消除单操作计时器噪声；实测进程峰值 `VmRSS` 为 **`3576 KiB`**。

## 2. 第一部分：直接观测事实（Direct Observations）

### 2.1 配对延迟与静态预算分栏对比

| 场景 | 静态额度约束 | 实测 `p50` (ns/op) | 实测 `p99` (ns/op) | 实测 `p999` (ns/op) | 实测均值 (ns/op) | 关键计数观测 |
| :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| `disabled`（租约关闭） | `active_site = 0` | `2.202` | `2.366` | `2.366` | `2.409` | `inactive = 45056` |
| `miss_100pct`（100% 未命中） | 4 条指令谓词全假 | `28.752` | `33.975` | `33.975` | `29.245` | `evaluated_filtered = 45056` |
| `hit_100pct_with_poll`（命中+复制导出） | 4 条指令全真 + 16 条/页导出 | `45.875` | `46.094` | `46.094` | `45.897` | `published = 1408` |
| `ring_full_drop`（Ring 满丢弃） | `ring_capacity = 64` 写满不取 | `29.466` | `35.984` | `35.984` | `30.103` | `dropped = 44992` |
| `budget_exhausted`（尝试额度耗尽） | `attempts = 32` 耗尽后短路 | `2.621` | `2.939` | `2.939` | `2.667` | `throttled = 45024` |
| `concurrent_4w_emit`（4 线程并发） | `4 workers × 4096` 并发写入 | — | — | — | `498.199` (wall/iter) | `recorded = 1024`, `dropped = 15360` |

> **样本量诚实说明**：`40` 组批次样本下 `p99` 与 `p999` 落于最高样本点，仅作当前 Linux `x86_64` 单机配对描述统计，不据此宣称全平台生产长尾 SLA 已签收。

### 2.2 安全性、幂等与不可观测计数核验

1. **零命中绝非零成本**：`miss_100pct`（`p50 = 28.752 ns`）相对 `disabled`（`p50 = 2.202 ns`）每次站点触发净增约 **`26.6 ns`**（含 `atomic_thread_fence(acquire)`、`reading_plan` 顺序一致握手、槽位投影掩码清零与 4 条标量指令求值）；而一旦 `attempts_per_worker` 耗尽进入 `KEEL_OBS_EMIT_THROTTLED`，开销立刻回落至 **`2.621 ns`**，验证了“额度耗尽不再继续求值 VM”。
2. **敏感槽双盲与畸形字节码 100% 拦截**：槽位 2（全局敏感槽）与 `KEEL_OBS_ISOLATE_FAULT` 槽位 1 的 `LOAD_FIELD` 请求均返回 `KEEL_OBS_BAD_REQUEST`；即使事件输入在 `fields[2]` 填入非零敏感值，Ring 落盘记录也被 `stub->projection` 强制清零；未初始化寄存器读取、提前 `RET` 与 `count = 33` 均被 `keel_obs_pred_verify` 拒绝。
3. **重复 Open 幂等与单租约排他**：时钟推进 `5 ms` 后携带相同 `idempotency_key` 再次 `OPEN_LEASE` 返回原 `lease_id` 且 **`expires_mono_ns` 严格不变（零 TTL 延长）**；携带不同键并发打开返回 `KEEL_OBS_DENIED`。
4. **Collector 停顿与 TTL 回收**：不拉取 Ring 时 Worker 非阻塞递增 `dropped` 且首次 `POLL_RING` 诚实返回 `KEEL_OBS_PARTIAL`；时钟越过 `expires` 后下一次 `emit` 自动撤销 `active_site`，`keel_obs_health` 在 `workers_quiescent` 后通过 `madvise` 归还物理页。
5. **显式 `missing` 计数边界**：进程外通过 `KEEL_OBS_OP_POLL_RING` 仅能读取 `page.count` 与累计 `page.dropped`，无法读取各分片剩余 `attempts` 或已过滤未命中数（报告中标记 `wire_exported_remaining_attempts = "missing"`，绝不用发布条数倒推尝试次数）。

## 3. 第二部分：归因假说（Attribution Hypotheses）

- `miss_100pct` 与 `ring_full_drop` 延迟几乎一致（`~28–29 ns`），说明未命中与满槽丢弃的主导开销来自 `enter_plan()` 中 `_Atomic bool reading_plan` 的顺序一致存储/加载栅栏，而非 Ring 槽拷贝本身；
- `hit_100pct_with_poll` 增至 `~47 ns` 来自 64B `keel_obs_event_rec_t` 写入及控制面 `poll_ring` 按页复制开销。

## 4. 第三部分：移交 `KOV-390`（next-hit 会话状态机）的实施建议与缺口清单

1. **缺口 G1（无内建 `max_hits = 1` 原子停机）**：`rt_obs_stub.c` 在单次租约内会持续记录匹配事件直至 Ring 写满或 `attempts` 耗尽。`KOV-390` 必须在会话模型中维护预留槽与 `claim_seq` 原子认领：首个匹配认领成功后立即将立会话推进至 `Draining -> Closed`，禁止多交付。
2. **缺口 G2（Wire 层缺少未命中/剩余 `attempts` 导出）**：`KOV-390` 适配合同在映射现有 `POLL_RING` 时，对底座未导出的计数必须显式保留 `missing` 说明，不得用 `published == 0` 推断“条件从未尝试”。
3. **缺口 G3（停滞 Worker 阻塞物理槽重用）**：`rt_obs_stub.c:307` 的 `workers_quiescent` 要求所有分片 `reading_plan == false` 后才允许新租约准入或 `madvise` 回收。`KOV-390` 必须显式建模 `retirement_pending` 状态并持续计入实例预算，严禁超时强拆仍在写入的槽位。

## 5. 重现命令

```bash
python3 experiments/obs_capture/c1_scalar_baseline/run.py
```
