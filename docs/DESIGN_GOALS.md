# Keel（龙骨）设计总纲（Design Goals Manifesto）

> **本文档是 Keel 语言、编译器、运行时、标准库与工具链演进的最高设计总纲。**
> 一切语法新增、标准库接口评审、运行时优化、缓存/构建架构决策以及诊断规则设计，均须对照本总纲的四项核心目标进行取舍与验收。
>
> **v1.0 最终架构定稿**：本总纲在语言内核、内存/并发/错误模型、元编程与编译器底座上的最终收敛规范，详见 **[Keel v1.0 世界分级模态 `MemManager` 内核最终架构规范 (`docs/design/v1-modal-kernel.md`)](design/v1-modal-kernel.md)**（确立 R1–R7 七条黄金法则与精简砍除清单）。

---

## 一、四大核心设计目标

### 1. 无 GC（或可选单岛静默微 GC），消除高负载高吞吐后端的预期外性能抖动

- **确定性尾延迟优先**：高并发、高吞吐后端服务（网关、存储引擎、消息代理、微服务核心链路）不能承受全局 STW（Stop-The-World）暂停、写屏障吞吐损耗或隐式堆回收抖动。
- **世界分级模态 `MemManager` 内存治理模型**：默认坚持「栈上值语义 `let` + 世界分级模态 `MemManager` 孤岛（`MutIsland` / 请求级 `ArenaMgr` O(1) 整块复位、`FrozenIsland` O(1) 深度冻结共享、`SlotMap[Tag, T]` 复用池）」，配以 **0%-RC 24B German 布局 `String`/`Bytes`** 与纯 8B 受管引用 `ref mut T` / `ref frozen T` / `ref T`（无运行期代际检查、无隐式 `RefCell`），做到高频请求热路径零隐式堆分配、零 GC 扫描、P99 / P99.9 尾延迟稳定。
- **可选单岛静默微 GC（`LocalGcMgr`）严格边界化**：针对带环长驻对象图（如 AST、复杂工作流或会话缓存），提供显式选择的单岛 `LocalGcMgr`。其精确非移动标记-清除回收**仅允许在退出 `with_mut` 后的静态静默点触发**——从 `island.root` 精确遍历，零 LLVM 栈图、零写屏障、零安全点，与 `ArenaMgr` 共享 100% 相同的无开销 `NoUnwind` 机器码，绝不污染默认无 GC 热路径。

### 2. Go 级的便捷体验与亚秒级开发循环：好上手、编译快、极低随机 IO、异构多盘四区缓存与多 Git Worktree / OverlayFS 高复用

- **好上手、无心智过载**：保留 Go 式的直观语法、无染色结构化并发（无 `async/await` 生态分裂；`with_mut` 内原生允许协程 I/O 挂起）、开箱即用的生产标准库与统一工具链（`keelc build / run / test / fmt / doc / lint / tidy / check / cache / lsp`），日常业务代码无需手写 `<'a>` 生命周期参数或复杂借用注解。
- **极速 Debug 增量编译与精准 Early Cutoff**：大型多包工程（50–150+ 个包、数十万行代码）中，日常局部修改的 Debug 增量编译与链接壁钟耗时以 **亚秒级（`< 1s`）** 为目标红线。跨包严格实行 **`.bmeta`（仅含头部显式签名/布局/能力契约，守护 Early Cutoff）与 `.sema.json`（函数体推导分析与 Agent 遥测）物理分离**；泛型采用**定义点受检（`[T: Trait]`）+ Typed HIR 单态化 + 按特化键 CAS 复用**（告别运行期字典开销），叠加包内 CGU 分片并发 `-O0`、无 DWARF 展开的纯用户态清理链与按需快链达成。
- **极低随机磁盘 IO + 四区多盘自适应存储 + 多 Git Worktree / OverlayFS 零拷贝复用**（架构规范详见 **[RFC-0009 (`docs/rfcs/0009-multi-zone-low-io-storage.md`)](rfcs/0009-multi-zone-low-io-storage.md)** · Tracked by Issue #68）：
  - **四区目录路由 × 四种物理存储形态解耦**：面向编译目录、`$HOME`、本机内存盘/NVMe 与共享慢盘（NFS / SMB / OS 挂载 WebDAV / 机械盘 HDD）分离挂载的真实环境，将目录解耦为 **`workspace`（源码与交付区 · `virtual_ro_tree`）**、**`scratch`（瞬态锁与热暂存区 · `tmpfs` `loose_mmap`）**、**`hot_exec`（本机热池与 `@rpath` 动态库执行区 · `loose_mmap` + 只读 `immutable_pack`）** 与 **`cold_shared`（多客户端共享归档区 · `stream_bundle`）** 四区，支持 `statfs`/`rotational` 自动分流与按盘显式绑定，彻底告别重复堆积数 GB `target/` 目录与慢盘随机小文件风暴。
  - **Debug 源码盘纯只读与多客户端无锁安全**：编译期源码树零中间小文件写入（`lld` 在本机 `tmpfs` 完成随机重定位后仅以 `4 MiB` 顺序流或 CoW `reflink` 交付）；共享慢盘归档区严格实行**零跨机 `flock`、大颗粒顺序压缩封包、128 位随机临时名 + `fsync` 幂等发布与源码乐观双 `stat` 防撕裂读栅栏**。
  - **多 Git Worktree 与 OverlayFS 沙箱一等公民**：对外部依赖与工作区本地包全链路贯通**路径虚拟化**（`/keel-pkg/<name>@<ver>-<hash>/...` 与 `/keel-ws/<pkg>/...`），叠加 64B 页对齐只读单包 `immutable_pack`（`O_RDONLY + mmap(MAP_SHARED)` 共享宿主机内核物理页缓存、**0 Copy-Up**）、Git Index 免读桥接与 OverlayFS `upperdir` 差集直扫，确保开发者或 AI Agent 同时开启数十个 Git Worktree 或隔离沙箱并行开发、评审、构建时实现 **100% 跨实例零拷贝复用、零重复编译**。

### 3. 面向 AI 时代：以 AI Agent 为默认第一代码作者，契约自足与人工逐条确认闭环

- **面向 AI Agent 的局部自足设计**：假设代码主要由 AI Coding Agent 撰写、人类专家审查维护。语言与语法层面主动消除隐式 `Deref` 链、传染性 `<'a>` 生命周期、弱类型上下文注入与黑盒 AOP 切面织入；每个函数签名、效应约束、错误联合与资源释放点（`using` / `errdefer` / `evacuate` / `isolate`）均局部显式、可由编译器 100% 静态核验，大幅降低 Agent 推理上下文半径与幻觉率。
- **渐进式静态深度（Progressive Strictness via Annotations）**：
  - 开发者或 Agent 只需写出基本可运行代码即可快速原型验证；
  - 随着逐步补全声明式注解（如 `@pure`、`@no_alloc`、`@no_suspend`、`@effects_of`、`@unique`、`@view`、`@mgr_policy`、`@must_use`、`@deprecated`），编译器及 `keelc tidy` / `keelc lint` / `keelc inspect` 自动解锁更深一层的静态校验与优化提示——覆盖资源泄漏、隐式逃逸、大结构体值拷贝、跨作用域锁/挂起风险、模块边界违规、无效依赖与热点路径分配。
- **人工逐条确认闭环（Ack / Baseline / Suppress-with-Reason）**：
  - 对启发式提示、刻意为之的性能权衡或历史债，工具链不得只做"全关或刷屏报错"的二选一；
  - 支持开发者**逐条审阅并确认**具体告警是否安全（通过带理由的局部 `@allow(rule, reason: "...")` 或可追踪的 `keel.baseline.json` 基线清单），已确认项静默不再干扰，**新增退化项与未确认风险项即时凸显**。
- **一等 AI Agent 机器契约**：
  - 编译器与工具链基于 **Stage-1 Typed HIR** 单一语义真源，全面提供稳定、结构化、低噪声的 JSON 接口（`--emit-sema-json`、`--emit-bmeta`、`--emit-mgr-graph=json`、`--timings --format=json`、`lint --format=json`、`tidy --json`、`cache info --format=json`），向 AI Agent 直接暴露类型、模态归属、逃逸路径、内存池拓扑、分阶段编译耗时与可安全应用的精确字节偏移自动修复（`--fix`），让 AI Agent 能够**基于真实编译器事实**做精准性能优化、架构拆分与模块重构，而不是靠猜文本。
  - **面向 Agent 双向闭环的 UI 原语与跨端零爬取语义桥**（详见 **[RFC-0003](rfcs/0003-explicit-ui-model-and-agent-lints.md)**、**[RFC-0004](rfcs/0004-agent-first-ui-architecture.md)**、**[RFC-0008](rfcs/0008-split-view-backend-ssr-and-native-shell.md)** **[RFC-0010](rfcs/0010-agent-ui-behaviors-and-bridge.md)** 与 **[RFC-0011](rfcs/0011-native-first-all-platform-hosts-and-self-drawing.md)**）：在零新语法显式视图与 `SlotMap` $O(1)$ 键值窄扇出信号之上，提供正交无头行为状态机（`std.ui.behaviors`）供 Agent 零幻觉组装复杂控件，并在编译期向 `ViewHIR` / `.kview` 注入零 DOM 爬取的 `AgentSchema` 与联动 `@sensitive` 的双盲 `AgentPolicy`，以统一的 `snapshot` / `query` / `act` 三工具协议及按源撤销（`undo_source(.Agent)`）配合原生优先全平台宿主与 Canvas/Shader/GpuView 三级渐进自绘贯通 `SimWindow`、Tier 0（Web / macOS / Windows）与 Tier 1（Linux / Android / iOS）全平台。

### 4. 对库作者提供极大优化空间，对业务开发者压低犯错概率

- **高上限给库作者（Zero-Cost Headroom）**：
  - 在显式边界内开放完整的系统级控制力：局部 `unsafe`、`UnsafeCell[T]`、`@repr(.c)` / `@align(N)`、`sizeof[T]` / `alignof[T]` / `ptr_load[T]` / `ptr_store[T]`、容器与 `ArenaMgr` / `LocalGcMgr` 零堆绑定、零拷贝 `@view`、`io_uring` `@unique IoBuf` 所有权移交、可控 `comptime` 求值与源码级 `std.meta`（限定 `pub` 字段与显式 `comptime T`）结构化反射。
  - 库作者能够写出性能媲美 Rust / C 的连续内存容器、协议解析器、序列化器、网络驱动与加密库，且不依赖黑盒过程宏或运行期动态代理。
- **低犯错率给业务开发者（Pit of Success）**：
  - **写对最简单，写错编译不过**：默认安全整数溢出检查、零 `null`（`Option[T]`）、必须显式消费的对称 `Result[T, E]`、线性资源 `@unique` 与 `using` / `errdefer` 防忘关/防 double-free、严禁隐式逃逸出作用域孤岛的悬垂借用、类型安全的崩溃净洁隔离原语 `std.err.isolate`、粘滞电平触发取消与 `net.allow_egress` / `BudgetLedger` 单调收紧，以及 UTF-8 与二进制 `Bytes` 清晰语义边界。
  - **拒绝黑盒魔法（如隐式 Spring AOP）**：不提供隐式切点织入、运行期动态代理或篡改函数体的装饰器；横切关注点统一通过 **「`with (...)` 模态上下文 + Tier 3 `@annotation` 编译期外层路由包装 + `@effects_of` 显式高阶组合子（如 `try db.in_tx(|mut tx| ...)`）」** 三层透明范式表达，保证源码所见即控制流所得。

---

## 二、架构演进守则（落地铁律）

1. **单一权威前端/中端与 Typed HIR 优先（P0 底座）**：自举后的 **Stage-1（`stage1/`）** 是唯一持续演进的前端与中端。必须率先在 Stage-1 建立真正的 **Typed HIR 与语义控制流图（Semantic CFG）**（彻底退役字符串拼接式 KIR 改写与 C++ 词法扫描工具），再冻结 v0.2/v1.0 ABI 与落地 R1–R7 模态/借用/清理校验；所有语言特性、`comptime`、LSP、格式化、文档、Lint 与 AI 内省均统一消费 Stage-1 Typed HIR 语义事实；C++ Stage-0（`keelc-bootstrap`）冻结为只读源码自举种子。
2. **数据驱动优化**：任何构建提速或运行时重构必须先以 `--timings` 与跨语言基准（`benchmarks/cross_lang/`、`scripts/bench_incremental_monorepo.py`）量化瓶颈，再投入架构复杂度；避免过早引入脆弱的缓存或动态链接复杂性。
3. **验证即契约**：核心演进必须守住全量 CTest、三阶段字节一致自举固定点（`stage2 == stage3`）、Stage-1 一致性测试与 Release 零性能回退基线。
4. **文档诚实边界**：所有教程与 README 必须清晰区分 **v0.2 当前已实装可运行基线** 与 **v1.0 最终目标架构契约**（详见 [`docs/design/v1-modal-kernel.md`](design/v1-modal-kernel.md)），绝不将尚未进入编译器的 v1.0 约束伪装为当前已实装行为。
