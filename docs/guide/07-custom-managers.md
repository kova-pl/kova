# 第 7 章：统一 `Manager` 架构与自定义 Mem / Task / Error 管理器

在许多系统语言或服务端框架里，内存分配器、协程池、Supervisor 和顶层错误拦截器往往是彼此割裂的四套概念。Keel 用一条统一的设计把它们收束到同一个模型里：**所有管理器都是实现标准 Manager Trait 的普通 `struct`**——没有语言特例化的「全局魔法管理器」，不引入多余的 `group` 概念，原孤立的 `Supervisor` 也统一为同时实现 `TaskManager + ErrorManager` 的标准结构体。

### 实现状态边界一览（v0.2 已实装可运行 vs v1.0 演进路线）

以下表格与 7.1–7.4 节的全部代码示例均已在 `keelc 0.2.0` 中**完整实装并通过端到端运行验证**（**354/354 Stage-1 门禁 + 5/5 自举固定点验证**，完整可运行证明见 [`tests/fixtures/custom_managers_demo.keel`](../../tests/fixtures/custom_managers_demo.keel)）；关于已锁定的 **v1.0 世界分级模态内核升级契约**（`MutIsland`/`LocalGcMgr`/`SlotMap`/`ErrorManager.decide` + `std.err.isolate` / 16B 栈上证据帧），请参见文末 [§7.5 v1.0 最终目标架构演进对照](#75-v10-最终目标架构演进对照对齐-v1-modal-kernelmd)。

| 机制 | 当前状态 | 对应实现与源码位置 |
| :--- | :--- | :--- |
| `std.mem.ArenaMgr` + `with (mem: arena)` + `E0707` 逃逸检查 | **v0.2 已实装可运行** | `std/mem/mem.keel`：绑定 `new T`、`Vec`、`HashMap` 与局部闭包 |
| `MemManager` Trait + `QuotaArenaMgr` + `PoolMgr` | **v0.2 已实装可运行** | `std/mem/mem.keel`：字节配额限制、O(1) 固定槽位池与 `with (mem: ...)` 路由 |
| `std.alloc` 字节分配器接口与三套内建分配器 | **v0.2 已实装可运行** | `std/alloc/alloc.keel`：`Allocator`、`Layout`、`AllocErr`、`FixedBufferAllocator`、`SystemAllocator`、`FaultInjectAllocator` |
| `TaskManager` Trait + `TaskMgr` + `LimitMgr` + `TaskScope` | **v0.2 已实装可运行** | `std/task/task.keel`：并发准入上限、`SpawnErr.Overloaded` 背压与有栈协程调度 |
| `ErrorManager` Trait + `ServiceErrMgr` + `StrictErrMgr` + `TrapAction.IsolateTask` | **v0.2 已实装可运行** | `std/err/err.keel`：单协程运行时 `trap` 隔离恢复、`StrictErrMgr` 致命传播与 `AnyError` 错误链 |
| 多 Trait 复合挂载 `with (http_mgr)` 静态展开三槽位 | **v0.2 已实装可运行** | 单结构体同时实现 `MemManager`、`TaskManager`、`ErrorManager`，一条 `with (http_mgr)` 同时绑定三槽位 |

## 7.0 核心铁律：普通 `struct`、显式 `destroy()` 与静态展开

无论实现哪一个 Manager Trait，所有管理器遵循相同的四条架构原则：

1. **普通 `struct` 句柄与显式 `defer mgr.destroy()`**：管理器的控制面状态、内存池或调度队列驻留于受控堆状态块中，构造时返回轻量值句柄。配合 `defer mgr.destroy()` 绑定到当前词法作用域或请求函数栈帧——`main` 持有的管理器覆盖进程全生命周期，请求函数持有的管理器覆盖单次请求；同时不阻碍 `with (mem: mgr)` 作用域之后继续调用 `mgr.used_bytes()` / `mgr.trap_count()` 进行审计。
2. **正交多 Trait 组合与 `with (mgr)` 静态展开**：单个 `struct` 既可以只实现一个 Trait（如 `QuotaArenaMgr` 只实现 `MemManager`），也可以同时实现多个 Trait（如 `HttpMgr: MemManager, TaskManager, ErrorManager`）。通过 `with (http_mgr) { ... }` 挂入上下文时，编译器在编译期检查其实现的 Manager Trait 并静态展开绑定对应独立槽位（`context.mem`、`context.task`、`context.err`），`.bmeta` 仍按函数实际触碰的槽位独立记账。
3. **显式背压与配额失败契约**：`MemManager.alloc_bytes` 超限返回 `0`（由运行时转换为受控配额 `trap`），`TaskManager.spawn_entry` 超限返回 `Err(SpawnErr.Overloaded)`，`std.alloc.Allocator.alloc` 返回 `Result[i64, AllocErr]`，不静默越界或无限膨胀。
4. **作用域级故障隔离**：通过 `with (err: err_mgr)` 挂载 `ErrorManager` 时，块内触发的受控 `trap`（如 `assert_msg(false, ...)` 或受管内存超配额）由 `on_trap(message)` 裁决：返回 `TrapAction.IsolateTask` 即刻熔断当前作用域/任务并记录故障上下文，不拖垮外层服务进程。

## 7.1 自定义内存管理器（`MemManager` Trait + `std.alloc`）

### 两层正交架构：`std.alloc` 与 `std.mem`

编写底层分配逻辑时，不需要从头封装 `malloc` / `free`。标准库将原始字节分配抽成独立的 `std.alloc`（位于 `unsafe` / 字节层，**不进入 `ContextFrame`**），上层 `std.mem.MemManager` 则专注对象生命周期、配额、槽位复用与统计：

- **`std.alloc`（v0.2 已实装可运行，354/354 门禁 + 5/5 自举固定点验证）**：提供 `Layout { size: i64, align: i64 }`（含 `Layout.of`、`is_valid`、`aligned_size`）、`AllocErr { OutOfMemory, BudgetExceeded, InvalidLayout }` 与 `Allocator` Trait：
  - `SystemAllocator`：封装宿主 `malloc`/`free` 并跟踪 `live_bytes()`，支持超过 16 字节的过对齐请求；
  - `FixedBufferAllocator`：内嵌 512 字节固定缓冲区，全程 `@no_alloc` 零堆分配（支持 `FixedBufferAllocator.create()` / `.over(buffer, capacity)`、`used()`、`remaining()`、`reset()`）；
  - `FaultInjectAllocator`：封装 `SystemAllocator` 并按 `fail_after` 计数确定性注入 `AllocErr.OutOfMemory`（`FaultInjectAllocator.failing_at(fail_after)`），用于 `keelc test` 下的 OOM 恢复验证。
- **`std.mem`（v0.2 已实装可运行，354/354 门禁 + 5/5 自举固定点验证）**：提供对象安全的 `MemManager` Trait，以及开箱即用的 `ArenaMgr`、`QuotaArenaMgr` 与 `PoolMgr`。

### `std.alloc.Allocator` 与 `std.mem.MemManager` 实装签名

```keel
// [v0.2 已实装可运行 · std/alloc/alloc.keel]
pub struct Layout {
    pub size: i64,
    pub align: i64,
}

pub enum AllocErr {
    OutOfMemory,
    BudgetExceeded,
    InvalidLayout,
}

pub trait Allocator {
    fn alloc(mut self, layout: Layout) -> Result[i64, AllocErr]
    fn free(mut self, ptr: i64, layout: Layout) -> void
}
```

```keel
// [v0.2 已实装可运行 · std/mem/mem.keel]
// 对象安全的内存管理器契约，供 `with (mem: ...)` 作用域路由 `new T` 与运行时桥接使用。
// `alloc_bytes` 返回非零字节地址，或在拒绝分配时返回 0（运行时据此触发受控配额 trap）。
pub trait MemManager {
    pub fn alloc_bytes(self, size: i64, align: i64) -> i64
    pub fn reset(self) -> void
    pub fn used_bytes(self) -> i64
}
```

### 实战示例：`QuotaArenaMgr` 与 `PoolMgr`（v0.2 已实装可运行）

`std.mem` 内置了两个完整实现 `MemManager` 的管理器，可直接通过 `with (mem: ...)` 接管 `new` 分配：

1. **`QuotaArenaMgr`**：按 `limit_bytes` 严格执行字节配额与对齐，超配额时返回 `0` 并递增 `quota_exceeded_count()`；支持 `reset()` 一次性释放并清零计数。
2. **`PoolMgr`**：O(1) 固定槽位池（`PoolMgr.create(slot_size, slot_count)`），利用空闲槽位首 8 字节维护无位图空闲链表，支持 `alloc_slot()`、`free_slot(pointer)`、`live_slots()` 与 `reset()`。

```keel
// [v0.2 已实装可运行 · 摘自 tests/fixtures/custom_managers_demo.keel]
import std.mem.{MemManager, PoolMgr, QuotaArenaMgr}

struct QuotaItem {
    value: i64,
    tag: i64,
}

struct PoolItem {
    value: i64,
}

pub fn demo_mem_managers() -> void {
    // 1. QuotaArenaMgr：路由真实 `new` 分配并强制字节配额
    let quota = QuotaArenaMgr.create(1024)
    defer quota.destroy()
    with (mem: quota) {
        let first = new QuotaItem { value: 11, tag: 1 }
        let second = new QuotaItem { value: 31, tag: 2 }
        assert_eq(first.value + second.value, 42)
    }
    assert_eq(quota.used_bytes() > 0, true)
    let rejected = quota.alloc_bytes(4096, 16)
    assert_eq(rejected, 0)
    assert_eq(quota.quota_exceeded_count(), 1)

    // 2. PoolMgr：固定槽位池分配与复用
    let pool = PoolMgr.create(64, 4)
    defer pool.destroy()
    with (mem: pool) {
        let item = new PoolItem { value: 7 }
        assert_eq(item.value, 7)
    }
    assert_eq(pool.live_slots(), 1)
    let slot = pool.alloc_slot()
    assert_eq(slot != 0, true)
    assert_eq(pool.free_slot(slot), true)
    pool.reset()
    assert_eq(pool.used_bytes(), 0)
}
```

## 7.2 自定义任务管理器（`TaskManager` Trait + `TaskMgr` / `LimitMgr`）

### 结构化调度与并发准入控制

在 `std.task` 中，任务调度由对象安全的 `TaskManager` Trait 统一抽象：

- **`TaskMgr`**：基于运行时有栈协程的原生任务管理器，提供 `TaskMgr.isolated(workers, max_tasks)`（跨核工作窃取）与 `TaskMgr.local(max_tasks)`（单核亲和）两种构造方式，以及 `TaskScope.create(mgr, deadline_ns)` 结构化作用域。
- **`LimitMgr`**：包装任意 `TaskMgr` 的并发准入限流管理器（`LimitMgr.create(inner, max_concurrent)`），通过 `CoMutex` 原子维护在途任务数 `active_count()`、`admitted_count()` 与 `rejected_count()`，超限即返回 `Err(SpawnErr.Overloaded)`。

### `TaskManager` 实装签名与 `LimitMgr` 实战示例（v0.2 已实装可运行）

```keel
// [v0.2 已实装可运行 · std/task/task.keel]
pub enum SpawnErr {
    Overloaded,
    ShuttingDown,
    Other,
}

pub trait TaskManager {
    pub fn spawn_entry(self, entry: i64, arg: i64) -> Result[void, SpawnErr]
    pub fn join_all(self, deadline_ns: i64) -> bool
    pub fn active_count(self) -> i64
}
```

```keel
// [v0.2 已实装可运行 · 摘自 tests/fixtures/custom_managers_demo.keel]
import std.task.{LimitMgr, SpawnErr, TaskManager, TaskMgr}

pub fn demo_task_limiter() -> void {
    let inner = TaskMgr.local(2)
    let limiter = LimitMgr.create(inner, 1)
    defer limiter.destroy()

    with (task: limiter) {
        // 第 1 个任务准入成功
        assert_eq(match limiter.spawn_entry(1, 0) { Ok(_) => 1, Err(_) => 0 }, 1)
        // 第 2 个任务触达 max_concurrent=1 上限，返回背压错误 SpawnErr.Overloaded
        assert_eq(match limiter.spawn_entry(2, 0) {
            Ok(_) => 1,
            Err(SpawnErr.Overloaded) => 0,
            Err(_) => 9,
        }, 0)
        assert_eq(limiter.active_count(), 1)
        assert_eq(limiter.join_all(0), true)
        assert_eq(limiter.active_count(), 0)
    }
    assert_eq(limiter.admitted_count(), 1)
    assert_eq(limiter.rejected_count(), 1)
}
```

## 7.3 自定义错误管理器（`ErrorManager` Trait + `ServiceErrMgr` / `StrictErrMgr`）

`std.err` 同时提供业务级可组合错误链（`ErrReport` 与 `AnyError`）以及运行时故障隔离管理器 `ErrorManager`：

- **`TrapAction`**：定义 `on_trap(message: String)` 的裁决结果：
  - `TrapAction.IsolateTask`（代码 `0`）：隔离当前任务 / `with (err: ...)` 作用域，记录故障信息并安全恢复到作用域外继续执行；
  - `TrapAction.Propagate` / `TrapAction.Abort`（代码 `1`）：走致命诊断退出路径。
- **`ServiceErrMgr`**：生产级故障隔离管理器，`on_trap` 递增 `trap_count()`、保存 `last_trap()`，并返回 `TrapAction.IsolateTask`。
- **`StrictErrMgr`**：严格策略管理器，记录故障后返回 `TrapAction.Propagate` 终止进程（适用于关键不变量校验场景）。

### `ErrorManager` 实装签名与单任务隔离示例（v0.2 已实装可运行）

```keel
// [v0.2 已实装可运行 · std/err/err.keel]
pub enum TrapAction {
    Propagate,
    IsolateTask,
    Abort,
}

pub trait ErrorManager {
    pub fn on_trap(self, message: String) -> TrapAction
    pub fn trap_count(self) -> i64
    pub fn last_trap(self) -> String
}
```

```keel
// [v0.2 已实装可运行 · 摘自 tests/fixtures/custom_managers_demo.keel]
import std.err.{AnyError, ErrorManager, ServiceErrMgr, TrapAction, err_new}

pub fn demo_error_manager() -> void {
    let err_mgr = ServiceErrMgr.create()
    defer err_mgr.destroy()

    with (err: err_mgr) {
        // 触发真实运行时 trap：由 ServiceErrMgr.on_trap 裁决为 TrapAction.IsolateTask
        assert_msg(false, "simulated handler panic")
        println("unreachable after isolated trap")
    }

    // 作用域外进程完好无损，并可审计拦截到的故障计数与消息
    assert_eq(err_mgr.trap_count(), 1)
    assert_eq(err_mgr.last_trap() == "simulated handler panic", true)

    // 业务错误链：ErrReport 桥接至 AnyError
    let adapted = AnyError.from_report(err_new("CONFIG", "cannot load")
        .with_ctx("note", "a, b")
        .with_ctx("phase", "startup"))
    assert_eq(adapted.code() == "CONFIG", true)
    assert_eq(adapted.format_chain() == "[ROOT] cannot load (note=a, b, phase=startup)", true)
}
```

## 7.4 三合一复合自定义管理器（`HttpMgr` · v0.2 已实装可运行）

统一 Manager 模型的组合能力在于**正交实现**：Web 框架或 RPC 框架作者可以用**单个结构体**同时实现 `MemManager`、`TaskManager` 与 `ErrorManager`，把每请求内存配额池、并发上限与单请求故障隔离打包成一个可复用的运行时构件。

通过 `with (http_mgr) { ... }` 挂入作用域时，编译器在编译期检查它实现的全部 Manager Trait，静态展开为三个独立槽位绑定（`context.mem`、`context.task`、`context.err`）：

```keel
// [v0.2 已实装可运行 · 摘自 tests/fixtures/custom_managers_demo.keel]
import std.mem.{MemManager, QuotaArenaMgr}
import std.task.{LimitMgr, SpawnErr, TaskManager, TaskMgr}
import std.err.{ErrorManager, ServiceErrMgr, TrapAction}

struct CompositeItem {
    value: i64,
}

struct HttpMgr {
    mem: QuotaArenaMgr,
    tasks: LimitMgr,
    errs: ServiceErrMgr,
}

impl HttpMgr {
    fn create() -> HttpMgr {
        let inner = TaskMgr.local(2)
        return HttpMgr {
            mem: QuotaArenaMgr.create(8192),
            tasks: LimitMgr.create(inner, 2),
            errs: ServiceErrMgr.create(),
        }
    }

    fn destroy(self) -> void {
        let mem = self.mem
        let tasks = self.tasks
        let errs = self.errs
        mem.destroy()
        tasks.destroy()
        errs.destroy()
    }
}

impl MemManager for HttpMgr {
    pub fn alloc_bytes(self, size: i64, align: i64) -> i64 {
        return self.mem.alloc_bytes(size, align)
    }
    pub fn reset(self) -> void { self.mem.reset() }
    pub fn used_bytes(self) -> i64 { return self.mem.used_bytes() }
}

impl TaskManager for HttpMgr {
    pub fn spawn_entry(self, entry: i64, arg: i64) -> Result[void, SpawnErr] {
        return self.tasks.spawn_entry(entry, arg)
    }
    pub fn join_all(self, deadline_ns: i64) -> bool {
        return self.tasks.join_all(deadline_ns)
    }
    pub fn active_count(self) -> i64 { return self.tasks.active_count() }
}

impl ErrorManager for HttpMgr {
    pub fn on_trap(self, message: String) -> TrapAction {
        return self.errs.on_trap(message)
    }
    pub fn trap_count(self) -> i64 { return self.errs.trap_count() }
    pub fn last_trap(self) -> String { return self.errs.last_trap() }
}

pub fn demo_composite_http_mgr() -> void {
    let http_mgr = HttpMgr.create()
    defer http_mgr.destroy()

    // 一条 with (http_mgr) 同时静态绑定 context.mem、context.task、context.err 三槽位
    with (http_mgr) {
        let item = new CompositeItem { value: 99 }
        assert_eq(item.value, 99)
        assert_eq(match http_mgr.spawn_entry(1, 0) { Ok(_) => 1, Err(_) => 0 }, 1)
        assert_eq(http_mgr.join_all(0), true)
        assert_msg(false, "composite boom")
    }
    assert_eq(http_mgr.used_bytes() > 0, true)
    assert_eq(http_mgr.trap_count(), 1)
    assert_eq(http_mgr.last_trap() == "composite boom", true)
}
```

## 7.5 v1.0 最终目标架构演进对照（对齐 `v1-modal-kernel.md`）

为保持文档诚实，上文 7.1–7.4 节如实展示 **v0.2 当前可直接编译运行**的真实 API；而在已定稿的 **[Keel v1.0 世界分级模态内核最终规范](../design/v1-modal-kernel.md)** 中，三大 Manager 契约将在 Stage-1 Typed HIR 落地后按以下清晰路径升级（不破坏统一多 Trait `with (mgr)` 组合哲学）：

| 维度 | v0.2 当前已实装基线 | v1.0 已锁定最终架构契约 |
| :--- | :--- | :--- |
| **`MemManager` 与孤岛模态** | `with (mem: arena)` + `QuotaArenaMgr` / `PoolMgr` + `E0707` 检查 | 升级为封装孤岛 `m.with_mut` / `m.with_ref` + 三点引用格（`ref mut`/`ref frozen`/`ref`，纯 8B 零代际校验）+ 0%-RC 24B `String` + 显式 `evacuate` + 可选静默单岛微 GC **`LocalGcMgr`**；复用池由裸指针 `PoolMgr` 迁移为 **`SlotMap[Tag, T]` + 8B `Handle[Tag]`**；底层标准库用 `UnsafeCell[T]` 替代 `handle: i64` 胶水句柄 |
| **`ErrorManager` 与故障隔离** | `on_trap(message: String) -> TrapAction` + `siglongjmp` 过渡实现（受限于 `E0220` 不可挂起） | 正式砍除历史 `on_err`，收敛为 **`@no_suspend fn decide(self, info: TrapInfo, holding_shared_lock: bool) -> TrapDecision`**（强类型 `TrapKind` 区分 `QuotaExceeded` 413/429 与内部缺陷 500 + `[8]usize` PC 快照）；`with (err: mgr)` 保持类型透明，捕获边界显式调用崩溃净洁的 **`std.err.isolate[T: ModeCrossing]`**，底层切换至纤程级 `cleanup_top` 用户态恢复（完整执行 `defer`/`errdefer`/`using`/`TaskScope.join()` 且解除挂起限制） |
| **`TaskManager` 与并发内存** | `TaskMgr` / `LimitMgr` + `TaskScope` | `task.scope` 父岛降级为 `TempRo`，子任务持有私有 `MutIsland[C]` 并支持 `ArenaIsland.adopt(move child)` O(chunks) 归并；粘滞电平触发取消 + `io_uring` `@unique IoBuf` 孤儿 CQE 回收 |
| **`with (...)` 运行时与扩展策略** | 动态槽位表 | 统一 `DomainSlot` / `ScopedSlot` + 16 字节零堆栈上证据帧（兼容 `@no_alloc`）+ 逃逸闭包 `AttenuationCap`；软水位监控、熔断器、重试/重启策略保持在用户态 `std` 结构体，不塞进核心 Trait |

延伸阅读：[Keel v1.0 世界分级模态内核最终规范](../design/v1-modal-kernel.md) · [隐式 `context` 与作用域依赖注入](06-context.md) · [可变值语义（MVS）与世界分级模态内存模型](04-memory-mvs-and-managers.md) · [隐式 Context 依赖注入与无染色结构化并发](07-concurrency-and-context.md)。
