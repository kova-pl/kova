# 第 6 章：Trait 多态、泛型、闭包与受控 comptime

Keel 在抽象机制上融合了 [Rust Trait](https://doc.rust-lang.org/book/) 的静态表达力、Swift 的共享泛型字典传参 ABI，以及 Zig 的编译期求值 `comptime`——**零运行期字节码动态代理，零外部词法过程宏（Proc-Macro）编译税**。

## 6.1 Trait 声明、孤儿规则与默认非挂起极性

### Trait 与关联类型

```keel
package rpc.core

pub trait Codec {
    type Err

    @pure
    fn wire_name(self) String

    fn encode_into(self, mut dst: []mut u8) Result[usize, Self.Err]
}
```

- **孤儿规则（Orphan Rule）**：仅 `Trait` 定义所在包或目标类型 `T` 定义所在包有权声明 `impl Trait for T`，并静态禁止存在歧义的重叠实现，保证全程序任意导入顺序下分派唯一确定。
- **默认非挂起效果极性（Default Non-Suspending）**：在 Keel 中，普通未修饰的 Trait 方法、`dyn Trait` 与函数类型 `fn(A) B` **默认保证不会挂起或阻塞执行载体**；凡可能等待网络/文件 I/O、定时器或锁竞争慢路径的抽象接口方法，必须显式贴上 `@may_suspend`（如 `std.io.Reader.read`、`std.rpc.Service.call`）。这让 `keel check` 与 `lint.tail_latency` 能在编译期静态揪出“持有 `MutexGuard` 短锁期间调用 `@may_suspend` 接口”的死锁与尾延迟炸弹！
- **基础契约强制 `@pure`**：标准库 `Eq`、`Hash`、`Ord` 与 `Display` 的核心方法强制携带 `@pure` 契约，杜绝相等比较或打印日志时悄悄发起网络调用或污染状态。

## 6.2 动态多态：`dyn Trait` 与 `own dyn Trait`（16 字节胖指针）

当需要将不同具体类型装入异构集合或按配置动态注入插件时，使用 `dyn Trait`（借用态）或 `own dyn Trait`（持有态）：

- **统一 16 字节胖指针 `{ data_ptr, vtable_ptr }`**：因为有效虚表指针恒非零，`Option[dyn Trait]` 与 `Option[own dyn Trait]` 自动利用 `vtable_ptr == 0` 编码 `None`，**保持 16 字节零膨胀**。
- **无 `Drop` 下的资源防漏安全锁**：若某个具体类型携带 `@must_use` 外部系统资源清理义务（如 `TcpStream`），编译器**静态禁止**将其装箱进未继承 `Closer` 的 `own dyn Trait`，防止擦除具体类型后遗漏 `close()`！

```keel
package payment.gateway

pub trait Scorer {
    fn score(self, bonus: i64) i64
}

pub struct RuleEngine { pub base: i64, pub weight: i64 }
pub struct ModelEngine { pub baseline: i64 }

impl Scorer for RuleEngine {
    fn score(self, bonus: i64) i64 { return self.base * self.weight + bonus }
}

impl Scorer for ModelEngine {
    fn score(self, bonus: i64) i64 { return self.baseline + bonus * 2 }
}

// 接收 16 字节借用态 dyn Scorer：既可传栈值，也可零额外分配直接传受管堆对象！
pub fn evaluate_risk(engine: dyn Scorer, bonus: i64) i64 {
    return engine.score(bonus)
}

pub fn run_polymorphism_demo() i64 {
    let stack_rule = RuleEngine { base: 10, weight: 3 }
    let heap_model = new ModelEngine { baseline: 50 }

    return evaluate_risk(stack_rule, 5) + evaluate_risk(heap_model, 5) // 35 + 60 = 95
}
```

## 6.3 共享泛型、常量泛型 `[T, const N: usize]` 与封闭运算符重载

### 方括号泛型与共享泛型 ABI

Keel 使用方括号 `[T]` 表达泛型，彻底消除 C++/Rust `<T>` 与小于号 `<` 的解析歧义。在编译策略上：

- **开发轨道（极速 Debug 原生）**：默认通过 `TypeMetadata + ValueOps` 见证字典共享同一份泛型机器码，避免 C++/Rust 全量单态化导致的编译时间与二进制体积爆炸。
- **生产轨道（Release AOT）**：编译器按收益预算对高频热点自动特化内联，两者语义 100% 一致。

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

Keel 无需像 Rust 那样用大写的 `Fn` / `FnMut` / `FnOnce` 三套 Trait 把签名搞复杂，直接在 `fn` 关键字上表达调用权限，并天然构成单向子类型关系 `fn(A) B <: fn mut(A) B <: fn move(A) B`：

| 函数类型签名 | 调用契约与捕获限制 | 典型场景 |
| :---- | :---- | :---- |
| `fn(A) B` | **只读可重入**：仅含 `@value` 复制或只读借用，可并发/重复调用 | HTTP `Router` Handler、`sort_by` 比较器 |
| `fn mut(A) B` | **独占可变状态**：允许捕获并修改外层 `mut` 变量，调用方须持独占可变权 | 流式折叠累加器、有状态重试钩子 |
| `fn move(A) B` | **单次消费所有权**：允许在执行时移交消费独占句柄或栈守卫，最多调用一次 | `task.scope` / `Supervisor.spawn_detached` |
| `@extern(abi: .c) fn(A) B` | **8 字节裸 C 函数指针**：静态拒绝传入任何带非空环境捕获的闭包 | C 库回调注册（如 `qsort` / SQLite 钩子） |

### 闭包全量静态逃逸分析（免写 `own fn`）

普通闭包类型统一采用 **16 字节胖指针 `{ env_ptr, code_ptr }`**（`Option` 以 `code_ptr == 0` 空位压缩；顶层函数自动以 `env_ptr = null` 零分配转换）：

- **不逃逸闭包**（如传给 `items.sort_by(...)` 或 `task.scope`）：捕获环境 100% 驻留调用方栈帧，**物理零堆分配**。
- **逃逸闭包**（作为函数返回值、存入 `Router` 路由表或传给 `Supervisor.spawn_detached`）：编译器在 TIR 阶段静态识别逃逸并自动将闭包环境分配至目标 `MemManager`（遵守第 4 章赋值矩阵与 `@mgr_policy` 检查，静态禁止把局部栈变量借用带出栈帧）。

```keel
pub fn make_tax_adder(base_tax: i64) @pure fn(i64) i64 {
    // 编译器静态识别闭包作为返回值逃逸：base_tax 为 @value，自动安全打包返回
    return |price: i64| price + base_tax
}
```

## 6.5 无染色栈绑定生成器：`gen fn` 与 `yield`

在分页扫描数据库或流式解析大文件时，用回调闭包很难顺畅混用 `try` 早退和 `defer` 清理；而引入 `AsyncIterator` 又会分裂同步与异步两套标准库。Keel 直接提供**无染色的栈绑定生成器**：

```keel
// 返回 Result[yield OrderRow, DbErr]：调用方用 `for try row in scan_unpaid(...)` 消费！
@may_suspend
pub gen fn scan_unpaid_orders(mut db: Pool, batch: u32) Result[yield OrderRow, DbErr] {
    let mut last_id: u64 = 0
    while true {
        let rows = try db.query_as[OrderRow](
            sql"SELECT id, uid, cents FROM orders WHERE id > {last_id} AND paid = false ORDER BY id LIMIT {batch}"
        )
        if rows.is_empty() {
            return Ok(())
        }
        for row in rows {
            last_id = row.id
            yield row
        }
    }
}
```

对于封闭非递归且状态帧 ≤ 4KB 的 `gen fn`，编译器直接将其展开为调用方栈上的 `@view` 状态机（**零堆分配**）；递归或大状态帧则自动落入 `context.mem` 固定堆槽位。

## 6.6 大一统 `@annotation` 体系与受控 `comptime` 结构化反射

Keel 将所有语义修饰（`@value`、`@pure`、`@no_alloc`、`@may_suspend`）、布局与 FFI 指令（`@repr(.c)`、`@align(64)`、`@must_tail`）、诊断治理（`@must_use`、`@allow(rule, reason: "...")`）以及业务元数据（`@json`、`@orm`、`@validate`、`@cli`）统一为**小写蛇形 `@name(...)` 语法**。

用户定义新注解无需写编译器插件——任何附加了 `@annotation` 的 `@value struct` 就是强类型编译期注解（拼错参数名立即报结构体字段错误！），随后由 `std.meta` 在密封有预算的 `comptime` 求值器中读取并生成普通受检代码：

```keel
package orm.demo

// 1. 定义强类型编译期注解：本质就是普通不可变结构体！
@annotation
@value
pub struct col {
    pub name: Option[String] = None,
    pub primary_key: bool = false,
}

// 2. 利用 comptime 反射在编译期拼接静态 SQL，运行期零反射开销！
pub trait TableModel {
    comptime fn table_name() String

    comptime fn build_select_by_pk_sql() String {
        let mut cols = ""
        let mut pk = "id"
        comptime for idx, field in std.meta.fields[Self]() {
            let meta = field.attr[col]() orelse col {}
            let col_name = meta.name orelse field.name
            if idx > 0 { cols = cols ++ ", " }
            cols = cols ++ col_name
            if meta.primary_key { pk = col_name }
        }
        return "SELECT " ++ cols ++ " FROM " ++ Self.table_name() ++ " WHERE " ++ pk ++ " = $1"
    }
}

pub struct UserRecord: TableModel {
    @col(primary_key: true)
    pub uid: u64,

    @col(name: "email_addr")
    pub email: String,

    pub created_at: i64,
}

impl TableModel for UserRecord {
    comptime fn table_name() String { return "users" }
}
// 编译期常量求值结果："SELECT uid, email_addr, created_at FROM users WHERE uid = $1"
```
