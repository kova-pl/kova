# Kovar 编译期注解体系与编译器提示生效机制深度规范（v0.1 基准 · v0.4.2 语法统一）

本文定义 Kovar 编译期注解的附着、检查和生效规则。垂直堆叠、测试发现和 C ABI 拼写采用 v0.4.2 目标语法。兼容写法与 Stage-1 现状见 [RFC-0012](rfcs/0012-syntax-unification.md)。相关规则见[文法规范](keel_v0.1_grammar.md)、[语言规范](keel_v0.1_language_spec.md)、[标准库规范](keel_v0.1_stdlib_spec.md)和[模态内核规范](design/v1-modal-kernel.md)。

## 1. 设计总纲：语法大一统与底层四层特权隔离

### 1.1 跨语言注解与编译器指令的历史分裂痛点

主流系统与后端语言在处理"语言语义修饰""编译器底层提示"与"框架元数据"时普遍存在机制割裂：

* **C / C++ / Clang**：标准属性 `[[nodiscard]]`、GNU 扩展 `__attribute__((always_inline, aligned(64)))` 与预处理器 `#pragma clang loop` 三套语法并存（参考 [Clang Attributes Reference](https://clang.llvm.org/docs/AttributeReference.html) 与 [GCC Function Attributes](https://gcc.gnu.org/onlinedocs/gcc/Common-Function-Attributes.html)），宏展开顺序与属性附着位置极易产生解析歧义。
* **Go**：完全不设语言级注解，编译器提示被迫藏入特殊行注释（如 `//go:noinline`、`//go:nosplit`，参考 [Go Compiler Directives](https://pkg.go.dev/cmd/compile)），结构体元数据则退化为无类型字符串字面量（ json:"id,omitempty" ），拼写错误无法由语法树或类型系统拦截。
* **Rust**：外部属性 `#[...]` 与内部属性 `#![...]` 符号繁琐；派生宏（Proc-Macro）工作在任意词法 TokenStream 层面，独立编译宿主机动态库带来显著构建开销，且生成代码报错溯源困难。
* **Java**：虽然统一了 `@Annotation` 语法，但大量企业框架（Spring / Hibernate）依赖运行期反射读取注解并动态生成字节码代理（CGLIB / ByteBuddy），造成启动缓慢、AOT 原生镜像配置复杂与隐式控制流黑盒。

### 1.2 词法、文法与统一前缀附着规则

改变声明签名、调用 ABI、可见性或执行方式的修饰使用 `pub`、`extern "C"`、`async` 等关键字。编译契约、布局、优化、诊断与宿主发现使用小写蛇形 `@name` 或 `@name(...)`，可以使用点限定名称。参数按有类型的编译期常量求值，语法见[文法规范 §3.2](keel_v0.1_grammar.md#32-大一统编译期注解annotation)。

文档注释 `///` 位于最上方。一行写一个注解，紧接下一个注解或其附着目标，中间无空行。组合声明头按 `pub extern "C" async fn` 的顺序书写。解析器保留同一行的注解和目标，恢复解析后报告格式错误，`keelc fmt` 自动拆行。当前编译器仍接受部分同行写法。

1. 包注解附着于随后的 `package`。
2. 声明、字段、变体、具名函数类型等目标的注解写在对应节点之前。`@borrow` 若用于声明切片返回来源，附着在函数声明头。
3. 语句注解紧贴目标语句，例如将 `@must_tail` 单独写在 `return` 前。`@likely(expr)` / `@unlikely(expr)` 是包裹布尔值的表达式提示，使用对应表达式语法。

```keel
/// 计算总长。
@pure
@no_alloc
pub fn total(left: usize, right: usize) -> usize {
    return left + right
}
```

### 1.3 四层特权分级模型（Privilege & Semantic Tiers）

尽管外观一致，编译器按名字解析结果将注解严格路由至四条权限隔离的处理通道：

| 特权层级 | 类别名称 | 代表注解 | 核心职责与权限边界 | 是否改变 .bmeta 公共契约指纹 |
| :---- | :---- | :---- | :---- | :---- |
| **Tier 0** | **语言语义与安全契约内建注解**（Semantic Intrinsics） | `@unique`, `@view`, `@borrow`, `@pure`, `@no_alloc`, `@no_suspend`, `@effects_of`, `@derive`, `@mgr_accepts`, `@mgr_policy`, `@cfg`, `@preview`, `@test`, `@fuzz`, `@bench`, `@doctest` | 直接决定类型身份、允许的操作集合、MVS/模态借用规则、副作用边界（含高阶效应多态 `@effects_of(f)`）与编译图裁剪；名字受编译器保留保护，禁止用户重定义或由 `comptime` 派生伪造 | **是**（导出符号显式声明的 Tier 0 头部契约全部进入 `.bmeta`；函数体推导的 `may_suspend` 与隐式 `context` 槽位写入独立 `.sema.json`，不破坏跨包 Early Cutoff） |
| **Tier 1A** | **物理布局、ABI 与原生链接注解**（Layout & ABI Directives） | `@repr`, `@align`, `@export`, `@link_section`, `@used` | 定义内存布局和链接符号，C 调用约定来自声明关键字；极速 Debug 原生轨道与 Release AOT 必须严格遵循同一物理表示 | **是**（布局尺寸、对齐、空位编码与外部 ABI 契约全部写入 `.bmeta`） |
| **Tier 1B** | **后端优化与启发式提示注解**（Compiler Optimization Hints） | `@inline`, `@cold`, `@hot`, `@unlikely`, `@likely`, `@must_tail`（`@unroll`/`@simd`/`@prefetch`/`@multiversion` 已从 v1.0 核心精简延后） | 引导 AOT 后端执行内联决策、基本块冷热重排、分支权重标注与尾调用栈帧复用；遵守**可观察语义不变铁律**（`@must_tail` 除外，属编译期可验证栈空间契约） | **否**（纯机器码提示不改变公共类型契约；但 `@inline(.always)` 会触发函数体 TIR 随包导出并纳入下游"内联实现指纹"） |
| **Tier 2** | **静态诊断、审计与重构治理注解**（Diagnostics & Governance） | `@must_use`, `@deprecated`, `@allow`, `@warn`, `@deny`, `@forbid` | 控制 `keel check`（如未消费值检查）、`keel lint` 策略等级与 `keel doc` 弃用提示；**绝对无权降级语言硬错误**（如未处理 `Result[T, E]`、借用冲突或类型不匹配） | **部分**（导出声明的 `@must_use` 与 `@deprecated` 进入 `.bmeta`/`.bdoc`；函数体内部局部 `@allow` 仅影响本包） |
| **Tier 3** | **标准库与用户态 `comptime` 注解**（Metadata & Derive Structs） | `@annotation`, `@additive`, `@json`, `@orm`, `@validate`, `@post`, `@auth`, `@rate_limit`, `@error` | 本质是附着在符号元数据表上的编译期不可变纯值 `struct` 常量实例，供 `std.meta`（限定 `pub` 字段与显式 `comptime T`）在 `comptime` 阶段只读查询，用于派生 Trait 或外层路由包装器；无任何编译器特权，禁止篡改目标函数体 | **间接**（注解本身仅在声明为公开元数据时保留；其派生出的公开 Trait 实现与方法签名正常进入 `.bmeta`） |

## 2. 编译器八阶段生效流水线：从源码到机器码的全链路时序

一个注解之所以可靠，核心在于**它在编译器哪个阶段介入、依赖哪些前置事实、又向后续阶段交付什么已验证不变量**。Kovar 编译器按以下严格的八个阶段依次消费各层注解：

1. **阶段一：容错语法解析与目标种类初筛（Parse & Target Mask Check）**
   解析器将 `@name(...)` 构造为 AST 上的 `AttrNode` 列表并挂载至宿主节点。紧接着执行静态附着目标掩码核查：若将仅限函数的 `@inline(.always)` 贴在 `struct` 上，或将仅限类型的 `@repr(.c)` 贴在局部变量 `let` 上，立即产生稳定编号的语法目标错误并丢弃该非法属性，防止污染后续分析。
2. **阶段二：声明级条件裁剪与预览特性门禁（`@cfg` Pruning & `@preview` Gate）**
   在建立包级符号表之前，编译器优先求值模块与顶层声明上的 `@cfg(...)`（仅允许引用目标三元组固定集合：`target_os`、`target_arch`、`target_abi`、`target_endian`、`pointer_width`，刻意不允许在此处引用随意环境变量以保障构建确定性）。条件为假的平台专属底层声明在此阶段从当前目标符号图中剥离（关于普通业务开关使用 `if build_cfg.xxx` 做双分支全检的分工见第 3.3 节）。同时核查所有触碰 `@preview("feature_x")` 符号的导入与调用是否在当前包的 `keel.mod` 显式开启该预览门禁。
3. **阶段三：注解实参类型求解与常量实例化（Typed Annotation Evaluation）**
   对所有保留下来的注解，编译器在名称解析表中查找对应的注解声明（Tier 0–2 映射到内置 `std.core.intrinsics` 原型，Tier 3 映射到用户导入的 `@annotation` 纯值 `struct`）。编译器将 `@validate(min: 1, max: 100)` **直接当作一次结构体字面量构造并在编译期 VM 中求值为不可变常量值**。拼错字段名（如 `maximun: 100`）、传入非常量表达式或类型不匹配在此阶段直接按普通结构体构造错误精准报错，IDE 也因此天然具备注解括号内的参数补全与悬浮文档能力。
4. **阶段四：类型性质不动点求解与物理内存布局冻结（Type Properties & Layout Freezing）**
   在包内类型依赖图上按强连通分量（Tarjan SCC）自底向上计算：
   * 验证 `@value` 的传递深层不可变性，计算类型的 `IS_DEEP_VALUE`、`CONTAINS_INTERIOR_MUT`（是否含内部可变同步原语）与 `IS_SEND_SHARE` 标志位。
   * 验证 `@view` 的纯栈借用约束，标记 `IS_STACK_ONLY_VIEW`。
   * 根据 `@repr(...)` 与 `@align(N)` 确定每个 `struct` / `enum` 的字段物理偏移（Offset）、总字节大小（Size）、对齐要求（Align）以及用于 `Option[T]` 零额外字宽优化的空位编码（Niche Encoding，参考 [Rust Type Layout](https://doc.rust-lang.org/reference/type-layout.html) 与 [Swift Type Metadata](https://github.com/swiftlang/swift/blob/main/docs/ABI/TypeMetadata.rst)）。
5. **阶段五：受控 `comptime` 结构化反射与代码合成（Reflection & Provenance Synthesis）**
   执行 Trait 编译期默认方法与派生逻辑。派生器通过 `meta.fields[T]()`、`f.attr[A]()` 读取阶段三已实例化的 Tier 3 注解常量对象（如 `json`、`validate`、`orm` 配置），通过受保护的 `meta.Builder` 或代码生成钩子产出新方法 AST/HIR。**关键机制**：每一条生成节点均携带不可擦除的 `ProvenanceChain`（记录"原始字段/注解源码 Span → 派生器函数 Span"），随后**完整汇入阶段六接受与手写代码完全相同的严格语义检查**。
6. **阶段六：共享核心表示（TIR）数据流、借用与效果验证（TIR Semantic & Effect Verification）**
   在已降级的控制流与数据流图上执行全套安全与契约证明：
   * 核查 `@pure` 函数的外部环境槽位零读取与被调函数纯度摘要。
   * 核查 `@no_alloc` 调用闭包内无任何 `MemManager.alloc_raw` 触发路径。
   * 执行对象来源分析（Provenance Analysis），结合 `@mgr_accepts` 校验 `new` 类型准入，结合 `@mgr_policy` 拦截违规跨 `MemManager` 持有边。
   * 核查 `@must_tail` 调用点位于精确尾位置且无待执行 `defer` 或栈守卫析构。
   * 核查 `@must_use` 返回值与不可降级 `Result[T, E]` 消费义务，并按作用域应用 `@allow` / `@deny` 策略过滤可配置 lint。
7. **阶段七：多粒度指纹计算与内容寻址缓存截断（`.bmeta` vs `.sema.json` / `.bdoc` & CAS Early Cutoff）**
   借鉴 [Rust 编译器增量查询验证机制](https://rustc-dev-guide.rust-lang.org/queries/incremental-compilation-in-detail.html)，编译器严格隔离四类独立产物与指纹：（a）**`.bmeta` 公共头部契约指纹**（仅包含导出签名、显式 Tier 0 效果契约、Tier 1A `pub` 物理布局与能力清单，守住跨包 Level-1 Early Cutoff）；（b）**`.sema.json` 函数体分析遥测**（承载函数体推导的 `may_suspend`、隐式 `context` 槽位、`mgr-graph` 边集与 AI 内省视图，不参与跨包头重编判定）；（c）**跨包内联/编译期实现指纹**（仅涵盖 `@inline(.always)` 或被下游 `comptime` 实际求值的函数体 HIR）；（d）**`.bdoc` 文档指纹**。若开发者仅修改普通函数内部实现或增删 `@cold`，`.bmeta` 指纹严格保持不变，下游依赖包完全跳过重检与重编！
8. **阶段八：双轨原生后端语义对齐降级（Debug Native -O0 & Release AOT Lowering）**
   * **开发轨道（极速 Debug 原生编译，LLVM -O0 + 增量链接）**：严格执行与 Release AOT 100% 一致的 Tier 0 与 Tier 1A 物理布局、对齐、全模式算术溢出/除零 trap、借用守卫及 `@must_tail` 尾帧复用，产出完整 DWARF 调试符号；对 `@cold` 等启发式优化 直接跳过以保障极速编译反馈（仅保留极简编译期 comptime 求值器，无运行期字节码 VM）。
   * **生产轨道（LLVM / 原生 AOT）**：将已证明的 MVS 访问契约、Tier 1A 布局与 Tier 1B 优化提示精准翻译为 LLVM IR 函数属性、参数属性、循环元数据、节区（Section）指令及 C FFI 协程切栈跳板（详见第 4 章映射表）。

## 3. 系统语义与安全内建注解（Tier 0）工作机理深潜

### 3.1 内存布局与生命周期安全组

#### `@view`（栈内借用视图）

`@view` 结构体可以包含裸切片和其他视图，借用不得超出源数据的有效期。编译器用 `E0712` 拒绝堆分配、禁止的聚合存储和逃逸，包括从函数或闭包返回 `@view` 或包含 `@view` 的类型。即使来源为调用方入参，或声明了 `@borrow`，返回视图仍被拒绝。在函数内构造并消费视图，或按切片的借用规则返回裸切片。

`@borrow` 描述切片返回值的借用来源（输入参数或 `static`）。这是单独的来源契约，当前 Stage-1 尚未实现该注解。方案 A 已移除 `@value`，普通 `struct` / `enum` 采用值语义，见[语言规范 §3.7](keel_v0.1_language_spec.md#37-方案-a-内存与所有权收敛修订v011-批准基线)。

#### `@mgr_accepts(...)`、`@mgr_policy(...)` 与 `@unique`

* **`@unique`（方案 A 独占资源/守卫标记）**：配合 [主语言规范 §3.7](keel_v0.1_language_spec.md#37-%E6%96%B9%E6%A1%88-a-%E5%86%85%E5%AD%98%E4%B8%8E%E6%89%80%E6%9C%89%E6%9D%83%E6%94%B6%E6%95%9B%E4%BF%AE%E8%AE%A2v011-%E6%89%B9%E5%87%86%E5%9F%BA%E7%BA%BF)，`@unique` 标记需要显式 `move` 转移所有权的独占资源与作用域守卫（如 `MemManager` 栈守卫、`File`、`TcpStream`、`LockGuard`）；未标 `@unique` 的普通 `struct` 默认按纯值语义流转（末次使用自动降级为零拷贝移动），`@view` / `@borrow` 则收窄至 `@no_alloc` 零拷贝解析路径。
* **`@mgr_accepts(Order, OrderLine)`**：附着于自定义 `MemManager` 结构体上，阶段五自动为该管理器生成 `comptime fn accepts[T]() -> bool` 特化判定表。当业务代码在 `with (mem: order_pool)` 作用域或通过目标归属推断向 `order_pool` 执行 `new OtherType { ... }` 时，阶段六静态调用 `OrderPool.accepts[OtherType]()`，返回 `false` 则直接拒绝编译，实现零运行期开销的专池专用隔离。
* **`@mgr_policy(...)`**：附着于 `package` 或 `keel.mod` 架构策略中（例如 `@mgr_policy(lifetime: GlobalCache > ConnSession > ReqArena, isolate_tenant: true)`）。编译器阶段六在 TIR 上为每个受管引用打上静态角色标签集 `RoleSet`，沿字段赋值 `a.f = b`、容器写入与函数返回值求传递闭包。一旦检测到高存活等级角色持有低存活等级角色的 `may-hold` 边（如 `GlobalCache` 持有 `ReqArena` 引用），立即阻断编译，输出完整赋值路径并提示使用 `cache_mgr.copy_from(req_obj)`。

### 3.2 副作用、挂起极性与实时路径组：`@pure`、`@no_alloc` 与 `@no_suspend`

三者正交组合，分别约束"可观察状态纯度"、"堆分配器零触碰"与"禁止挂起当前执行载体"（其中 `@pure` 隐含 `@no_suspend`），其精确判定矩阵如下：

| 函数内部行为 | 普通 fn | @pure fn | @no_alloc fn | @pure @no_alloc fn |
| :---- | :---- | :---- | :---- | :---- |
| 局部变量 `let mut` 与循环控制流、`FixedVec` 栈操作 | 允许 | **允许**（局部可变不影响外部观测纯度） | **允许** | **允许** |
| 构造长 `String` / `Bytes` 或使用 `String + String` / `+=`（可能分配） | 允许 | **允许**（结果深层不可变，但配额 `trap` 记入 `.bmeta`） | **编译报错** | **编译报错** |
| 调用 `new T`、`Vec.push` 或触发 `dyn` 堆装箱 | 允许 | 仅限函数内部不逃逸临时容器（若无外部可观察状态泄漏） | **编译报错** | **编译报错** |
| 修改 `mut` 传入参数 | 允许 | 仅允许修改局部值副本或遵循无外部副作用的确定性值变换 | **允许（原位修改栈或已有切片不分配新堆内存）** | 仅允许纯计算值输出 |
| 读取 `context.clock` / `rng` / `io` / `deadline` / `trace` / `Key[T]` | 允许 | **编译报错**（破坏确定性纯度） | **允许（如读取单调钟或向预分配缓冲写套接字）** | **编译报错** |
| 调用未标注对应契约的 `dyn Trait` 方法或 `extern "C"` 函数 | 允许 | **编译报错**（除非 Trait 方法自身声明 `@pure`） | **编译报错（除非声明 @no_alloc）** | **编译报错** |

**`@no_suspend`**（禁止挂起效果门禁，关联 [Issue #6](https://github.com/jihuayu/keel/issues/6) 与 [Issue #15](https://github.com/jihuayu/keel/issues/15)）：Kovar 采用**真正无染色的默认可挂起并发**——普通函数、Trait 方法与闭包默认允许挂起，无需满屏标注 `@may_suspend`；而对于持锁临界区、C FFI 回调、`@pure` 函数（`@pure` 自动蕴含 `@no_suspend`）、`ErrorManager.decide` 及实时路径，必须显式标注 **`@no_suspend`**，由编译器静态验证其调用闭包内绝不触碰任何挂起操作。编译器沿调用图推导的 `may_suspend: bool` 写入 `.sema.json` 遥测摘要（供栈检查消除、LSP 提示与 AI 内省使用，不污染跨包 `.bmeta` Early Cutoff）。

**`@effects_of(f)`（v1.0 新增：头部高阶效应多态，解决效应多态爆炸）**：高阶组合子（如 `slice.map`、`iter.filter`、`db.in_tx`）自身并不引入额外副作用，其纯度、零分配与非挂起属性完全取决于传入闭包 `f`。Kovar 不引入晦涩的效应行多态（Row Polymorphism）类型变量，而是提供零心智负担的头部内建注解 **`@effects_of(f)`**（或 `@effects_of(f, g)` 表示并集）：
```keel
@effects_of(f)
pub fn map[T, U](xs: []T, out: []mut U, f: fn(T) -> U) -> void { ... }
```
调用点传入 `@pure @no_alloc` 闭包时，该次调用自动继承 `@pure @no_alloc` 与 `@no_suspend`，使 `@no_alloc` / `@pure` 热路径可以直接复用标准库全部高阶组合子与事务封装器，同时仅依赖函数头部签名即可静态核验，完美维持 `.bmeta` 隔离与 AI 局部自足性。
**关键边界说明**：正常协程栈帧在函数入口压栈（或有栈协程初始栈空间内的常规调用）不属于 `@no_alloc` 禁止的堆分配；但为了保证硬实时与信号/清理热路径的可预测性，开启严格模式 `lint.restriction.strict_no_stack_grow` 时，编译器会进一步校验 `@no_alloc` 调用图无非受控递归，确保不会在热路径触发分段栈/虚拟栈动态扩容。

### 3.3 条件编译、门禁与测试发现

* **`@cfg` 与 `if build_cfg.xxx` 的严格职责切分**：
  在传统 C `#ifdef` 或 Rust `#[cfg(...)]` 中，未激活的特性分支完全跳过类型检查，导致开启某特性标志时经常大面积编译失败。因此 Kovar 规定：**凡跨平台通用的业务开关（如 `enable_metrics`、`max_batch`）一律使用 `if build_cfg.enable_metrics { ... }` 普通条件语句**，两侧代码均接受完整的名称解析与类型检查，在后端常量折叠时零开销裁剪死分支；**`@cfg(...)` 仅限用于绑定不同操作系统/CPU 架构下符号本身不存在的底层声明**（例如 `@cfg(target_os: "linux") fn setup_io_uring(...)` 与 `@cfg(target_os: "macos") fn setup_kqueue(...)`），且各平台同名导出模块由 CI 统一核验公共 `.bmeta` 签名完全一致。
* **`@test`、`@fuzz`、`@bench`**　测试宿主从普通命名 `fn` 上的注解发现用例。签名可显式返回 `Result` 并接受宿主支持的注入参数。迁移保留展示名和发现 ID。测试隔离、超时和仿真由宿主配置，签名示例见[语言规范附录 A.8](keel_v0.1_language_spec.md#a8-测试模糊测试基准与确定性仿真keel-test)。
* **`@doctest`**　配置文档示例，例如 `@doctest(compile_fail: "E0302")`。生产构建识别这些来源，跳过测试专用的体检查、编译期执行与代码生成。

## 4. 编译器提示、内存布局与 FFI 注解（Tier 1）生效原理与后端映射

本节详细阐述"编译器需要的提示注解"如何在不破坏语言安全语义的前提下，榨取底层硬件、CPU 分支预测器、缓存层次结构与 LLVM 优化管线的极限性能。

### 4.1 物理内存布局与缓存行对齐组：@repr(...) 与 @align(N)

参考 [Rust Reference: Type Layout](https://doc.rust-lang.org/reference/type-layout.html) 经验并适配 Kovar 的受管对象模型，`@repr` 支持五种精确布局模式：

1. **默认布局（`@repr(.keel)`，省略时的默认值）**：
   * 编译器按字段对齐字节数降序自动重排字段顺序（例如将 `struct { a: u8, b: u64, c: u8 }` 自动重排为 `{ b: u64, a: u8, c: u8 }`，结构体大小从 24 字节压缩至 16 字节！）。
   * 自动挖掘非零位模式（Niche Bits）：受管引用、`Handle[T]`、`bool`（有效值仅 0/1）与枚举判别式自动向外部 `Option[T]` 贡献空位编码，使 `sizeof(Option[Order]) == sizeof(Order) == 8`。
2. **C ABI 兼容布局（`@repr(.c)`）**：
   * 严格锁定源码声明字段顺序，按目标平台 C ABI 规则插入对齐填充字节（Padding），禁止字段重排。
   * **安全静态门禁**：若 `@repr(.c)` 结构体内部直接包含了布局未对 C 公开的默认 `.keel` 复合类型或带捕获闭包，编译器直接报错（除非该字段是通过明确宽度的句柄或同为 `@repr(.c)` 的类型表达），从源头杜绝跨语言 FFI 内存错位踩踏。
3. **紧凑无填充布局（`@repr(.packed)` 或 `@repr(.packed(N))`）**：
   * 用于二进制网络报文头或磁盘页头直接映射，强制将字段最大对齐降至 `1`（或 `N`），消除中间填充字节。
   * **防硬件未对齐 Trap 与防 LLVM UB 关键机制**：在 x86 SIMD 或严格对齐架构（部分 ARM/RISC-V 指令）下，对未对齐地址解引用指针会触发硬件异常，且在 LLVM IR 中向默认对齐指针传入未对齐地址属于立即引发错误优化的未定义行为（UB）。因此，**Kovar 编译器静态禁止对 `@repr(.packed)` 结构体的非字节对齐字段建立借用引用或可变传递**；直接字段读写（如 `let v = hdr.seq_num`）由后端自动降级发射带 `align 1` 标记的 `load` / `store` 指令，安全且零心智负担。
4. **单字段透明包装布局（`@repr(.transparent)`）**：
   * 仅允许附着在恰好包含**唯一一个非零大小字段**（允许附带零大小幻影类型标记）的普通 `struct` 上（如 `@repr(.transparent) pub struct TenantId { raw: u64 }`）。
   * 编译器保证 `TenantId` 在内存布局、对齐、空位编码及**函数调用寄存器传参 ABI** 上与底层 `u64` 100% 物理等价，实现强类型领域建模（Newtype Pattern）的绝对零运行期开销。
5. **显式枚举判别式宽度（`@repr(.u8 | .u16 | .u32 | .u64 | .i32 ...)`）**：
   * 作用于 `enum`，固定其底层 Tag 整数宽度与内存表示，支撑二进制协议状态码直接编解码。

### `@align(N)`：超对齐与多核伪共享（False Sharing）消除

* **语法校验**：`N` 必须为编译期正整数常量且为 2 的幂次（`1 <= N <= 4096`），且 `@align(N)` 只能提高类型的自然对齐而不能降低（降低对齐须显式使用 `@repr(.packed)`）。
* **分配器全链路贯通**：当结构体声明 `@align(64)`（典型现代 CPU L1 Cache Line 宽度）时，不仅栈帧分配按 `align 64` 对齐栈槽，而且在执行 `new AlignedShard { ... }` 或 `Vec[AlignedShard]` 扩容时，编译器向 `MemManager.alloc_raw(Layout { size: 64, align: 64 }, meta)` 精确传递 `align: 64`，确保堆上相邻分片同样严格独占独立缓存行！

```
// 多核分片指标累加器：通过 @align(64) 强制每核槽位独占 64 字节缓存行，彻底消除多核原子写缓存一致性风暴
@align(64)
struct CoreCounterShard {
    count: AtomicU64,
}
```

### 4.2 内联控制、冷热代码分离与分支预测提示：`@inline`、`@cold`、`@hot`、`@unlikely`

这一组 Tier 1B 提示直接作用于生产轨道的 LLVM / AOT 优化管线（参考 [LLVM Parameter & Function Attributes](https://llvm.org/docs/LangRef.html#parameter-attributes) 与 [GCC Common Function Attributes](https://gcc.gnu.org/onlinedocs/gcc/Common-Function-Attributes.html)）：

1. **`@inline(.hint | .always | .never)`**：
   * `.hint`（简写 `@inline`）：提高编译期内联代价模型（Inline Cost Threshold）权重，并触发编译器将该公开函数的规范化 TIR 体导出至包产物供下游包跨模块内联（即使未开启全局 LTO）。
   * `.always`：映射为 LLVM `alwaysinline` 属性（若函数存在直接/间接递归导致物理不可无限内联，编译器在阶段六检测环路并给出明确编译错误而非死循环）。
   * `.never`：映射为 LLVM `noinline` 属性。在服务端工程中有两大核心实战价值：（a）阻止体积庞大的慢速错误处理/格式化逻辑内联膨胀热路径函数体，保护 CPU L1 指令缓存（I-Cache）；（b）在 `std.debug` / `FlightRecorder` 采样点保留稳定、不被优化抹除的栈帧边界。
2. **`@cold` 与 `@hot`**：
   * 附着于函数。标记 `@cold` 的函数在 LLVM IR 中发射 `cold` 属性并分配至目标文件 `.text.unlikely` 冷节区（链接器将全程序冷函数集中排布在远端内存页，热代码紧凑相邻，大幅减少 ITLB Miss！）。
   * **调用点联动效应**：在调用了 `@cold` 函数的上层热函数中，编译器自动将通往该调用点的条件分支判定为低概率路径，引导寄存器分配器采用 Shrink-Wrapping（不在热函数入口提前压栈保存仅有冷分支才用到的被调者保存寄存器！）。编译器同时对所有触发 `trap` 与构造复杂诊断错误的运行时辅助函数自动隐式附加 `@cold`。
3. **`@likely` 与 `@unlikely`（分支概率权重提示）**：
   * 包裹 `if` 条件或 `match` 守卫中的布尔表达式，例如 `if @unlikely(err_flag != 0) { ... }`，后端降级为 `llvm.expect.i1` 内建调用与 `!prof !{"branch_weights", i32 1, i32 2000}` 元数据，指导后端将热分支排布为顺序直落指令流（Fall-through Path），减少流水线分支预测失败冲刷。

### 4.3 可验证尾调用契约 `@must_tail`

1. **`@must_tail`（硬契约而非软提示！）**：
   * **为什么必须作为受检契约**：在编写解释器指令分发循环（Threaded Interpreter）、有限状态机协议解析器或深度递归图遍历时，特别是在池化有栈协程初始栈较小的环境下，若尾调用因疏忽未能优化（退化为压栈普通调用），运行期必然导致栈溢出 `trap`。
   * **编译器静态核查四要素**：当 `@must_tail` 单独写在 `return next_handler(state, op)` 前时，阶段六强制验证：（a）调用结果未经任何后续转换直接返回；（b）**当前词法作用域链上不存在任何尚未执行的块级 `defer` 语句、栈守卫 `Owner Guard`（如局部 `ArenaMgr`）或待释放的锁守卫 `MutexGuard`**（因为它们需要在调用返回后执行栈清理代码，物理阻断栈帧覆盖复用！）；（c）被调函数未借用当前即将销毁栈帧上的局部变量地址；（d）调用约定与返回布局匹配。验证通过则发射 LLVM `musttail call` 指令保证 `O(1)` 栈空间；任一条不满足立即报编译期错误并指明阻断尾调用的具体局部变量或 `defer` 行号。

`@unroll`、`@simd`、`@prefetch` 和 `@multiversion` 已从核心暂缓。Stage-1 对这些暂缓的内建拼写报告 `E0800`，无对应核心优化生效契约。

### 4.4 MVS 访问契约到 LLVM IR 别名属性的防 UB 精确发射规则

主规范第 7.3 节特别警示："LLVM 属性的准确含义以官方语义为准，不能由 MVS 标签直接推出"。Kovar 后端严格按以下真值表将参数契约与类型标志组合降级为 [LLVM 参数属性](https://llvm.org/docs/LangRef.html#parameter-attributes)，既充分释放优化潜力，又彻底杜绝误编译（Miscompilation UB）：

| Kovar 源码参数形式 | 类型性质前提 | 发射的 LLVM IR 指针属性（当 ABI 采用地址传递时） | 安全性证明与边界说明 |
| :---- | :---- | :---- | :---- |
| **`x: T`（默认只读借用）** | 经语义与效应分析证明 `T` 不含内部可变原语（`!CONTAINS_INTERIOR_MUT`）且无逃逸写别名 | `readonly nocapture noundef nonnull align(A)` | 仅在后端证明调用期间不存在通过任何别名的写入时方可发射 `readonly`（LLVM 属性按 LLVM 自身语义证明，而非仅凭源码 MVS 标签直接推出） |
| **`x: T`（默认只读借用）** | `T` 内部含 `Mutex` / `Atomic*` 等内部可变同步原语 | `nocapture noundef nonnull align(A)`（**严禁发射 `readonly`！**） | 即使源码签名为只读借用，底层同步原语仍会通过合法并发协议修改内部锁字或原子计数；若误标 `readonly` 将导致 LLVM 错误删掉锁状态读取 |
| **`mut x: T`（独占可变借用）** | 经语义检查证明无重叠别名 | `noalias nocapture noundef nonnull align(A)` | 仅在后端证明独占写无重叠别名时发射 `noalias`，解锁死存储消除（DSE）与寄存器驻留 |
| `@no_alloc @pure fn` | 已通过阶段六静态零分配与纯度验证 | 函数级 `memory(argmem: read)`（或纯标量参数时 `memory(none)`）+ `nosync nounwind willreturn`（若确认无 `trap`/死循环） | 允许编译器对重复纯函数调用执行公共子表达式消除（CSE）与死调用删除 |

<a id="45-原生-c-ffi-与有栈协程安全交互注解extern-与-export"></a>

### 4.5 C ABI 与符号导出

[文法规范 §3.3](keel_v0.1_grammar.md#33-顶层类型trait实现与函数声明)定义 `extern "C" fn` 声明和定义的 ABI 拼写。C 回调类型同样使用 `extern "C" fn(...)`。目标语法接受小写 `"c"` 为短期告警别名。本分支 Stage-1 的 ABI 解析当前使用小写。旧草案的 `@extern(abi: .c)` 及其 `fast_leaf`、`max_stack`、`blocking` 参数属于历史设计。

```keel
extern "C" fn compress_bound(size: usize) -> usize

@export(symbol: "increment")
pub extern "C" fn increment(value: u32) -> u32 {
    return value + 1
}
```

外部 C 函数可能需要原生系统栈，阻塞调用需要受控的线程卸载。包含外部调用的包须声明 `keel.mod` 的 `ffi` 权限。测试依赖未打桩的 C 调用时使用宿主进程隔离，确定性仿真拒绝未建模的外部调用。

`@export` 附着于 C ABI 定义并选择导出符号。普通 `pub` 只控制语言可见性。导出头文件生成器和 C 跳板生成器消费同一份校验后的符号表。见[构建规范 §5.3](keel_v0.1_build_spec.md#53-与-bmeta-公共摘要及极速-debug-原生轨道的增量协同)。

## 5. 诊断治理注解（Tier 2）与用户态 `comptime` 元注解协议（Tier 3）

### 5.1 诊断与重构门禁组：`@must_use`、`@deprecated`、`@allow` / `@deny` / `@forbid`

1. **`@must_use("reason")`**：
   * 可附着于类型（如 `LockGuard`、`HttpResponse`、`Transaction`）或纯计算函数。注意其与 `Result[T, E]` 的严格区分：**`Result[T, E]` 不可忽略属于语言级硬规则（无需写 `@must_use`，也绝对禁止用 `@allow` 压制）**；`@must_use` 则专门保护那些返回普通类型但忽略后极易代表逻辑漏写的 API（例如返回新不可变值的 `with_timeout(self, d: Duration) -> Config`）。
2. **`@deprecated(since: "0.3.0", note: "...", replace_with: "...")`**：
   * 附着于任意公开符号。当填写了 `replace_with` 候选符号时，`keel fix` 仅在编译器静态验证新旧目标的参数访问契约、错误联合与清理责任**行为等价**时，才将其标记为 `MachineApplicable` 自动生成替换补丁；若签名或语义有变，则仅作为人类/Agent 审阅提示输出。
3. **`@allow(rule, reason: "...")` 的强制审计机制**：
   * 仅作用于主规范第 10.2 节定义的可配置工程策略 lint（如 `lint.tail_latency.large_copy`）。**语法层强制要求提供非空字符串常量 `reason`**，缺失 `reason` 直接报编译错误；若项目根 `keel.mod` 或上层包已对某规则声明 `@forbid(lint.security.*)`，子模块内的任何 `@allow` 将被编译器拒绝并指出上游 `@forbid` 策略位置。

### 5.2 自定义注解定义协议（`@annotation`）、四道防火墙与 Spring AOP 替代范式

标准库（如 `@json`、`@validate`、`@post`、`@auth`、`@rate_limit`、`@error`）与第三方库定义新注解时，没有任何特殊黑魔法——只需在普通不可变纯值 `struct` 上附加内置元注解 `@annotation(...)`：

```keel
package std.encoding.json

import std.meta.AnnotTarget

// 用普通纯值 struct 定义强类型注解 Schema！
@annotation(targets: [.struct, .enum, .field, .variant])
pub struct json {
    pub rename: Option[String] = None,
    pub omit_none: bool = true,
    pub flatten: bool = false,
    pub string_num: bool = false,
}
```

为防止自定义注解重蹈过程宏或 Java Spring AOP "拖慢编译、破坏 IDE、报错天书、隐式改写控制流、暗藏后门"的覆辙，Kovar 编译器对所有 Tier 3 注解与 `comptime` 派生器强制执行**四道防火墙**：

1. **禁止篡改词法、宿主签名与函数体（显式拒绝 Spring 式隐式切面织入）**：注解与 `comptime` 只能**读取公开声明元数据（`std.meta.fields` 仅限 `pub` 字段与显式 `comptime T`）**并新增 Trait 实现或**外层路由/包装器函数**，绝对无权原地篡改原结构体的已有字段、改写函数体已有语句，也绝不提供基于包路径/通配符的隐式 Pointcut 切面或运行期 CGLIB/动态代理——人类和 AI 在源码里看到的控制流永远是 100% 真实的物理真相。
   * **Spring AOP 在 Kovar 中的三层透明替代范式**（详见 [v1.0 最终架构规范 §5](design/v1-modal-kernel.md)）：
     1. **环境/追踪/超时/预算**：使用内置模态 `with (trace: ..., deadline: ..., budget: ...)` 作用域注入；
     2. **路由/鉴权/限流元数据**：使用 Tier 3 `@annotation`（如 `@post("/orders")`、`@auth(.admin)`、`@rate_limit(qps: 500)`）标注端点函数，由框架 `comptime` 路由器读取注解并生成**外层包装调用链**（业务函数本身保持 100% 纯净可直调单测）；
     3. **事务/缓存/重试/审计边界**：使用带 `@effects_of` 的**显式高阶组合子**（如 `try db.in_tx(|mut tx| ...)`、`try cache.get_or_load(key, || ...)`），告别 `@Transactional` 自调用失效、异常回滚暗坑与 AI 不可见控制流。
2. **禁止特权提升**：派生代码不允许自动发射 `unsafe` 块、不允许伪造授予 `@pure` / `@no_alloc` / `@no_suspend` 内建验证结果，所有生成代码必须老老实实重新走完阶段六 HIR/TIR 检查。
3. **沙箱与配额预算**：阶段三与阶段五的 `comptime` 求值运行在完全无网络、无宿主流文件系统、无真实时钟与随机源的隔离编译期 VM 中，且受单次求值指令步数上限（如默认 `10_000_000` 步）与内存上限保护，死循环派生直接报超时诊断而不会卡死 IDE 语言服务。
4. **全链路 `Provenance` 溯源**：当派生出的解码代码因某字段未实现 `Json` Trait 而在阶段六报错时，编译器通过 `ProvenanceChain` 自动将主错误位置锚定回用户源码中该结构体字段声明行，并在附注（Note）中展示展开后的派生代码片段。

## 6. Kovar v0.1 标准注解全集速查字典与综合实战剖析

### 6.1 标准注解全集与双轨原生后端/缓存行为总表

| 注解名称 | 层级 | 允许附着目标 | 前端 / TIR 静态检查动作 | 极速 Debug 原生轨道行为 | 生产 AOT / LLVM 映射 | .bmeta 影响 |
| :---- | :---- | :---- | :---- | :---- | :---- | :---- |
| **`@value`**（已移除） | T0 | `struct, enum`（历史） | 方案 A 已移除 `@value`：所有 `struct`/`enum` 默认纯值，纯数据性质由字段自动推导 | — | — | — |
| **`@unique`** | T0 | `struct, enum` | 标记独占资源/守卫；静态强制显式 `move` 转移，禁止隐式复制 | 栈/寄存器传递，跟踪初始化与移动状态 | 遵循目标 PCS 值传递，零额外标签 | 写入独占资源契约 |
| **`@view`** | T0 | `struct` | 允许含 `[]T`；静态封死 `new` 堆化、非视图聚合存储、返回与任务逃逸（`E0712`） | 栈帧分配，追踪借用源 | 纯栈寄存器/切片对表示，零堆分配 | 写入栈专用借用契约 |
| **`@borrow`**（目标契约） | T0 | 函数 | 声明裸切片返回值的来源，不放行 `@view` 返回 | 当前 Stage-1 未实现 | — | — |
| **`@pure`** | T0 | `fn, 函数类型` | 禁读外部 `context` 槽位与可变全局状态；蕴含 `@no_suspend` 并校验被调纯度闭包 | 记录纯度摘要 | 满足零分配时发射 `memory(argmem: read)` | 写入公共效果摘要 |
| **`@no_alloc`** | T0 | `fn, 函数类型` | 沿调用图静态拦截 `new`、动态扩容、长串分配与装箱 | 运行期零分配核验 | 消除分配器慢路径分支 | 写入公共效果摘要 |
| **`@no_suspend`** | T0 | `trait 方法, fn, 函数类型` | 静态禁止挂起/阻塞当前执行载体；拦截临界区/C 回调/`@pure`/`ErrorManager.decide` 内调用可挂起路径 | 与 Release 保持一致的非挂起检查 | 可消除冗余栈检查元数据 | 写入显式 `@no_suspend` 契约（体推导 `may_suspend` 写入独立 `.sema.json`） |
| **`@effects_of`** | T0 | `fn`（高阶组合子） | v1.0 新增：将本函数的 `@pure`/`@no_alloc`/`@no_suspend` 效果绑定为参数闭包的效果并集，消除行多态语法爆炸 | 静态按调用实参闭包校验 | 零运行期开销 | 写入头部契约摘要 |
| **`@derive`** | T0 | `struct, enum` | 触发结构化派生（如 `@derive(Json, Eq, Debug)`；v1.0 已移除假 `@derive(copy_from)`，跨孤岛深拷统一走显式 `Evacuable` / `evacuate`） | 编译期展开并执行完整 HIR/TIR 校验 | 单态化内联或特化 CAS 复用 | 派生的公开 Trait 实现进入 `.bmeta` |
| **`@mgr_accepts`** | T0 | `MemManager struct` | 生成编译期 `accepts[T]()` 类型白名单校验 | 无额外运行期开销 | 编译期静态消除 | 写入管理器准入契约 |
| **`@mgr_policy`** | T0 | `package, keel.mod` | 在 TIR 对象持有图上拦截违规跨 `MemManager` 引用边 | 无运行期开销 | 编译期静态消除 | 纳入包检查缓存键 |
| **`@context_value`**（已移除） | — | — | 类别 B 已移除 `@context_value`，自定义上下文扩展统一使用强类型 `Key[T]`（见 [主语言规范 §5.1](keel_v0.1_language_spec.md)） | — | — | — |
| **`@cfg`** | T0 | 模块, 顶层声明 | 按目标 `os`/`arch`/`abi` 静态裁剪平台专属底层绑定 | 仅装载已激活目标分支 | 仅编译目标平台激活声明 | 按目标配置隔离缓存 |
| **`@preview`** | T0 | 任意声明, 模块 | 核查调用方 `keel.mod` 是否显式启用对应实验特性标识 | 无运行期差异 | 无运行期差异 | 写入预览依赖集合 |
| **`@test` / `@fuzz` / `@bench`** | T0 | 普通 `fn` | 发现与签名检查，支持参数注入和显式 `Result` | 注入测试域及参数 | 按需构建测试产物 | 保存展示名与发现 ID |
| **`@doctest`** | T0 | 文档示例 | 校验预期状态或诊断 | 按文档测试配置执行 | 按需构建测试产物 | 生产构建跳过测试专用编译 |
| **`@repr`** | T1A | `struct, enum` | 校验 `.c` / `.packed` / `.transparent` / 整数 Tag 约束；封禁 `packed` 字段取引用 | 严格采用同一字节偏移 | 锁定字段顺序、align 1 访问或透明传参 | 写入精确 ABI 布局 |
| **`@align(N)`** | T1A | `struct, fn, 静态常量` | 校验 `N` 为 2 的幂且不小于自然对齐；同步传入 `MemManager` `Layout` | 按 N 字节对齐栈与堆槽 | 发射 align N 类型/栈/全局对齐指令 | 写入类型对齐契约 |
| **`@export`** | T1A | `extern "C" fn` 定义 | 校验 C 兼容签名和导出符号 | 通过 C 边界调用 | 发射导出符号 | 写入符号表 |
| **`@inline`** | T1B | `fn` | 校验 `.always` 无递归死环；`.always`/`.hint` 导出函数体 TIR | 忽略（或仅内联微函数） | 映射 alwaysinline / inlinehint / noinline | 仅更新跨包内联体指纹 |
| **`@cold` / `@hot`** | T1B | `fn` | 无语义副作用检查 | 忽略 | 发射 cold/hot 属性、放入 .text.unlikely、优化寄存器保存 | 不影响 .bmeta |
| **`@likely` / `@unlikely`** | T1B | 布尔表达式 | 校验布尔类型 | 忽略 | 发射 llvm.expect 与 \!prof 分支权重 | 不影响 .bmeta |
| **`@must_tail`** | T1B\* | `return call(...)` | **硬校验**：尾位置、无待执行 `defer`/栈守卫清理、无借用局部栈帧、ABI 兼容 | 与 Release 同源执行尾调用校验并复用当前原生栈帧 | 发射 `musttail call` 保证零栈增长 | 不影响外部签名 |
| **`@unroll` / `@simd` / `@prefetch`**（暂缓） | — | — | 核心未实现（`E0800`） | — | — | — |
| **`@multiversion`**（后 v1.0 延后） | T1B | `@pure fn` | 已从 v1.0 核心精简延后，按需由库作者显式分派或后续版本引入 | — | — | — |
| **`@must_use`** | T2 | `struct, enum, fn` | 针对非 `Result` 普通返回值的可配置诊断提醒（区别于 `Result[T, E]` 不可压制的语言硬规则） | 无运行期开销 | 无运行期开销 | 写入公共诊断契约 |
| **`@deprecated`** | T2 | 任意公开声明 | 发射弃用警告；验证等价性后驱动 `keel fix` 补丁 | 无运行期开销 | 无运行期开销 | 写入 .bmeta 与 .bdoc |
| **`@allow` / `@deny` / `@forbid`** | T2 | 模块, 声明, 块 | 强制核查 `@allow` 附带非空 `reason`；禁止突破上游 `@forbid` 或压制语言硬错误 | 无运行期开销 | 无运行期开销 | `@forbid 可作用于包树` |
| **`@annotation`** | T3 | `struct` | 验证注解结构体自身纯数据字段合法性并注册目标掩码 | 默认零运行期内存占用 | 默认零二进制体积（除非 `retain_runtime: true`） | 写入注解定义元数据 |
| **`@additive`** | T3 | `build.keel / keel.mod 包选项` | `keel check --publish` 静态验证布尔开关开启前后不删改既有公开签名与类型布局，允许菱形依赖幂等并集合并（[Issue #23](https://github.com/jihuayu/keel/issues/23)） | 构建图决议期合并求值 | 经 `build_cfg` 常量折叠裁剪 | 写入包配置契约摘要 |

### 6.2 综合实战剖析：多类注解在同一高性能网络解析模块中的协同

以下完整示例展示 Tier 0（`@view`、`@pure`、`@no_alloc`）、Tier 1A（`@repr`、`@align`）、Tier 1B（`@inline`、`@cold`、`@unlikely`、`@must_tail`）与 Tier 2/3（`@must_use`、`@allow`、`@error`）如何在真实系统底层代码中各司其职：

```keel
@mgr_policy(lifetime: ConnPool > FrameScratch)
package infra.wire

import std.err.error

// [Tier 1A] 紧凑二进制报文头：普通 struct 默认纯值语义；消除填充对齐，编译器自动将字段读取降级为 align 1
@repr(.packed)
pub struct WireFrameHdr {
    pub magic: u32,
    pub version: u8,
    pub flags: u8,
    pub payload_len: u32,
}

// [Tier 0] 零拷贝栈专用视图：携带底层读缓冲区切片，编译器静态禁止被 new 到堆或跨脱离协程逃逸
@view
struct BorrowedFrame {
    pub hdr: WireFrameHdr,
    pub payload: []u8,
    pub crc_ok: bool,
}

// [Tier 3] 编译期结构化错误派生：零运行期反射，自动生成 Display 实现
pub enum WireErr: Display {
    @error("invalid wire magic: {got:#x}")
    BadMagic(got: u32),
    @error("payload length {len} exceeds max frame limit {max}")
    Oversized(len: u32, max: u32),
    @error("crc32c mismatch")
    BadChecksum,
}

// C ABI 导入。纯度与分配契约须由外部实现满足。
@pure
@no_alloc
extern "C" fn keel_crc32c_hw(seed: u32, ptr: *u8, len: usize) -> u32

// [Tier 1B] 慢速错误诊断构造拆出独立冷函数：标记 @cold + @inline(.never) 放入 .text.unlikely，保护热解析函数 I-Cache
@cold
@inline(.never)
@pure
fn report_bad_magic(raw_magic: u32) -> WireErr {
    return WireErr.BadMagic(got: raw_magic)
}

// [Tier 0 + Tier 1B + Tier 2] 核心零分配热路径解析器
@pure
@no_alloc
@inline(.always)
@must_use("use the parsed payload length before advancing the buffer")
pub fn parse_next_frame(buf: []u8, expected_crc: u32, max_len: u32) -> Result[Option[usize], WireErr] {
    if buf.len < 10 { return Ok(None) }

    let hdr = WireFrameHdr.read_unaligned(buf[0..10])
    // [Tier 1B] 异常分支标注 @unlikely，引导 LLVM 将正常解析排布为顺序直落指令流
    if @unlikely(hdr.magic != 0x4B45_454C) {
        return Err(report_bad_magic(hdr.magic))
    }
    if @unlikely(hdr.payload_len > max_len) {
        return Err(WireErr.Oversized(len: hdr.payload_len, max: max_len))
    }

    let total = 10 + usize.from(hdr.payload_len)
    if buf.len < total { return Ok(None) }

    let body = buf[10..total]
    let actual_crc = unsafe { keel_crc32c_hw(0, body.as_ptr(), body.len) }
    if @unlikely(actual_crc != expected_crc) {
        return Err(WireErr.BadChecksum)
    }

    let frame = BorrowedFrame { hdr: hdr, payload: body, crc_ok: true }
    return Ok(Some(frame.payload.len))
}

// [Tier 1B 硬契约] 状态机尾调用分发：编译器静态验证当前作用域无待执行 defer 或栈守卫清理，强制发射 musttail 保证 O(1) 栈深
fn dispatch_step(mut conn: ConnState, step: StepKind) -> Result[void, IoErr] {
    match step {
        .ReadHeader => {
            let next = try conn.poll_header()
            @must_tail
            return dispatch_step(mut conn, next)
        },
        .Done => return Ok(()),
    }
}
```

### 6.3 面向 AI Agent 的语义内省协议（`keel inspect`）

为了让 AI Coding Agent 无需猜测某个函数背后的隐式注解约束与性能特征，keel inspect symbol \<fqn\> --format=json 直接从 .bmeta 导出结构化注解契约摘要：

* **已验证硬契约字段（`verified_contracts`）**：明确列出 `is_value_type`、`is_stack_view`、`purity: "pure"`、`alloc: "no_alloc"`、`must_use_reason`、`required_capabilities: ["ffi"]`、`abi_layout: { size: 10, align: 1, repr: "packed" }`。
* **优化与调用提示字段（`compiler_hints`）**：列出 `inline: "always"`、`hotness: "cold"`、`tail_call_guaranteed: true`，供 Agent 在重构性能敏感代码时维持原有的尾调用不变量与零分配红线。
* **协议信封与版本化（Inspect Envelope & Versioning）**：所有 `keel inspect --format=json` 输出统一封装在带版本信封中，包含 `schema_major`、`schema_minor`、`kind`（命令或载荷类型）、`snapshot_id`（关联 [查询规范 §1](keel_v0.1_compiler_query_spec.md#1-%E5%BF%AB%E7%85%A7%E4%B8%8E%E6%9F%A5%E8%AF%A2%E8%BA%AB%E4%BB%BDsnapshot--query-identity)）及 `payload`；当命令读取先前的已构建产物而非当前实时源码快照时，信封同时携带 `artifact_id` 以明确区分请求的快照与实际被检产物。向后兼容的字段扩充递增 `schema_minor`，语义变更或必填字段破坏性调整必须升级 `schema_major`。

## 7. 参考规范与编译器工程文献

* [LLVM Language Reference: Parameter and Function Attributes](https://llvm.org/docs/LangRef.html#parameter-attributes)：`noalias`、`readonly`、`nocapture`、`alwaysinline`、`cold`、`musttail` 与 `memory(...)` 精确优化语义规范。
* [Attributes in Clang](https://clang.llvm.org/docs/AttributeReference.html) 与 [GCC Common Function Attributes](https://gcc.gnu.org/onlinedocs/gcc/Common-Function-Attributes.html)：系统编程语言函数冷热节区分离、向量化循环提示与目标特性多版本派发参考。
* [The Rust Reference: Type Layout](https://doc.rust-lang.org/reference/type-layout.html) 与 [Diagnostic Attributes](https://doc.rust-lang.org/reference/attributes/diagnostics.html)：`repr(C)`、`repr(packed)` 未对齐引用安全约束、`repr(transparent)` 空位编码及分层诊断控制参考。
* [Go Compiler Directives (`cmd/compile`)](https://pkg.go.dev/cmd/compile)：有栈协程运行时与内联、栈分裂及 FFI 切换指令的工程边界对照。
* [Swift ABI: Type Metadata](https://github.com/swiftlang/swift/blob/main/docs/ABI/TypeMetadata.rst) 与 [Rust Compiler Development Guide: Incremental Compilation](https://rustc-dev-guide.rust-lang.org/queries/incremental-compilation-in-detail.html)：共享泛型类型元数据表示与多粒度指纹 Early Cutoff 增量编译设计参考。
