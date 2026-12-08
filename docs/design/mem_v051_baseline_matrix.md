# Kovar v0.5.1 内存 M0 可用版能力基线、支持矩阵与交付合同（KOV-401）

## 1. 基线锚点与全链路覆盖盘点

- **主干合流基线 SHA**：`8bea5cd6179acd7510cce291e7e3dad055606f1b`（已完成去 C++ 前端迁移与新语法切换，零未声明脏输入）
- **纯 Kovar 运行时底座泳道**：`lane/rt-subsystems-v052`（叠加以 `KOV-525`–`KOV-527`、`KOV-295`、`KOV-396`–`KOV-400` 及本泳道 `KOV-632`/`KOV-631`/`KOV-633`）
- **工具链 / ABI 纪元**：`LLVM 23` · `kovar-rt-pure-v052-epoch1` · 能力回执契约 `kov.runtime-capabilities.v1` · 查询结果信封 `kov.runtime-result.v1`
- **可执行裁决与探针入口**：`compiler/diagnostics/mem_support_matrix.keel`（测试门禁：`tests/conformance/mem_v051_support_matrix.keel`）

| 链路阶段 | 状态裁决 | 权威实现模块 | 上游阻塞工单 | 真实覆盖与边界说明 |
| :--- | :--- | :--- | :--- | :--- |
| `source -> Stage-1 Sema/KIR` | `supported` | `compiler/loader.keel`, `compiler/rt_pkg_policy.keel`, `compiler/annotation_effects.keel` | 无 | 已强制 `@no_suspend` / `@no_alloc` 静态检查与 `rt.*` 单向依赖门禁（`E0925`）。 |
| `TypedHIR / CFG 事实表` | `guarded` | 待 `KOV-324` / `KOV-108` 落地 | `KOV-324`, `KOV-108`, `KOV-293` | 严禁把旧 `main` 审计或手工 C 夹具冒充当前编译器事实表；`M1`–`M3` 及无栈跨挂起借用根待 `KOV-324` 合流后接线。 |
| `纯 Kovar Runtime 核` | `supported` | `runtime/mem.keel`, `runtime/coro.keel`, `runtime/sched.keel`, `runtime/obs/ledger.keel` | 无 | 分块 Arena、非递归 Frozen 岛 DAG、域外 `FrozenVersionSlot` / `FrozenLease`、双载体退场静默门禁已在 Linux `x86_64` 真机验证；旧 `runtime/native/*.c` 在切换前保持零改动共存。 |
| `CLI / MCP 内存诊断查询` | `guarded` | `compiler/diagnostics/mem_support_matrix.keel`, `compiler/diagnostics/live_provider_adapter.keel` | `KOV-407`, `KOV-324` | `M0` 已提供进程内真实可执行的只读摘要探针与契约回执；CLI/MCP 远端在线挂接由 `KOV-407` 单一写者完成。 |

## 2. 四目标 × 载体后端 × Profile 支持矩阵（对齐 KOV-280 / KOV-386 / KOV-421）

| 目标三元组 | 载体后端 | Profile | 核心可用能力（Arena / FrozenDAG / FrozenVersionSlot / 只读账本探针） | 裁决与原因码 |
| :--- | :--- | :--- | :--- | :--- |
| `x86_64-unknown-linux-gnu` | `llvm23_stackful` / `llvm23_stackless`（非挂起借用根） | `production` | 分块 Arena + `MADV_DONTNEED`、Frozen DAG 去重计费、`FrozenVersionSlot` 租约、`mem.frozen_slot_summary.v1` | `supported`（`SUPPORTED_VERIFIED_LINUX_X86_64`，含真机汇编/Syscall 与 Stage-1 验证） |
| `x86_64-unknown-linux-gnu` | `llvm23_stackful` / `llvm23_stackless` | `minimal` | 仅保留 `OwnerResourceLedger` 常数有界计数，裁剪详细诊断投影 | `guarded`（`MINIMAL_PROFILE_LEDGER_COUNTERS_ONLY`） |
| `aarch64-unknown-linux-gnu` | `llvm23_stackful` / `llvm23_stackless` | `production` | `rt.arch` AAPCS64 + `rt.sys.posix` 原始 Syscall + 纯 Kovar `rt.mem` 代码已就绪 | `guarded`（`CODE_VERIFIED_AWAITING_TARGET_RUNNER_SIGNOFF`，对齐 `KOV-421` 靶机签收） |
| `aarch64-apple-darwin` | `llvm23_stackful` / `llvm23_stackless` | `production` | Darwin BSD 类 Syscall + `__ulock` + 纯 Kovar `rt.mem` 代码已就绪 | `guarded`（`CODE_VERIFIED_AWAITING_TARGET_RUNNER_SIGNOFF`，对齐 `KOV-421` 靶机签收） |
| `x86_64-pc-windows-msvc` | `llvm23_stackful` / `llvm23_stackless` | `production` | 零 C 胶水 `dllimport` IAT（`VirtualAlloc/Free`、`WaitOnAddress`）+ Win64 TIB 协程汇编已就绪 | `guarded`（`CODE_VERIFIED_AWAITING_TARGET_RUNNER_SIGNOFF`，对齐 `KOV-421` 靶机签收） |
| 任意四目标 | `llvm23_stackless` | 任意 | `SuspendFrameBorrowRoot`（无栈跨挂起点活跃借用根表 `mem.suspend_frame_roots.v1`） | `guarded` / 查询返回 `unavailable`（`STACKLESS_FRAME_FACT_BLOCKED_UPSTREAM: KOV-283,KOV-286,KOV-324`；**严禁用有栈演示冒充无栈达标**） |
| 任意目标 | 任意 | 任意 | 完整 `LocalGC`、`try_thaw`、`DPS`、自动在线后台 `reclaim`、未知目标三元组 | `unsupported`（`DEFERRED_POST_V051_CAPABILITY` / `UNKNOWN_TARGET_OR_BACKEND_DENIED`；显式拒绝，绝不返回空 `ok`） |

## 3. M1–M7 有限最小可用路径（拒绝无限制泛型承诺）

| 里程碑 | 负责工单 | 固定具体类型与操作清单 | 明确排除项与上游前置 |
| :--- | :--- | :--- | :--- |
| `M1` | `KOV-402` | `ArenaSliceU8`、`FrozenBytes`、`SlotHandle` 有限来源追踪、显式 `keepalive` 与跨域逃逸拒绝 | 不承诺任意高阶泛型域多态；前置 `KOV-324`、`KOV-293` |
| `M2` | `KOV-403` | `ByteBuilder` 线性追加/扩容 → 零拷贝 `freeze()` → `FrozenBytes` 只读切片 | 仅限字节/UTF-8 缓冲族；不含通用对象图 `try_thaw` 或 `DPS`；前置 `KOV-402` |
| `M3` | `KOV-404` | 实例级 `SlotMap`（`(slot_index, generation)` 防 ABA 句柄与有界容量） | 单所属者实例表；不含跨分片并发 GC 弱引用表；前置 `KOV-402`、`KOV-293` |
| `M4` | `KOV-405` | 域外 `FrozenVersionSlot` + 操作级 `FrozenLease`（`acquire/admit/publish/release/close`）与旧代预算背压 | 运行时原语已由 `KOV-632` 落地；表层类型仅绑定不可变 `Frozen` 岛根；前置 `KOV-632`、`KOV-402` |
| `M5` | `KOV-406` | 挂起帧活跃根保活、`T09` 子清理阻断父写权恢复、外部 I/O orphan 静默合同 | 载体退场状态机已由 `KOV-631` 落地；无栈帧布局消费 `KOV-283`/`KOV-286`/`KOV-324` 且保留 `KOV-328` 安全核验责任 |
| `M6` | `KOV-407` | `mem.owner_ledger.v1`、`mem.island_summary.v1`、`mem.frozen_slot_summary.v1` 只读 CLI/MCP 接线 | 逐字段标明可用性；生产默认不导出无界全堆对象图；前置 `KOV-401`、`KOV-396`、`KOV-405` |
| `M7` | `KOV-414` | 流式请求 Arena + `FrozenVersionSlot` 热配置替换 + Agent 诊断修复端到端签收 | 绑定具体流式工作负载与真实成本/能力回执；前置 `KOV-401`、`KOV-403`、`KOV-405`–`KOV-407` |

## 4. 内存诊断 Provider 逐字段覆盖表

| Provider 标识 | 字段集合 | 当前可用性 | 权威数据源与语义约束 |
| :--- | :--- | :--- | :--- |
| `mem.owner_ledger.v1` | `requested_bytes`, `committed_bytes`, `retained_bytes_current`, `retained_byte_ns_accum` | `available` | `rt.obs.ledger.OwnerResourceLedger` 单调饱和字节×时间积分 |
| `mem.owner_ledger.v1` | `known_dead_lower_bound_bytes` | `available` | 严格标记为可证死字节下界（`exact_live_known == 0`），绝不伪装或扣减 `live_bytes` |
| `mem.island_summary.v1` | `deduped_retained_bytes`, `temp_ro_borrow_count`, `cleanup_pending_count` | `available` | `rt.mem.island.IslandHeader` 菱形共享子岛去重物理字节与 `TempRo` 静默计数 |
| `mem.frozen_slot_summary.v1` | `current_version_id`, `retired_version_id`, `resident_bytes`, `retention_reason` | `available` | `rt.mem.frozen_slot.FrozenVersionSlot` 精确区分活跃读者租约、取消清理保活、新版导入与外部 retain |
| `mem.suspend_frame_roots.v1` | `stackless_live_borrow_slot_offsets` | `unsupported` | 显式上报 `STACKLESS_FRAME_FACT_BLOCKED_UPSTREAM`，待 `KOV-324`/`KOV-283`/`KOV-286` 落地后解锁 |

## 5. 共享入口单一写者登记与在途工作保护

| 共享入口路径 | 指定串行单一写者 | 受保护在途/原责任工单 | 门禁验证命令 |
| :--- | :--- | :--- | :--- |
| `CMakeLists.txt`, `runtime/native/*.c`, `src/obs/*.cpp`, `src/driver/obs_tool.cpp` | Swarm 宿主统一集成切换单 | 保留 `KOV-175`、`KOV-176` 在途工作与 `KOV-328` 原安全核验发布责任 | `ctest --test-dir build --output-on-failure` |
| `std/mem/**`, `compiler/mem_modal/**` | `KOV-293 -> KOV-402` 串行写者 | 保护 `KOV-293`（密封 `MemManager`）、`KOV-175`、`KOV-176` | `keel_verify . --sema compiler/keelc_s1.keel compiler` |
| `runtime/mem/**`, `runtime/coro/**`, `runtime/sched/**` | `KOV-632 -> KOV-631 -> KOV-633`（泳道 `lane/rt-subsystems-v052`） | 对齐 `KOV-295` 语义事件账本与 `KOV-328` 在线回收静默约束 | `keel_verify . --test-sema tests/conformance/rt_mem_arena_frozen_slot.keel` |
| `compiler/diagnostics/obs_readonly_router.keel`, `compiler/diagnostics/live_provider_adapter.keel` | `KOV-396 -> KOV-407` 串行写者 | 保护 `KOV-396`、`KOV-400` 只读路由边界 | `keel_verify . --test-sema tests/conformance/mem_v051_support_matrix.keel` |
