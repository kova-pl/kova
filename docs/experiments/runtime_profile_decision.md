# Runtime 构建档位实测对照与采用建议表（KOV-389）

- **实验编号**：`KOV-389-RUNTIME-OBSERVABILITY-PROFILES`（E16 兼容 schema `kov.e16.profile-comparison-report.v1`）
- **基线提交**：`8bea5cd6179acd7510cce291e7e3dad055606f1b`
- **实测环境**：`linux/x86_64` · `gcc (Debian 12.2.0-14+deb12u1) 12.2.0` · 单调时钟调用底噪 `24.566 ns`
- **预登记参数**：`4` workers，`ring_capacity = 64`，预热 `4,096` 次，每轮 `40` 批 × `1,024` 次操作（单轮 `45,056` 次业务安全检查），独立重复 `3` 轮取 `p99` 中位轮次。

## 1. 现有 `rt_obs_stub.c` 七场景实测结果（中位轮次）

| 场景 | 对应档位 / 压力工况 | `p50` (`ns/op`) | `p99` (`ns/op`) | `CPU/op` (`ns`) | 吞吐 (`Mops/s`) | 最大批窗口 (`ns`) | 常驻 RSS (`KiB`) | 观测计数摘要 | `owner/cleanup` 保持率 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| `minimal_off` | `minimal` 裁剪关闭基线 | `0.360` | `0.745` | `0.616` | `2640.366` | `763` | `1608` | 零观测调用 | `45056 / 45056` (`100%`) |
| `production_baseline_inactive` | `production` + `baseline`（无活跃租约） | `2.680` | `8.194` | `2.997` | `360.405` | `8391` | `1720` | `inactive=40960` | `45056 / 45056` (`100%`) |
| `production_targeted_overview` | `production` + `targeted`（周期 `OVERVIEW` + `health`） | `2.822` | `3.579` | `3.090` | `352.581` | `3665` | `1636` | `inactive=40960, status=OK` | `45056 / 45056` (`100%`) |
| `capture_miss_storm` | `capture` 100% 未命中风暴 + 末段配额耗尽 | `59.400` | `67.886` | `46.429` | `21.658` | `69515` | `1652` | `filtered=30720, throttled=10240` | `45056 / 45056` (`100%`) |
| `capture_slow_reader` | `capture` 100% 命中 + 慢消费者（每 16 批拉 1 页） | `57.387` | `79.302` | `58.605` | `17.136` | `81205` | `1736` | `recorded=32, dropped=40928, PARTIAL` | `45056 / 45056` (`100%`) |
| `capture_collector_disconnected` | `capture` 采集器断联（零拉取至配额耗尽并关闭） | `3.274` | `3.950` | `3.600` | `298.090` | `4045` | `1636` | `throttled=40960`, 静默回收通过 | `45056 / 45056` (`100%`) |
| `capture_max_legal_plan_32_insns` | `capture` 合法上限 `32` 条指令谓词 + 配额降级 | `145.292` | `155.815` | `111.638` | `8.979` | `159555` | `1652` | `dropped=30720, throttled=10240` | `45056 / 45056` (`100%`) |

### 编译期资源对照（沿 `KOV-320` 口径，不作生产尾延迟指标）

- **`production` 观测底座目标文件（`rt_obs_stub.c -O2`）**：`.text = 8311 B`，对象文件 `13144 B`，`sidecar = 0 B`，编译墙钟 `208.576 ms`，子进程最大 RSS `38616 KiB`，输出 `inode = 1`。
- **`minimal` 裁剪参考目标文件**：`.text = 32 B`，对象文件 `984 B`，编译墙钟 `9.157 ms`，输出 `inode = 1`。

### 关键实验发现

1. **闲置快路径与配额耗尽收敛一致**：`production_baseline_inactive` 每操作仅增加约 `2.3 ns`（`0.360 ns` → `2.680 ns`）；一旦 `capture_collector_disconnected` 耗尽 worker 尝试额度，热路径自动回落至 `3.274 ns`（`KEEL_OBS_EMIT_THROTTLED`），不会因 collector 失联拖垮业务线程。
2. **慢消费者与最大合法谓词成本有界**：`32` 条指令合法上限计划的 `p99` 为 `155.815 ns/op`（约为 4 指令计划 `67.886 ns/op` 的 `2.3x`），慢消费者场景通过无锁环形缓冲丢弃（`dropped = 40,928`）与分页额度返回 `KEEL_OBS_PARTIAL`，常驻 RSS 稳定在 `1.6–1.7 MiB`。
3. **安全检查与观测降级严格正交**：全部 7 组工况下 `owner_cleanup_preserved` 均为 `true`（`45,056 / 45,056`），验证了降低观测预算只会缩减诊断覆盖面，不触碰业务所有权与清理语义。

## 2. 候选能力分栏结论表（采用等级 vs 当前可用性分离）

| 候选能力项 | 建议采用分类（`default / controlled / deferred / rejected`） | 当前实现可用性（`availability`） | 证据结论 | 降级 / 替代方案与签收前置 |
| --- | --- | --- | --- | --- |
| `build_id` 清单与 `GET_MANIFEST / OVERVIEW` 断路器 | `default`（`production` 档候选默认） | `available-in-stub`（`rt_obs_stub.c` + `KOV-386` schema） | `supported`（闲置快路径 `p50=2.680 ns`，`.text=8.3 KiB`） | `minimal` 构建档仅保留静态 `build_id` 头；跨全 target 默认仍须 `KOV-330` 终审 |
| Tier-0 28 站点单详细租约标量谓词（`<= 32` 指令） | `controlled`（运行期显式开启 `capture` 租约） | `available-in-stub`（会话 `max_hits` 合同见 `KOV-390`，C 接线待 `KOV-397`） | `supported`（4 指令 `p99=67.89 ns`，32 指令 `p99=155.82 ns`，超限自动 `THROTTLED`） | 断路器 `OPEN` 或额度耗尽时降级为 `OVERVIEW` 摘要与离线快照解释 |
| `KOV-295` 默认低开销常驻历史环 | `deferred`（待真实数据，暂不标 `default`） | `pending-kov-295`（当前二进制未合入） | `insufficient-evidence`（严禁用微基准合成外推） | 在 `KOV-295` 落地并经 `KOV-304` E16 真实负载尾延迟验证前，保持按需租约环 |
| 有界现场读模型与因果/滞留离线解释（`why-waiting / causal / why-retained`） | `controlled`（`targeted` 等级按需快照 + 离线纯 Kovar 分析器） | `contract-and-offline-ready`（`KOV-392/393/394` 已就绪；C 端实时导出源待 `KOV-396`） | `insufficient-evidence`（离线确定性模型已验证，16-worker 实时导出停顿待 `KOV-396/304`） | 在 `KOV-396` 合入前消费离线夹具或事故包快照，返回 `availability=unsupported` 说明实时源未挂载 |
| 事故触发器与 `kov.incident-bundle.v1` 离线读盘 | `controlled`（生产异常触发 + 冷却合并） | `contract-and-offline-ready`（`KOV-391/395` 已就绪；运行期落盘器待 `KOV-399`） | `insufficient-evidence`（单包内存与路径校验已验证，真实 I/O 峰值待 `KOV-399/304`） | I/O 背压或预算超限时转入 `DroppedBudget` 仅记元数据计数，不阻塞崩溃退出或请求线程 |
| `--obs-inspectable` 编译期静态窄类型投影 | `deferred`（仅可选编译能力，非默认） | `pending-kov-398`（合同与拒绝语料见 `KOV-388`） | `insufficient-evidence`（封闭原型待编译器生命周期证明与 `KOV-303` E14 消融） | 未开启 `--obs-inspectable` 时回退至 Tier-0 既有按值标量槽位 |
| 全局默认 `-fno-inline` / 强制常驻全部局部变量 | `rejected` | `unsupported` | `rejected`（破坏常规优化管线与寄存器分配，违背组合预算上限） | 仅允许在 allowlist 边界生成静态投影元数据，优化消解字段诚实标记 `OptimizedOut` |
| 运行期通过 DWARF / debug-info 任意读进程内存或调 getter | `rejected` | `unsupported` | `rejected`（绕过 MVS/owner/generation 生命周期并引入重入副作用风险） | 仅将符号表用于离线栈帧/站点反解；线上只允许无副作用固定偏移有界复制 |

## 3. 治理声明

本报告仅代表 `v0.5.1` 阶段对既有底座的微基准实测与档位合同收敛：**一次单机 C 底座微基准绝不等同于全 target 默认签收**。后续必须依次由 `KOV-304` 完成真实工作负载 E16 组合成本验证、由 `KOV-303` 完成 E14 Agent 排障收益消融，最终由 `KOV-330` 签署默认配置采用范围。
