# Kovar 语言架构与工程设计规范（v0.1 基准 · v0.4.2 语法统一）

Kovar 面向高并发、多租户服务端应用与云基础设施。语法规则和示例采用 [RFC-0012](rfcs/0012-syntax-unification.md) 的 v0.4.2 目标语法，实施进度与兼容写法见 RFC 第 7 节。语法产生式和附着规则分别见[文法规范](keel_v0.1_grammar.md)与[注解规范](keel_v0.1_annotations_spec.md)。

> **v1.0 最终架构定稿（2026-11-27 权威收敛）**：本文档中的早期 v0.1 草案现已统一收敛至 **[Kovar v1.0 世界分级模态 `MemManager` 内核最终架构规范 (`docs/design/v1-modal-kernel.md`)](design/v1-modal-kernel.md)**。核心定稿包括：确立 **AI Agent 为默认第一代码作者**、**R1–R7 七条黄金法则**（封装孤岛激活 `with_mut`/`with_ref`、三点引用格 `ref mut`/`ref frozen`/`ref`、0%-RC 24B German `String`/`Bytes` + 冷 Slab `AnyError` + 显式 `evacuate`、移除正常 8B `ref` 运行期代际检查与 `RefCell`、复用池统一 `SlotMap[Tag, T]`、可选静默单岛微 GC `LocalGcMgr`、`using` + `errdefer` + 纤程 `cleanup_top` 用户态恢复、`io_uring` `@unique IoBuf`、`@effects_of`、`ErrorManager.decide` + 崩溃净洁 `std.err.isolate`、粘滞电平取消与 `DomainSlot`/`ScopedSlot`）、**砍除清单**（默认 VWT 共享泛型字典、`gen fn`、`ErrorManager.on_err`、假 `@derive(copy_from)` 等）、**三层透明替代 Spring AOP** 以及 **Stage-1 Typed HIR P0 优先底座**。正文相关章节及 §14.1 已同步对齐。

## 1. 核心定位与跨语言坐标系

### 1.1 面向后端开发的目标与取舍

Kovar 希望同时改善开发反馈速度、安全约束与资源可控性。下表用于比较设计关注点，不是性能排名；具体表现取决于实现、版本、库与工作负载。Kovar 一栏描述目标，尚未代表已实现或已测量的结果。

| 维度 | Go | Rust | 现代 C++ | Zig | Java | Kovar（目标象限） |
| :---- | :---- | :---- | :---- | :---- | :---- | :---- |
| 内存与并发安全 | 运行时内存安全；共享可变状态仍需同步 | 所有权、借用检查与受控不安全边界 | 资源管理惯例、库与动态检查共同约束 | 显式资源管理与运行时安全检查 | 运行时内存安全；并发访问仍需同步 | MVS、对象有效性与资源协议共同检查 |
| 抽象与元编程 | 接口、泛型与外部代码生成 | Trait、ADT 与过程宏 | 模板、Concepts 与反射演进 | comptime 与显式类型元编程 | 接口、泛型与运行时工具 | Trait、受控 comptime 与可查询契约 |
| 并发模型 | Goroutine；任务生命周期由应用组织 | async 生态与所有权规则组合 | 协程与并发库共同提供运行模型 | 显式 I/O 与调度接口 | 线程、虚拟线程与并发库 | 有栈协程、结构化任务与明确取消协议 |
| 尾延迟关注点 | GC、分配、调度与阻塞路径 | 释放成本、分配、锁与调度 | 分配、释放、异常与同步路径 | 分配器、I/O 与资源释放策略 | GC、JIT、调度与阻塞路径 | 管理器预算、回收积压、取消与清理成本 |
| 构建与产物策略 | 包编译与构建缓存 | 单态化、优化及增量缓存 | 头文件/模块、模板与链接 | 编译期求值、后端与增量构建 | 字节码构建与运行时编译 | 定义点受检单态化、`.bmeta` 头部契约与有界 CAS |

### 1.2 明确的设计非目标（Non-Goals）

1. 不以裸机内核与微控制器（MCU）为首要目标：Kovar 默认提供任务调度、I/O、资源清理与对象管理运行时。运行时体积与常驻内存须在原型完成后测量，不预先承诺固定 KB 数值。
2. 不追求任意语法扩展：保留统一、可解析的语法，通过类型化注解与受控 comptime 支持派生。编译期执行同样需要输入依赖、资源预算与来源追踪，不能仅因取消外部宏系统就视为零成本。
3. 不以任意带环可变引用图的零成本静态证明为目标：优先使用受控借用、稳定句柄与标准库容器；不把通用跨结构体生命周期参数作为当前设计方向。嵌入借用、循环共享对象与句柄失效的具体规则仍需明确。

设计判断：服务端程序存在请求、连接、缓存和后台任务等多种存活范围，语言应帮助开发者表达它们之间的访问与保留关系。减少所有权推理负担是目标，但不能假设全部对象共享请求边界，也不能仅靠移除追踪式 GC 推出零抖动。

### 1.3 面向 AI coding 的整门语言设计

Kovar 将 AI coding 视为主要开发方式之一。设计应让开发者与 Agent 能查询真实接口、组合标准能力、进行局部修改，并由检查器给出可定位、可修复的反馈。该目标贯穿语法、类型、借用、错误、效果、标准库、模块与执行模式；Manager 只是其中一个实例。
减少隐式语义分支、提供稳定公共契约、保留生成代码来源，并建立“查询—修改—检查—测试”的工具闭环。具体规范与验收指标见第 13 章。

## 2. 语法与前端词法规范

### 2.1 跨语言取舍准则

* **取自 Zig**：切片修饰符（`[]T` 只读切片、`[]mut T` 可变切片）、显式错误短路关键字 `try`，以及统一的编译期关键字 `comptime`。
* **取自 Go 与 Mojo**：使用方括号 `[T]` 表达泛型参数与实例化，替代 C++ / Rust 的尖括号。
* 取自 Rust：顶层具名类型声明（struct / enum / trait）、带载荷的代数数据类型与穷尽 match、Option[T] 的 Some / None 思路、预导入代数类型 Option[T]（Some / None）与 Result[T, E]（Ok / Err，支持 OrderErr \| DbErr 结构化错误联合）、结构体展开更新（..base）及代码块末尾表达式。Kovar 在方案 A 下使所有 struct / enum 默认即为纯值语义，并结合显式 ref T 与 @unique 独占资源。
* **声明修饰与注解**　`pub`、`extern "C"`、`async` 等关键字控制可见性、签名、ABI 或执行方式。效果、优化、布局、诊断与测试发现统一使用 `@name(...)`。先写 `///`，再垂直堆叠注解，一行一个，无空行接声明。修饰顺序为 `pub extern "C" async fn`，能否组合由语义检查决定。同行注解在恢复解析后报错，`keelc fmt` 自动拆行。

### 2.2 核心文法示例

```
package order.service

import std.time.Duration
import infra.http.{HttpRequest, HttpResponse}

struct OrderItem: Json {
    sku: String,
    qty: u32,
    note: Option[String] = None,
}

enum PayStatus {
    Pending,
    Paid(tx_id: u64, at: i64),
    Failed(reason: String),
}

@pure
fn with_extra_qty(item: OrderItem, delta: u32) -> OrderItem {
    return OrderItem { qty: item.qty + delta, ..item }
}

fn summarize(item: OrderItem, status: PayStatus) -> String {
    let tag = match status {
        .Pending => "waiting",
        .Paid(tx_id, _) => "ok:" + tx_id.to_str(),
        .Failed(r) => r,
    }
    let memo = item.note ?? "none"
    return f"{tag}/{memo}"
}

struct Address { city: String }
struct Customer { address: Option[Address] }

fn city_label(customer: Option[Customer]) -> String {
    return customer?.address?.city ?? "unknown"
}
```

示例中的 `..item` 提供其余字段的值。结构体更新最多有一项 `..base`，其后只可跟尾逗号。
Lexer 记录物理换行，解析器在可结束的位置决定 ASI。目标 Pratt 循环允许 `catch` 和 `??` 在下一行续接；当前 Stage-1 的跨行例外为 `catch` 和 `orelse`。显式分号结束语句。嵌套 `/* ... */` 保留物理行号并诊断未闭合开标记。关键字分类及中性方括号后缀见[文法规范](keel_v0.1_grammar.md)。

`lazy import` 声明延迟导入，顶层不可变 `let KEY: Key[T] = Key[T] {}` 定义上下文键。`comptime if` 用编译期整数的 `==` / `!=` 选择分支。前缀 `*p` 表示裸指针解引用，遵守 `unsafe` 边界。`if let` 在表达式位置须提供 `else` 和兼容分支值。`while let` 每轮重新求值，匹配失败即退出循环。结尾表达式、布尔短路与块级清理规则仍适用于这些控制流。

### 2.3 局部可读性与一致表达

同类操作采用一致的参数、返回值和错误形状；避免依赖远处隐式转换或开放式重载才能理解一个调用。可能改变状态、转移责任、保留对象或产生副作用的操作，应在语法或可查询契约中明确。
解析器与语言服务需支持未完成代码，尽量保留有效子树并抑制派生错误。格式化、符号查询、重命名与结构化诊断应共享同一份语法及语义模型。

## 3. 内存模型：全局 Manager、受管对象与可变值语义

### 3.1 统一 Manager 契约、栈守卫驱动生命周期与上下文继承

Kovar 严格践行**“栈上皆局部值（let），堆上皆归 Manager（mgr）”**的统一内存铁律：语言不存在游离于 Manager 之外的裸堆指针或孤立堆所有权容器，也不再人为割裂“全局魔法 Manager”与“子 Manager”——**所有管理器均为实现标准 Manager Trait 的普通 struct**，且不引入冗余的 group 概念（不同生命周期批次直接由不同 Manager 实例表达）。

1. **正交可组合的 Manager Trait 家族（对齐 v1.0 R1–R7）**：所有管理器均为普通 struct，不引入冗余的 group 概念或孤立的 Supervisor 特例。管理器按需实现一个或多个正交的标准能力 Trait：（1）**MemManager（世界分级模态内存孤岛能力）**：负责 `ArenaMgr`/`MutIsland`、`FrozenIsland` 与可选静默单岛微 GC `LocalGcMgr` 的类型化分配（支持 `@mgr_accepts(...)` 准入约束）、`destroy(mut self)` 与 `stats(self) -> MgrStats`；v1.0 **废除 `MemManager.validate`** 与正常 8B `ref` 上的运行期 64KB 代际检查（安全性由 R1 封装激活 `with_mut`/`with_ref` 与静默关闭数学证明，跨孤岛深拷由显式 `Evacuable` / `scratch.evacuate(dto)` 承担，复用对象池统一使用 `SlotMap[Tag, T]` + 8B `Handle[Tag]`）；（2）**TaskManager（协程托管能力）**：池化有栈协程 spawn、并发配额背压（`Result[void, SpawnErr]`）、并发契约模式（`.local` 单核亲和、`.isolated` 跨核独立子池、`.shared_sync` 同步共享）与优雅关停（Supervisor 统一为实现 `TaskManager` + `ErrorManager` 的标准 struct）；（3）**ErrorManager（受控故障决策能力）**：v1.0 **砍除 `on_err`**（预期业务错误统一由对称 `Result[T, E]` + `try` 显式流转），仅保留 `@no_suspend fn decide(self, info: TrapInfo, holding_shared_lock: bool) -> TrapDecision`，与崩溃净洁单任务隔离原语 `std.err.isolate[T: ModeCrossing]` 配合使用。通过 `with (http_mgr) { ... }` 挂入 `context` 时，编译器静态展开绑定对应独立槽位（`context.mem`、`context.task`、`context.err`），且 `with` 仅压入 16 字节零堆栈上证据帧。上述核心标准 Trait 的 v1.0 精确签名见附录 A.9。
2. **“本体在堆、守卫在栈”与跨协程 move 移交**：Manager 的内存池与元数据驻留于堆上，创建时在当前协程栈帧返回不可复制的轻量栈守卫（Owner Guard），栈帧退出时自动触发 `destroy()`（`main` 栈帧持有的守卫自然覆盖进程全生命周期，请求函数栈帧持有的守卫自然覆盖单次请求）。若需提前初始化长连接 `conn_mgr` 并交给连接协程长期存活，在挂入 `with` 借用前直接将 8 字节栈守卫显式 `move` 入目标协程栈帧即可安全转移销毁责任（处于 with 活跃借用期内静态禁止 move）。每个协程的 context 必定持有有效的默认内存托管槽位 context.mem（运行域入口经 with (...) 装配域级根默认 mem / task / err 管理器，局部经 with (mem: sub\_mgr) 或 with (sub\_mgr) 派生切换当前默认分配目标，子 Manager 配额记入父级/域级预算账本）。运行域装配前由运行时受信任引导分配器按声明顺序构造根管理器及 io / clock / rng 基础设施，任一组件初始化失败则按逆序销毁已构造组件；进程或运行域正常退出时严格按‘停止接纳新任务 → 取消并排空 TaskManager 协程及在途 I/O → 刷写 trace → 销毁 io / clock / rng → 销毁根 MemManager’的逆序依赖收尾。main 返回未捕获业务错误或发生根级未恢复 trap 时，在完成运行域逆序收尾与诊断输出后映射为非零进程退出码；配合第 12.1 节禁止未受控模块级可变全局变量规则，模块顶层仅允许编译期 const / comptime 常量求值，不提供绕过 context 执行副作用的运行期包级 init() 初始化函数。

### 3.2 可变值语义与访问契约

3. **std.alloc 底层字节/页分配器与 std.mem 受管对象管理器两层正交架构（关联** [Issue \#29](https://github.com/jihuayu/keel/issues/29)**）**：上层 std.mem（MemManager）面向业务代码与 context.mem 提供安全受管对象生命周期、代际/借用守卫、多租户配额与 O(1) ArenaMgr.destroy()；底层 std.alloc（unsafe 边界，显式返回 Result[..., AllocErr]）专注原始字节分配（Allocator：alloc / try\_resize / realloc / free）与固定对齐页池管理（PageAllocator / 64KB 对齐 ChunkPool：提供 MADV\_FREE / MADV\_DONTNEED 懒回收与收尾超时 freeze\_chunk 页冻结隔离）。v0.1 默认生产字节分配器静态内嵌 mimalloc（利用一等隔离堆 mi\_heap\_t 映射 MemManager 实例，保持单二进制零外部动态库依赖），同时内置 SystemAllocator（兼容 ASan/TSan）、栈上零堆 FixedBufferAllocator（服务 @no_alloc）与确定性故障注入 FaultInjectAllocator（服务 keel test OOM 恢复验证）；std.alloc 不单独进入 ContextFrame，在运行域引导阶段注入根 MemManager 与协程池。
4. Kovar 保留可变值语义（MVS）方向，当前草案以三种参数访问契约为基础；完整规则须覆盖别名、嵌套调用、回调和协程挂起。
   * 只读借用（fn read(u: User)）：沿用当前草案的默认参数方向，在借用有效期间限制会破坏该视图的写入或回收。按值还是按地址传递属于 ABI 决策，不以固定的“两机器字”阈值定义语言语义。
   * 独占可变借用（fn update(mut u: User)）：声明端与调用端标记 mut，检查器验证冲突访问不能同时发生。受管对象、容器元素与内部可变类型也须定义一致的访问或同步契约，不能通过全局 Manager 绕过别名约束。
   * 所有权转移（fn consume(move u: User)）：显式转移相应责任并使源绑定不可继续使用；转移值本身不会自动延长其可达存储的有效期。移动后重新初始化、析构与错误路径的规则需一并定义。
5. **纯值聚合类型（`struct` / `enum`）与世界分级模态引用（`ref mut T` / `ref frozen T` / `ref T`）（v1.0 R1–R4 定稿）**：
   * **纯值语义（Pure MVS）**：所有 `struct` / `enum` 默认皆为纯值（`let` 绑定不可重赋值，`let mut` 为无别名独占可变值），**彻底移除 `@value` 注解**。纯数据性质（`Copy`、`Send + Share`、`ModeCrossing`、无浮点时的结构 `Eq`/`Hash`）由字段结构自动推导；包含任意 `@unique` 字段时自动传播不可复制 `move` 语义。**`String` / `Bytes` 采用 0%-RC 24 字节 German 布局**（`SSO <= 23B` | `STATIC_LITERAL` | `ISLAND_PTR` 归属当前 `context.mem` 孤岛，全链路零原子引用计数，保护 `ArenaMgr.destroy()` 纯 O(1) 复位与 `freeze()` O(1) 深度冻结），`String` 强制维持合法 UTF-8 编码不变量。边界错误容器 `AnyError` 采用分离式不可变移动专用（Move-Only）冷 Slab 数据包（`ModeCrossing`，禁止嵌入 `ArenaMgr` 结构体，跨临时池通过 `try` 零悬垂传播）。
   * **三点模态引用格与纯 8 字节指针（零运行期代际/RefCell）**：由 `new T { ... }` 分配的受管堆引用遵循三点能力格 **`ref mut T <: ref T`** 与 **`ref frozen T <: ref T`**（普通 `ref T` 为通用只读超类型且**静态禁止存入堆字段**，一个函数体通吃所有模态，彻底免写 `<'a>`）。物理表示上统一为**纯 8 字节非空指针**（`Option[ref T]` 享全零空位压缩；**彻底移除正常路径的 64KB Chunk 代际校验与隐式 `RefCell`**，调试诊断由 `--sanitize=mem` 承担）。原始 `ref mut T` / `ref T` 仅存在于词法 `m.with_mut(|root: ref mut Root| -> R)` 或 `m.with_ref(...)` 块内（`R: ModeCrossing`），退出 `}` 即静态静默证明 0 条外部裸 `ref` 存活；块内原生允许协程 I/O 挂起与跨核迁移（`LocalMut: Send + !Sync`）。持久跨岛不可变边通过 `m.import(&frozen_cfg)` 持有岛级 `Arc[FrozenIsland]`（严格无环 DAG，0 单对象 RC）。
   * **显式 `evacuate`、`SlotMap` 与 `@view` 栈视图**：需要把含 `String`/`Bytes`/`Vec`（`Evacuable`）的 DTO 从临时 `scratch` 孤岛带出到外层池时，显式调用 `scratch.evacuate(dto)`（绝无隐式静默深拷贝）。复用型对象池与带环可变图统一使用标准库 `SlotMap[Tag, T]` + 8 字节代际索引 `Handle[Tag]`。普通 `struct` 静态禁止直接内嵌裸局部借用切片 `[]T` / `[]mut T`；`@view struct` 与 `@borrow` 严格收窄至底层 `@no_alloc` 零拷贝栈解析路径；显式 `move` 仅强制用于 `@unique` 资源/守卫（配合 `using let` 移动撤防槽位）与消费参数。
6. **零 null 的代数可选类型 `Option[T]`、`Option[ref T]` 与 `Handle[T]`**：源语言不提供 `null` / `nil` 字面量，可选值统一使用预导入的 `Option[T]`（`Some(T)` 与 `None`）。`Option[T]` 表示是否存在一个 `T` 值；`Option[ref T]` 可通过空位压缩表示受管引用身份的缺失；而标准库 `SlotMap[V]` 中的 8 字节代际索引句柄 `Handle[T] { index: u32, non_zero_gen: NonZeroU32 }` 属于绑定显式 `SlotMap` 表的纯值键，即使查询失败返回 `None`，`Some(h)` 本身仍代表一个存在的 `Handle[T]` 值（不可自动折叠为 `None`）。`match` 与 `if let Some(v)` 默认只读借用载荷，`if let Some(mut v)` 为独占可变借用；外部 `@unique` 资源句柄采用幂等 `close(mut self)` 配合置 `None` 释放。

### 3.3 栈构造（`let`）与显式堆创建（`new` / `new(mgr)`）

为确保重构安全与生命周期透明，Kovar 严格区分栈构造与显式堆分配（详见 §3.7 方案 A）：

8. **纯栈局部构造（`let` 字面量）**：`let item = OrderItem { ... }` 永远在当前栈帧或寄存器中构造，随词法作用域进出确定性销毁，零堆分配介入。
9. **显式 `new` 放置（无隐式自动领养）**：`new T { ... }` **始终**在当前 `context.mem` 中分配并产出 `ref T`（将嵌套 `new T { ... }` 提取为独立 `let x = new T { ... }` 绑定绝不会静默改变归属 `MemManager`）。若需在特定目标管理器中分配，必须显式使用 `with (mem: target_mgr) { ... }` 或 `new(target_mgr) T { ... }`。
10. **跨临时孤岛显式撤离（`evacuate`）与动态容器**：堆对象终生归属创建它的孤岛；若需将包含 `String` / `Bytes` / `Vec`（`Evacuable`）的 DTO 脱离临时 `scratch` 孤岛带回外层池，显式调用 `scratch.evacuate(dto)` 完成深拷撤离（v1.0 已移除假 `@derive(copy_from)`，绝无隐式自动深拷贝）。标准动态容器（`Vec[T]`、`Map[K, V]`）底层缓冲区自动向创建时 `context.mem` 申请；`@no_alloc` 路径统一使用纯栈定长容器 `FixedVec[T, N]`。

```
struct Profile {
    nickname: String,
    tier: u8,
}

struct UserSession {
    uid: u64,
    profile: Profile,               // 内嵌纯值字段
    last_order: Option[ref Order],  // 显式受管堆引用槽位（Option[ref T] 享空位压缩）
}

fn on_checkout(mut sess: ref UserSession, stack_prof: Profile, mut conn_mgr: ArenaMgr) -> void {
    sess.profile = stack_prof
    // 显式指定目标管理器放置（无隐式自动领养）
    sess.last_order = Some(new(conn_mgr) Order { id: 1001, amount: 99_00 })
}
```

### 3.4 封装孤岛静默不变量、可变安全护栏与跨 Manager 拓扑分析（v1.0 R1–R5）

Kovar v1.0 彻底放弃早期草案中“靠 8 字节原始指针查 64KB Chunk 页头代际拦截悬垂”的脆弱假设（原始 8B 指针数学上无法检测 Chunk 复用 ABA），改由**编译期封装孤岛不变量 + 容器级轻量护栏 + 可选单岛静默微 GC** 构成严密的内存安全内核（完整形式化规则见 [`docs/design/v1-modal-kernel.md`](design/v1-modal-kernel.md) R1–R5）：

* **编译期封装激活与单活跃 `LocalMut`（R1–R2）**：每个 `MutIsland` 仅通过 `m.with_mut(|root: ref mut Root| -> R)` 激活（`R: ModeCrossing`）。嵌套进入 `inner.with_mut` 时，外层活跃 `ref mut` / `ref frozen` 自动降级为不可存入堆字段的临时只读 `TempRo`（`ref T`），因此任意同作用域 `fn link(a: ref mut Node, b: ref mut Node)` 天然同属当前唯一活跃孤岛，零 `keeps(a, b)` 注解即可保证无跨岛悬垂边；退出 `}` 静态证明 0 条外部裸 `ref` 存活。
* **纯 8B `ref` 边界、容器护栏与 `SlotMap` 拆分（R4）**：纯 8B 非空指针 `ref` 仅用于单调增长的 `ArenaMgr` 与静默期单岛微 GC `LocalGcMgr`；复用槽位对象池（连接槽、缓存槽、图节点）必须使用 `SlotMap[Tag, T]` + 8 字节代际索引 `Handle[Tag] = { idx: u32, gen: u32 }`。在 `LocalMut` 内部：`enum` `match` 采用按值拷贝析出（绝不产出内部联合指针）；`Vec` / `Map` 禁止返回裸内部指针，迭代采用 32 位 `version` 校验，词法 `.update` 采用 32 位 `iter_pin` 守卫；需要跨岛或内部可变的标准库底层原语使用 `UnsafeCell[T]` 与 `mut self` 字段投影。调试构建可通过 `--sanitize=mem` 开启额外内存诊断。
* **可选单岛静默微 GC（`LocalGcMgr`，R5）**：针对带环长驻对象图，`LocalGcMgr` 仅在退出 `with_mut` 后的静默点从 `island.root` 执行精确非移动分箱标记-清除（使用静态 `TypeTraceInfo` + `chunk->mgr_id` 过滤），零 LLVM 栈图、零写屏障、零安全点，与 `ArenaMgr` 共享完全相同的无开销 `NoUnwind` 机器码。
* **跨 Manager 对象持有图与 `@mgr_policy`**：编译器继续基于 Stage-1 Typed HIR 提供 `keel inspect mgr-graph`（输出至 `.sema.json` / Mermaid / JSON）及 `@mgr_policy(...)` 静态架构拓扑门禁，辅助大型团队与 AI Agent 审计模块级孤岛依赖方向。

### 3.5 结构化并发跨任务交接（v1.0 R5）

在 `task.scope` 并发块中，父任务的活跃 `req_island` 在子任务内自动降级为只读视图 **`TempRo`（`ref P`）**，子任务零拷贝读取父数据而绝不能产生数据竞争；需要堆分配的子任务使用各自私有的 **`MutIsland[C]`**（完全零锁竞争）。`task.scope` 取消或退出协议强制等待全部子任务完全退出并恢复静默后，方可解除父岛的只读钉驻；若子任务产出的 `ArenaIsland[C]` 需要并入父请求孤岛，调用 `parent_arena.adopt(move child_arena) -> ref mut C` 在 **$O(\text{chunks})$** 时间内直接拼接 Chunk 链完成零对象拷贝归并（v1.0 `adopt` 严格限定为 `ArenaIsland`），彻底消除跨任务深拷贝与悬垂逃逸。

### 3.6 配额预算与双轨 OOM 策略（参考 Rust 与 C++ 实践）

常驻根 Manager 与各子 Manager 均维护可观测的内存占用、配额上限与回收积压指标。当请求协程通过直接目标原位分配或 \`target\_mgr.copy\_from(...)\` 向长生命周期共享池（如连接池或全局缓存池）写入数据时，除扣减目标 \`MemManager\` 自身容量外，同步计入当前请求 \`context.budget\` 的累计晋升配额，防止单个异常请求刷爆共享内存池。针对内存分配失败（OOM），Kovar 借鉴 [Rust std::alloc](https://doc.rust-lang.org/beta/std/alloc/fn.handle_alloc_error.html) 与现代 C++ new / nothrow 的分工经验\[21\]，采用**“常规路径无错签名 + 边界输入显式可失败”**的双轨策略：

* **常规 new 与隐式复制路径（Infallible Surface）**：new T { ... }、栈→堆自动复制及普通容器 push 不返回 Result[T, AllocErr]，免除 99% 业务逻辑的 try 样板负担。若运行时遭遇宿主机底层不可恢复的分配失败，通过预留零分配缓冲区输出诊断并执行进程级安全中止（Abort）；若仅触发单个请求/租户子 Manager 的软配额上限（BudgetExceeded），则在修改目标容器或共享结构前触发当前任务级受控 trap（保持失败前结构一致性），并按第 5.2 节 ErrorManager.on\_trap 与共享写锁中毒规则隔离回收该超限任务，保护同进程其他租户正常服务。持有跨任务共享可变写锁期间建议锁前预分配或使用 \`try\_\*\` 可失败接口（可由 lint 门禁约束），锁内触发 \`trap\` 即标记锁中毒以阻断脏数据扩散。
* **显式可失败分配接口（Fallible API）**：在解析不可信外部网络报文长度、大批量预分配缓存等需优雅降级的入口，标准库提供 Manager.try\_new(...)、Bytes.try\_with\_capacity(n) 等返回 Result[T, AllocErr] 的显式接口，供业务返回 413 Payload Too Large 或执行背压限流。可失败分配或预留（如 MemManager.try\_new、Vec.try\_reserve、Bytes.try\_with\_capacity）返回 AllocErr 时保证原容器状态不变且不遗留半构造资源。

### 3.7 方案 A 内存与所有权收敛修订（v0.1.1 批准基线）

为消除隐式受管引用、`=` 四向分流矩阵以及 `new` 目标自动领养带来的重构歧义，Kovar v0.1 进一步收敛并批准以下三条核心内存与所有权不变量（修订并简化第 3.2–3.3 节早期草案；语法与注解映射见 [文法规范 §3.4 / §3.6](keel_v0.1_grammar.md) 与 [注解规范 §3.1](keel_v0.1_annotations_spec.md#31-内存布局与生命周期安全组)）：

1. **值类型与受管堆引用显式分离（完全移除 `@value` 注解）**：
   * 所有 `struct` / `enum` **默认均为纯值（Pure MVS）**：`let` 为深层不可变值，`let mut` 为无别名独占可变值；**方案 A 彻底移除 `@value` 注解**。
   * 纯数据性质（`Copy`、`Send + Share`、无浮点时的结构 `Eq` / `Hash`）**完全从字段结构自动推导**，无需任何注解标记；包含任意 `@unique` 字段将自动传播不可复制（`@unique`）`move` 语义；包含 `ref T` 则显式标记为持有受管堆引用；`@view` 仅保留用于底层 `@no_alloc` 零拷贝栈视图。
   * 由 `new T { ... }` 分配的堆对象具有显式受管引用类型 **`ref T`**（8 字节受管句柄，附带 `MemManager` 代际守卫；`Option[ref T]` 享全零空位压缩；显式引用身份比较使用 `ref_eq(a, b)`）。
   * 至此，Kovar 全部内存与所有权模型收敛为**四个正交概念**：`struct`/`enum`（纯值）、`ref T`（经 `new`/`new(mgr)` 创建的受管堆引用）、`@unique`（独占资源/守卫）与 `@view`（不可逃逸栈视图），彻底消除 `@value`、四向隐式 `=` 赋值分流矩阵与栈/堆类型二义性。
2. **显式 `new` 放置（取消隐式自动领养）**：
   * `new T { ... }` **始终**在当前 `context.mem` 中分配，保证 100% 重构安全（将嵌套的 `new T { ... }` 提取为独立 `let x = new T { ... }` 绑定绝不会静默改变对象生命周期）。
   * 若需在特定目标管理器中分配，必须显式使用 `with (mem: target_mgr) { ... }` 或 `new(target_mgr) T { ... }`。
3. **最小化 `move` 与借用表面**：
   * 显式 `move` **仅**强制用于 **`@unique` 独占资源/守卫**（如 `MemManager` 栈守卫、`TcpStream`、`File`、`LockGuard`）或显式消费参数（`fn consume(move x: T)`）；普通数据 `struct` 不再强制随处书写 `let b = move a`（编译器通过最后使用点分析自动将末次使用降级为零拷贝移动）。
   * 函数参数统一保留三档干净模式：`x: T`（默认只读借用）、`mut x: T`（独占可变借用）、`move x: T`（所有权转移）。
   * `@view` 用于局部零拷贝解析。函数和闭包返回 `@view` 或包含该类型的值触发 `E0712`。`@borrow` 是单独的裸切片返回来源契约，当前 Stage-1 尚未实现。见[注解规范 §3.1](keel_v0.1_annotations_spec.md#31-内存布局与生命周期安全组)。
   * **废除临时全局 `arena_*` 内建函数**：从用户可见全局命名空间中移除 Stage-0 临时 C 风格内建函数（`arena_create`、`arena_destroy`、`arena_used`、`arena_live`）；业务代码统一使用 `std.mem.ArenaMgr`（`let req_mgr = ArenaMgr.create(...)`、`@unique` 栈守卫出块自动销毁、`with (mem: req_mgr) { ... }` 或 `new(req_mgr) T { ... }` 以及 `req_mgr.stats()`），底层 `keel_arena_*` 符号仅作为 `std/mem/` 内部私有 C ABI 运行时原语保留。

### 3.8 v1.0 世界分级模态 `MemManager` 内核最终定稿（2026-11-27 锁定）

在方案 A 基础上，v1.0 正式将 `MemManager` 升级为 **世界分级模态内存孤岛（World-Graded Modal Islands）** 并锁定七条黄金法则 **R1–R7**（完整权威规范见 **[`docs/design/v1-modal-kernel.md`](design/v1-modal-kernel.md)**）：
1. **R1 封装激活与静默关闭**：原始 `ref` 仅在 `m.with_mut` / `m.with_ref` 词法块内存在，返回类型约束为 `R: ModeCrossing`，退出即数学证明 0 条外部裸引用；块内原生允许协程 I/O 挂起与跨核迁移（`LocalMut: Send + !Sync`）。
2. **R2 三点引用格与单活跃 `LocalMut`**：`ref mut T <: ref T`、`ref frozen T <: ref T`，普通 `ref T` 不可存入堆字段；嵌套 `inner.with_mut` 将外层降级为 `TempRo`，持久跨岛共享边走 `m.import(&frozen_cfg)`（无环 DAG 岛级 `Arc[FrozenIsland]`）。
3. **R3 0%-RC 24B `String`/`Bytes` + 冷 Slab `AnyError` + 显式 `evacuate`**：零原子 RC，保护 `ArenaMgr` O(1) 复位与 `freeze` O(1) 不可变冻结；跨临时池带出 DTO 显式调用 `scratch.evacuate(dto)`。
4. **R4 纯 8B `ref` 与 `SlotMap` 拆分**：彻底删除正常路径的 64KB Chunk 代际校验与隐式 `RefCell`（调试走 `--sanitize=mem`）；复用对象池统一使用 `SlotMap[Tag, T]` + 8B `Handle[Tag]`；容器禁裸内部指针并使用 32 位 `version` + `iter_pin`。
5. **R5 可选静默单岛微 GC `LocalGcMgr` 与 `task.scope` `adopt`**：`LocalGcMgr` 仅在静默点从 `island.root` 非移动精确回收（0 栈图/0 写屏障/0 安全点）；`task.scope` 父岛为 `TempRo`，子 `ArenaIsland` 通过 `adopt(move child)` O(chunks) 归并。

## 4. 并发与运行时底盘：无染色结构化并发

### 4.1 选择有栈协程的目标与代价

Kovar 的有栈协程允许普通调用挂起，调用点保持普通调用写法。v0.4.2 将影响执行方式的显式声明修饰 `async` 归入关键字，常规调用的挂起能力仍由效果规则判定。该选择需要结合以下目标验证，不能仅由其他语言的个别实现问题推导其优越性：

1. 调用一致性：普通函数、Trait 与高阶函数使用一致的调用形状；可能挂起、阻塞、取消或要求能力的事实仍进入公共语义摘要。
2. 编译与代码体积：减少特定异步状态机展开的成本，同时测量有栈运行时、栈空间和调度开销，不预设固定的编译收益比例。
3. 可观测性：提供逻辑任务树、业务调用栈、等待原因和取消路径，覆盖 Debug 原生轨道与 Release AOT；是否有原生栈不自动决定调试质量。

### 4.2 Kovar 的并发方案：轻量有栈协程 + 强制结构化作用域

运行时应将任务生命周期、I/O、取消、资源交接与调度分别定义，再通过共享契约组合：

* 池化有栈协程：在 64 位服务端目标下，统一采用‘预留稳定虚拟地址空间（如默认 512KB 连续虚拟地址窗口 + 底部不可读写 `PROT_NONE` 守护页，栈虚拟地址终生不搬迁）+ 按需物理页提交与水位懒回收（`MADV_FREE` / `MADV_DONTNEED`）’策略，彻底消除连续栈扩容搬迁引发的跨核父栈借用悬垂竞态与分段栈热分裂；初始提交页大小与池水位通过基准确定。若栈会移动，须解决内部引用与 FFI 持有地址；若使用稳定虚拟地址或分段栈，也须说明空间预算及边界。I/O 可挂起当前任务，但“没有 async 关键字”不意味着所有调用均不会阻塞。进一步地，Kovar 确立“凡批量动态创建的运行时实体（堆对象与有栈协程）背后皆有 Manager 池化托管”的统一底座；协程调度与专属内存池深度绑定。同时，TaskManager 接口保持对底层执行形态中立（不暴露协程栈指针，统一通过调度恢复钩子驱动）：v0.1 以池化有栈协程为通用底座以完整支持 dyn 分派、递归与 C FFI 回调，并保留未来在不引入 async/await 语法染色的前提下，由编译器对封闭非递归、无 C 回调的热点路径降级为固定堆槽位无栈状态机（避免向用户暴露 Pin）的扩展空间。
* **强制结构化作用域**：并发分支必须挂载于 task.scope 或应用根 Supervisor。作用域退出前，运行时须确保子任务终止并完成必要的资源交接与清理；未单独 \`join\` 的子任务失败默认采用 **Fail-Fast** 协议：任一子任务返回未处理错误时自动向同组其余子任务发出取消请求，等待全部子任务终止并完成资源清理后，由 \`task.scope\` 向上返回首个非取消业务错误（附带其余并发错误摘要），绝不静默丢弃；允许部分失败的场景须在子任务内显式处理预期错误或显式 \`join\` 收集。这是退出协议，不是编译器证明任意任务都能在有限时间内结束。子任务产生未处理错误时由运行时立即异步向同组其余子任务发出取消请求（无需等待父协程顺序调用到对应 \`.join()\`）；当某次 \`try p.join()\` 提前短路退出时，同组其余尚未调用 \`.join()\` 的 \`TaskHandle\` 由 \`task.scope\` 退出协议自动等待终止并统一接管错误汇总，不触发局部未消费 \`Result\` 硬错误。
* **Supervisor 接管**：Supervisor 不再作为孤立语言特例，而是标准库中同时实现 TaskManager + ErrorManager 的常规 struct（在 main 栈上创建并经 with 挂入根上下文）。脱离请求作用域的任务可不再使用该请求的 deadline 与预算，但必须由具备接纳权限的 Supervisor 接管，受其自身任务期限/预算、域级总额度、错误上报及关闭协议约束。不能靠 spawn\_detached 获得无额度记账的后台执行，也不能继续借用即将失效的请求数据；跨任务保留与记账责任须显式交接。后台任务剥离请求 TaskFrame 后，其默认 context.mem 绑定至该 Supervisor（TaskManager）自身托管池或域级根 MemManager，绝不意外继承外层即将关闭的局部请求 req\_mgr。\`Supervisor.spawn\_detached(...)\` 返回 **\`Result[void, SpawnErr]\`**（如队列满 \`SpawnErr.Overloaded\` 或优雅停机 \`SpawnErr.ShuttingDown\`），强制调用方显式处理背压与降级；闭包静态禁止捕获请求栈帧局部借用，仅允许捕获 \`@value\` 值或已处于长生命周期 \`mgr\` 的对象。
  * 父数据借用：满足访问与跨任务约束的子任务可借用父作用域数据；父作用域不得在这些借用仍可能使用时结束。只读访问的线程安全性还取决于类型及其内部可变规则。
  * **取消协议与 `io_uring` DMA 安全接管（v1.0 R6–R7）**：子任务失败或 `deadline` 到达时，向同组任务广播**粘滞电平触发（Sticky Level-Triggered）`canceled` 状态位**——一旦置位，所有后续可挂起 I/O 操作 0ns 立即短路返回 `CancelErr`，从根源杜绝 AI Agent 重试循环在取消风暴中反复打爆下游；清理路径须显式进入 `with_cancel_shield(timeout: ...)`。针对完成式异步内核 I/O（Linux `io_uring` / RDMA DMA），编译器**静态禁止向内核 SQE 传递任何孤岛 `ref` 或栈切片引用**，改为强制 `move` 移交 **`@unique IoBuf`** 获得 **`@unique InFlightIo`** 句柄，正常完成归还缓冲区，若任务被取消或触发 `trap`，`InFlightIo` 清理器将缓冲区登记至当前载体的**孤儿 CQE 回收表（Orphan-CQE Reap Table）**，直至内核完成事件真实返回后再安全释放物理页，彻底根治取消瞬间 DMA 写坏已回收栈/Arena 的致命隐患。
* 核亲和调度：优先尝试本地队列与分片分配，工作窃取是候选优化。跨核迁移必须满足 Send/同步及回收保护契约；长任务公平性、背压和取消响应应纳入测量，不能仅优化缓存局部性。

**多路选择**　`select` 从接收、发送、定时和取消分支中选择。`v = recv(ch) => { ... }` 只在选中分支绑定 `v: Result[T, SyncErr]`，也可用 `recv(ch) => { ... }` 省略绑定。`tick(ms)` 和 `tick_ns(ns)` 接受整数相对时长，分别以毫秒和纳秒计。已实现的 Stage-1 定时路径把负延迟视为零，超范围时饱和至 `i64` 最大纳秒数。语法与迁移规则见 [RFC-0012 §2](rfcs/0012-syntax-unification.md#2-catch结构体字面量与-select)。

**真实多核内存可见性与同步原语基线（Happens-Before）**：在安全子集中，未同步的跨协程并发冲突读写由 MVS 独占借用、Send/Share 约束及 TaskManager 并发模式静态阻断；运行期跨线程同步由明确的原语建立 Happens-Before 可见性边（包括：spawn 先于子协程启动、子协程终止先于 join 返回、锁释放先于后续加锁、Channel 发送先于对应接收）；底层无锁并发通过标准库 Atomic[T] 显式声明内存序（v0.1 支持 Relaxed、Acquire、Release、AcqRel 与 SeqCst），编译器与 AOT 后端优化严格遵守该可见性边界。Atomic[T] 仅允许实例化于 1/2/4/8 字节无锁标量（bool、i8–i64、u8–u64、isize/usize）、无载荷枚举及裸指针类型，并在 test.sim 确定性仿真模式下自动接入调度器交错探索钩子；在安全子集中编译器自动按字段结构推导 Send（允许跨核/跨脱离任务转移所有权）与 Share（允许跨核共享只读引用），仅限标准库与底层并发容器（如无锁队列、自定义同步原语）可在显式声明 keel.mod capabilities: \[.unsafe\] 的前提下通过 unsafe impl Send for T / unsafe impl Share for T 建立人工验证的并发安全边界，该承诺如实记入 .bmeta 并纳入供应链能力审计。

### 4.3 载体无关的统一挂起底座（CurrentCarrier + Park/Waker）与跨模式切换

**4.3.1 编译器、运行时与标准库的三层架构分层**

* **编译器前端与 TIR 职责**：负责将 `with`/`defer`/`select` 语法降低为标准 IR 结构；从字段结构自动推导 `Copy` 与 `Send + Share`，并在类型元数据中标记 `CONTAINS_INTERIOR_MUT` 属性；按当前运行域与模块的 `ConcurrencyMode` 执行闭包捕获与局部 `sub_mgr` 受管引用的跨协程/跨函数逃逸检查；**沿调用图自动推导并向 `.bmeta` 公共摘要写入 `may_suspend: bool`**（普通代码默认可挂起），并在静态检查中验证 `@no_suspend` 函数/回调（含 `@pure` 与持 `MutexGuard` 临界区）绝不触碰可挂起原语。
* **运行时底盘（rt\_coro / rt\_mem）职责**：提供底层的有栈协程切栈（Context Switch）、核亲和/工作窃取调度器实现、底层的原子取消/唤醒机制 \`Park/Unpark\` 与统一 \`WaitQueue\` 结构；维护 Chunk 页头代际与 Slot 状态旁表；在协程/线程控制块（TCB/CCB）中维护轻量非原子 \`shared\_write\_lock\_depth\` 计数，供 \`trap\` 异常触发时精准判定锁中毒风险。
* **标准库（std.task / std.sync）职责**：提供 \`TaskManager\` Trait 的具体实现（如 \`OsThreadTaskMgr\`、\`WorkStealingTaskMgr\`、\`LocalTaskMgr\`）、\`task.scope\` 的 Fail-Fast 与组收集状态机，以及基于载体无关 \`Waker\` 契约构建的各类高级同步原语。

**4.3.2 区分 context.task（Spawner）与 Current Carrier（当前执行载体）**
在 Kovar 隐式上下文与并发模型中，明确解耦 \`context.task\` 与当前执行载体（Current Carrier）：

* **context.task（任务派生器 Spawner）**：决定在其作用域下调用 \`spawn(...)\` 或 \`task.scope(...)\` 时派生出的子任务归属于何种管理池与调度策略（如默认系统的 \`OsThreadTaskMgr\` 操作系统线程池、派生至 \`WorkStealingTaskMgr\` 跨核工作窃取协程池、\`LocalTaskMgr\` 单核亲和池，或 \`SimTaskMgr\` 确定性仿真节点）。
* **Current Carrier（当前执行载体）**：记录当前代码段究竟物理运行于 OS 线程栈、有栈协程栈，还是仿真事件循环中。当当前任务调用 \`time.sleep\`、请求锁竞争慢路径、等待 Channel 消息或执行 \`select\` 时，\*\*一律通过 TLS / 任务控制块中绑定的 Current Carrier 钩子（CarrierHooks）执行 \`park()\` / \`sleep\_until()\`\*\*。即使业务代码在 OS 线程栈中局部通过 \`with (task: coro\_mgr)\` 派生了协程派生器，当前 OS 线程自身在执行阻塞操作时依然安全调用线程级 \`park()\`，绝不会误触发协程切栈指令。

**4.3.3 载体无关同步（Waker）与跨 TaskManager 混用**
借鉴 [Apache Asyncband (Incubating)](https://github.com/apache/asyncband) 运行时无关（runtime-agnostic）的 \`Waker\` 契约思想 \[1\]，Kovar 的所有同步原语均统一采用“无竞争用户态原子 CAS 快速路径 + 竞争时栈上侵入式 \`WaitNode\` 挂起慢路径”架构：

* 同步原语内部的等待队列 \`WaitQueue\` 仅存储自描述的 2 字 \`Waker\` 指针（底层包含 \`wake\_fn\` 虚表函数指针与句柄地址），不绑定任何特定 \`TaskManager\` 实现。这使得 OS 线程、工作窃取协程与单核协程可以安全地在同一个 \`Channel\` 或同一把 \`Mutex\` 上交错等待与唤醒。
* 当慢路径触发挂起时：OS 线程载体调用基于底层的 \`futex\`/\`ulock\`/\`WaitOnAddress\`（结合带超时的原子等待，直接由取消或唤醒信号触发，不依赖 POSIX 信号）；有栈协程载体将当前协程加入调度器时间轮并触发切栈；确定性仿真载体将挂起事件推入 \`SimRuntime\` 虚拟时钟堆。

**4.3.4 无染色默认可挂起、`@no_suspend` 门禁与 TaskScope 默认分派**

* 在公共语义摘要中，普通函数、Trait 方法与闭包**默认允许挂起（真正无染色并发）**，编译器与 `.bmeta` 自动沿调用图推导并记录 `may_suspend: bool`（`dyn Trait` 方法保守视为 `may_suspend` 除非显式标注 `@no_suspend`）。对于持短临界区 `MutexGuard` 期间、C FFI 回调与 `@pure` 函数（`@pure` 自动蕴含 `@no_suspend`），通过显式 **`@no_suspend`** 注解由编译器静态拦截任何可挂起调用，确保在 OS 线程模式与协程模式下保持完全一致的严密性。
* `task.scope` 默认委托当前 `context.task` 派生子任务；当经由 `dyn TaskManager` 动态多态接口分派时，编译器静态检查保守按 `.isolated` 跨核独立模式实施最严格的并发安全校验。

```
fn fetch_dashboard(uid: u64) -> Result[Dashboard, RpcErr | CancelErr] {
    let profile_req = ProfileQuery { uid: uid, include_acl: true }

    // 200ms 后请求取消；scope 等待子任务终止及必要清理，结果按 join 协议交接。
    let (profile, orders, unread) = try task.scope(timeout: 200.ms) |s| {
        let p = s.spawn(|| user_client.query(profile_req))
        let o = s.spawn(|| order_client.recent(uid, limit: 10))
        let u = s.spawn(|| notify_client.unread_count(uid))
        (try p.join(), try o.join(), try u.join())
    }

    return Dashboard { profile: profile, orders: orders, unread: unread }
}
```

示例约束：子任务默认共享父任务的 context.mem，profile、orders 等结果引用在同一 MemManager 内零拷贝返回并覆盖 Dashboard 后续使用（若任一子任务失败，task.scope 按 Fail-Fast 协议取消其余子任务、等待终止并按作用域规则清理已返回结果；子任务内部自建局部临时 sub\_mgr 时静态禁止向父任务返回受管引用，见第 3.5 节）。空闲任务的栈可以研究压缩、卸载或回收，但所有活跃帧、借用和恢复状态必须保留；不能直接归还仍有可达数据的栈页。

## 5. 隐式上下文、双层故障与轻量副作用

### 5.1 隐式上下文（Implicit Context）：结构化依赖注入与分级作用域

`context` 是 Kovar 语言内置的**编译期受控依赖注入（Structured DI）载体**，用于在保持函数签名干净的前提下传递横切基础设施能力，同时保证依赖可查询、测试可隔离且业务边界显式。

* **统一双层帧与公共摘要**：逻辑上 `ContextFrame` 由域级环境指针与任务级派生帧组成（`(domain_ptr, task_ptr)`），具体寄存器或隐藏首参约定属于 ABI 决策。函数实际触碰的 `context` 槽位及可能挂起等效果必须进入 `.bmeta` 公共语义摘要与模块依赖图，绝不因源码签名省略而跳过重检；编译器在 TIR → Release AOT 阶段对所有 `context` 槽位执行统一的去虚化与内联优化 Pass，不针对特定标准库做特判（与第 7.2 节呼应）。
* **两档注入作用域（严防半途串台）**：
  * **域级锁定槽位（DomainScope：根默认 mem / task / err、io、fs、net、clock、rng）**：仅允许在运行域根边界（main 启动、test 用例入口、doctest 沙箱实例、sim.spawn\_node 虚拟节点）一次性装配；锁定运行域根基础设施（io、fs、net、clock、rng 及默认根全局 manager）。明确将 context.io 收敛为运行域底层异步调度驱动（IoEngine，承载 io\_uring / epoll / kqueue / 阻塞卸载线程池 / SimIo），业务代码不直接操作 context.io，而高层文件系统能力与网络能力分别通过独立的 context.fs（Fs Trait）与 context.net（Net Trait：生产注入 OsNet、仿真注入 SimNet、TestDomain 默认注入拒绝外连的 DeniedNet）暴露，使 .bmeta 与 keel.mod 的 fs / net 能力白名单精确隔离。域级基础设施内部持久资源固定使用域装配时的根 MemManager。普通业务调用链中途禁止局部替换，以保持域级服务稳定。已有资源的域归属、访问权限与跨域使用须另外按第 3.1 节验证；锁定槽位不等于所有传入句柄都属于当前 Manager。
  * **任务级派生槽位（`ScopedSlot`：`deadline`、`trace`、`budget`、`fs`、`net.allow_egress`、局部 `mem` / `task` / `err` 及强类型 `Key[T]` 扩展）**：v1.0 将所有上下文槽位统一抽象为 **`DomainSlot`**（域入口一次性装配的只读基础设施）与 **`ScopedSlot`**（词法遮蔽型或单调收紧型），每次 `with (...)` 仅在调用栈压入 16 字节零堆证据帧（`0 malloc`，天然兼容 `@no_alloc`）。单调收紧槽位包括：（a）`deadline` 取 `min(parent, now + d)`；（b）`fs` 仅允许 `with (fs: sub_dir)` 或 `read_only()` 收窄目录/权限；（c）**`net.allow_egress`** 允许按 CIDR / 主机白名单单调收窄外连目标（禁止中途扩大）；（d）**`budget`** 采用原子分层 **`BudgetLedger`**，父子共享总额度并支持子任务配额上限。**逃逸闭包**在跨作用域/后台任务逃逸时自动捕获 8 字节 **`AttenuationCap`** 衰减能力快照，防止逃逸回调绕过创建点施加的 `fs`/`net`/`budget` 收窄限制。
  * **上下文存活期**：逻辑上下文是任务执行状态的一部分，挂起、恢复及跨核迁移时须正确保存和恢复。上下文值及所引用服务必须覆盖闭包、回调、在途 I/O 和清理记录的完整使用期。取消或 deadline 到达不立即使上下文失效。域关闭须按协议停止新工作，并在相关任务、I/O 与清理不再需要服务后销毁服务。
* **框架强类型可扩展槽位（`Key[T]`）与业务边界最佳实践**：context 除内置基础设施槽位（mem、task、err、io、fs、net、clock、rng、deadline、budget、trace）外，允许框架与用户通过**声明具名强类型 `Key[T]`** 注入自定义只读扩展数据（彻底取代早期 `@context_value` 注解，允许同一载荷类型声明多个不同 `Key[T]`、支持内层帧遮蔽、同帧禁止重复绑定同一 `Key[T]`，下游通过 `context.get(AUTH_KEY)` 默认返回 `Option[T]` 强类型读取，实际体推导的隐式读取写入 `.sema.json` 遥测而不污染 `.bmeta` Early Cutoff）。对于直接影响数据一致性的写状态句柄（如数据库事务 `DbTx`）与核心领域仓库服务，必须通过显式函数参数或显式高阶组合子（如 `try db.in_tx(|mut tx| ...)`）传递，避免隐式可变状态耦合。
* **读写语法与跨机制交互规则（v1.0 对齐）**：`context` 在业务代码中是只读关键字视图，禁止原地赋值；根装配与局部派生统一使用 `with (...) { ... }`，出块恢复调用方视图；`using` 仅在 `using let` 前缀中是上下文关键字，用于声明可移动撤防的线性资源槽位（详见下文清理契约，与 `with` 正交不冲突）；`@pure fn` 静态禁止读取任何可观察外部环境或自定义扩展 `Key[T]`，且 `@pure` 自动蕴含 `@no_suspend`。
* **闭包按调用点传递、三档调用契约与 16 字节 ABI**：不隐式捕获创建点 TaskScope，普通调用接收调用方当前 ContextFrame；task.scope、Supervisor 和 sim.spawn\_node 等入口先建立各自的任务/域上下文再调用闭包。高阶函数与闭包类型统一采用 `->` 返回语法并区分三档调用权限：`fn(A) -> B <: fn mut(A) -> B <: fn move(A) -> B`；物理表示上统一为 16 字节胖指针 `{ env_ptr, code_ptr }`（零捕获闭包 `env_ptr = null`，`Option` 享 `code_ptr == 0` 空位压缩），跨 C ABI 回调则使用 `extern "C" fn(A) -> B`（8 字节裸指针，静态拒绝非空捕获闭包）。所有函数类型均可正交前置 `@no_suspend`、`@pure`、`@no_alloc` 效果修饰。
* **并发继承与接管**：task.scope 子任务共享 DomainScope，deadline 取同一时钟域内较早截止，trace 分叉子 Span，总额度遵守上文合计约束。根 Supervisor 的后台任务不继承请求 deadline、budget 或 TaskFrame，改由 Supervisor 自身的接纳、预算、错误和关停协议管理（第 4.2 节）。
* **取消与清理边界、结构化取消树（CancelState）与同步原语 context 联动**：超时或取消在可取消挂起点通过标准 Result[T, E] 返回；可取消接口须规定相应错误集合及传播边界，不能向未声明错误通道的函数任意注入另一返回类型。
  * **结构化取消树（CancelState）**：\`TaskScope\` 内嵌轻量取消状态节点（包含原子取消状态标志位与挂起 \`WaitNode\` 唤醒注册链）。当执行 \`with (deadline: ...)\` 或 \`task.scope(...)\` 时，系统自动在栈帧压入子 \`TaskScope\` 并双向链接至父取消节点。所有标准库可挂起同步原语（\`Channel\`、\`oneshot\`、\`watch\`、\`broadcast\`、\`CoMutex\`、\`Semaphore\`、\`time.sleep\` 以及 \`select\` 的 \`canceled\` 分支）在挂起时\*\*自动订阅当前 \`context\` 的取消状态与 \`deadline\`\*\*，无需在业务函数签名中手动层层透传 \`ctx\`。
  * **显式屏蔽取消与外部触发取消**：在 \`defer\` 清理帧、日志刷盘或 \`SingleFlight\` 后台合并回源等确需脱离父取消约束的场景下，必须通过 \`with (cancel: .shielded(timeout: 5.sec))\` 显式派生隔离子作用域；对于由外部 HTTP/RPC 连接关停或管理员信号触发的异步取消，系统提供显式 \`CancelSource\` 对象并通过 \`with (cancel: src.token()) { ... }\` 挂入词法树，保持 \`context\` 在业务侧只读的铁律，\*\*静态禁止下游代码反向取消父级 \`context\`\*\*。
  * **可观测性与锁中毒联动**：同步原语在竞争挂起时，自动在 \`WaitNode\` 中关联当前 \`context.trace\` 的 \`span\_id\` 与剩余 \`deadline\`；\`MutexGuard\` 在当前 \`TaskScope\` / TCB 中维护非原子 \`shared\_write\_lock\_depth\` 计数，当挂起或计算期间触发受控 \`trap\` 时，运行时能精准填充 \`TrapInfo.holding\_shared\_lock \= true\` 并安全路由至 \`context.err.on\_trap\` 执行锁中毒标记。
  * **明确不纳入 context 的边界**：\*\*严禁将具体锁守卫（\`MutexGuard\`）或业务同步对象（\`Channel\`、\`DbTx\`）隐式塞入 \`context\`\*\*，确保锁的加解锁顺序与数据一致性边界在函数参数与词法作用域中保持 100% 显式可见。
* **退出与清理（R6）**　`using let x = expr` 绑定的资源在离开作用域时关闭，完成 `move x` 后撤销该清理。`defer` 在所有作用域退出上执行。`errdefer` 仅在经 `Result.Err`、取消或受控 `trap` 退出时执行。传播 `Option.None` 执行正常退出清理，返回 `Option` 的函数内静态禁止 `errdefer`。触发的清理按注册逆序运行，接入纤程清理链 `cleanup_top`。清理块不得用 `try` 提前跳出，须显式消费 `Result`。取消态关闭仍受收尾预算约束。
* **显式关闭与受控栈守卫边界（不开放用户隐式 Drop）**：Kovar 不向普通业务类型开放自定义隐式 RAII Drop Trait——仅编译器与标准库内建栈守卫（如 MemManager 的 OwnerGuard、锁的 LockGuard）具备出栈自动释放语义且静态禁止 new 分配至堆 MemManager；所有业务与外部系统资源统一采用 @must_use + 显式幂等 close(mut self) + 块级 defer，从而保证 ArenaMgr.destroy() 纯批量 O(1) 复位无需遍历调用用户析构函数。with (trace: context.trace.span(...)) 产生的 Span 归为与 OwnerGuard/LockGuard 同级的编译器内建作用域守卫，离开 with 词法块（含正常返回、try 早退或 trap）时由编译器自动插桩调用 span.end(err\_opt) 记录耗时与错误状态，无需向用户开放自定义 Drop。
* **闭包捕获、调用模式与来源约束（Capture, Invocation & Provenance）**：
  * **整绑定捕获粒度（v0.1 保守基线）**：v0.1 按词法绑定整体追踪闭包捕获（读取 `p.left` 即视为对 `p` 建立只读捕获，与另一活跃绑定修改 `p.right` 冲突；数组下标与解引用同理）。诊断信息须保留具体投影路径（如“shared capture of `p` through `p.left` conflicts with mutation of `p.right`”），以便后续演进与开发者排障。
  * **最小权限推导与调用模式正交**：编译器从闭包体推导每个捕获绑定的访问需求（多次读合并为只读、`mut` 写入要求独占、转移所有权要求显式 `move`）。“将值 `move` 进闭包环境”与“调用时消耗该值”正交：若闭包仅在内部读取所捕获的已 `move` 值，仍可具备共享调用模式 `fn(A) -> B`；仅当闭包体向外移出或消费捕获值时，才要求单次消费模式 `fn move(A) -> B`。嵌套闭包只能从外层环境继承权限，创建内层闭包不得延长输入借用、提升 `@view` 或静默转移所有权。
  * **跨挂起点栈视图禁令与逃逸检查**：在每个可挂起调用点（编译器按调用图推导 `may_suspend: bool`，未标 `@no_suspend` 的普通调用与 `dyn Trait` 调用均视为可能挂起），若源自栈帧的 `@view` 或借用该 `@view` 的闭包在恢复后仍处于存活状态，编译器必须静态拒绝（“view from parameter `buf` is used after this wait”）；挂起前最后一次使用则合法。同时独立禁止闭包返回、存入长命容器或交给跨作用域任务时超出其捕获借用的生命期（`task.scope` 内受控并行仍须遵守上述跨挂起规则，`Supervisor` 脱离任务还须满足第 4.2 节与第 3.5 节跨任务/管理器边界）。
  * **表示与诊断要求**：普通调用按调用点传递 `ContextFrame`；零捕获直接调用可降级为瘦入口，具象化一等 Kovar 可调用值统一采用 16 字节胖指针并保留空位压缩（详见 [ABI 规范 §2](keel_v0.1_compiler_abi_spec.md#2-keel-%E5%86%85%E9%83%A8%E8%B0%83%E7%94%A8%E7%BA%A6%E5%AE%9A%E9%9A%90%E8%97%8F%E6%93%8D%E4%BD%9C%E6%95%B0%E4%B8%8E%E6%89%80%E6%9C%89%E6%9D%83%E8%BE%B9%E7%95%8C)），C 回调须使用瘦入口或受控跳板并标注 `@no_suspend`。诊断须明确指出绑定名、捕获位置、来源/效果要求（如“calling this closure may suspend inside a `@no_suspend` caller”）及冲突点（参见第 5.2–5.3 节与 [文法规范 §3.4 / §3.6](keel_v0.1_grammar.md)）。
* **带标签字面量求值协议（Tagged Expression Evaluation）**：
  * 编译器前端将带标签插值字面量统一扫描为由有序字面量片段、插值空洞（hole）表达式、可选格式说明及源码跨度组成的类型化插值 IR；**词法扫描与类型检查阶段绝不求值任何空洞表达式**。
  * v0.1 封闭内置标签注册表，由各标签归属模块定义求值策略：`f"..."` 按源码从左到右对每个空洞**严格求值一次**并在首个格式化或写入失败处立即中止（见 [标准库规范 §3.1](keel_v0.1_stdlib_spec.md#31-stdcore-%E6%9C%80%E5%B0%8F%E9%A2%84%E5%AF%BC%E5%85%A5%E9%9B%86%E4%B8%8E-stdmeta-%E7%BC%96%E8%AF%91%E6%9C%9F%E5%8F%8D%E5%B0%84)）；`sql"..."` 将类型化参数表达式交由 `std.sql` 绑定（参数值绝不拼入查询文本）；`log"..."` 将未求值空洞交由 `std.obs`，仅在日志级别启用时求值并执行 `SecretBytes` 脱敏检查；`cmd"..."` 将词边界与整词空洞交由 `std.os.process` 降级为 `argv`（词法规范见 [文法规范 §2.2](keel_v0.1_grammar.md#22-%E8%AF%8D%E6%B3%95%E5%8D%95%E5%85%83%E4%B8%8E%E8%87%AA%E5%8A%A8%E6%8D%A2%E8%A1%8C%E7%BB%88%E6%AD%A2asi)）。
  * 效果传染规则：`@no_alloc` 格式化调用要求写入器、格式化器与**所有空洞表达式**均满足 `@no_alloc`；`@pure` 调用额外要求上述全部环节满足第 5.3 节纯度证明。

### 5.2 故障模型：结构化错误与受限 trap 恢复

可预期失败通过返回值表达；不引入通用业务 throw/catch。非预期缺陷进入专门的 trap 路径，其清理与恢复范围必须由运行时契约限定。

1. **可预期错误（`Result[T, E]`、错误集合拓宽与冷 Slab `AnyError`）**：`Result[T, E]` 为预导入一等代数类型（与 `Option[T]` 完全对称，不支持 `E!T` 或 `T ! E`），支持 `Result[Resp, DbErr | AuthErr | RedisErr]` 无序幂等错误联合并在 `try` 处无损子集拓宽。底层采用确定性字典序 16 位局部序号判别式 + 最大成员对齐载荷槽位，支持按成员错误类型与无重名变体双层穷尽 `match`。**v1.0 `AnyError` 契约（R3）**：应用边界收口类型 `AnyError`（及 `.ctx(...)` 链）不再使用原子引用计数（ARC），而是实现为**分离式、不可变、移动专用（Move-Only）的冷 Slab 数据包**——天然满足 `ModeCrossing`、禁止嵌入 `ArenaMgr` 结构体，当临时请求孤岛销毁退出并向上传播错误时零拷贝、零 RC、零悬垂。
   * **不可降级的错误消费硬规则**：未处理的 `Result[T, E]` 不得静默丢弃，违反者属于编译器与 `keel check` 均须拒绝、不能通过 lint 属性压制的语言错误。`let _ = fallible()` 或仅改为一个未读取的具名绑定均不能绕过检查。
   * **结果责任随值流转移（禁止未观测前隐式复制）**：每条未观测 `Result[T, E]` 均携带**唯一且可转移的处理义务**；`move`、返回、闭包捕获、聚合体插入或 `try` 传播会将该义务转移给接收方，观测消费则解除义务。
   * **有意忽略必须显式表达**：对 `Result[void, E]`，可用 `fallible() catch {}` 显式确认忽略失败；对带非 `void` 载荷的 `Result[T, E]`，继续执行的 `catch` 处理器必须返回兼容类型的 `T` 值，或改用 `match` 分支消费各情形并履行资源清理义务。
   * **同载体传播**　`try expr` 单次求值，剥开 `Ok` / `Some`，遇到 `Err` / `None` 从当前函数返回同类失败。错误集合可按既有规则拓宽，`None` 和 `Err` 之间没有隐式转换。目标语法废除后缀 `?`。
   * **局部短路和回退**　`a ?? b` 只在 `a` 为 `None` 时求值 `b`，返回载荷类型，按右结合分组。`a?.b?.c` 在每个可选接收者为 `None` 时跳过相应访问及参数，只影响该表达式。非可选成员结果提升一层，已有 `Option` 结果直接传递。
   * **错误恢复**　`res catch e { ... }` 在错误处理块中绑定 `e`，`res catch { ... }` 省略绑定，`res catch fallback` 使用表达式回退。只在 `Err` 时执行回退。控制流头持有自己的起始 `{`，因此普通表达式中的 `catch <ident> {` 固定解析为绑定处理块。条件里的绑定恢复写作 `if (res catch e { ... }) { ... }`，结构体字面量回退写作 `res catch (Foo { x: 1 })`。`catch` 左结合且优先级低于前缀 `try`。
2. **非预期缺陷（强类型 `TrapKind`、`ErrorManager.decide` 与崩溃净洁 `std.err.isolate`，v1.0 R6–R7）**：
   * **砍除 `ErrorManager.on_err`**：预期业务错误统一由 `Result[T, E]` 显式流转，`ErrorManager` 仅聚焦非预期受控 `trap` 故障决策，接口收敛为单一 `@no_suspend fn decide(self, info: TrapInfo, holding_shared_lock: bool) -> TrapDecision`。
   * **强类型 `TrapKind` 与 `[8]usize` PC 快照**：`TrapInfo` 携带强类型 `TrapKind`（明确区分外部边界限额 `QuotaExceeded`（映射 413/429）与内部逻辑缺陷 `BoundsCheck` / `Overflow` / `DivByZero` / `ExplicitPanic` / `PoisonedLock`（映射 500））以及无堆分配的 `[8]usize` 指令指针快照。
   * **类型透明 `with (err: mgr)` + 崩溃净洁 `std.err.isolate`**：`with (err: mgr)` 仅替换策略决策器且保持外层返回类型 100% 透明；需要捕获单任务/单请求故障并安全微重启（Microreboot）的边界显式调用 **`std.err.isolate[T: ModeCrossing](body: fn() -> T) -> Result[T, TrapInfo]`**。编译器对 `isolate` 闭包静态施加两道崩溃净洁铁律：（a）禁止捕获任何外层栈 `mut` 变量；（b）所有外层活跃 `MutIsland` 自动降级为只读 `TempRo`（因此故障绝不会把半写脏状态污染回外层孤岛，彻底免除 Rust `UnwindSafe` 心智噩梦；写锁内发生 `trap` 自动标记锁中毒，半写连接自动标为 `Tainted`）。
   * **纤程级 `cleanup_top` 用户态恢复（替代 `siglongjmp`）**：v1.0 以纤程级侵入式栈清理链 `cleanup_top` + 用户态寄存器恢复替代过渡期 `siglongjmp`（不发射 LLVM DWARF 展开表，维持 `NoUnwind` 与 `< 1s` 编译），确保受控故障恢复路径按清理契约执行 `defer`、`errdefer`、`using let` 与 `TaskScope.join()` 且允许在 `isolate` 内正常执行协程 I/O 挂起与跨核迁移。
3. **模式匹配语义、守卫借用提交与覆盖度检查（Pattern Testing, Binding Commitment & Coverage）**：
   * **结构、切片与或模式契约**：配合 [文法规范 §3.6](keel_v0.1_grammar.md#36-%E6%8E%A7%E5%88%B6%E6%B5%81%E6%A8%A1%E5%BC%8F%E5%8C%B9%E9%85%8D%E4%B8%8E%E8%A1%A8%E8%BE%BE%E5%BC%8Fpratt-%E8%A7%A3%E6%9E%90) 的具名字段模式（`Point { x: a, y: b }`，要求全字段或显式 `..`）、切片模式（`[]`、`[head, ..]`、`[first, .., last]`，v0.1 至多一个未命名 `..` 剩余段且不分配新切片）与或模式（`p | q`）：或模式各分支必须绑定完全相同的变量名集合、归一化类型与访问模式（如 `[] | [x, ..]` 静态报错）；静态禁止重叠 `move`、穿透借用存储的 `move` 及破坏所有者状态机规则的解构提取。
   * **守卫（Guard）临时只读借用与延后提交**：匹配分支先测试模式形状并建立**临时只读借用**，再对首个命中的分支求值一次 `if` 守卫表达式；守卫内禁止挂起、修改被匹配存储或消费临时绑定。若守卫失败，立即释放临时借用并继续尝试下一分支（绝不留下部分移动的被匹配值）；仅当守卫成功时，才正式提交分支体所需的 `move` 与独占 `mut` 绑定。
   * **可用性与穷尽性（Usefulness & Exhaustiveness）**：基于构造器、字段乘积、受支持标量域及切片长度分区计算穷尽性与不可达分支。**带守卫分支不对后续分支贡献穷尽覆盖度**（例如 `Some(x) if positive(x), None` 仍要求补充无守卫 `Some` 分支），而先行的无守卫全覆盖分支会使后续带守卫分支被判定为不可达（如 `Some(_), Some(x) if positive(x), None` 第二分支不可达）。普通 `let` 要求不可反驳模式。`if let`、`while let` 及 `let Pattern = expr else { ... }` 允许可反驳模式。解构守卫对 `Option`、`Result` 和自定义枚举走同一规则，右侧求值一次。匹配提交后的绑定在后续作用域中可见，失败块看不到绑定并且每条路径必须离开该绑定作用域；穷尽性检查失败须输出缺失反例见证（witness）。（Stage-1 自举初始子集参见第 12.2 节与 [标准库规范 §10.2](keel_v0.1_stdlib_spec.md#102-%E5%AF%B9%E9%BD%90%E8%AF%AD%E8%A8%80-mvp-%E7%9A%84%E5%9B%9B%E9%98%B6%E6%AE%B5%E6%A0%87%E5%87%86%E5%BA%93%E4%BA%A4%E4%BB%98%E8%B7%AF%E7%BA%BF)。）

### 5.3 副作用管控：观测纯度与确定性仿真测试

效果设计采用局部推导、公共摘要与显式约束组合。源码不必处处列出效果标签，但编译器必须追踪真实效果，供跨包检查、Agent 查询、增量失效与运行时装载使用。

* @pure（观测纯度）：允许局部可变计算，但须约束对外部状态、I/O、时钟、随机源及未证明纯度的 FFI 的访问。@pure 是运行期效果契约；能否 comptime 执行还取决于输入已知、操作受支持、宿主与目标语义以及求值预算，不能自动等同。 泛型或动态分派调用的纯度须由 Trait 等公共效果契约证明，不能从接收者是 value 类型或某个当前实现纯净直接推导。格式化、字符串拼接及其内部保留/分配同样需要明确契约，@pure 与 @no_alloc 的区分不构成隐式绕过 context 禁读规则的许可。
* @no_alloc：必须定义其禁止的分配范围，并沿调用链、动态分派和 FFI 摘要检查。不能只禁止 context.alloc 而遗漏 Manager、容器、隐式转换或运行时辅助分配；栈扩容、日志与清理路径是否受约束需在正式规则中明确。
* 包级能力清单：在 keel.mod 声明并限制 net、fs、env 等能力，通过可信入口及传递调用检查执行。未知 FFI、不安全代码、动态加载模块与原生系统调用是必须声明的信任边界；清单不能单独构成任意第三方原生代码的安全沙箱。
* 确定性仿真：建立可控的 SimRuntime，将调度顺序、逻辑时间、随机数、I/O 完成与故障注入纳入同一模型。替换 SimIo 与 SimClock 只是其中一部分；重放需绑定输入、种子、事件轨迹和源码版本。真实线程竞态、操作系统及 FFI 行为仍需独立验证。（方法参考\[7\]。）
* **标准数值与整数溢出语义（遵循 IEEE 754-2008 并参考 Rust）**：固定位宽整数（\`i8\`–\`i128\`、\`u8\`–\`u128\`、\`isize\`/\`usize\`）禁止隐式宽窄或有/无符号转换（统一采用显式无损转换或可失败检查转换）；浮点类型 \`f32\`/\`f64\` 遵循 IEEE 754-2008 \`binary32\`/\`binary64\` 标准（见参考\[22\]）。常规整数算术（\`+\`、\`-\`、\`\*\`、\`/\`）在 Debug 原生轨道与 Release AOT 全模式统一执行溢出检查并在溢出时触发受控 \`trap\`（对齐第 7.4 节跨执行模式一致语义），同时参考 Rust 标准库提供显式 \`.wrapping\_\*\`、\`.saturating\_\*\`、\`.checked\_\*\`（返回 \`Option[T]\`）与 \`.overflowing\_\*\` 方法族供哈希、加密等底层算法显式选用（见参考\[23\]）。整数除零、有符号最小负数除以 -1（如 \`i32.MIN / -1\`）以及移位位数越界（小于 0 或大于等于位宽）在 Debug 原生轨道与 Release AOT 全模式均统一触发受控 \`trap\`，在 \`comptime\` 求值期统一作为编译期错误拒绝；浮点 \`==\` 遵循 IEEE 754 语义（\`NaN \!= NaN\`、\`-0.0 \== +0.0\`），全序比较与排序由标准库 \`.total\_cmp\` 提供。

```
@pure
fn calc_discount(price: Cents, vip_level: u8) -> Cents {
    let mut rate = if vip_level >= 3 { 85 } else { 95 }
    if price >= 100_00 { rate -= 5 }
    return price * rate / 100
}

fn settle_order(mut tx: DbTx, order_id: u64) -> Result[Receipt, OrderErr | DbErr] {
    let order = try tx.get_order(order_id)
    if context.clock.now() > order.expire_at {
        context.trace.warn("order expired", (id: order_id))
        return Err(OrderErr.Expired)
    }
    let final_price = calc_discount(order.amount, order.vip_level)
    try tx.deduct_balance(order.user_id, final_price)
    return Ok(Receipt { order_id: order.id, paid: final_price })
}
```

设计要求：正常失败、取消与 trap 使用不同路径，但共享明确的资源清理责任。事务提交/回滚、I/O 取消确认和对象保留必须形成可检查协议；自然语言说明、日志和超时设置均不能替代这些义务。

## 6. 抽象体系与编译期元编程：Trait、定义点受检单态化泛型与受控 comptime

### 6.1 统一泛型语义、单态化 CAS 与 `@effects_of`

以 Trait 表达能力契约。**v1.0 正式放弃默认共享泛型运行期 VWT 字典 ABI**，改为**定义点受检 `[T: Trait]` + Stage-1 Typed HIR 单态化 + 按特化键全局 CAS 复用**（并彻底消灭早期原型中静默退化为 `i64` 的实现缺陷）：在热循环与底层容器中实现零字典、零间接跳转的 C/Rust 级性能，同时靠 `(bmeta_hash, fn_id, concrete_type_args)` 细粒度全局缓存守住 `< 1s` Debug 增量编译；确需异构集合或减少代码体积时，显式使用 16 字节 `dyn Trait` / `own dyn Trait`。Debug 原生轨道与 Release AOT 采用完全相同的语义。
高阶组合子的效应多态采用头部注解 **`@effects_of(f)`**（R6），直接将高阶函数（如 `map`、`filter`、`db.in_tx`）的 `@pure`/`@no_alloc`/`@no_suspend` 绑定为传入闭包 `f` 的效果并集，彻底避免效应行多态（Row Polymorphism）签名爆炸。
泛型参数与关联类型：多种输入关系可用 trait From[T]，由输入决定的输出可用关联类型，例如 Service[Req] 中的 Resp 与 Err。需要定义实现一致性、重叠实现、约束解析及公共契约变化规则，避免 Agent 依赖模糊的候选选择。v0.1 Trait 实现一致性（孤儿规则）：仅 trait 定义所在包或目标类型定义所在包有权声明对应的 impl Trait for T；静态禁止存在歧义的重叠实现与隐式特化择优，实现归属及关联类型约束统一写入 .bmeta 摘要，并在第 7.4 节运行时动态模块装载阶段执行同一冲突拒绝检查，确保任意导入顺序、链接顺序与 Debug 原生轨道与 Release AOT 分派结果唯一确定。
常量泛型（Const Generics）与定长值数组（`[N]T`）：支持在类型、Trait 与函数中声明编译期常量泛型参数（语法如 `struct FixedVec[T, const N: usize]` 或 `fn zeros[const N: usize]() -> [N]u8`），常量参数类型严格限定为基础整数（`usize`、`u8`–`u64`、`i8`–`i64`）、`bool` 与 `char`（禁止浮点与堆分配类型）。为保持 LL(1) 无回溯解析与可判定类型合一，类型实参位置仅允许字面量、具名 `const` 常量或外层单个 `const` 泛型标识符，不在类型签名中引入任意算术表达式（如 `[N + 1]T` 依赖类型求解，复杂静态容量计算统一在 `comptime` 函数内完成）。在 ABI 上，`const N` 随 Typed HIR 单态化直接折叠为精确栈帧内联尺寸并纳入特化键 CAS 复用；当 `T` 为纯值类型时，定长数组 `[N]T` 自动继承纯值、无浮点时的 `Eq`/`Hash` 与 `ModeCrossing` 性质。
* **受限常量实参身份、替换与推导（Const Value Identity, Substitution & Inference）**：
  * 每个通过形参类型校验的常量实参获得规范身份 **`(declared_scalar_type, canonical_scalar_value)`**：同一声明标量类型下不同合法拼写（如 `0x10`、`16` 或值为 `16` 的具名 `const`）特化为同一身份；不同标量类型保持区分。非常量标识符、越界值、负数数组长度及 `N + 1` 类表达式一律在代码生成前静态拒绝，非法数组尺寸/布局亦在分配或代码生成前报错。
  * 常量实参沿嵌套声明与 `[N]T` 替换；仅当存在精确结构证据（如实参 `[4]T` 匹配形参 `[N]T` 且所有出现位置一致）时才推导省略的常量参数，缺失证据须显式传参，v0.1 不执行代数方程求解。
  * **跨包特化键**：由定义声明的稳定身份与接口修订号、有序规范类型/常量实参及目标 ABI 档案共同构成（参见 [ABI 规范 §1](keel_v0.1_compiler_abi_spec.md#1-%E7%9B%AE%E6%A0%87%E6%8F%8F%E8%BF%B0%E7%AC%A6%E8%A7%84%E8%8C%83%E7%BC%96%E7%A0%81%E4%B8%8E%E5%85%BC%E5%AE%B9%E6%80%A7%E6%8C%87%E7%BA%B9)）；局部符号序号、源码拼写与并发工作线程顺序均不得进入特化键。公开签名所需的常量参数类型、值及其依赖项须写入 `.bmeta`。表达式后缀位置的括号消歧边界见 [文法规范 §5.1](keel_v0.1_grammar.md#51-%E5%85%AD%E5%A4%A7%E9%9B%B6%E6%AD%A7%E4%B9%89%E6%8A%A4%E6%A0%8F)。
受控运算符 Trait 与三层显式类型转换协议：（1）封闭运算符重载：Kovar 仅允许通过实现 std.ops 预定义标准 Trait 重载固定算术、位运算与下标操作符——包括值运算 Add / Sub / Mul / Div / Rem / Neg、BitAnd / BitOr / BitXor / Not / Shl / Shr（面向 Decimal、Money、向量/矩阵等数值领域类型，强制保持与基础算术一致的绑定优先级，静态禁止用户发明自定义操作符符号；相等与全序比较统一复用第 6.1 节 @pure 的 Eq 与 Ord Trait），以及容器下标访问 Index[Idx]（fn index(self, idx: Idx) Self.Output）与 IndexMut[Idx]（fn index\_mut(mut self, idx: Idx) mut Self.Output，越界在全模式统一触发受控 trap，并在借用返回元素期间冻结容器自身的结构性扩容/删除；明确不引入 Rust 式隐式 Deref 自动解引用强制转换链，确保方法解析对人类与 AI Agent 100% 局部透明）；（2）三层显式转换契约：禁止任何隐式数值宽窄或符号转换；关键字 as 严格收窄为底层标量截断/位扩展/浮点-整数强转（如 x as u32）及 unsafe 块内的裸指针转换；跨业务类型或小位宽向大位宽的编译期保证无损转换统一实现 @pure trait From[T]（自动获得对称 .into[U]() 辅助方法，如 i64.from(qty)）；可能越界或解析失败的窄化/跨格式转换统一实现 trait TryFrom[T]（type Err; fn try\_from(v: T) Result[Self, Self.Err]）。
`String + String` 和 `+=` 要求同类型操作数，静态禁止隐式转换，并在 `@no_alloc` 中拒绝。相邻字符串拼接在 HIR 中融合到 `keel_str_concat_n`，保留单次、从左至右求值。异类型值通过 `f"..."` 显式格式化，切片用 `.concat()`。

点后缀统一用于模块、值成员及类型关联项，包括 `T.method()` 和 `T[U].method()`。Sema 按前缀绑定进入对应命名空间；泛型形参只使用定义点约束。多个合法候选须报错并列出来源。静态调用不插入实例接收者。详见 [RFC-0012 §4](rfcs/0012-syntax-unification.md#4-点成员与关联访问)。

**效应极性与 `dyn Trait` 基线（无染色可挂起 + `@no_suspend`）**：普通 Trait 方法、`dyn Trait` 与函数类型 `fn(A) -> B` **默认允许挂起（无染色并发）**，函数体推导的 `may_suspend: bool` 写入独立 `.sema.json`（不污染跨包 `.bmeta` Early Cutoff）；临界区、C FFI 回调、`ErrorManager.decide` 及 `@pure` 函数通过显式标注 `@no_suspend` 由编译器静态验证。标准库基础值契约 `Eq`、`Hash`、`Ord` 与 `Display` 的核心方法统一强制 `@pure` 契约。
`impl Trait` / 泛型 `[T: Trait]`：v1.0 统一采用定义点受检 + Typed HIR 单态化 + 按特化键全局 CAS 复用（无需隐式 VWT 字典传参）。
dyn Trait：借用态动态多态可采用数据指针与见证表引用表示，但借用有效期、关联类型绑定及动态可调用方法集合必须先有语义规则；具体宽度与表示属于 ABI。dyn Trait 与 own dyn Trait 统一采用 16 字节胖指针 ABI { data\_ptr, vtable\_ptr }，因 vtable\_ptr 恒非零，Option[dyn Trait] 与 Option[own dyn Trait] 均享空位压缩（None 编码为 vtable\_ptr \== 0，保持 16 字节）。
own dyn Trait：表示持有态动态多态及相应清理责任，可用于异构容器。持有不等于“分配在当前请求 Arena”；存储选择、移动、析构和长期保留必须符合第 3 章协议。own dyn Trait 内存终生归属创建它的 MemManager（vtable 携带 TypeMetadata 与 Layout），在 GlobalSlabMgr/PoolMgr 中移除时走 free\_raw，在 ArenaMgr 中保持 O(1) 批量复位；凡携带 @must_use 外部资源清理义务的类型，静态禁止隐式装箱进未继承 Closer 的 own dyn Trait，须由 Trait 继承 Closer 并由容器显式循环关闭。
* **dyn 转换与动态可调用方法集（Dyn Conversion & Callable Method Set）**：
  * **转换准入**：构造 `dyn Trait` / `own dyn Trait` 时，必须存在无歧义的合规实现、满足全部 Trait 约束、完成关联默认解析并绑定所有在擦除接口中存活的关联类型；方法签名比较前先归一化投影类型。v0.1 要求动态可调用方法集至少包含 1 个方法。
  * **准入与排除方法集**：准入具备固定擦除调用签名的只读（`self`）与独占可变（`mut self`）接收者方法（含通过相同检查的默认方法），完整保留 `@no_suspend`、接收者权限与来源契约（未标 `@no_suspend` 的 `dyn Trait` 方法保守按 `may_suspend` 处理）；返回 `@view` 或包含该类型的值会触发 `E0712`，静态方法与动态方法均适用。静态排除静态方法、v0.1 消费接收者（`move self`）、方法级泛型（如 `fn map[T](...)`）、参数或返回值中的裸具体 `Self`（如 `fn clone(self) -> Self`）以及未绑定关联投影（如未绑定 `Item` 时返回 `Self.Item`）；被排除方法在具体类型上仍可正常调用，虚表仅按版本化元数据顺序发射准入方法槽位（物理表示与调用见 [ABI 规范 §2](keel_v0.1_compiler_abi_spec.md#2-keel-%E5%86%85%E9%83%A8%E8%B0%83%E7%94%A8%E7%BA%A6%E5%AE%9A%E9%9A%90%E8%97%8F%E6%93%8D%E4%BD%9C%E6%95%B0%E4%B8%8E%E6%89%80%E6%9C%89%E6%9D%83%E8%BE%B9%E7%95%8C)）。
  * **诊断区分**：编译器诊断必须明确区分实现不合规、缺失关联类型绑定、被排除方法不可动态调用、接收者权限冲突（如经由只读借用调用 `mut self` 方法）及 `@no_suspend` 效果违例。
泛型辅助方法：仅当辅助方法不可被单独重写且只依赖可擦除的核心接口时，才可静态编译为调用 dyn 核心的扩展函数。涉及 Self、泛型要求、关联类型或特殊返回布局的方法需单独规定动态调用方式；不支持的形式应明确报错，不能概括为自动消除所有对象安全限制。

### 6.2 类型化注解、受控 comptime 反射与拒绝 Spring 式隐式 AOP

元编程优先采用类型化注解与结构化反射，生成结果继续进入普通语义检查。**v1.0 明确两项硬边界**：（1）`std.meta.fields[T]()` 严格限定于显式 `comptime T` 且**仅可反射 `pub` 字段**（修改私有字段绝不破坏跨包 `.bmeta` Early Cutoff）；（2）**严格拒绝 Java Spring 式的隐式 AOP 切点织入、运行期动态代理（CGLIB/ByteBuddy）与原地改写函数体装饰器**——横切关注点统一通过 **「`with (...)` 模态上下文 + Tier 3 `@annotation`（如 `@post`/`@auth`/`@rate_limit`）`comptime` 外层路由包装合成 + `@effects_of` 显式高阶组合子（如 `try db.in_tx(|mut tx| ...)`）」** 三层透明范式表达（详规见 [`docs/design/v1-modal-kernel.md`](design/v1-modal-kernel.md) §5）。
类型化注解：`@json(rename: "user_id")` 中的 `json` 由有类型的普通纯值 `struct` 定义，参数与字段名由编译器验证。Kovar 将编译器内建注解（`@unique`、`@view`、`@pure`、`@no_alloc`、`@no_suspend`、`@effects_of`、`@mgr_policy`、`@cfg`、`@preview`、`@must_use`、`@deprecated`、`@allow`、`@test`、`@fuzz`、`@bench`、`@doctest`）与用户自定义 `comptime` 注解（如 `@json`、`@orm`、`@post`、`@auth`）统一在同一套小写蛇形 `@name(...)` 语法之下，全部面向编译期检查与外层代码合成，无运行期动态代理魔法。已启用声明上的未知注解名或非法注解参数一律作为编译期错误拒绝；编译器内建注解名受保留保护，用户自定义 `comptime` 派生不得绕过编译器验证自行授予 `@pure`、`@no_alloc`、`@no_suspend` 等安全属性保证。
**统一注解处理管线次序**：同一声明上的多枚注解严格按固定阶段处理：（1）`@cfg(...)` 条件裁剪先行求值，未命中目标配置的声明仅完成基础语法解析以供格式化工具处理，直接跳过后续注解展开与平台符号检查（区别于第 8.2 节两侧均做类型检查的业务 `if build_cfg` 分支）；（2）`@preview(...)` 特性门禁校验，须由当前包 `keel.mod` 与工具链显式开启并记入 `.bmeta` 与构建身份；（3）登记编译器内建属性，随后按声明顺序执行用户 `comptime` 派生展开，并对展开后的代码重新执行完整的类型、模态借用与 `@pure`/`@no_alloc`/`@no_suspend` 语义核验。
反射构造示意（`meta.builder`、`init` 与 `finish` 均为候选 API）：

```keel
@annotation(targets: [.field])
pub struct orm {
    pub col: Option[String] = None,
    pub pk: bool = false,
}

trait TableRow {
    comptime fn table_name() -> String

    // 示例简化了标识符规则；正式派生器须校验列名、表名与主键数量。
    comptime fn select_by_pk_sql() -> String {
        let mut cols = ""
        let mut pk_col = "id"
        for i, f in meta.fields[Self]() {
            let tag = f.attr[orm]() ?? orm {}
            let cname = tag.col ?? f.name
            if i != 0 { cols += ", " }
            cols += cname
            if tag.pk { pk_col = cname }
        }
        return "SELECT " + cols + " FROM " + Self.table_name() + " WHERE " + pk_col + " = $1"
    }

    // 字段顺序已知时生成解码；失败须清理已初始化字段。
    fn decode(row: WireRow) -> Result[Self, DbErr] {
        let mut builder = meta.builder[Self]()
        comptime for idx, f in meta.fields[Self]() {
            builder.init(f, try row.read_binary[f.Type](idx))
        }
        return builder.finish()
    }
}
```

部分初始化：构造器须记录已完成字段，任何 try、取消或规定的 trap 路径都按协议清理；只有证明全部必需字段恰好初始化一次后才能 finish。uninit/assume\_init 不作为不受限制的安全 API。comptime 还需执行步数、内存与递归预算，禁止隐式读取宿主时间、网络和环境；显式输入、目标语义及生成来源均参与依赖与诊断。反射性能需通过原型测量，不预设相对于宏系统的固定倍率。\`comptime\` 字符串拼接在编译器内部使用可变缓冲避免平方级拷贝，且编译期派生生成的静态 SQL 可绑定类型化安全片段（如 \`StaticStr\` / \`SqlFragment\`）并校验标识符白名单，供第 10.2 节 \`security\` 规则区分编译期安全 SQL 与运行期动态拼接。

## 7. 模块系统、语义依赖与双轨原生执行架构

### 7.1 模块、契约元数据与可复现构建

* **包隔离边界、默认私有可见性与名称解析**：每个目录构成独立包（子目录属于独立包，不隐式共享父目录私有声明访问权），包依赖保持有向无环图（DAG），循环业务关系通过明确的接口边界表达。包内顶层声明及 pub struct 的结构体字段**默认均为包内私有（private）**：凡含任意私有字段的 pub struct 在包外静态禁止通过结构体字面量直接构造或执行 ..base 展开更新（外部调用方须通过包公开构造函数创建实例以维护业务不变量；纯数据载体 DTO 显式将字段标为 pub）。静态禁止源码直接引用未在当前包 keel.mod 显式声明的传递性间接依赖；局部绑定遮蔽外层同名符号在语法层允许，但由 keel lint 默认提示。
* **`.bmeta` 公共头部契约 vs `.sema.json` 函数体分析遥测（v1.0 Early Cutoff 物理分离）**：`.bmeta` 仅哈希显式声明的公开签名、规范化类型身份与 `pub` 字段布局、参数访问方式、错误联合、显式效应注解（`@pure`/`@no_alloc`/`@no_suspend`/`@effects_of`）与包级能力清单；函数体推导出的 `may_suspend`、隐式读取的 `context` 槽位、`mgr-graph` 边集与 AI 内省提示全部写入独立伴生文件 **`.sema.json`**，不触发跨包 Level-1 重编，确保修改函数实现体时下游包 100% 命中 Early Cutoff。文档注释与示例存入独立 `.bdoc`。
* **依赖决议、keel.lock 与多主版本并存**：采用最小版本选择（MinVer），与内存章节的可变值语义分开称呼。keel.mod 声明直接依赖的同主版本最低兼容版本及包级能力白名单（Capability Manifest），工具链配对生成 keel.lock 记录精确解析版本与内容哈希（常规构建与 CI 默认严格按 keel.lock 执行可复现构建，依赖升级须显式运行 keel mod update）。不同主版本（如 v1 与 v2）具备独立包身份与符号命名空间，允许在同一依赖 DAG 中安全并存；同一主版本内由 MinVer 收敛至唯一版本。build.keel 按第 8 章声明构建图；图构造与步骤执行分别约束宿主访问，源码、工具链、目标、选项、派生器及显式输入统一进入可复现构建指纹。

### 7.2 编译流水线与开发 / 生产策略

1. 前端解析、类型求解与派生：源码形成可增量更新的语法树及符号图；类型查询与受限 comptime 按依赖求值，生成代码重新接受语义检查，并保留字段、注解和派生规则的来源映射。解析算法依据实际文法选择。
2. 共享核心表示（TIR）：承载类型、所有权/借用、资源清理、错误及效果信息，成为检查器与执行后端的共同依据。分支合流、循环、别名和跨调用摘要需要控制流与数据流分析，不承诺一次线性扫描完成全部验证；每项规则应有接受与拒绝的最小例子。
3. 依赖指纹：分别记录公共契约、编译期语义和实际消费的实现依赖。函数签名不变仅在调用方未依赖其效果变化、派生结果、内联体、特化体或其他实现事实时，才可能截断重新检查或编译。缓存失效依据真实依赖图。
4. 开发与生产采用相同检查规则：

| 编译维度 | 开发轨道（极速 Debug 原生编译） | 生产轨道（AOT / 优化构建） |
| :---- | :---- | :---- |
| 泛型处理策略 | 定义点受检 `[T: Trait]` + Typed HIR 单态化 + 按特化键全局 CAS 复用（免 VWT 字典开销） | 全量单态化 + 跨模块内联优化，显式 `dyn Trait` 走 16B 虚表 |
| 机器码后端 | 单遍线性低开销原生代码生成（或 LLVM -O0）+ 快速增量链接，省去独立运行期 VM 维护成本 | 按测量接入 LLVM / ThinLTO 等优化管线 |
| 别名与内存优化 | 优先快速反馈、来源映射与易诊断的降低过程 | 仅在已证明的别名/访问契约下发射 noalias、readonly |
| 调试符号与链接 | 符号与契约可查询；增量链接与热替换分别验证 | 按目标平台链接与裁剪，报告实际体积及依赖 |
| 增量构建体感 | 报告冷/热缓存下修改、检查、执行的分阶段延迟 | 依赖失效正确后再优化分片，不承诺固定秒数 |

#### 7.2.1 通用 Context 槽位去虚化与内联优化 Pass（TIR → Release AOT）

优化 Pass 与具体标准库解耦，统一作用于所有 `context.*` 槽位（`mem` / `task` / `err` / `io` / `clock` / `rng` / `fs` / `net` / `trace`）及用户自定义实现（含自定义 MemManager 与静态组合 VFS 装饰器链如 MetricsFs[OsDir]）：

1. (a) 基于 `.bmeta` 收集全程序 `Runtime.boot with (...)` 与局部 `with (slot: ...)` 绑定的具体类型集 Types(slot)；
   2. (b) 当 \|Types(slot)\| \== 1 时，封闭世界 Release AOT 将 `dyn Trait` 直接去虚化为静态直调并交由 LLVM 内联；
   3. (c) 若全程序或可达调用子树不存在该槽位的局部 `with` 覆写，常量折叠消除 TaskScope 判空分支，直接从 DomainScope 固定偏移读取；
   4. (d) 当 \|Types(slot)\| 为小集合多态（如 GlobalSlabMgr + ArenaMgr）时，在 TIR 执行词法向下类型传播与热路径守卫内联；
   5. (e) Debug 极速编译轨道与第 7.4 节运行时动态装载模块保留通用分派入口，不错误套用封闭世界裁剪。

### 7.3 CAS、失效传播与开发反馈

1. 内容寻址缓存：存储 TIR、公共摘要及目标产物。缓存键必须包含编译器和运行时版本、目标架构/ABI、构建选项、依赖及显式输入；兼容产物才可共享。需设置容量、水位淘汰与命中可观测性，不能把全局缓存描述成零磁盘成本。
2. 正确的 Early Cutoff：区分“契约未变”“实现未变”和“下游没有消费变化部分”。只在依赖验证后跳过工作；跨包内联、comptime 与反射均可能使函数体变化传递到下游。持久化查询图应与最终产物一致。（依赖验证参考\[6\]。）
3. 开发服务：常驻编译器与语言服务可复用语法、语义和缓存状态。增量链接、重启 Worker、运行时加载及运行中代码替换是不同能力；热替换还需处理活跃帧、旧对象、函数引用与版本并存，首版可先支持重启与显式加载。

验证原则：首先保证失效正确，再测量解析、检查、comptime、代码生成、链接与启动的耗时。Typed HIR 单态化按特化键 CAS 复用、并行查询及缓存是核心策略，不将绝对 50ms 作为未限定工作负载的保证。LLVM 属性的准确含义以官方语义为准，不能由 MVS 标签直接推出\[9\]。

### 7.4 极速 Debug 原生轨道、运行时链接与 Release AOT

取消独立运行期 Program VM（仅保留受限编译期 comptime 求值器），开发态通过极速 Debug 原生轨道直接生成机器码，与 Release AOT 共享同一套 TIR、类型布局、调用约定与数值/错误处理语义，彻底消除 VM↔AOT 混合调用桥接开销。
Debug 原生轨道与 Release AOT 必须对齐类型身份、数值及溢出规则、布局、调用约定、所有权交接、错误、取消与清理语义。调试信息、动态分派与闭包表示需保持一致，优化模式仅改变生成指令的效率，不改变源码语义。
运行时装载模块前验证格式、版本、目标 ABI、依赖身份、能力需求与公共契约。跨模块动态多态接口统一经显式 16 字节 `dyn Trait` 虚表契约交换。实际符号解析和重定位机制按目标平台设计。
首版建议采用只增加模块、不重定义已绑定符号、类型身份或 Trait 实现的链接规则，冲突时拒绝装载。允许后加载实现的开放边界不能把当前已知实现集合当成全部实现；保留通用分派，已知具体类型仍可局部特化。ABI 校验本身不证明任意原生机器码安全，可信编译或隔离边界需显式声明。
模块卸载需要确认活跃帧、闭包、函数指针、对象的析构/见证表和其他代码引用均已释放。v0.1 可暂不支持卸载与在途热替换；不能把重新启动 Worker 当作已经实现这些能力。
**C ABI 与 `unsafe`**　声明、定义与回调类型使用 `extern "C" fn`。小写 `"c"` 是目标语法中的短期告警别名，当前 Stage-1 仍使用小写。布局使用 `@repr(.c)`，C 符号导出使用 `@export`。切片或字符串跨边界时显式传递指针及长度，并将借用保活至调用结束。可能阻塞的 C 调用使用受控线程卸载。C 侧内存通过配对的外部释放函数归还，trap 和外部异常不得跨 ABI 边界展开。详见[注解规范 §4.5](keel_v0.1_annotations_spec.md#45-c-abi-与符号导出)。

## 8. 声明式构建系统：keel.mod 与 build.keel

### 8.1 可编程构建图与可验证输入

Kovar 选择用本语言编写构建逻辑，以复用类型系统、IDE 与诊断设施。核心问题是输入和副作用能否被完整追踪。Cargo 的构建脚本通过文件、环境等变化声明控制重新执行\[14\]；遗漏输入可能导致应重建产物被错误复用。Kovar 因此将图描述与步骤执行分开，分别约束输入、权限及缓存行为。
借鉴 Zig Build System 的步骤图与类型化构建接口\[10\]，build.keel 描述 Step DAG，调度器执行选定目标的依赖。Kovar 拟进一步约束图构造与步骤执行环境；可复现性必须由输入闭包、工具身份及隔离共同保证，不能仅由“使用受限构建求值器”推出。

### 8.2 静态清单与受限构建图的职责边界

keel.mod 负责静态包元数据与常规默认构建；build.keel 处理代码生成、资源转换、C/FFI 与自定义目标。两层共享依赖身份，但不同权限与执行阶段分开定义，不预设项目使用比例。

| 层级载体 | 职责边界 | 执行环境与确定性约束 |
| :---- | :---- | :---- |
| `keel.mod`（纯声明式清单） | 声明模块名、最小版本选择（MinVer）依赖版本与哈希、包级系统权限白名单（Capability Manifest） | 纯数据解析，无构建代码执行；依赖解析、下载与校验成本独立计量 |
| `build.keel`（可编程构建图） | 定义二进制/静态库产物、强类型编译选项、协议/SQL 代码生成流水线、C/FFI 编译链接与自定义自动化任务 | 图构造在受限 comptime 构建求值器中运行，只读显式配置及可追踪元数据；原生 Step 由独立执行器约束，不能继承图构造求值器的隔离保证 |

核心机制设计如下：

1. 按需执行的 Step DAG：脚本注册产物、工具和任务，调度器仅执行目标依赖闭包。未选产物可避免代码生成、链接与步骤执行，但解析、选项校验、图构造和必要依赖分析仍有成本。必须检测环路、缺失输入和冲突输出。工作区内读取、目录枚举和文件存在性查询也属于图构造输入；时间、随机、环境及网络不得隐式影响图。
2. **强类型构建选项**：b.option[T] 声明选项及说明，add\_options 指定生成模块名，以下示例采用 build\_cfg。选项值、默认值、目标约束与依赖配置参与构建身份。普通业务与特性开关分支（如 if build\_cfg.enable\_metrics）两侧均执行名称解析、类型检查与依赖解析，仅在常量折叠与后端生成阶段裁剪未激活分支。操作系统或硬件架构的底层符号差异，通过 build.keel 按 target.os / target.arch 将平台实现源文件绑定至同一模块接口。
3. **全分支检查的范围**是当前已选模块与当前泛型/comptime 实例化条件，不能证明未选择的平台实现或其他实例化配置有效。各平台实现须满足共同的显式接口契约，包括参数访问方式、错误集合、效果与资源清理责任；布局与 ABI 按目标验证。包声明支持的目标与配置集合，CI 对该集合执行接口一致性检查及必要的编译、测试，未验证的组合不标记为已支持。

**执行与缓存职责**：图构造求值器不约束随后运行的原生生成器或 C 编译器；Step 执行器独立实施文件、网络与环境边界。Action Cache 保存“步骤键→结果摘要”，CAS 保存内容对象，内容可采用 BLAKE3 寻址；可信来源与内容完整性分别校验。首版采用受控 \`comptime\`/构建配置求值与原生隔离步骤的双轨执行模型。
**受控构建步骤**：纯 Kovar 构建及代码生成工具默认使用 BuildDomain 能力白名单，约束所有宿主调用、导入、动态模块、间接入口及 FFI。文件访问经声明的 LazyPath 视图；时间、随机、环境及外部进程不得成为隐式输入，确需使用时须按执行契约显式提供，否则拒绝。Linux、macOS 与 Windows 的一致性由共同语义和跨平台测试验收，不由机制名称自动保证。
**Linux 原生步骤**：使用明确配置的 Namespace 及文件、网络、环境限制，检查所需机制可用性，并验证工具运行依赖与可见输入。隔离不可用时明确失败，或按声明转为非缓存本地任务，不能静默降低保证。沙箱运行成功不等于输入闭包完整或结果确定；进入共享缓存还须满足完整步骤身份、执行契约和可信来源策略。\[11\]
**本地缓存同样要求正确输入**：macOS 与 Windows 首版可用临时工作目录和环境白名单运行原生工具，但这些措施本身不封闭宿主输入。无法满足缓存契约的步骤每次重新执行，可保留内容对象与日志，不得复用历史 Action Cache 结果来跳过执行。满足完整输入追踪及执行契约后才允许本地缓存复用，共享远程缓存另需满足隔离与信任要求。\[11\]

4. LazyPath 表达来源、生成文件及依赖，不证明工具只读取这些输入。可缓存 Step 只读声明输入，只写声明输出及临时目录，源码保持只读；传递导入、头文件、目录清单和动态发现依赖须在命中前纳入或验证。步骤键覆盖输入内容/路径、工具及运行依赖、参数、显式环境、工作目录语义、host/target、CPU/ABI、sysroot、选项、输出声明与相关执行策略。输入快照应与执行一致，失败或取消不发布不完整产物。\[11\]

可缓存构建与运行任务分开：编译及受控代码生成在满足缓存契约时可缓存；启动服务、交互命令和外部状态任务必须明确为不可缓存，缓存命中不能代替本次执行，依赖的编译产物仍可复用。任务权限单独声明；无法封闭或验证输入的任务不得复用本地或远程 Action Cache 结果，保留 CAS 内容对象不代表允许跳过执行。

5. 交叉编译区分 host 与 target：代码生成器为 host 构建，若输出依赖目标布局，须显式接收 target 信息。目标产物仅在本机兼容或配置了 runner 时运行。集成工具链可减少配置，但仍须匹配目标后端、链接器、头文件、sysroot、运行库及第三方依赖；静态链接按目标验证，生成可执行文件与封装容器镜像是两个步骤。\[15\]

```
package build

import std.build.{Build, LazyPath}

pub fn build(mut b: Build) -> void {
    let target = b.standard_target()
    let optimize = b.standard_optimize()

    // 1. 构建 API 为示意；选项生成 build_cfg，启用能力需校验 target 支持。
    let enable_uring = b.option[bool]("io_uring", "Use Linux io_uring backend") ?? false
    let max_conns = b.option[u32]("max_conns", "Max concurrent connections per core") ?? 65536

    let mut opts = b.add_options()
    opts.add("enable_uring", enable_uring)
    opts.add("max_conns", max_conns)

    // 2. host 上运行的生成器；其传递输入、工具依赖与输出均须受执行器追踪。
    let proto_gen = b.add_exe(name: "proto-gen", root: b.path("tools/proto_gen.keel"), target: b.host)
    let mut gen_step = b.add_run_artifact(proto_gen)
    gen_step.add_file_arg(b.path("api/order_v1.proto"))
    let generated_rpc: LazyPath = gen_step.add_output_file("order_v1.pb.keel")

    // 3. 组装主服务二进制，挂载生成模块与上游 MinVer 依赖
    let mut srv = b.add_exe(
        name: "order-gateway",
        root: b.path("src/main.keel"),
        target: target,
        optimize: optimize,
    )
    srv.add_options("build_cfg", opts)
    srv.add_generated_module("order_pb", generated_rpc)
    srv.add_dep("pg", b.dependency("pg_wire"))
    b.install_artifact(srv)

    // 4. run 必须每次执行且不缓存；交叉目标须有兼容运行环境或明确 runner。
    let mut run_cmd = b.add_run_artifact(srv)
    if let Some(args) = b.args() { run_cmd.add_args(args) }
    b.step("run", "Build and start order-gateway locally").depend_on(run_cmd.step())
}
```

设计判断：同语言构建图复用类型与工具设施，LazyPath 明确生成物关系；可复现性还依赖图输入、执行隔离、工具链身份与缓存验证。受限环境会约束宿主探测及外部工具行为，首版支持范围需明确。构建可复现不等于依赖可信，内容哈希不能单独阻止恶意逻辑。

## 9. 文档工程体系：编译器同源的 keel doc

### 9.1 结构化注释与符号内链

Kovar 将文档与声明、符号及公共契约关联，供站点、语言服务和 Agent 复用。需要区分可由编译器核实的结构事实，以及仍需作者维护和测试验证的行为说明。

* **双层文档注释**：//\! 描述包职责与并发模型，/// 附着于具体声明。前端保留符号关联，keel doc、LSP 与 Agent 共享解析结果。文档载荷采用独立侧文件 .bdoc，按第 7.1 节绑定对应语义指纹；文档、接口语义、源码映射、调试信息与 doctest 分别记录真实依赖。仅修改未被程序或派生器消费的说明文字时，不使未依赖这些信息的机器码失效，但仍更新相关文档、位置信息及文档测试结果。若源位置、注释或生成数据被编译期逻辑实际消费，须按真实依赖重建；不能以“文档已拆文件”为由忽略该依赖。
* 符号内链：按所属作用域、目标版本和可见性解析 \[OrderItem\] 等引用；歧义要求显式消解。死链及公开文档指向私有项目产生文档诊断，公开与内部文档采用不同可见性配置。链接可解析不代表自然语言描述与实现一致。

### 9.2 自动展示契约与分析边界

keel doc 从已检查语义摘要提取事实，明确区分已验证契约、保守推导、作者说明及未知边界。动态分派、FFI 和运行时加载无法完整建模时，显示未知或受信任假设，不宣称掌握全部行为。

1. 错误集合：展示公开错误类型、变体及可定位的产生或传播位置。业务触发原因由作者说明或有限分析补充并标明来源，不能从任意函数体自动推导完整排障解释。
2. 访问与分配契约：展示只读借用、独占访问、移动责任及返回值来源。借用不直接等于整条调用零拷贝，pure 不等于必然可 comptime 执行，noalloc 按已定义范围解释；分配徽章使用实际 Manager 或分配能力契约，不固定为 RequestArena。
3. 效果摘要：分别展示 Context 能力、may\_suspend、may\_block、分配与外部副作用。间接调用、动态模块和未知 FFI 保守合并并标识边界；是否触碰 context.io 不能代替是否可能挂起的分析。
4. 派生结果：聚合公开 Trait 实现、关联类型、常量及派生代码，附来源、依赖与目标配置。只导出符合可见性策略的元数据，生成的 SQL、注解或内部符号不会自动成为公共文档内容。

### 9.3 可执行文档测试与人类 / Agent 双模产物

* **文档测试**：明确标注的 Kovar 代码块按真实调用方的名称解析和可见性规则检查。兼容用例可合并构建以复用编译链接，但构建合并与执行隔离分别设计；compile\_fail、不同配置及全局状态用例可能单独编译或运行。Rust 2024 合并 doctest 后仍以独立进程运行用例\[12\]，不能据此推导协程具有同等隔离能力。
* **默认执行方式**：逐用例使用独立 DocDomain。默认禁网、禁宿主写盘，并限制步数和内存；隔离覆盖受控宿主接口，启动延迟及实际隔离范围分别测量、验收。涉及原生 FFI 或标注 @doctest(isolation: .process) 的用例切换至独立 OS 子进程，但不得自动扩大能力权限。无法实施所需策略时，在执行前拒绝并报告原因；原生执行和阻塞宿主调用另需外部监护、实际时间及内存限额。
* **验证范围**：运行器报告检查、运行、跳过与失败状态，并记录执行后端、目标、配置及资源预算。默认 doctest 验证 Debug 原生轨道；目标布局、FFI、Domain 去虚化与后端降低须由相应 AOT 用例或跨后端差分测试验证。
  * \# 隐藏准备代码仍参与适用检查与执行；隐藏代码不应掩盖缺失 fixture 或未运行的测试入口。
  * no\_run 完成适用的静态检查但不执行，因此不验证断言或运行期清理；compile\_fail 指定预期稳定诊断编号/类别，并确认失败来自目标规则，无关语法或导入错误不能算通过。
* 双模输出：生成离线静态站点和供 Agent 按需查询的机器索引，采用版本化 schema，记录语言/工具链/包版本、目标配置、可见性及生成来源；符号 ID 和交叉引用应稳定解析。公共发布与内部索引遵守各自访问范围，格式、体积及延迟由真实项目验证。

````
//! 订单清结算核心模块；事务显式传入，时钟与追踪依赖由效果摘要说明。

/// 根据商品明细与会员等级扣减账户余额并生成清结算回执。
///
/// 当订单超过有效期时返回 [OrderErr.Expired]；底层账本扣款失败时透传 [DbErr]。
///
/// ### 示例
/// ```keel,no_run
/// # import order.settlement.{settle_order, OrderErr}
/// # fn demo(mut tx: DbTx) -> Result[void, OrderErr | DbErr] {
/// let receipt = try settle_order(mut tx, order_id: 10086)
/// assert(receipt.order_id == 10086)
/// # }
/// ```
pub fn settle_order(mut tx: DbTx, order_id: u64) -> Result[Receipt, OrderErr | DbErr] {
    // 徽章取自实际语义摘要；不得预先写死分配器、零拷贝或完整副作用集合。
    ...
}
````

以下是 no\_run 调用形状示意，尚不验证事务结果。实际纳入文档测试前，须按真实模块导出补齐类型导入；运行型版本还须准备确定性事务数据与时钟，并从测试入口实际调用 demo，仅定义函数不会执行内部断言。
设计边界：共享符号与语义数据可减少重复维护，链接检查及 doctest 能发现部分错误，但不会使自然语言说明自动获得与已检查程序相同的保证。文档须分别呈现接口事实、作者说明、测试结果与未验证假设。

## 10. 代码检查体系：keel check、keel lint 与 keel fix

### 10.1 共享编译器语义，区分强制检查与策略检查

keel check 执行语言规定的必要检查，keel lint 提供可配置的工程策略与建议。二者复用 AST、类型、控制流、效果及对象有效性摘要；必须明确保证范围、缓存依赖和分析未完成的状态，不能把没有诊断等同于所有性质已证明。
共享语义表示可减少重复工作，但不等于零成本或一次扫描。局部规则、跨函数分析和复杂协议检查分层调度，保存时提供有界快速反馈，后台与 CI 可做完整检查；规则版本一致并报告覆盖范围。增量延迟按固定项目测量，不预设全部规则在 50ms 内完成。

### 10.2 Lint 严重度与规则分类

* Lint 级别：支持 allow、warn、deny、forbid 管理可配置诊断。类型正确性、确定初始化、借用安全及语言规定的必要资源规则不可通过 lint 降级。仓库可禁止子包放宽策略；对依赖、生成代码、命令行覆盖及发布构建的作用范围须明确。参考诊断属性机制\[13\]，但 Kovar 的强制规则与策略规则分别定义。
* 豁免记录：允许局部放宽的规则须提供标识与 reason，用于评审和审计。编译器检查理由是否存在及格式，不能把自然语言理由当成安全、次数上限或复杂度证明。例如“最多三个端点”只有落实在类型、常量或动态边界检查中，才可作为分析事实。
* 规则分类如下。表内等级只适用于可配置 lint；不可降级的语言检查单独编号。每条规则还需声明分析范围、确定性或启发式性质、已知限制与适用版本。

| 规则分组 | 默认级别 | 典型检查项（特别是后端尾延迟与并发隐患） |
| :---- | :---- | :---- |
| `correctness`（正确性） | `deny` | 恒定条件、不可达分支、整数移位风险与可疑等价比较。（注：未处理的 Result[T, E] 返回值、类型不匹配、未初始化读取及借用违规均属于不可通过 lint 降级或压制的 keel check 语言硬错误。） |
| `tail_latency`（尾延迟与性能） | `warn` | **长生命周期循环占用增长、昂贵复制/保留、特定锁内调用 may\_suspend 或 may\_block；说明依据及边界。** |
| `concurrency`（结构化并发） | `deny` | 缺少符合策略的有效 deadline（含继承来源）、后台任务未接入关闭协议；实际锁争用须运行时观测。 |
| `security`（供应链与安全） | `deny` | 不可信值进入 SQL/Shell 结构位置，或 secret 流入已建模出口；识别参数化、转义及脱敏契约，说明未覆盖边界。 |
| `idiomatic` & `style`（地道写法） | `warn` | 具有已验证等价条件的冗余控制流、非必要 mut 与可配置复杂度规则；形状相似不代表行为等价。 |
| `restriction`（严格子集门禁） | `allow` | 按模块限制显式分配能力、浮点或 FFI；规则标识及范围版本化，不假设所有分配来自请求 Arena。 |

锁区间检查使用独立的 may\_suspend / may\_block 摘要，并分析锁持有区间及调用路径。挂起也可能来自任务等待、定时器、同步原语或运行时安全点；不能以 context.io 访问替代挂起分析。动态分派和未知 FFI 采取保守摘要，诊断说明已知路径、假设及适用锁种类。

### 10.3 可审阅修复与稳定诊断协议

* 自动修复分级：仅当适用前提、求值顺序、错误传播、销毁时机及相关可观察行为保持时，标记 MachineApplicable。补丁绑定源码、规则及配置版本，检测冲突并重新检查影响范围；其余建议提供预览。插入 reset、改变保留责任或将操作移出锁区间，不属于默认机械修复。
* 标准诊断属性：must\_use 报告结果或对象被直接忽略，不能独自保证事务提交/回滚、锁持有时间或资源关闭；这些义务由资源协议、类型状态、销毁规则或动态检查表达。deprecated 提供版本与迁移信息，replace\_with 只是候选目标，满足行为等价条件后才可生成自动补丁。\[13\]

```

@must_use("distributed lock guard releases immediately if dropped without binding")
struct LockGuard { key: String }

fn sync_inventory(cache: ShardedMap, sku: []u8) -> Result[void, RpcError] {
    let mut guard = cache.lock_shard(sku)
    // 诊断：持锁期间调用了可能挂起或阻塞的操作。
    // 可考虑缩小锁区间，但将 RPC 移出会改变读取与更新的并发次序。
    // 修复须验证快照、版本检查、重试等一致性条件，不能自动重排。
    let latest = try remote_erp.fetch_stock(sku)
    guard.put(sku, latest) // put 须满足第 3 章的保留契约，具体 API 待定。
}
```

设计原则：检查器应区分不可降级的错误、工程策略与启发式建议；每项分析都有成本与覆盖边界，修复须保持规定行为。规则命中、误报、分析耗时及修复后的回归结果共同决定质量，不承诺零成本或完整排除全部并发和信息泄漏问题。

## 11. 测试与确定性验证体系：keel test

### 11.1 测试发现与白盒 / 黑盒测试

测试宿主通过普通命名 `fn` 的 `@test`、`@fuzz` 和 `@bench` 发现用例。签名可显式写 `-> Result[void, E]` 并声明由宿主注入的参数。迁移保留展示名与发现 ID，仿真由测试配置选择。附录中的 `name:` 和 `mode: .sim` 用于说明展示名与宿主配置。旧 `test` / `fuzz` / `bench` 专用声明只在迁移期间兼容。

* 同文件白盒单测在包内声明 `@test` 函数，可访问包内声明。`try` 按函数显式声明的返回类型传播失败。生产构建识别声明和注解，但跳过测试专用的体检查、`comptime` 和代码生成。
* 黑盒集成与契约测试：tests/\*\_test.keel 作为外部调用包编译，通过公开契约访问目标包，不享有包内私有访问权限，用于验证接口易用性与封装边界。测试辅助导出与生产 API 的关系须明确。

### 11.2 分级隔离与可归属的资源检查

运行器区分构建复用、任务级并行与进程隔离。合编测试载荷可以减少构建成本，但不能据此推导各用例之间的全局状态或故障已经隔离。

1. **默认域级并行与按需进程隔离**：运行器为每个 test 装配独立 TestDomain，含专属 TestManager、随机种子、虚拟或受控时钟及资源账本。装配须核查 provider 的域归属、可变依赖与兼容性；独立包装对象不等于内部状态独立。在测试根入口通过 with (...) 覆盖 clock 等槽位时，应在服务投入使用前验证或重建依赖该槽位的 io、定时器等服务，不能留下两套不一致的时间或资源来源。单测需精确推进逻辑时间时，在测试函数起始处局部构造 let mut clk \= ManualClock.new(start: 1000.sec) 并通过根级 with (clock: clk.view()) { ... } 注入只读时钟视图，由测试体直接调用 clk.advance(...) 推进，不引入隐式全局时钟控制器。
2. **共享及外部边界**：不可变数据和显式声明的共享 fixture 可按契约共享；宿主文件、真实网络服务等另需命名与清理边界。满足这些条件的用例可同进程并行，域级 DI 本身不构成对任意宿主行为的强沙箱。涉及未受控 C FFI、进程级信号/环境变量或无法安全复位的底层故障时，使用 @test(isolation: .process)。可恢复 trap 受第 5 章限制，跨任务状态损坏或清理失败时停止复用当前 Worker；超时先取消，待任务与在途 I/O 按协议收尾后再回收存储。
3. **资源审计**：记录归属于用例的受管对象、借用/保留、任务、连接、分配及在途 I/O，并与初始基线和声明的共享 fixture 对照。TestDomain 的管理服务自身不直接算用户对象泄漏，但其关闭与资源归还仍须完成；生产根 Manager 常驻不意味着测试域可以跳过销毁。只有声明并受套件清理契约管理的共享资源可排除在单用例审计之外。未声明增长、未结束任务或未归还句柄使测试失败，不能靠清空域账本隐藏遗留占用。不能安全复位时更换 Worker；诊断提供已记录的创建/保留位置，并说明未覆盖的 FFI 与外部资源。
4. 结构化断言：expect\_eq 为具有明确比较语义的值生成字段差异；句柄、不透明 FFI、内部可变对象须明确比较身份、快照还是业务值，不递归比较任意可达图。expect\_snapshot 的表示需稳定处理地址、时间与随机字段，更新基线应显式呈现差异。

### 11.3 属性模糊测试与延迟基准

* 覆盖率引导 fuzz：类型化入口需要定义输入编码、生成器与约束，不承诺任意类型都可自动构造。迭代间按协议完成任务、借用及 I/O 收尾并恢复 Manager 等状态，Arena 只可优化部分临时分配；不可恢复故障更换隔离 Worker。失败材料保存输入/编码版本、测试工件、种子、初始状态、故障配置及预算。仅对可稳定重放的失败进行有预算的收缩，保持同一失败性质，不保证全局最小；确认后的语料进入 testdata/fuzz/ 回归集。
* bench 从样本集报告吞吐、P50/P99/P99.9、最大值、样本量、时长及重复波动，样本不足时标记不确定性。记录预热、并发、到达模型、硬件及构建模式；服务基准说明排队和超时计量，避免压测端停顿造成遗漏。真实耗时不使用 SimClock，CPU 周期只在支持时采集。分配按明确口径区分对象创建、池复用、实际存储申请、存活量、峰值与待回收量；零分配门禁声明范围，时间门禁基于受控环境和重复测量。
* **基准的设置与回调失败**必须传到运行器并标记为失败，不能静默计作成功样本。被测输入及结果应通过经验证的优化屏障保持实际计算，黑箱 API 名称仍属候选；明确计时是否包含结果销毁与资源归还，不能因丢弃结果而漏测清理成本。

### 11.4 有明确模型边界的确定性仿真

仿真用例在受控环境中复用业务逻辑，检查调度、时间、网络及存储故障。ContextFrame 提供替换入口，但全局 Manager 初始状态、调度选择、哈希随机化、外部线程和绕过接口的系统调用也必须受约束。
借鉴 FoundationDB 与 TigerBeetle 的仿真方法\[7\]\[16\]，Kovar 拟提供可控事件调度与基础设施模型。该能力须逐项实现和验证，不能仅由 context 白名单推出；同一工具链中的真实系统集成测试仍承担模型未覆盖行为的验证。

1. **首版（v0.1）三层仿真边界**：（a）确定性建模层包含单线程可控协程调度器、独立节点 DomainContext 与 SimManager、单调/墙上虚拟时钟及节点漂移、确定性 PRNG（标准库 Map / Set 默认哈希种子统一派生自当前运行域 context.rng，单测与仿真自动继承确定性种子）、虚拟 TCP/UDP 接口与声明了持久化语义的虚拟存储；（b）标准接口复用层允许依赖已建模网络、存储及其他能力的纯 Kovar HTTP、RPC、状态机与二进制协议进入仿真；（c）排除层包含真实数据库服务端进程（如 PostgreSQL/Redis）、未建模的原生 C FFI 系统调用与真实多核硬件内存序竞态。SimRuntime 对未建模能力直接拒绝，由真实环境集成测试覆盖。
2. **网络故障分层**：TCP 提供有序字节流，UDP 提供保留边界的数据报\[17\]\[18\]。TCP 模型支持分段读取、延迟、背压、半关闭、连接失败及网络分区；包层丢失和乱序须转换为符合 TCP 接口的交付或失败行为，不得直接重排或静默删除应用字节流中的中间字节。UDP 可注入丢失、重复与乱序，RPC 独立消息顺序另行建模。每种故障标明作用层次，socket API 级模型不等于完整 TCP 协议栈。
3. **存储与掉电边界**：区分可见但未持久化、已确认持久化及崩溃后恢复的状态，声明文件数据、元数据、目录项、写入原子单位和操作完成点。fsync 作用于模型指定对象，不隐含全局事务或目录项持久化；例如 Linux 文件 fsync 不保证所在目录中的文件目录项已持久化\[19\]。失败的同步不视为成功完成，部分写及在途 I/O 在崩溃切点的结果遵守所选模型。模拟掉电与正常关闭分别执行：宿主仍需回收模拟器资源，但不得替已崩溃节点执行额外 flush 或业务 defer。v0.1 SimStorage 采用精简 POSIX 文件子集，以 4KB 页为最小原子写单位，并显式区分文件数据 fsync 与父目录项（文件创建及 rename）fsync：模拟掉电切点按确定性种子随机丢弃或重排未完成 fsync 的脏页与未同步目录项，已完成 fsync 的数据与目录项严格持久化保留。
4. 虚拟时间：无可运行计算、相关任务均等待未来事件时，推进至下一事件。计算及事件处理仍消耗真实 CPU，实际加速比取决于负载。单调时间、墙上时间和节点偏差分别建模，deadline 不随墙上时钟回拨倒退；不固定承诺纳秒推进或千倍加速。
5. 确定性重放：固定测试工件、依赖/模拟器版本、初始状态、输入、配置、种子与受支持环境后，要求可观察仿真行为可重复。失败包还保存 Manager 重建信息、逻辑内存预算、事件/虚拟时间限额，必要时保存决策轨迹。宿主 OOM、OS 中止及真实墙钟超时单独归类；单个 u64 种子不保证跨版本、跨平台或指令级复现，跨平台支持须单独验证。\[16\]
6. **跨运行域（Domain）隔离与仿真节点代理边界**：编译器与检查器静态禁止跨不同 Domain（如不同虚拟节点、子测试域或隔离 Worker）直接传递或共享受管堆引用 T 及底层 OS 资源句柄，跨域交互仅允许传递深层不可变的值、独立地址值或经序列化/代理封装的消息。控制面 u.spawn\_node(...) 返回强类型节点代理 NodeProxy[Svc]，其方法调用在仿真框架内自动路由并切换至目标节点的独立 DomainContext 与 SimManager 执行，Universe 统一管理虚拟节点生命周期。同时，task.scope 按第 4.2 节定案的 Fail-Fast 契约自动将未单独 join 子任务的非预期错误向上传播并使测试失败，仅由 ignore\_net\_err 显式消费预期网络传输错误。

```
import std.testing.{expect_eq, sim}

// 1. 同文件单测；结束后执行约定范围的资源审计。
@test(name: "discount boundary calculation")
fn discount_boundary_calculation() -> Result[void, AnyError] {
    try expect_eq(calc_discount(price: 100_00, vip_level: 3), 80_00)
    return Ok(())
}

// 2. 覆盖率引导 fuzz；迭代间恢复状态并完成资源收尾。
@fuzz(name: "order binary frame roundtrip")
fn order_binary_frame_roundtrip(raw: []u8) -> Result[void, AnyError] {
    if let Ok(frame) = OrderFrame.decode(raw) {
        let encoded = frame.encode()
        let decoded_again = try OrderFrame.decode(encoded)
        try expect_eq(decoded_again, frame)
    }
    return Ok(())
}

// 3. 仿真仅覆盖已建模能力；本例检查故障重试后的幂等结果。
@test(name: "idempotent settlement under packet loss and clock skew", mode: .sim)
fn idempotent_settlement_clock_skew(mut u: sim.Universe) -> Result[void, AnyError] {
    u.net.set_drop_rate(0.15)
    // reorder 作用于包层、UDP 或独立消息，不改变 TCP 应用可见字节序。
    u.net.set_latency(min: 2.ms, max: 350.ms, reorder: true)
    u.clock.set_max_drift(40.ms)

    let ledger = u.spawn_node("ledger-primary", || LedgerServer.serve())
    let ledger_addr = ledger.addr  // 不借用节点存储的可交接地址值。
    let gateway = u.spawn_node("order-gw", || OrderGateway.connect(ledger_addr))

    // 故障阶段可能未提交，也可能提交但响应丢失；仅忽略预期传输错误。
    try task.scope(timeout: 60.sec) |s| {
        for _ in 0..8 {
            s.spawn(|| ignore_net_err(gateway.pay(idempotency_key: "ord-42", amount: 50_00)))
        }
    }

    // 恢复丢包后，以同一幂等键确认一次成功；成功须表示账本已提交。
    u.net.set_drop_rate(0.0)
    try gateway.pay(idempotency_key: "ord-42", amount: 50_00)
    // 有成功提交前提后检查总扣款；此前的重复请求不能造成额外扣款。
    try expect_eq(try ledger.query_deducted("ord-42"), 50_00)
    return Ok(())
}
```

示例边界：全部网络请求失败时不能断言恰好扣款一次，因此先确认一次成功提交。最终查询只验证当前结果；全过程“至多一次”还需在提交点或事件检查点持续检查。测试结束必须收尾仍可能改变状态的任务与 I/O。仿真模型、资源审计及真实系统测试共同提供证据，不能由单次测试推出任意故障下均正确。当前 Fail-Fast 契约由 task.scope 自动将未单独 join 的子任务非预期错误传播到测试。

### 11.5 增量测试选择与失败证据

测试拥有稳定 ID，关联源码、依赖版本、构建选项、fixture、测试数据与生成步骤。选择“受影响测试”须覆盖实际依赖；动态注册、反射、全局状态和外部数据导致依赖不完整时，应扩大执行范围，不能把编译依赖图直接当作测试影响的完整证明。
失败报告同时提供人类说明与机器可读记录，包含测试 ID、源码版本、隔离模式、输入、种子/轨迹、诊断编号及资源清理状态。超时、基础设施失败、断言失败与泄漏分别报告；基准波动不能混同语义错误。快照更新与回归语料晋升必须呈现差异，不自动将新结果视为正确。

## 12. 核心工程张力、潜在风险与 MVP 演进路线

### 12.1 潜在风险与架构缓解策略

| 潜在风险点 | 产生根源 | 架构缓解策略 |
| :---- | :---- | :---- |
| Debug 与 Release 性能落差 | 间接调用、特化及优化程度随工作负载产生差异；没有统一倍率 | 允许选择性优化热点库，复用满足相同 ABI 与契约的产物；基准同时报告构建和执行成本 |
| C 语言 FFI 栈切换开销 | 外部库的栈需求、阻塞、回调及保留指针与协程运行模型可能不一致 | 区分短调用、阻塞调用与回调；验证线程/栈切换和地址稳定性，开销按真实路径测量 |
| 复杂内存图结构的表达摩擦 | 嵌入借用规则尚未完成；循环关系、移除与句柄失效需要清晰表达 | 探索带类型及代际校验的句柄容器，定义失效错误与循环清理；局部性收益须测量 |
| `Debug 原生` / AOT 与混合执行的一致性 | 布局、数值、调用、清理或动态分派偏差可能造成跨模式行为分歧 | 共享语义与 ABI 规范；用反例、边界场景及差分测试覆盖执行结果和资源行为，保留后端独立验证 |
| `build.keel` 可编程灵活性与构建确定性冲突 | 若允许构建脚本在图构造期随意探测宿主机路径或执行外部隐式命令，将破坏全局 CAS 缓存与可重现构建 | `图构造求值器与原生 Step 分别约束输入、输出、能力及资源；LazyPath 表达依赖，执行隔离负责阻止未声明访问。无法封闭的任务不进入可共享的产物缓存。` |
| FFI 调用与系统调用绕过确定性仿真（DST） | 原生库可绕过 context 读取时间、随机或 I/O 并创建线程；仿真也可能遗漏 Manager 状态、存储持久性或资源预算。 | 仿真模式只允许已建模 I/O 与可信适配器；未支持的 FFI/原生系统调用应拒绝或转入独立真实环境测试。能力清单辅助约束，不能证明任意原生代码均受 SimRuntime 控制。 |

补充风险：若业务或第三方库在进程内绕过 `context.manager` 私自维护模块级原生静态可变状态（如 C FFI 内部全局缓存），仍会击穿同进程 `TestDomain` 隔离。对此，Kovar 在语言层禁止未受控模块级可变全局变量，并将含 FFI 的包通过 `keel.mod` 能力清单显式标记，默认导向子进程隔离测试。

### 12.2 按验收门槛推进的 MVP 路线

1. 阶段一：核心语义、检查与最小工具闭环
   以现代 C++（直连 LLVM C++ API 与 Arena 内存池）构建 Stage-0 宿主编译器 keelc，冻结 LL(1) 零回溯 EBNF 文法，跑通前端容错解析、keel check 静态检查与极速 Debug 原生代码生成闭环。先确定赋值、借用、错误及基本数值规则，建立接受/拒绝的最小例子。实现解析、类型检查、公共摘要、结构化诊断、Debug 原生生成器与 test 原型；同步提供最小 inspect/doc 输出和符号链接验证。comptime 先验证预算、依赖与来源，不同时追求复杂优化。
2. 阶段二：全局 Manager、结构化并发与受控测试
   实现对象访问/关闭/回收、任务取消、join 交接与在途 I/O 清理。确定测试资源归属和隔离边界，尽早加入可控调度、时钟、随机与 I/O 仿真原型；上线小规模、事实链明确的 lint。建立定义点受检单态化与模块 ABI，并覆盖请求、长连接及后台任务。
3. 阶段三：单平台 AOT、构建图与工程工具
   接入现成后端，验证 Debug 原生↔AOT、模块装载和 ABI；实现 build.keel 的受限图构造、可验证的 Step 执行和完整缓存键。以真实依赖失效为基础引入 CAS、语言服务复用、文档测试、机器文档与保守的增量测试选择。暂不同时承诺双 ISA 自研后端、卸载与在途热替换。
4. 阶段四：性能、验证范围与生态验收
   按渐进式切分路线完成 C++→Kovar 编译器自举验证（关联 [Issue \#33](https://github.com/jihuayu/keel/issues/33)）：以确定性 Kovar IR（.kir / C ABI）为切分边界，Stage-1 率先使用纯 Kovar 重写 Frontend（Lexer/Parser/AST）、Sema（多包符号表、双向类型推导、Trait/效果/借用检查）、Kovar IR Lowering 与 Driver，静态链接复用现有 C++ 后端库（libkeel\_backend.a：TirAnalyzer + LlvmBackend(LLVM 23\) + 内嵌 lldELF）与运行时，完成 Stage-0 → Stage-1 → Stage-2 → Stage-3 固定点验证（确保 Stage-2 与 Stage-3 产出的序列化 Kovar IR 及目标二进制字节级一致）。依据真实瓶颈安排特化、优化后端及增量链接，扩大 fuzz/bench 与仿真适配范围。记录硬件、负载、样本量、冷/热缓存、内存与恢复行为；验收 AI 首次正确率和修复成本。自研双后端、深度 LLVM 优化、热修补与自举由证据驱动，不绑定固定月份或未经测量的 80ms 目标。

## 13. 面向 AI coding 的语言语义与检查器

### 13.1 目标与设计基线

Kovar 将 AI coding 视为主要开发方式之一。语言与工具链应支持“查询真实契约、组合已有能力、局部修改、检查、修复”的流程，使生成代码的正确性依赖可执行规则，而非模型对项目惯例的猜测。源码保持适合人类阅读与审阅的文本形式；机器接口从同一套编译器语义模型产生。第 8–11 章分别规定构建、文档、检查与测试的实现边界，本章规定它们共同服务的语言语义与验收原则。
Vercel UI SDK 用原语契约约束行为组合，并提供运行结果检查与 Agent 交互接口\[1–4\]。Kovar 借鉴其组织方式：行为组合对应标准库协议，声明带来的约束对应语言检查义务，版本化文档与语义工具对应 Agent 的实际依赖查询。以下是针对 Kovar 的设计提案，不是 UI SDK 已经提供的编程语言能力。

### 13.2 契约声明产生检查义务

类型、借用方式、错误集合、效果限制和资源协议一经声明，就产生检查义务。编译器必须验证实现满足契约；无法验证时，应拒绝程序、要求明确的动态检查，或标识受信任边界。声明、自然语言解释和注释本身都不是证明。
例如，@pure 约束调用与状态访问，@no_alloc 约束已定义范围的分配，独占参数约束冲突别名，返回值保留必要的来源关系。资源协议须覆盖正常返回、提前返回、取消及规定的 trap 路径。自定义 Manager、FFI 和运行时只能在公开契约范围内提供保证，不能让调用方推导出更强结论。

### 13.3 局部推导与公共语义摘要

局部变量类型和部分内部效果允许推导，公共边界必须有稳定、可查询的语义摘要，至少包含参数访问方式、返回值依赖、错误集合、效果/能力需求及资源协议。隐式 context 的使用也进入摘要。
**局部双向类型推导与类型兼容规则**：包级公开函数签名、方法接口与结构体字段强制显式标注类型，彻底隔绝跨函数推导传染；函数体内部采用可解释的局部双向推导，为 None、空容器、无类型数值字面量及闭包参数从期望目标类型或唯一局部绑定获取类型，无法唯一确定时强制在绑定处显式标注（如 let x: Option[Order] \= None）；type Alias \= T 为透明别名，而具名 struct / enum 拥有独立名义类型身份，禁止跨名义类型隐式转换；函数值遵循“错误集合子集可拓宽、@pure / @no_alloc 可单向兼容至普通函数类型（反之禁止）”的子类型方向。
这些信息不要求全部写入源码签名，但必须进入 .bmeta 与依赖图。目标是让 AI 读取当前函数及直接依赖摘要后完成多数局部修改；涉及跨包实现依赖时仍查询真实依赖闭包。摘要改变触发相关检查，内联、特化、反射与 comptime 另行追踪实际实现依赖。

### 13.4 标准库提供可组合协议

标准库优先提供少量已定义清楚的事务、任务作用域、流、连接租约和受管对象访问协议。每个协议说明合法操作、状态转换、错误结果、取消行为和清理责任。组合后的行为应能由公开契约推导，避免框架内部存在调用方不可见的责任转移。
协议优先通过类型、ADT、Trait、所有权与显式错误表达。编译期已知的状态用静态规则检查；依赖外部输入或运行状态的条件用返回值或动态检查处理。全局 Manager 是其中一种能力，其自身存活时间不决定受管对象有效期，也不预设 Request 为 Arena 或 owner 树根。
**最小字节流 I/O 与连接池租约契约**：底层流原语区分允许短读短写的单次 read / write（read 返回 Result[usize, IoErr] 且 Ok(0) 明确代表对端正常 EOF）与循环读满/写满的 read\_exact / write\_all；当 read\_exact / write\_all 在传输部分字节后遭遇 I/O 错误或取消时，统一返回携带已完成字节进度的结构化错误（如 TransferErr { transferred: usize, cause: IoErr \| CancelErr }），避免调用方误判线上零副作用而盲目重放非幂等请求；在途内核缓冲区保活至底层完成确认，close(mut self) 保证幂等且关闭后再次读写确定性返回 IoErr.Closed；凡遇半写中断、超时取消或回滚失败致协议帧边界不明的连接，连接池租约自动将其标记作废（Tainted）并销毁，禁止放回空闲池复用。

### 13.5 检查能力分层并报告保证范围

* 静态检查：验证类型、确定初始化、既定所有权/借用规则、分支穷尽、效果和能力约束。失败必须能指向具体规则及证据。
* 动态检查：验证动态对象身份、状态、资源预算及运行时装载边界；规定失败形式和清理责任，不能伪装成已经静态证明。
* 有界状态检查：在明确规模与假设下探索任务交错、取消和资源状态转换，报告搜索边界，不能将未发现反例等同于无限状态正确。
* 仿真与测试：检查业务结果和故障场景，记录输入、种子与轨迹；通过测试不代表全部输入都正确。UI SDK 的模式检查同样不能直接外推为语言的完整形式化证明\[2\]。

第一版不追求任意业务后置条件的自动证明。先为有限协议建立可执行规则，并用运行时场景验证规则与实现一致。

### 13.6 诊断提供事实链与修复条件

诊断包含稳定规则编号、源码位置、涉及符号、期望契约、实际事实与冲突路径，同时输出人类可读文本和结构化数据。例如“对象销毁时仍有借用”应指出借用建立、销毁与后续使用三处，而不是只报告生命周期错误。
生成代码错误应定位至原始类型、字段或注解。修复建议必须说明前提与影响：延迟销毁会延长占用，复制会增加成本，获取共享所有权会改变保活责任。检查器不得自动深拷贝、promote、吞并错误或引入不安全转换来掩盖冲突；机械修复与需要设计判断的修改应区分。

### 13.7 面向 Agent 的语义工具

工具链提供范围受控的查询与验证接口。以下命令仅为候选形态：
`keel inspect symbol order.service.summarize --format=json`
`keel inspect mgr-graph --package order.service --format=json`
`keel check --changed --format=json`
`keel test --scenario cancellation --seed=42`
inspect 返回项目实际依赖版本中的签名、契约、用例与影响关系（JSON 模式显式回显每个 new 表达式推断归属的 Manager 角色、栈→堆提升点，以及隐式触碰的 context 槽位与 may\_suspend 传播链）；mgr-graph 导出跨 Manager 对象持有关系图与赋值调用链，辅助架构审阅与生命周期策略检查；check 检查当前源码快照及受影响的依赖闭包，而非仅检查改动行；test 运行指定场景并提供可复现失败。结果应带源码版本、语言/工具链版本和检查范围，避免把过期诊断用于并行修改。
工具支持未完成代码的解析及局部检查，减少一处错误造成的噪声。API 文档、契约索引与最小用例随依赖版本发布，让模型按需读取实际可用能力；这借鉴 UI SDK 的语义交互与按版本读取文档方式\[3–4\]。

### 13.8 生成代码可追溯，执行模式共享语义

comptime 与派生代码保留来源映射：原始类型、字段、注解、生成规则及输入依赖。工具允许查看展开结果及依赖，诊断回溯到用户可修改的位置；生成代码继续接受普通检查，不因来自派生器而绕过规则。
编译期求值明确资源预算、允许输入及宿主与目标平台的差异。Debug 原生轨道与 AOT 共享类型、数值、所有权、错误及资源行为；通过规范、边界用例和差分测试验证后端一致性。运行时加载也必须满足模块与 ABI 契约；性能及时序差异不算已保证一致。

### 13.9 以独立任务验收 AI coding 能力

建立固定任务集，覆盖接口修改、错误传播、资源清理、并发取消、泛型组合、编译期派生与跨执行模式行为；既包含正确实现，也包含检查器必须拒绝的最小反例。验收条件应与代码生成过程相对独立。
记录首次正确率、修复轮数、所需上下文量、错误 API 使用、检查耗时及最终行为正确性。不能只看编译通过率，不能把放宽契约、关闭检查或删除失败测试计为成功修复。记录语言、依赖、模型和工具链版本，优先完成“可查询契约、快速检查、事实链诊断、可复现测试”的闭环。

## 14. 待决事项与参考依据

### 14.1 下一轮需收敛的语义决策与已确定基线

* **容器内部布局与闭包捕获细则**：在已冻结方案 A（`struct`/`enum` 纯值、显式 `ref T` 受管引用、`@unique` 独占资源、`@view` 栈专用视图）、String / Bytes UTF-8 与原子引用计数切片及 CopyFrom 契约的基础上，闭包整绑定捕获与跨挂起视图检查已定案于第 5.1 节；Stage-0 编译器继续细化标准容器迭代器借用守卫开销消除。
* **阻塞 C FFI 隔离与内核异步 I/O 回收水线**：在已冻结 C ABI 边界、取消传播与收尾超时页冻结规则的基础上，结合 Linux io\_uring / epoll 与平台异步后端实测阻塞 FFI 专用卸载线程池水位及 Chunk 冻结告警阈值。
* **共享泛型见证表与动态装载 ABI 细节**：在已冻结孤儿规则、默认非挂起 Trait 极性与 .bmeta 摘要指纹的基础上，敲定 TypeMetadata、ValueOps 与 meta.builder 的二进制编码细节及跨平台符号重定位格式。
* **性能基准与验收度量**：以明确硬件平台、工作负载、并发规模和冷/热缓存状态测量 Debug 原生编译延迟、协程栈物理页水位、Chunk 页池复用率及 P99/P99.9 尾延迟，以实测数据驱动特化与优化策略。
* **已收敛的语言与运行时基线（2026-11-24 ~ 2026-11-25 确认，含类别 B 最终裁决）**：（1）普通 `build_cfg` 分支均做名称、类型与依赖检查，平台底层实现按 target 源文件绑定；（2）未处理 `Result[T, E]` 属不可降级语言错误，每条未观测 `Result` 携带唯一可转移处理义务（v0.1 禁隐式复制），非 `void` 载荷须由 `catch` 提供兼容值或 `match` 消费；（3）文档采用独立 `.bdoc`，doctest 合编并在 Debug 原生轨道执行；（4）根默认管理器（`mem` / `task` / `err`）在运行域入口注入，闭包按调用点传递 `ContextFrame`，自定义扩展统一使用强类型 `Key[T]`（取代 `@context_value`）；（5）采用方案 A 内存与所有权模型（第 3.7 节）：移除 `@value` 注解，所有 `struct`/`enum` 默认为纯值，由 `new T { ... }` 分配显式 `ref T`（默认共享只读，写入须经静态独占路径或同步原语；长 `String`/`Bytes`/`AnyError` 共享内部 RC，公开 `Frozen[T]`/`Arc[T]` 延后），显式 `move` 仅用于 `@unique` 资源/守卫与 `move x: T` 消费参数，`@view`/`@borrow` 收窄至 `@no_alloc` 零拷贝解析；废除 Stage-0 临时全局 `arena_*` 内建函数，统一使用 `std.mem.ArenaMgr`；（6）确立块级 `defer` 契约、结构体禁嵌裸切片、`task.scope` Fail-Fast、IEEE 754-2008 数值与全模式溢出 `trap`（v0.1 `trap` 采集预分配致命包并中止，单任务恢复延后至 v0.2）；（7）确立正交 `MemManager` / `TaskManager` / `ErrorManager` / `CopyFrom` Trait 家族及池化有栈协程底座，**普通代码默认可挂起（无染色并发），临界区/C 回调/`@pure` 使用 `@no_suspend`（`.bmeta` 自动推导记录 `may_suspend: bool`）**，统一使用 `fn f(...) -> T` 返回语法与 `Result[T, E]`，取消独立运行期 VM；（8）支持跨函数 `@borrow`、三档函数类型 `fn(A) -> B <: fn mut(A) -> B <: fn move(A) -> B`（16 字节胖指针，C 回调 `extern "C" fn`）、受限常量泛型 `[T, const N: usize]`、封闭 `std.ops` 运算符与 `as`/`From`/`TryFrom` 转换、字典序错误联合、`Atomic[T]` 与 `Handle[T]`（`SlotMap`）；（9）v0.1 目标平台分级为 Linux `x86_64`/`aarch64`（Tier-1）与 macOS `aarch64`（Tier-2），Windows `x86_64` 保持宿主/COFF 代码生成/CI 验证状态而发布 ABI 延后至 v0.2。
* **Context 通用内联与文件系统/网络能力分层基线（2026-11-25 确认）**：（19）明确将 `context.io` 收敛为底层异步调度驱动（IoEngine），高层文件能力与网络能力分别通过独立 `context.fs` 与 `context.net` 槽位暴露以实现精确能力隔离；`context.fs` 支持在 `TaskScope` 中单调收窄（Monotonic Attenuation），且文件/目录关闭与清理原语在取消态 `defer` 中走受控收尾预算（等价 `.shielded`）；TIR → Release AOT 引入通用 Context 槽位去虚化与内联优化 Pass（关联 GitHub Issue [\#26](https://github.com/jihuayu/keel/issues/26)、[\#27](https://github.com/jihuayu/keel/issues/27) 与 [\#31](https://github.com/jihuayu/keel/issues/31)）。
* **闭包逃逸托管、dyn Trait ABI、Iterator 与 v0.1 平台分级基线（2026-11-25 确认）**：（20）(a) 闭包全量静态逃逸分析：不逃逸栈驻留、逃逸自动归对应目标 MemManager 托管并纳入 mgr-graph，无需额外 own fn 语法；(b) dyn Trait / own dyn Trait 冻结 16 字节胖指针与 vtable\_ptr \== 0 空位压缩，无 Drop 下由 Trait 继承 Closer 拦截 @must_use 资源漏关；(c) for 循环基于标准 Iterator Trait 区分只读 iter() / 可变 iter\_mut() / 消费 into\_iter() 与 for try；(d) 明确 v0.1 目标平台分级：Tier-1 生产一等目标 Linux x86\_64/aarch64、Tier-2 开发机一等目标 macOS aarch64、Tier-3 Windows x86\_64 延后至 v0.2（v0.1 仅保持标准库接口跨平台中立）。关联 GitHub Issue [\#8](https://github.com/jihuayu/keel/issues/8)、[\#9](https://github.com/jihuayu/keel/issues/9)、[\#33](https://github.com/jihuayu/keel/issues/33) 与 [\#34](https://github.com/jihuayu/keel/issues/34)。
* **底层内存分配器、密码学底座、零反射 JSON/SQL 与云原生可观测性基线（2026-11-25 确认）**：（21）(a) 确立 std.alloc 底层字节/页分配器（Allocator 支持 try\_resize 原地扩缩容，64KB 对齐 ChunkPool 支持 MADV\_FREE 水位懒回收与收尾超时 freeze\_chunk 页冻结）与上层 std.mem 正交分层，默认静态内嵌 mimalloc（mi\_heap\_t 隔离堆）并提供 FaultInjectAllocator 支撑 OOM 恢复单测（[Issue \#29](https://github.com/jihuayu/keel/issues/29)）；(b) std.encoding.json 明确摒弃 serde 通用 Visitor 与 Content 堆缓冲树，采用具体 JsonReader/JsonWriter + mark/rewind 零缓冲两遍扫描、强类型 @json(...)、内置三态 Patch[T] 与挂靠请求 ArenaMgr 的 O(1) 销毁 JsonValue（[Issue \#30](https://github.com/jihuayu/keel/issues/30)）；(c) std.net 引入独立 context.net 槽位（OsNet/SimNet/DeniedNet）、TcpStream.split 栈借用双工拆分与纯 Kovar 异步 DNS / TLS 1.3 状态机，底层密码学算子与 X.509 静态内嵌 FIPS 140-3 认证的 AWS-LC 与轻量 BLAKE3，配防泄漏清零护栏 SecretBytes（[Issue \#31](https://github.com/jihuayu/keel/issues/31)、[\#34](https://github.com/jihuayu/keel/issues/34)）；(d) std.sql 采用零堆 @view SqlTemplate 防注入模板、基于 std.meta 的 FromRow 编译期派生、流式游标 query\_stream 及取消/异常协议帧不明时的 Tainted 物理连接销毁逐出（[Issue \#32](https://github.com/jihuayu/keel/issues/32)）；(e) std.obs 统一 context.trace、编译器内建 with (trace: span) 作用域守卫（出块自动插桩 span.end）、零装箱短路 log"..."、每核分片 OpenMetrics 与常驻环形飞行记录仪 jfr（[Issue \#35](https://github.com/jihuayu/keel/issues/35)）。
* **语言内核类型系统与借用/ABI 闭环补全基线（2026-11-25 确认）**：（23）(a) 确立跨函数返回 `@view` 或包含该类型的值触发 `E0712`，裸切片的 `@borrow` 来源契约单独处理；(b) 确立高阶函数类型三档调用契约 `fn(A) -> B <: fn mut(A) -> B <: fn move(A) -> B` 与统一 16 字节胖指针 ABI（Option 享 code\_ptr \== 0 空位压缩，C 回调专用 8 字节 `extern "C" fn`）；(c) 确立受限常量泛型 \[T, const N: usize\] 与定长数组 \[N\]T（标量常量参数、禁类型级算术依赖表达式、融入共享泛型 TypeMetadata）；(d) 确立封闭标准运算符 Trait（std.ops 算术/位运算与 Index/IndexMut，禁自定义符号与隐式 Deref）及 as / From / TryFrom 三层显式转换分工；(e) 引入 std.core.Frozen[T]（8 字节非空 ARC 盒装，计入创建点 context.budget 且独立于局部 ArenaMgr）完备支持递归不可变 ADT；(f) 冻结错误联合字典序紧凑判别式 ABI、类型/变体双层穷尽 match 以及 AnyError 的 SSO/ARC 跨请求池安全存储；(g) 明确 Atomic[T] 1–8 字节标量约束、unsafe impl Send / Share 绑定 .unsafe 能力审计，以及 Handle[T] 作为库级 8 字节非零代际索引值类型的边界。
* **编译器渐进式自举切分基线（2026-11-25 确认）**：（22）确立以确定性序列化 Kovar IR（.kir / C ABI）作为首版自举切分边界：Stage-1 用纯 Kovar 重写前端、Sema 与 Kovar IR Lowering，静态链接复用 C++ libkeel\_backend.a（TirAnalyzer + LLVM 23 + 内嵌 lldELF）与 C 运行时，执行 Stage-2 \== Stage-3 双重固定点门禁（[Issue \#33](https://github.com/jihuayu/keel/issues/33)）。
* **v1.0 世界分级模态内核最终架构收敛基线（2026-11-27 锁定，完整权威规范见 [`docs/design/v1-modal-kernel.md`](design/v1-modal-kernel.md)）**：（24）确立 **AI Coding Agent 为默认第一代码作者** 并冻结七条黄金法则 **R1–R7** 与砍除清单：(a) **R1–R2 封装孤岛与三点引用格**：原始 `ref` 仅存于词法 `m.with_mut` / `m.with_ref` 内（返回 `R: ModeCrossing`），块内允许协程 I/O 挂起与跨核迁移（`LocalMut: Send + !Sync`）；`ref mut T <: ref T`、`ref frozen T <: ref T`，普通 `ref T` 禁止存入堆字段；嵌套 `inner.with_mut` 将外层降级为 `TempRo`，持久跨岛边走 `m.import(&frozen_cfg)` 无环 DAG 岛级 `Arc[FrozenIsland]`；(b) **R3 0%-RC 字符串与冷 Slab `AnyError`**：`String`/`Bytes` 统一为 24B German 布局（SSO `<= 23B` | `STATIC_LITERAL` | `ISLAND_PTR`，0% RC）；`AnyError` 为分离式不可变移动专用冷 Slab 包（`ModeCrossing`）；跨临时池带出 DTO 显式调用 `scratch.evacuate(dto)`；(c) **R4 纯 8B `ref` 与 `SlotMap` 拆分**：彻底删除正常路径的 64KB Chunk 代际检查与隐式 `RefCell`（调试走 `--sanitize=mem`）；复用池强制走 `SlotMap[Tag, T]` + 8B `Handle[Tag]`；`enum` `match` 拷贝析出、`Vec`/`Map` 禁裸内部指针并配 32 位 `version` + `iter_pin`、标准库底层提供 `UnsafeCell[T]`；(d) **R5 静默期可选单岛微 GC 与 `task.scope` `adopt`**：`LocalGcMgr` 仅在静默点从 `island.root` 精确非移动清扫（0 栈图/0 写屏障/0 安全点）；`task.scope` 父岛为 `TempRo`，子 `ArenaIsland` 通过 `adopt(move child)` O(chunks) 拼接归并；(e) **R6 `using` / `errdefer`、`cleanup_top`、`io_uring` 与 `@effects_of`**：引入移动撤防 `using` 与失败回滚 `errdefer`；以纤程侵入式栈链 `cleanup_top` + 用户态寄存器恢复替代 `siglongjmp`（保留 `NoUnwind` 与 `< 1s` 构建）；`with` 采用 16B 栈上证据帧；`io_uring` 强制 `move` `@unique IoBuf` -> `@unique InFlightIo` + 孤儿 CQE 回收表；高阶效应多态采用头部 `@effects_of(f)`；(f) **R7 崩溃净洁 `isolate`、粘滞取消与统一 `Context` 槽位**：砍除 `ErrorManager.on_err`，收敛为 `@no_suspend fn decide` + 强类型 `TrapKind` + `[8]usize` PC 快照 + 类型透明 `with (err)` + 崩溃净洁 `std.err.isolate[T: ModeCrossing]`；粘滞电平触发取消 + `with_cancel_shield`；统一 `DomainSlot` / `ScopedSlot`（含 `BudgetLedger`、`net.allow_egress` 与逃逸闭包 `AttenuationCap`）；(g) **砍除清单、Spring AOP 替代与 P0 底座**：正式砍除默认 VWT 共享泛型字典（改为定义点受检 `[T: Trait]` + Typed HIR 单态化 + CAS）、`gen fn`/`yield`、假 `@derive(copy_from)`、核心层 `@unroll`/`@simd`/`@prefetch`/`@multiversion`；拆分 `.bmeta`（纯头部契约）与 `.sema.json`（体推导遥测），限定 `std.meta.fields` 仅反射 `pub` 字段；明确拒绝 Spring 式隐式 AOP 与运行期代理，采用「`with` + Tier 3 `@annotation` 外层路由包装 + `@effects_of` 显式组合子」三层替代；**P0 首要工程任务为在 `stage1/` 建立真正 Typed HIR 与语义 CFG**。

下列资料用于说明设计来源与核查具体机制；Kovar 的语义、API 和实现路线仍以本文的明确约束与待决项为准，不能把其他系统的保证直接移植为本语言的保证。
\[1\] [Vercel UI SDK：原语定义与契约检查](https://ui-sdk.dev/docs/core/kernel/define-a-primitive)。借鉴声明约束和行为组合的组织方式。
\[2\] [Vercel UI SDK：测试与模式检查](https://ui-sdk.dev/docs/core/testing)。区分静态约束、运行结果检查和完整正确性保证。
\[3\] [Vercel UI SDK：连接 Agent](https://ui-sdk.dev/docs/agents/connect-an-agent)。借鉴通过真实语义接口观察和执行，而不是猜测内部结构。
\[4\] [Vercel UI SDK：与 Agent 构建](https://ui-sdk.dev/docs/agents/build-with-an-agent)。借鉴按项目实际版本获取文档与按需查询。
\[5\] [Swift ABI：Type Metadata](https://github.com/swiftlang/swift/blob/main/docs/ABI/TypeMetadata.rst)。供类型元数据与值操作设计参考；不表示 Kovar 必须采用相同布局。
\[6\] [Rust Compiler Development Guide：增量编译](https://rustc-dev-guide.rust-lang.org/queries/incremental-compilation-in-detail.html)。供依赖验证与缓存失效设计参考。
\[7\] [FoundationDB：Engineering](https://apple.github.io/foundationdb/engineering.html)。供受控调度与确定性仿真方法参考。
\[8\] [Linux RCU：设计要求](https://cdn.kernel.org/doc/html/latest/RCU/Design/Requirements/Requirements.html)。供读侧保护、静止状态与延迟回收边界参考。
\[9\] [LLVM Language Reference：参数属性](https://llvm.org/docs/LangRef.html#parameter-attributes)。noalias、readonly 等属性按各自准确语义发射。
\[10\] [Zig Build System](https://ziglang.org/learn/build-system/)：Step DAG、构建选项与生成文件。
\[11\] [Bazel：Hermeticity](https://bazel.build/basics/hermeticity) 与 [Sandboxing](https://bazel.build/docs/sandboxing)。供显式输入、受控执行及缓存正确性参考。
\[12\] [Rust 2024：合并文档测试](https://doc.rust-lang.org/edition-guide/rust-2024/rustdoc-doctests.html)。合并构建与独立执行进程是不同层面的选择。
\[13\] [Rust Reference：诊断属性](https://doc.rust-lang.org/reference/attributes/diagnostics.html)。供 lint 等级、理由与 must\_use 的作用范围参考。
\[14\] [Cargo：Build Scripts](https://doc.rust-lang.org/cargo/reference/build-scripts.html)。供输入变化声明及 host/target 边界参考。
\[15\] [Clang：Cross-compilation](https://clang.llvm.org/docs/CrossCompilation.html)。供目标工具链、sysroot 及链接前提参考。
\[16\] [TigerBeetle：VOPR](https://github.com/tigerbeetle/tigerbeetle/blob/main/docs/internals/vopr.md)。供受控模型、种子与固定版本的失败复现方式参考。
\[17\] [RFC 9293：TCP](https://www.rfc-editor.org/rfc/rfc9293.html)。用于核查有序字节流、分段与包层故障的边界。
\[18\] [RFC 768：UDP](https://www.rfc-editor.org/rfc/rfc768.html)。用于核查数据报边界、交付及重复保护的限制。
\[19\] [Linux man-pages：fsync(2)](https://man7.org/linux/man-pages/man2/fsync.2.html)。用于核查文件与目录持久化的区别；其他目标按所选模型分别规定。
\[20\] [Rust std::option：Representation](https://doc.rust-lang.org/std/option/#representation)。借鉴逐类型、带条件的表示保证；不直接推定 Kovar 的 Handle 或 dyn Trait 布局。
\[21\] [Rust std::alloc::handle\_alloc\_error](https://doc.rust-lang.org/beta/std/alloc/fn.handle_alloc_error.html)。供默认无错分配表面、OOM 进程中止与显式可失败分配 API 的分工边界参考。
\[22\] [Rust Reference：Numeric types](https://doc.rust-lang.org/reference/types/numeric.html)。供固定位宽整数与 IEEE 754-2008 binary32/binary64 浮点类型规范参考。
\[23\] [The Rust Programming Language：Data Types（Integer Overflow）](https://doc.rust-lang.org/book/ch03-02-data-types.html)。供显式 wrapping\_\* / checked\_\* / overflowing\_\* / saturating\_\* 算术方法族设计参考（Kovar 在全模式统一溢出 trap 以保持 Debug 原生轨道与 Release AOT 语义一致）。

## 附录 A：Kovar 核心语法与工程示例

本附录使用 v0.4.2 目标语法。业务服务、运行器参数和测试数据用于说明机制，示例依赖按各节契约补齐。

### A.1 包、导入、代数类型与模式匹配

```
package order.service

import std.time.Duration
import infra.http.{HttpRequest, HttpResponse}

pub struct OrderItem: Json {
    pub sku: String,
    pub qty: u32,
    pub note: Option[String] = None,
}

// 代数枚举 (enum)
pub enum PayStatus {
    Pending,
    Paid(tx_id: u64, at: i64),
    Failed(reason: String),
}

// 穷尽匹配、可选值回退与方括号泛型。
pub fn summarize[T: Display](item: OrderItem, status: PayStatus, tag_prefix: T) -> String {
    let tag = match status {
        .Pending => "waiting",
        .Paid(tx_id, _) => "ok:" + tx_id.to_str(),
        .Failed(r) => r,
    }
    let memo = item.note ?? "none"
    return tag_prefix.fmt() + ":" + tag + "/" + memo
}
```

### A.2 纯值结构（`struct`）、显式 `ref T` 受管引用与 MVS 契约

```
// 1. 普通 struct：方案 A 下默认皆为纯值（无需 @value）；不含浮点的纯数据字段自动推导 Copy / Send + Share / Eq / Hash
pub struct Money {
    pub currency: u16,
    pub cents: i64,
}

pub struct OrderSnapshot {
    pub order_id: u64,
    pub total: Money,
    pub coupon: Option[String] = None,
}

@pure
pub fn apply_fee(snap: OrderSnapshot, fee_cents: i64) -> OrderSnapshot {
    let next_total = Money { cents: snap.total.cents + fee_cents, ..snap.total }
    return OrderSnapshot { total: next_total, coupon: Some("FEE_APPLIED"), ..snap }
}

// 2. 独占资源（@unique）：仅 @unique 资源或消费参数需要显式 move
@unique
struct Account {
    id: u64,
    balance: i64,
    stream: Option[TcpStream] = None, // 独占 OS 资源句柄，Option 享空位压缩
}

fn inspect(acc: Account) -> i64 { return acc.balance }          // 默认只读借用
fn deposit(mut acc: Account, delta: i64) -> void { acc.balance += delta } // 双向强制标记 `mut`
fn archive(move acc: Account) -> void { ... }                   // 显式 `move` 转移所有权

// 3. 栈构造 (let) vs. 显式堆创建 (new / new(mgr))
struct Session {
    uid: u64,
    prof: OrderSnapshot,               // 内联值字段
    recent_ord: Option[ref Order],     // 显式受管堆引用槽位（Option[ref T] 享空位压缩）
}

fn handle_checkout(mut conn_sess: ref Session, stack_snap: OrderSnapshot, mut conn_mgr: ArenaMgr) -> void {
    conn_sess.prof = stack_snap

    // 显式指定目标管理器放置（无隐式自动领养）
    conn_sess.recent_ord = Some(new(conn_mgr) Order { id: 88, cents: 199_00 })

    // 独立创建局部 ArenaMgr：@unique 栈守卫离开作用域时自动触发 destroy()
    let req_mgr = ArenaMgr.create(budget: 64.kb)
    with (mem: req_mgr) {
        let temp_ord = new Order { id: 89, cents: 50_00 } // 始终分配于当前 context.mem (req_mgr)
        conn_sess.recent_ord = Some(new(conn_mgr) Order { id: temp_ord.id, cents: temp_ord.cents })
    }
}

fn demo_mvs() -> void {
    let snap1 = OrderSnapshot { order_id: 9, total: Money { currency: 840, cents: 5000 } }
    let snap2 = apply_fee(snap1, 100) // 纯值传参后依然有效，可继续读取

    let mut a = Account { id: snap1.order_id, balance: snap2.total.cents }
    let _ = inspect(a)
    deposit(mut a, 50)
    let mut moved_a = move a          // @unique 资源须显式 move 转移所有权
    a = Account { id: 10, balance: 0 } // `mut a` 被 move 后重新赋值，恢复为已初始化状态
    archive(move moved_a)             // `moved_a` 所有权已转移，后续不可再访问
    archive(move a)
    let mut acc = Account { id: 1, balance: 100, stream: Some(TcpStream.connect("127.0.0.1:8080")) }
    if let Some(mut s) = acc.stream {  // 默认独占可变借用，不消耗原 Option[TcpStream]
        s.write_all("ping") catch {}
    }
    if let Some(mut s) = acc.stream {    // 借用式幂等 close(mut self) + 置 None，无需 .take()
        s.close() catch e { context.trace.warn("close failed", (err: e)) }
        acc.stream = None
    }
}

// 4. 零拷贝栈视图结构体（@view struct）：仅限栈帧使用，禁止 new 到任何 mgr 或逃逸借用源
@view
struct HeaderView {
    name: []u8,
    value: []u8,
}
```

### A.3 结构化错误联合（`Result[T, E]`）、消费硬规则与 `using let` / `defer` / `errdefer`

```keel
enum OrderErr { Expired, InsufficientBalance }
enum DbErr { Timeout, Deadlock }

// 多错误联合 + try 无损子集拓宽；资源清理使用 using let、errdefer 与 defer
pub fn settle_order(mut tx: DbTx, order_id: u64) -> Result[Receipt, OrderErr | DbErr] {
    // errdefer 仅在返回 Err / 取消 / trap 时按 LIFO 逆序执行，彻底免除提交状态标志样板
    errdefer {
        tx.abort_if_uncommitted() catch {}
    }

    // 提取标量快照，结束只读借用后再修改和提交事务
    let (saved_id, user_id, amount, expire_at) = {
        let order = try tx.get_order(order_id)
        (order.id, order.user_id, order.amount, order.expire_at)
    }
    if context.clock.now() > expire_at {
        return Err(OrderErr.Expired)
    }
    try tx.deduct_balance(user_id, amount)
    try tx.commit()
    return Ok(Receipt { order_id: saved_id, paid: amount })
}

// 不可降级的错误消费硬规则（属于 keel check 硬错误，不可 @allow）
fn error_consumption_rules(mut tx: DbTx) -> void {
    // settle_order(mut tx, 1)              // 编译错误：未处理 Result[T, E]
    // let _ = settle_order(mut tx, 1)      // 编译错误：禁止用普通 `let _` 静默吞错

    // 合法方式 1：显式 catch 捕获处理或明确丢弃
    let receipt = settle_order(mut tx, 1) catch err {
        context.trace.warn("settle failed", (err: err))
        return
    }

    // 合法方式 2：统一使用显式 catch {} 忽略预期失败（不引入额外 discard_err 原语）
    emit_best_effort_metric(receipt.order_id) catch {}
}
```

### A.4 context 依赖注入、分级作用域与 pure 约束

```
// @pure 函数：静态禁止触碰任何 context 槽位与外部状态
@pure
pub fn calc_discount(price: Cents, vip_level: u8) -> Cents {
    let mut rate = if vip_level >= 3 { 85 } else { 95 }
    if price >= 100_00 { rate -= 5 }
    return price * rate / 100
}

// 1. 域级根装配（with）：仅允许在运行域入口一次性注入 manager / io / clock / rng
pub fn main() -> Result[void, ExitErr] {
    Runtime.boot with (
        ProdManager.default(),
        io: IoEngine.auto(),
        clock: SystemClock.new(),
        rng: OsRng.new(),
    ) {
        try HttpServer.listen(":8080", handle_request)
    }
}

// 2. with 派生：deadline / budget 收紧，trace 派生关联 Span；出块恢复调用方视图。
fn handle_request(req: HttpRequest) -> Result[HttpResponse, HttpErr] {
    with (
        deadline: 250.ms,  // 入块时换算成单调钟截止，并与父截止取较早者。
        trace: context.trace.span("http.order", (path: req.path)),
    ) {
        // 显式业务服务创建会话，并通过借用式幂等 close() 确保退出时释放
        let now = context.clock.now()
        let mut session = try auth_svc.create_session(req.token, now)
        defer { session.close() catch {} }
        return try dispatch(req, session)
    }
}

pub struct AuthContext {
    pub tenant_id: u64,
    pub user_id: u64,
}

pub let AUTH_KEY: Key[AuthContext] = Key[AuthContext] {}

fn handle_auth(req: HttpRequest) -> Result[HttpResponse, HttpErr] {
    with (AUTH_KEY: AuthContext { tenant_id: 100, user_id: 42 }) {
        let Some(auth) = context.get(AUTH_KEY) else {
            return Err(HttpErr.Unauthorized)
        }
        return try process_user_request(auth.user_id)
    }
}
```

### A.5 闭包（Closure）与结构化并发（task.scope / Supervisor）

```
// 闭包默认采用调用点传递 context（不隐式捕获创建点的 TaskScope）
// 函数类型支持 `@pure` 约束，禁止传入带 I/O 或随机副作用的回调
type Comparator[T] =
    @pure
    fn(T, T) -> Ordering

fn sort_by[T](mut items: []mut T, cmp: Comparator[T]) -> void {
    ...
}

pub fn fetch_dashboard(uid: u64) -> Result[Dashboard, RpcErr | CancelErr] {
    let profile_req = ProfileQuery { uid: uid, include_acl: true }

    // 1. 共享 DomainScope；截止为 min(父截止, 当前单调时间 + 200ms)，trace 派生子 Span。
    let (profile, orders, unread) = try task.scope(timeout: 200.ms) |s| {
        let p = s.spawn(|| user_client.query(profile_req))
        let o = s.spawn(|| order_client.recent(uid, limit: 10))
        let u = s.spawn(|| notify_client.unread_count(uid))
        (try p.join(), try o.join(), try u.join())
    }

    // 2. 后台任务保持同一 DomainScope，由 Supervisor 接管预算、接纳、错误和关停责任。
    // 不隐式继承请求 deadline / budget；已有资源的保留及记账责任须交接。
    // 捕获值必须覆盖后台任务存活期，不能借用即将退出的请求栈。
    // 如需追踪关联，通过显式值捕获或 trace_link 传递 Span ID
    let origin_span = context.trace.span_id()
    Supervisor.spawn_detached(trace_link: origin_span, || {
        audit_client.record_view(uid) catch {}
    }) catch e { context.trace.warn("audit task dropped under backpressure", (err: e)) }

    return Dashboard { profile: profile, orders: orders, unread: unread }
}

struct HttpMgr: MemManager, TaskManager, ErrorManager { ... }

fn start_server() -> Result[void, ExitErr] {
    let http_mgr = HttpMgr.new()
    with (http_mgr) {
        // 静态展开绑定 context.mem、context.task、context.err 独立槽位
        try HttpServer.listen(":8080", handle_request)
    }
}
```

### A.6 Trait 多态、类型化注解与受控 comptime 反射

```
// 强类型编译期注解（普通结构体，拼写错误编译期即报错）
@annotation(targets: [.struct, .field])
pub struct orm {
    pub col: Option[String] = None,
    pub pk: bool = false,
}

pub trait TableRow {
    comptime fn table_name() -> String

    // 具体 Self 已知时反射字段与注解，生成常量 SQL；须记录相应类型及注解依赖。
    // 本例省略标识符、重复列及主键数量校验，正式派生器须验证。
    // 依赖具体 Self 的派生入口由类型提供方生成，或显式要求构建期实例化。
    comptime fn select_by_pk_sql() -> String {
        let mut cols = ""
        let mut pk_col = "id"
        for i, f in meta.fields[Self]() {
            let tag = f.attr[orm]() ?? orm {}
            let cname = tag.col ?? f.name
            if i != 0 { cols += ", " }
            cols += cname
            if tag.pk { pk_col = cname }
        }
        return "SELECT " + cols + " FROM " + Self.table_name() + " WHERE " + pk_col + " = $1"
    }

    // 部分初始化：try、取消及规定的 trap 路径按协议清理已初始化字段。
    fn decode(row: WireRow) -> Result[Self, DbErr] {
        let mut builder = meta.builder[Self]()
        comptime for idx, f in meta.fields[Self]() {
            builder.init(f, try row.read_binary[f.Type](idx))
        }
        return builder.finish()
    }
}

@cfg(target_os: "linux")
@preview("simd_v1")
@orm(pk: true)
struct UserRecord { id: u64 }

fn write_static(w: impl Writer, data: []u8) -> Result[void, IoErr] { ... }    // 定义点受检单态化 + CAS 复用
fn write_borrowed(w: dyn Writer, data: []u8) -> Result[void, IoErr] { ... }      // 借用态动态多态
fn register_chain(mut chain: List[own dyn Middleware], move m: own dyn Middleware) -> void { ... }
```

### A.7 声明式构建图（build.keel）、文档注释与诊断属性

```
// --- build.keel：受限构建求值器中构造 Step DAG，LazyPath 显式连接输入输出 ---
package build

import std.build.{Build, LazyPath}

pub fn build(mut b: Build) -> void {
    let target = b.standard_target()
    let optimize = b.standard_optimize()

    let enable_metrics = b.option[bool]("metrics", "Enable Prometheus exporter") ?? true
    let mut opts = b.add_options()
    opts.add("enable_metrics", enable_metrics)

    // 纯 Kovar 代码生成器作为 host 目标构建并在受控 BuildDomain 能力白名单下运行，输入输出由 LazyPath 追踪
    let gen_tool = b.add_exe(name: "proto-gen", root: b.path("tools/proto_gen.keel"), target: b.host)
    let mut gen_step = b.add_run_artifact(gen_tool)
    gen_step.add_file_arg(b.path("api/order_v1.proto"))
    let rpc_src: LazyPath = gen_step.add_output_file("order_v1.pb.keel")

    let mut srv = b.add_exe(name: "order-gateway", root: b.path("src/main.keel"), target: target, optimize: optimize)
    srv.add_options("build_cfg", opts)
    srv.add_generated_module("order_pb", rpc_src)
    srv.add_dep("pg", b.dependency("pg_wire"))
    b.install_artifact(srv)
}
```

````
//! 文档载荷输出至独立 .bdoc；未被消费的纯说明文字不使无关机器码失效，其余依赖按 §9.1 更新。

/// 锁守卫；调用方应遵守 [LockGuard] 的持有与释放契约。
///
/// ```keel,no_run
/// # import order.service.LockGuard
/// // 只检查接口形状：只读借用不转移清理责任，也不验证实际加锁和释放。
/// fn inspect_guard(guard: LockGuard) -> void {
/// }
/// ```
@must_use("lock guard releases immediately if dropped without binding")
pub struct LockGuard {
    key: String, // 字段默认私有，防止包外字面量伪造锁守卫；内建栈守卫静态禁止 new 入堆
    }

// 局部放宽可配置 lint 时语法强制要求附带 `reason`
@allow(lint.tail_latency.large_copy, reason: "cold admin path bounded to < 1 req/min")
fn export_audit_snapshot(cfg: LargeConfig) -> void {
    ...
}
````

### A.8 测试、模糊测试、基准与确定性仿真（keel test）

```
import std.testing.{expect_eq, sim, black_box}

// 1. 同文件白盒单测：自动注入独立 TestDomain（专属 TestManager）并执行资源审计
@test(name: "discount boundary calculation")
fn discount_boundary_calculation() -> Result[void, AnyError] {
    try expect_eq(calc_discount(price: 100_00, vip_level: 3), 80_00)
    return Ok(())
}

// 2. 局部构造受控时钟控制器，并在测试根入口通过 with 注入只读 Clock 视图
@test(name: "session expires after 30 minutes")
fn session_expiry() -> Result[void, AnyError] {
    let mut clk = ManualClock.new(start: 1000.sec)
    with (clock: clk.view()) {
        let mut sess = try create_session(uid: 42)
        defer { sess.close() catch {} }
        clk.advance(31.min)
        try expect_eq(is_expired(sess), true)
    }
    return Ok(())
}

// 3. 涉及原生 FFI 或进程级信号时显式声明子进程硬隔离
@test(name: "ffi legacy compressor roundtrip", isolation: .process, timeout: 5.sec)
fn ffi_compressor_roundtrip() -> Result[void, AnyError] {
    ...
}

// 4. 覆盖率引导模糊测试与 P999 微基准
@fuzz(name: "order frame decode roundtrip")
fn order_frame_decode_roundtrip(raw: []u8) -> Result[void, AnyError] {
    if let Ok(frame) = OrderFrame.decode(raw) {
        let encoded = frame.encode()
        try expect_eq(try OrderFrame.decode(encoded), frame)
    }
    return Ok(())
}

@bench(name: "order frame decode latency")
fn order_frame_decode_latency(mut b: Bench) -> Result[void, AnyError] {
    let sample = load_fixture_frame()
    // 候选 iter 契约：可失败回调的错误传播为基准失败；black_box 是优化屏障。
    try b.iter(|| {
        let frame = try OrderFrame.decode(black_box(sample))
        let _ = black_box(frame)  // try 已消费错误；成功值仍按自身资源规则清理。
    })
    return Ok(())
}

// 5. 多节点确定性仿真（DST）：每个虚拟节点自动注入独立 DomainContext 与 SimManager
@test(name: "idempotent settlement under packet loss", mode: .sim)
fn idempotent_settlement(mut u: sim.Universe) -> Result[void, AnyError] {
    u.net.set_drop_rate(0.15)
    // reorder 作用于已建模包层、UDP 或独立消息；TCP 仍交付有序字节流。
    u.net.set_latency(min: 2.ms, max: 350.ms, reorder: true)
    u.clock.set_max_drift(40.ms)

    // u.spawn_node 返回强类型代理 NodeProxy[Svc]（§11.4），跨域调用自动路由至目标节点 DomainContext。
    let ledger = u.spawn_node("ledger-primary", || LedgerServer.serve())
    let ledger_addr = ledger.addr  // 不借用节点存储的可交接地址值。
    let gateway = u.spawn_node("order-gw", || OrderGateway.connect(ledger_addr))

    // task.scope 按 Fail-Fast 契约自动传播未单独 join 子任务的非预期错误。
    try task.scope(timeout: 60.sec) |s| {
        for _ in 0..8 {
            // 仅接受 fixture 规定的预期传输失败；业务/协议错误使测试失败。
            // ignore_net_err 还须按成功载荷类型处理结果，不能吞掉所有 Result[T, E]。
            s.spawn(|| ignore_net_err(gateway.pay(idempotency_key: "ord-42", amount: 50_00)))
        }
    }

    // 恢复后先确认一次成功提交，再检查最终扣款；全过程至多一次另在提交点验证。
    u.net.set_drop_rate(0.0)
    try gateway.pay(idempotency_key: "ord-42", amount: 50_00)
    try expect_eq(try ledger.query_deducted("ord-42"), 50_00)
    return Ok(())
}
```

### A.9 核心管理与撤离标准 Trait 契约（v1.0 对齐签名）

```keel
// 1. 内存托管核心契约（R1–R5）：v1.0 已移除 MemManager.validate，正常 8B ref 零运行期代际检查
pub struct Layout { pub size: usize, pub align: usize }

pub struct MgrStats {
    pub used_bytes: usize,
    pub budget_bytes: Option[usize] = None,
    pub live_objects: u64,
    pub pending_reclaim: u64,
}

pub trait MemManager {
    // 编译期类型准入钩子（默认全部接纳；也可由 @mgr_accepts(...) 注解自动生成）
    comptime fn accepts[T]() -> bool { return true }

    // 对象安全的核心分配原语；`new T { ... }` 与容器扩容均映射至此
    fn alloc_raw(mut self, layout: Layout, meta: TypeMetadata) -> Result[SlotPtr, AllocErr]

    // 可选单对象释放钩子（ArenaMgr 默认空实现；LocalGcMgr 仅在静默点批量扫除）
    fn free_raw(mut self, ptr: SlotPtr, layout: Layout) -> void {}

    // 栈守卫离开作用域时自动触发的销毁回调（ArenaMgr 为纯 O(1) 整块归还）
    fn destroy(mut self) -> void

    // 可观测性与单测资源审计快照
    fn stats(self) -> MgrStats
}

// 2. 协程与任务托管核心契约：支持载体无关 Waker 与挂起底座
pub enum ConcurrencyMode {
    Local,       // 单核亲和事件循环
    Isolated,    // 跨核工作窃取：每子任务私有 MutIsland[C]，父岛降级为 TempRo
    SharedSync,  // 管理器自身提供同步 / Actor 保证
}

pub enum SpawnErr { Overloaded, ShuttingDown, BudgetExceeded }

pub struct Waker {
    ptr: rawptr,
    vtable: *const WakerVtable,
}

pub struct CarrierHooks {
    pub current_waker: fn() -> Waker,
    pub park: fn(timeout: Option[Duration]) -> void,
    pub sleep_until: fn(deadline: Instant) -> void,
}

pub trait TaskManager {
    comptime fn concurrency_mode() -> ConcurrencyMode

    fn spawn[T: ModeCrossing](mut self, f: fn move() -> T) -> Result[TaskHandle[T], SpawnErr]

    fn shutdown(mut self, timeout: Duration) -> void

    fn task_stats(self) -> TaskStats
}

// 3. 故障决策与崩溃净洁隔离契约（R7）：已砍除 on_err，业务错误统一走 Result[T, E]
pub enum TrapKind {
    QuotaExceeded,   // 外部边界/租户配额超限（典型映射 413 / 429）
    BoundsCheck,     // 切片/数组越界（内部缺陷，典型映射 500）
    Overflow,        // 整数溢出
    DivByZero,       // 除零
    PoisonedLock,    // 触碰已中毒共享写锁
    ExplicitPanic,   // 显式 panic
    StackOverflow,   // 协程栈溢出
}

pub enum TrapDecision {
    IsolateTask,     // 经纤程 cleanup_top 完整清理并在 std.err.isolate 边界返回 Err(TrapInfo)
    PoisonAndAbort,  // 持共享写锁期间 trap：标记锁中毒或升级重启 Worker
    AbortProcess,    // 致命故障立即输出预分配故障包并中止进程
}

pub struct TrapInfo {
    pub kind: TrapKind,
    pub holding_shared_lock: bool,
    pub pcs: [8]usize,   // 无堆分配指令指针快照，供离线 DWARF 5 符号化
}

pub trait ErrorManager {
    // 唯一核心决策钩子：必须 @no_suspend，避免故障决策期重入调度
    @no_suspend
    fn decide(self, info: TrapInfo, holding_shared_lock: bool) -> TrapDecision {
        if holding_shared_lock { return .PoisonAndAbort }
        return .IsolateTask
    }
}

// 崩溃净洁隔离原语：静态禁捕获外层栈 mut、外层 MutIsland 降级为 TempRo
// pub fn std.err.isolate[T: ModeCrossing](body: fn() -> T) -> Result[T, TrapInfo]

// 4. 显式跨临时孤岛撤离契约（R3）：替代假 @derive(copy_from) 与隐式深拷贝
pub trait Evacuable {
    // 将含 0%-RC String / Bytes / Vec 的 DTO 显式深拷撤离至目标外层孤岛
    fn evacuate_into[M: MemManager](self, mut dst: M) -> Self
}
```
