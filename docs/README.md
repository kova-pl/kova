# Keel 编程语言官方文档中心（v0.2）

> **[必读：Keel（龙骨）设计总纲 (`docs/DESIGN_GOALS.md`)](DESIGN_GOALS.md)** — 确立 Keel 演进的四项最高原则：无 GC（或可选 GC）低尾延迟、Go 级体验 + 亚秒级 Debug + 全局缓存多 Worktree 复用、面向 AI 时代的渐进式注解诊断与逐条确认闭环、库作者高优化上限与业务开发者低犯错概率。

欢迎来到 **Keel（龙骨）** 官方中文文档。Keel 是一门面向**高并发、多租户服务端与云原生基础设施**以及 **AI 协同编程（AI Coding）** 设计的现代静态编译型编程语言——追求如 [Go](https://go.dev/doc/) 一般直观的无染色开发体验与开箱即用标准库，同时具备如 [Rust](https://doc.rust-lang.org/) 一般可在编译期验证的内存、借用、错误与资源安全边界，并通过分层 `MemManager` 消除追踪式 GC 尾延迟毛刺。

本目录参照 [Go Documentation](https://go.dev/doc/) 与 [The Rust Bookshelf](https://doc.rust-lang.org/) 的组织方式，提供从入门教程、专题深潜、工程惯用法到底层编译器规范的完整文档矩阵。

> **网页版阅读提示**：交互式网页文档已独立发布在仓库的 `gh-pages` 分支（适配 GitHub Pages），提供左侧目录树、全文即时搜索、明/暗/护眼主题切换以及分栏对照的“实例学 Keel”浏览体验。

## 一、从哪里开始阅读？

| 学习路径 | 适合读者 | 对标经典文档 | 入口链接 |
| :---- | :---- | :---- | :---- |
| **5 分钟快速上手** | 首次接触 Keel，想立即编译运行第一个原生程序与多文件工程 | [Tutorial: Get started with Go](https://go.dev/doc/tutorial/getting-started) | [第 1 章：快速上手与工具链导览](guide/01-getting-started.md) |
| **Keel 编程语言指南（The Book）** | 系统掌握语法、三轨类型、MVS + Manager 内存模型、错误处理、泛型与无染色并发 | [The Rust Programming Language](https://doc.rust-lang.org/book/) | [阅读第 1–9 章完整指南](#二keel-编程语言指南目录guide) |
| **隐式 `context` 与自定义 `Manager` 专题** | 深入理解 13 槽位 `ContextFrame`、`Key[T]`、`OwnerGuard` 与三合一 `Manager` 扩展契约 | — | [隐式 `context`](guide/06-context.md) · [自定义 `Manager`](guide/07-custom-managers.md) |
| **Effective Keel 最佳实践** | 已有 Go / Rust / C++ / Java 经验，希望写出地道、低尾延迟的 Keel 代码 | [Effective Go](https://go.dev/doc/effective_go) | [第 10 章：Effective Keel 与迁移速查](guide/10-effective-keel.md) |

## 二、《Keel 编程语言指南》目录（`guide/`）

1. **[第 1 章：快速上手与工具链导览](guide/01-getting-started.md)**
   语言定位与核心取舍、零动态依赖编译器 `keelc` 构建、`Hello, Keel!`、多文件包工程、`keel.mod` 清单与统一 CLI 命令速览。
2. **[第 2 章：基础语法、标量类型与控制流](guide/02-basics-and-control-flow.md)**
   自动语句终结（ASI）与 `keel fmt`、`let` / `let mut` / `const`、安全整数算术（全模式溢出 `trap` 与 `.checked_*` / `.wrapping_*` / `.saturating_*`）、UTF-8 `String` / `Bytes` 与 `f"..."` 插值、三层显式转换（`as` / `From` / `TryFrom`）、块表达式与 LIFO `defer`。
3. **[第 3 章：三轨复合类型、代数枚举与模式匹配](guide/03-compound-types-and-patterns.md)**
   `@value struct` 深层不可变值与 `..base` 展开更新、普通可变 `struct` 与默认私有字段守卫、`@view struct` 纯栈零拷贝视图与 `@borrow` 返回规则、`Frozen[T]` 递归不可变树、定长数组 `[N]T`、代数枚举 `enum`、零 `null` 的 `Option[T]` / `orelse` 与穷尽 `match`。
4. **[第 4 章：可变值语义（MVS）与统一 Manager 内存模型](guide/04-memory-mvs-and-managers.md)**
   “栈上皆 `let`，堆上皆归 `mgr`”核心铁律、三种参数访问契约（只读借用 / `mut` 独占可变借用 / `move` 转移与重赋值复活）、`new T` 目标驱动原位接管、8 字节受管引用与读写借用守卫、`ArenaMgr` / `PoolMgr` / `GlobalSlabMgr`、跨池 `CopyFrom`、`mgr-graph` 与 `@mgr_policy` 生命周期门禁、双轨 OOM `try_*`。
5. **[第 5 章：对称错误处理与分层故障隔离](guide/05-error-handling-and-faults.md)**
   对称 `Result[T, E]`、无序幂等错误联合 `E1 | E2`、`try` 自动拓宽、不可降级的消费硬规则、`catch` 与双层穷尽 `match`、`@error` 与 `AnyError` / `.ctx(...)` 跨请求池安全存储、受控 `trap` 与 `ErrorManager` 锁中毒隔离。
6. **[第 6 章：Trait 多态、泛型、闭包与受控 comptime](guide/06-traits-generics-and-comptime.md)**
   Trait 孤儿规则、默认非挂起极性与 `@may_suspend`、`dyn Trait` / `own dyn Trait` 16B 胖指针、共享泛型与常量泛型 `[T, const N: usize]`、`std.ops` 封闭运算符重载、三档闭包 `fn` / `fn mut` / `fn move` 与静态逃逸托管、无染色生成器 `gen fn` / `yield`、大一统 `@annotation` 与 `std.meta` 编译期反射派生。
7. **[第 7 章：隐式 Context 依赖注入与无染色结构化并发](guide/07-concurrency-and-context.md)**
   双层 `ContextFrame`（`DomainScope` 锁定基础设施 vs `TaskScope` 单调收紧 `deadline` / `budget` / `fs`）、强类型 `Key[T]`、池化有栈协程、`context.task` 与 `CurrentCarrier` / `Waker` 解耦、`task.scope` 即时 Fail-Fast、`CancelState` / `.shielded` / `CancelSource`、`Supervisor` 后台接管、载体无关 `std.sync` 四大通道与 `select`。
8. **[第 8 章：开箱即用标准库与生产级微服务实战](guide/08-stdlib-and-backend-walkthrough.md)**
   `std.io` 零逃逸流与 `TransferErr`、`std.fs` 防穿越 `OsDir` 与 `AtomicFile`、`std.encoding.json` 零反射 `mark`/`rewind` 与三态 `Patch[T]`、`std.net.http` + `HttpMgr` + `Router`、`std.sql` 零堆防注入 `sql"..."` 与显式事务 `DbTx`、`std.crypto` `SecretBytes`、`std.obs` 零装箱 `log"..."` 与内建 `Span` 守卫、端到端 HTTP 订单网关实战。
9. **[第 9 章：确定性测试、DST 仿真、同语言构建与 C FFI](guide/09-testing-dst-build-and-ffi.md)**
   `keel test` 与 `TestDomain` 零泄漏审计、`ManualClock`、`fuzz` / `bench`、对标 [FoundationDB](https://apple.github.io/foundationdb/engineering.html) 与 [TigerBeetle VOPR](https://github.com/tigerbeetle/tigerbeetle/blob/main/docs/internals/vopr.md) 的 `test.sim` 多节点确定性仿真、同构清单 `keel.mod` / `MinVer` / 包级 `capabilities` 权限审计、同语言 `build.keel` 构建图、`extern "c"` FFI 与局部 `unsafe`。
10. **[第 10 章：Effective Keel —— 地道编码惯用法与速查手册](guide/10-effective-keel.md)**
    命名与格式化规范、三轨结构体选型决策树、多源借用与跨池复制惯用法、服务端防尾延迟十条军规、AI Coding 契约自省工作流，以及 Go / Rust 开发者速查对照表。

### 专题深潜（与 `gh-pages` 网页版第 6–7 章同步）

- **[隐式 `context` 与作用域依赖注入](guide/06-context.md)**
  完整 13 槽位双层 `ContextFrame` 清单、`DomainScope` 域级锁定（`@domain_entry`）与 `TaskScope` 单调收紧、`Key[T]` 与多槽位同块绑定、`.bmeta` 语义摘要与 `@pure` 隔离、闭包按调用点传递规则及工程红线。
- **[统一 `Manager` 架构与自定义 Mem / Task / Error 管理器](guide/07-custom-managers.md)**
  `OwnerGuard` 栈守卫与跨协程 `move`、`with (mgr)` 多 Trait 静态展开、`MemManager` + `std.alloc`（`QuotaArenaMgr`）、`TaskManager` + `CurrentCarrier`/`Waker`（`BoundedTaskMgr`）、`ErrorManager` + `on_err`/`on_trap`（`ServiceErrMgr`）、三合一 `HttpMgr` 以及诚实的 v0.2 实现与规范演进对照表。

## 三、核心特性一图速览

| 工程痛点 | Go 的做法 | Rust 的做法 | Keel 的融合解法 |
| :---- | :---- | :---- | :---- |
| **内存与尾延迟** | 并发追踪式 GC，高吞吐下易有尾延迟抖动与内存放大 | 编译期所有权 + `<'a>` 生命周期标注，跨结构心智负担重 | **MVS + 分层 `MemManager`**：栈值 `let` 零分配，请求级 `ArenaMgr` O(1) 整块复位，免写 `<'a>` |
| **异步与并发** | 无染色 Goroutine，但默认缺少父子作用域收敛，易泄漏协程 | 无栈 `async/await` 函数染色，Trait 与同步生态分裂 | **有栈协程 + 强制结构化作用域**：无 `async` 染色，`task.scope` 默认即时 Fail-Fast，联动 `CancelState` |
| **上下文传递** | 全调用链手写首参 `ctx context.Context`，`WithValue(any, any)` 无类型 | 手动传参或依赖线程局部宏，跨任务传播繁琐 | **语言内建只读双层 `context`**：免手写首参，`Key[T]` 强类型槽位，真实依赖记入 `.bmeta` |
| **错误处理** | 多返回值 `if err != nil` 样板繁琐，易漏检错误 | `Result<T, E>` + `?`，跨模块异构错误需手写 `From` 或过程宏 | **对称 `Result[T, E1 \| E2]`**：原生无序幂等错误联合 + `try`/`?` 自动子集拓宽 + 未消费硬报错 |
| **元编程与构建** | 依赖外部 `go generate` CLI 代码生成器 | 词法 `proc-macro` 动态库 + 黑盒 `build.rs` 构建脚本 | **类型化 `@annotation` + 受控 `comptime` / `std.meta`**；构建采用受限求值域内的同语言 `build.keel` Step DAG |

## 四、编译器与架构参考规范（Reference Specs）

如果你正在参与 `keelc` 编译器、运行时或构建工具开发，请查阅底层冻结设计规范与实测基准：

- [Keel 跨语言与 50 包增量构建实测基准](../benchmarks/cross_lang/results.md)
- [Keel v0.1 冻结文法规范（EBNF 与前端解析契约）](keel_v0.1_grammar.md)
- [Keel 语言架构与工程设计规范（v0.1 草案）](keel_v0.1_language_spec.md)
- [Keel 标准库架构与模块全景设计规范（v0.1 草案）](keel_v0.1_stdlib_spec.md)
- [Keel 构建系统与包管理器架构设计规范（v0.1 草案）](keel_v0.1_build_spec.md)
- [Keel 编译期注解体系与编译器提示生效机制深度规范（v0.1 草案）](keel_v0.1_annotations_spec.md)
- [Keel v0.1 编译器 ABI、内部调用约定与离线故障符号化规范（草案）](keel_v0.1_compiler_abi_spec.md)
- [Keel v0.1 编译器包内增量与并行语义查询引擎规范（草案）](keel_v0.1_compiler_query_spec.md)
