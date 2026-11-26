# 第 6 章：隐式 `context` 与作用域依赖注入

后端服务天然存在大量横切依赖：内存池、时钟、追踪 Span、租户身份、超时截止与取消信号。如果把它们逐一写进每个业务函数的形参列表，调用签名会迅速膨胀；如果退回到进程级全局可变单例，又会毁掉并发隔离与测试确定性。

Keel 的解法是语言内置的**编译期受控依赖注入载体 `context`**：调用点保持签名干净，同时所有触碰过的槽位都会进入 `.bmeta` 公共语义摘要并接受 `@pure`、域锁定与单调收紧静态校验。

> **实现状态说明**：`with (mem: arena)`、`with (KEY: val)`、`with (mem: arena, KEY: val)` 多槽位同块绑定、`context.get(KEY) orelse ...`、`@domain_entry`、业务中途禁止重绑域级槽位（`core_i6_neg_domain_rebind`）、`.bmeta` 上下文效果记录与 `@pure` 禁读检查为 **当前 v0.2 已实装**；`deadline` / `budget` / `fs` 完整单调收紧引擎及域级 `io` / `net` / `rng` 全量引导装配为 **语言规范契约 · 演进中**。

## 6.1 双层 `ContextFrame` 与全部 13 个内置槽位

逻辑上每个协程携带双层只读上下文帧 `ContextFrame = (DomainScope, TaskScope)`。`context` 在业务代码中是**只读视图**，静态禁止对 `context.xxx = ...` 原地赋值，只能通过词法块 `with (...) { ... }` 派生并在出块时自动恢复调用方视图（语言不提供 `using` 关键字）。

| 槽位 | 归属层级 | 职责说明 | 重绑 / 派生规则 | 当前状态 |
| :--- | :--- | :--- | :--- | :--- |
| `mem` | 域根默认 + `TaskScope` 派生 | 当前默认 `MemManager`（决定 `new T` 与作用域容器归属） | 入口装配根池；业务内允许 `with (mem: sub_mgr)` 切换局部池 | `with (mem: arena)` **v0.2 已实装**；自定义 Trait *演进中* |
| `task` | 域根默认 + `TaskScope` 派生 | 任务派生器 Spawner（决定 `spawn` / `task.scope` 投递目标池） | 与 `CurrentCarrier` 解耦；入口装配根池，局部可派生子池 | 语法与语义 *演进中*；v0.2 显式传 `TaskMgr` |
| `err` | 域根默认 + `TaskScope` 派生 | 协程边界错误与故障接管器（`ErrorManager`） | 入口装配根兜底，边界可派生业务 `ErrorManager` | *语言规范契约 · 演进中* |
| `io` | `DomainScope`（锁定） | 底层异步调度引擎 `IoEngine`（`io_uring` / `epoll` / `kqueue` / `SimIo`） | 仅运行域入口装配，业务代码不直接操作，中途禁止重绑 | 域锁定校验 **v0.2 已实装**；引擎接入 *演进中* |
| `fs` | `DomainScope` + 单调收窄 | 文件系统能力（`OsFs` / `SimFs`） | 禁止中途更换底层引擎类型；允许 `with (fs: sub_dir)` 或 `read_only()` 单调收窄 | *语言规范契约 · 演进中* |
| `net` | `DomainScope`（锁定） | 网络能力（`OsNet` / `SimNet` / `TestDomain` 默认 `DeniedNet`） | 仅运行域入口装配，与 `keel.mod` 白名单隔离，中途禁止重绑 | *语言规范契约 · 演进中* |
| `clock` | `DomainScope`（锁定） | 系统时钟 / 仿真时钟（`SystemClock` / `ManualClock`） | 仅 `main` 或 `@domain_entry` 装配，业务中途禁止重绑 | 域锁定校验 **v0.2 已实装**；`ManualClock` *演进中* |
| `rng` | `DomainScope`（锁定） | 随机源（`OsRng` / 确定性种子 RNG） | 仅运行域入口装配，中途禁止重绑 | 域锁定校验 **v0.2 已实装**；`OsRng` 注入 *演进中* |
| `deadline` | `TaskScope`（单调收紧） | 任务截止时刻（单调钟绝对时刻；入块换算相对时长 `250.ms`） | 仅允许取 `min(父截止, 新截止)`，绝不顺延 | *语言规范契约 · 演进中* |
| `budget` | `TaskScope`（单调收紧） | 内存晋升与资源配额账本 | 子块只能收紧额度，子池分配计入父级总额度 | *语言规范契约 · 演进中* |
| `trace` | `TaskScope`（派生子 Span） | 分布式追踪与结构化日志 Span | 离开 `with` 块时由编译器内建作用域守卫自动结束 Span | *语言规范契约 · 演进中* |
| `cancel` | `TaskScope`（取消树节点） | 结构化取消状态 `CancelState` | 自动链接父取消树；仅可显式 `.shielded(timeout: ...)` 或挂入 `CancelSource.token()` | *语言规范契约 · 演进中* |
| `Key[T]` | `TaskScope`（强类型扩展） | 框架或业务自定义只读请求环境（如租户、鉴权主体、TraceID） | 内层遮蔽外层、出块恢复、同帧禁止重复绑定同一 `Key[T]` | **当前 v0.2 已实装** |

## 6.2 `DomainScope` 域级锁定 vs `TaskScope` 词法派生

Keel 严格区分「运行域基础设施」与「单任务请求视野」，防止业务函数在调用链中途偷偷替换时钟、网络或 I/O 引擎造成状态串台：

### 1. 域级锁定（`DomainScope` · 当前 v0.2 已实装）

`io`、`net`、`clock`、`rng` 及根级管理器只允许在运行域入口（`main`、测试入口、仿真节点或显式标注 `@domain_entry` 的受控边界）一次性装配。普通业务函数尝试中途重绑域级槽位会被编译器直接拒绝（对应一致性测试 `core_i6_neg_domain_rebind.keel`）：

```keel
// 普通函数尝试重绑域级槽位 clock -> 编译期报错
fn bad_middle() -> void {
    with (clock: 2) {}
}

// 显式运行域入口允许创建隔离的新域视野，退出后自动恢复外层域
@domain_entry
fn mock_domain() -> void {
    with (clock: 2) {
        assert_eq(context.clock orelse 0, 2)
    }
}

fn main() -> i64 {
    with (io: 10, clock: 20, rng: 30) {
        assert_eq(context.clock orelse 0, 20)
        mock_domain()
        assert_eq(context.clock orelse 0, 20) // 退出 mock_domain 后外层保持 20
    }
    return 0
}
```

运行域在启动与退出时遵循确定性逆序关闭协议（规范 §3.1）：

```text
引导构造：根 MemManager -> io / fs / net / clock / rng -> 根 ErrorManager -> 根 TaskManager
逆序收尾：停止接纳新任务 -> 取消并排空 TaskManager 协程及在途 I/O -> 刷写 trace -> 销毁 io / clock / rng -> 销毁根 MemManager
```

### 2. 任务级派生与单调收紧（`TaskScope`）

请求入口或子作用域通过 `with (...) { ... }` 派生新帧，出块自动恢复调用方视图。对于权限与限额类槽位，规范强制**单调收紧（Monotonic Attenuation）**（*语言规范契约 · 演进中*）：

- **`deadline`**：`with (deadline: 250.ms)` 在入块瞬间换算为 `now + 250ms` 并与父级截止取较早者，重试不会顺延截止时刻。
- **`budget`**：子作用域与子管理器只能收紧配额上限，不得突破父级总额度。
- **`fs`**：允许通过 `with (fs: sub_dir)` 或 `with (fs: dir.read_only())` 缩窄目录视野或降为只读，但禁止中途将 `SimFs` 切换成 `OsFs`。

## 6.3 强类型自定义键 `Key[T]` 与多槽位同块绑定（当前 v0.2 已实装）

自定义扩展上下文统一使用具名强类型键 `const KEY: Key[T] = Key[T] {}`（早期的 `@context_value` 注解已在 v0.2 正式退役并静态拒绝）。相比基于类型名隐式查找，`Key[T]` 允许为同一载荷类型声明多个独立键、消除冲突，并精确进入 `.bmeta` 依赖摘要。

下面是一段在 `keelc 0.2.0` 中可直接通过并运行的完整示例（基于 `tests/pass/order_service.keel`）：

```keel
package app.order

import std.mem.{ArenaMgr}

pub struct RequestTrace {
    pub trace_id: String,
    pub tenant_id: u64,
}

const REQUEST: Key[RequestTrace] = Key[RequestTrace] {}

@pure
pub fn calc_total(price: i64, qty: i64) -> i64 {
    return price.checked_mul(qty) orelse 0
}

fn current_tenant_id() -> u64 {
    let trace = context.get(REQUEST) orelse RequestTrace { trace_id: "anon", tenant_id: 0 }
    return trace.tenant_id
}

pub fn handle_order(price: i64) -> i64 {
    let arena = ArenaMgr.create(64 * 1024)
    defer arena.destroy()

    // 在同一个 with 块中同时绑定 mem 与强类型 Key[T]
    return with (mem: arena, REQUEST: RequestTrace { trace_id: "req-1", tenant_id: 7 }) {
        assert_eq(current_tenant_id() as i64, 7)

        // 内层块可以遮蔽同一 Key，出块后自动恢复为外层的 tenant_id = 7
        with (REQUEST: RequestTrace { trace_id: "req-1-sub", tenant_id: 99 }) {
            assert_eq(current_tenant_id() as i64, 99)
        }

        assert_eq(current_tenant_id() as i64, 7)
        calc_total(price, 2)
    }
}
```

`Key[T]` 遵循四条静态规则：

1. **`context.get(KEY)` 始终返回 `Option[T]`**：调用方必须用 `orelse` 或 `match` 显式处理未绑定情形，绝无空指针解引用。
2. **内层遮蔽、出块恢复**：嵌套 `with (REQUEST: ...)` 只覆盖内层视图，不影响同级其他键（如外层绑定的 `TENANT` 依然可见）。
3. **同帧禁止重复绑定同一键**：`with (REQUEST: a, REQUEST: b)` 在编译期直接报错，防止复制粘贴导致的隐式覆盖。
4. **低查找成本与去虚化**：在 Apple M2 Max 跨语言基准 B5（500 万次迭代，`cbf13a4`）中，Keel `-O3` 下的隐式 `Key[i64]` 查找耗时 `9.72 ms`（约 `1.94 ns`/次）。

## 6.4 `.bmeta` 公共摘要、`@pure` 隔离与闭包传递规则

隐式 `context` 不是不可追踪的全局状态，编译器对它的约束贯穿跨包增量构建与高阶函数：

1. **`.bmeta` 自动记录实际触碰的槽位（当前 v0.2 已实装）**：即使函数源码签名中未列出 `context`，编译器仍会沿调用图精确汇总该函数触碰的内置槽位与 `Key[T]` 并写入 `.bmeta` 公共语义摘要；借助 `keelc check --emit-bmeta` 或 `keelc inspect` 可直接查询任意函数的隐式依赖清单。
2. **`@pure` 静态禁止读取 `context`（当前 v0.2 已实装）**：标有 `@pure` 的函数与函数类型静态禁止触碰 `io`、`fs`、`net`、`clock`、`rng`、`deadline`、`trace` 或任意自定义 `Key[T]`，且 `@pure` 自动蕴含 `@no_suspend`。纯领域计算逻辑因此保持无环境耦合、易于单测。
3. **闭包按调用点传递 `context`**：普通闭包**绝不隐式捕获创建点的 `TaskScope`**，而是在每次被调用时接收调用方当前的 `ContextFrame`。并发入口（如 `TaskScope` / `Supervisor`）则在启动子任务前先建立目标任务帧，再执行闭包体。

## 6.5 工程红线：什么该进 `context`，什么必须显式传参

| 类别 | 应该放进 `context`？ | 原因与工程实践 |
| :--- | :--- | :--- |
| `mem` / `task` / `err` 管理器、`clock` / `fs` / `net` / `rng` | **是（内置槽位）** | 横切基础设施，由运行域与请求边界统一装配，支持测试替换与确定性仿真 |
| `deadline` / `cancel` / `trace` / `budget` | **是（内置槽位）** | 随调用树向下传递并单调收紧，同步原语与 I/O 自动订阅 |
| 只读请求元数据（`RequestTrace`、`AuthPrincipal`、`TenantId`） | **是（`Key[T]`）** | 贯穿整条调用链的只读环境值，显式传参纯属噪声 |
| 数据库事务 `mut tx: DbTx`、锁守卫 `MutexGuard` | **绝对禁止** | 直接决定数据一致性边界与加解锁顺序，必须在函数参数与词法作用域中 100% 显式可见 |
| 业务通道 `Channel[T]`、领域服务 / Repository 实例 | **不建议（显式传参）** | 明确模块数据流向与依赖拓扑，避免把 `context` 退化成隐式服务定位器（Service Locator） |

关于如何将自定义内存管理器、任务管理器与错误管理器挂入 `context.mem` / `context.task` / `context.err`，请继续阅读 [第 7 章：统一 Manager 架构与自定义扩展](07-custom-managers.md)。
