# 第 8 章：开箱即用标准库与生产级微服务实战

Keel 标准库（`std.*`）采用对标 [Go 标准库](https://pkg.go.dev/std) 的**“高覆盖度、开箱即用（Batteries-Included）”**哲学——**无需引入任何第三方框架**，仅凭 `std.*` 即可构建具备 HTTP/1.1 + HTTP/2、TLS 1.3、零反射 JSON、防注入 SQL 事务连接池、现代密码学与 OpenTelemetry 可观测性的生产级网关或核心交易服务，且全栈原生兼容第 9 章的 `test.sim` 确定性故障仿真。

> **v0.2 已实装 39 包、23,399 LOC 标准库全景**（通过 **354/354 Stage-1 门禁 + 5/5 自举固定点验证**）：
> - **基础与测试**：`std.testing`、`std.rand`、`std.uuid`（v4/v7 + ULID）、`std.regex`（线性时间 Thompson NFA）、`std.url`、`std.signal`、`std.process`、`std.cli.CliApp`（子命令解析）
> - **内存、I/O 与错误处理**：`std.alloc`（`Allocator` / `FixedBufferAllocator` / `SystemAllocator` / `FaultInjectAllocator`）、可组合 `std.io`（`Reader` / `Writer` / `BufReader` / `BufWriter`）、`std.err.AnyError`、`std.obs`（绑定 Logger/Span）、`std.json`（格式化与路径查询）
> - **并发、集合、韧性与网络**：`std.sync`（`Mutex[T]` / `SingleFlight` / `Watch` / `Oneshot` / `WaitGroup` / `Once`）、`std.collections`（`Deque` / `PriorityQueue` / `SlotMap` / `BoundedVec` / `HashSet`）、`std.resilience.RetryPolicy`、`std.http`（SSE / WebSocket / `HttpTestClient`）

## 8.1 流式 I/O（`std.io`）与能力化文件系统（`std.fs`）

### 零逃逸流契约与半写进度 `TransferErr`

- `Reader` / `Writer` 直接借用调用方栈切片 `[]mut u8` / `[]u8`，MVS 静态保证缓冲区**绝不保守堆逃逸**；正常流结束返回 `Ok(0)`（而非易被误判为异常的 `io.EOF` 错误）。
- **拒绝无上限内存炸弹**：标准库故意不提供裸 `read_all(r)`，强制使用显式带上限的 `std.io.read_all_bounded(mut r, max_bytes: 4.mb)`（超限立即返回 `IoErr.LimitExceeded`）。
- **精确半写进度**：`read_exact` / `write_all` 中途遇断连或超时取消时，返回 `TransferErr { transferred: usize, cause: IoErr | CancelErr }`，通用连接池 `ConnPool[C]` 据此自动将帧边界不明的连接标记为 `Tainted` 物理销毁。

### `context.fs` 单调收窄与 `AtomicFile`

`std.fs` 通过 `context.fs` 暴露对象安全的 `Fs` Trait（四套同构后端：基于 `openat2(RESOLVE_BENEATH)` 硬件级防 `..` 目录穿越的 `OsDir`、单测默认 `MemFs`、编译期内嵌静态资源的 `EmbedFs`、以及模拟掉电脏页丢失的 `SimFs`）：

```keel
pub fn save_config_atomically(sub_dir: Dir, content: Bytes) -> Result[void, IoErr] {
    // 单调收窄：将子树内的文件系统视野严格限制在 sub_dir 目录内！
    with (fs: sub_dir) {
        let mut af = try AtomicFile.create("routes.json")
        // 若中途失败早退，abort_if_uncommitted 自动清理临时文件；若已 commit 则幂等无操作
        defer { af.abort_if_uncommitted() catch |_| {} }

        try af.write_all(content.as_slice())
        // commit 内部严格执行：sync_data -> close -> rename -> 父目录 sync_dir，掉电零半写损坏！
        try af.commit()
        return Ok(void)
    }
}
```

## 8.2 零动态反射 JSON（`std.encoding.json`）与三态 `Patch[T]`

Keel 的 `std.encoding.json` 基于 `std.meta` 编译期反射生成编解码逻辑，同时摒弃了通用 Visitor 中间树，带来三项生产级特性：

1. **强类型 `@json(...)` 注解**：如 `@json(rename_all: .camel_case, tag: "type")`，编译期静态拦截 `tag` 字段重名与拼写错误；默认拒绝重复键（防 JSON 走私）并限制最大嵌套深度 64 层。
2. **`mark`/`rewind` 零缓冲两遍扫描**：解析带内嵌标签枚举 `@json(tag: "kind")` 时只记录输入切片偏移前瞻定位标签，无需在堆上构造中间 DOM 缓冲，大整数 `i128` 与金融 `Decimal` 零精度损失。
3. **内置 `Patch[T]` 解决 REST `PATCH` 痛点**：清晰区分字段未传（`.Absent`）、显式置空（`.Null`）与更新为新值（`.Value(v)`）：

```keel
@json(rename_all: .camel_case, strict_unknown_fields: true)
pub struct UpdateProfileReq {
    pub display_name: Patch[String] = .Absent,
    pub bio: Patch[String] = .Absent,
}
```

## 8.3 全栈网络、TLS 1.3 与旗舰 HTTP 套件（`std.net.http`）

- **纯值网络地址与全双工拆分**：`IpAddr`、`AddrPort`、`IpPrefix` 均为 16–24 字节 纯值 `struct`（零堆分配、可做 `Map` 键）；`TcpStream` 提供栈借用双工拆分 `let (mut r, mut w) = stream.split()`，配合 `task.scope` 并发读写零借用冲突。
- **零 C 动态库依赖安全传输**：内置纯 Keel 异步可取消 DNS（支持 Happy Eyeballs 双栈拨号）与纯 Keel TLS 1.3 状态机；底层密码学算子与 X.509 校验静态内嵌经 FIPS 140-3 认证的 **AWS-LC** 与 **BLAKE3**，并提供自动防日志泄漏且释放时清零物理内存的 `SecretBytes`。
- **`HttpMgr` 一体化请求护航**：`HttpServer` 严禁全局可变 `DefaultServeMux`，接入每笔请求时自动挂载独立请求级 `ArenaMgr`（如 256KB 软预算）、`HandlerTimeout` 截止时刻、W3C `traceparent` 追踪 Span 以及单请求 `trap` 熔断器。

## 8.4 安全 SQL 连接池、显式事务 `DbTx` 与零装箱可观测性（`std.sql` & `std.obs`）

- **零堆防注入 `sql"..."`**：`tx.exec` 与 `tx.query_as` 仅接受由 `sql"..."` 标签模板生成的栈借用 `@view struct SqlTemplate`——运行时动态拼接的 `String` 在编译期直接拒绝传入！驱动层自动按 PostgreSQL (`$1`) / MySQL (`?`) / SQLite (`?1`) 重写占位符并缓存预编译语句。
- **污染连接自动逐出（`Tainted` Eviction）**：若查询或 `defer` 回滚中途遭遇超时取消导致底层 TCP 流帧边界不明，`std.sql.Pool` 自动将该连接标为 `Tainted` 物理关闭销毁，绝不放回空闲池串台下一笔业务请求。
- **`std.obs` 原生三合一**：`with (trace: context.trace.span(...))` 属于编译器内建作用域守卫（出块无论正常返回、`try` 还是 `trap` 均自动插桩 `span.end`）；`log"..."` 在日志级别未开启时零求值、零装箱短路，自动携带当前 `trace_id`/`span_id`，并对 `SecretBytes` 强制输出 `[REDACTED]`。

## 8.5 综合实战案例：零第三方依赖构建生产级 HTTP 订单网关

下面的设计示例展示了路由、请求校验、并发查询与事务回滚如何配合。其中的路由和数据库连接池接口依赖标准库设计稿。

```keel
package gateway.orders

import std.uuid.Uuid
import std.net.http.{HttpServer, Router, HttpRequest, HttpResponse, Status}
import std.sql.{Pool, DbTx}
import std.obs.metrics.{Registry, Counter, Histogram}

@json(rename_all: .snake_case, strict_unknown_fields: true)
pub struct CreateOrderReq {
    pub sku_id: String,
    pub qty: u32,
    pub coupon: Option[String] = None,
}

@json(rename_all: .snake_case)
pub struct CreateOrderResp {
    pub order_id: Uuid,
    pub paid_cents: i64,
    pub trace_id: String,
}

pub struct OrderService {
    db: Pool,
    orders_created: Counter,
    checkout_ms: Histogram,
}

struct OrderPricing {
    unit_price: i64,
    discount: i64,
}

impl OrderService {

    pub fn handle_create(self, req: HttpRequest) -> Result[HttpResponse, HttpErr] {
        // 1. 内建 Span 作用域守卫：离开该 with 块时编译器自动闭合 Span 记录耗时与异常
        with (trace: context.trace.span("orders.create", method: "POST")) {
            let t0 = context.clock.monotonic_now()
            defer {
                self.checkout_ms.observe_ms((context.clock.monotonic_now() - t0).as_f64_ms())
            }

            // 2. 有界请求体解码（分配于当前请求专属 ArenaMgr，超 64KB 自动拦截）
            let body = req.decode_json[CreateOrderReq](max_bytes: 64.kb) catch |err| {
                return Ok(HttpResponse.json_err(Status.BadRequest, err.to_str()))
            }
            if body.qty == 0 {
                return Ok(HttpResponse.json_err(Status.BadRequest, "qty must be > 0"))
            }

            // 3. 单调时间有序 UUIDv7（绑定 context.clock 与 context.rng）
            let order_id = Uuid.new_v7()

            // 4. 200ms 超时结构化并发扇出：任一 RPC 报错立即异步取消另一分支
            let pricing = try task.scope(timeout: 200.ms) |s| {
                let p = s.spawn(|| self.fetch_sku_price(body.sku_id))
                let d = s.spawn(|| self.eval_coupon(body.coupon))
                OrderPricing { unit_price: try p.join(), discount: try d.join() }
            }
            let paid_cents = (pricing.unit_price * i64.from(body.qty)).saturating_sub(pricing.discount)

            // 5. 显式数据库事务 + 块级幂等 defer 回滚保护（异常断连自动 Tainted 逐出）
            let mut tx = try self.db.begin_tx()
            defer { tx.abort_if_uncommitted() catch |_| {} }

            try tx.exec(
                sql"INSERT INTO orders (id, sku, qty, cents) VALUES ({order_id}, {body.sku_id}, {body.qty}, {paid_cents})"
            )
            try tx.commit()

            self.orders_created.inc(1)
            context.trace.info(log"order settled order_id={order_id} cents={paid_cents}")

            return Ok(HttpResponse.json(Status.Created, CreateOrderResp {
                order_id: order_id,
                paid_cents: paid_cents,
                trace_id: context.trace.trace_id_hex(),
            }))
        }
    }

    fn fetch_sku_price(self, sku: String) -> Result[i64, HttpErr] { return Ok(99_00) }

    fn eval_coupon(self, code: Option[String]) -> Result[i64, HttpErr] {
        let _c = code orelse { return Ok(0) }
        return Ok(10_00)
    }
}

@domain_entry
pub fn main() -> Result[void, ExitErr] {
    let root_mem = GlobalSlabMgr.create(budget: 2.gb)
    let root_sup = Supervisor.create(max_tasks: 65536)

    // 进程运行域根装配：退出时自动按严格逆序排空协程、刷写追踪并释放连接与内存池
    with (mem: root_mem, task: root_sup, err: root_sup) {
        let mut metrics = Registry.create()
        let svc: ref OrderService = new OrderService {
            db: try Pool.connect(driver: pg_driver(), dsn: "postgres://localhost/shop", max_conns: 64),
            orders_created: metrics.counter("orders_created_total"),
            checkout_ms: metrics.histogram("order_checkout_duration_ms"),
        }

        let mut router = Router.create()
        router.post("/v1/orders", |req| svc.handle_create(req))
        router.get("/metrics", metrics.openmetrics_handler())

        // 一行起服：默认挂载每请求 256KB ArenaMgr、10s 读头超时与 SIGTERM 优雅排空
        try HttpServer.serve(":8080", router)
        return Ok(void)
    }
}
```
