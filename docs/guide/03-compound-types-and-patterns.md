# 第 3 章：三轨复合类型、代数枚举与模式匹配

在许多语言中，开发者要么像 Java/Go 一样面对无处不在的指针别名与意外修改，要么像 Rust 一样一旦在结构体里放个切片 `&'a [u8]` 就让 `<'a>` 传染整棵代码树。

Keel 通过编译期注解把结构体清晰划分为**职责正交的三条轨道**，并配合零 `null` 的代数枚举（ADT）与穷尽模式匹配，让数据建模既安全又直观。

## 3.1 三轨结构体全景对比

| 结构体种类 | 声明方式 | 驻留位置与复制语义 | 能否含局部借用切片 `[]T` | 典型后端场景 |
| :---- | :---- | :---- | :---- | :---- |
| **深层不可变值类型** | `@value struct` | 逻辑按值自由复制（免 `move`），内联平铺存储，自动 `Send + Share` | 禁止（用不可变 `String` / `Bytes` / `Frozen[T]`） | DTO、金额、配置快照、主键、事件消息、Map 键 |
| **普通可变/资源结构体** | `struct`（默认） | 局部 `let` 栈驻留或 `new` 受管堆分配；禁止隐式深拷贝，栈转移须显式 `move` | 禁止（防止跨堆结构生命周期传染） | 会话状态、聚合根、连接池、同步容器、`TcpStream` |
| **纯栈零拷贝视图** | `@view struct` | **仅限驻留栈帧**，静态禁止 `new` 入堆或装入 `Vec`，追踪借用源有效期 | **允许**（专为零拷贝切片解析而生） | HTTP Header 切片、JSON 词法游标、`PathView`、`SqlTemplate` |

### 轨道一：`@value struct` 与展开更新 `..base`

贴上 `@value` 的结构体与枚举，编译器会递归验证其所有字段也都是深层不可变值（标量、`String`、`Bytes`、定长值数组 `[N]V`、`Frozen[V]` 或其他 `@value` 类型）。不含浮点的 `@value` 类型**自动获得逐字段 `Eq` 与 `Hash` 实现**，可直接充当 `Map` 键：

```keel
package order.domain

@value
pub struct Money {
    pub currency: u16,
    pub cents: i64,
}

@value
pub struct OrderSnapshot {
    pub order_id: u64,
    pub total: Money,
    pub coupon: Option[String] = None, // 字段支持声明默认值！
}

@pure
pub fn apply_surcharge(snap: OrderSnapshot, extra_cents: i64) OrderSnapshot {
    let next_total = Money { cents: snap.total.cents + extra_cents, ..snap.total }
    // `..snap` 复制其余未变字段；编译器通过最后使用点分析（Last-Use Analysis）自动消除多余内存拷贝
    return OrderSnapshot {
        total: next_total,
        coupon: Some("SURCHARGE_APPLIED"),
        ..snap,
    }
}
```

### 轨道二：普通 `struct` 与默认私有字段守卫

不标 `@value` 的普通 `struct` 代表具有引用身份的可变业务实体或外部资源句柄。

为了保护领域不变量，Keel 规定：**即使结构体本身标记为 `pub struct`，其内部未标 `pub` 的字段在包外默认仍是私有的**；凡包含任意私有字段的 `pub struct`，包外调用方**静态禁止**直接用结构体字面量 `{ ... }` 构造或用 `..base` 绕过校验修改，必须走公开构造函数：

```keel
package wallet.account

pub struct BankAccount {
    pub id: u64,
    balance_cents: i64, // 包内私有字段：外部包可读不可改、不可直接绕过 new() 字面量伪造负余额账户！
}

impl BankAccount {
    pub fn open(id: u64, initial_cents: i64) Result[BankAccount, AccountErr] {
        if initial_cents < 0 {
            return Err(AccountErr.NegativeInitial)
        }
        return Ok(BankAccount { id: id, balance_cents: initial_cents })
    }

    pub fn balance(self) i64 {
        return self.balance_cents
    }

    pub fn deposit(mut self, delta: i64) void {
        self.balance_cents += delta
    }
}
```

### 轨道三：`@view struct` 与跨函数 `@borrow` 零生命周期规则

写高性能协议解析器时，我们希望直接在 socket 读缓冲区 `buf: []u8` 上切出零拷贝视图，但又不想在全项目引入 `<'a>` 泛型参数。`@view struct` 正是为此设计：

```keel
package proto.http_hdr

// @view 允许内嵌只读切片 []u8；编译器静态封死 `new RawHeaderView` 入堆与脱离协程捕获
@view
pub struct RawHeaderView {
    pub method: []u8,
    pub path: []u8,
    pub raw_body: []u8,
}

// 规则 A（默认交集绑定）：函数只有 buf 一个可借用切片参数（max_len 为纯标量自动排除），
// 编译器无需任何生命周期标注即可推知返回值借用自 buf！在返回值存活期间自动冻结 buf 的可变写权限。
@pure @no_alloc
pub fn parse_request_line(buf: []u8, max_len: usize) Option[RawHeaderView] {
    if buf.len == 0 || buf.len > max_len {
        return None
    }
    return Some(RawHeaderView {
        method: buf[0..3],
        path: buf[4..8],
        raw_body: buf[8..buf.len],
    })
}

// 规则 B（多源显式 @borrow 消歧）：当函数同时接收 haystack 与 prefix 两个切片，
// 但返回切片只借用自 haystack 时，用 `@borrow(haystack)` 精确告知编译器，避免 prefix 被连带锁死！
@pure @no_alloc
pub fn strip_prefix(haystack: []u8, prefix: []u8) @borrow(haystack) []u8 {
    if haystack.starts_with(prefix) {
        return haystack[prefix.len..haystack.len]
    }
    return haystack
}
```

## 3.2 递归不可变数据结构：`Frozen[T]` 与定长数组 `[N]T`

### 用 `Frozen[T]` 表达不可变 AST 与表达式树

因为 `@value enum` 是平铺内联存储的，直接写 `enum Expr { Neg(Expr) }` 会导致无限字节大小；同时 `@value` 静态禁止内嵌普通可变 `struct`。为此，`std.core` 内置了 **8 字节非空原子引用计数不可变盒装类型 `Frozen[T: @value]`**（`Option[Frozen[T]]` 自动享受全零空位压缩，依然只占 8 字节）：

```keel
@value
pub enum FilterExpr {
    ConstBool(bool),
    EqField(field: String, expected: String),
    Not(inner: Frozen[FilterExpr]),
    And(left: Frozen[FilterExpr], right: Frozen[FilterExpr]),
}

pub fn eval_filter(expr: FilterExpr) bool {
    return match expr {
        .ConstBool(b) => b,
        .EqField(f, v) => f == v,
        .Not(inner) => !eval_filter(inner.get()),
        .And(l, r) => eval_filter(l.get()) && eval_filter(r.get()),
    }
}
```

`Frozen[T]` 的内存分配计入创建点的 `context.budget`，但物理存活期通过原子引用计数独立管理，即使创建它的单次请求 `ArenaMgr` 已销毁，被晋升到全局路由表的 `FilterExpr` 依然 100% 内存安全且零锁并发可读。

### 定长值数组 `[N]T` 与 `FixedVec[T, const N: usize]`

对于 IPv6 地址 `[16]u8`、SHA-256 摘要 `[32]u8` 或 `@no_alloc` 实时路径上的小集合，Keel 提供内联定长数组 `[N]T` 与栈上动态长度容器 `FixedVec[T, const N: usize]`：

```keel
@pure @no_alloc
pub fn collect_valid_ports(candidates: []u16) Result[FixedVec[u16, 8], CapErr] {
    let mut out = FixedVec[u16, 8].new() // 纯栈内联 8 个 u16 槽位，零堆分配
    for p in candidates {
        if p >= 1024 {
            try out.try_push(p)          // 超过 8 个元素时显式返回 Err(CapErr)
        }
    }
    return Ok(out)
}
```

## 3.3 代数数据类型（`enum`）、零 `null` `Option[T]` 与穷尽 `match`

### 带载荷的代数枚举（ADT）

不同于 Go 缺乏枚举求和类型、容易出现“结构体里同时有 `TxId` 和 `FailReason` 两个互斥零值字段”的非法状态，Keel 的 `enum` 支持无载荷、位置载荷与命名载荷：

```keel
@value
pub enum PaymentState {
    Pending,
    Authorized(hold_id: String, expires_at: i64),
    Captured(tx_id: u64, settled_cents: i64),
    Declined(code: u16, reason: String),
}
```

### 告别十亿美元错误的 `Option[T]` 与 `orelse`

Keel 源语言**不存在 `null` 或 `nil` 字面量**。所有可选值统一使用预导入的 `Option[T]`（`Some(v)` / `None`），且**故意不提供会在 `None` 时静默崩溃的裸 `.unwrap()`**。得益于空位压缩（Niche Optimization），`Option[Order]`（8B 受管引用）、`Option[dyn Service]`（16B 胖指针）与 `Option[Frozen[T]]`（8B）全部与内层类型同宽，**零额外内存开销**！

日常解包有三种地道方式：

```keel
pub fn resolve_display_name(nick: Option[String], email: Option[String]) Result[String, AuthErr] {
    // 方式 1：`orelse` 提供惰性默认值（仅在左侧为 None 时求值右侧）
    let fallback_tag = nick orelse "guest"

    // 方式 2：`orelse return` / `orelse continue` 早退守卫（比 Rust let-else 更直观）
    let verified_email = email orelse return Err(AuthErr.MissingEmail)

    // 方式 3：`if let Some(...)` 条件绑定（可变借用写 `if let Some(mut v) = ...`）
    if let Some(n) = nick {
        return Ok(f"{n} <{verified_email}>")
    }
    return Ok(f"{fallback_tag} <{verified_email}>")
}
```

### 穷尽 `match`、枚举前缀简写与条件守卫

`match` 在编译期强制执行**穷尽性检查（Exhaustiveness Check）**——只要日后给 `PaymentState` 新增一个变体，所有漏处理该分支的 `match` 都会立即给出编译错误。当目标枚举类型已知时，分支模式可直接用 `.Variant` 前缀简写，并可附加 `if` 守卫：

```keel
@pure
pub fn describe_payment(state: PaymentState, now: i64) String {
    return match state {
        .Pending => "等待买家支付",
        .Authorized(_, exp) if now > exp => "预授权已过期，待释放额度",
        .Authorized(hold_id, _) => f"已冻结额度：{hold_id}",
        .Captured(tx_id, cents) => f"已入账 {cents} 分（流水号 {tx_id}）",
        .Declined(code, reason) => f"支付被拒 [{code}]：{reason}",
    }
}
```

此外，针对网络协议头与二进制文件魔数解析，Keel 还支持**字节切片结构化模式匹配**，无需手写易越界的偏移下标：

```keel
@pure @no_alloc
pub fn detect_frame_kind(frame: []u8) String {
    return match frame {
        [0x4B, 0x45, 0x45, 0x4C, ver, ..rest] => f"Keel 二进制协议 v{ver}（载荷 {rest.len}B）",
        [0x16, 0x03, ..] => "TLS 握手记录帧",
        [] => "空报文",
        _ => "未知协议流",
    }
}
```
