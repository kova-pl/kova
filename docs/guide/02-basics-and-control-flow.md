# 第 2 章：基础语法、标量类型与控制流

Keel 的基础语法吸取了 [Go](https://go.dev/doc/effective_go)、[Rust](https://doc.rust-lang.org/book/) 与 Zig 的精华：**没有隐式数值强转、没有未定义算术溢出 UB、没有三元运算符 `? :` 嵌套陷阱、也没有函数级延迟释放造成的循环内存堆积**。

## 2.1 词法约定与自动换行终止（ASI）

### 注释与文档注释

```keel
//! 模块/包级文档注释：位于文件顶部 package 之前，由 keel doc 汇总为包首页说明

package billing.tax

// 普通单行注释
/* 支持 /* 嵌套的 */ 块级注释，方便临时屏蔽包含注释的代码段 */

/// 计算含税总价（声明级文档注释，支持 Markdown 与 [TaxRate] 符号内链校验）
///
/// ```keel
/// assert_eq(add_vat(1000, 10), 1100)
/// ```
@pure
pub fn add_vat(cents: i64, rate_pct: i64) -> i64 {
    return cents + cents * rate_pct / 100
}
```

### 类 Go 自动分号规则与跨行链式调用

当行尾最后一个有效词法单元是标识符、字面量、`return`、`break`、`continue`、`void`、`true`、`false` 或右闭合符 `)` / `]` / `}`，且下一行不以 `.`、`catch`、`orelse`、`else` 开头时，词法器自动终结当前语句：

```keel
// 推荐跨行写法 1：行尾保留 `.` 或二元运算符续行
let final_amount = base_price
    .saturating_add(shipping_fee)
    .saturating_sub(coupon_discount)

// 推荐跨行写法 2：下一行以 `.`、`orelse` 或 `catch` 开头，自动衔接上一行表达式
let host = env_lookup("DB_HOST")
    orelse "127.0.0.1"
```

> **防踩坑护栏**：与 Go 一样，语句结尾的左花括号 `{` 必须与 `fn` / `if` / `for` 位于同一行；同时**静态禁止**将下一行行首的 `(...)` 或 `[...]` 隐式拼成上一行的函数调用或下标访问，彻底杜绝肉眼误判。遇到排版疑问时，直接运行 `keel fmt` 即可得到唯一标准格式。

## 2.2 变量绑定：默认不可变与显式 `mut`

在函数体内，使用 `let` 声明局部绑定（支持双向局部类型推导）；默认绑定不可重新赋值，需原地修改时显式加 `mut`：

```keel
const MAX_RETRY: u32 = 3           // 模块顶层仅允许编译期常量 const，禁止未受控可变全局变量！

pub fn accumulate_scores() -> i64 {
    let base = 100                 // 推导为 i64，不可变绑定
    let mut total: i64 = base      // 显式可变绑定
    total += 25

    // 允许局部同名遮蔽（Shadowing）用于转换阶段值，keel lint 可按团队策略提示
    let total = total * 2
    return total
}
```

> **公开边界显式类型原则**：为了最大化局部可读性与增量编译并行度（`.bmeta` Early Cutoff），**所有顶层函数签名、方法参数/返回值与结构体字段均强制显式写出类型**；函数体内部则充分享受双向类型推导（如 `let items = Vec.create()` 可由后续 `items.push(42_u64)` 推导）。

## 2.3 标量类型与“全模式一致”安全算术

### 基础标量全集

| 分类 | 类型名称 | 说明 |
| :---- | :---- | :---- |
| **有符号整数** | `i8`, `i16`, `i32`, `i64`, `i128`, `isize` | 补码表示；`isize` 与目标指针同宽（64 位平台为 64 位） |
| **无符号整数** | `u8`, `u16`, `u32`, `u64`, `u128`, `usize` | 长度、索引与内存字节数统一使用 `usize` |
| **IEEE 754 浮点** | `f32`, `f64` | 遵循 IEEE 754-2008（`NaN != NaN`）；全序排序使用 `x.total_cmp(y)` |
| **布尔、字符与空** | `bool` (`true`/`false`), `char` (Unicode 标量值), `void` | `bool` 仅占 1 字节且向 `Option[bool]` 提供空位编码优化 |
| **单位字面量简写** | `250.ms`, `5.sec`, `64.kb`, `4.mb`, `2.gb` | 编译期类型安全转换为 `Duration` 或字节容量，告别魔法常数 `65536` |

### 为什么常规算术在 Release 下也必须溢出 Trap？

在 C/C++ 中有符号溢出属于未定义行为（UB）；在 Rust 中 `+`/`*` 在 Debug 下 panic、在 Release 下静默回绕——这会导致开发测试与线上生产语义不一致，甚至在金融/配额计费代码中造成隐蔽的整数回绕漏洞。

Keel 严格规定：**常规算术运算符 `+`、`-`、`*`、`/`、`%`、`<<`、`>>` 在极速 Debug 原生轨道与 Release AOT 优化轨道下 100% 行为一致**——一旦发生整数溢出、除零、`i64.MIN / -1` 或移位位数越界，立即触发受控 `trap`（默认仅熔断当前单协程，绝不演化为内存破坏 UB）。

当编写哈希、加密或限幅逻辑确实需要特殊溢出行为时，调用与 Rust 同源的显式方法族：

```keel
@pure
pub fn safe_math_showcase(a: i64, b: i64) -> i64 {
    // 1. 可检查算术：溢出返回 None，配合 orelse 优雅降级
    let sum = a.checked_add(b) orelse i64.MAX

    // 2. 饱和算术：达到上下界时钳位在 MAX / MIN，常用于令牌桶限流与计分
    let clamped = sum.saturating_mul(2)

    // 3. 回绕算术：明确表达二补数截断回绕，常用于哈希与校验和计算
    let hash_mix = (clamped as u64).wrapping_mul(0x9e37_79b9_7f4a_7c15)

    // 4. 带溢出标志元组：(结果, 是否发生溢出)
    let (raw, overflowed) = a.overflowing_sub(b)
    if overflowed {
        return hash_mix as i64
    }
    return raw
}
```

## 2.4 三层显式类型转换协议

Keel **彻底禁止任何隐式数值宽窄或有/无符号转换**，并将显式转换清晰拆为三层契约：

1. **底层标量截断/位宽强转（`as`）**：仅限基础数值标量之间（如 `x as u32`、`byte as usize`）以及 `unsafe` 块内的裸指针转换；绝不允许对业务结构体重载 `as`。
2. **编译期保证无损转换（`From[T]` / `.into[U]()`）**：遵循 `@pure trait From[T]`，用于小位宽转大位宽或无损包装类型构造（如 `i64.from(qty_u32)`）。
3. **可失败窄化与解析转换（`TryFrom[T]`）**：遵循 `trait TryFrom[T]`，返回 `Result[Self, Self.Err]`，强制调用方处理越界或格式错误：

```keel
pub fn parse_port_number(raw: i64) -> Result[u16, NumConvertErr] {
    // 若 raw 为负数或大于 65535，try_from 返回 Err，经 try 自动向上传播
    let port = try u16.try_from(raw)
    return Ok(port)
}
```

## 2.5 字符串 `String`、字节 `Bytes` 与受控标签模板

- **`String` 与 `Bytes` 均为 0%-RC 不可变值类型（v1.0 R3）**：底层采用 **24 字节 German 布局**——短串内联（`SSO <= 23B` 零堆分配）| 只读段静态字面量（`STATIC_LITERAL`）| 归属当前 `context.mem` 孤岛的不可变缓冲指针（`ISLAND_PTR`），**全链路零原子引用计数（0% RC）**。这样既保住了 `ArenaMgr.destroy()` 纯 O(1) 复位与 `freeze(move island)` O(1) 深度冻结，又彻底消除了多线程 RC 缓存行乒乓。若要把临时 `scratch` 孤岛中构造的含字符串 DTO 带到外层池，显式调用 `scratch.evacuate(dto)` 即可。
- **`String` 强制维持 UTF-8 编码不变量**：`Bytes` 转 `String` 必须经过显式校验 `String.from_utf8(bytes)`（返回 `Result[String, Utf8Err]`）；若切片下标落在多字节 UTF-8 字符中间，确定性触发 `trap`。
- **字符串插值 `f"..."` 与受控安全模板 `tag"..."`**：

```keel
pub fn format_greeting(user: String, order_count: u32, paid_cents: i64) -> String {
    // 1. `++` 确定性拼接
    let prefix = "[ORDER] " ++ user

    // 2. `f"..."` 类型安全字符串插值（编译期展开至预估容量缓冲，零格式串解析开销）
    let msg = f"{prefix}: 共 {order_count} 笔订单，实付 {paid_cents} 分"
    return msg
}
```

> 除 `f"..."` 外，Keel 还将同一语法推广为**编译期防注入标签模板**（参考 Python PEP 750）：例如第 8 章将介绍的 `sql"SELECT * FROM users WHERE id = {uid}"` 与零装箱日志 `log"login ok uid={uid}"`——静态字面量片段与动态插值参数在编译期物理隔离，从语法根源消灭 SQL 注入与命令注入。

## 2.6 表达式化控制流与块级 `defer`

### `if` 与块表达式

Keel 没有 `cond ? a : b` 三元运算符，因为 `if ... else ...`、`match` 和普通 `{ ... }` 代码块本身就是**有类型的表达式**（块内最后一行无分号表达式即为该块的结果值）：

```keel
pub fn compute_tier_rate(vip_level: u8, amount_cents: i64) -> i64 {
    let base_rate = if vip_level >= 3 {
        80
    } else if vip_level >= 1 {
        90
    } else {
        100
    }

    // 利用局部块隔离中间临时变量作用域，结束借用后再继续后续逻辑
    let final_cents = {
        let discounted = amount_cents * base_rate / 100
        if discounted > 10_000 { discounted - 500 } else { discounted }
    }
    return final_cents
}
```

### 循环：`for` 与 `while`

`for` 循环基于标准 `Iterator` Trait 统一驱动区间、切片与容器（带 `version` 守卫防止边遍历边改结构），并支持 `for try` 处理流式 I/O 元素错误（复杂异步生产-消费流由无染色有栈协程 + `Channel[T]` 直接表达，v1.0 已移除 `gen fn`）：

```keel
pub fn sum_even_squares(limit: i64) -> i64 {
    let mut acc = 0
    // 半开区间 0..limit（闭区间写 0..=limit）
    for n in 0..limit {
        if n % 2 != 0 {
            continue
        }
        acc += n * n
    }
    return acc
}
```

### 确定性清理三件套：块级 `defer`、`errdefer` 与移动撤防 `using`

Go 语言的 `defer` 绑定在**外层函数退出点**——如果在 `for` 循环中打开了 1000 个文件并在循环内写 `defer f.close()`，这 1000 个句柄会一直堆积到整个函数返回才关闭！

Keel 明确将清理机制设计为**词法块级 LIFO**，并在 v1.0（R6）提供正交协同的三件套（v0.2 当前已实装块级 `defer`，`using` 与 `errdefer` 属 v1.0 锁定语法）：

1. **`defer { ... }`**（无条件退出清理）：任何通过正常块尾、`return`、`break`、`continue`、`try` 早退或 `trap` 离开当前 `{ ... }` 的路径，均按 LIFO 逆序执行。
2. **`errdefer { ... }`**（仅异常/失败路径回滚）：仅当作用域经由 `Err`、任务取消或受控 `trap` 非正常退出时执行，彻底消灭事务与多步初始化中易漏写的状态标志样板。
3. **`using x = expr`**（移动撤防线性槽位）：绑定 `@unique` 句柄资源（如文件、连接、临时 `ArenaMgr`）；若控制流在作用域结束前未移走 `x`，出块自动调用清理；**一旦执行 `move x`（如返回新打开的连接），编译器自动撤防该清理槽位**，零分支漏关、零 double-free！

```keel
pub fn process_batches(paths: []String) -> Result[usize, IoErr] {
    let mut total_bytes: usize = 0

    for path in paths {
        // 每轮循环结束离开 for 块体时，立即执行清理关闭文件，绝不跨轮堆积句柄！
        using mut file = try std.fs.open(path) // v0.2 等价写法：let mut file = ...; defer { file.close() catch |_| {} }

        let data = try std.io.read_all_bounded(mut file, max_bytes: 1.mb)
        total_bytes += data.len()
    }

    return Ok(total_bytes)
}

pub fn open_and_handshake(addr: String) -> Result[TcpStream, IoErr] {
    using mut conn = try TcpStream.connect(addr)
    // 若 handshake 失败返回 Err，`using` 自动关闭 conn；
    try perform_handshake(mut conn)
    // 若成功执行到此处，`move conn` 自动撤防 `using` 槽位，完好移交所有权给调用方！
    return Ok(move conn)
}
```

**清理机制的四条黄金安全契约**（编译器静态强校验，底层挂接至纤程级 `cleanup_top` 用户态清理链）：

1. **退出点延迟借用**：声明 `defer` / `errdefer` 那一行**不会**提前锁死变量的 `mut` 借用——后续业务代码可正常修改该变量。
2. **禁止在 `defer` / `errdefer` 内 `try` 跳出或吞掉未处理 `Result`**：清理失败必须在块内显式 `catch |_| {}` 处理，防止掩盖主业务错误或跳过排在后面的其他清理器。
3. **`using` 消除 `defer` 与 `move` 冲突**：凡“半路失败要释放、最后成功要 `move` 返回”的 `@unique` 资源，首选 `using` 或 `errdefer`。
4. **取消态收尾保护**：当父任务因 `deadline` 超时触发粘滞取消时，`File.close()`、`TcpStream.close()` 等关闭原语通过 `with_cancel_shield` 受控收尾预算可靠归还系统句柄。
