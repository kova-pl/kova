# 第 7 章：隐式 Context 依赖注入与无染色结构化并发

在微服务工程中，[Go](https://go.dev/doc/effective_go) 证明了“同步写法、异步调度”在生产力上的巨大优势，但也留下了三个著名痛点：全调用链手写首参 `ctx context.Context`、裸 `go fn()` 缺少父子生命周期收敛导致协程泄漏，以及 `WithValue(any, any)` 缺乏编译期类型与副作用可见性。

Keel 用**内置双层只读 `context`** 与**强制结构化有栈协程**彻底升级了这一体验。

## 7.1 统一双层隐式 `context`（`DomainSlot` / `ScopedSlot`）：干净签名，透明契约

Keel 的每个协程都携带一个轻量双层 `ContextFrame = (DomainSlot, ScopedSlot)`（每次 `with (...)` 仅在栈上压入 16 字节零堆证据帧，天然兼容 `@no_alloc`），业务代码中通过只读关键字 `context` 访问，**无需在成百上千个业务函数第一个参数手写 `ctx`**；函数体实际读取的 `context` 槽位汇总写入 `.sema.json`（不污染跨包 `.bmeta` Early Cutoff），并在封闭世界 Release AOT 构建中通过**通用 Context 去虚化与内联优化 Pass** 消除虚表调用开销。

### 两档严格分层的作用域

| 层级 | 包含的内置槽位 | 注入规则与防串台护栏 |
| :---- | :---- | :---- |
| **域级锁定槽位（`DomainSlot`）** | 根 `mem` / `task` / `err`、`io`（底层 `IoEngine`）、`fs`、`net`、`clock`、`rng` | **仅允许在运行域入口**（`Runtime.boot`、`keel test` 用例、`test.sim` 虚拟节点）一次性装配；业务中途静态禁止替换底层引擎，彻底杜绝全局单例串台 |
| **任务级派生槽位（`ScopedSlot`）** | `deadline`、`budget`（`BudgetLedger`）、`trace`、`cancel`、局部 `mem`/`task`/`err`、`fs` 收窄视图、`net.allow_egress` 白名单及 `Key[T]` | 通过 `with (...) { ... }` 词法块局部派生，**出块 100% 自动恢复父视图**；其中 `deadline`、`budget`、`fs` 与 `net.allow_egress` 仅允许**单调收紧**，且逃逸闭包自动捕获 8 字节 `AttenuationCap` 防止绕过收紧边界 |

### 自定义强类型扩展槽位：`Key[T]`

想把网关层解析出的租户身份、登录用户或灰度标透传给下游模块？声明一个 `Key[T]` 常量，由键指定载荷类型：

```keel
package auth.middleware

pub struct AuthPrincipal {
    pub tenant_id: u64,
    pub user_id: u64,
    pub role: String,
}

const AUTH: Key[AuthPrincipal] = Key[AuthPrincipal] {}

pub enum AuthErr { MissingPrincipal }

// 用声明的键读取对应类型的载荷
pub fn current_tenant_or_err() -> Result[AuthPrincipal, AuthErr] {
    return Ok(context.get(AUTH) orelse { return Err(AuthErr.MissingPrincipal) })
}

pub fn run_with_authenticated_user() -> Result[u64, AuthErr] {
    let mut tenant_id: u64 = 0
    with (AUTH: AuthPrincipal { tenant_id: 1001, user_id: 42, role: "admin" }) {
        let auth = try current_tenant_or_err()
        tenant_id = auth.tenant_id
    }
    return Ok(tenant_id)
}
```

> **工程边界提醒**：`context` 只用于传递横切基础设施与只读请求环境；对于数据库事务 `mut tx: DbTx`、业务锁守卫 `MutexGuard` 等直接决定写一致性的可变状态句柄，**严禁塞入 `context`**，必须显式作为函数参数传递！

## 7.2 轻量池化有栈协程、四层内存演进与载体无关挂起底座

1. **稳定虚拟地址协程栈与四层内存演进**：在 64 位平台上，有栈协程栈虚拟地址终生不搬迁——既消除了分段栈热分裂与栈搬迁引发的跨核父栈指针竞态，又免去了 Rust 无栈协程 `Pin` 的心智负担。针对 10 万+ 并发长连接的内存与 Linux `vm.max_map_count` 挑战，运行时提供从 `madvise` 栈下页回收、固定 VA 安全点冻融栈池（Tier 3）到 Release 自动无栈降级（Tier 4）的四层内存演进架构（详见 [`docs/design/coro-memory-tiers.md`](../design/coro-memory-tiers.md)），并在 C FFI 边界通过 `systemstack` 切栈保障安全。
2. **解耦 `context.task`（派生器）与 `CurrentCarrier`（当前执行载体）**：无论是 OS 原生线程（`OsThreadTaskMgr`）、跨核工作窃取协程池（`WorkStealingTaskMgr`）、单核 Thread-per-Core 协程池（`LocalTaskMgr`）还是单线程确定性仿真器（`SimTaskMgr`），同步原语内部都通过统一的 **2 字自描述 `Waker` + 栈上侵入式 `WaitNode`** 挂起唤醒，支持 OS 线程与有栈协程在同一个 `Channel` 上安全混用而绝不误切栈；逻辑纤程级钉驻机制也允许在 `m.with_mut` 和 `std.err.isolate` 内部自由挂起 I/O 并跨核迁移。

## 7.3 强制结构化并发：`task.scope`（父岛 `TempRo` + 子岛 `adopt`）与 `Supervisor`

在 Keel 中，不存在无主的裸 `go fn()`——所有并发分支必须挂载于词法作用域 **`task.scope`** 或显式后台接管器 **`Supervisor`**。结合 v1.0 世界分级模态内存模型（R5）：
- **父岛 `TempRo` 只读共享 + 子任务私有 `MutIsland[C]`**：进入 `task.scope` 后，父协程的活跃 `req_island` 自动向全部子任务降级为只读视图 `TempRo`（`ref P`），子任务可零拷贝读取父数据而静态无数据竞争；每个需要堆分配的子任务在自身私有的 `MutIsland[C]` 中零锁分配。
- **取消等待静默 + `ArenaIsland.adopt(move child)` O(chunks) 零拷贝归并**：取消或退出时 `task.scope` 强制等待所有子任务彻底终止进入静默后才解除父岛钉驻；子任务若产出 `ArenaIsland[C]`，父协程调用 `parent_arena.adopt(move child_arena) -> ref mut C` 在 **$O(\text{chunks})$** 时间内直接拼接页链完成归并，零对象拷贝！

```keel
package bff.dashboard

pub fn fetch_user_dashboard(uid: u64) -> Result[Dashboard, RpcErr | CancelErr] {
    // 1. 结构化并发扇出（Fan-out）：
    //    - 子任务以 TempRo 零拷贝只读父数据，并在各自私有子孤岛中零锁分配（可选 adopt 归并父 Arena）；
    //    - 即时异步 Fail-Fast：只要任一分支报错，立即向同组广播粘滞取消位，
    //      并在全部子任务完成 cleanup_top 清理恢复静默后才退出 task.scope 屏障！
    let dashboard = try task.scope(timeout: 200.ms) |s| {
        let p = s.spawn(|| profile_rpc.get(uid))
        let o = s.spawn(|| order_rpc.list_recent(uid, limit: 10))
        let u = s.spawn(|| inbox_rpc.count_unread(uid))
        Dashboard { profile: try p.join(), orders: try o.join(), unread: try u.join() }
    }

    // 2. 脱离请求生命周期的后台异步任务（Supervisor.spawn_detached）：
    //    - 剥离当前请求的 200ms deadline 与短命请求 ArenaMgr，改绑 Supervisor 独立池（保留 AttenuationCap）；
    //    - 编译器静态禁止闭包捕获即将弹出的请求栈局部借用！
    //    - 显式返回 Result[void, SpawnErr] 强制调用方处理队列打满背压，拒绝静默积压 OOM。
    let req_span = context.trace.span_id()
    Supervisor.spawn_detached(trace_link: req_span, move || {
        audit_svc.record_dashboard_view(uid) catch |_| {}
    }) catch |e| {
        context.trace.warn(log"后台审计队列满，执行限流降级 err={e}")
    }

    return Ok(dashboard)
}
```

对于常见的批量并发场景，标准库在 `task.scope` 之上还封装了开箱即用的高层组合子：`task.all(...)`、竞速取消其余分支的 `task.race(...)` 以及带并发度上限的 `task.for_each_concurrent(items, limit: 16, |item| ...)`。

## 7.4 粘滞电平取消树、`with_cancel_shield` 与 `io_uring` DMA 安全接管（v1.0 R6–R7）

Keel 的所有可挂起标准库原语（网络读写、`Channel`、`CoMutex`、`time.sleep`）在等待时都会**自动订阅当前 `ScopedSlot` 内嵌的 `CancelState` 与 `deadline`**：

- **粘滞电平触发（Sticky Level-Triggered）取消**：一旦 `canceled` 状态位置位，不再只是“打断一次挂起”，而是保持粘滞激活——**所有后续可挂起 I/O 调用均以 0ns 立即短路返回 `Err(CancelErr)`**，彻底根治编码 Agent 写的 `while retries < 5` 重试循环在任务超时取消后依然疯狂打爆下游的“取消风暴”事故！
- **收尾取消豁免（`with_cancel_shield`）**：当业务需要在 `defer` / `errdefer` 中向远端刷写最后一批审计日志或执行安全关停时，显式进入受控屏蔽作用域：

```keel
defer {
    with_cancel_shield(timeout: 3.sec) {
        wal_writer.flush_final_batch() catch |_| {}
    }
}
```

- **外部信号触发（`CancelSource`）**：保持 `context` 只读（禁止下游函数反向取消父级上下文），由连接管理器或信号处理器持有 `CancelSource` 并经 `with (cancel: src.token()) { ... }` 挂入词法树。
- **`io_uring` / RDMA 在途 DMA 缓冲安全接管（R6）**：在完成式异步内核 I/O 路径上，为了防止“协程被取消销毁栈帧或 `ArenaMgr` 后，内核/网卡 DMA 仍往该物理页写数据导致内存破坏”，编译器**静态禁止向内核 SQE 传递任何孤岛 `ref` 或栈切片**，而是要求把 **`@unique IoBuf`** `move` 移交内核并获得 **`@unique InFlightIo`** 句柄：正常完成时内核归还缓冲区；若任务中途取消或触发 `trap`，`InFlightIo` 清理器将缓冲区登记至当前载体的**孤儿 CQE 回收表（Orphan-CQE Reap Table）**，直至内核完成事件真实到达后再物理释放该页，做到词法取消与内核 DMA 100% 内存安全！

## 7.5 载体无关 `std.sync` 同步套件与类型安全 `select`

借鉴现代异步并发模型检查实践，`std.sync` 明确**不提供极易漏唤醒或误用的裸 `Condvar` 与裸 `WaitGroup`**，而是提供语义收敛的高安全原语族：

1. **包裹受保护数据的锁家族**：短临界区 `Mutex[T]` / `UpgradableRwLock[T]`（与受保护状态 `T` 绑定，无法绕过锁裸改数据；`lint.tail_latency` 静态拦截持锁挂起）与显式允许跨 I/O 持锁的协程锁 `CoMutex[T]`。
2. **四种语义清晰的通道**：
   - `Channel[T].create(cap)`：多生产者多消费者（MPMC）背压工作队列；
   - `oneshot.Channel[T]`：单次异步请求-应答回传；
   - `watch.Channel[T]`：单写多读配置/健康状态最新快照监听；
   - `broadcast.Channel[T]`：多订阅者环形事件广播（慢消费者显式收到 `Lagged(skipped)` 提醒）。
3. **高层协调器**：一次性门闩 `Completion`、优雅停机信号 `Shutdown`、并发单次初始化表 `OnceMap[K, V]` 以及防缓存击穿的 `SingleFlight[K, V]`。
4. **表达式级类型安全 `select`**：每个分支具备独立词法借用检查，所有分支合流为统一返回类型，并在 `test.sim` 中支持按确定性种子穷尽竞争序列：

```keel
import std.sync.{Channel}

pub enum WorkerEvent {
    RunJob(i64),
    Reload(i64),
    QueueClosed,
    PeriodicFlush,
    ShuttingDown,
}

pub fn worker_next_event(jobs: Channel[i64], reloads: Channel[i64]) -> WorkerEvent {
    return select {
        recv(jobs) => |res| match res {
            Ok(job) => WorkerEvent.RunJob(job),
            Err(_) => WorkerEvent.QueueClosed,
        },
        recv(reloads) => |res| match res {
            Ok(revision) => WorkerEvent.Reload(revision),
            Err(_) => WorkerEvent.QueueClosed,
        },
        tick(1000) => WorkerEvent.PeriodicFlush,
        canceled => WorkerEvent.ShuttingDown,
    }
}
```
