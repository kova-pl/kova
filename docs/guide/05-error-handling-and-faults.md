# 第 5 章：对称错误处理与分层故障隔离

服务端系统的稳定性取决于它如何区分两类截然不同的异常：**可预期的业务/环境失败**（如库存不足、网络超时、唯一键冲突）与**非预期的程序缺陷或局部超限**（如数组下标越界、除零、单请求内存配额打满）。

Keel 不引入 Java/C++ 式的隐式异常栈展开（`throw/catch`），也摒弃了 Go 的多返回值零值陷阱与破坏 LL(1) 前瞻的 `E!T` 前缀糖，确立了**“业务内部显式代数 `Result[T, E]` + 边界 `ErrorManager` 受控 `trap` 隔离”**的双层故障模型。

## 5.1 对称 `Result[T, E]` 与无序幂等错误联合 `E1 | E2`

在 Rust 中，当一个上层业务函数同时调用订单库（返回 `OrderErr`）、数据库驱动（返回 `DbErr`）和缓存客户端（返回 `RedisErr`）时，开发者往往需要手写一个大包装枚举和一堆 `impl From<...> for MyBigErr`（或引入 `thiserror` 过程宏）。

Keel 原生支持**无序幂等结构化错误联合**：

- `Result[T, A | B]`、`Result[T, B | A]` 与 `Result[T, A | A]` 在类型系统中规范化为**完全相同的类型身份**。
- 当函数内对返回 `Result[Order, DbErr]` 的调用使用 `try` 时，只要外层函数返回类型的错误集合包含 `DbErr`（如 `Result[Receipt, OrderErr | DbErr | RedisErr]`），编译器就会**零堆分配、零样板代码自动完成错误子集拓宽**！

```keel
package checkout.flow

pub enum OrderErr {
    Expired,
    InsufficientBalance(i64, i64),
}

pub enum DbErr {
    Timeout,
    Deadlock,
}

pub fn load_balance(uid: u64) -> Result[i64, DbErr] {
    if uid == 0 {
        return Err(DbErr.Timeout)
    }
    return Ok(500_00)
}

// 无需手写包装枚举或 From 转换：直接声明 OrderErr | DbErr 联合！
pub fn charge_user(uid: u64, price: i64, expired: bool) -> Result[i64, OrderErr | DbErr] {
    if expired {
        return Err(OrderErr.Expired)
    }
    // `try` 自动将 DbErr 无损拓宽进 OrderErr | DbErr，失败时按逆序跑完当前块 defer 后立即返回
    let bal = try load_balance(uid)
    if bal < price {
        return Err(OrderErr.InsufficientBalance(price, bal))
    }
    return Ok(bal - price)
}
```

## 5.2 不可降级的错误消费硬规则与 `catch`

在生产事故复盘中，“忘记检查某次写库或扣款的错误返回值”是高频根因。因此 Keel 将 **未消费 `Result[T, E]` 确立为不可用 `@allow` 压制的编译器硬错误**：

```keel
pub fn strict_consumption_demo() -> void {
    // charge_user(1, 100, false)          // ❌ 编译硬错误：未消费 Result[i64, OrderErr | DbErr]
    // let _ = charge_user(1, 100, false)  // ❌ 编译硬错误：禁止用普通 `let _` 静默吞掉 Result！

    // ✅ 合法方式 1：用 `catch |err| { ... }` 恢复默认值、转换错误或早退
    let remaining = charge_user(1, 100, false) catch |err| {
        println("扣款失败，进入降级分支")
        0
    }
    assert_eq(remaining, 499_00)

    // ✅ 合法方式 2：对确实允许最佳努力（Best-Effort）失败的操作，显式书写 `catch |_| {}`
    // （若成功端带载荷 T，写 `let _ = best_effort_op() catch |_| {}`）
    emit_audit_ping() catch |_| {}
}
```

> 编译器与 `keel fix` 还遵守一条面向 AI Coding 的纪律：**自动修复工具严禁为了消除“未处理 Result”报错而替用户自动插入 `catch |_| {}` 吞错代码**。

## 5.3 错误联合的双层穷尽 `match` 与变体消歧

捕获到 `OrderErr | DbErr` 后，`match` 支持**按具体错误类型分派**与**按枚举变体直接匹配**两种优雅写法：

```keel
pub fn map_error_to_http_status(err: OrderErr | DbErr) -> u16 {
    // 写法 A：按成员错误类型分支提取（适合把整类底层错误交给子处理函数）
    return match err {
        OrderErr(ord_err) => match ord_err {
            .Expired => 410,
            .InsufficientBalance(_, _) => 402,
        },
        DbErr(.Timeout) => 504,
        DbErr(.Deadlock) => 503,
    }
}
```

如果联合内的两个枚举恰好都有同名变体 `.Timeout`（例如 `RpcErr.Timeout | DbErr.Timeout`），写无前缀 `.Timeout` 会被编译器静态拦截，强制写成 `RpcErr.Timeout` 与 `DbErr.Timeout` 消除歧义。

### 选择性错误联合消解（`catch match`）与零隐式流上下文策略

当底层调用返回 `Result[T, OrderErr | DbErr | CacheErr]`，而中间层只想就地消化其中一类错误（如 `CacheErr` 降级默认值，或将 `DbErr` 转换为领域错误 `PaymentErr`），其余错误继续沿当前函数签名冒泡时，可使用 **`catch match`**——编译器会在编译期对已覆盖成员执行**错误联合集合相减（Error-Union Subtraction）**，对剩余未覆盖分支自动按 `try` 规则拓宽并执行 `errdefer` / `defer`：

```keel
import std.resilience.{RESILIENCE_POLICY, ResiliencePolicy, execute_with_policy}

// 1. 子集消解：CacheErr 被局部完整消费，OrderErr | DbErr 自动向函数返回类型拓宽冒泡
pub fn load_feed(uid: u64) -> Result[i64, OrderErr | DbErr] {
    let base = query_feed_with_cache(uid) catch match {
        CacheErr(.Miss) => 0,
        CacheErr(.Offline) => 0,
    }
    return Ok(base + 1)
}

// 2. 机制与策略分离（零隐式控制流）：with 仅传递只读 ResiliencePolicy 数据，调用点显式组合
pub fn payment_checkout(uid: u64) -> Result[i64, OrderErr | PaymentErr] {
    return with (RESILIENCE_POLICY: ResiliencePolicy.fail_fast()) {
        let tier = fetch_tier_with_policy(uid) catch match {
            DbErr(.Timeout) => { return Err(PaymentErr.ServiceUnavailable) },
            DbErr(_) => { return Err(PaymentErr.RetryableConflict) },
        }
        Ok(tier)
    }
}
```

## 5.4 应用边界错误链：`@error`、零 RC 冷 Slab `AnyError` 与 `.ctx(...)`

- **库层精确，入口层收口**：底层库与领域模块始终返回精确的代数错误联合（零堆分配、可静态穷尽匹配）；而在 CLI `main`、HTTP Handler 顶层或后台任务入口，可收口至标准库 `AnyError`（对标 Rust `thiserror` + `anyhow` 的黄金分工，但无需过程宏）。
- **冷路径零成本上下文附加 `.ctx(...)`**：正常成功路径零开销，仅在返回 `Err` 的冷路径通过惰性闭包附加业务排障线索。
- **跨请求 `ArenaMgr` 零悬垂且 0% RC（v1.0 R3）**：`AnyError` 与 `.ctx(...)` 链不再依赖原子引用计数（ARC），而是采用**分离式、不可变、移动专用（Move-Only）的冷 Slab 数据包**——天然满足 `ModeCrossing`，静态禁止嵌入 `ArenaMgr` 结构体或持有孤岛引用。因此即使单次请求的局部 `ArenaMgr` 在出块时已被 O(1) 销毁，`try` 向上冒泡的 `AnyError` 诊断链依然零拷贝、零 RC、100% 安全可读！

```keel
@error("库存服务节点 {node} 响应超时（耗时 {cost_ms}ms）")
pub struct InventoryTimeoutErr {
    pub node: String,
    pub cost_ms: u32,
}

pub fn load_tenant_config(tenant_id: u64) -> Result[Bytes, AnyError] {
    let path = f"configs/tenant_{tenant_id}.json"
    let raw = std.fs.read_bounded(path, max_bytes: 256.kb)
        .ctx(|| f"读取租户配置失败 (tenant_id={tenant_id}, path={path})")
    return Ok(try raw)
}
```

## 5.5 受控 `trap`、`ErrorManager.decide` 与崩溃净洁 `std.err.isolate`（v1.0 R6–R7）

当发生切片越界、整数溢出、除零或单租户 `ArenaMgr` 超出内存预算时，程序进入非预期的受控 **`trap`** 通道。v1.0 正式**砍除 `ErrorManager.on_err`**（可预期业务错误统一由 `Result[T, E]` 显式处理），将故障隔离收敛为干净、数学安全的四步协议：

1. **强类型 `TrapKind` 与 `[8]usize` PC 快照**：运行时无堆分配构造 `TrapInfo`，明确区分外部边界限额 **`TrapKind.QuotaExceeded`**（HTTP 网关可优雅映射 `413` / `429`）与内部逻辑缺陷（`BoundsCheck` / `Overflow` / `DivByZero` / `PoisonedLock` / `ExplicitPanic`，映射 `500`），并采集定长 `[8]usize` PC 快照供离线 DWARF 5 符号化。
2. **纤程级 `cleanup_top` 用户态清理（替代 `siglongjmp`）**：运行时沿当前纤程的侵入式栈清理链 `cleanup_top` 按 LIFO 逆序完整执行所有 `defer` / `errdefer` / `using` 与 `TaskScope.join()`（此阶段允许记录诊断、关闭或将半写连接标为 `Tainted` 作废，不发射 LLVM DWARF 展开表，保住 `NoUnwind` 与 `< 1s` 编译，且允许隔离边界内自由执行协程 I/O 挂起与跨核迁移）。
3. **单一 `@no_suspend` 策略钩子 `ErrorManager.decide`**：`with (err: mgr)` 仅替换策略决策器且保持外层返回类型 100% 透明；触发 `trap` 时调用 `mgr.decide(info, holding_shared_lock) -> TrapDecision`（`IsolateTask` | `PoisonAndAbort` | `AbortProcess`）。若在持有跨协程共享可变写锁期间触发 `trap`，运行时自动将该锁标记为**已中毒（Poisoned）**并默认决策 `PoisonAndAbort` 阻断脏数据扩散。
4. **崩溃净洁隔离原语 `std.err.isolate[T: ModeCrossing]`**：需要在单请求、单插件或单任务边界捕获故障实现安全微重启（Microreboot）时，显式调用 `std.err.isolate`：

```keel
import std.err.{isolate, TrapKind}

pub fn handle_http_request(req: HttpRequest) -> HttpResponse {
    // 编译器静态强制两道崩溃净洁铁律：
    // (1) 禁止闭包捕获任何外层栈 `mut` 变量；
    // (2) 所有外层活跃 MutIsland 自动降级为只读 TempRo（故障绝不污染外层共享数据，免去 Rust UnwindSafe 负担）
    return match isolate(|| dispatch_handler(req)) {
        Ok(resp) => resp,
        Err(trap) => match trap.kind {
            .QuotaExceeded => HttpResponse.status(413, "request memory quota exceeded"),
            _ => {
                context.trace.error("request isolated after trap", (kind: trap.kind))
                HttpResponse.status(500, "internal server error")
            },
        },
    }
}
```
