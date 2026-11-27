# RFC-0006：面向 AI Agent 的全栈 Debug、Perf 与线上动态交互观测架构

- **RFC 编号**：0006
- **状态**：Implemented（已实装并通过 v1.0 门禁）
- **归属模块**：`stage1/` (`keelc_s1.keel`, `hir*.keel`, `sema_json.keel`, `evacuation.keel`)、`keel_codegen` (`src/codegen/llvm_backend.cpp`)、`keel_driver` (`src/driver/driver.cpp`, `lint_tool.hpp`, `include/keel/driver/ai_context.hpp`)、`keel_rt` (`src/runtime/rt_debug.c`, `keel_rt.c`, `rt_mem_*.c`, `rt_sched.c`, `rt_sim.h`, `rt_test.h`, 新增 `rt_obs_stub.c`)、`std.testing`、`std.obs`、`keel-obsd`
- **前置与关联文档**：[`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md)、[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（R1–R7 七条黄金法则与 P0–P2 路线图）、[`docs/keel_v0.1_compiler_abi_spec.md`](../keel_v0.1_compiler_abi_spec.md)、[`docs/guide/09-testing-dst-build-and-ffi.md`](../guide/09-testing-dst-build-and-ffi.md)

---

## 1. 背景与代码库现状审计

传统的调试工具（GDB/LLDB 交互式单步、`printf`、GB 级 Core Dump）、性能工具（视觉 SVG 火焰图、受宿主机负载剧烈污染的 Wall-Clock 微基准）以及运维观测手段（静态预设大盘或人类 `ssh` + `ptrace` / `bpftrace` 救火），均围绕**人类感官与有状态手工交互**构建。

当代码编写、排障、性能优化与线上 SRE 运维的第一操作者变为 **AI Agent**（含多 Git Worktree 并发协同的 Agent Swarm）时，传统工具链存在五类结构性失效：

1. **有状态交互与源码污染**：PTY 单步调试高耗 Token 且易阻塞；本地缺少免改码追踪手段会迫使 Agent 往源码插 `eprintln`，污染 Git Diff 并击穿 `.bmeta` Early Cutoff 与 CGU 缓存。
2. **上下文窗口淹没与伪因果拼接**：海量原始日志、全量内存转储与无 `generation` 保护的 ID 在高并发槽位复用下极易诱导大模型拼出假因果链。
3. **非确定性复现与多 Worktree 性能噪声**：偶发并发竞态难以凭单次重跑证伪；多 Agent 共享机器并发编译测试时，Wall-Clock `ns/op` 抖动剧烈，把墙钟作为日常 CI 门禁会导致高频误报。
4. **线上“静态失明”与“重介入致死”的两难**：仅靠预设 Prometheus Counter 无法解释未知长尾或偶发锁竞争；但若开放 `ptrace`、线上重编或任意堆读给 AI Agent，将直接打穿高吞吐服务的 P999 尾延迟并引发 PII 合规事故。
5. **奖励黑客风险（Reward Hacking）**：缺乏独立治理守卫时，Agent 为让门禁变绿可能倾向于放宽基线阈值、删除断言、滥用 `--ack-all` 或静默吞错。

### 1.1 当前仓库代码现状审计（基线 `cc223b8`）

对当前仓库（`HEAD cc223b87838a82bd4ccc113903ca15675ed9e634`）的核查表明，底层 C 运行时与编译器已具备扎实基础，但仍存在明确的 **v0.2 已交付 vs v1.0 目标态** 断层：

| 领域 | 已实装底座（v0.2） | 当前缺口与诚实边界 |
| :--- | :--- | :--- |
| **故障捕获与 DWARF** | `rt_debug.h` / `rt_debug.c` 已实装零分配、无锁、async-signal-safe **Crash Packet v1/v2**（CRC-32、16 预登记映像 + Mach-O UUID / ELF Build-ID + 32 物理帧）；`rt_stackless.h:19-24` 已实装 `keel_async_frame_hdr_t` 异步帧链；`llvm_backend.cpp:404-460` 在 `-O0` 下发射虚拟化路径的 DWARF 5。 | `keel_rt.c:228-244` 致命 `trap` 仅打印文本并 `_Exit(101)`，不自动落盘故障包；Release（`-O2`/`-O3`）发射**零** DWARF 且 `rt_debug.c:824` 使用 `--no-inlines`；缺少 `keelc debug decode --json` 离线解码 CLI；`--sanitize=mem` 仅做 `0xdd` 字节投毒，无创建点追踪。 |
| **测试、DST 与运行时计数** | `rt_test.h` 已实装 `keel_manual_clock_t`、9 项泄漏计数审计 `keel_test_domain_audit`、`keel_bench_compute_percentiles` 与 `keel_fuzz_run`；`rt_sim.h` 已实装 16 节点 `keel_sim_universe_t`、POSIX 4KB 掉电存储与 `keel_sim_chaos_t`（含 `transcript_hash`）；C 运行时已内置 `keel_chunk_mgr_stats_t`、`keel_local_gc_stats_t`、`keel_task_stats_t`、`keel_stack_stats_t`、`keel_sl_stats_t`、`keel_iobuf_live_count`、`keel_io_orphan_count` 与 `keel_cold_err_live_count`。 | 上述多数能力仅停留在 C 运行时 API，未接入 `std.testing` 与 `keelc test/bench/profile` CLI；`std/testing/testing.keel:213-246` 仅输出墙钟均值 `ns_per_op`；`TestDomain` 只有泄漏聚合计数、无分配创建点归因；缺少 DST 调度决定记录与反例缩减器（Shrinker）。 |
| **语义真源与 ABI 边界** | `stage1/hir*.keel` 已实装模态激活/降级/隔离校验；`.bmeta` 与 `.sema.json` 已物理分离；`keelc inspect ai-context --format=json` 与 `lint --ai-hints --ack` 已上线。 | 主编译路径仍发射文本 KIR，`.sema.json` 体部事实仍经 C++ `keel_host_snapshot_body()` 桥接；LLVM 代码生成仍将语言 `String` 降级为裸 C-string `ptr`、`Bytes` 降级为 `i64` 句柄（尽管 C 运行时已实现 24B German 结构体）；遗留 `with(err)` 回退路径仍存在 `__alloc_state` 堆分配；尚无线上动态观测控制面与探针体系。 |

---

## 2. 核心设计原则与统一模型

本提案确立 Keel 全栈调试、性能分析与线上可观测性的共同第一性原理：**将一切排障与观测统一为「有界、可证伪、零 STW、带显式认知边界的证据查询协议」**。

| 场景 | 传统面向人类交互单位 | Keel 面向 Agent 交互单位 | 闭环完成条件 |
| :--- | :--- | :--- | :--- |
| **本地 / CI Debug** | 交互式断点、变量窗口、原始栈文本 | 故障签名、构建匹配的内联+异步链、最小可重放反例、免改码临时探针切片 | 同一不变量稳定复现失败，修复后反例通过且零泄漏 |
| **Perf 与优化** | 视觉火焰图、单机墙钟排名、手工比对 | 多 Worktree 零噪声逻辑/模态操作计数、归因站点、静态契约棘轮 | 同等语义工作下成本下降，优化成果锁入编译期或后端门禁 |
| **线上动态 Debug** | 静态大盘、日志检索、人工 `ssh`/`gdb` 救火 | 短租约动态订阅、零 STW 分片活体快照、有界最小因果切片 | 证据区分候选假设或明确报告缺口，租约按单调时钟自动到期 |

### 2.1 三元组正交身份与认知诚实契约

全栈所有离线与在线诊断记录强制分离三个独立身份，彻底消除高并发复用导致的伪因果拼接：

1. **`build_id`**：标识实际运行的二进制映像（ELF `NT_GNU_BUILD_ID` / Mach-O `LC_UUID`）。符号化、动态探针准入与快照解读均要求精确匹配。
2. **`site_id`**：在绑定于 `build_id` 的独立清单 **`ObsManifest`**（不进入 `.bmeta` Level-1；路径走 `PathVirtualizer` 保跨 Worktree CAS）内唯一标识语义事件或源码站点，精确区分泛型特化、内联展开与 `stackless` 协程恢复点。
3. **`entity_id + generation`**：标识任务、锁、`MutIsland`、`SlotMap` 槽与 `io_uring` 请求的生命周期代数。地址或槽位复用绝不会把两个无关实体连成一条因果边。

所有面向 Agent 的工具输出均须携带**认知诚实字段**：`status`（`ok | partial | unavailable | denied | expired`）与 `coverage.{window, shard_epochs, dropped, missing}`，并严格区分**机制可证的因果边（`causal_edges`）**（显式任务交接、父子 `TaskScope`、锁 `acquire/release` 区间重合、I/O token 匹配）与仅时间相邻的检索线索（`correlated`）。当关键记录已被环覆盖时，必须显式返回 `history_gap` 而非猜测补全。

### 2.2 系统总体架构拓扑

```mermaid
flowchart LR
    subgraph Build["构建期（零污染 .bmeta · 100% 跨 Worktree CAS）"]
        S1["Stage-1 Typed HIR<br/>语义 site_id · 效应证明 · @sensitive 分类"]
        LLVM["LLVM 23 + Embedded LLD<br/>LineTablesOnly · inlinedAt · CoroSplit 帧<br/>NoUnwind 零回退"]
        M["ObsManifest + 调试 Sidecar<br/>(绑定 build_id · 虚拟化路径)"]
        S1 --> LLVM --> M
    end

    subgraph Runtime["生产目标进程（<= 6 KiB rt_obs_stub · 0% STW）"]
        W["Worker 线程池<br/>原位 entity+gen 头 · 预留 BudgetLedger<br/>32-op 无指针标量谓词 · 固定 SPSC Ring"]
        CTL["rt_obs_stub (本地 UDS)<br/>build_id/Token 校验 · 单调 TTL · 实例熔断"]
        CTL -->|"不可变计划 / 按需 epoch"| W
        W -->|"定宽二进制页 (DROP_NEWEST)"| CTL
    end

    subgraph OutOfProc["进程外代理 / CLI（承载全部重逻辑）"]
        CLI["keelc obs (单机直连) / keel-obsd (集群 mTLS)<br/>查询规划 · 离线符号化 · 因果拼装 · Token 预算裁剪"]
        AGENT["AI Coding / SRE Agent<br/>overview -> drill_down -> causal_slice"]
        M -.->|"build_id 匹配"| CLI
        CTL <-->|"KeelObsWire v1 (UDS)"| CLI
        CLI <-->|"有界 JSON (<= max_tokens)"| AGENT
    end
```

---

## 3. 四大架构支柱详细设计

### 3.1 支柱 A：本地与 CI Agent-First 调试体系

#### A.1 双轨零分配崩溃捕获与 Release 内联符号化
1. **严格分离 OS 硬件信号与受控运行时 Trap（杜绝二次段错误）**：
   - **OS 信号轨道（`SIGSEGV`/`SIGBUS`/`SIGILL`/`SIGABRT`）**：严格保持 `include/keel/runtime/rt_debug.h` 的 **Crash Packet v2** 小端 wire 格式与 CRC-32 冻结，使用每线程预注册的 `sigaltstack` 与预打开有界输出目标一次性写入。**信号处理器严禁追逐堆或协程上的 `keel_async_frame_hdr_t.parent` 与 `cleanup_top` 链表指针**，确保内存踩踏场景下仍能产出合法最小故障包并保留原有退出语义。
   - **受控 Trap 轨道（`fatal_trap`）**：扩展 `keel_rt.c:228-244`，将 `keel_fatal_packet_t` 自动落盘为独立版本化的记录，附带已在正常路径按值提交的有限语义摘要（`trap_kind`、`holding_shared_lock`、`cleanup_top` 类别与深度、当前 `async` `site_id` 及已提交的本地 Flight Recorder 序号）。
2. **不污染 `NoUnwind` 与 CAS 的 Release Sidecar DWARF**：
   - 新增 `--release-symbols=line-tables`（`-O2`/`-O3` 可选启用，保留全函数 LLVM `nounwind` 属性，绝不引入 DWARF EH `landingpad`）：在优化前保留 `DISubprogram` 与 `DILocation`，优化后发射带 `inlinedAt` 的行表信息，且所有 `DIFile` 路径严格通过 `PathVirtualizer`（`/keel-pkg/<name>@<ver>-<hash>` 与 `/keel-ws/<pkg>`）映射，保证跨 Git Worktree 全局 CAS 100% 命中。
   - 链接阶段剥离 `.debug_*` 至与 `build_id` 绑定的 `.dSYM` / ELF 调试 sidecar，零主二进制体积与指令缓存负担。
   - 进程外新增 `keelc debug decode <packet> --symbols <store> --json`：直接复用 `keelc` 静态链接的 LLVM 23 符号化器并**启用内联展开**（废弃 `rt_debug.c` 外部 `atos` 及 `--no-inlines` 限制），输出按物理帧分组的 `inline_chain[]`、缺失符号状态与 `stackless` 逻辑恢复点。

#### A.2 两阶段零对象头税泄漏归因与页隔离选项
- **不给热路径 Arena 对象加任何头部税**：默认 `keelc test` 沿用零开销 `TestDomain` 9 项聚合审计（`rt_test.h:44-64`）快速定性泄漏类别；仅当检测到泄漏或显式指定 `--track-alloc=<category>` 重跑时，在**慢路径与资源边界**（64 KiB Chunk 申请、`keel_island_create`、`keel_iobuf_t`、`AnyError` 冷分配、遗留堆句柄及 `pin_mut`）向固定容量旁路开放寻址表记录 `(resource_id, generation, create_site_pcs[4], owner)`；表满输出 `unattributed_count`。
- **准确区分存活态与真泄漏**：分别核算普通 Arena 整块复位、合法 `adopt`/所有权移交父作用域的资源与 `LocalGcMgr` 尚待静默清扫的对象，避免误报。
- **保留 `--sanitize=mem` 语义清晰**：默认维持极速 `0xdd` 字节投毒；新增可选 `--sanitize=mem,quarantine` 对回收的 64 KiB Chunk 与协程 Slab 栈实施定长队列 `mprotect(PROT_NONE)` 隔离，捕获跨期悬垂 `ref`。

#### A.3 DST 确定性决策记录与反例自动缩减（`keelc test --sim --shrink`）
- 在 `std.testing` 与 `keelc test --sim` 中暴露 `rt_sim.h` 现有单种子仿真宇宙、POSIX 4KB 掉电存储与 `keel_sim_chaos_t`。
- 在每个受控调度选择、故障注入（取消、配额、锁竞争、网络丢包/分区、存储崩溃切点）处记录紧凑决定流 `DecisionLog`（`transcript_hash` 仅作重放一致性校验，确定性重放依赖完整决定流）。
- 失败时启动层次化 Delta-Debugging 缩减器（`ScheduleShrinker`）：优先删除冗余故障注入与时间推进 → 合并同协程连续时间片 → 缩短输入载荷；每轮验证调度仍合法且命中同一 `invariant_id` 与故障站点，最终输出局部最小可重放序列与缩减前后步数。

#### A.4 免改源码本地 `-O0` 条件探针（`keelc test/run --probe`）
- 优先使用 `ObsManifest` 已登记事件，免重编直接挂载字段谓词并读取本地固定容量 Flight Recorder。
- 当 Agent 需排查未登记的内部算法函数时，在 `-O0` 下若目标可唯一定位至单个 CGU 且字段类型在站点可见，编译器以域分离缓存键（纳入原 CGU 键、规范化探针定义、探针 ABI 与工具链身份）在 `.keel-cache/ephemeral-probes/` 派生单个影子 CGU 并重链独立调试映像：
  - **绝不修改 `.keel` 源码、绝不改变 `.bmeta` 哈希、绝不污染全局共享 `~/.cache/keel/cas`**；
  - 若因泛型多特化或跨 CGU 无法唯一定位，明确返回候选特化列表或 `site_unavailable`。

---

### 3.2 支柱 B：多 Worktree 噪声免疫 Perf 与四阶段静态棘轮

#### B.1 三层性能指标口径（`keelc bench --json` & `keelc profile --json`）
针对多 Agent 在同一宿主机跨多个 Git Worktree 并发构建测试导致的墙钟噪声问题，将性能指标严格分层，每份报告均显式标注可比条件（fixture 摘要、工作量、种子、调度模式、目标 ABI、优化级别、协程模式与 `counter_coverage`）：

| 层级 | 采集指标 | 门禁定位与抗噪声原理 |
| :--- | :--- | :--- |
| **Tier-1：日常确定性逻辑与模态成本（硬门禁）** | 复用现有 C 运行时统计（`keel_local_gc_stats_t`、`keel_sl_stats_t.suspends` / `frame_bytes_peak` / `stackful_fallbacks`、`keel_stack_stats_t`、`keel_task_stats_t`、`keel_io_orphan_count`）+ 新增真实边界计数（`evacuate` 次数与拷贝字节、64 KiB Chunk 跨越与慢路径原因、`cleanup_top` 深度、`cold_err` 累计分配量——严格区分终值、累计量与峰值）。 | 在固定 fixture 与受控调度下 **100% 免疫并发机器负载抖动**，多 Worktree 共享编译 CAS 且各自独立计量。 |
| **Tier-2：条件硬件计数器（`--pmu`）** | 线程级 `instructions_retired`、`branch_misses` 等 PMU 事件，附带权限、覆盖线程比与有效计数窗口。 | 在非特权容器或受限虚拟化环境不可用时报 `unavailable` / `partial` 而不误阻断通用 CI；认证作业交由合格 runner 执行。 |
| **Tier-3：真实延迟发布门禁** | 预热 + `keel_black_box` + 隔离机重复配对实验输出 `p50/p99/p999`、`ws_worker_steal_ratio` 与样本置信区间。 | 专门捕获逻辑计数无法察觉的缓存伪共享、分支预测与布局微架构退化；不作为并发 Worktree 日常阻塞门禁。 |

#### B.2 动态发现 → HIR 融合 → 四阶段静态棘轮锁死
1. **热点回连 Stage-1 HIR**：`keelc profile --json` 采集按 `(build_id, site_id)` 聚合的慢路径与采样归因，喂入 `keelc lint --ai-hints --profile <id>` 与 `keelc inspect ai-context --with-profile`，输出「动态成本 + 调用路径 + 候选改法 + 验证命令」。
2. **四阶段契约锁死（不污染 `.bmeta`）**：优化收益经同一 fixture 证伪后，按证据产生阶段分层固化防退化契约：
   - **公开 API 契约（Stage-1 `keelc check`）**：显式标注 `@no_alloc`、`@no_suspend`、`@pure`（进入 `.bmeta` Level-1，静态证明覆盖全部可达调用与动态分派候选，FFI 需受信契约）。
   - **包内部热路径效果契约（Stage-1 `keelc check` + `keel.perf-lock.json`）**：将不愿暴露为对外 ABI 的内部 `forbid_effects`（如禁止热路径触发 `evacuate`/`cold_err`）写入仓库受保护锁文件 `keel.perf-lock.json`，**绝不写入 `.bmeta`**，守护 500 包 Early Cutoff。
   - **后端协程帧预算契约（post-LLVM `keelc build --verify-perf-lock`）**：针对指定目标、优化模式与泛型特化，在 LLVM `CoroSplit` 完成后静态验证 `max_coro_frame_bytes`（明确口径是否含 header 与对齐）及 `stackful_fallbacks == 0`；消除、回退与缺失映射分别上报，禁止把未知布局算作 0。
   - **运行期回归契约（`keelc bench` 日常 CI + 隔离机发布 CI）**：守住逻辑计数与配对 P999 尾延迟。

---

### 3.3 支柱 C：线上动态交互式 Debug 与可观测性（面向 AI SRE Agent）

线上动态观测遵循**「零 STW、零黑盒 AOP、W^X 安全、零敏感泄露、失控即熔断」**五项铁律，让 AI Agent 能够在不改码、不发版、不打穿 P999 的前提下对生产活进程执行多轮假设检验。

#### C.1 进程内外分离的控制面拓扑
为同时守住 Keel 极简静态二进制基线（B6 裁剪基线 `69.95 KiB`）与单机/集群双场景体验，采用**「进程内极简二进制安全桩 + 进程外同构双模客户端」**：

| 组件 | 归属与体积预算 | 核心职责与信任边界 |
| :--- | :--- | :--- |
| **`rt_obs_stub`（进程内，可裁剪）** | 链接入目标进程（增量目标 `<= 6 KiB`，零外部 TLS/JSON 依赖、零运行期 `malloc`） | 仅开放带内核 `SO_PEERCRED`/`LOCAL_PEERCRED` 校验的本地 UDS（权限 `0600`，默认禁远端直连），收发定宽二进制协议 **`KeelObsWire v1`**；**独立掌握采集最终否决权**——校验实例启动身份、`build_id`、受信签发的能力令牌、`ObsManifest` 站点/字段白名单、谓词合法性、单调时钟 `TTL`、Worker `BudgetLedger` 与实例级熔断。 |
| **`keelc obs` / `keel-obsd`（进程外共享库）** | 编译进本地 `keelc obs` CLI（单机/macOS/容器无守护进程直连 UDS）与集群节点代理 `keel-obsd` | 承担全部重逻辑：远程双向 **mTLS**、多实例聚合、查询规划、`ObsManifest` 与 DWARF 离线符号化、跨分片因果图拼装、按协商 `tokenizer_id` 对完整 JSON 计费裁剪，以及审计日志落盘（审计失效时拒绝签发新租约）。 |

> 即使外部代理进程崩溃、网络断连或被篡改重放旧请求，目标进程内的 `rt_obs_stub` 与 Worker 仍依据进程内 `CLOCK_MONOTONIC` 独立到期并回收全部探针，重试 `OpenLease` 经幂等键去重且绝不延长 `TTL`。

#### C.2 三级确定性 `ObsManifest` 锚点与无指针标量谓词机
拒绝外部 eBPF `uprobe`（`int3` 陷入内核 `1.5–3 µs`/次、非特权容器与 macOS 不可用、无法理解 CoroSplit 帧与 `@sensitive`）、拒绝运行期自修改 `.text`（违反容器 `W^X` / SELinux / Apple Silicon 策略），并拒绝按函数可见性 `pub` 或优化器未内联启发式自动插桩（防止无关优化静默改变观测 ABI）：

1. **三级确定性编译期锚点（由 Stage-1 语义决定，与内联启发式解耦）**：
   - **Tier-0（运行时固有转换，28 个已认证站点）**：覆盖 `MutIsland`（创建/冻结/adopt/evacuate/chunk 慢路径）、`LocalGcMgr`（静默清扫/pin 延迟）、协程调度（spawn/park/yield/suspend/resume/stackful 回退）、`isolate` 故障裁决、`TaskScope` 取消传播、锁竞争、`io_uring` 取消与孤儿 CQE。
   - **Tier-1（开发者显式声明事件）**：源码显式 `obs.event` / `@observable` 声明点。
   - **Tier-2（服务架构边界，`--obs-anchors=service-boundaries`）**：仅对 **Stage-1 确定性登记的 Tier-3 协议/路由入口注解（如 `@post`/`@rpc`）、`with(...)` 域边界及可映射回语义站点的 CoroSplit 挂起点**生成默认关闭的 `.bss` 单字节冷分支门控 + LLVM `preserve_mostcc` 桩。**库与 CLI 目标默认 `explicit`**（零额外字节，保护 B6 体积）；**长生命周期服务默认开启 `service-boundaries`**。严禁为保住探针强迫 `noinline`——若优化器内联或消除了已登记站点，`ObsManifest` 显式记录其内联映射或 `elided` 原因。普通算术与内联叶子函数保持 0 字节变化。
2. **定宽无指针标量谓词机与 `@sensitive` 双盲隐私红线**：
   - 激活后，动态探针仅允许运行经 `rt_obs_stub` 线性时间静态验证的 **`<= 32` 条无后向跳转（DAG）定宽标量指令**（整数/枚举 Tag/长度/耗时比较、位掩码、有限布尔组合），**彻底禁止指针解引用、内存写入、用户函数调用与原始 `String`/`Bytes` 内容读取**。
   - 谓词输入严格限于锚点已按值持有的白名单字段；**凡编译期标记 `@sensitive` 的类型/字段对过滤谓词与输出投影实行严格“双盲”**（既不可输出，也禁止对其计算哈希或做等值比较，杜绝命中次数侧信道泄露）。跨协程、跨服务的关联追踪统一由受信入口签发有作用域的不可逆 opaque ID，并经 `ScopedSlot` 随 `with` 16B 栈帧自动传播。
   - 过滤通过的定宽记录写入每 Worker 预分配无锁 SPSC 缓冲页，满则 `DROP_NEWEST` 并累计 `dropped`，绝不阻塞业务线程。

#### C.3 零 STW 活体状态查询：原位零写放大实体头 + 按需分片游标
为同时兼顾**平时 0 热路径写放大**、**存量长时死锁永不被 Ring 覆盖失忆**以及**查询期尾延迟绝对有界**：

1. **无查询态 0 次额外 Ring 写入**：在 `keel_task_t`、`keel_island_t` 等既有状态头的同一 64B Cacheline 内原位维护最小进度字段 `(entity_id, generation, wait_kind, wait_target_gen, last_site_id, since_mono_ns)`；平时不向快照 Ring 写任何记录，长时卡死任务只要存活即永不丢失现场。
2. **有活跃租约时按需分片游标发布**：控制桩递增查询纪元 `obs_query_epoch` 后，每个 Owner Worker 在既有调度边界按 `(slot, generation)` 游标**每 Tick 最多扫描固定 `64` 个槽位**（结构性双限条数与单批工时，认证软目标 `< 5 µs`），并在本线程内零数据竞争地将挂起态 `stackless` 协程的 `keel_async_frame_hdr_t` 链（上限 8 层）、活跃 `MutIsland`/`LocalGcMgr` 水位、锁等待边、`TaskScope` 取消阻滞与 `io_uring` 孤儿 CQE 拷贝为纯值记录发布到不可变页（绝不触发 `pin_mut`、GC 清扫或消费 CQE）。翻页时每页重新校验 `generation`。
3. **停滞 Worker 诚实报告（严禁跨核追活栈）**：若某 Worker 超过截止窗（如 `10 ms`）未确认 epoch，控制桩**绝不发送 `SIGURG` 或跨线程遍历其活栈**，仅读取该 Worker 按值发布的原子摘要（`running_since`、`last_site`、`in_systemstack`），返回 `status: "stale"`——明确保留“CPU 限流 / 线程失调度 / 长计算 / C FFI 阻塞”的解释边界而不武断判因。

#### C.4 三层预留 `BudgetLedger` 与实例级 4 态熔断器
1. **先预留、先扣费、再过滤**：`BudgetLedger` 对齐实例、租约与 Worker 三层账户。启动时一次性划定固定观测物理内存硬顶（默认 `8 MiB`，运行期 0 次 `malloc`/`mmap`）；租约准入时向各 Worker 预分配本地工作量、事件扇出与 Ring 页配额（零热路径全局原子争用）。**Worker 在执行谓词前先扣除尝试成本**——被过滤丢弃、空结果、Ring 满与翻页均计费，防止“100% 不命中高频风暴”打爆 CPU。
2. **实例级不可绕过熔断状态机**：阈值、观测窗口、冷却时长与试探配额由部署认证配置锁定，任何 Agent 租约均无权放宽。

```mermaid
stateDiagram-v2
    [*] --> CLOSED
    CLOSED --> DEGRADED: "软阈值持续超窗 (调度积压/丢样升高)<br/>停详细订阅与扫描，仅留极简摘要"
    CLOSED --> OPEN: "硬阈值/预算记账失效<br/>原子递增实例禁用代次 + 写 cooldown_until"
    DEGRADED --> OPEN: "降级后压力持续或触及硬阈值"
    DEGRADED --> CLOSED: "连续健康窗口达标"
    OPEN --> HALF_OPEN: "单调时钟过冷却期且独立健康信号达标<br/>(冷却期内任何身份重开租约一律拒绝)"
    HALF_OPEN --> CLOSED: "单个固定低配额试探窗口通过"
    HALF_OPEN --> OPEN: "试探失败，重计冷却期"
```

---

### 3.4 支柱 D：渐进式 Agent 协议、最小契约与防作弊治理

#### D.1 渐进式披露协议与硬 Token 预算
线上与离线工具统一采用 **`overview → drill_down → causal_slice`** 漏斗：
- `overview` 仅返回异常分布、覆盖率与少量候选实体；
- `drill_down` 仅展开单个实体或站点；
- `causal_slice` 返回支撑当前假设的最小有向因果子图。

进程外代理按协商的 `tokenizer_id` 对**包含 envelope 的完整编码 JSON** 强制计量 `--max-tokens`：优先保留 `build_id`、`status`、`coverage`/`missing` 及关键因果边，剩余预算再放样本；过小预算在准入期直接拒绝；分页 `cursor` 绑定租约、快照窗口与剩余累计预算，翻页不能绕过总额。

#### D.2 最小 CLI 与控制面接口骨架
```bash
# 本地 / CI 调试与性能分析
keelc debug decode <crash.kcp> --symbols <dir|sidecar> --json
keelc test --sim --seed=71 --shrink --track-alloc=<category> --json
keelc test --probe 'at pkg::order::settle when qty > 100 capture {qty, status} max_hits=16' --json
keelc bench <fixture> --baseline <baseline-id> [--pmu] --json
keelc profile <fixture> --metric evacuate_bytes --json
keelc lint --ai-hints --profile <profile-id> --json
keelc build --verify-perf-lock

# 线上动态交互观测（单机直连 UDS 或集群经 keel-obsd mTLS）
keelc obs overview --target <uds|obsd-url> --max-tokens 800 --json
keelc obs probe open --target <...> --plan <plan.json> --ttl 15s --idempotency-key <key> --json
keelc obs drill-down --lease <id> --entity <entity_id:gen> --max-tokens 1000 --json
keelc obs causal-slice --lease <id> --request-tag <opaque_id> --max-tokens 1200 --json
keelc obs probe close --lease <id> --json
```

控制面最小 RPC 方法集合为 `GetManifest`、`Overview`、`OpenLease`、`DrillDown`、`CausalSlice`、`CloseLease`，统一响应 Envelope 骨架如下：

```json
{
  "schema_version": 1,
  "build_id": "elf-build-id-or-macho-uuid",
  "status": "ok",
  "coverage": {
    "window": { "start_mono_ns": 0, "end_mono_ns": 0 },
    "shard_epochs": [{ "worker": 0, "epoch": 42, "state": "ok" }],
    "dropped": 0,
    "missing": []
  },
  "budget": {
    "work_charged": 120,
    "bytes_used": 2048,
    "tokens_used": 612,
    "tokenizer_id": "cl100k_base"
  },
  "guardrails": {
    "breaker_state": "CLOSED",
    "ttl_remaining_ms": 12400
  },
  "data": {},
  "cursor": "opaque-lease-bound-cursor"
}
```

#### D.3 反奖励黑客治理门禁（`keelc check --ci-governance`）
CI 裁决权与 Agent 提案权严格分离——Agent 可提交基线或豁免建议，生效须由独立授权人对具体 diff 执行 `--ack`（绑定原因、范围与有效期；本地工作流的 `--ack-all --reason` 不得作为 CI 豁免、性能放宽或生产租约凭据）：
- **`E1901`（基线防篡改）**：未经独立人工 `--ack`，禁止放宽 `keel.baseline.json`、`keel.bench.baseline.json`、`keel.perf-lock.json` 阈值。
- **`E1902`（反静默吞错）**：Stage-1 HIR 拦截在 `holding_shared_lock == true` 下违规静默恢复或丢弃 Trap 诊断上下文的实现。
- **`E1903`（反空心测试与少做工作）**：受保护 CI fixture 强制校验语义输出摘要、错误分布、取消投递结果与 `TestDomain.audit()`，封堵靠删断言或跳过计算伪造提速。
- **`E1904`（反公开契约棘轮回退）**：从公开函数移除 `@no_alloc` / `@no_suspend` / `@pure` 导致 `.bmeta` `effect_mask` 劣化时强制拦截并要求人工 `--ack`。

---

## 4. 模块挂钩清单与诚实分期路线图

### 4.1 编译器与运行时最小挂钩点

| 代码模块 | 最小增量改动 |
| :--- | :--- |
| `stage1/keelc_s1.keel`、`src/driver/driver.cpp` | 注册 `debug`、`bench`、`profile`、`obs` 子命令与 `--sim`/`--shrink`/`--track-alloc`/`--probe`/`--obs-anchors`/`--release-symbols`/`--verify-perf-lock` 标志；`stage1/bmeta.keel` Level-1 保持不变。 |
| `stage1/hir*.keel`、`stage1/sema_json.keel`、`stage1/evacuation.keel` | 输出稳定 `site_id`、`@sensitive` 字段分类掩码与显式边界清单；`evacuation.keel` 增加线程局部 `evacuate` 计数；落地 `E1901`–`E1904` 静态治理检查。 |
| `src/codegen/llvm_backend.cpp` | ① `-O2`/`-O3` 支持 `LineTablesOnly` + `inlinedAt` + 虚拟化路径剥离 sidecar，全函数维持 `nounwind`；② 导出 CoroSplit 帧大小至 `ObsManifest` 供 `--verify-perf-lock` 校验；③ 降级 Tier-2 `.bss` 冷门控 + `preserve_mostcc` 桩；④ `-O0` 支持单 CGU 影子 `--probe`。 |
| `src/runtime/rt_debug.c`、`keel_rt.c` | 保持 OS 信号 v2 落盘安全冻结；补齐 `fatal_trap` 扩展摘要自动落盘；`keelc` 链接 LLVM Symbolizer 开启内联展开。 |
| `src/runtime/rt_mem_*.c`、`rt_sched.c`、`rt_sim.h`、`rt_test.h` | 实体头原位维护 `(entity_id, generation, wait_kind, last_site_id, since_mono_ns)`；调度边界加入每 Tick `<= 64` 槽按需游标扫描；`rt_sim` 增加 `DecisionLog` 重放与 `ScheduleShrinker`；慢路径加入按需 `rt_alloc_tracker`。 |
| 新增 `src/runtime/rt_obs_stub.c` & 进程外 `obs_client` / `keel-obsd` | 进程内 `< 6 KiB` UDS 二进制安全桩（鉴权、32 指令无指针谓词验证、单调 `TTL`、预留 `BudgetLedger`、实例级 4 态熔断）；进程外共享编解码、符号化、因果拼装、Token 计费与 mTLS 代理。 |

### 4.2 三阶段落地路线图（锚定 `cc223b8` v0.2 vs v1.0）

| 阶段 | 前置依赖 | 核心交付物 | 强制验收门禁（Proof Obligations） |
| :--- | :--- | :--- | :--- |
| **Phase 0 · 立即起步** | 基于当前 `cc223b8` v0.2（不阻塞于全量 Typed HIR 或 24B `String` codegen） | 1. OS 信号 v2 安全落盘 + 受控 `fatal_trap` 自动落盘 + 离线 `keelc debug decode --json`<br>2. `--release-symbols=line-tables`（`PathVirtualizer` + 内联展开 + `NoUnwind`）<br>3. `std.testing` 封装 `TestDomain` 9 项审计、按需慢路径创建点跟踪、`rt_sim` 决定记录与 `ScheduleShrinker`<br>4. 逻辑计数型 `keelc bench --json`（显式报告 `counter_coverage`，诚实标注 C-string `ptr` 与 `Bytes` 句柄边界） | • 坏 CRC、缺失符号、错误 `build_id` 均有确定输出；故意损坏 `parent`/`cleanup_top` 触发 `SIGSEGV` 零二次段错误<br>• 50–150 包与 500 包典型 body-only `-O0` 增量保持 `< 1s`，跨 Worktree CAS 100% 命中<br>• 并发 Worktree 下固定 fixture 逻辑计数完全一致<br>• 缩减反例 100% 重放命中同一 `invariant_id` |
| **Phase 1 · 绑定 v1.0 P0/P1** | 端到端 Stage-1 Typed HIR/CFG + 24B `String`/`Bytes` codegen + 纯栈 `with`/`isolate` | 1. 退役 C++ `TirAnalyzer` 桥，由 Stage-1 + LLVM 统一生成 `ObsManifest`（覆盖泛型特化、内联、CoroSplit 恢复点与 `@sensitive` 掩码）<br>2. 本地 `-O0` 单 CGU 影子 `--probe` 与本地 Flight Recorder<br>3. `keelc profile --json` 回连 `lint --ai-hints`，交付四阶段 `keel.perf-lock.json` 与 `E1901`–`E1904` 治理 | • 优化内联、泛型特化与 stackless 恢复点通过 build-matched 金样例<br>• 专项验收消除遗留 `with(err)` `__alloc_state` 堆分配<br>• 构造“HIR 效果不变但 CoroSplit 帧变大”回归被 `--verify-perf-lock` 精准拦截<br>• 本地 `--probe` 验证 `.bmeta` 0 变化且全局 CAS 0 污染 |
| **Phase 2 · 绑定 v1.0 P2** | 生产运行时极限（自动 `TypeTraceInfo` + `systemstack` 包装 + 真实 `io_uring`） | 1. 首发原生 Linux 生产认证配置：`< 6 KiB` `rt_obs_stub` + 进程外 `keelc obs` / `keel-obsd`（UDS / mTLS）<br>2. 原位 `entity+gen` 头 + 每 Tick `<= 64` 槽按需游标扫描 + `ScopedSlot` 请求染色 Flight Recorder<br>3. 32 指令无指针谓词机、含拒付预留 `BudgetLedger` 与实例级 4 态熔断器，对 `stackful`/`stackless`/真实 `io_uring` 分别认证 | • 关闭态对比无观测构建：普通叶子函数机器码 0 字节变化，边界站点内联/尾调用/spill 与延迟通过回归基线<br>• 100,000 畸形计划 100% 被拒；PII 哨兵 0 字节入环且不可通过谓词命中率推断<br>• 10 万挂起协程 TSan 零竞争，挂起 1 小时 + 1 亿次切换死锁 100% 命中<br>• 关闭、最大合法租约、100% 过滤风暴、熔断四态饱和负载配对 P999 压测通过；强杀代理/挂起控制线程/换身份绕过冷却全通过 |

---

## 5. 坚决砍除清单（Cut List）

为守住 Keel 的低概念熵、系统级尾延迟与生产安全性，以下能力明确**不纳入核心交付**：

1. **生产环境 `ptrace` / SSH / GDB 停进程调试、全局 STW 快照与跨线程活栈回溯**；
2. **全量内存 Core Dump（`gcore`）与任意堆内存读取作为 Agent 接口**；
3. **线上动态探针中的指针解引用（`OP_SAFE_LOAD`）、原始 `String`/请求体切片、`@sensitive` 字段哈希/等值谓词与图灵完备/可循环字节码**；
4. **按 `pub` 盲目全函数自动插桩、内联/循环叶子函数织入、运行期 `.text` 自修改与黑盒 AOP 代理**；
5. **Arena 热路径常驻每对象分配回溯头（Per-Object Debug Header）**；
6. **内置交互式 TUI 单步调试器、自研像素级火焰图编辑器与内置监控大盘 UI**（外部可视化工具可自由消费同一份结构化输出）；
7. **将 PMU 或“全实例 `< 1 µs` 停采”设为无条件跨平台通用承诺**（所有尾延迟与停采 SLA 必须随硬件、负载包络与认证配置显式声明）。
