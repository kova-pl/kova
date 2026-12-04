# ADR：Kovar Runtime 生产构建档位与运行期采集等级合同（KOV-389）

- **状态**：Proposed（研究合同交付；默认全量切换须经 `KOV-304` E16、`KOV-303` E14 与 `KOV-330` 终审签收）
- **关联工单**：`KOV-389`（依赖 `KOV-386` 能力清单与 `KOV-387` C1 标量探针实测）
- **适用版本**：`v0.5.1`（不新增任何 `v0.4.x` 收尾门禁）

## 1. 背景与决策问题

Kovar 早期极简底座（`rt_obs_stub.c`）以极低代码体积与叶子路径零额外写入为目标，但若将极简裁剪直接当作所有生产部署的硬上限，Agent 在线上排障时将退化回“盲猜日志 + 人工重编译”。反之，即便产品方向允许在生产诊断档位承担受控的组合预算（例如 10%–20% 峰值可接受区间），也不能任由历史事件环、现场快照、条件探针与事故包各自独立消耗一份预算，更不能削弱语言级 `owner / generation / cleanup` 确定性安全检查。

本 ADR 将产品偏好收敛为**不重叠的两层正交维度 + 单一可选编译能力标志**，并锁定组合静态配额、降级不变量与后续真实负载验收门禁。

## 2. 核心架构决定（严禁新建重叠 Profile 集合）

### 2.1 构建期能力档位（Build Capability Profiles：仅两档）

| 构建档位 | 编译宏 / 标志建议 | 二进制内建能力边界 | 适用场景 |
| --- | --- | --- | --- |
| `minimal` | `-DKEEL_OBS_PROFILE_MINIMAL=1` | 仅保留 `build_id` 身份摘要与致命 panic 最小摘要；裁除 Tier-0 事件环、控制面 socket、字节码谓词 VM 与事故录制器 | 极致受限嵌入式、WASM 微核或明确放弃在线取证的静态产物 |
| `production` | `-DKEEL_OBS_PROFILE_PRODUCTION=1` | 内建 `build_id` 能力清单（`GET_MANIFEST`）、28 个 Tier-0 标量站点、有界现场快照协议（`OVERVIEW / DRILL_DOWN / CAUSAL_SLICE`）、单详细租约标量谓词 VM（`<= 32` 条指令）与事故包协议支撑 | 服务端与常规生产部署候选标准构建档位 |

### 2.2 可选编译能力（Optional Compile Capability：非第三套 Profile）

- **`inspectable`（`--obs-inspectable`）**：仅可叠加在 `production` 构建档位之上（`minimal + inspectable` 编译期直接拒绝），用于为显式允许列表（allowlist）内的函数/模块生成编译期静态有界值投影表（衔接 `KOV-388` 与 `KOV-398`）。
- **硬性禁令**：
  1. **不默认 `noinline`**：严禁为了可观察性全局关闭内联或破坏常规优化管线。
  2. **不默认常驻全部局部变量**：不可用或已被优化消解的槽位必须显式返回 `OptimizedOut` / `NotAtPhase`，严禁延长任意业务对象生命周期或用 `0` 填充伪造。
  3. **不开放 debug-info 任意内存读取**：DWARF/符号仅可用于离线源码位置反解，绝不作为运行期绕过所有权与生命周期的读取入口。
  4. **缺失即 `unsupported`**：当前二进制未编入的站点、字段或阶段查询，统一按 `KOV-386` `kov.runtime-result.v1` 返回 `availability = "unsupported"`。

### 2.3 运行期采集等级（Runtime Collection Levels）

在同一 `production` 二进制内，运行期仅通过受控状态迁移切换采集深度，不重新创造构建档位名：

1. **`baseline`**：常驻基础态。当前既有 `rt_obs_stub.c` 下仅开放 `GET_MANIFEST`、`OVERVIEW` 与健康断路器采样，热路径 `keel_obs_emit` 走原子快路径直接返回 `KEEL_OBS_EMIT_INACTIVE`（实测中位 `p50 = 2.680 ns`）。尚未合并的 `KOV-295` 默认低开销常驻历史归入本级候选，当前标记为 `pending-data`。
2. **`targeted`**：按需有界快照态。在健康断路器 `CLOSED / HALF_OPEN` 允许时执行有界 `OVERVIEW / DRILL_DOWN / CAUSAL_SLICE` 读取（上限 `KEEL_OBS_SNAPSHOT_CAP = 1568 B`），不挂接逐事件字节码过滤。
3. **`capture`**：限时单租约增强取证态。经 `OPEN_LEASE` 准入唯一详细租约，受 `max_ttl_ns`、每 worker `attempts_per_worker`、`page_units_per_worker` 与 `KEEL_OBS_PRED_MAX = 32` 严格约束；会话结束或过期且 worker 静默后通过 `madvise` 归还物理页。
4. **`experiment`（仅离线基准驱动）**：专供 `KOV-303` / `KOV-304` 实验室对照脚本使用，严禁暴露为用户侧部署档位。

## 3. 组合资源预算合同（静态配额 vs 实测开销分离）

所有观测子系统共享显式封顶的组合内存池，禁止各模块私自累加无界分配：

| 预算分项 | 静态配额上界（Contract Quota） | 当前 `rt_obs_stub.c` 实测值（`linux/x86_64`） | 超限退化行为 |
| --- | --- | --- | --- |
| Worker 事件环（4w × 64 × 64B） | `16,384 B`（虚拟池配置上限 `1 MiB`，默认封顶 `8 MiB`） | 进程常驻 `VmRSS` `1,636–1,736 KiB`；POSIX `init` 预留匿名页，租约期 `0` 次 `malloc/mmap` | 环满返回 `KEEL_OBS_EMIT_DROPPED` 并累加 `dropped`，绝不阻塞业务 worker |
| 有界现场快照缓冲（`KEEL_OBS_SNAPSHOT_CAP`） | `1,568 B`（16 shards + 16 entities） | `sizeof(keel_obs_payload_t) = 1,568 B` | 超页截断并标记 `truncated / partial` |
| 函数入口暂存（Entry Staging） | `minimal / production` 默认 `0 B`；`production+inspectable` 封顶 `4,096 B/worker` | 当前未接入（`0 B`，`pending-kov-398`） | 暂存槽满放弃本次投影并记 `Unsupported/Dropped`，不扩堆 |
| 导出分页缓冲（Export Page） | 单页 `16 × 64 B = 1,024 B`（含帧头 `<= 1,568 B`） | `page_units_per_worker` 扣减，耗尽返回 `KEEL_OBS_PARTIAL (1)` | 停止导出剩余页，保留已导出部分 |
| 事故包驻留峰值（Incident Hold Peak） | 单包默认封顶 `262,144 B`（`KOV-395` 预分配前校验） | 离线编解码模型已验证（运行期导出器 `pending-kov-399`） | 触发 `IncidentExportState::DroppedBudget` 或冷却合并 |
| 编译产物与构建资源（沿 `KOV-320` 口径） | 独立记录 `.text`、sidecar、编译峰值 RSS 与输出 inode | `production` stub `.text = 8311 B`（文件 `13144 B`），编译 `208.576 ms`，子进程 `maxrss = 38616 KiB`，`inodes = 1`；`minimal` 参考 `.text = 32 B` | 编译指标仅作构建回归门禁，**绝不当作生产尾延迟测量器** |

## 4. 安全与降级铁律

1. **业务安全检查零妥协**：当观测预算耗尽、慢消费者积压、采集器断联或断路器打开时，只允许降低诊断覆盖度（返回 `PARTIAL / BREAKER_OPEN / THROTTLED`），**绝对不得跳过或弱化真实业务 `owner` 校验、代数（`generation`）核对与作用域确定性 `cleanup`**。`experiments/runtime_profiles/run.py` 在全部 7 个对照场景（每次 `45,056` 次检查）中均强校验 `owner_cleanup_preserved == true`。
2. **禁止合成数据冒充生产达标**：对尚未实现的 `KOV-295` 常驻历史、`KOV-396` 真实调度器快照源与 `KOV-398` 编译器投影，本票仅交付可执行配置清单（`manifest.json` `pending_data_templates`）并显式标注 `pending-data`。

## 5. 治理边界与退出移交

- 本 ADR 与配套实验仅固定档位命名、组合预算表与现有 `rt_obs_stub.c` 基线数据。
- **下游签收职责分离**：
  - `KOV-304`（E16）：负责真实端到端业务负载下的组合成本与 p99/p99.9 尾延迟门禁验证；
  - `KOV-303`（E14）：负责独立 Agent 排障任务的生产证据消融收益验证；
  - `KOV-330`：综合 E14/E16 结论决定各 target 的最终默认启用范围。
