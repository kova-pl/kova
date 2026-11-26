# 第 4 章：可变值语义（MVS）与统一 Manager 内存模型

内存模型是 Keel 最核心的工程创新。本章解释 Keel 如何在**不引入追踪式垃圾回收（GC）**、同时**不要求业务开发者手写 `<'a>` 生命周期泛型**的前提下，同时守住内存安全、并发无踩踏与亚毫秒级 P999 尾延迟。

## 4.1 一句话总纲：“栈上皆 `let`，堆上皆归 `mgr`”

在 Keel 中，不存在游离于管理器之外的裸堆指针，也不存在像 `Box<T>` / `Rc<T>` 那样零散触发单对象释放风暴的孤立堆包装器：

1. **纯栈构造（`let`）**：`let item = Order { ... }` 在当前协程栈帧或寄存器中构造，随词法作用域退出自动销毁，**物理零堆分配**。
2. **受管堆创建（`new`）**：`let ord = new Order { ... }` 在当前默认内存管理器 `context.mem`（或赋值目标所属的 `MemManager`）中分配；源码类型写作 `ref Order`，底层采用 **64 位 8 字节虚拟地址指针**（`Option[ref Order]` 以全零 `0` 编码 `None`）。
3. **不开放用户自定义隐式 `Drop`**：普通业务类型不允许挂隐式析构函数！这一取舍保证了单次 HTTP 请求处理完后，`ArenaMgr.destroy()` 是纯粹的 **O(1) 指针复位与代际号递增**——哪怕请求期间创建了十万个 JSON 节点与临时对象，销毁耗时也是常数级几纳秒，彻底根除 Rust 大树递归 `Drop` 与 Go GC 扫描停顿；而文件、套接字、事务等外部系统资源则由 `@must_use` + 幂等 `close(mut self)` + 块级 `defer` 显式确定性释放。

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

## 4.3 `new` 目标驱动原位接管与四向赋值矩阵

如果每次往会话对象里挂一个子对象都要手写 `conn_mgr.alloc(...)`，业务代码会非常啰嗦。Keel 在前端实现了确定性的**直接目标上下文原位分配（Target-Driven In-Place Adoption）**：

| 赋值方向 | 代码示例 | 底层执行语义与安全保障 |
| :---- | :---- | :---- |
| **栈 → 栈** | `let b = a` | 普通 `struct` 按值复制；`@unique` 资源使用 `move` |
| **栈 → `mgr` 堆字段** | `sess.prof = stack_prof` | 自动将栈值迁入 `sess` 所属的 `mgr` 存储中，物理根绝“堆对象持有悬垂栈地址” |
| **同 `mgr` 堆 → 堆** | `req_ord.buyer = req_user` | 直接传递 8 字节受管引用（零深拷贝） |
| **跨 `mgr` 堆 → 堆** | `cache.ord = req_ord` 或 `cache_mgr.copy_from(req_ord)` | 默认传递受管引用（受运行期代际守卫与可选 `@mgr_policy` 保护）；独立存活须调 `copy_from` |

来看实际代码体验：

```keel
pub struct Order {
    pub id: u64,
    pub cents: i64,
}

pub struct ConnSession {
    pub uid: u64,
    pub last_order: Option[ref Order] = None,
}

pub fn on_new_order(mut sess: ConnSession) -> void {
    // 1. 直接目标上下文：编译器识别 sess.last_order 属于连接级 conn_mgr，
    //    直接在 conn_mgr 中原位构造 Order，无需手写 new(conn_mgr) Order { ... }！
    sess.last_order = Some(new Order { id: 1001, cents: 299_00 })

    // 2. 独立 let 绑定：100% 确定性分配在当前 context.mem（例如单次请求 ArenaMgr），
    //    杜绝后续 try 早退时半成品垃圾滞留在长命连接池中。
    let draft: ref Order = new Order { id: 1002, cents: 50_00 }
    assert_eq(draft.cents, 50_00)
}
```

## 4.4 标准 `MemManager` 家族与栈守卫生命周期

在 Keel 中，所有管理器都是实现标准 `MemManager` Trait 的普通结构体（底层基于 `std.alloc` 静态内嵌的 `mimalloc` 隔离堆 `mi_heap_t` 与 64KB 对齐 `ChunkPool` 构建），遵循**“本体在堆、守卫在栈（OwnerGuard）”**模型——用 `defer mgr.destroy()` 注册作用域清理：

- **`GlobalSlabMgr`**：进程/运行域根默认池，多尺寸分类无锁缓存，支撑常驻路由、配置与长命服务实例。
- **`ArenaMgr`**：单请求 / 单批处理线性碰撞指针池，`destroy()` O(1) 推进 Chunk 页头代际并将页块归还 `ChunkPool` 复用（不直接 `munmap` 制造野页）。
- **`PoolMgr[T]`**：高频同构对象固定槽位复用池（如连接会话、协议解析状态机），消除内存碎片。
- **`LimitMgr`**：预算装饰器，为多租户请求施加硬内存上限与软水位告警。

### 运行期双重内存安全底线（零野指针 UB）

1. **64KB 对齐 Chunk 页头代际校验**：如果某个长命对象在未开启严格策略时意外持有了已销毁 `ArenaMgr` 的旧引用，后续解引用时通过位掩码 `O(1)` 核对 Chunk 页头代际号，**100% 确定性触发受控失效 `trap`**，绝不会像 C/C++ 那样踩坏新请求复用的内存。
2. **轻量读写借用计数守卫（类 `RefCell`）**：当多个受管引用指向同一可变堆对象时，块头维护轻量共享读/独占写计数；若在 `mut` 借用活跃期（包括跨协程 I/O 挂起期间）通过另一别名重入读写，确定性触发借用冲突 `trap`（容器 `Vec`/`Map` 遍历期同样自动挂只读守卫阻止边遍历边删除）。

## 4.5 跨池独立深拷贝 `CopyFrom` 与 `@mgr_policy` 架构防线

**铁律**：堆对象从创建到销毁，其物理内存终生归属创建它的那个 `MemManager`，绝不允许把 A 池的单个块“过户”给 B 池释放。如果希望请求内算出的数据在全局缓存池 `cache_mgr` 中独立长期存活，需要使用 `CopyFrom` Trait：

```keel
import std.mem.{ArenaMgr}

// 普通 struct 可通过 @derive(copy_from) 自动生成跨池递归深拷贝（内置运行期引用环检测 trap）
@derive(copy_from)
pub struct CachedCart {
    pub uid: u64,
    pub total_cents: i64,
}

// 在模块头或 keel.mod 启用生命周期偏序门禁：静态禁止长命池持有短命请求池引用！
@mgr_policy(lifetime: GlobalCache > ConnPool > RequestArena)
pub fn promote_to_cache(mut cache_mgr: GlobalSlabMgr) -> ref CachedCart {
    let req_arena = ArenaMgr.create(65536)
    defer req_arena.destroy()
    with (mem: req_arena) {
        let temp_cart: ref CachedCart = new CachedCart { uid: 42, total_cents: 88_00 }

        // 若直接把 temp_cart 赋给 GlobalCache 对象，@mgr_policy 会在编译期直接报错拦截！
        // 正确做法：通过 copy_into / copy_from 在目标长命池构造独立深拷贝（同时扣减当前请求晋升预算）
        return std.mem.copy_into(mut cache_mgr, temp_cart)
    } // req_arena 在此处 O(1) 销毁，返回的独立副本在 cache_mgr 中安然存活
}
```

你还可以随时运行 `keel inspect mgr-graph --format=mermaid` 导出全项目的跨 Manager 对象持有拓扑图，供架构评审或 AI Agent 自动核查生命周期边界。

## 4.6 双轨 OOM 策略：常规清爽 + 不可信输入显式防护

- **常规业务路径无错签名**：`new Order { ... }` 和 `vec.push(x)` 不返回 `Result[..., AllocErr]`，免除 99% 业务代码满屏 `try` 噪声；若单个租户的 `ArenaMgr` 超出配额（`BudgetExceeded`），仅触发单任务级受控 `trap` 隔离回收，同进程其余租户毫发无损。
- **外部不可信输入边界走 `try_*` 可失败接口**：解析公网报文长度字段预分配缓冲时，使用 `Bytes.try_with_capacity(n)`、`vec.try_reserve(n)` 或 `mgr.try_new(...)`，超限时返回 `Err(AllocErr)`（且保证原容器状态不变），方便业务优雅返回 `413 Payload Too Large`。
