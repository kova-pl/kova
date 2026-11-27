# 第 4 章：可变值语义（MVS）与世界分级模态 `MemManager` 内存模型

内存模型是 Keel 最核心的工程创新。本章解释 Keel 如何在**消除全局追踪式 GC 停顿**、同时**不要求开发者或 AI Agent 手写 `<'a>` 生命周期泛型**的前提下，通过**世界分级模态 `MemManager` 孤岛（World-Graded Modal Islands）**守住内存安全、并发无踩踏与亚毫秒级 P999 尾延迟。

> **架构对齐说明**：本章完整阐述已锁定的 **[Keel v1.0 世界分级模态内核规范（R1–R5）](../design/v1-modal-kernel.md)**。在当前 **v0.2 实装版本**中，已支持 `ArenaMgr` / `QuotaArenaMgr`、`with (mem: ...)`、`defer arena.destroy()` 与 `std.alloc` 基础底座；封装激活 `m.with_mut` / `m.with_ref`、`ref mut`/`ref frozen`/`ref` 三点模态检查、`LocalGcMgr` 静默微 GC 与显式 `evacuate` 随 Stage-1 Typed HIR 演进逐步落地。

## 4.1 一句话总纲：“栈上皆 `let`，堆上皆归 `MemManager` 孤岛”

在 Keel 中，不存在游离于管理器之外的裸堆指针，也不存在像 `Rc<T>` / `Arc<T>` 那样在业务对象上逐个触发原子计数风暴的隐式堆包装器：

1. **纯栈构造（`let`）**：`let item = Order { ... }` 在当前协程栈帧或寄存器中构造，随词法作用域退出自动销毁，**物理零堆分配**。
2. **世界分级模态孤岛（`MutIsland` / `FrozenIsland`）**：堆对象终生归属一个受管孤岛（如单请求 `ArenaMgr` 或可选单岛静默微 GC `LocalGcMgr`）。**纯 8 字节非空指针** `ref mut T` / `ref frozen T` / `ref T`（`Option[ref T]` 享全零空位压缩）**零运行期 64KB 代际校验、零隐式 `RefCell` 开销**，安全性由编译期封装激活边界与容器轻量护栏直接保证（调试构建可开 `--sanitize=mem` 辅助排查）。
3. **不开放用户自定义隐式 `Drop`**：普通业务类型不允许挂隐式析构函数！这一取舍叠加 **0%-RC 24B German `String`/`Bytes`**，保证了单次 HTTP 请求处理完后，`ArenaMgr.destroy()` 是纯粹的 **O(1) 块链复位**，`freeze(move island)` 是纯粹的 **O(1) 深度冻结**——哪怕请求期间创建了十万个 JSON 节点与字符串，销毁或冻结耗时也是常数级纳秒；而文件、套接字、事务等外部系统资源则由 `@unique` + `using` / `errdefer` / `defer` 显式确定性释放。

## 4.2 可变值语义（MVS）：三种参数访问契约

函数与方法参数通过显式关键字区分三种访问权限，且**声明端与调用端双向对齐**，阅读调用点代码一眼就能看清谁可能被修改、谁的所有权被移交：

```keel
package inventory.stock

pub struct StockBucket {
    pub sku: String,
    pub available: u32,
}

// 1. 默认只读借用（Read-only Borrow）：借用期间禁止通过其他路径修改或销毁 bucket
pub fn can_fulfill(bucket: StockBucket, qty: u32) -> bool {
    return bucket.available >= qty
}

// 2. 独占可变借用（Exclusive Mutable Borrow）：声明端与调用端均须显式写 `mut`！
pub fn deduct_stock(mut bucket: StockBucket, qty: u32) -> Result[void, StockErr] {
    if bucket.available < qty {
        return Err(StockErr.OutOfStock)
    }
    bucket.available -= qty
    return Ok(void)
}

// 3. 显式所有权转移（Move）：消费源栈绑定，调用后原绑定进入已移动（Moved）状态
pub fn archive_bucket(move bucket: StockBucket) -> u32 {
    return bucket.available
}

pub fn run_inventory_demo() -> Result[void, StockErr] {
    let mut item = StockBucket { sku: "KEEL-BOOK", available: 10 }

    let ok = can_fulfill(item, 3)         // 只读借用，无需修饰
    assert_eq(ok, true)

    try deduct_stock(mut item, 3)         // 独占可变借用，调用点清晰可见 `mut item`！
    assert_eq(item.available, 7)

    let left = archive_bucket(move item)  // 显式 move 对应消费参数
    assert_eq(left, 7)

    // 亮点：let mut 绑定被 move 后并非永久作废，重新赋入新值即可安全“复活”！
    item = StockBucket { sku: "KEEL-SHIRT", available: 50 }
    assert_eq(item.available, 50)
    return Ok(void)
}
```

## 4.3 封装孤岛激活（R1）、三点引用格（R2）与视点适配

为什么不需要写 `<'a>` 也能在编译期 100% 杜绝悬垂堆指针和跨池混连？秘密在于 **R1 封装激活** 与 **R2 三点引用格**：

1. **封装激活与静默关闭（R1）**：你只能在词法块 `m.with_mut(|root: ref mut Root| -> R)` 或 `m.with_ref(|root: ref frozen Root| -> R)` 内部持有孤岛的原始 `ref` 指针，且块返回值 `R` 必须满足 **`ModeCrossing`**（纯值标量、静态串、`Handle[Tag]`、冷 Slab `AnyError` 或另一个已封闭的孤岛句柄）。一旦离开 `}`，编译器数学证明外部残留 **0 条裸 `ref`**——孤岛立刻进入静默态，可以零开销 `destroy()`、`freeze(move m)` 或触发 `LocalGcMgr.collect()`！
   - **原生允许异步 I/O 挂起**：活跃可变孤岛（`LocalMut`）满足 `Send + !Sync`，钉驻标记挂在**逻辑纤程**上，因此在 `with_mut` 内部可以像 Go 一样自由调用网络/数据库 I/O 挂起并跨核迁移（仅禁止在未退出 `with_mut` 时把 `m` 本身 `move`/`freeze`/`destroy`）。
2. **三点引用格与单活跃 `LocalMut`（R2）**：
   - 存在三条简单子类型关系：**`ref mut T <: ref T`** 与 **`ref frozen T <: ref T`**；
   - 普通 **`ref T`** 是通用只读超类型，**静态禁止存入任何堆字段**——因此一个 `fn inspect(node: ref Node)` 函数体可以同时读取可变孤岛和冻结孤岛的数据，完全不需要 `<'a>` 或模式多态泛型！
   - 当嵌套进入 `inner.with_mut` 时，外层所有 `ref mut` / `ref frozen` 自动降级为不可存入堆字段的临时只读 `TempRo`（`ref T`）。这意味着同一词法点可见的任意两个 `ref mut` 指针（如 `fn link(a: ref mut Node, b: ref mut Node)`）**天然属于同一个活跃孤岛**，零注解即可防跨岛悬垂边！
3. **O(1) 深度冻结与跨岛只读边**：
   - 调用 `let cfg: FrozenIsland[Config] = freeze(move builder_island)` 在 O(1) 时间内将整座孤岛永久冻结为多线程无锁共享的只读岛；借助**视点适配（Viewpoint Adaptation）**，透过 `ref frozen Config` 访问其内部 `ref mut SubNode` 字段自动呈现为 `ref frozen SubNode`，零拷贝、零遍历！
   - 若请求岛需要持久引用全局冻结配置岛，调用 `req_island.import(&frozen_cfg)` 在孤岛级增加一次 `Arc[FrozenIsland]` 引用计数（严格无环 DAG，**单对象级零 RC**）。

```keel
// R1 + R2 实战：构建请求级图结构、允许中途异步 I/O，并将纯值 DTO 安全带出孤岛
pub fn build_and_summarize(mut req_island: ArenaIsland[ReqRoot]) -> Result[SummaryDto, IoErr] {
    // 返回值 SummaryDto 仅含标量/SSO 或经 evacuate 撤离后满足 ModeCrossing
    return req_island.with_mut(|root: ref mut ReqRoot| -> Result[SummaryDto, IoErr] {
        // 1. 允许在 with_mut 内自由执行异步网络/DB I/O（无 async 染色）
        let remote = try fetch_remote_profile(root.uid)

        // 2. 在当前活跃孤岛中以纯 8B ref mut 构造节点（零运行期代际校验、零 RefCell）
        let node: ref mut Node = new Node { id: remote.id, score: remote.score, next: None }
        root.head = Some(node)

        // 3. 纯只读算法同时兼容 ref mut 与 ref frozen
        let total = sum_scores(node)
        return Ok(SummaryDto { uid: root.uid, total_score: total })
    })
}
```

## 4.4 0%-RC 24B `String`/`Bytes` 与显式 `evacuate`（R3）

为保证 `ArenaMgr.destroy()` 永远 O(1) 且 `freeze(move island)` 无需遍历改写对象头，Keel v1.0 确立 **0%-RC 字符串与显式撤离契约**：

- **`String` / `Bytes`（24 字节 German 布局）**：`<= 23B` 内联在 24B 结构内（SSO，零堆分配）；静态字面量指向只读段（`STATIC_LITERAL`）；动态长串分配在当前 `context.mem` 孤岛内（`ISLAND_PTR`），**全链路零原子引用计数**。
- **跨临时孤岛显式撤离（`scratch.evacuate(dto)`）**：当需要把包含 `String` / `Bytes` / `Vec`（实现 `Evacuable`）的 DTO 从即将销毁的局部 `scratch` 孤岛带回外层孤岛时，编译器要求显式写出 `scratch.evacuate(dto)` 将动态长串深拷到外层 `context.mem`——**绝不偷偷插入隐式深拷贝**，让人类和 AI Agent 一眼看清内存拷贝边界。
- **`AnyError` 例外保障**：边界错误容器 `AnyError` 采用独立的不可变移动专用（Move-Only）冷 Slab 数据包，天然满足 `ModeCrossing`，因此 `try` 可以毫无顾忌地穿过局部 `scratch` 销毁边界向上传播错误。

## 4.5 标准 `MemManager` 孤岛家族、静默微 GC 与 `SlotMap` 分工（R4–R5）

所有管理器底层基于 `std.alloc` 静态内嵌的 `mimalloc` / 64KB 对齐 `ChunkPool` 构建，遵循**“本体在堆、守卫在栈（OwnerGuard）”**模型（配合 `using` 或 `defer` 确定性清理）：

| 内存工具 | 适用场景 | 句柄形态 | 回收策略与安全机制 |
| :---- | :---- | :---- | :---- |
| **`ArenaMgr` / `ArenaIsland`** | HTTP/RPC 单次请求、批处理、AST/JSON 解析 | 纯 8B `ref mut` / `ref` | `O(1)` 碰撞分配，退出静默后 `O(1)` 整块复位或 `O(1)` `freeze`；支持 `task.scope` 子岛 `adopt(move child)` |
| **`FrozenIsland[Root]`** | 路由表、配置树、规则引擎、只读缓存快照 | 纯 8B `ref frozen` / `ref` | 整岛级 `Arc[FrozenIsland]` 无锁跨核共享，零单对象 RC |
| **`LocalGcMgr`（v1.0 可选单岛微 GC）** | 复杂带环长驻对象图（工作流、长会话图） | 纯 8B `ref mut` / `ref` | **仅在退出 `with_mut` 后的静默点**从 `island.root` 执行精确非移动分箱标记-清除（0 栈图、0 写屏障、0 安全点，与 `ArenaMgr` 共用同一份零开销 `NoUnwind` 机器码） |
| **`SlotMap[Tag, T]`** | 复用对象池（连接槽、定时器槽、LRU 双向链表） | 8B 纯值 `Handle[Tag]` (`idx: u32, gen: u32`) | 显式删改复用槽位，旧 `Handle[Tag]` 查询确定性返回 `None`，`Tag` 防跨表错用下标 |
| **`GlobalSlabMgr` / `LimitMgr`** | 进程根基础设施与多租户配额装饰器 | — | 接入原子分层 `BudgetLedger`，超限触发 `TrapKind.QuotaExceeded` 或 `AllocErr` |

> **容器内部可变护栏（R4）**：在 `LocalMut` 内部，`Vec` / `Map` 静态禁止向外暴露裸内部元素指针（防扩容悬垂），且普通 `struct` 禁止内嵌裸切片 `[]T` / `[]mut T`；`for` 迭代由 32 位 `version` 检测结构修改，词法 `.update(k, |mut v| ...)` 由 32 位 `iter_pin` 防重入改结构；`enum` `match` 采用按值拷贝析出。底层标准库同步原语与自研容器则通过 owned MVS `mut self` 字段投影与 `UnsafeCell[T]` 实现零成本封装，告别 `handle: i64` 胶水代码。

## 4.6 双轨 OOM 策略与拓扑审计

- **常规业务路径无错签名**：`new Order { ... }` 和 `vec.push(x)` 不返回 `Result[..., AllocErr]`，免除 99% 业务代码满屏 `try` 噪声；若单个租户的 `ArenaMgr` 超出配额，触发强类型 **`TrapKind.QuotaExceeded`**，在 `std.err.isolate` 边界安全隔离并可映射 `413` / `429`，同进程其余租户毫发无损。
- **外部不可信输入边界走 `try_*` 可失败接口**：解析公网报文长度字段预分配缓冲时，使用 `Bytes.try_with_capacity(n)`、`vec.try_reserve(n)` 或 `mgr.try_new(...)`，超限时返回 `Err(AllocErr)` 且保持原容器状态不变。
- **静态拓扑审计**：随时运行 `keel inspect mgr-graph --format=mermaid`（数据源自 `.sema.json`）或在包头声明 `@mgr_policy(...)`，供架构评审与 AI Agent 自动核查孤岛依赖方向。
