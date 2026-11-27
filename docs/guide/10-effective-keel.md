# 第 10 章：Effective Keel —— 地道编码惯用法与速查手册

借鉴 [Effective Go](https://go.dev/doc/effective_go) 的传统，直接把 Java、C++、Go 或 Rust 的习惯机械照搬到 Keel 里往往会写出别扭的代码。本章总结编写**清晰、低尾延迟、对人类与 AI Agent 都高度透明**的地道 Keel 代码准则。

## 10.1 命名、包划分与格式化

1. **命名风格一览**：
   - **包名与模块路径**：简短小写名词，不带复数噪声或下划线冗余（如 `package order.pricing`、`import std.net.http`）。
   - **类型、枚举变体与 Trait**：大驼峰 `PascalCase`（如 `OrderSnapshot`、`PayStatus.Authorized`、`MemManager`）。
   - **函数、方法、变量、字段与 `@annotation`**：全小写蛇形 `snake_case`（如 `apply_discount`、`@no_suspend`、`@pure`）。
   - **编译期常量**：全大写蛇形 `SCREAMING_SNAKE_CASE`（如 `const MAX_HEADER_BYTES: usize = 65536`）。
2. **让 `keel fmt` 终结排版争论**：不要手动对齐等号或纠结跨行缩进，保存时运行 `keel fmt`，并在 CI 中启用 `keel fmt --check`。
3. **目录即包，克制可见性**：默认不加 `pub`；对承载业务不变量的 `pub struct`，保持内部字段私有并提供校验构造函数，纯 DTO 再把字段标为 `pub`。

## 10.2 数据类型与内存孤岛选型决策树（v1.0 对齐）

遇到一个新业务概念或内存生命周期需求时，按以下四步在 10 秒内做出最地道的选择：

1. **它只是用来传递、比较、缓存或做消息载荷的纯数据快照吗？**
   👉 使用普通 **`struct` / `enum`**（默认纯值语义，字段自动推导 `Copy` / `Send + Share` / `ModeCrossing`）。
2. **它只是在解析期临时切分一段内存缓冲、在当前函数调用链内用完即扔的零拷贝窗口吗？**
   👉 标 **`@view struct`**（多输入参数只借用其中之一返回时，在返回类型前加 `@borrow(buf)`）。零堆分配，且彻底免写 `<'a>`。
3. **它需要构建图/树/AST 或持有请求内动态对象，还是需要高频单独增删复用的槽位池？**
   - **批量请求 / 树 / 只读配置快照**：放进 **`ArenaIsland`（`ArenaMgr`）** 用纯 8B `ref mut` / `ref` 链接，退出 `with_mut` 后 O(1) 整块复位或 O(1) `freeze` 为多线程无锁共享的 `FrozenIsland`；把含长 `String`/`Vec` 的结果 DTO 带出临时孤岛时，显式调用 **`scratch.evacuate(dto)`**。
   - **复杂带环长驻对象图**：选用可选单岛静默微 GC **`LocalGcMgr`**（静默期从 `island.root` 精确清扫，零写屏障、零全局 STW）。
   - **连接池、缓存槽位、LRU 双向链表等高频单对象复用池**：使用 **`SlotMap[Tag, T]` + 8 字节 `Handle[Tag]`**，`Tag` 杜绝跨表错用下标。
4. **它持有文件、网络连接、事务或 `io_uring` 内核缓冲区等独占外部资源吗？**
   👉 标 **`@unique`** 并实现幂等 `close(mut self)`，在调用点首选 **`using`**（移动撤防线性槽位）或 **`errdefer`** / **`defer`**。

## 10.3 高并发后端防尾延迟与防事故“十条军规”

1. **优先利用请求级 `ArenaMgr` / `ArenaIsland` 批量回收**：在 HTTP / RPC Handler 内自然使用 `new`、0%-RC 24B `String`、`Vec` 和 `JsonValue`——请求结束 O(1) 整块清零，彻底告别 GC 尾延迟毛刺；跨临时池带出 DTO 时显式写 `scratch.evacuate(dto)`。
2. **绝不在持短锁期间挂起（No Suspend Under `MutexGuard`）**：`std.sync.Mutex[T]` 仅用于 `@no_suspend` 纳秒级内存临界区；需要跨网络 I/O 持锁时显式选用协程锁 `CoMutex[T]`。
3. **外部资源出场即配 `using` / `errdefer` / `defer`**：拿到 `File`、`TcpStream`、`HttpResponse` 立即绑定 `using`（若成功路径要 `move` 返回自动撤防，半路出错自动释放）；数据库事务与多步初始化用 `errdefer` 精确回滚，取消态刷盘显式包进 `with_cancel_shield`。
4. **对公网不可信输入永远使用有界 API 与 `std.err.isolate` 边界**：读流用 `io.read_all_bounded(mut r, max_bytes: ...)`，预分配用 `try_with_capacity` / `try_reserve`；服务入口用崩溃净洁的 `std.err.isolate` 拦截 `TrapKind.QuotaExceeded`（映射 413/429）与内部缺陷（映射 500）。
5. **并发扇出首选 `task.scope` 与子岛 `adopt`**：2–5 路微服务聚合调用直接写 `task.scope(timeout: ...)`，免费获得父岛 `TempRo` 零拷贝只读、子任务私有孤岛零锁分配、`ArenaIsland.adopt(move child)` O(chunks) 归并以及粘滞电平 Fail-Fast 取消。
6. **脱离请求的后台任务必须走 `Supervisor.spawn_detached` 并处理背压**：显式处理 `SpawnErr.Overloaded`，且依赖逃逸闭包 `AttenuationCap` 守住权限收窄边界。
7. **用三层透明模式替代 Java Spring AOP**：只读环境（`trace`/`deadline`/`net.allow_egress`/`Key[T]`）进 `with (...)`；路由/鉴权/限流用 Tier 3 `@annotation` 供 `comptime` 路由器合成外层包装；**事务与缓存边界一律用显式高阶组合子**（`try db.in_tx(|mut tx| ...)`、`try cache.get_or_load(...)`），绝不写黑盒切面或把 `DbTx` 塞进 `context`。
8. **库层返回精确错误联合，入口层才用冷 Slab `AnyError`**：领域函数返回 `Result[Order, OrderErr | DbErr]` 让调用方可静态 `match` 恢复；HTTP Handler / CLI 顶层再用 0%-RC `AnyError` + `.ctx(...)` 安全跨 `ArenaMgr` 边界收口。
9. **SQL、日志与内核 DMA 走强类型护栏**：写 `sql"SELECT ... WHERE id = {id}"` 与 `log"settled id={id}"`，密钥包进 `SecretBytes`；Linux `io_uring` 异步 I/O 严格 `move` 移交 `@unique IoBuf`，杜绝取消期 DMA 悬垂写。
10. **核心状态机写一个 `test.sim` 用例抵过一百个脆弱 `sleep` 单测**：涉及重试、幂等扣款、主从同步或原子落盘的模块，直接放进 `test.sim` 注入分区与掉电重放。

## 10.4 面向 AI Coding Agent 的协作技巧

Keel 将 **AI Coding Agent 视为默认第一代码作者**。依托 Stage-1 Typed HIR 单一语义真源以及 **`.bmeta`（纯头部契约，保障 Early Cutoff）与 `.sema.json`（函数体推导分析）物理分离**架构，善用结构化内省命令替代“盲猜上下文”：

```bash
# 1. 让 Agent 读取符号的精确公共契约与 .sema.json 分析事实（借用模式、触碰的 context 槽位、@no_suspend、错误集合）
keelc inspect symbol order.service.settle_order --format=json
keelc inspect ai-context --json src/main.keel

# 2. 检查全仓跨 MemManager 孤岛持有拓扑图与渐进式 lint 逐条确认基线
keelc inspect mgr-graph --format=json
keelc lint --ai-hints src/main.keel
keelc lint --ack src/main.keel

# 3. 零副作用导出完整构建 Step DAG、生成代码路径与包级系统能力（net/fs/ffi/unsafe）
keelc inspect build-graph --format=json
keelc inspect deps --capabilities --format=json
```

## 10.5 Go / Rust / Java Spring → Keel 速查对照表（Cheat Sheet）

| 常见需求 | Go 写法 | Rust 写法 | Java Spring 写法 | Keel 地道写法（v1.0） |
| :---- | :---- | :---- | :---- | :---- |
| **函数签名与泛型** | `func id[T any](x T) T` | `fn id<T>(x: T) -> T` | `<T> T id(T x)` | `fn id[T](x: T) -> T`（定义点受检单态化 + CAS） |
| **不可变 DTO** | 普通 `struct`（靠约定） | `#[derive(Clone, Eq)] struct` | `record OrderDto(...)` | `pub struct OrderDto { ... }`（默认纯值） |
| **零拷贝解析视图** | 嵌 `[]byte`（易逃逸/改写） | `struct View<'a> { buf: &'a [u8] }` | `ByteBuffer` 切片 | `@view pub struct HeaderView { pub buf: []u8 }` |
| **带环图 / 复用对象池** | 指针 + 全局 GC 扫全堆 | `slotmap` / `Rc<RefCell<T>>` | 对象引用 + 全局 GC | `SlotMap[Tag, T]` + `Handle[Tag]` 或单岛静默 `LocalGcMgr` |
| **可预期错误传播** | `if err != nil { return err }` | `f()?`（异构需手写 `From`） | `throws` / 运行期异常 | `try f()`（原生 `Result[T, E1 \| E2]` 自动拓宽） |
| **故障隔离与微重启** | `defer recover()`（易留脏态） | `catch_unwind`（`UnwindSafe`） | `try/catch (Throwable)` | `std.err.isolate(\|\| ...)`（静态防外层 `mut` 污染） |
| **作用域资源清理** | 函数级 `defer`（循环堆积） | 隐式 `Drop`（异步清理难） | `try-with-resources` | 块级 `using`（移动撤防）+ `errdefer` + `defer` |
| **透传请求上下文** | 首参 `ctx context.Context` | 手动传参 / `task_local!` | `ThreadLocal` / MDC | `with (deadline: 200.ms, trace: ..., AUTH_KEY: ...) { ... }` |
| **声明式路由与权限** | 中间件手动包 Handler | `axum` Router + Extractor | `@PostMapping` + `@PreAuthorize`（代理） | `@post("/orders") @auth(.write)` + `comptime` 外层路由包装 |
| **数据库事务边界** | `tx, _ := db.Begin()` | `tx = pool.begin().await?` | `@Transactional`（隐式 AOP 代理） | `try db.in_tx(\|mut tx\| ...)`（`@effects_of` 显式组合子） |
| **并发扇出等待** | `errgroup.WithContext(ctx)` | `tokio::try_join!(...)` | `StructuredTaskScope` | `try task.scope(timeout: 200.ms) \|s\| { ... }` |
| **防注入 SQL 查询** | `db.Query("... $1", id)` | `sqlx::query_as!`（宏/连库） | `@Query` / JPA JPQL | `try tx.query_as[Row](sql"SELECT ... WHERE id = {id}")` |
