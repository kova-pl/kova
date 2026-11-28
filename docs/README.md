# Keel 编程语言官方文档中心（v0.1.0 基线 · v1.0 架构定稿）

> **[必读：Keel（龙骨）设计总纲 (`docs/DESIGN_GOALS.md`)](DESIGN_GOALS.md)** · **[Keel v1.0 最终架构规范 (`docs/design/v1-modal-kernel.md`)](design/v1-modal-kernel.md)** · **[Stage-0 退役与自举版本规范 (`docs/design/stage0-retirement.md`)](design/stage0-retirement.md)** — 确立 Keel 以 **AI Agent 为默认第一代码作者** 的演进方向与四项最高原则：无 GC（或可选单岛静默微 GC `LocalGcMgr`）低尾延迟、Go 级体验 + 亚秒级 Debug + 全局缓存多 Worktree 复用、基于 Stage-1 Typed HIR 的渐进式注解诊断与逐条确认闭环、库作者高优化上限与业务开发者低犯错概率。

欢迎来到 **Keel（龙骨）** 官方中文文档。Keel 是一门面向**高并发、多租户服务端与云原生基础设施**以及 **AI 协同编程（AI Coding）** 设计的现代静态编译型系统编程语言——追求如 [Go](https://go.dev/doc/) 一般直观的无染色开发体验与开箱即用标准库，同时具备如 [Rust](https://doc.rust-lang.org/) 一般可在编译期验证的内存、借用、错误与资源安全边界，并通过**世界分级模态 `MemManager` 孤岛**消除全局追踪式 GC 尾延迟毛刺。

本目录参照 [Go Documentation](https://go.dev/doc/) 与 [The Rust Bookshelf](https://doc.rust-lang.org/) 的组织方式，提供从入门教程、专题深潜、工程惯用法到底层编译器规范的完整文档矩阵。

> **版本与自举发布边界提示**：当前 `release/v0.1.0` 分支对应 **v0.1.0 自举引导基线**（内置确定性 KIR 引导种子 `bootstrap/stage1_seed.kir` 与无 Stage-0 前端引导模式 `-DKEEL_BOOTSTRAP_FROM_SEED=ON`）。后续演进严格遵循自举版本铁律（详见 [`design/stage0-retirement.md`](design/stage0-retirement.md) 第 2 节）：**凡涉及自举编译链的破坏性更新（需刷新引导种子或破坏 KIR/自举契约），必须发布新的中版本（`0.x.0`）；无破坏性自举更新则发布小版本（`0.x.z`）**。**v1.0 世界分级模态内核（R1–R7 七条黄金法则）** 已在 [`design/v1-modal-kernel.md`](design/v1-modal-kernel.md) 锁定为最终目标架构。
> **网页版阅读提示**：交互式网页文档已独立发布在仓库的 `gh-pages` 分支（适配 GitHub Pages），提供左侧目录树、全文即时搜索、明/暗/护眼主题切换以及分栏对照的“实例学 Keel”浏览体验。

## 一、从哪里开始阅读？

| 学习路径 | 适合读者 | 对标经典文档 | 入口链接 |
| :---- | :---- | :---- | :---- |
| **5 分钟快速上手** | 首次接触 Keel，想立即编译运行第一个原生程序与多文件工程 | [Tutorial: Get started with Go](https://go.dev/doc/tutorial/getting-started) | [第 1 章：快速上手与工具链导览](guide/01-getting-started.md) |
| **v1.0 最终架构全景（核心设计）** | 想一次看清世界分级模态 `MemManager`、R1–R7 铁律、砍除清单与 Spring AOP 替代范式 | — | [v1.0 世界分级模态内核最终规范](design/v1-modal-kernel.md) |
| **自举引导、去 C++ 路线与发版规则** | 参与编译器开发，了解 KIR 中枢架构、种子提取/滚动刷新与 `0.x.0` / `0.x.z` 发版铁律 | — | [Stage-0 退役与自举版本规范](design/stage0-retirement.md) |
| **Keel 编程语言指南（The Book）** | 系统掌握语法、复合类型、模态 `MemManager` 内存模型、错误处理、泛型与无染色并发 | [The Rust Programming Language](https://doc.rust-lang.org/book/) | [阅读第 1–9 章完整指南](#二keel-编程语言指南目录guide) |
| **隐式 `context` 与自定义 `Manager` 专题** | 深入理解 `DomainSlot` / `ScopedSlot`、`Key[T]`、`OwnerGuard` 与三合一 `Manager` 扩展契约 | — | [隐式 `context`](guide/06-context.md) · [自定义 `Manager`](guide/07-custom-managers.md) |
| **Effective Keel 最佳实践** | 已有 Go / Rust / C++ / Java Spring 经验，希望写出地道、低尾延迟的 Keel 代码 | [Effective Go](https://go.dev/doc/effective_go) | [第 10 章：Effective Keel 与迁移速查](guide/10-effective-keel.md) |

## 二、《Keel 编程语言指南》目录（`guide/`）

1. **[第 1 章：快速上手与工具链导览](guide/01-getting-started.md)**
   语言定位与核心取舍、零动态依赖编译器 `keelc` 构建、`Hello, Keel!`、多文件包工程、`keel.mod` 清单与统一 CLI 命令速览。
2. **[第 2 章：基础语法、标量类型与控制流](guide/02-basics-and-control-flow.md)**
   自动语句终结（ASI）与 `keel fmt`、`let` / `let mut` / `const`、安全整数算术（全模式溢出 `trap` 与 `.checked_*` / `.wrapping_*` / `.saturating_*`）、0%-RC 24B German `String` / `Bytes` 与 `f"..."` 插值、三层显式转换（`as` / `From` / `TryFrom`）、块表达式、LIFO `defer`、`errdefer` 与移动撤防 `using`。
3. **[第 3 章：复合类型、模态引用、代数枚举与模式匹配](guide/03-compound-types-and-patterns.md)**
   默认纯值 `struct`（`let` 深层不可变 / `let mut` 独占可变）与 `..base` 展开更新、`@unique` 线性资源、`@view struct` 纯栈零拷贝视图与 `@borrow` 返回规则、三点模态引用格（`ref mut T` / `ref frozen T` / `ref T`）、`SlotMap` 8B 代际句柄、定长数组 `[N]T`、代数枚举 `enum`（拷贝析出匹配）、零 `null` 的 `Option[T]` / `orelse` 与穷尽 `match`。
4. **[第 4 章：可变值语义（MVS）与世界分级模态 `MemManager` 内存模型](guide/04-memory-mvs-and-managers.md)**
   “栈上皆 `let`，堆上皆归 `MemManager` 孤岛”核心铁律、R1–R5 封装激活 `m.with_mut` / `m.with_ref` 与静默关闭、三点引用格与单活跃 `LocalMut`、0%-RC 24B `String`/`Bytes` 与显式 `evacuate`、纯 8B 受管引用（移除运行期 64KB 代际检查与 `RefCell`）、`ArenaMgr` / `FrozenIsland` / 静默期可选单岛微 GC `LocalGcMgr`、`SlotMap[Tag, T]` 复用池、`using` / `errdefer` 与双轨 OOM `try_*`。
5. **[第 5 章：对称错误处理与分层故障隔离](guide/05-error-handling-and-faults.md)**
   对称 `Result[T, E]`、无序幂等错误联合 `E1 | E2`、`try` 自动拓宽、不可降级的消费硬规则、`catch` 与双层穷尽 `match`、`@error` 与分离式冷 Slab 零 RC `AnyError` / `.ctx(...)`、强类型 `TrapKind`、`ErrorManager.decide`、崩溃净洁单任务隔离 `std.err.isolate` 与纤程级 `cleanup_top` 用户态清理。
6. **[第 6 章：Trait 多态、泛型、闭包与受控 comptime](guide/06-traits-generics-and-comptime.md)**
   Trait 孤儿规则、默认可挂起与 `@no_suspend` / `@effects_of(f)` 高阶效应多态、`dyn Trait` / `own dyn Trait` 16B 胖指针、定义点受检泛型 `[T: Trait]` + Typed HIR 单态化 + CAS 复用、`std.ops` 封闭运算符重载、三档闭包 `fn` / `fn mut` / `fn move` 与逃逸衰减能力 `AttenuationCap`、MVS 迭代器 + 有栈协程通道（替代 `gen fn`）、大一统 `@annotation` + `std.meta`（`pub` 字段限定）编译期反射，以及替代 Spring AOP 的三层透明声明式模式。
7. **[第 7 章：隐式 Context 依赖注入与无染色结构化并发](guide/07-concurrency-and-context.md)**
   统一 `DomainSlot`（只读固定基础设施）与 `ScopedSlot`（词法遮蔽 / 单调收紧 `deadline`、`fs`、`net.allow_egress` 与原子分层 `BudgetLedger`）、强类型 `Key[T]`、池化有栈协程、`context.task` 与 `CurrentCarrier` / `Waker` 解耦、`task.scope` 父岛 `TempRo` 借用 + 子岛 `ArenaIsland.adopt(move child)`、粘滞电平触发取消与 `with_cancel_shield`、`io_uring` `@unique IoBuf` DMA 安全接管、载体无关 `std.sync` 四大通道与 `select`。
8. **[第 8 章：开箱即用标准库与生产级微服务实战](guide/08-stdlib-and-backend-walkthrough.md)**
   `std.io` 零逃逸流与 `TransferErr`、`std.fs` 防穿越 `OsDir` 与 `AtomicFile`、`std.encoding.json` 零反射 `mark`/`rewind` 与三态 `Patch[T]`、`std.net.http` + `HttpMgr` + `Router`、`std.sql` 零堆防注入 `sql"..."` 与显式事务 `DbTx`、`std.crypto` `SecretBytes`、`std.obs` 零装箱 `log"..."` 与内建 `Span` 守卫、端到端 HTTP 订单网关实战。
9. **[第 9 章：确定性测试、DST 仿真、同语言构建与 C FFI](guide/09-testing-dst-build-and-ffi.md)**
   `keel test` 与 `TestDomain` 零泄漏审计、`ManualClock`、`fuzz` / `bench`、对标 [FoundationDB](https://apple.github.io/foundationdb/engineering.html) 与 [TigerBeetle VOPR](https://github.com/tigerbeetle/tigerbeetle/blob/main/docs/internals/vopr.md) 的 `test.sim` 多节点确定性仿真、同构清单 `keel.mod` / `MinVer` / 包级 `capabilities` 权限审计、同语言 `build.keel` 构建图、`extern "c"` FFI 与局部 `unsafe`。
10. **[第 10 章：Effective Keel —— 地道编码惯用法与速查手册](guide/10-effective-keel.md)**
    命名与格式化规范、内存孤岛与类型选型决策树、多源借用与 `evacuate` / `SlotMap` 惯用法、服务端防尾延迟十条军规、AI Coding（`.bmeta` 契约 vs `.sema.json` 遥测）工作流，以及 Go / Rust / Java Spring 开发者速查对照表。

### 专题深潜（与 `gh-pages` 网页版第 6–7 章同步）

- **[隐式 `context` 与作用域依赖注入](guide/06-context.md)**
  `DomainSlot` vs `ScopedSlot` 统一槽位模型、`BudgetLedger` 原子分层预算、`net.allow_egress` 出口收窄、逃逸闭包 `AttenuationCap`、`Key[T]` 与多槽位同块绑定、`.bmeta` 头部契约 vs `.sema.json` 遥测分离及工程红线。
- **[统一 `Manager` 架构与自定义 Mem / Task / Error 管理器](guide/07-custom-managers.md)**
  **含当前已实装可运行演示与 v1.0 最终目标契约对照**：`OwnerGuard` 栈守卫与 16B 栈帧证据记录、`with (mgr)` 多 Trait 静态展开、`MemManager`（`ArenaMgr` / `QuotaArenaMgr` / `LocalGcMgr` / `SlotMap`）+ `std.alloc`、`TaskManager`（`BoundedTaskMgr`）、`ErrorManager`（`ServiceErrMgr` / `decide` + `std.err.isolate`）与三合一 `HttpMgr`。

## 三、核心特性一图速览

| 工程痛点 | Go 的做法 | Rust 的做法 | Keel 的融合解法（v1.0 目标架构） |
| :---- | :---- | :---- | :---- |
| **内存与尾延迟** | 全局并发追踪式 GC，高吞吐下易有尾延迟抖动与内存放大 | 编译期所有权 + `<'a>` 生命周期标注，跨结构心智负担重 | **世界分级模态 `MemManager` 孤岛**：栈值 `let` 零分配、`ArenaMgr` O(1) 复位、`FrozenIsland` O(1) 共享、可选单岛静默微 GC `LocalGcMgr`、0%-RC 24B `String`，全程免 `<'a>` |
| **异步与并发** | 无染色 Goroutine，但默认缺少父子作用域收敛，易泄漏协程 | 无栈 `async/await` 函数染色，Trait 与同步生态分裂 | **有栈协程 + 强制结构化作用域**：无 `async` 染色（`with_mut` 内原生可挂起）、`task.scope` 父岛只读 + 子岛 `adopt`、粘滞电平取消 + `io_uring` `@unique IoBuf` |
| **上下文与横切关注点** | 全调用链手写首参 `ctx context.Context`，`WithValue(any, any)` 无类型 | 手动传参或依赖线程局部宏，跨任务传播繁琐 | **内建双层 `DomainSlot`/`ScopedSlot`**：免首参、单调收紧（`deadline`/`budget`/`net.allow_egress`），配合 `@annotation` 路由包装与 `@effects_of` 显式组合子彻底替代黑盒 Spring AOP |
| **错误处理与容错** | 多返回值 `if err != nil` 样板繁琐，`panic`/`recover` 易遗留脏状态 | `Result<T, E>` + `?`，`UnwindSafe` 复杂，跨模块错误转换繁琐 | **对称 `Result[T, E1 \| E2]` + 崩溃净洁 `isolate`**：原生错误联合 + 冷 Slab 零 RC `AnyError` + `ErrorManager.decide` + `std.err.isolate` 静态防半写脏态 |
| **元编程与增量构建** | 依赖外部 `go generate` CLI 代码生成器 | 词法 `proc-macro` 动态库 + 黑盒 `build.rs` 构建脚本 | **类型化 `@annotation` + 受控 `comptime` / `std.meta`（`pub` 字段限定）**；`.bmeta` 头部契约守住 `< 1s` Early Cutoff，同语言 `build.keel` Step DAG |

## 四、编译器与架构参考规范（Reference Specs）

如果你正在参与 `keelc` 编译器、运行时或构建工具开发，请优先查阅 **v1.0 最终架构定稿**、**自举与去 C++ 规范**及底层参考规范：

- **[Keel v1.0 世界分级模态 `MemManager` 内核最终架构规范（权威定稿）](design/v1-modal-kernel.md)**
- **[Stage-0 C++ 退役、自举引导与编译器去 C++ 演进规范（含 `0.x.0` / `0.x.z` 发版铁律）](design/stage0-retirement.md)**
- [Keel 四层协程与连接内存架构规范](design/coro-memory-tiers.md)
- [Keel 跨语言与 500 包增量构建实测基准](../benchmarks/cross_lang/results.md)
- [Keel v0.1 冻结文法规范（EBNF 与前端解析契约）](keel_v0.1_grammar.md)
- [Keel 语言架构与工程设计规范（含 v1.0 收敛修订）](keel_v0.1_language_spec.md)
- [Keel 标准库架构与模块全景设计规范（含 v1.0 收敛修订）](keel_v0.1_stdlib_spec.md)
- [Keel 构建系统与包管理器架构设计规范](keel_v0.1_build_spec.md)
- [Keel 编译期注解体系与编译器提示生效机制深度规范](keel_v0.1_annotations_spec.md)
- [Keel 编译器 ABI、内部调用约定与离线故障符号化规范](keel_v0.1_compiler_abi_spec.md)
- [Keel 编译器包内增量与并行语义查询引擎规范](keel_v0.1_compiler_query_spec.md)
- **[Keel 架构演进提案目录（RFC-0001 ~ RFC-0002：WASM 后端与确定性分块；RFC-0003 ~ RFC-0005：双端 UI 远期规划储备）](rfcs/README.md)**
