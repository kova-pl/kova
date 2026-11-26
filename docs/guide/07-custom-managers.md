# 第 7 章：统一 `Manager` 架构与自定义 Mem / Task / Error 管理器

在许多系统语言或服务端框架里，内存分配器、协程池、Supervisor 和顶层错误拦截器往往是彼此割裂的四套概念。Keel 用一条统一的设计把它们收束到同一个模型里：**所有管理器都是实现标准 Manager Trait 的普通 `struct`**——没有语言特例化的「全局魔法管理器」，不引入多余的 `group` 概念，原孤立的 `Supervisor` 也统一为同时实现 `TaskManager + ErrorManager` 的标准结构体。

### 实现状态边界一览（诚实对照）

阅读本章代码前，请先明确当前 `keelc 0.2.0` 实装与语言规范演进路线之间的清晰界线：

| 机制 | 当前状态 | 说明 |
| :--- | :--- | :--- |
| `std.mem.ArenaMgr` + `with (mem: arena)` + `E0707` 逃逸检查 | **当前 v0.2 已实装** | 可直接编译运行，绑定 `new T`、`Vec`、`HashMap` 与局部闭包 |
| `std.task.TaskMgr`（`isolated` / `local`）+ `TaskScope` | **当前 v0.2 已实装** | 可直接编译运行，底层基于有栈协程与结构化作用域 |
| `std.err.ErrReport` + `Result[T, E]` + 致命 `trap`（退出码 101） | **当前 v0.2 已实装** | 业务错误与上下文链可运行；未处理 `trap` 记录诊断后以 101 退出 |
| 用户自定义 `impl MemManager / TaskManager / ErrorManager` | *语言规范契约 · 演进中* | 规范 §3.1 / §4.3 / §5.2 / 附录 A.9 定义的完整扩展契约 |
| 多 Trait 复合挂载 `with (http_mgr)` 静态展开三槽位 | *语言规范契约 · 演进中* | 编译器将单管理器静态展开绑定到 `context.mem` / `task` / `err` |
| `std.alloc` 公开字节分配器接口与 `ErrorManager.on_trap` 单任务隔离 | *语言规范契约 · 演进中* | 供自定义管理器作者编写底层页池与租户级故障隔离 |

## 7.0 核心铁律：普通 `struct`、`OwnerGuard` 栈守卫与生命周期

无论实现哪一个 Manager Trait，所有管理器遵循相同的四条架构铁律：

1. **本体在堆、守卫在栈（`OwnerGuard`）**：管理器的内存池、调度队列与元数据驻留于堆上，创建时在当前协程栈帧返回不可复制的 8 字节栈守卫（`@unique` 语义）。离开词法块时自动触发 `destroy()`——`main` 栈帧持有的守卫自然覆盖进程全生命周期，请求函数栈帧持有的守卫自然覆盖单次请求。
2. **跨协程 `move` 移交所有权**：若需要在外层提前构造长连接 `conn_mgr` 并交给连接协程长期存活，在挂入 `with` 借用之前，直接将 8 字节栈守卫显式 `move` 进目标协程栈帧即可安全转移销毁责任；**处于活跃 `with` 借用期内静态禁止 `move`**。
3. **正交多 Trait 组合与 `with (mgr)` 静态展开**：单个 `struct` 既可以只实现一个 Trait（如 `ArenaMgr` 只实现 `MemManager`），也可以同时实现多个 Trait（如 `HttpMgr: MemManager, TaskManager, ErrorManager`）。通过 `with (http_mgr) { ... }` 挂入上下文时，编译器在编译期静态展开绑定对应独立槽位（`context.mem`、`context.task`、`context.err`），`.bmeta` 仍按函数实际触碰的槽位独立记账，零多余虚表跳转。
4. **运行域引导构造与逆序收尾**：根级管理器在运行域引导阶段由受信任引导分配器按声明顺序构造（任一步骤失败则逆序销毁已构造组件）；进程或运行域正常退出时严格按逆序关闭：**停止接纳新任务 → 取消并排空 `TaskManager` 协程及在途 I/O → 刷写 `trace` → 销毁 `io / clock / rng` → 销毁根 `MemManager`**。

## 7.1 自定义内存管理器（`MemManager` Trait + `std.alloc`）

### 两层正交架构：`std.alloc` 与 `std.mem`

编写自定义内存管理器时，不需要从 `mmap` / `VirtualAlloc` 从零造轮子。规范将底层字节/页供给抽成独立的 `std.alloc`（仅位于 `unsafe` 边界，**不进入 `ContextFrame`**），上层 `MemManager` 只需专注对象生命周期、准入策略、配额与统计：

- **`Allocator`**：原始字节分配接口（`alloc` / `try_resize` / `realloc` / `free`，显式返回 `Result[..., AllocErr]`）。
- **`ChunkPool`（64KB 对齐页池）**：固定 64KB 对齐块池，提供 `MADV_FREE` / `MADV_DONTNEED` 懒回收与收尾超时 `freeze_chunk` 页冻结隔离；受管引用可通过地址位掩码 O(1) 定位页头代际元数据。
- **内建底层实现**：默认生产字节分配器静态内嵌 `mimalloc`（利用隔离堆 `mi_heap_t` 映射到 `MemManager` 实例，单二进制零动态库依赖）；另提供 `SystemAllocator`（兼容 ASan/TSan）、栈上零堆 `FixedBufferAllocator`（服务 `@no_alloc`）与 `FaultInjectAllocator`（服务 `keelc test` OOM 恢复验证）。

### `MemManager` 完整 Trait 契约（*语言规范契约 · 演进中*）

```keel
// [语言规范契约 · 演进中] 规范附录 A.9：MemManager 核心签名
pub struct Layout {
    pub size: usize,
    pub align: usize,
}

pub struct MgrStats {
    pub used_bytes: usize,
    pub budget_bytes: Option[usize] = None,
    pub live_objects: u64,
    pub pending_reclaim: u64,
}

pub trait MemManager {
    // 编译期类型准入钩子（默认全接纳；亦可用 @mgr_accepts(...) 注解自动生成）
    comptime fn accepts[T]() -> bool { return true }

    // 对象安全的核心分配原语；new T { ... } 与 Vec / HashMap 扩容均映射至此
    fn alloc_raw(mut self, layout: Layout, meta: TypeMetadata) -> Result[SlotPtr, AllocErr]

    // 可选单对象释放钩子（ArenaMgr 默认空实现；Pool / LRU / RC 管理器按需重写）
    fn free_raw(mut self, ptr: SlotPtr, layout: Layout) -> void {}

    // 引用有效性守卫（默认恒返回 true，去虚化时常量折叠为零开销；
    // Arena / 租期型管理器可重写以查 64KB Chunk 页头代际旁表 O(1) 核验）
    @pure fn validate(self, ptr: SlotPtr) -> bool { return true }

    // 栈守卫离开作用域时自动触发的销毁回调
    fn destroy(mut self) -> void

    // 可观测性与单测资源审计快照
    fn stats(self) -> MgrStats
}
```

### 实战示例：带租户配额与审计统计的 `QuotaArenaMgr`（*语言规范契约 · 演进中*）

下面展示如何基于底层 `ChunkPool` 实现一个带硬配额限流与分配计数的自定义内存管理器，并通过 `with (mem: quota_mgr)` 与 `new(quota_mgr)` 无缝接入常规业务代码：

```keel
// [语言规范契约 · 演进中] 自定义 MemManager：带租户配额限制的 Arena
package infra.quota_arena

import std.alloc.{AllocErr, ChunkPool}
import std.mem.{Layout, MemManager, MgrStats, SlotPtr, TypeMetadata}

pub struct QuotaArenaMgr {
    tenant_id: u64,
    budget_bytes: usize,
    used_bytes: usize,
    live_objects: u64,
    chunk_epoch: u32,
    pool: ChunkPool,
}

impl QuotaArenaMgr {
    pub fn create(tenant_id: u64, budget_bytes: usize, pool: ChunkPool) -> QuotaArenaMgr {
        return QuotaArenaMgr {
            tenant_id: tenant_id,
            budget_bytes: budget_bytes,
            used_bytes: 0,
            live_objects: 0,
            chunk_epoch: 1,
            pool: pool,
        }
    }
}

impl MemManager for QuotaArenaMgr {
    fn alloc_raw(mut self, layout: Layout, _meta: TypeMetadata) -> Result[SlotPtr, AllocErr] {
        let aligned = (self.used_bytes + layout.align - 1) & !(layout.align - 1)
        let next_used = aligned.checked_add(layout.size) orelse { return Err(AllocErr.BudgetExceeded) }
        if next_used > self.budget_bytes {
            return Err(AllocErr.BudgetExceeded)
        }
        let ptr = unsafe { try self.pool.bump_alloc(layout.size, layout.align, self.chunk_epoch) }
        self.used_bytes = next_used
        self.live_objects += 1
        return Ok(ptr)
    }

    @pure
    fn validate(self, ptr: SlotPtr) -> bool {
        // O(1) 掩码定位 64KB Chunk 页头，核验代际号是否仍有效
        return ptr.chunk_epoch() == self.chunk_epoch
    }

    fn destroy(mut self) -> void {
        self.chunk_epoch = self.chunk_epoch.wrapping_add(1)
        unsafe { self.pool.reset_and_return_chunks() }
        self.used_bytes = 0
        self.live_objects = 0
    }

    fn stats(self) -> MgrStats {
        return MgrStats {
            used_bytes: self.used_bytes,
            budget_bytes: Some(self.budget_bytes),
            live_objects: self.live_objects,
            pending_reclaim: 0,
        }
    }
}

// 接入方式：支持 with (mem: ...) 作用域默认分配，也支持 new(mgr) 显式定向放置
pub fn handle_tenant_req(pool: ChunkPool, tenant_id: u64) -> MgrStats {
    let mut quota_mgr = QuotaArenaMgr.create(tenant_id, 256.kb, pool)
    defer quota_mgr.destroy()

    with (mem: quota_mgr) {
        // 默认在 context.mem（即 quota_mgr）中分配
        let req_obj = new ParsedPayload { size: 512 }
        // 或在多池并存场景下显式指定目标管理器
        let extra = new(quota_mgr) ParsedPayload { size: 128 }
        assert_eq(req_obj.size + extra.size, 640)
    }
    return quota_mgr.stats()
}
```

> **当前 v0.2 可运行对照（已实装）**：在 `keelc 0.2.0` 中，可直接使用 `std.mem.ArenaMgr.create(budget)`、`with (mem: arena)`、`arena.used()`、`arena.live()` 与 `defer arena.destroy()`；当 `MemManager` Trait 开放用户自定义实现后，业务调用点的 `with (mem: ...)` 写法保持一致。

## 7.2 自定义任务管理器（`TaskManager` Trait + `CurrentCarrier` / `Waker`）

### 解耦 `context.task`（Spawner）与 `CurrentCarrier`（当前执行载体）

Keel 并发底盘最关键的解耦，是把「往哪里派生子任务」与「当前代码正跑在什么栈上」彻底分开：

- **`context.task`（Spawner）**：决定调用 `spawn` 或 `task.scope` 时，新创建的子任务投递到哪一个调度池（例如工作窃取协程池、单核亲和事件循环、OS 线程池或 `SimTaskMgr` 仿真节点）。
- **`CurrentCarrier`（当前执行载体）**：记录当前执行流物理上跑在 OS 线程栈、有栈协程栈还是仿真事件循环上。调用 `time.sleep`、锁竞争慢路径、`Channel` 等待或 `select` 时，**一律经由 TLS / TCB 中绑定的 `CarrierHooks` 执行 `park()` / `sleep_until()`**。即使 OS 线程内局部用 `with (task: coro_mgr)` 切换了派生目标，该 OS 线程自己阻塞时仍安全走线程级 `futex`/`ulock` 挂起，绝不会误触发协程切栈。
- **载体无关 2 字 `Waker`**：同步原语的 `WaitQueue` 只保存自描述的 2 字 `Waker { ptr, vtable }`，不绑定任何特定调度器实现，因此 OS 线程、工作窃取协程与单核亲和协程可以安全地共享同一条 `Channel` 或同一把 `Mutex`。

### `TaskManager` 完整 Trait 契约（*语言规范契约 · 演进中*）

```keel
// [语言规范契约 · 演进中] 规范附录 A.9：TaskManager、Waker 与 CarrierHooks
pub enum ConcurrencyMode {
    Local,       // 单核亲和事件循环：同 mgr 协程免 move、免锁
    Isolated,    // 跨核工作窃取：每协程独立子池，跨核无并发写冲突
    SharedSync,  // 管理器自身提供同步 / Actor 串行化保证
}

pub enum SpawnErr {
    Overloaded,
    ShuttingDown,
    BudgetExceeded,
}

pub struct Waker {
    ptr: rawptr,
    vtable: &WakerVtable,
}

pub struct CarrierHooks {
    pub current_waker: fn() -> Waker,
    pub park: fn(timeout: Option[Duration]) -> void,
    pub sleep_until: fn(deadline: Instant) -> void,
}

pub trait TaskManager {
    // 静态声明并发安全契约，供编译器执行对应的闭包捕获与并发写检查
    comptime fn concurrency_mode() -> ConcurrencyMode

    // 结构化派生入口：返回绑定作用域的 TaskHandle[T]
    fn spawn[T](mut self, f: fn move() -> T) -> Result[TaskHandle[T], SpawnErr]

    // 优雅停机：拒绝新任务、广播取消并等待在途协程收尾
    fn shutdown(mut self, timeout: Duration) -> void

    fn task_stats(self) -> TaskStats
}
```

> 当通过 `dyn TaskManager` 动态派发时，编译器静态检查保守按 `.Isolated` 跨核模式实施最严格的 `Send` / `Share` 并发安全校验。

### 实战示例：带背压限流与指标统计的 `BoundedTaskMgr`（*语言规范契约 · 演进中*）

```keel
// [语言规范契约 · 演进中] 自定义 TaskManager：固定并发上限 + 显式背压
package infra.bounded_task

import std.sync.{Atomic}
import std.task.{ConcurrencyMode, SpawnErr, TaskHandle, TaskManager, TaskStats, WorkStealingTaskMgr}

pub struct BoundedTaskMgr {
    inner: WorkStealingTaskMgr,
    max_inflight: u64,
    inflight: Atomic[u64],
    rejected: Atomic[u64],
    closing: Atomic[bool],
}

impl BoundedTaskMgr {
    pub fn create(workers: usize, max_inflight: u64) -> BoundedTaskMgr {
        return BoundedTaskMgr {
            inner: WorkStealingTaskMgr.create(workers),
            max_inflight: max_inflight,
            inflight: Atomic[u64].new(0),
            rejected: Atomic[u64].new(0),
            closing: Atomic[bool].new(false),
        }
    }
}

impl TaskManager for BoundedTaskMgr {
    comptime fn concurrency_mode() -> ConcurrencyMode {
        return .Isolated
    }

    fn spawn[T](mut self, f: fn move() -> T) -> Result[TaskHandle[T], SpawnErr] {
        if self.closing.load(.Acquire) {
            return Err(SpawnErr.ShuttingDown)
        }
        let prev = self.inflight.fetch_add(1, .AcqRel)
        if prev >= self.max_inflight {
            self.inflight.fetch_sub(1, .Release)
            self.rejected.fetch_add(1, .Relaxed)
            return Err(SpawnErr.Overloaded)
        }
        return self.inner.spawn(move || {
            defer { self.inflight.fetch_sub(1, .Release) }
            return f()
        })
    }

    fn shutdown(mut self, timeout: Duration) -> void {
        self.closing.store(true, .Release)
        self.inner.shutdown(timeout)
    }

    fn task_stats(self) -> TaskStats {
        return TaskStats {
            active: self.inflight.load(.Relaxed),
            rejected: self.rejected.load(.Relaxed),
        }
    }
}

// 通过 with (task: ...) 接入，调用方无需修改下游 spawn / task.scope 代码
pub fn run_with_backpressure() -> Result[void, SpawnErr] {
    let mut bounded = BoundedTaskMgr.create(4, 128)
    defer bounded.shutdown(5.sec)

    with (task: bounded) {
        let handle = try context.task.spawn(move || { process_job() })
        handle.join()
    }
    return Ok(void)
}
```

> **当前 v0.2 可运行对照（已实装）**：在 `keelc 0.2.0` 中，`std.task.TaskMgr.isolated(workers, max_tasks)` 与 `TaskMgr.local(max_tasks)` 已内置 `max_tasks` 上限与 `SpawnErr.Overloaded` / `SpawnErr.ShuttingDown` 返回值，配合 `TaskScope.create(mgr, deadline_ns)` 即可直接使用（并发编程与通道示例见 [隐式 Context 依赖注入与无染色结构化并发](07-concurrency-and-context.md)）。

## 7.3 自定义错误管理器（`ErrorManager` Trait + `on_err` / `on_trap`）

### 实战示例：HTTP 服务埋点与租户隔离 `ServiceErrMgr`（*语言规范契约 · 演进中*）

`ErrorManager` 允许服务端框架在不侵入每条业务函数签名的前提下，统一收口协程顶层错误和受控 `trap`，并严格执行共享写锁中毒红线：

```keel
// [语言规范契约 · 演进中] 自定义 ErrorManager：按租户统计错误与故障隔离
package infra.service_err

import std.err.{ErrReport, ErrorManager, TrapAction, TrapInfo}
import std.sync.{Atomic}

pub struct ServiceErrMgr {
    service_name: String,
    biz_errors: Atomic[u64],
    isolated_traps: Atomic[u64],
    poisoned_traps: Atomic[u64],
}

impl ServiceErrMgr {
    pub fn create(service_name: String) -> ServiceErrMgr {
        return ServiceErrMgr {
            service_name: service_name,
            biz_errors: Atomic[u64].new(0),
            isolated_traps: Atomic[u64].new(0),
            poisoned_traps: Atomic[u64].new(0),
        }
    }
}

impl ErrorManager for ServiceErrMgr {
    type TopErr = ErrReport

    fn on_err(mut self, err: ErrReport) -> void {
        self.biz_errors.fetch_add(1, .Relaxed)
        context.trace.warn("service_error", (
            svc: self.service_name,
            code: err.code,
            msg: err.render(),
        ))
    }

    fn on_trap(mut self, info: TrapInfo) -> TrapAction {
        // 写锁中毒红线：持有跨协程共享写锁期间发生 trap，必须标锁中毒或重启 Worker
        if info.holding_shared_lock {
            self.poisoned_traps.fetch_add(1, .Relaxed)
            context.trace.error("trap_under_shared_write_lock", (svc: self.service_name))
            return .PoisonAndAbort
        }
        // 普通单请求越界 / 除零 / 子 Arena 超配额：熔断并回收当前单协程
        self.isolated_traps.fetch_add(1, .Relaxed)
        return .IsolateTask
    }
}
```

> **诚实标注**：在当前 `keelc 0.2.0` 运行时中，受控 `trap` 统一打印诊断并退出进程（状态码 `101`）；`TrapAction.IsolateTask` 单任务恢复与 `with (err: ...)` 挂载属于规范演进目标。

## 7.4 三合一复合自定义管理器（`HttpMgr` · *语言规范契约 · 演进中*）

统一 Manager 模型的组合能力在于**正交实现**：Web 框架或 RPC 框架作者可以用**单个结构体**同时实现 `MemManager`、`TaskManager` 与 `ErrorManager`，把每请求内存池、连接并发上限与故障兜底打包成一个可复用的运行时构件。

通过 `with (http_mgr) { ... }` 挂入作用域时，编译器在编译期检查它实现的全部 Manager Trait，静态展开为三个独立槽位绑定，而下游函数的 `.bmeta` 仍然只记录各自真实触碰到的槽位：

```keel
// [语言规范契约 · 演进中] 单结构体同时实现 MemManager + TaskManager + ErrorManager
package framework.http_mgr

import std.alloc.{AllocErr, ChunkPool}
import std.err.{ErrReport, ErrorManager, TrapAction, TrapInfo}
import std.mem.{Layout, MemManager, MgrStats, SlotPtr, TypeMetadata}
import std.task.{ConcurrencyMode, SpawnErr, TaskHandle, TaskManager, TaskStats}

pub struct HttpMgr {
    mem: QuotaArenaMgr,
    tasks: BoundedTaskMgr,
    errs: ServiceErrMgr,
}

impl HttpMgr {
    pub fn create(pool: ChunkPool, workers: usize, max_conns: u64) -> HttpMgr {
        return HttpMgr {
            mem: QuotaArenaMgr.create(0, 16.mb, pool),
            tasks: BoundedTaskMgr.create(workers, max_conns),
            errs: ServiceErrMgr.create("http-gateway"),
        }
    }
}

impl MemManager for HttpMgr {
    fn alloc_raw(mut self, layout: Layout, meta: TypeMetadata) -> Result[SlotPtr, AllocErr] {
        return self.mem.alloc_raw(layout, meta)
    }
    @pure fn validate(self, ptr: SlotPtr) -> bool { return self.mem.validate(ptr) }
    fn destroy(mut self) -> void { self.mem.destroy() }
    fn stats(self) -> MgrStats { return self.mem.stats() }
}

impl TaskManager for HttpMgr {
    comptime fn concurrency_mode() -> ConcurrencyMode { return .Isolated }
    fn spawn[T](mut self, f: fn move() -> T) -> Result[TaskHandle[T], SpawnErr] {
        return self.tasks.spawn(move f)
    }
    fn shutdown(mut self, timeout: Duration) -> void { self.tasks.shutdown(timeout) }
    fn task_stats(self) -> TaskStats { return self.tasks.task_stats() }
}

impl ErrorManager for HttpMgr {
    type TopErr = ErrReport
    fn on_err(mut self, err: ErrReport) -> void { self.errs.on_err(err) }
    fn on_trap(mut self, info: TrapInfo) -> TrapAction { return self.errs.on_trap(info) }
}

pub fn start_gateway(pool: ChunkPool) -> Result[void, HttpErr] {
    let mut http_mgr = HttpMgr.create(pool, 4, 2048)
    defer {
        http_mgr.shutdown(10.sec)
        http_mgr.destroy()
    }

    // 编译器静态展开绑定 context.mem、context.task、context.err 三个独立槽位；
    // .bmeta 依然只记录各下游函数实际触碰到的具体槽位。
    with (http_mgr) {
        return try HttpServer.listen(":8080", handle_request)
    }
}
```

延伸阅读：[隐式 `context` 与作用域依赖注入](06-context.md) · [可变值语义（MVS）与统一 Manager 内存模型](04-memory-mvs-and-managers.md) · [隐式 Context 依赖注入与无染色结构化并发](07-concurrency-and-context.md)。
