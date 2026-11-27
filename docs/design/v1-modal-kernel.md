# Keel v1.0 最终架构定稿：世界级模态 `MemManager` 内核、纯净故障隔离与 AI-First 契约规范

> **状态**：**Keel v1.0 已交付核心架构契约（`3f97e3d` / `51007d8`）**
> **定位**：本文档作为 [设计总纲](../DESIGN_GOALS.md) 之下的核心语义基线，确立世界分级模态 `MemManager` 内核（R1–R7 七条黄金法则）与消融收敛边界：**默认 v1.0 核心**（MVS + Tier 1 `Arena` + Tier 4 `Shared` + 有栈纤程 + 24B German `String` + Stage-1 单前端 + 零开销全命中 CAS），以及**按需启用模块**（Tier 2 `Region` / Tier 3 `Pinned` / Slab / `io_uring`、UI/View/Dev、mTLS `keel-obsd` 与 AI WASM `--apply-plan`）。所有既定规范（`docs/keel_v0.1_*.md`）、教程指南（`docs/guide/*.md`）与全部 8 项已实装 RFC（`docs/rfcs/`）均以此为最高语义准绳。

---

## 一、第一性原理：AI Agent 主写时代的核心架构公理

Keel 是一门**主要面向 AI Agent 编写与维护、由人类负责架构审阅与策略确认**的高并发无 GC 系统编程语言。其类型系统与运行时设计遵循五条基本公理：

1. **局部上下文可判定性 > 省几个关键字**：禁止任何“隔空施法”（如隐式全局切点 AOP、依赖函数体内部推导的跨包隐式契约、远距隐式流敏感冻结）。Agent 读取单个函数与直接依赖的 `.bmeta` 头文件契约即可 100% 确定内存归属、写入权限与副作用。
2. **零签名传染，守住多 Git Worktree 100% 缓存复用**：坚决不引入 Rust `<'a>` 生命周期泛型与 Koka `<e>` 效应行多态，避免改动底层结构体引发 30+ 上游包签名雪崩、击穿 `.bmeta` Early Cutoff（`< 1s` 增量编译红线）。
3. **编译期确定性反例 >> 运行期兜底 `trap`**：对 AI Agent 而言，“`keelc check` 通过”往往等于“任务交付”。凡可在编译期以局部规则证明的内存逃逸、线性资源泄漏与跨岛违规，一律毫秒级编译报错并输出因果轨迹，绝不推迟到线上运行期 `trap`。
4. **域级所有权（分块独立内存岛），取代单对象借用体操与全局 STW GC**：以 `MemManager` 作为所有权与回收的基本单位——短命域 $O(1)$ 复位、长命复杂图可选单岛微秒级局部 GC、跨核共享 $O(1)$ 整岛冻结。
5. **单一语义真值**：自举后的 Stage-1 必须建立 **Typed HIR + Semantic CFG**，令 KIR 降级、`.bmeta`、`.sema.json`、`mgr-graph`、`ai-context` 与 `lint` 统一消费同一语义真值，彻底废弃 C++ 词法扫描猜测与文本 S-表达式重写。

---

## 二、世界级模态 `MemManager` 内核（七条黄金法则 R1–R7）

在类型论中，每个 `MemManager` 实例就是一个克里普克可能世界（Graded Contextual Modality $\langle \rho, \mu \rangle$），其中 $\rho$ 为内存岛身份，$\mu \in \{\text{LocalMut}, \text{FrozenRo}, \text{Sync}\}$ 为该岛的访问并发模态。整套语言内核收敛为 **7 条正交法则**：

```mermaid
flowchart TD
    subgraph Stack["1. 栈上纯值 & 线性外部资源"]
        Val["纯值 struct / enum<br/>(ModeCrossing: 自由跨岛零拷贝)"]
        Uniq["@unique 线性外部资源<br/>(File / Tcp / DbTx / IoBuf / Island 句柄)"]
    end

    subgraph Islands["2. 封装内存岛 (MemManager 世界 ⟨ρ, μ⟩)"]
        Mut["MutIsland[Root] (LocalMut)<br/>单协程独占 · 允许带环可变图<br/>(ArenaMgr / LocalGcMgr)"]
        Frz["FrozenIsland[Root] (FrozenRo)<br/>岛级 Arc · 零锁跨核只读共享<br/>(O(1) freeze 不可逆升格)"]
        Pool["SlotMap[Tag, T] (可复用槽位池)<br/>仅暴露 8B 代际 Handle[Tag]"]
    end

    subgraph Refs["3. 三点引用能力格 (仅存在于激活块内)"]
        RefMut["ref mut T<br/>当前活跃 LocalMut 可写"]
        RefFrz["ref frozen T<br/>已导入/常驻 FrozenRo 可存字段"]
        RefAny["ref T (通用只读超类)<br/>不可存堆字段 · 1 份函数体通吃全模式"]
    end

    Mut -->|"with_mut (允许 I/O 挂起)"| RefMut
    Frz -->|"m.import(&frozen)"| RefFrz
    Mut -->|"O(1) freeze(move m)"| Frz
    RefMut -->|"<:"| RefAny
    RefFrz -->|"<:"| RefAny
```

### R1：封装内存岛激活与闭世界静默（允许逻辑协程 I/O 挂起）
* **封装激活**：散落的裸 `ref mut T` / `ref T` **仅允许存活于词法激活块 `m.with_mut(|root: ref mut Root| -> R)` 或 `m.with_ref(|root: ref Root| -> R)` 内**，块返回类型 `R` 必须满足 `ModeCrossing`（不含裸岛引用）。
* **闭世界定理**：离开 `with_mut` 右花括号瞬间，编译器无需 Rust 借用检查器即可数学证明**栈帧、闭包与外层容器中残留指向 `m` 的裸指针数量严格为 0**（全部图入口收口于 `m.root`）。此后 `freeze(move m)`、`move m`（整岛跨核过户）与 `LocalGcMgr.collect()` 均可局部一步验证安全。
* **允许普通 I/O 挂起**：`LocalMut` 属于 `Send + !Sync`，其激活锚定（Pin）绑定于**逻辑有栈协程（Fiber）**而非 OS 线程，协程可在 `with_mut` 内正常挂起等待 `db.query()`/`rpc.fetch()` 并跨核迁移恢复；锚定期间静态禁止 `move m`、`freeze(move m)` 与 `LocalGcMgr.collect()`。

### R2：三点引用能力格、单活跃 `LocalMut` 降级与岛级冻结导入
* **三点子类型格**（消除只读函数重复与 `<'a>` 传染）：
  * `ref mut T <: ref T`：指向当前唯一活跃 `LocalMut` 岛的可写引用（`mut` 代表岛可写，允许同岛别名与带环可变图，无需单对象独占借用）。
  * `ref frozen T <: ref T`：指向永久不可变 `FrozenRo` 岛的只读引用（`Send + Sync`，允许存入堆字段）。
  * `ref T`（通用只读超类）：通吃 `LocalMut`、`FrozenRo`、`Sync` 与临时只读 `TempRo`，**静态禁止存入堆字段或逃出调用作用域**。`pub fn query(root: ref Node) -> Stats` 只需 1 份 `.bmeta` 签名与 1 份机器码。
* **单活跃 `LocalMut` 词法降级**：单个协程任意时刻至多打开一个 `LocalMut` 岛。进入内层 `inner.with_mut` 时，外层已打开的 `ref mut` 与 `ref frozen` 绑定自动降级为不可存储的 `TempRo`（`ref T`）。因此 `pub fn link(a: ref mut Node, b: ref mut Node)` 无需任何 `keeps(a, b)` 或 `<'a, 'b>` 即可保证 `a`、`b` 必然同属当前唯一活跃 `LocalMut` 岛！需要边读临时 `scratch` 边写父岛时，先结束 `scratch.with_mut`，再在父岛 `with_mut` 内通过 `scratch.with_ref(|raw: ref Raw| lower_into(raw, out))` 零拷贝转换。
* **视图适配（Viewpoint Adaptation）与岛级 `FrozenIsland` 保留**：
  * 穿过 `ref frozen T` 读取内部 `ref mut U` 字段自动适配为 `ref frozen U`（实现 **$O(1)$ 零遍历深冻结**）；穿过 `ref T` 读取适配为 `ref U`。
  * `FrozenIsland` 仅在**整岛层面维护 1 个原子引用计数（对象级 0 RC）**。要在 `LocalMut` 岛 `m` 中持久化存储外部 `ref frozen Cfg` 字段，须显式调用 `let cfg: ref frozen Cfg = m.import(&frozen_cfg)`，向 `m.imports` 追加 1 个 `Arc[FrozenIsland]`（仅允许导入已冻结岛，形成严格无环 DAG）。`m` 被 `move` 跨协程移交时，导入的冻结岛自动随 `m` 保活。

### R3：全语言 0% 对象级 RC 的 24B 文本与独立冷路径 `AnyError`
* **`String` / `Bytes`（24B 德式值布局，0% RC）**：字节 23 编码三态：`SSO (<= 23B 栈内联)` | `STATIC_LITERAL` | `ISLAND_PTR`（大串直接分配在当前 `MemManager` 岛内）。彻底消除对象级 RC 与 `ArenaMgr` 析构链，保证 `ArenaMgr.destroy()` 与 `freeze()` 纯粹 $O(1)$。
* **`AnyError`（冷路径独占移动包，`ModeCrossing`）**：仅在构造 `Err(AnyError)` 冷路径时物化错误码、消息与诊断字段到独立冷池（短错 24B SSO 内联），**仅支持 `move` 语义、禁止存入 `ArenaMgr` 结构体**，在消费或展开清理时释放一次。`try` 可零拷贝、零悬垂地穿透任意多层 `scratch` 作用域。
* **显式 `evacuate`（拒绝隐式跨池深拷贝）**：静态逃逸类型与运行期是否 $\le 23\text{B}$ 无关；含 `String`/`Bytes`/`Vec` 的值树自动派生 `Evacuable`，从短命 `scratch` 返回至外层岛时必须显式调用 `scratch.evacuate(dto)`（大缓冲拷入父岛、SSO/字面量走 24B 寄存器复制，先发布成功再复位 `scratch`），对 AI Agent 保持 100% 可见的尾延迟成本边界。

### R4：纯 8B `ref` 指针、岛内可变安全护栏与 `SlotMap` 分流
* **删除普通 8B `ref T` 的运行期代际校验**：8 字节裸指针无法单独在 Chunk 复用后检测 ABA；普通 `ref mut T`/`ref frozen T`/`ref T` 定型为纯粹的 **8 字节非空指针**（`Option[ref T]` 零成本空位压缩），内存安全由 R1–R2 静态保障（`--sanitize=mem` 调试模式另提供页投毒隔离）。
* **可复用槽位池必须走 `SlotMap[Tag, T]` + `Handle[Tag]`**：支持单槽 `free()` 的池若暴露裸 `ref T` 会在同岛别名下产生 UAF/ABA；裸 8B `ref` 严格限定于单调增长的 `ArenaMgr` 与静默追踪的 `LocalGcMgr`。高频复用对象池统一为带幻影标签的 `SlotMap[Tag, T]`，暴露 8B 代际句柄 `Handle[Tag] = { idx: u32, gen: u32 }`（编译期防跨表错用下标）。
* **岛内别名可变的两道防 UB 护栏**：
  1. **`enum` 拷贝出栈**：`match *e` 将判别式与载荷（值或 8B 稳定 `ref`）按值拷出至栈局部再进入分支，绝不暴露指向联合体内部的裸指针，允许别名安全覆写 `*e = OtherVariant`。
  2. **`Vec`/`Map` 迭代与重入保护**：严禁向外部暴露指向可扩容数组内部的持久裸指针，并补齐“普通 `struct` 禁止嵌入裸切片 `[]T`/`[]mut T`”的硬检查；普通 `for`/一等 `Iterator` 走 **32 位结构 `version`**（零 `cleanup_top` 压栈开销，支持 LLVM LICM 提外），原地回调 `.update(i, |mut v| ...)` 走 **32 位 `iter_pin`**（溢出检查，非法重入立即 `trap`）。
* **根治 `handle: i64` 瘟疫**：补齐 MVS 结构体/容器的 `mut self` 字段投影与互不相交字段同时借用；标准库内部提供一等 **`UnsafeCell[T]`**（区分 `LocalMemManager` 与 `SyncMemManager`），彻底清除所有 `state: i64` 与 `strncpy(..., 0) as *mut T` 裸地址强转。

### R5：零污染静默 `LocalGcMgr` 与多核 `task.scope` 零拷贝拼接
* **静默非搬迁精确 `LocalGcMgr`**：面向长连接、有状态 Actor 与编译器 Pass，仅在退出 `with_mut` 后的静默期触发标记-清扫（或显式 `island.collect()`）。因闭世界定理保证此时唯一精确根即 `island.root`，**`with_mut` 内部 LLVM IR 与 `ArenaMgr` 100% 相同（`NoUnwind`、0 LLVM Stack Maps、0 影子栈、0 写屏障、0 安全点）**；清扫时按只读静态 `TypeTraceInfo` 位图跳过 `ref frozen` 字段，并通过 `chunk->mgr_id == self.id` 2 条指令过滤外岛只读指针。
* **多核 `task.scope`（父岛 `TempRo` + 子岛独立构建 + `ArenaIsland.adopt`）**：
  * `task.scope` 执行期间父协程阻塞于 `join()`，父 `req_island` 自动降级为不可存储的 **`TempRo`（`ref P`）** 供多核子协程无锁只读；取消或 `trap` 时 `cleanup_top` 必须等待全部子协程进入静默终止才恢复父岛写权。
  * 子协程在私有子 `MutIsland[C]` 中独立分配，`join()` 返回 `Result[MutIsland[C], E]`（失败子任务直接销毁子岛零污染）；对 `ArenaIsland`，父协程可调用 **`req_island.adopt(move child) -> ref mut C`** 以 $O(\text{chunks})$ 改写页头 `mgr_id` 并合并 `m.imports` 完成零拷贝拼接（`LocalGcMgr` 暂不跨岛拼接，`PoolMgr` 走 `import_clone`）。

### R6：移动撤防 `using`、`errdefer`、协程 `cleanup_top`、`io_uring` 线性缓冲与 `@effects_of`
* **`using` + `errdefer` 解决线性资源清理冲突**：
  * 幂等资源与内存岛句柄使用 **`using`**（如 `using let mut m = ArenaIsland.create(64.kb)`），由 `move_flow` 追踪占用位：在任意分支执行 `freeze(move m)`、`spawn(move m)` 或 `m.destroy()` 时**自动撤防**，彻底消除 `defer m.destroy()` 与条件 `move m` 的冲突；未移出的正常/错误/`trap` 路径保证唯一销毁一次。
  * **`errdefer`** 专职多资源获取与可失败协议回滚（如 `DbTx`、`open_tls`），终结无 `Drop` 下 `try` 嵌套 `match` 金字塔。
* **栈上证据帧 + 协程 `cleanup_top`（废除 `siglongjmp` 与隐藏 `malloc`）**：
  * `with (mem/task/err)` 降级为栈上 16B 非拥有胖指针证据帧（0 次 `malloc`，全面打通 `@no_alloc`）。
  * 废除跨栈帧 `sigsetjmp`/`siglongjmp`（不再跳过局部 `defer` 与 `TaskScope.join()`），也不引入拖慢 `< 1s` Debug 编译的 DWARF `landingpad`；改用协程控制块上的**栈式侵入 `cleanup_top` 链表**（叶子函数保持 `NoUnwind` 零开销）+ 用户态寄存器恢复（允许挂起与跨核迁移）。
* **`io_uring` / DMA 取消安全**：严禁向内核 SQE 提交任何内存岛 `ref` 指针；异步 I/O 强制按 `move` 消费线性 **`@unique IoBuf`** 返回 `@unique InFlightIo`，仅在 CQE 抵达时交回 `(Result[usize, IoErr], IoBuf)`；在途取消或 `trap` 时自动提交 `ASYNC_CANCEL` 并移交运行域**孤儿 CQE 回收表**直至内核释放 DMA 权限。
* **高阶效应透传 `@effects_of(f)`**：纯头文件声明（如 `Slice.map` 标 `@pure @effects_of(f)`），调用点按传入闭包实参直接合成效应集，零 `<e>` 效应行语法、100% 守住 `.bmeta` Early Cutoff。

### R7：纯净故障隔离 `isolate`、电平粘性取消与分级余效应槽位
* **精简 `ErrorManager`（砍掉 `on_err`）**：业务 `Result[T, E]` 归值通道；`ErrorManager` 专职受控故障裁决（`@no_suspend fn decide(self, info: TrapInfo, holding_shared_lock: bool) -> TrapDecision`），`TrapInfo` 携带强类型 `TrapKind`（精确区分 `QuotaExceeded` 413/429 与 `BoundsOutOfRange`/`ArithmeticOverflow` 500 缺陷）与零分配定长 `[8]usize` PC 快照。熔断器、重启退避与软水位告警均作为标准库普通结构体组合，不污染语言内核。
* **零 `UnwindSafe` 注解的纯净 `isolate[T: ModeCrossing](body: fn() -> T) -> Result[T, TrapInfo]`**：
  * `with (err: mgr)` 仅装配策略且保持表达式类型透明；
  * 进入 `isolate` 闭包时，静态禁止捕获外层栈 `mut` 绑定，并直接复用 R2 降级规则将外层活跃 `MutIsland` 降为只读 `TempRo`——`body` 内私有子岛在 `trap` 时 $O(1)$ 销毁，**数学保证外层进程零脏数据残留**；持共享写锁触发 `trap` 自动置 `Poisoned` 并升级，半写外部连接经 `errdefer` 标 `Tainted` 销毁。
* **粘性电平取消（Sticky Level-Triggered Cancel）**：任务取消后协程 `canceled` 位永久置 `1`，后续一切可挂起原语入口 0 纳秒短路返回 `Err(Canceled)`，从根源阻断 AI Agent 重试风暴；收尾清理仅在 `with_cancel_shield(2.sec) { ... }` 中临时放行。
* **两类统一槽位 + 逃逸权限上限**：将全部 `context` 槽位收敛为 **`DomainSlot`**（入口锁定：`io`/`clock`/`rng`/根管理器）与 **`ScopedSlot`**（遮蔽栈槽：`mem`/`task`/`err`/`trace`/`Key[T]`；单调合成槽：`deadline` 取 $\min$、`fs`/`net` 能力收窄含 `net.allow_egress`、`budget` 挂入层级原子守恒账本防并发倍增）。逃逸闭包与 `spawn` 在创建点快照 8B `AttenuationCap` 权限上限并在调用时求交集。

---

## 三、全语言精简与范式定型（Cut List 与非 AOP 声明式架构）

### 1. 正式砍掉/搁置清单（为 AI Agent 降低概念熵）
1. **砍掉普通 8B `ref T` 的运行期 64KB Chunk 代际校验与隐式 `RefCell` 守卫**（改走 R1–R4 纯静态模态 + `SlotMap`/`Handle[Tag]`）。
2. **砍掉“共享泛型 Value Witness Table”作为 v0.2/v1.0 默认 ABI**：确立**定义期单次契约检查（严禁未绑定类型默认 `i64`）+ 基于 Typed HIR 的单态化 + 全局 CAS 按特化键缓存**（动态共享交由 `dyn Trait`）。
3. **砍掉不完整的栈无关 `gen fn` / `yield` 语法糖**（由无染色有栈协程 + `Channel` + MVS `Iterator` 统一承担）。
4. **砍掉 `ErrorManager.on_err`、历史遗留 `T ! E` 语法、假 `@derive(copy_from)` 及编译器硬编码 `@config`/`@cli` 字符串生成器**，以及暂缓微优化注解 `@unroll`/`@simd`/`@prefetch`/`@multiversion`。
5. **砍掉 `.bmeta` Level-1 包指纹对函数体推导效应与私有反射字段的耦合**：`.bmeta` 仅承载头文件契约（签名、显式注解、公开字段、默认区域/效应契约）；体部推导的调用图与优化事实旁路输出至 `.sema.json` 供 Agent `inspect`/`lint` 消费；`std.meta.fields` 严格限定为显式 `comptime T` 的 `pub` 字段（特化与反射依赖下沉至 Level-2 符号级摘要）。

### 2. 替代 Java Spring AOP 的三层透明声明式方案
Keel **明确禁止**隐式全局切点织入（Pointcut Weaving）、运行期动态代理以及原地改写宿主函数体的隐式装饰器；所有后端横切关注点由三层 100% 局部透明的机制完胜：
1. **环境横切**（Trace Span、租户、超时、内存岛）$\to$ 原生 **`with (...)`** 模态上下文。
2. **协议入口声明式治理**（`@post("/orders")`、`@auth(role: .member)`、`@rate_limit(rps: 500)`）$\to$ **Tier 3 强类型 `@annotation` 结构体 + 框架 `comptime` 路由包装生成**（绝不篡改原业务函数，消除 Spring 自调用失效，编译后内联零反射零装箱）。
3. **局部状态一致性边界**（事务、缓存、重试）$\to$ 显式高阶作用域组合子（`try db.in_tx(|mut tx| { ... })`、`try cache.get_or_load(key, || ...)`，配合 `@effects_of` 透传效应），确保锁/事务边界在源码中 100% 一眼可见。

---

## 四、Stage-1 工程落地路线图（冻结 v0.2 / v1.0 ABI 门禁）

| 阶段 | 核心交付物 | 关键验收红线 |
| :--- | :--- | :--- |
| **P0：语义地基与去毒** | 1. 在 `stage1/` 构建最小贯通的 **Typed HIR + Semantic CFG**，取代文本 KIR 字符串重写与标量深度扫描<br/>2. 落地三点引用能力格（`ref mut` / `ref frozen` / `ref`）、单活跃 `LocalMut` 降级与偏序区域校验<br/>3. 补齐 MVS 容器 `mut self` 字段投影、结构体禁嵌裸切片与 `UnsafeCell[T]`<br/>4. 落地 0%-RC 24B 德式 `String`/`Bytes`、独立冷池 `AnyError` 与显式 `evacuate`<br/>5. 删除 `T ! E`、静默 `T = i64` 兜底、假 `@derive(copy_from)` 与 8B `ref` 代际校验规范 | 1. 跨岛逃逸、同层平行池、元素重入、未绑定泛型 100% 编译期报错<br/>2. `Result[String, AnyError]` 跨 `scratch` 零泄漏零悬垂<br/>3. `stage2 == stage3` 自举固定点通过 |
| **P1：清理链、标准库与 AI 契约** | 1. 彻底清除 `std/`（`Vec`/`Map`/`Channel`/`ArenaMgr`/`TaskMgr`）与 `stage1/state.keel` 的 `handle: i64` 与 `strncpy` 强转<br/>2. 落地 `using`（移动撤防）+ `errdefer` + 协程侵入式 `cleanup_top` 清理链（废除 `siglongjmp` 与 `with` 堆装箱）<br/>3. 落地 `ErrorManager.decide`、`TrapKind`、纯净 `isolate`、粘性电平取消与 `TaskScope` 自动 `join` / `ArenaIsland.adopt`<br/>4. `.bmeta`（头文件契约）与 `.sema.json`（调用图真值）切分；`ai_context.hpp` / `lint_tool.hpp` 全面消费 Stage-1 真值<br/>5. 落地 `[T: Trait]` 定义期检查、`@effects_of(f)`、`SlotMap[Tag, T]` 与 `std.meta.fields` 可见性门禁 | 1. `with (mem/task/err)` 热路径物理 0 次 `malloc`，打通 `@no_alloc`<br/>2. `isolate` 熔断 100% 触发块内 `using`/`errdefer`/`TaskScope` 清理且外层零脏数据<br/>3. 改私有实现 100% 命中 `.bmeta` Early Cutoff，500 包增量 `< 1s` |
| **P2：大规模生产运行时极限** | 1. 静默非搬迁精确 `LocalGcMgr`（`TypeTraceInfo` + `chunk->mgr_id` 过滤）<br/>2. 逃逸闭包 `AttenuationCap` 交集收紧 + `BudgetLedger` 原子守恒账本 + `net.allow_egress`<br/>3. `io_uring` `@unique IoBuf` 孤儿 CQE 回收表<br/>4. 16–32KB Slab 协程栈 + 序言栈限检查 + C FFI `systemstack` 跳板（突破 Linux `vm.max_map_count` 65k VMA 天花板）与 `SimChaosMgr` | 1. 单机 10 万+ 并发连接无 VMA 耗尽、P999 尾延迟稳定<br/>2. `test.sim` 千种子混沌验证零泄漏、零脏锁、零 DMA UAF |
