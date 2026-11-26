# 第 7 章：隐式 Context 依赖注入与无染色结构化并发

在微服务工程中，[Go](https://go.dev/doc/effective_go) 证明了“同步写法、异步调度”在生产力上的巨大优势，但也留下了三个著名痛点：全调用链手写首参 `ctx context.Context`、裸 `go fn()` 缺少父子生命周期收敛导致协程泄漏，以及 `WithValue(any, any)` 缺乏编译期类型与副作用可见性。

Keel 用**内置双层只读 `context`** 与**强制结构化有栈协程**彻底升级了这一体验。

## 7.1 双层隐式 `context`：干净签名，透明契约

Keel 的每个协程都携带一个轻量双层 `ContextFrame = (DomainScope, TaskScope)`，业务代码中通过只读关键字 `context` 访问，**无需在成百上千个业务函数第一个参数手写 `ctx`**；同时编译器会将每个函数实际读取的 `context` 槽位精确记入 `.bmeta` 公共摘要（并在封闭世界 Release AOT 构建中通过**通用 Context 去虚化与内联优化 Pass** 消除虚表调用开销！）。

### 两档严格分层的作用域

| 层级 | 包含的内置槽位 | 注入规则与防串台护栏 |
| :---- | :---- | :---- |
| **域级锁定槽位（`DomainScope`）** | 根 `mem` / `task` / `err`、`io`（底层 `IoEngine`）、`fs`、`net`、`clock`、`rng` | **仅允许在运行域入口**（`Runtime.boot`、`keel test` 用例、`test.sim` 虚拟节点）一次性装配；业务中途静态禁止替换底层引擎，彻底杜绝全局单例串台 |
| **任务级派生槽位（`TaskScope`）** | `deadline`、`budget`、`trace`、`cancel`、局部 `mem`/`task`/`err`、`fs` 收窄视图及 `Key[T]` 槽位 | 通过 `with (...) { ... }` 词法块局部派生，**出块 100% 自动恢复父视图**；其中 `deadline`、`budget` 与 `fs` 目录权限仅允许**单调收紧**（禁止子函数私自延长超时或越权访问父目录） |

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

## 7.2 轻量池化有栈协程与载体无关挂起底座

1. **512KB 稳定虚拟地址协程栈**：在 64 位平台上，每个池化协程预留连续虚拟地址窗口（配底部不可读写 `PROT_NONE` 守护页），由操作系统按需提交物理页并在空闲超水位时经 `MADV_FREE` 懒回收。**协程栈虚拟地址终生不搬迁**——既消除了 Go 早期分段栈热分裂与连续栈扩容搬迁引发的跨核父栈指针竞态，又免去了 Rust 无栈协程 `Pin` 自引用状态机的心智负担。
2. **解耦 `context.task`（派生器）与 `CurrentCarrier`（当前执行载体）**：无论是 OS 原生线程（`OsThreadTaskMgr`）、跨核工作窃取协程池（`WorkStealingTaskMgr`）、单核 Thread-per-Core 协程池（`LocalTaskMgr`）还是单线程确定性仿真器（`SimTaskMgr`），同步原语内部都通过统一的 **2 字自描述 `Waker` + 栈上侵入式 `WaitNode`** 挂起唤醒，支持 OS 线程与有栈协程在同一个 `Channel` 上安全混用而绝不误切栈。

## 7.3 强制结构化并发：`task.scope` 与 `Supervisor`

在 Keel 中，不存在无主的裸 `go fn()`——所有并发分支必须挂载于词法作用域 **`task.scope`** 或显式后台接管器 **`Supervisor`**：

```keel
package bff.dashboard

pub fn fetch_user_dashboard(uid: u64) -> Result[Dashboard, RpcErr | CancelErr] {
    // 1. 结构化并发扇出（Fan-out）：
    //    - 子任务共享父任务的请求 ArenaMgr，且可直接只读借用父栈帧局部变量！
    //    - 即时异步 Fail-Fast：只要任一分支报错，运行时立即向同组其余在途分支广播取消信号（无需傻等顺序 join 到它），
    //      并在全部子任务完成 defer 清理终止后才退出 task.scope 屏障！
    let dashboard = try task.scope(timeout: 200.ms) |s| {
        let p = s.spawn(|| profile_rpc.get(uid))
        let o = s.spawn(|| order_rpc.list_recent(uid, limit: 10))
        let u = s.spawn(|| inbox_rpc.count_unread(uid))
        Dashboard { profile: try p.join(), orders: try o.join(), unread: try u.join() }
    }

    // 2. 脱离请求生命周期的后台异步任务（Supervisor.spawn_detached）：
    //    - 剥离当前请求的 200ms deadline 与短命请求 ArenaMgr，改绑 Supervisor 独立池；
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

## 7.4 结构化取消树 `CancelState`、`.shielded` 与外部 `CancelSource`

Keel 的所有可挂起标准库原语（网络读写、`Channel`、`CoMutex`、`time.sleep`）在慢路径等待时都会**自动订阅当前 `TaskScope` 内嵌的 `CancelState` 取消树与 `deadline`**：

- **收尾取消豁免（`.shielded`）**：当业务需要在 `defer` 中向远端刷写最后一批审计日志，或在 `SingleFlight` 中防止第一个等待者超时取消连累后续合并请求时，显式派生屏蔽作用域：

```keel
defer {
    with (cancel: .shielded(timeout: 3.sec)) {
        wal_writer.flush_final_batch() catch |_| {}
    }
}
```

- **外部信号触发（`CancelSource`）**：保持 `context` 只读（禁止下游函数反向取消父级上下文），由连接管理器或信号处理器持有 `CancelSource` 并经 `with (cancel: src.token()) { ... }` 挂入词法树。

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
