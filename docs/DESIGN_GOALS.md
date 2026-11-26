# Keel（龙骨）设计总纲（Design Goals Manifesto）

> **本文档是 Keel 语言、编译器、运行时、标准库与工具链演进的最高设计总纲。**
> 一切语法新增、标准库接口评审、运行时优化、缓存/构建架构决策以及诊断规则设计，均须对照本总纲的四项核心目标进行取舍与验收。

---

## 一、四大核心设计目标

### 1. 无 GC（或可选 GC），消除高负载高吞吐后端的预期外性能抖动

- **确定性尾延迟优先**：高并发、高吞吐后端服务（网关、存储引擎、消息代理、微服务核心链路）不能承受不可控的 STW（Stop-The-World）暂停或隐式堆回收抖动。
- **分层内存治理模型**：默认坚持「栈上值语义 `let` + 分层 `MemManager`（请求级 `ArenaMgr` O(1) 整块复位 / `PoolMgr` / `GlobalSlabMgr`）」，做到高频请求热路径零隐式堆分配、零 GC 扫描、P99 / P99.9 尾延迟稳定。
- **可选托管策略严格边界化**：即便未来引入可选的局部/弱托管或可选 GC 策略，也必须是**显式选择、作用域严格隔离**的模块级能力，绝不得污染或拖慢默认无 GC 核心路径。

### 2. Go 级的便捷体验与亚秒级开发循环：好上手、编译快、低磁盘、全局缓存与多 Git Worktree 高复用

- **好上手、无心智过载**：保留 Go 式的直观语法、无染色结构化并发（无 `async/await` 生态分裂）、开箱即用的生产标准库与统一工具链（`keelc build / run / test / fmt / doc / lint / tidy / check / cache / lsp`），日常业务代码无需手写复杂的生命周期标注。
- **极速 Debug 增量编译**：大型多包工程（50–150 个包、数十万行代码）中，日常局部修改的 Debug 增量编译与链接壁钟耗时以 **亚秒级（`< 1s`）** 为目标红线，靠自举编译器 Release 化、跨包严格 `.bmeta` 隔离与符号级 Early Cutoff、包内 CGU 分片并发 `-O0` 与按需动态快链达成。
- **极低磁盘占用 + 全局内容寻址缓存 + 多 Git Worktree 极高复用**：
  - 采用「**用户级全局只读分桶 CAS（`~/.cache/keel`）+ 项目级 KB 级薄索引（`.keel-cache`）**」双层架构，彻底告别每个项目或每个分支重复堆积数 GB `target/` 目录的痛点。
  - **多 Git Worktree 场景一等公民**：对外部依赖与工作区本地包统一实施**路径虚拟化**（`/keel-pkg/<name>@<ver>-<hash>/...` 与 `/keel-ws/<pkg>/...`），叠加跨进程单飞锁（Singleflight `flock`），确保开发者或 AI Agent 同时开启多个 Git Worktree 并行开发、评审、构建时，相同依赖与未改动包/分片实现 **100% 跨 Worktree / 跨项目复用、零重复编译**。

### 3. 面向 AI 时代：注解驱动的渐进式 `tidy` / `lint` / `inspect` 与开发者逐条确认闭环

- **渐进式静态深度（Progressive Strictness via Annotations）**：
  - 开发者只需写出基本可运行代码即可快速原型验证；
  - 随着开发者或 AI Agent 逐步补全声明式注解（如 `@pure`、`@no_alloc`、`@no_suspend`、`@unique`、`@value`、`@view`、`@mgr_policy`、`@must_use`、`@deprecated`），编译器及 `keelc tidy` / `keelc lint` / `keelc inspect` 自动解锁更深一层的静态校验与优化提示——覆盖资源泄漏、隐式堆逃逸、大结构体值拷贝、跨作用域锁/挂起风险、模块边界违规、无效依赖与热点路径分配。
- **人工逐条确认闭环（Ack / Baseline / Suppress-with-Reason）**：
  - 对启发式提示、刻意为之的性能权衡或历史债，工具链不得只做"全关或刷屏报错"的二选一；
  - 支持开发者**逐条审阅并确认**具体告警是否安全（通过带理由的局部注解确认或可追踪的基线清单），已确认项静默不再干扰，**新增退化项与未确认风险项即时凸显**。
- **一等 AI Agent 机器契约**：
  - 编译器与工具链全面提供稳定、结构化、低噪声的 JSON 接口（`--emit-sema-json`、`--emit-bmeta`、`--emit-mgr-graph=json`、`--timings --format=json`、`lint --format=json`、`tidy --json`、`cache info --format=json`），向 AI Agent 直接暴露类型、引用、逃逸路径、内存池拓扑、分阶段编译耗时与可安全应用的精确字节偏移自动修复（`--fix`），让 AI Agent 能够**基于真实编译器事实**做精准性能优化、架构拆分与模块重构，而不是靠猜文本。

### 4. 对库作者提供极大优化空间，对业务开发者压低犯错概率

- **高上限给库作者（Zero-Cost Headroom）**：
  - 在显式边界内开放完整的系统级控制力：局部 `unsafe`、`@repr(.c)` / `@align(N)`、`sizeof[T]` / `alignof[T]` / `ptr_load[T]` / `ptr_store[T]`、容器与 `ArenaMgr` 零堆绑定、零拷贝视图、可控 `comptime` 求值与源码级 `std.meta` 结构化反射。
  - 库作者能够写出性能媲美 Rust / C 的连续内存容器、协议解析器、序列化器、网络驱动与加密库，且不依赖黑盒过程宏。
- **低犯错率给业务开发者（Pit of Success）**：
  - **写对最简单，写错编译不过**：默认安全整数溢出检查、零 `null`（`Option[T]`）、必须显式消费的对称 `Result[T, E]`、线性资源 `@unique` 防忘关/防误拷贝/防 double-free、严禁隐式逃逸出作用域 Arena 的悬垂闭包与借用、UTF-8 与二进制 `Bytes` 语义边界清晰不静默截断。
  - 将底层的指针、对齐与生命周期复杂度封装在标准库与基础设施库内部，让上层业务代码保持如 Go 般清爽，却拥有编译期兜底的工程可靠性。

---

## 二、架构演进守则（落地铁律）

1. **单一权威前端/中端**：自举后的 **Stage-1（`stage1/`）** 是唯一持续演进的前端与中端，所有语言特性、`comptime`、LSP、格式化、文档、Lint 与检查均统一消费 Stage-1 语义事实；C++ Stage-0（`keelc-bootstrap`）冻结为只读源码自举种子，不再重复实现新特性。
2. **数据驱动优化**：任何构建提速或运行时重构必须先以 `--timings` 与跨语言基准（`benchmarks/cross_lang/`、`scripts/bench_incremental_monorepo.py`）量化瓶颈，再投入架构复杂度；避免过早引入脆弱的缓存或动态链接复杂性。
3. **验证即契约**：核心演进必须守住全量 CTest、三阶段字节一致自举固定点（`stage2 == stage3`）、Stage-1 一致性测试与 Release 零性能回退基线。
