# 第 10 章：Effective Keel —— 地道编码惯用法与速查手册

借鉴 [Effective Go](https://go.dev/doc/effective_go) 的传统，直接把 Java、C++、Go 或 Rust 的习惯机械照搬到 Keel 里往往会写出别扭的代码。本章总结编写**清晰、低尾延迟、对人类与 AI Agent 都高度透明**的地道 Keel 代码准则。

## 10.1 命名、包划分与格式化

1. **命名风格一览**：
   - **包名与模块路径**：简短小写名词，不带复数噪声或下划线冗余（如 `package order.pricing`、`import std.net.http`）。
   - **类型、枚举变体与 Trait**：大驼峰 `PascalCase`（如 `OrderSnapshot`、`PayStatus.Authorized`、`MemManager`）。
   - **函数、方法、变量、字段与 `@annotation`**：全小写蛇形 `snake_case`（如 `apply_discount`、`@may_suspend`、`@context_value`）。
   - **编译期常量**：全大写蛇形 `SCREAMING_SNAKE_CASE`（如 `const MAX_HEADER_BYTES: usize = 65536`）。
2. **让 `keel fmt` 终结排版争论**：不要手动对齐等号或纠结跨行缩进，保存时运行 `keel fmt`，并在 CI 中启用 `keel fmt --check`。
3. **目录即包，克制可见性**：默认不加 `pub`；对承载业务不变量的 `pub struct`，保持内部字段私有并提供校验构造函数，纯 DTO 再把字段标为 `pub`。

## 10.2 三轨数据类型选型决策树

遇到一个新业务概念时，按以下三步在 5 秒内选定类型修饰：

1. **它只是用来传递、比较、缓存或做消息载荷的纯数据快照吗？**
   👉 毫不犹豫标 **`@value struct` / `@value enum`**（若存在递归子节点如 AST/规则树，子节点包一层 `Frozen[T]`）。你将免费获得按值自由传递、内联平铺存储、`Eq`/`Hash` 与无锁跨核 `Send + Share`。
2. **它只是在解析期临时切分一段内存缓冲、在当前函数调用链内用完即扔的零拷贝窗口吗？**
   👉 标 **`@view struct`**（多输入参数只借用其中之一返回时，在返回类型前加 `@borrow(buf)`）。零堆分配，且彻底免写 `<'a>`。
3. **它需要原地修改状态、包裹锁/通道，或者持有文件/网络连接等独占外部资源吗？**
   👉 用默认**普通 `struct`**（若持有外部系统资源，加上 `@must_use` 并实现幂等 `close(mut self)`）。短命对象直接 `let` 放栈上或 `new` 进请求 `ArenaMgr`；需跨请求进入全局缓存时实现 `@derive(copy_from)`。

## 10.3 高并发后端防尾延迟与防事故“十条军规”

1. **优先利用请求级 `ArenaMgr` 批量回收**：在 HTTP / RPC Handler 内尽管自然使用 `new`、`Vec` 和 `JsonValue`——它们全部挂在单请求 `ArenaMgr` 上，请求返回时 O(1) 整块清零，无惧 GC 抖动。
2. **绝不在持短锁期间挂起（No Suspend Under `MutexGuard`）**：`std.sync.Mutex[T]` 只保护纳秒级内存状态翻转；需要先查网络再改状态时，先在锁外完成 RPC，或显式选用协程锁 `CoMutex[T]`。
3. **外部系统句柄出场即配块首 `defer`**：拿到 `File`、`TcpStream`、`HttpResponse` 或 `DbTx` 的下一行，立刻写 `defer { res.close() catch |_| {} }` 或 `defer { tx.abort_if_uncommitted() catch |_| {} }`。
4. **对公网不可信输入永远使用有界 API**：读流用 `io.read_all_bounded(mut r, max_bytes: ...)`，预分配大数组用 `try_with_capacity` / `try_reserve`，JSON 解码限制 `max_bytes`。
5. **并发扇出首选 `task.scope` 而非手动拼 `Channel`**：2–5 路微服务聚合调用直接写 `task.scope(timeout: ...)`，免费获得父栈只读借用保活与单路报错即时异步 Fail-Fast 取消。
6. **脱离请求的后台任务必须走 `Supervisor.spawn_detached` 并处理背压**：显式处理 `SpawnErr.Overloaded`（降级或计入丢弃指标），切勿把请求变成无界内存队列。
7. **把横切只读环境放进 `context`，把写状态句柄留在显式参数**：`trace`、`deadline`、`AuthPrincipal` 走 `with (...)`；数据库事务 `mut tx: DbTx` 必须写在函数参数列表里，让写边界一目了然。
8. **库层返回精确错误联合，入口层才用 `AnyError`**：领域函数返回 `Result[Order, OrderErr | DbErr]` 让调用方可静态 `match` 恢复；HTTP Handler / CLI 顶层再用 `.ctx(...)` 收口排障链路。
9. **SQL 与日志统一用受控标签模板**：写 `sql"SELECT ... WHERE id = {id}"` 与 `log"settled id={id}"`，密钥字节一律包进 `SecretBytes`，让注入与脱敏漏写变成编译错误。
10. **核心状态机写一个 `test.sim` 用例抵过一百个脆弱 `sleep` 单测**：涉及重试、幂等扣款、主从同步或原子落盘的模块，直接放进 `test.sim` 注入分区与掉电重放。

## 10.4 面向 AI Coding 的协作技巧

当你与编码 Agent 共同开发 Keel 项目时，善用编译器同源语义内省命令替代“盲猜上下文”：

```bash
# 1. 让 Agent 直接读取某个符号的精确公共契约（借用模式、触碰的 context 槽位、@may_suspend、错误集合）
keel inspect symbol order.service.settle_order --format=json

# 2. 检查全仓跨 MemManager 对象持有拓扑图，确认长命缓存没有误持请求池引用
keel inspect mgr-graph --format=json

# 3. 零副作用导出完整构建 Step DAG、生成代码路径与包级系统能力（net/fs/ffi/unsafe）
keel inspect build-graph --format=json
keel inspect deps --capabilities --format=json
```

## 10.5 Go / Rust → Keel 速查对照表（Cheat Sheet）

| 常见需求 | Go 写法 | Rust 写法 | Keel 地道写法 |
| :---- | :---- | :---- | :---- |
| **函数签名** | `func add(a, b int64) int64` | `fn add(a: i64, b: i64) -> i64` | `fn add(a: i64, b: i64) i64` |
| **泛型参数** | `func id[T any](x T) T` | `fn id<T>(x: T) -> T` | `fn id[T](x: T) T` |
| **不可变 DTO** | 普通 `struct`（靠人工约定不改） | `#[derive(Clone, PartialEq, Eq, Hash)] struct` | `@value pub struct OrderDto { ... }` |
| **零拷贝解析视图** | `struct` 嵌 `[]byte`（易触发逃逸或共享底层数组被改） | `struct View<'a> { buf: &'a [u8] }` | `@view pub struct HeaderView { pub buf: []u8 }` |
| **可选值与回退** | 指针 `*T` + `if p == nil` | `Option<T>` + `.unwrap_or(...)` | `Option[T]` + `opt orelse default_val` |
| **可预期错误传播** | `v, err := f(); if err != nil { return nil, err }` | `let v = f()?;`（异构错误需 `From`） | `let v = try f()`（原生 `Result[T, E1 \| E2]` 自动拓宽） |
| **可变参数传递** | 传指针 `update(&user)` | `update(&mut user)` | `update(mut user)`（声明与调用双向 `mut`） |
| **作用域资源释放** | `defer f.Close()`（函数退出才跑） | 隐式 `Drop`（异步清理难、Arena 销毁慢） | 块级 `defer { f.close() catch \|_\| {} }`（出 `{}` 即跑） |
| **透传请求超时/追踪** | 全链路首参 `ctx context.Context` | 手动传参或 `tracing::Instrument` | `with (deadline: 200.ms, trace: ...) { ... }` |
| **并发扇出等待** | `errgroup.WithContext(ctx)` | `tokio::try_join!(...)` | `try task.scope(timeout: 200.ms) \|s\| { ... }` |
| **防注入 SQL 查询** | `db.QueryContext(ctx, "SELECT ... $1", id)` | `sqlx::query_as!("...", id)`（需编译期连库或宏） | `try tx.query_as[Row](sql"SELECT ... WHERE id = {id}")` |
