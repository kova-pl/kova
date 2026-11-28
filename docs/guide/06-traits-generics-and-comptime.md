# 第 6 章：Trait 多态、泛型、闭包与受控 comptime

Keel 在抽象机制上融合了 [Rust Trait](https://doc.rust-lang.org/book/) 的静态表达力、**定义点受检 `[T: Trait]` + Typed HIR 单态化 + 全局 CAS 特化复用**的零开销编译架构，以及 Zig 的受控编译期求值 `comptime`——**零运行期字节码动态代理（拒绝隐式 Spring AOP），零外部词法过程宏（Proc-Macro）编译税**。

## 6.1 Trait 声明、孤儿规则与默认可挂起极性

### Trait 与关联类型

```keel
package rpc.core

pub trait Codec {
    type Err

    @pure
    fn wire_name(self) -> String

    fn encode_into(self, mut dst: []mut u8) -> Result[usize, Self.Err]
}
```

- **孤儿规则（Orphan Rule）**：仅 `Trait` 定义所在包或目标类型 `T` 定义所在包有权声明 `impl Trait for T`，并静态禁止存在歧义的重叠实现，保证全程序任意导入顺序下分派唯一确定。
- **挂起效果**：普通函数与 Trait 方法默认允许挂起。`@no_suspend` 约束临界区、FFI 回调等禁止挂起的路径；`@pure` 已包含此约束。
- **基础契约强制 `@pure`**：标准库 `Eq`、`Hash`、`Ord` 与 `Display` 的核心方法强制携带 `@pure` 契约，杜绝相等比较或打印日志时悄悄发起网络调用或污染状态。

## 6.2 动态多态：`dyn Trait` 与 `own dyn Trait`（16 字节胖指针）

当需要将不同具体类型装入异构集合或按配置动态注入插件时，使用 `dyn Trait`（借用态）或 `own dyn Trait`（持有态）：

- **统一 16 字节胖指针 `{ data_ptr, vtable_ptr }`**：因为有效虚表指针恒非零，`Option[dyn Trait]` 与 `Option[own dyn Trait]` 自动利用 `vtable_ptr == 0` 编码 `None`，**保持 16 字节零膨胀**。
- **无 `Drop` 下的资源防漏安全锁**：若某个具体类型携带 `@must_use` 外部系统资源清理义务（如 `TcpStream`），编译器**静态禁止**将其装箱进未继承 `Closer` 的 `own dyn Trait`，防止擦除具体类型后遗漏 `close()`！

```keel
package payment.gateway

pub trait Scorer {
    @no_suspend fn score(self, bonus: i64) -> i64
}

pub struct RuleEngine { pub base: i64, pub weight: i64 }
pub struct ModelEngine { pub baseline: i64 }

impl Scorer for RuleEngine {
    @no_suspend fn score(self, bonus: i64) -> i64 { return self.base * self.weight + bonus }
}

impl Scorer for ModelEngine {
    @no_suspend fn score(self, bonus: i64) -> i64 { return self.baseline + bonus * 2 }
}

// 接收 16 字节借用态 dyn Scorer：既可传栈值，也可零额外分配直接传受管堆对象！
pub fn evaluate_risk(engine: dyn Scorer, bonus: i64) -> i64 {
    return engine.score(bonus)
}

pub fn run_polymorphism_demo() -> i64 {
    let stack_rule = RuleEngine { base: 10, weight: 3 }
    let heap_model: ref ModelEngine = new ModelEngine { baseline: 50 }

    return evaluate_risk(stack_rule, 5) + evaluate_risk(heap_model, 5) // 35 + 60 = 95
}
```

## 6.3 定义点受检单态化泛型、常量泛型 `[T, const N: usize]` 与封闭运算符重载

### 方括号泛型与单态化 CAS 策略（v1.0 锁定）

Keel 使用方括号 `[T]` 表达泛型，彻底消除 C++/Rust `<T>` 与小于号 `<` 的解析歧义。在 v1.0 中，Keel 放弃了默认运行期 VWT 共享泛型字典开销，采用**两全其美的编译策略**：

- **定义点受检（Definition-Checked `[T: Trait]`）**：泛型函数体在定义处仅依赖声明的 Trait 约束完成语义检查，报错在定义点即拦截，彻底告别 C++ 模板实例化时的百行天书错误，也避免早期原型中的静默类型退化。
- **Typed HIR 单态化 + 按特化键全局 CAS 复用**：无论 Debug 还是 Release 轨道，泛型均在 Stage-1 Typed HIR 层单态化以获得零字典、零间接跳转的 C/Rust 级热循环性能，并以 `(bmeta_hash, fn_id, concrete_type_args)` 为粒度缓存至 `~/.cache/keel` 全局只读 CAS（跨包、跨 Git Worktree 100% 复用），稳稳守住 `< 1s` 增量编译红线；当业务确实需要异构集合或压缩代码体积时，显式选用 16 字节 `dyn Trait` 即可。

### 受限常量泛型

支持以基础整数、`bool` 或 `char` 作为编译期常量泛型参数（为守住 LL(1) 解析与可判定类型合一，类型位置仅允许字面量、具名 `const` 或单个外层常量泛型名，不搞 `[N + 1]T` 算术依赖类型）：

```keel
pub struct RingWindow[T, const CAP: usize] {
    buf: [CAP]T,
    head: usize,
}
```

### `std.ops` 封闭运算符重载（零隐式 `Deref`）

自定义数值与领域类型（如 `Decimal`、`Matrix`）可通过实现 `std.ops` 中的标准 Trait（`Add`、`Sub`、`Mul`、`Div`、`Index`、`IndexMut` 等）支持中缀运算与下标访问；但**静态禁止发明自定义操作符符号**，也**不引入隐式 `Deref` 自动解引用转换链**，确保任何方法调用都能在当前类型定义处一眼查到。

## 6.4 高阶函数、三档闭包契约与静态逃逸托管

### 三档函数类型子类型链

Keel 无需像 Rust 那样用大写的 `Fn` / `FnMut` / `FnOnce` 三套 Trait 把签名搞复杂，直接在 `fn` 关键字上表达调用权限，并天然构成单向子类型关系 `fn(A) -> B <: fn mut(A) -> B <: fn move(A) -> B`：

| 函数类型签名 | 调用契约与捕获限制 | 典型场景 |
| :---- | :---- | :---- |
| `fn(A) -> B` | **只读可重入**：仅含纯值复制或只读借用，可并发/重复调用 | HTTP `Router` Handler、`sort_by` 比较器 |
| `fn mut(A) -> B` | **独占可变状态**：允许捕获并修改外层 `mut` 变量，调用方须持独占可变权 | 流式折叠累加器、有状态重试钩子 |
| `fn move(A) -> B` | **单次消费所有权**：允许在执行时移交消费独占句柄或栈守卫，最多调用一次 | `task.scope` / `Supervisor.spawn_detached` |
| `@extern(abi: .c) fn(A) -> B` | **8 字节裸 C 函数指针**：静态拒绝传入任何带非空环境捕获的闭包 | C 库回调注册（如 `qsort` / SQLite 钩子） |

### 闭包逃逸分析、`AttenuationCap` 与高阶效应多态 `@effects_of(f)`（v1.0 R6–R7）

普通闭包类型统一采用 **16 字节胖指针 `{ env_ptr, code_ptr }`**（`Option` 以 `code_ptr == 0` 空位压缩；顶层函数自动以 `env_ptr = null` 零分配转换）：

- **不逃逸闭包**（如传给 `items.sort_by(...)` 或 `task.scope`）：捕获环境 100% 驻留调用方栈帧，**物理零堆分配**。
- **逃逸闭包**（作为函数返回值、存入 `Router` 路由表或传给 `Supervisor.spawn_detached`）：编译器静态识别逃逸并将环境分配至目标 `MemManager`，同时自动携带 **8 字节 `AttenuationCap` 衰减能力快照**，防止逃逸回调绕过创建点已收紧的 `fs` / `net.allow_egress` / `budget` 限制。
- **头部高阶效应多态 `@effects_of(f)`**：为了解决 `map`、`filter`、`db.in_tx` 等高阶组合子在 `@pure` / `@no_alloc` / `@no_suspend` 代码中无法复用的“效应多态爆炸”难题，v1.0 提供零心智负担的头部注解 `@effects_of(f)`（无需效应行多态泛型参数）：

```keel
// 当调用方传入 @pure @no_alloc 闭包时，transform_in_place 自动继承 @pure @no_alloc @no_suspend！
@effects_of(f)
pub fn transform_in_place[T](mut xs: []mut T, f: fn(T) -> T) -> void {
    for i in 0..xs.len {
        xs[i] = f(xs[i])
    }
}

pub fn make_tax_adder(base_tax: i64) -> @pure fn(i64) -> i64 {
    return move |price| { price + base_tax }
}
```

## 6.5 MVS 迭代器与有栈协程流（v1.0 移除 `gen fn`）

Keel 早期草案曾试验无栈生成器 `gen fn` / `yield`，但在 v1.0 架构收敛中已**正式砍除 `gen fn` / `yield`**，避免无栈状态机与有栈协程模型双轨维护带来的编译器复杂度和行为割裂。流式数据遍历统一由两种成熟零惊喜的原语承担：

1. **同步/可失败拉取流 —— MVS `Iterator` Trait**（配合 `for` / `for try`）：状态显式封装在普通 `struct` 迭代器中（如数据库游标 `RowStream[T]`、切片迭代器），零隐式协程帧、零堆分配。
2. **异步推拉背压流 —— 无染色有栈协程 + 有界 `Channel[T]`**：需要跨 I/O 挂起、复杂递归遍历或多路 `select` 合并的流式生产者，直接在 `task.scope` 中启动轻量有栈协程写入 `Channel[T]` 即可，无需发明第二套 `AsyncIterator` 生态！

```keel
pub enum ScanErr { InvalidId }

pub struct OrderIdScanner {
    ids: [4]i64,
    idx: usize,
}

impl OrderIdScanner {
    pub fn next(mut self) -> Result[Option[i64], ScanErr] {
        if self.idx >= 4 { return Ok(None) }
        let id = self.ids[self.idx]
        self.idx += 1
        if id <= 0 { return Err(ScanErr.InvalidId) }
        return Ok(Some(id))
    }
}
```

## 6.6 大一统 `@annotation`、`std.meta`（`pub` 字段限定）与替代 Spring AOP 的三层透明范式

Keel 将所有语义修饰（`@pure`、`@no_alloc`、`@no_suspend`、`@effects_of`）、布局与 FFI 指令（`@repr(.c)`、`@align(64)`、`@must_tail`）、诊断治理（`@must_use`、`@allow(rule, reason: "...")`）以及业务元数据（`@json`、`@orm`、`@post`、`@auth`、`@rate_limit`）统一为**小写蛇形 `@name(...)` 语法**。

用户定义新注解无需写编译器插件——任何附加了 `@annotation` 的普通 `struct` 就是强类型编译期注解（拼错参数名立即报结构体字段错误！）。为了同时保护跨包 `.bmeta` Early Cutoff 与代码局部真实性，v1.0 明确两条硬铁律：
1. **`std.meta.fields[T]()` 仅反射显式 `comptime T` 的 `pub` 字段**：修改结构体私有字段绝不会导致跨包下游重新编译；
2. **严禁篡改目标函数体、严禁隐式切点织入（Pointcut）与运行期动态代理**：你在源码里看到的业务函数体永远是 100% 真实的控制流！

`std.meta.size_of[T]()` 和 `std.meta.align_of[T]()` 返回编译目标的布局字节数，支持具体化后的泛型类型。字段描述符提供 `offset_bytes`、`size_bytes`、`align_bytes` 和 `has_default`。在 `comptime fn` 中可先检查 `f.has_default`，再用 `f.default_value` 获取字段类型的编译期默认值。

```keel
package orm.demo

@annotation(targets: {.field})
pub struct col {
    pub name: Option[String] = None,
    pub primary_key: bool = false,
}

pub trait TableModel {
    comptime fn table_name() -> String

    comptime fn build_select_by_pk_sql() -> String {
        let mut cols = ""
        let mut pk = "id"
        let mut idx = 0
        for field in std.meta.fields[Self]() {
            let meta = field.attr[col]() orelse col {}
            let col_name = meta.name orelse field.name
            if idx > 0 { cols = cols ++ ", " }
            cols = cols ++ col_name
            if meta.primary_key { pk = col_name }
            idx += 1
        }
        return "SELECT " ++ cols ++ " FROM " ++ Self.table_name() ++ " WHERE " ++ pk ++ " = $1"
    }
}

pub struct UserRecord {
    @col(primary_key: true)
    pub uid: u64,

    @col(name: "email_addr")
    pub email: String,

    pub created_at: i64,
}
```

### 6.7 告别黑盒魔法：Java Spring AOP 在 Keel 中的三层透明替代范式

Java Spring 生态常用 `@Transactional`、`@PreAuthorize`、`@Cacheable`、`@Aspect` 等注解靠运行期动态代理（CGLIB/ByteBuddy）拦截方法调用——这种做法不仅拖慢启动、带来“同类自调用失效 / 异常不回滚”等经典暗坑，更会让 **AI Coding Agent** 在只读目标函数源码时完全看不到隐藏在外部切面里的数据库事务或权限拦截逻辑。

Keel 用**三层 100% 显式、零运行期代理开销**的机制干净覆盖 Spring AOP 的全部高频刚需（详见 [v1.0 规范 §5](../design/v1-modal-kernel.md)）：

| Spring AOP 典型场景 | Keel 三层透明替代方案 | 核心优势 |
| :--- | :--- | :--- |
| 日志 MDC / TraceID / 超时 / 租户隔离 | **第 1 层：模态 `with (...)` 上下文**（`trace`、`deadline`、`budget`、`Key[T]`） | 零首参污染、16B 栈帧零堆、单调收紧 |
| `@PostMapping` / `@PreAuthorize` / `@RateLimit` | **第 2 层：Tier 3 `@annotation` + `comptime` 外层路由包装合成** | 注解仅声明静态元数据，由路由器在编译期生成外层调用链；业务函数本身保持纯函数可直调单测，**绝不改写原函数体** |
| `@Transactional` / `@Cacheable` / `@Retryable` | **第 3 层：带 `@effects_of` 的显式高阶组合子**（`try db.in_tx(\|mut tx\| ...)`） | 事务与缓存边界在源码中 100% 可见，零自调用代理失效，AI Agent 局部即可推理正确性 |

```keel
// 第 2 层：Tier 3 编译期声明式路由与权限/限流元数据（供 comptime Router 合成外层包装器）
@post("/v1/orders")
@auth(.order_write)
@rate_limit(qps: 500)
pub fn create_order(req: CreateOrderReq, db: DbPool, cache: OrderCache) -> Result[OrderResp, OrderErr | DbErr] {
    // 第 3 层：事务边界用显式高阶组合子表达（内部自动 errdefer 回滚、Ok 提交，源码所见即所得）
    let receipt = try db.in_tx(|mut tx| -> Result[Receipt, OrderErr | DbErr] {
        try tx.reserve_stock(req.sku, req.qty)
        return try tx.insert_order(req)
    })

    // 第 3 层：缓存读取同样走显式高阶组合子，告别隐藏在代理里的 @Cacheable
    let summary = try cache.get_or_load(receipt.order_id, || build_summary(receipt))
    return Ok(OrderResp { receipt: receipt, summary: summary })
}
```
