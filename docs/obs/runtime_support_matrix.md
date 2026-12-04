# Kovar 生产 Runtime 诊断能力盘点与支持矩阵（KOV-386）

* **固定盘点基线**：`jihuayu/keel` @ `8bea5cd6179acd7510cce291e7e3dad055606f1b`
* **盘点日期**：`2026-12-04`
* **实测宿主与工具链**：Linux `x86_64`（Debian glibc，GCC `12.2.0 -std=c++23` + 纯 Kovar `keel_verify` 前端/Comptime/Sema/IR 校验器）
* **关联回执 Schema**：`kov.runtime-capabilities.v1`（见 `stage1/obs_runtime_contract.keel` 与 `tests/fixtures/obs_runtime_contract.json`）

## 1. 固定 SHA（`8bea5cd6`）能力 → 声明 → 实现入口 → 可执行探测 → 限制矩阵

| 能力项 | 协议/清单声明 | 仓库真实实现入口（`@ 8bea5cd6`） | 可执行探测与测试入口 | 实现阶段（`stage`） | 可用性（`availability`） | 采用状态（`adoption`） | 已知限制与上游依赖 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 构建与观测站点清单（`ObsManifest` + 治理门禁） | `keel.obs-manifest.v1` / `keel.perf-lock.v1` | `include/keel/build/obs_manifest.hpp` | `tests/test_obs_manifest_gov.cpp` | `executable_probed` | `available` | `controlled` | 支持虚拟路径、敏感掩码与协程帧预算锁；生产 `BuildManifest` 跨 CGCap 索引待 `KOV-294` |
| 进程内 28 站点标量探针、32 指令无指针 VM 与熔断器 | `KeelObsWire v1` Op `1/3/6/7` | `include/keel/runtime/rt_obs_stub.h`、`src/runtime/rt_obs_stub.c` | `tests/test_rt_obs_stub.cpp` | `executable_probed` | `available` | `controlled` | 单详细租约、3 个 `i64` 槽位（槽 2 默认屏蔽）；未命中与并发成本由 `KOV-387` 实测 |
| Unix Socket 同 UID 鉴权与 `obsd` mTLS 远程代理 | `KeelObsWire v1` over `AF_UNIX` / HTTPS mTLS | `src/obs/obs_client.cpp`、`src/obs/obsd_server.cpp`、`src/obs/mtls_transport.cpp` | `tests/test_obs_client_cursor.cpp`、`tests/test_obsd_mtls.cpp` | `executable_probed` | `available`（POSIX） / `unsupported`（Windows） | `controlled` | Windows `keel_obs_listen` 在 `rt_obs_stub.c:756` 硬编码返回 `-1` |
| `overview` / `drill_down` / `causal_slice` 快照与单次游标 | `KeelObsWire v1` Op `2/4/5` + `keelc obs` | `src/obs/obs_client.cpp`、`src/driver/obs_tool.cpp` | `tests/test_obs_client_cursor.cpp` | `code_exists` | `partial` | `controlled` | `config.snapshot` 为可选回调，默认未接通 `KOV-295` 常驻事件账本 |
| 应用层结构化 JSON 日志、单调 Span 与 OpenMetrics 指标 | `package std.obs` | `std/obs/obs.keel` | `keel_verify --sema` 及标准库单测 | `executable_probed` | `available` | `controlled` | 4 固定桶 + `+Inf` 直方图；OTel 互操作归口 `KOV-79` |
| 公共能力清单、查询信封与游标合同（本单新增） | `kov.runtime-capabilities.v1` / `kov.runtime-result.v1` | `stage1/obs_runtime_contract.keel` | `tests/conformance/obs_runtime_contract.keel` | `executable_probed` | `partial`（控制面/离线合同就绪） | `controlled` | 生产 CLI/MCP 只读统一入口待 `KOV-396` |
| 常驻有界语义事件流与资源账本生产者 | 《生产 Runtime 01/02》默认事件流 | 尚未合入 `@ 8bea5cd6` | 回执显式报告 `history.recording = false` | `design_only` | `unsupported` | `deferred` | 由 `KOV-295` 唯一生产；未合流前历史查询返回 `unavailable` |
| 现场读模型、三类 `why_*` 与任务因果耗时分析 | 《生产 Runtime 02》五类诊断查询 | 离线模块由 `KOV-392`/`393`/`394` 交付 | `tests/conformance/runtime_diag/*.keel` | `design_only`（`@ 8bea5cd6`） | `unsupported`（在线实时） | `deferred` | `v0.5.1` 交付离线纯 Kovar 模型，`v0.5.2` 经 `KOV-396` 接真实 Provider |
| 编译器生成 owner 安全值投影（`ProbeManifest`） | `kov.capture.v1` | 尚未合入 `@ 8bea5cd6` | 原型与拒绝语料由 `KOV-388` 验证 | `design_only` | `unsupported` | `deferred` | 依赖 `KOV-324` TypedHIR、`KOV-388` ADR 与 `KOV-398` 接入 |
| 跨线程裸指针追逐 / 未适配 C FFI 栈展开 | 明确禁止 | 无（架构拒绝） | `obs_runtime_contract.keel` 负例拒绝 | `design_only` | `unsupported` | `rejected` | 违反模态所有权与非侵入红线 |

## 2. 多平台目标支持矩阵（未测平台显式标注 `not-tested`）

| 目标平台（Target） | 构建档位 | 纯 Kovar 合同与 `ObsManifest` | `rt_obs_stub` 进程内 Ring & 32 指令 VM | 本地 Socket / `obsd` 传输 | 真实生产 Provider 在线快照 | 当前盘点结论 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `x86_64-unknown-linux-gnu` | `production` / `minimal` | `available`（本机实测） | `available`（`mmap` + `MADV_DONTNEED` + `SO_PEERCRED`） | `available` | `partial`（仅回调钩子） | 首轮基准验证宿主 |
| `aarch64-unknown-linux-gnu` | `production` / `minimal` | `not-tested` | `not-tested` | `not-tested` | `not-tested` | 待 ARM64 Linux 宿主实机门禁验证 |
| `aarch64-apple-darwin` | `production` / `minimal` | `not-tested` | `not-tested` | `not-tested` | `not-tested` | 待 macOS 宿主实机门禁验证 |
| `x86_64-pc-windows-msvc` | `production` / `minimal` | `not-tested` | `partial`（需外部 `clock`，懒 `malloc`） | `unsupported`（`keel_obs_listen == -1`） | `unsupported` | 远程/本地 Socket 传输明确 `unsupported` |
| `wasm32-*` | `minimal` | `not-tested` | `unsupported` | `unsupported` | `unsupported` | 不纳入原生生产 Runtime 诊断范围 |

## 3. 标准库 Provider 责任与 `KeelObsWire v1` 映射

| 标准库/运行时域 | 基础责任字段 | 限时增强采集候选 | 复用操作码 | `@ 8bea5cd6` 可用性 | `@ 8bea5cd6` 采用状态 | 上游责任工单 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `task_scope` | 父子、执行/业务/清理三态、取消原因、最近进展 | 创建/恢复链、调度样本 | `KEEL_OBS_OP_DRILL_DOWN (4)` | `partial` | `controlled` | `KOV-286` / `KOV-295` / `KOV-396` |
| `mutex_permit` | 持有者实体、等待条件、交接轮次 | 竞争历史、排队时长 | `KEEL_OBS_OP_DRILL_DOWN (4)` | `partial` | `controlled` | `KOV-287` / `KOV-295` |
| `channel` | 容量、积压、收发等待、关闭与提交序号 | 选择性消息摘要（禁默认正文） | `KEEL_OBS_OP_DRILL_DOWN (4)` | `unsupported` | `deferred` | `KOV-285` / `KOV-295` |
| `io_pool` | `submit/progress/final`、buffer owner、taint/close | 请求阶段耗时与错误桶 | `KEEL_OBS_OP_CAUSAL_SLICE (5)` | `partial` | `controlled` | `KOV-325` / `KOV-295` |
| `manager_island` | 容量、保留口径、已知 owner、回收条件 | 出生采样、有界保持链 | `KEEL_OBS_OP_OVERVIEW (2)` | `partial` | `controlled` | `KOV-407` / `KOV-295` |
| `timer_deadline` | 计划/实际触发、取消、所属 operation | 抖动与唤醒延迟 | `KEEL_OBS_OP_CAUSAL_SLICE (5)` | `unsupported` | `deferred` | `KOV-285` / `KOV-295` |
| `ffi_boundary` | 进入/退出时间、调用任务、`opaque` 原因 | 受控原生采样适配器 | `KEEL_OBS_OP_DRILL_DOWN (4)` | `unsupported` | `deferred` | `KOV-427` / `KOV-428` |
| `code_epoch` | 活跃代次、保活原因、滞留代码大小 | 跨版本对比与长期保留 | `KEEL_OBS_OP_GET_MANIFEST (1)` | `unsupported` | `deferred` | `KOV-294` / `KOV-344` |
