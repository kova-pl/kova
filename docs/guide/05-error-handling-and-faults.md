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

@value
pub enum OrderErr {
    Expired,
    InsufficientBalance(needed: i64, current: i64),
}

@value
pub enum DbErr {
    Timeout,
    Deadlock,
}

pub fn load_balance(uid: u64) Result[i64, DbErr] {
    if uid == 0 {
        return Err(DbErr.Timeout)
    }
    return Ok(500_00)
}

// 无需手写包装枚举或 From 转换：直接声明 OrderErr | DbErr 联合！
pub fn charge_user(uid: u64, price: i64, expired: bool) Result[i64, OrderErr | DbErr] {
    if expired {
        return Err(OrderErr.Expired)
    }
    // `try` 自动将 DbErr 无损拓宽进 OrderErr | DbErr，失败时按逆序跑完当前块 defer 后立即返回
    let bal = try load_balance(uid)
    if bal < price {
        return Err(OrderErr.InsufficientBalance(needed: price, current: bal))
    }
    return Ok(bal - price)
}
```

## 5.2 不可降级的错误消费硬规则与 `catch`

在生产事故复盘中，“忘记检查某次写库或扣款的错误返回值”是高频根因。因此 Keel 将 **未消费 `Result[T, E]` 确立为不可用 `@allow` 压制的编译器硬错误**：

```keel
pub fn strict_consumption_demo() void {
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
pub fn map_error_to_http_status(err: OrderErr | DbErr) u16 {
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

## 5.4 应用边界错误链：`@error`、`AnyError` 与 `.ctx(...)`

- **库层精确，入口层收口**：底层库与领域模块始终返回精确的代数错误联合（零堆分配、可静态穷尽匹配）；而在 CLI `main`、HTTP Handler 顶层或后台任务入口，可收口至标准库 `AnyError`（对标 Rust `thiserror` + `anyhow` 的黄金分工，但无需过程宏）。
- **冷路径零成本上下文附加 `.ctx(...)`**：正常成功路径零开销，仅在返回 `Err` 的冷路径通过惰性闭包附加业务排障线索。
- **跨请求 `ArenaMgr` 零悬垂保证**：`AnyError` 与 `.ctx(...)` 内部采用 **SSO 小对象内联 + 不可变 ARC 引用计数缓冲**（静态禁止直接包裹可变受管对象引用）。因此即使单次请求的局部 `ArenaMgr` 在出块时已被 O(1) 销毁，冒泡到外层 `HttpMgr` / `ErrorManager.on_err` 的 `AnyError` 诊断链依然 100% 安全可读！

```keel
@value
@error("库存服务节点 {node} 响应超时（耗时 {cost_ms}ms）")
pub struct InventoryTimeoutErr {
    pub node: String,
    pub cost_ms: u32,
}

pub fn load_tenant_config(tenant_id: u64) Result[Bytes, AnyError] {
    let path = f"configs/tenant_{tenant_id}.json"
    let raw = std.fs.read_bounded(path, max_bytes: 256.kb)
        .ctx(|| f"读取租户配置失败 (tenant_id={tenant_id}, path={path})")
    return Ok(try raw)
}
```

## 5.5 受控 `trap`、锁中毒与 `ErrorManager` 隔离边界

当发生切片越界、整数溢出、除零或单租户 `ArenaMgr` 超出内存预算时，程序进入非预期的受控 **`trap`** 通道：

1. **受限清理阶段**：运行时按 LIFO 逆序执行当前协程栈上的清理守卫与 `defer`（此阶段仅允许记录诊断、关闭或将事务连接标为 `Tainted` 作废，禁止发起新业务内存分配或等待外部网络 I/O）。
2. **默认单协程熔断（`TrapAction.IsolateTask`）**：清理完毕后交由当前上下文绑定的 `ErrorManager.on_trap(info)` 处理。例如在 `HttpServer` 中，单个请求发生数组越界 `trap` 只会销毁该请求协程并返回 `500 Internal Server Error`，同进程的其余数万条并发连接不受丝毫影响！
3. **写锁中毒升级红线（`TrapAction.PoisonAndAbort`）**：如果协程在**持有跨协程共享可变写锁（`MutexGuard` / `RwLockWriteGuard`）期间**发生 `trap`，共享数据结构可能处于改了一半的损坏状态。运行时通过协程控制块中的 `holding_shared_lock` 计数精准识别该情形，立即将该锁标记为**已中毒（Poisoned）**，并按 `ErrorManager` 策略阻断脏数据扩散或优雅轮换重启当前 Worker。
