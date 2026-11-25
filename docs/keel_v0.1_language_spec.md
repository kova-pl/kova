# Keel 语言架构与工程设计规范（v0.1 草案）

代号释义：Keel（龙骨）取船体底部承重龙骨之意，面向高并发、多租户服务端应用与云基础设施。设计目标是可检查的安全语义、高效开发、可控资源成本与较低尾延迟；这些目标需要以明确的语言规则、运行时协议及基准验证。
本次修订：2026-11-25。已确定方向包括全局 Manager、受管理的 Request 对象，以及面向 AI coding 的整门语言设计；本次同时审阅新增的构建、文档、检查器与测试体系。宿主编译器采用现代 C++（规划自举），取消独立运行期 Program VM，统一采用极速 Debug 原生编译轨道与 Release AOT 优化轨道（仅保留极简编译期 comptime 求值器）；候选 API、实现策略和待决语义明确标注，示例不代表语法与 ABI 已冻结。

## 1. 核心定位与跨语言坐标系

### 1.1 面向后端开发的目标与取舍

Keel 希望同时改善开发反馈速度、安全约束与资源可控性。下表用于比较设计关注点，不是性能排名；具体表现取决于实现、版本、库与工作负载。Keel 一栏描述目标，尚未代表已实现或已测量的结果。

| 维度 | Go | Rust | 现代 C++ | Zig | Java | Keel（目标象限） |
| :---- | :---- | :---- | :---- | :---- | :---- | :---- |
| 内存与并发安全 | 运行时内存安全；共享可变状态仍需同步 | 所有权、借用检查与受控不安全边界 | 资源管理惯例、库与动态检查共同约束 | 显式资源管理与运行时安全检查 | 运行时内存安全；并发访问仍需同步 | MVS、对象有效性与资源协议共同检查 |
| 抽象与元编程 | 接口、泛型与外部代码生成 | Trait、ADT 与过程宏 | 模板、Concepts 与反射演进 | comptime 与显式类型元编程 | 接口、泛型与运行时工具 | Trait、受控 comptime 与可查询契约 |
| 并发模型 | Goroutine；任务生命周期由应用组织 | async 生态与所有权规则组合 | 协程与并发库共同提供运行模型 | 显式 I/O 与调度接口 | 线程、虚拟线程与并发库 | 有栈协程、结构化任务与明确取消协议 |
| 尾延迟关注点 | GC、分配、调度与阻塞路径 | 释放成本、分配、锁与调度 | 分配、释放、异常与同步路径 | 分配器、I/O 与资源释放策略 | GC、JIT、调度与阻塞路径 | 管理器预算、回收积压、取消与清理成本 |
| 构建与产物策略 | 包编译与构建缓存 | 单态化、优化及增量缓存 | 头文件/模块、模板与链接 | 编译期求值、后端与增量构建 | 字节码构建与运行时编译 | 共享泛型、语义依赖图与有界 CAS |

### 1.2 明确的设计非目标（Non-Goals）

1. 不以裸机内核与微控制器（MCU）为首要目标：Keel 默认提供任务调度、I/O、资源清理与对象管理运行时。运行时体积与常驻内存须在原型完成后测量，不预先承诺固定 KB 数值。
2. 不追求任意语法扩展：保留统一、可解析的语法，通过类型化注解与受控 comptime 支持派生。编译期执行同样需要输入依赖、资源预算与来源追踪，不能仅因取消外部宏系统就视为零成本。
3. 不以任意带环可变引用图的零成本静态证明为目标：优先使用受控借用、稳定句柄与标准库容器；不把通用跨结构体生命周期参数作为当前设计方向。嵌入借用、循环共享对象与句柄失效的具体规则仍需明确。

设计判断：服务端程序存在请求、连接、缓存和后台任务等多种存活范围，语言应帮助开发者表达它们之间的访问与保留关系。减少所有权推理负担是目标，但不能假设全部对象共享请求边界，也不能仅靠移除追踪式 GC 推出零抖动。

### 1.3 面向 AI coding 的整门语言设计

Keel 将 AI coding 视为主要开发方式之一。设计应让开发者与 Agent 能查询真实接口、组合标准能力、进行局部修改，并由检查器给出可定位、可修复的反馈。该目标贯穿语法、类型、借用、错误、效果、标准库、模块与执行模式；Manager 只是其中一个实例。
减少隐式语义分支、提供稳定公共契约、保留生成代码来源，并建立“查询—修改—检查—测试”的工具闭环。具体规范与验收指标见第 13 章。

## 2. 语法与前端词法规范

### 2.1 跨语言取舍准则

* **取自 Zig**：切片修饰符（`[]T` 只读切片、`[]mut T` 可变切片）、显式错误短路关键字 `try`、可选值惰性解包/早退关键字 `orelse`，以及统一的编译期关键字 `comptime`。
* **取自 Go 与 Mojo**：使用方括号 `[T]` 表达泛型参数与实例化，替代 C++ / Rust 的尖括号。
* 取自 Rust：顶层具名类型声明（struct / enum / trait）、带载荷的代数数据类型与穷尽 match、Option[T] 的 Some / None 思路、预导入代数类型 Option[T]（Some / None）与 Result[T, E]（Ok / Err，支持 OrderErr \| DbErr 结构化错误联合）、结构体展开更新（..base）及代码块末尾表达式。Keel 在此基础上通过统一的 @value 编译期注解定义深层不可变值语义，不把这些扩展写成 Rust 已有的声明语法。
* **取自 Java 的大一统编译期注解（@annotation，全小写蛇形命名）**：所有面向编译器的语义/布局修饰（@value、@pure、@no_alloc）、内存与生命周期策略（@mgr_policy）、条件编译与预览特性门禁（@cfg、@preview）、诊断与测试属性（@must_use、@deprecated、@allow、@test、@doctest）以及用户 comptime 派生注解（@json、@orm）统一收敛为一套小写蛇形 @name / @name(...) 语法，释放关键字空间，彻底摒弃 Rust 的 \#\[...\] / \#\!\[...\] 方括号属性与 Spring 式运行期动态代理魔法，并明确摒弃会破坏 LL(1) 前瞻性能的 E\!T 前缀错误联合语法。

### 2.2 核心文法示例

```
package order.service

import std.time.Duration
import infra.http.{HttpRequest, HttpResponse}

@value struct OrderItem: Json {
    sku: String,
    qty: u32,
    note: Option[String] = None,
}

@value enum PayStatus {
    Pending,
    Paid(tx_id: u64, at: i64),
    Failed(reason: String),
}

@pure fn with_extra_qty(item: OrderItem, delta: u32) OrderItem {
    return OrderItem { qty: item.qty + delta, ..item }
}

@pure fn summarize(item: OrderItem, status: PayStatus) String {
    let tag = match status {
        .Pending => "waiting",
        .Paid(tx_id, _) => "ok:" ++ tx_id.to_str(),
        .Failed(r) => r,
    }
    let memo = item.note orelse "none"
    return tag ++ "/" ++ memo
}
```

文法要求：以完整 EBNF、优先级表和正反例固定语法，检查泛型实例化与索引、模式与表达式等边界是否存在歧义。LL(1) 或其他解析策略需由实际文法验证，不把方括号泛型等单项选择直接等同于无回溯保证。当前示例用于讨论表达方式，字符串存储与分配失败规则仍需统一。
v0.1 源语言最小词法与控制流基线：采用类 Go 换行自动语句终结规则（行尾为标识符、字面量、`return`/`break`/`continue` 或右闭合符 `)`/`]`/`}` 时自动终结语句，禁止将下一行行首的 `[...]` 或 `(...)` 隐式拼接为跨行后缀；跨行链式调用统一以行尾 `.`、二元运算符或未闭合括号续行，并与唯一规范化 `keel fmt` 强绑定）；后缀方括号 callee[arg] 在语法层解析为统一后缀节点，在名称与类型解析阶段按左值身份无回溯消歧为泛型/comptime 实参实例化或容器索引；if ... else ...、match 与 { ... } 代码块支持末尾结果表达式（分支结果类型须一致或显式合流），布尔逻辑采用短路求值，任何通过块尾、return、break、continue 或 try 离开当前词法块的路径均按 LIFO 逆序执行该块已注册的 defer。

### 2.3 局部可读性与一致表达

同类操作采用一致的参数、返回值和错误形状；避免依赖远处隐式转换或开放式重载才能理解一个调用。可能改变状态、转移责任、保留对象或产生副作用的操作，应在语法或可查询契约中明确。
解析器与语言服务需支持未完成代码，尽量保留有效子树并抑制派生错误。格式化、符号查询、重命名与结构化诊断应共享同一份语法及语义模型。

## 3. 内存模型：全局 Manager、受管对象与可变值语义

### 3.1 统一 Manager 契约、栈守卫驱动生命周期与上下文继承

Keel 严格践行**“栈上皆局部值（let），堆上皆归 Manager（mgr）”**的统一内存铁律：语言不存在游离于 Manager 之外的裸堆指针或孤立堆所有权容器，也不再人为割裂“全局魔法 Manager”与“子 Manager”——**所有管理器均为实现标准 Manager Trait 的普通 struct**，且不引入冗余的 group 概念（不同生命周期批次直接由不同 Manager 实例表达）。

1. **正交可组合的 Manager Trait 家族**：所有管理器均为普通 struct，不引入冗余的 group 概念或孤立的 Supervisor 特例。管理器按需实现一个或多个正交的标准能力 Trait：（1）**MemManager（内存托管能力）**：类型化对象分配（支持 `@mgr_accepts(...)` 准入约束）、`destroy(mut self)`、`stats(self) MgrStats` 与 `@pure fn validate(...) bool`（默认恒返回 true，去虚化或已知具体类型时由编译器常量折叠消除至物理零开销；Arena/租期型 Manager 可按需重写以结合代际/Epoch 拦截悬垂访问；跨 Manager 复制能力由数据类型的 `CopyFrom` Trait 承担）；（2）**TaskManager（协程托管能力）**：池化有栈协程 spawn、并发配额背压（`Result[void, SpawnErr]`）、并发契约模式（.local 单核亲和、.isolated 跨核独立子池、.shared\_sync 同步共享）与优雅关停（原孤立的 Supervisor 直接统一为实现 TaskManager + ErrorManager 的标准 struct）。语言核心仅定义 TaskManager Trait 及其并发安全契约（.local / .isolated / .shared\_sync，供编译器据此执行对应的静态并发写检查）；具体默认并发模式属于标准库实现选择（如标准库默认 DefaultTaskMgr 采用 .isolated 跨核均衡，同时提供 .local 核亲和实现），第三方框架与用户代码均可自由实现 TaskManager Trait 并声明自身并发模式；（3）**ErrorManager（错误与故障接管能力）**：`on_err`（集中映射协程顶层冒泡的代数错误类型 ADT）与 `on_trap`（接管越界/除零/子池超配额等非预期故障，实现单任务熔断隔离或升级销毁 Worker）。一个 struct 既可只实现单一 Trait（如 ArenaMgr 仅实现 MemManager），也可同时实现多个 Trait（如 HttpMgr 同时实现 MemManager + TaskManager + ErrorManager，达成协程池、每请求专属 Arena 与错误/故障兜底的一体化托管）。通过 with (http\_mgr) { ... } 挂入 context 时，编译器静态展开绑定对应独立槽位（context.mem、context.task、context.err），.bmeta 仍按实际触碰的独立槽位记录精确依赖。上述核心标准 Trait（MemManager、TaskManager、ErrorManager 及跨 mgr 复制门控 CopyFrom）的 v0.1 候选精确签名见附录 A.9。
2. **“本体在堆、守卫在栈”与跨协程 move 移交**：Manager 的内存池与元数据驻留于堆上，创建时在当前协程栈帧返回不可复制的轻量栈守卫（Owner Guard），栈帧退出时自动触发 `destroy()`（`main` 栈帧持有的守卫自然覆盖进程全生命周期，请求函数栈帧持有的守卫自然覆盖单次请求）。若需提前初始化长连接 `conn_mgr` 并交给连接协程长期存活，在挂入 `with` 借用前直接将 8 字节栈守卫显式 `move` 入目标协程栈帧即可安全转移销毁责任（处于 with 活跃借用期内静态禁止 move）。每个协程的 context 必定持有有效的默认内存托管槽位 context.mem（运行域入口经 with (...) 装配域级根默认 mem / task / err 管理器，局部经 with (mem: sub\_mgr) 或 with (sub\_mgr) 派生切换当前默认分配目标，子 Manager 配额记入父级/域级预算账本）。运行域装配前由运行时受信任引导分配器按声明顺序构造根管理器及 io / clock / rng 基础设施，任一组件初始化失败则按逆序销毁已构造组件；进程或运行域正常退出时严格按‘停止接纳新任务 → 取消并排空 TaskManager 协程及在途 I/O → 刷写 trace → 销毁 io / clock / rng → 销毁根 MemManager’的逆序依赖收尾。main 返回未捕获业务错误或发生根级未恢复 trap 时，在完成运行域逆序收尾与诊断输出后映射为非零进程退出码；配合第 12.1 节禁止未受控模块级可变全局变量规则，模块顶层仅允许编译期 const / comptime 常量求值，不提供绕过 context 执行副作用的运行期包级 init() 初始化函数。

### 3.2 可变值语义与访问契约

3. **std.alloc 底层字节/页分配器与 std.mem 受管对象管理器两层正交架构（关联** [Issue \#29](https://github.com/jihuayu/keel/issues/29)**）**：上层 std.mem（MemManager）面向业务代码与 context.mem 提供安全受管对象生命周期、代际/借用守卫、多租户配额与 O(1) ArenaMgr.destroy()；底层 std.alloc（unsafe 边界，显式返回 Result[..., AllocErr]）专注原始字节分配（Allocator：alloc / try\_resize / realloc / free）与固定对齐页池管理（PageAllocator / 64KB 对齐 ChunkPool：提供 MADV\_FREE / MADV\_DONTNEED 懒回收与收尾超时 freeze\_chunk 页冻结隔离）。v0.1 默认生产字节分配器静态内嵌 mimalloc（利用一等隔离堆 mi\_heap\_t 映射 MemManager 实例，保持单二进制零外部动态库依赖），同时内置 SystemAllocator（兼容 ASan/TSan）、栈上零堆 FixedBufferAllocator（服务 @no_alloc）与确定性故障注入 FaultInjectAllocator（服务 keel test OOM 恢复验证）；std.alloc 不单独进入 ContextFrame，在运行域引导阶段注入根 MemManager 与协程池。
4. Keel 保留可变值语义（MVS）方向，当前草案以三种参数访问契约为基础；完整规则须覆盖别名、嵌套调用、回调和协程挂起。
   * 只读借用（fn read(u: User)）：沿用当前草案的默认参数方向，在借用有效期间限制会破坏该视图的写入或回收。按值还是按地址传递属于 ABI 决策，不以固定的“两机器字”阈值定义语言语义。
   * 独占可变借用（fn update(mut u: User)）：声明端与调用端标记 mut，检查器验证冲突访问不能同时发生。受管对象、容器元素与内部可变类型也须定义一致的访问或同步契约，不能通过全局 Manager 绕过别名约束。
   * 所有权转移（fn consume(move u: User)）：显式转移相应责任并使源绑定不可继续使用；转移值本身不会自动延长其可达存储的有效期。移动后重新初始化、析构与错误路径的规则需一并定义。
5. **双轨复合类型：@value struct 深层不可变值类型 vs. 普通可变 struct（与泛型 \[T\] 正交）**：
   * **@value struct / @value enum（传递性深层不可变值类型）**：用于表达 DTO、金额、主键、配置快照与编译期注解等纯数据值。编译器在声明处强制递归检查所有字段必须同为深层不可变值类型（基础标量、不可变 String / Bytes、定长值数组、其他 @value struct / @value enum）；静态禁止包含普通可变 struct、\[\]mut T、内部可变同步原语（锁、原子量、Channel）、动态生命周期受管句柄 Handle[T] 或局部借用切片 \[\]T。约束覆盖所有枚举载荷与泛型实例。String / Bytes 的内容不可变，底层存储须覆盖所有逻辑副本的使用期，保留、复制与释放也须支持承诺的并发范围；String / Bytes 采用**短串内联（SSO）+ 长串原子引用计数不可变切片（支持 O(1) 零拷贝切片）**的底层存储策略，内存生命周期独立于局部短命 req\_mgr（分配额度仍计入当前 context.budget），天然满足跨 mgr 与并发 Send + Share 不变量。首次分配计入创建点当前 context.budget，跨协程与跨 mgr 引用计数保留为 O(1) 零分配；若长生命周期缓存需解除大底层切片滞留或跨隔离运行域独立计费，可通过 copy\_from 在目标域重建紧凑副本并计入目标预算。实现可维护不改变值语义的内部元数据，但不能暴露可变别名，或在仍有有效副本时因 Request / Domain 回收而使存储失效。\`String\` 强制维持合法 UTF-8 编码不变量（\`Bytes\` 转 \`String\` 须经显式校验返回 \`Result[String, Utf8Err]\`；字节长度与 O(1) 切片落在 UTF-8 码点中间时确定性触发受控 \`trap\`；\`==\` 与 \`Hash\` 按精确 UTF-8 字节序列比较，不执行隐式 Unicode 规范化）。不含浮点的 \`@value\` 类型默认支持逐字段结构相等与哈希（\`Eq\` / \`Hash\`）；含 \`f32\`/\`f64\` 的 \`@value\` 类型默认不自动派生 \`Eq\` / \`Hash\` 作 \`Map\` 键（全序比较走 \`.total\_cmp\`）。递归不可变值类型（Frozen[T]）：由于内联平铺的 @value struct / @value enum 自身无法直接递归包含自身，也静态禁止嵌入普通可变受管 struct，针对编译器 AST、不可变表达式树与持久化配置树等递归不可变数据结构，标准库 std.core 提供内建不可变原子引用计数盒装类型 Frozen[T]（要求 T 满足 @value 约束）。Frozen[T] 采用 8 字节非空指针表示（Option[Frozen\[T]\] 享受全零空位压缩），底层存储与不可变 String / Bytes 共享同一套 ARC 与预算记账底座（首次创建计入当前 context.budget，跨 MemManager 与跨核传递为 O(1) 零拷贝引用计数保留且天然具备 Send + Share；长命池可通过 copy\_from 重建独立紧凑副本），被编译器正式纳入合法的 @value 叶子类型集合。
   * **优化与检查红利**：@value struct / @value enum 赋值与传参默认逻辑按值复制，源绑定保持有效，无需 move；ABI 可使用寄存器、复制或只读指针传递，结果须等价于独立逻辑值。满足完整值类型、存储及并发不变量的类型自动具备 Send + Share。检查器可省去不可变内容的独占写冲突分析，但绑定替换、底层存储有效性及 unsafe / FFI 边界仍须检查；类型性质和依赖进入公共语义摘要。
   * **展开更新** OrderItem { qty: next\_qty, ..item } 在语义上构造新值。只有证明将覆盖的具体槽位或缓冲区不再承载其他仍可观察的逻辑值或访问，并保持初始化、失败及清理语义，才能复用存储。旧绑定后续不再读取只是条件之一；外层槽位可复用不代表共享字符串缓冲区可修改。这些规则为 AOT 标量拆解与只读优化提供依据，不保证每个值的逻辑复制都无运行期开销。
   * **普通 struct / enum（可变状态与受管资源类型）**：用于承载可变业务状态、同步容器或 `Manager` 受管对象句柄 `Handle[T]`，默认禁止隐式深拷贝（结构体嵌入借用、切片携带来源及闭包捕获的细则仍按最小反例继续收敛）。未标 \`@value\` 的普通可变 \`struct\` 在跨函数语义上统一具备引用身份（\`let\` 纯栈构造仅作为不逃逸局部栈驻留优化，跨函数传参统一采用受管引用/地址 ABI，消除跨函数栈值与堆引用的语义分裂；默认不提供隐式结构 \`==\`，引用身份比较使用显式 \`ref\_eq(a, b)\`）。为防止多个受管引用指向同一堆对象时发生可变别名踩踏，受管对象槽位/块头维护轻量运行期读写借用计数守卫（类似 \`RefCell\`）：在 \`mut\` 独占写借用活跃期（含跨协程挂起点）若通过另一别名引用发生重入读写冲突，确定性触发受控 \`trap\`（\`Map\`/\`Vec\` 遍历期间同样维持只读借用守卫以阻止遍历期结构修改）。普通 \`struct\` 与 \`@value struct\` 均静态禁止直接包含裸局部借用切片 \`\[\]T\` / \`\[\]mut T\`（字段存数据统一使用 \`String\`、\`Bytes\`、\`Vec[T]\` 或受管对象），避免跨结构体生命周期参数传染；解析器/编解码确需零拷贝借用视图时，须使用显式 **\`@view struct\`** 注解（仅允许驻留于栈帧，静态禁止 \`new\` 分配至任何 \`mgr\` 或逃逸出借用源作用域）。跨函数返回 @view struct 或局部切片 \[\]T / \[\]mut T 的零生命周期参数借用规则（Origin Elision & @borrow）：为在不引入 Rust 式 \<'a\> 跨结构体生命周期参数的前提下安全支持零拷贝解析函数（如 fn parse\_hdr(buf: \[\]u8, limit: usize) Result[RawHeaderView, ParseErr]），Keel 采用确定性参数借用源绑定规则：（a）默认交集规则：若函数返回 @view struct 或 \[\]T / \[\]mut T 且未加显式标注，编译器默认返回值借用自所有“可携带借用源的输入参数”（即普通可变 struct/self、\[\]T / \[\]mut T 及其他 @view 参数；纯标量与 @value 参数天然不含局部借用源，自动排除），调用点在返回值存活期间冻结上述源参数的可变修改与销毁；若函数不存在任何可借用输入参数，则静态禁止返回非静态借用视图（杜绝返回局部栈数组悬垂切片）；（b）多源显式消歧（@borrow）：当函数接收多个可借用参数但返回值仅借用其中子集时（如 fn find\_sub(haystack: \[\]u8, needle: \[\]u8) @borrow(haystack) Option[\[]u8\]），通过返回位置 @borrow(param1, ...) 显式声明精确借用源集合（返回编译期静态常量切片写 @borrow(static)），编译器在函数体内静态验证返回路径未混入未声明参数的借用，并将精确借用映射写入 .bmeta 公共摘要。**栈上显式 move 与最后使用点优化**：栈上普通可变 struct 的赋值与函数传参保持一致，转移所有权须显式书写 `let b = move a`（`let mut a` 被 `move` 后经重新赋值可恢复为已初始化态）；直接写 `let b = a` 触发编译错误并提示使用 `move` 或显式复制。同时，编译器在底层通过最后使用点分析（Last-Use Analysis），对静态证明后续不再读取的值（如 @value 复制、显式复制或展开更新）可自动优化为零拷贝移动或原位复用，不改变源码可见语义。
6. **零 null 的代数可选类型 Option[T]**：源语言不提供 null / nil 字面量，可选值统一使用预导入的 Option[T]（Some(T) 与 None）。T 为深层不可变值类型时，Option[T] 具有相应 value enum 语义；T 为资源或可变类型时，保留相应访问、移动和清理责任。支持穷尽 match、if let Some(v) \= opt 与惰性 orelse（默认回退或 orelse return Err 早退），不提供会因 None 静默进入 trap 的裸 .unwrap()。资源载荷的模式绑定、借用与取出规则须与普通类型的移动规则统一，不能隐式复制资源。**借用与关闭统一规则（不引入 Rust 式 .take()）**：match 与 if let Some(v) 默认只读借用载荷，if let Some(mut v) 为独占可变借用。普通受管堆对象（如 Option[Order]）解绑时直接置 None，内存回收由所属 mgr 自主决定（跨 mgr 独立存活走实现 CopyFrom Trait 的 target\_mgr.copy\_from）；外部系统资源句柄（如 Option[TcpStream]、Option[DbConn]）采用借用式且幂等的 close(mut self) 配合置 None 完成释放，不引入从 mgr 中“拔出所有权”的 .take() 语义，以兼容 Arena、引用计数、池化或 LRU 等多种 mgr 回收策略。若对栈上非受管独占可变值显式执行 move opt 按值拆包，则原绑定整体进入已移动失效态（let mut opt 重新赋值为 None 或新值后可恢复初始化态）。
7. **空位压缩按表示契约实施**：为满足隐式受管引用 Option[T] 与 Option[Handle\[T]\] 不增加存储字宽的要求，8 字节受管引用与 Handle[T] 均必须预留与所有有效及已失效 Some(...) 不重叠的 None 编码（所属 MemManager 身份与代际元数据可通过块头旁表或句柄编码承载，由目标 ABI 统一规定），并由 Debug 原生轨道、Release AOT、跨模块 ABI 与布局测试共同验证。旧代际、管理器已销毁、对象关闭和域不匹配均属于 Some(...) 的运行时失效状态，绝不能自动折叠成 None。函数指针、dyn Trait、非零标量及嵌套 Option 各按自身表示契约决定，不从源语法或“存在无效句柄”推导统一布局。\[20\]术语澄清（受管引用 T vs. 库级代际索引句柄 Handle[T]）：在取消显式 Ref[T] 之后，Keel 语言级堆受管对象引用在源码中统一直接书写类型名 T（8 字节虚拟地址指针）；规范中提及的 Handle[T] 特指标准库代际竞技场容器（如 SlotMap[T]）或外部资源表中使用的 8 字节纯值代际索引句柄（@value struct Handle[T] { index: u32, non\_zero\_gen: NonZeroU32 }），用于安全表达带环业务图与可显式拔除槽位，利用 non\_zero\_gen \!= 0 同样满足 Option[Handle\[T]\] 零额外字宽空位压缩。

### 3.3 栈构造（let）、堆创建（new）自动接管与 \= 赋值分流规则

为消除业务代码中满屏调用 xxx\_mgr.new(...) 的样板噪声，Keel 将对象的物理驻留位置与 Manager 接管关系内聚到极简的 let、new 与 \= 赋值规则中：

8. **纯栈局部构造（let 字面量）**：let item \= OrderItem { ... } 永远在当前协程栈帧或寄存器中构造，随词法作用域进出自动销毁，零堆分配介入。
9. **零样板堆创建（new）与目标驱动自动接管（Auto-Adoption）**：通过 new T { ... } 直接声明创建堆对象（底层仍映射到对应 Manager 的分配协议，亦保留显式 some\_mgr.new(...) 接口供底层库使用），其归属按目标上下文自动决定：
   * **默认挂靠当前 context.mem**：单独绑定如 let ord \= new Order { ... } 时，新对象默认在当前 context.mem（若未局部切换则为继承的全局根 Manager）中就地构造并由其接管。
   * **赋值驱动自动领养（直接目标上下文原位分配）**：当新建堆表达式 \`new Order { ... }\` 处于语法级直接目标上下文（如直接赋给受 \`conn\_mgr\` 管理的对象字段 \`session.last\_order \= Some(new Order { ... })\` 或直接推入目标容器）时，编译器在前端确定性识别目标所属的 \`conn\_mgr\` 并直接在其中原位分配接管；凡独立绑定局部变量的 \`let x \= new Order { ... }\` 一律确定性分配于当前 \`context.mem\`（彻底杜绝跨 \`try\` 早退分支导致半成品滞留长命池或与显式 \`with (mem: req\_mgr)\` 产生归属冲突）。当 if/else 等控制流分支分别产生栈上普通 struct 与堆上受管 struct 且合流为统一类型 T 时，栈分支须遵循显式 move 语义消费原栈绑定并提升至目标 mgr（或当前 context.mem），避免产生栈/堆双重身份或隐式复制不可复制句柄。
10. **\= 赋值的四向物理分流矩阵**：

| 赋值方向 | 代码形态示例 | 底层执行语义 | 安全性与工程心智保障 |
| :---- | :---- | :---- | :---- |
| 栈 → 栈 | `let b = move a` | `@value struct` 逻辑按值复制（最后使用点可优化为零拷贝移动）；栈上普通可变 `struct` 须显式 `move`（或显式复制），被 `move` 的 `mut` 绑定重赋值后可恢复 | 零堆分配，出栈帧确定性销毁 |
| 栈 → `mgr` 堆对象 | `heap_user.prof = stack_prof` | **自动复制并接管**：将栈上对象深拷贝迁入 `heap_user` 所属的 `mgr` 堆存储中 | 物理根绝“堆对象持有已弹出栈帧悬垂地址”；含不可复制独占外部句柄时编译报错要求显式交接 |
| 同 `mgr` 堆 → 堆 | `req_ord.buyer = req_user` | **直接传递受管引用（源类型直接写 T，无需 Ref[T]）**（零深拷贝） | 同属一个 `mgr` 生命周期池，零额外心智负担 |
| 跨 `mgr` 堆 → 堆 | `cache_sess.ord = req_ord` | **默认直接传递受管引用（源类型直接写 T，无需 Ref[T]），编译器不强制报错阻断**；显式跨堆深拷贝需调 `cache_mgr.copy_from(req_ord)`（要求类型实现 `CopyFrom` Trait） | 业务代码免写 Rust 式 `<'a>` 生命周期泛型；由运行期有效性守卫 + 编译器跨 `mgr` 拓扑图及可选策略兜底 |

**堆对象终生单 mgr 归属与 Trait 门控跨 mgr 复制**：任何堆对象从创建到销毁，其内存所有权终生锁死在创建它的 mgr 内，绝对禁止将 A mgr 的内存所有权移交给 B mgr 回收；跨 mgr 赋值默认仅传递受管引用，不改变内存归属。若需让数据脱离原 mgr 生命周期并在目标 mgr 中独立存活，该类型必须实现标准复制/迁移 Trait（候选名 CopyFrom，@value 类型由编译器自动实现，普通可变 struct 默认不实现、须显式 impl 或编译期派生），方可调用 `target_mgr.copy_from[T: CopyFrom](src)` 在目标 mgr 构造独立副本；未实现该 Trait 或含不可复制独占句柄的类型在编译期静态拒绝跨 mgr 迁移。编译期派生 \`@derive(copy\_from)\` 默认对嵌套受管字段递归执行深拷贝并在目标 \`MemManager\` 中构造独立无共享树；若运行期在可变受管对象图中检测到引用环则触发受控 \`trap\`（需保留共享拓扑或处理环的类型须手写 \`impl CopyFrom\`）。

11. **动态容器分配与定长栈容器**：标准动态容器（`Vec[T]`、`Map[K, V]`）的轻量容器头（如 `ptr`/`len`/`cap`）随 `let` 驻留栈帧或随 `new` 驻留堆对象，其底层动态增长缓冲区统一自动向当前 `context.mem`（或在过程内目标归属推断下直接向 `target_mgr`）申请并受该管理器配额与销毁策略托管；同时标准库提供纯栈零堆分配的定长容器 `FixedVec[T, N]`（超容显式返回错误）专门服务于 `@no_alloc` 路径，避免普通 `Vec` 隐式小栈大堆切换带来的不可预测拷贝。

```
@value struct Profile {
    nickname: String,
    tier: u8,
}

struct UserSession {
    uid: u64,
    profile: Profile,               // @value 内嵌值槽位：赋入时逻辑按值复制至本 Session 槽位
    last_order: Option[Order],      // 普通可变 struct 字段：编译器自动使用 8 字节受管引用槽位（享受空位压缩）
}

fn on_checkout(mut sess: UserSession, stack_prof: Profile) void {
    // 1. @value 赋入受管对象字段
    sess.profile = stack_prof

    // 2. 目标驱动自动接管：无需写 conn_mgr.new(...)，直接由 sess 所属的 conn_mgr 就地分配接管
    sess.last_order = Some(new Order { id: 1001, amount: 99_00 })
}
```

### 3.4 跨 Manager 持有图静态分析与可插拔生命周期配置

由于跨 Manager 的堆对象引用传递（如 cache\_sess.ord \= req\_ord）在日常编码中默认放行，Keel 提供“运行期安全底线 + 编译期静态拓扑透视 + 可选生命周期门禁”三层渐进式保障：

* **运行期代际/有效性守卫（内存安全底线）**：受管引用（源类型直接写 T）结合稳定槽位身份与代际校验（非挂起短读临界区可结合 Epoch/RCU 读侧保护，参考\[8\]；严禁将 Epoch/RCU 读锁跨越协程 I/O 挂起点以防慢请求阻塞回收积压，跨挂起保活统一采用槽位借用计数或代际校验），跨协程挂起与跨核迁移期间维持活跃借用保护。在 64 位目标 ABI 下，8 字节受管引用采用‘对象虚拟地址指针 + 运行时固定对齐 Chunk/Slab 页头元数据旁表’表示（\`None\` 编码为全零空指针）：\`MemManager.destroy\` 推进 Chunk 页头代际并归还至运行时受管页池复用而不直接向操作系统 \`munmap\` 制造悬垂野页，使去虚化常规路径享受零间接查表开销，动态校验路径可通过地址位掩码 O(1) 定位所属 Chunk 页头核验 \`MemManager\` 身份、代际号与借用计数。长命对象后续通过普通字段或方法语法解引用该已失效受管引用时，确定性触发受控失效 trap（不向普通字段访问注入隐式错误返回通道；显式有效性探测走专用查询接口），绝不退化为未定义野指针内存踩踏。MemManager.destroy 严格遵循‘禁止新访问 → 推进代际或标记失效 → 等待活跃借用与在途 I/O 释放 → 物理回收或槽位复用’的关闭次序，消除校验与保护建立之间的竞态窗口。
* **编译器跨 Manager 对象持有图导出（keel inspect mgr-graph）**：编译器在 TIR 数据流上追踪每个受管对象的所属 Manager 来源标签（Provenance Analysis），无需污染业务结构体签名即可静态分析并输出全项目的**跨 Manager 对象持有拓扑图**（支持人类架构评审用的 Mermaid / DOT 视图，以及供 AI Agent 自动检索的 JSON 边集与赋值调用链）。\`mgr-graph\` 节点表示编译期静态 Manager 来源/角色标签（Provenance Role），边区分静态保守持有边（\`may-hold\`，穿过字段、闭包、返回值、泛型与 \`.bmeta\` 摘要传播）与未知边界（\`unknown\`，如未标注契约的 FFI 或动态加载模块）。
* **可插拔生命周期拓扑策略（@mgr_policy）**：团队可在 keel.mod 或架构策略声明中按需附加 Manager 角色间的存活偏序与隔离边界（例如声明 lifetime AppCache \> ConnPool \> Request 禁止长生命周期 Manager 持有短生命周期 Manager 的对象引用，或声明多租户 isolate 隔离）。一旦附加该配置，keel check 立即利用静态持有图将违规跨 mgr 引用拦截为编译期错误，并给出精确赋值链路与 target\_mgr.copy\_from(...) 修复建议。该策略统一采用编译期注解 @mgr_policy(...)（可附着于包/模块/声明或置于 keel.mod 策略配置中）。启用严格 \`@mgr_policy\` 时，违规持有边与未受契约约束的 \`unknown\` 边均作为编译期错误拒绝，且 \`@mgr_policy\` 配置纳入检查与缓存指纹（同角色不同运行期实例间的多租户动态隔离由运行期 \`validate\` 与 Domain 边界保障）。

### 3.5 结构化并发跨任务交接

在 task.scope 内，子任务若共享父任务的 context.mem（或满足访问约束只读借用父栈帧变量），结果引用可在同一 Manager 内零拷贝返回给父任务；若子任务闭包内部自建了寿命仅限该子任务栈帧的局部临时 sub\_mgr（其栈守卫在子任务返回前即触发 destroy()），直接向父任务返回指向该局部 sub\_mgr 的受管引用属于确定的悬垂逃逸，编译器在 keel check 阶段无条件静态拒绝（不依赖可选 @mgr_policy 是否开启），调用方须显式通过父级 MemManager 执行 copy\_from 构造独立副本（不可复制外部系统句柄须原本即由外层存活管理器持有或显式移交栈守卫）；当 task.scope 中某个子任务失败触发 Fail-Fast 时，已完成子任务返回的结果按逆序正常清理，绝不泄漏。

### 3.6 配额预算与双轨 OOM 策略（参考 Rust 与 C++ 实践）

常驻根 Manager 与各子 Manager 均维护可观测的内存占用、配额上限与回收积压指标。当请求协程通过直接目标原位分配或 \`target\_mgr.copy\_from(...)\` 向长生命周期共享池（如连接池或全局缓存池）写入数据时，除扣减目标 \`MemManager\` 自身容量外，同步计入当前请求 \`context.budget\` 的累计晋升配额，防止单个异常请求刷爆共享内存池。针对内存分配失败（OOM），Keel 借鉴 [Rust std::alloc](https://doc.rust-lang.org/beta/std/alloc/fn.handle_alloc_error.html) 与现代 C++ new / nothrow 的分工经验\[21\]，采用**“常规路径无错签名 + 边界输入显式可失败”**的双轨策略：

* **常规 new 与隐式复制路径（Infallible Surface）**：new T { ... }、栈→堆自动复制及普通容器 push 不返回 Result[T, AllocErr]，免除 99% 业务逻辑的 try 样板负担。若运行时遭遇宿主机底层不可恢复的分配失败，通过预留零分配缓冲区输出诊断并执行进程级安全中止（Abort）；若仅触发单个请求/租户子 Manager 的软配额上限（BudgetExceeded），则在修改目标容器或共享结构前触发当前任务级受控 trap（保持失败前结构一致性），并按第 5.2 节 ErrorManager.on\_trap 与共享写锁中毒规则隔离回收该超限任务，保护同进程其他租户正常服务。持有跨任务共享可变写锁期间建议锁前预分配或使用 \`try\_\*\` 可失败接口（可由 lint 门禁约束），锁内触发 \`trap\` 即标记锁中毒以阻断脏数据扩散。
* **显式可失败分配接口（Fallible API）**：在解析不可信外部网络报文长度、大批量预分配缓存等需优雅降级的入口，标准库提供 Manager.try\_new(...)、Bytes.try\_with\_capacity(n) 等返回 Result[T, AllocErr] 的显式接口，供业务返回 413 Payload Too Large 或执行背压限流。可失败分配或预留（如 MemManager.try\_new、Vec.try\_reserve、Bytes.try\_with\_capacity）返回 AllocErr 时保证原容器状态不变且不遗留半构造资源。

### 3.7 方案 A 内存与所有权收敛修订（v0.1.1 批准基线）

为消除隐式受管引用、`=` 四向分流矩阵以及 `new` 目标自动领养带来的重构歧义，Keel v0.1 进一步收敛并批准以下三条核心内存与所有权不变量（修订并简化第 3.2–3.3 节早期草案；语法与注解映射见 [文法规范 §3.4 / §3.6](keel_v0.1_grammar.md) 与 [注解规范 §3.1](keel_v0.1_annotations_spec.md#31-%E5%86%85%E5%AD%98%E5%B8%83%E5%B1%80%E4%B8%8E%E7%94%9F%E5%91%BD%E5%91%A8%E6%9C%9F%E5%AE%89%E5%85%A8%E7%BB%84valueviewmgr_acceptsmgr_policy)）：

1. **值类型与受管堆引用显式分离（完全移除 `@value` 注解）**：
   * 所有 `struct` / `enum` **默认均为纯值（Pure MVS）**：`let` 为深层不可变值，`let mut` 为无别名独占可变值；**方案 A 彻底移除 `@value` 注解**。
   * 纯数据性质（`Copy`、`Send + Share`、无浮点时的结构 `Eq` / `Hash`）**完全从字段结构自动推导**，无需任何注解标记；包含任意 `@unique` 字段将自动传播不可复制（`@unique`）`move` 语义；包含 `ref T` 则显式标记为持有受管堆引用；`@view` 仅保留用于底层 `@no_alloc` 零拷贝栈视图。
   * 由 `new T { ... }` 分配的堆对象具有显式受管引用类型 **`ref T`**（8 字节受管句柄，附带 `MemManager` 代际守卫；`Option[ref T]` 享全零空位压缩；显式引用身份比较使用 `ref_eq(a, b)`）。
   * 至此，Keel 全部内存与所有权模型收敛为**四个正交概念**：`struct`/`enum`（纯值）、`ref T`（经 `new`/`new(mgr)` 创建的受管堆引用）、`@unique`（独占资源/守卫）与 `@view`（不可逃逸栈视图），彻底消除 `@value`、四向隐式 `=` 赋值分流矩阵与栈/堆类型二义性。
2. **显式 `new` 放置（取消隐式自动领养）**：
   * `new T { ... }` **始终**在当前 `context.mem` 中分配，保证 100% 重构安全（将嵌套的 `new T { ... }` 提取为独立 `let x = new T { ... }` 绑定绝不会静默改变对象生命周期）。
   * 若需在特定目标管理器中分配，必须显式使用 `with (mem: target_mgr) { ... }` 或 `new(target_mgr) T { ... }`。
3. **最小化 `move` 与借用表面**：
   * 显式 `move` **仅**强制用于 **`@unique` 独占资源/守卫**（如 `MemManager` 栈守卫、`TcpStream`、`File`、`LockGuard`）或显式消费参数（`fn consume(move x: T)`）；普通数据 `struct` 不再强制随处书写 `let b = move a`（编译器通过最后使用点分析自动将末次使用降级为零拷贝移动）。
   * 函数参数统一保留三档干净模式：`x: T`（默认只读借用）、`mut x: T`（独占可变借用）、`move x: T`（所有权转移）。
   * `@view` 与 `@borrow` 严格收窄至底层 `@no_alloc` 零拷贝解析场景；日常字符串与字节切片统一使用 `O(1)` 引用计数的 `String` / `Bytes`。
   * **废除临时全局 `arena_*` 内建函数**：从用户可见全局命名空间中移除 Stage-0 临时 C 风格内建函数（`arena_create`、`arena_destroy`、`arena_used`、`arena_live`）；业务代码统一使用 `std.mem.ArenaMgr`（`let req_mgr = ArenaMgr.create(...)`、`@unique` 栈守卫出块自动销毁、`with (mem: req_mgr) { ... }` 或 `new(req_mgr) T { ... }` 以及 `req_mgr.stats()`），底层 `keel_arena_*` 符号仅作为 `std/mem/` 内部私有 `extern "c"` 运行时原语保留。

## 4. 并发与运行时底盘：无染色结构化并发

### 4.1 选择有栈协程的目标与代价

Keel 优先探索无 async/await 语法分裂的有栈协程，以维持统一的业务调用方式。该选择需要结合以下目标验证，不能仅由其他语言的个别实现问题推导其优越性：

1. 调用一致性：普通函数、Trait 与高阶函数使用一致的调用形状；可能挂起、阻塞、取消或要求能力的事实仍进入公共语义摘要。
2. 编译与代码体积：减少特定异步状态机展开的成本，同时测量有栈运行时、栈空间和调度开销，不预设固定的编译收益比例。
3. 可观测性：提供逻辑任务树、业务调用栈、等待原因和取消路径，覆盖 Debug 原生轨道与 Release AOT；是否有原生栈不自动决定调试质量。

### 4.2 Keel 的并发方案：轻量有栈协程 + 强制结构化作用域

运行时应将任务生命周期、I/O、取消、资源交接与调度分别定义，再通过共享契约组合：

* 池化有栈协程：在 64 位服务端目标下，统一采用‘预留稳定虚拟地址空间（如默认 512KB 连续虚拟地址窗口 + 底部不可读写 `PROT_NONE` 守护页，栈虚拟地址终生不搬迁）+ 按需物理页提交与水位懒回收（`MADV_FREE` / `MADV_DONTNEED`）’策略，彻底消除连续栈扩容搬迁引发的跨核父栈借用悬垂竞态与分段栈热分裂；初始提交页大小与池水位通过基准确定。若栈会移动，须解决内部引用与 FFI 持有地址；若使用稳定虚拟地址或分段栈，也须说明空间预算及边界。I/O 可挂起当前任务，但“没有 async 关键字”不意味着所有调用均不会阻塞。进一步地，Keel 确立“凡批量动态创建的运行时实体（堆对象与有栈协程）背后皆有 Manager 池化托管”的统一底座；协程调度与专属内存池深度绑定。同时，TaskManager 接口保持对底层执行形态中立（不暴露协程栈指针，统一通过调度恢复钩子驱动）：v0.1 以池化有栈协程为通用底座以完整支持 dyn 分派、递归与 C FFI 回调，并保留未来在不引入 async/await 语法染色的前提下，由编译器对封闭非递归、无 C 回调的热点路径降级为固定堆槽位无栈状态机（避免向用户暴露 Pin）的扩展空间。
* **强制结构化作用域**：并发分支必须挂载于 task.scope 或应用根 Supervisor。作用域退出前，运行时须确保子任务终止并完成必要的资源交接与清理；未单独 \`join\` 的子任务失败默认采用 **Fail-Fast** 协议：任一子任务返回未处理错误时自动向同组其余子任务发出取消请求，等待全部子任务终止并完成资源清理后，由 \`task.scope\` 向上返回首个非取消业务错误（附带其余并发错误摘要），绝不静默丢弃；允许部分失败的场景须在子任务内显式处理预期错误或显式 \`join\` 收集。这是退出协议，不是编译器证明任意任务都能在有限时间内结束。子任务产生未处理错误时由运行时立即异步向同组其余子任务发出取消请求（无需等待父协程顺序调用到对应 \`.join()\`）；当某次 \`try p.join()\` 提前短路退出时，同组其余尚未调用 \`.join()\` 的 \`TaskHandle\` 由 \`task.scope\` 退出协议自动等待终止并统一接管错误汇总，不触发局部未消费 \`Result\` 硬错误。
* **Supervisor 接管**：Supervisor 不再作为孤立语言特例，而是标准库中同时实现 TaskManager + ErrorManager 的常规 struct（在 main 栈上创建并经 with 挂入根上下文）。脱离请求作用域的任务可不再使用该请求的 deadline 与预算，但必须由具备接纳权限的 Supervisor 接管，受其自身任务期限/预算、域级总额度、错误上报及关闭协议约束。不能靠 spawn\_detached 获得无额度记账的后台执行，也不能继续借用即将失效的请求数据；跨任务保留与记账责任须显式交接。后台任务剥离请求 TaskFrame 后，其默认 context.mem 绑定至该 Supervisor（TaskManager）自身托管池或域级根 MemManager，绝不意外继承外层即将关闭的局部请求 req\_mgr。\`Supervisor.spawn\_detached(...)\` 返回 **\`Result[void, SpawnErr]\`**（如队列满 \`SpawnErr.Overloaded\` 或优雅停机 \`SpawnErr.ShuttingDown\`），强制调用方显式处理背压与降级；闭包静态禁止捕获请求栈帧局部借用，仅允许捕获 \`@value\` 值或已处于长生命周期 \`mgr\` 的对象。
  * 父数据借用：满足访问与跨任务约束的子任务可借用父作用域数据；父作用域不得在这些借用仍可能使用时结束。只读访问的线程安全性还取决于类型及其内部可变规则。
  * 取消协议：子任务失败或 deadline 到达时，请求取消同组任务。取消请求不等于任务停止；须等待退出，并处理在途 I/O 对缓冲区的访问。CPU 安全点、阻塞 FFI 与不可取消操作需单独规定，不能因超时就回收存储。
* 核亲和调度：优先尝试本地队列与分片分配，工作窃取是候选优化。跨核迁移必须满足 Send/同步及回收保护契约；长任务公平性、背压和取消响应应纳入测量，不能仅优化缓存局部性。

**真实多核内存可见性与同步原语基线（Happens-Before）**：在安全子集中，未同步的跨协程并发冲突读写由 MVS 独占借用、Send/Share 约束及 TaskManager 并发模式静态阻断；运行期跨线程同步由明确的原语建立 Happens-Before 可见性边（包括：spawn 先于子协程启动、子协程终止先于 join 返回、锁释放先于后续加锁、Channel 发送先于对应接收）；底层无锁并发通过标准库 Atomic[T] 显式声明内存序（v0.1 支持 Relaxed、Acquire、Release、AcqRel 与 SeqCst），编译器与 AOT 后端优化严格遵守该可见性边界。Atomic[T] 仅允许实例化于 1/2/4/8 字节无锁标量（bool、i8–i64、u8–u64、isize/usize）、无载荷枚举及裸指针类型，并在 test.sim 确定性仿真模式下自动接入调度器交错探索钩子；在安全子集中编译器自动按字段结构推导 Send（允许跨核/跨脱离任务转移所有权）与 Share（允许跨核共享只读引用），仅限标准库与底层并发容器（如无锁队列、自定义同步原语）可在显式声明 keel.mod capabilities: \[.unsafe\] 的前提下通过 unsafe impl Send for T / unsafe impl Share for T 建立人工验证的并发安全边界，该承诺如实记入 .bmeta 并纳入供应链能力审计。

### 4.3 载体无关的统一挂起底座（CurrentCarrier + Park/Waker）与跨模式切换

**4.3.1 编译器、运行时与标准库的三层架构分层**

* **编译器前端与 TIR 职责**：负责将 \`with\`/\`defer\`/\`select\` 语法降低为标准 IR 结构；根据 \`@value\` 声明递归推导类型是否具备 \`Send + Share\`，并在类型元数据中标记 \`CONTAINS\_INTERIOR\_MUT\` 属性；按当前运行域与模块的 \`ConcurrencyMode\` 执行闭包捕获与局部 \`sub\_mgr\` 受管引用的跨协程/跨函数逃逸检查；沿 \`.bmeta\` 公共摘要传播 \`@may_suspend\` 属性，并在静态检查中拦截持 \`MutexGuard\` 临界区调用 \`@may_suspend\` 的违规组合。
* **运行时底盘（rt\_coro / rt\_mem）职责**：提供底层的有栈协程切栈（Context Switch）、核亲和/工作窃取调度器实现、底层的原子取消/唤醒机制 \`Park/Unpark\` 与统一 \`WaitQueue\` 结构；维护 Chunk 页头代际与 Slot 状态旁表；在协程/线程控制块（TCB/CCB）中维护轻量非原子 \`shared\_write\_lock\_depth\` 计数，供 \`trap\` 异常触发时精准判定锁中毒风险。
* **标准库（std.task / std.sync）职责**：提供 \`TaskManager\` Trait 的具体实现（如 \`OsThreadTaskMgr\`、\`WorkStealingTaskMgr\`、\`LocalTaskMgr\`）、\`task.scope\` 的 Fail-Fast 与组收集状态机，以及基于载体无关 \`Waker\` 契约构建的各类高级同步原语。

**4.3.2 区分 context.task（Spawner）与 Current Carrier（当前执行载体）**
在 Keel 隐式上下文与并发模型中，明确解耦 \`context.task\` 与当前执行载体（Current Carrier）：

* **context.task（任务派生器 Spawner）**：决定在其作用域下调用 \`spawn(...)\` 或 \`task.scope(...)\` 时派生出的子任务归属于何种管理池与调度策略（如默认系统的 \`OsThreadTaskMgr\` 操作系统线程池、派生至 \`WorkStealingTaskMgr\` 跨核工作窃取协程池、\`LocalTaskMgr\` 单核亲和池，或 \`SimTaskMgr\` 确定性仿真节点）。
* **Current Carrier（当前执行载体）**：记录当前代码段究竟物理运行于 OS 线程栈、有栈协程栈，还是仿真事件循环中。当当前任务调用 \`time.sleep\`、请求锁竞争慢路径、等待 Channel 消息或执行 \`select\` 时，\*\*一律通过 TLS / 任务控制块中绑定的 Current Carrier 钩子（CarrierHooks）执行 \`park()\` / \`sleep\_until()\`\*\*。即使业务代码在 OS 线程栈中局部通过 \`with (task: coro\_mgr)\` 派生了协程派生器，当前 OS 线程自身在执行阻塞操作时依然安全调用线程级 \`park()\`，绝不会误触发协程切栈指令。

**4.3.3 载体无关同步（Waker）与跨 TaskManager 混用**
借鉴 [Apache Asyncband (Incubating)](https://github.com/apache/asyncband) 运行时无关（runtime-agnostic）的 \`Waker\` 契约思想 \[1\]，Keel 的所有同步原语均统一采用“无竞争用户态原子 CAS 快速路径 + 竞争时栈上侵入式 \`WaitNode\` 挂起慢路径”架构：

* 同步原语内部的等待队列 \`WaitQueue\` 仅存储自描述的 2 字 \`Waker\` 指针（底层包含 \`wake\_fn\` 虚表函数指针与句柄地址），不绑定任何特定 \`TaskManager\` 实现。这使得 OS 线程、工作窃取协程与单核协程可以安全地在同一个 \`Channel\` 或同一把 \`Mutex\` 上交错等待与唤醒。
* 当慢路径触发挂起时：OS 线程载体调用基于底层的 \`futex\`/\`ulock\`/\`WaitOnAddress\`（结合带超时的原子等待，直接由取消或唤醒信号触发，不依赖 POSIX 信号）；有栈协程载体将当前协程加入调度器时间轮并触发切栈；确定性仿真载体将挂起事件推入 \`SimRuntime\` 虚拟时钟堆。

**4.3.4 广义化 @may_suspend 契约与 TaskScope 默认分派**

* 在公共语义摘要中，\`@may_suspend\` 统一广义化定义为\*\*“可能挂起或阻塞当前执行载体”\*\*。该语义使得 \`.bmeta\` 摘要以及“静态禁止在持短临界区 \`MutexGuard\` 期间调用 \`@may_suspend\`”的检查规则，在 OS 线程模式与协程模式下保持完全一致的严密性。
* \`task.scope\` 默认委托当前 \`context.task\` 派生子任务；当经由 \`dyn TaskManager\` 动态多态接口分派时，编译器静态检查保守按 \`.isolated\` 跨核独立模式实施最严格的并发安全校验。

```
fn fetch_dashboard(uid: u64) Result[Dashboard, RpcErr | CancelErr] {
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

`context` 是 Keel 语言内置的**编译期受控依赖注入（Structured DI）载体**，用于在保持函数签名干净的前提下传递横切基础设施能力，同时保证依赖可查询、测试可隔离且业务边界显式。

* **统一双层帧与公共摘要**：逻辑上 `ContextFrame` 由域级环境指针与任务级派生帧组成（`(domain_ptr, task_ptr)`），具体寄存器或隐藏首参约定属于 ABI 决策。函数实际触碰的 `context` 槽位及可能挂起等效果必须进入 `.bmeta` 公共语义摘要与模块依赖图，绝不因源码签名省略而跳过重检；编译器在 TIR → Release AOT 阶段对所有 `context` 槽位执行统一的去虚化与内联优化 Pass，不针对特定标准库做特判（与第 7.2 节呼应）。
* **两档注入作用域（严防半途串台）**：
  * **域级锁定槽位（DomainScope：根默认 mem / task / err、io、fs、net、clock、rng）**：仅允许在运行域根边界（main 启动、test 用例入口、doctest 沙箱实例、sim.spawn\_node 虚拟节点）一次性装配；锁定运行域根基础设施（io、fs、net、clock、rng 及默认根全局 manager）。明确将 context.io 收敛为运行域底层异步调度驱动（IoEngine，承载 io\_uring / epoll / kqueue / 阻塞卸载线程池 / SimIo），业务代码不直接操作 context.io，而高层文件系统能力与网络能力分别通过独立的 context.fs（Fs Trait）与 context.net（Net Trait：生产注入 OsNet、仿真注入 SimNet、TestDomain 默认注入拒绝外连的 DeniedNet）暴露，使 .bmeta 与 keel.mod 的 fs / net 能力白名单精确隔离。域级基础设施内部持久资源固定使用域装配时的根 MemManager。普通业务调用链中途禁止局部替换，以保持域级服务稳定。已有资源的域归属、访问权限与跨域使用须另外按第 3.1 节验证；锁定槽位不等于所有传入句柄都属于当前 Manager。
  * **任务级派生槽位（TaskScope：deadline、trace、budget、局部 mem / task / err 及 @context_value 扩展）**：每个 context 必须持有一个有效的 manager（默认继承根全局 manager），允许在请求或长连接边界通过 with (mem: sub\_mgr) 或 with (sub\_mgr) 派生子上下文的默认托管器，跨 Manager 对象引用的安全性由第 3.4 节运行期代际守卫、静态 mgr-graph 拓扑工具与可选 @mgr_policy 共同保障。允许在请求入口或 task.scope 通过结构化 with 子句派生任务上下文，deadline 与预算约束仅允许收紧。deadline 以同一时钟域中的绝对截止时刻比较；附录中 deadline: 250.ms 是候选相对时长简写，在进入块时一次性换算为“当前单调时钟 + 时长”，并与父截止取较早者，不能每次读取或重试时重新顺延。预算须区分父级总额度与单次/单任务上限，并分别定义计量单位、存活量或累计量口径及继承规则。同时，fs 支持与 deadline/budget 对称的单调收窄（Monotonic Attenuation），允许通过 with (fs: sub\_dir) 或 with (fs: dir.read\_only()) 局部缩窄目录范围或降级为只读视图，但禁止中途更换底层 Fs 引擎类型（如禁止从 SimFs 切至 OsFs）。
  * **上下文存活期**：逻辑上下文是任务执行状态的一部分，挂起、恢复及跨核迁移时须正确保存和恢复。上下文值及所引用服务必须覆盖闭包、回调、在途 I/O 和清理记录的完整使用期；只有证明不逃逸或采用等价的安全保留方式后，才可使用栈上表示。取消或 deadline 到达不立即使上下文失效。域关闭须按协议停止新工作，并在相关任务、I/O 与清理不再需要服务后销毁服务；清理操作遵守下文已选的取消/trap 模式，收尾预算及升级细则见第 14.1 节。
* **框架强类型可扩展槽位与业务边界最佳实践**：context 除内置基础设施槽位（mem、task、err、io、clock、rng、deadline、budget、trace）外，允许框架与用户往 context 注入自定义强类型只读扩展数据（如租户标识、认证主体 AuthContext、灰度开关、请求 ID 等）：通过 @value @context_value 声明不可变载荷结构体，使用 with (AuthContext { ... }) { ... } 注入，下游通过 context.get[AuthContext]() 返回 Option[AuthContext] 强类型读取（彻底摒弃 Go context.WithValue(any, any) 的无类型字符串键强转），且读取依赖同样进入 .bmeta 公共语义摘要。对于直接影响数据一致性的写状态句柄（如数据库事务 DbTx）与核心领域仓库服务，规范仍强烈建议通过显式函数参数或构造器传递（并可由 lint 规则约束），避免隐式可变状态耦合。
* **读写语法与跨机制交互规则（v0.1 基线）**：context 在业务代码中是只读关键字视图，禁止原地赋值；明确取消 using 关键字，根装配与局部派生统一使用 with (...) { ... }，出块恢复调用方视图；\`@pure fn\` 静态禁止读取任何可观察外部环境或自定义扩展 context 槽位（\`io\`、\`fs\`、\`net\`、\`clock\`、\`rng\`、\`deadline\`、\`trace\` 及 \`@context_value\`）；非 \`@no_alloc\` 的 \`@pure\` 函数构造不可变值（如字符串拼接）所产生的隐式分配与配额 \`trap\` 效果仍如实记入 \`.bmeta\` 公共摘要。
* **闭包按调用点传递与闭包静态逃逸分析与目标 MemManager 自动托管规则**：不隐式捕获创建点 TaskScope，普通调用接收调用方当前 ContextFrame；task.scope、Supervisor 和 sim.spawn\_node 等入口先建立各自的任务/域上下文再调用闭包。保留创建点追踪标识时显式捕获值。捕获资源仍保留原有来源、有效期、权限和清理责任，不能通过调用点注入改变归属；函数值须公开相关能力契约。闭包捕获采用“自动最小权限推导（@value 按值复制、普通变量只读/独占 mut 借用）+ 显式 move \|...\| 转移所有权”，源码层无需引入额外 own fn 关键字。编译器在前端/TIR 阶段对所有闭包执行全量静态逃逸分析：不逃逸闭包（如传给 sort\_by、map、task.scope 等同步/结构化调用）的捕获环境直接驻留调用方栈帧，零堆分配；发生逃逸（作为返回值、存入 Router/容器或交给 Supervisor.spawn\_detached）时，由编译器静态识别并自动将闭包环境分配托管至对应目标 MemManager（规则与 new T 一致，零捕获闭包退化为 8 字节裸函数指针），逃逸提升点与归属 mgr 同步回显至 keel inspect --format=json。逃逸闭包的捕获字段严格遵循第 3.3 节四向赋值矩阵与第 3.4 节 mgr-graph：禁止借用栈局部可变 struct 地址（要求显式 move 迁入目标 mgr），捕获的受管堆引用纳入 mgr-graph 持有图与 @mgr_policy 检查。高阶函数与闭包类型签名及统一 16 字节 ABI：为在单套 fn 关键字下精确表达闭包捕获状态的调用权限，Keel 按调用契约区分三档函数类型并形成单向子类型链 fn(A) B \<: fn mut(A) B \<: fn move(A) B：（1）fn(A) B（默认，只读可重入调用）：闭包环境仅含 @value 复制或只读借用，支持多次并发或重入调用（如 Router Handler、sort\_by 比较器）；（2）fn mut(A) B（独占可变状态调用）：允许闭包捕获并原地修改外层 mut 绑定，调用方须持有该闭包绑定的独占可变权限，禁止并发重入；（3）fn move(A) B（单次消费调用）：允许闭包在执行时按 move 转移并消费所捕获的独占资源或栈守卫，最多调用一次（如 spawn / spawn\_detached 入口签名）。在物理表示上，普通函数/闭包类型统一采用 16 字节胖指针 { env\_ptr, code\_ptr }（普通顶层函数或零捕获闭包自动以 env\_ptr \= null 零分配隐式擦除转换；因 code\_ptr 恒非零，Option[fn(A) B] 享受 code\_ptr \== 0 空位压缩保持 16 字节）；跨 C ABI 回调则使用显式 @extern(abi: .c) fn(A) B（8 字节裸函数指针，编译期静态拒绝传入带非空捕获的闭包）。所有函数类型均可正交前置 @may_suspend、@pure、@no_alloc 效果修饰。
* **并发继承与接管**：task.scope 子任务共享 DomainScope，deadline 取同一时钟域内较早截止，trace 分叉子 Span，总额度遵守上文合计约束。根 Supervisor 的后台任务不继承请求 deadline、budget 或 TaskFrame，改由 Supervisor 自身的接纳、预算、错误和关停协议管理（第 4.2 节）。
* **取消与清理边界、结构化取消树（CancelState）与同步原语 context 联动**：超时或取消在可取消挂起点通过标准 Result[T, E] 返回；可取消接口须规定相应错误集合及传播边界，不能向未声明错误通道的函数任意注入另一返回类型。
  * **结构化取消树（CancelState）**：\`TaskScope\` 内嵌轻量取消状态节点（包含原子取消状态标志位与挂起 \`WaitNode\` 唤醒注册链）。当执行 \`with (deadline: ...)\` 或 \`task.scope(...)\` 时，系统自动在栈帧压入子 \`TaskScope\` 并双向链接至父取消节点。所有标准库可挂起同步原语（\`Channel\`、\`oneshot\`、\`watch\`、\`broadcast\`、\`CoMutex\`、\`Semaphore\`、\`time.sleep\` 以及 \`select\` 的 \`canceled\` 分支）在挂起时\*\*自动订阅当前 \`context\` 的取消状态与 \`deadline\`\*\*，无需在业务函数签名中手动层层透传 \`ctx\`。
  * **显式屏蔽取消与外部触发取消**：在 \`defer\` 清理帧、日志刷盘或 \`SingleFlight\` 后台合并回源等确需脱离父取消约束的场景下，必须通过 \`with (cancel: .shielded(timeout: 5.sec))\` 显式派生隔离子作用域；对于由外部 HTTP/RPC 连接关停或管理员信号触发的异步取消，系统提供显式 \`CancelSource\` 对象并通过 \`with (cancel: src.token()) { ... }\` 挂入词法树，保持 \`context\` 在业务侧只读的铁律，\*\*静态禁止下游代码反向取消父级 \`context\`\*\*。
  * **可观测性与锁中毒联动**：同步原语在竞争挂起时，自动在 \`WaitNode\` 中关联当前 \`context.trace\` 的 \`span\_id\` 与剩余 \`deadline\`；\`MutexGuard\` 在当前 \`TaskScope\` / TCB 中维护非原子 \`shared\_write\_lock\_depth\` 计数，当挂起或计算期间触发受控 \`trap\` 时，运行时能精准填充 \`TrapInfo.holding\_shared\_lock \= true\` 并安全路由至 \`context.err.on\_trap\` 执行锁中毒标记。
  * **明确不纳入 context 的边界**：\*\*严禁将具体锁守卫（\`MutexGuard\`）或业务同步对象（\`Channel\`、\`DbTx\`）隐式塞入 \`context\`\*\*，确保锁的加解锁顺序与数据一致性边界在函数参数与词法作用域中保持 100% 显式可见。
* **已定案的 defer 清理契约**：Keel 仅保留**块级作用域 defer**（离开当前 { ... } 时按声明逆序 LIFO 执行），不引入 errdefer 关键字（事务回滚等仅失败场景优先使用幂等 defer tx.abort\_if\_uncommitted() 或作用域闭包）。defer 在声明行不提前锁死 mut 借用，仅静态禁止在退出前将捕获变量 move 走，实际借用在作用域退出点建立；defer 块内禁止未处理的 Result[T, E] 与 try 提前跳出（清理失败须在块内显式 catch \|\_\| {} 处理，不得静默覆盖主错误或跳过后续 defer；若回滚失败导致事务或连接协议状态不明，须将底层连接标记作废而不归还连接池）；清理期若再次触发 trap，须记录二次故障诊断，尽量继续执行不依赖该故障对象的剩余 defer 或升级隔离边界，绝不吞掉原始故障。取消触发的 defer 默认仍处于已取消态；关闭/回滚帧使用显式受控收尾预算，不能自动恢复全部业务权限。trap 清理期只允许故障诊断、资源归还或作废，不发起新业务分配，也不挂起等待外部网络 I/O。File.close()、Dir.close()、TcpStream.close() 及 AtomicFile.abort\_if\_uncommitted() 等资源关闭与清理原语在取消态 defer 中向 IoEngine 提交时，默认走受控收尾预算（等价 .shielded），确保父任务超时或取消后仍能可靠释放系统句柄与临时文件。
* **显式关闭与受控栈守卫边界（不开放用户隐式 Drop）**：Keel 不向普通业务类型开放自定义隐式 RAII Drop Trait——仅编译器与标准库内建栈守卫（如 MemManager 的 OwnerGuard、锁的 LockGuard）具备出栈自动释放语义且静态禁止 new 分配至堆 MemManager；所有业务与外部系统资源统一采用 @must_use + 显式幂等 close(mut self) + 块级 defer，从而保证 ArenaMgr.destroy() 纯批量 O(1) 复位无需遍历调用用户析构函数。with (trace: context.trace.span(...)) 产生的 Span 归为与 OwnerGuard/LockGuard 同级的编译器内建作用域守卫，离开 with 词法块（含正常返回、try 早退或 trap）时由编译器自动插桩调用 span.end(err\_opt) 记录耗时与错误状态，无需向用户开放自定义 Drop。
* **闭包捕获、调用模式与来源约束（Capture, Invocation & Provenance）**：
  * **整绑定捕获粒度（v0.1 保守基线）**：v0.1 按词法绑定整体追踪闭包捕获（读取 `p.left` 即视为对 `p` 建立只读捕获，与另一活跃绑定修改 `p.right` 冲突；数组下标与解引用同理）。诊断信息须保留具体投影路径（如“shared capture of `p` through `p.left` conflicts with mutation of `p.right`”），以便后续演进与开发者排障。
  * **最小权限推导与调用模式正交**：编译器从闭包体推导每个捕获绑定的访问需求（多次读合并为只读、`mut` 写入要求独占、转移所有权要求显式 `move`）。“将值 `move` 进闭包环境”与“调用时消耗该值”正交：若闭包仅在内部读取所捕获的已 `move` 值，仍可具备共享调用模式 `fn(A) B`；仅当闭包体向外移出或消费捕获值时，才要求单次消费模式 `fn move(A) B`。嵌套闭包只能从外层环境继承权限，创建内层闭包不得延长输入借用、提升 `@view` 或静默转移所有权。
  * **跨挂起点栈视图禁令与逃逸检查**：在每个 `@may_suspend` 挂起点，若源自栈帧的 `@view`（如 [标准库规范 §7.1](keel_v0.1_stdlib_spec.md#71-stdnetstdnetdns-%E4%B8%8E-stdnettls) 中 `TcpStream.split` 拆分出的 `@view` 读写半部）或借用该 `@view` 的闭包在恢复后仍处于存活状态，编译器必须静态拒绝（“view from parameter `buf` is used after this wait”）；挂起前最后一次使用则合法。同时独立禁止闭包返回、存入长命容器或交给跨作用域任务时超出其捕获借用的生命期（`task.scope` 内受控并行仍须遵守上述跨挂起规则，`Supervisor` 脱离任务还须满足第 4.2 节与第 3.5 节跨任务/管理器边界）。
  * **表示与诊断要求**：普通调用按调用点传递 `ContextFrame`；零捕获直接调用可降级为瘦入口，具象化一等 Keel 可调用值统一采用 16 字节胖指针并保留空位压缩（详见 [ABI 规范 §2](keel_v0.1_compiler_abi_spec.md#2-keel-%E5%86%85%E9%83%A8%E8%B0%83%E7%94%A8%E7%BA%A6%E5%AE%9A%E9%9A%90%E8%97%8F%E6%93%8D%E4%BD%9C%E6%95%B0%E4%B8%8E%E6%89%80%E6%9C%89%E6%9D%83%E8%BE%B9%E7%95%8C)），C 回调须使用瘦入口或受控跳板。诊断须明确指出绑定名、捕获位置、来源/效果要求（如“calling this closure may suspend in a non-suspending caller”）及冲突点（参见第 5.2–5.3 节与 [文法规范 §3.4 / §3.6](keel_v0.1_grammar.md)）。
* **带标签字面量求值协议（Tagged Expression Evaluation）**：
  * 编译器前端将带标签插值字面量统一扫描为由有序字面量片段、插值空洞（hole）表达式、可选格式说明及源码跨度组成的类型化插值 IR；**词法扫描与类型检查阶段绝不求值任何空洞表达式**。
  * v0.1 封闭内置标签注册表，由各标签归属模块定义求值策略：`f"..."` 按源码从左到右对每个空洞**严格求值一次**并在首个格式化或写入失败处立即中止（见 [标准库规范 §3.1](keel_v0.1_stdlib_spec.md#31-stdcore-%E6%9C%80%E5%B0%8F%E9%A2%84%E5%AF%BC%E5%85%A5%E9%9B%86%E4%B8%8E-stdmeta-%E7%BC%96%E8%AF%91%E6%9C%9F%E5%8F%8D%E5%B0%84)）；`sql"..."` 将类型化参数表达式交由 `std.sql` 绑定（参数值绝不拼入查询文本）；`log"..."` 将未求值空洞交由 `std.obs`，仅在日志级别启用时求值并执行 `SecretBytes` 脱敏检查；`cmd"..."` 将词边界与整词空洞交由 `std.os.process` 降级为 `argv`（词法规范见 [文法规范 §2.2](keel_v0.1_grammar.md#22-%E8%AF%8D%E6%B3%95%E5%8D%95%E5%85%83%E4%B8%8E%E8%87%AA%E5%8A%A8%E6%8D%A2%E8%A1%8C%E7%BB%88%E6%AD%A2asi)）。
  * 效果传染规则：`@no_alloc` 格式化调用要求写入器、格式化器与**所有空洞表达式**均满足 `@no_alloc`；`@pure` 调用额外要求上述全部环节满足第 5.3 节纯度证明。

### 5.2 故障模型：结构化错误与受限 trap 恢复

可预期失败通过返回值表达；不引入通用业务 throw/catch。非预期缺陷进入专门的 trap 路径，其清理与恢复范围必须由运行时契约限定。

1. 1\. **可预期错误（Result[T, E] 与错误集合拓宽）**：`Result[T, E]` 为预导入一等代数类型（与 `Option[T]` 完全对称，不再提供 `E!T` 前缀语法糖），支持 `Result[Resp, DbErr | AuthErr | RedisErr]` 错误联合并在 `try` 处无损子集拓宽。错误联合满足无序幂等集合等价（\`A \| B\`、\`B \| A\` 与 \`A \| A\` 规范化为同一类型身份写入 \`.bmeta\`）；当联合内多个错误枚举存在同名变体（如 \`.Timeout\`）时，无前缀简写静态报错并要求显式限定（如 \`OrderErr.Timeout\`）消歧；入口层可收口为具有明确有效期和保留策略的 AnyError。错误联合底层表示、双层 match 与 AnyError 跨池安全归属：（a）确定性判别式 ABI：规范化错误联合 E1 \| E2 \| ... 按各成员类型的完整包限定身份（(pkg\_name, fingerprint, major, type\_path)）字典序排序去重，在已知封闭集合内使用紧凑 16 位局部序号判别式 + 最大成员对齐载荷槽位（try 拓宽仅执行编译期静态序号映射表转换，零堆分配；共享泛型与动态装载边界通过各错误类型的 64 位稳定 TypeId 见证表对齐）；（b）双层穷尽 match：对错误联合值 err 执行 match 时，既支持按成员错误类型分支提取（如 DbErr(e) \=\> ...、OrderErr(e) \=\> ...），也支持对联合内无重名的变体直接简写匹配（存在同名变体时强制写 OrderErr.Timeout 消歧）；（c）AnyError 与 .ctx(...) 跨请求 Arena 安全生命周期：应用边界收口类型 AnyError（及附加冷路径排障上下文的 .ctx(...) 链）内部采用与 String / Bytes 一致的“小错误 SSO 内联 + 大上下文链不可变 ARC 引用计数缓冲（计入创建点 context.budget，生命周期独立于局部短命请求 ArenaMgr）”表示，静态禁止直接挂载普通可变受管 struct 引用，从而物理保证当子作用域或单请求 ArenaMgr.destroy() 退出并向上层 ErrorManager.on\_err 返回错误时绝不发生悬垂内存访问。
   * **不可降级的错误消费硬规则**：未处理的 Result[T, E] 不得静默丢弃，违反者属于编译器与 keel check 均须拒绝、不能通过 lint 属性压制的语言错误。let \_ \= fallible() 或仅改为一个未读取的具名绑定均不能绕过检查。
   * **结果责任随值流转移**：每条可达的正常执行路径在作用域退出、覆盖旧值或其他隐式丢弃点，当前仍承担的责任须已完成，或已按语言认可的类型与资源规则转移给接收方；函数名称或注释不构成免除依据。合法返回、传参和存储可以转移责任；复制、聚合、闭包及析构的组合规则须与值语义共同定义，不预定统一的线性类型实现，也不承诺结果最终必被消费。已确认成功的 T 不再承担错误消费义务，仍遵守自身资源规则。
   * **有意忽略必须显式表达**：Keel 不再额外引入 `discard_err(...)` 原语，有意忽略预期错误统一使用显式 `catch |_| {}` 表达：对 `Result[void, E]` 写 `fallible() catch |_| {}`；对带成功载荷的 `Result[T, E]` 写 `let _ = fallible() catch |_| {}`（先经 `catch` 显式消费错误，再按普通类型清理规则丢弃成功载荷）。检查器及 Agent 自动修复不得为消除诊断而自动插入吞错操作。
2. 2\. **非预期缺陷（受控 trap 与升级边界）**：
   * 越界、除零与显式 panic 等受控缺陷可触发统一 trap。该机制不等于对任意内存破坏或不可信原生代码提供沙箱隔离，FFI 与运行时边界须明确。
   * 运行时可用显式清理记录处理 trap，而不依赖通用异常展开。故障任务中的清理代码遵守第 5.1 节的模式限制，可登记取消、逻辑作废与责任交接，不挂起等待外部网络 I/O；在途操作的终止确认及迟到回调仍由受控运行时收尾机制负责，并受独立资源上限和升级协议约束。交给 Supervisor 的仅是既有退出义务，不恢复失败的业务流程。部分修改的共享状态、事务或协议状态不明的连接不能仅靠丢弃内存恢复；需规定清理顺序、再次失败及升级到 Worker/进程隔离的条件。恢复延迟按限定负载测量，不承诺任意故障都在数微秒内恢复。从整体异常流视角，Keel 采用“业务内部显式 ADT（Result[T, E] + try）+ 协程/管理器边界由 ErrorManager（on\_err / on\_trap）统一接管”的分层模型，兼顾局部可读性与顶层受控兜底。普通受控 trap（如越界、除零、单请求子 Arena 超配额）默认仅熔断并回收当前单协程，交由 ErrorManager.on\_trap 兜底而不影响同进程其他协程；仅当 trap 发生在持有跨协程共享写锁期间（可能破坏共享状态，触发锁中毒 Lock Poisoning）或清理期发生不可恢复二次故障时，才按策略升级为标记锁中毒或优雅重启当前 Worker。
3. **模式匹配语义、守卫借用提交与覆盖度检查（Pattern Testing, Binding Commitment & Coverage）**：
   * **结构、切片与或模式契约**：配合 [文法规范 §3.6](keel_v0.1_grammar.md#36-%E6%8E%A7%E5%88%B6%E6%B5%81%E6%A8%A1%E5%BC%8F%E5%8C%B9%E9%85%8D%E4%B8%8E%E8%A1%A8%E8%BE%BE%E5%BC%8Fpratt-%E8%A7%A3%E6%9E%90) 的具名字段模式（`Point { x: a, y: b }`，要求全字段或显式 `..`）、切片模式（`[]`、`[head, ..]`、`[first, .., last]`，v0.1 至多一个未命名 `..` 剩余段且不分配新切片）与或模式（`p | q`）：或模式各分支必须绑定完全相同的变量名集合、归一化类型与访问模式（如 `[] | [x, ..]` 静态报错）；静态禁止重叠 `move`、穿透借用存储的 `move` 及破坏所有者状态机规则的解构提取。
   * **守卫（Guard）临时只读借用与延后提交**：匹配分支先测试模式形状并建立**临时只读借用**，再对首个命中的分支求值一次 `if` 守卫表达式；守卫内禁止挂起、修改被匹配存储或消费临时绑定。若守卫失败，立即释放临时借用并继续尝试下一分支（绝不留下部分移动的被匹配值）；仅当守卫成功时，才正式提交分支体所需的 `move` 与独占 `mut` 绑定。
   * **可用性与穷尽性（Usefulness & Exhaustiveness）**：基于构造器、字段乘积、受支持标量域及切片长度分区计算穷尽性与不可达分支。**带守卫分支不对后续分支贡献穷尽覆盖度**（例如 `Some(x) if positive(x), None` 仍要求补充无守卫 `Some` 分支），而先行的无守卫全覆盖分支会使后续带守卫分支被判定为不可达（如 `Some(_), Some(x) if positive(x), None` 第二分支不可达）。普通 `let` 要求不可反驳（irrefutable）模式，`if let` 允许可反驳模式；穷尽性检查失败须输出缺失反例见证（witness）。（Stage-1 自举初始子集参见第 12.2 节与 [标准库规范 §12.2](keel_v0.1_stdlib_spec.md#122-%E5%AF%B9%E9%BD%90%E8%AF%AD%E8%A8%80-mvp-%E7%9A%84%E5%9B%9B%E9%98%B6%E6%AE%B5%E6%A0%87%E5%87%86%E5%BA%93%E4%BA%A4%E4%BB%98%E8%B7%AF%E7%BA%BF)。）

### 5.3 副作用管控：观测纯度与确定性仿真测试

效果设计采用局部推导、公共摘要与显式约束组合。源码不必处处列出效果标签，但编译器必须追踪真实效果，供跨包检查、Agent 查询、增量失效与运行时装载使用。

* @pure（观测纯度）：允许局部可变计算，但须约束对外部状态、I/O、时钟、随机源及未证明纯度的 FFI 的访问。@pure 是运行期效果契约；能否 comptime 执行还取决于输入已知、操作受支持、宿主与目标语义以及求值预算，不能自动等同。 泛型或动态分派调用的纯度须由 Trait 等公共效果契约证明，不能从接收者是 value 类型或某个当前实现纯净直接推导。格式化、字符串拼接及其内部保留/分配同样需要明确契约，@pure 与 @no_alloc 的区分不构成隐式绕过 context 禁读规则的许可。
* @no_alloc：必须定义其禁止的分配范围，并沿调用链、动态分派和 FFI 摘要检查。不能只禁止 context.alloc 而遗漏 Manager、容器、隐式转换或运行时辅助分配；栈扩容、日志与清理路径是否受约束需在正式规则中明确。
* 包级能力清单：在 keel.mod 声明并限制 net、fs、env 等能力，通过可信入口及传递调用检查执行。未知 FFI、不安全代码、动态加载模块与原生系统调用是必须声明的信任边界；清单不能单独构成任意第三方原生代码的安全沙箱。
* 确定性仿真：建立可控的 SimRuntime，将调度顺序、逻辑时间、随机数、I/O 完成与故障注入纳入同一模型。替换 SimIo 与 SimClock 只是其中一部分；重放需绑定输入、种子、事件轨迹和源码版本。真实线程竞态、操作系统及 FFI 行为仍需独立验证。（方法参考\[7\]。）
* **标准数值与整数溢出语义（遵循 IEEE 754-2008 并参考 Rust）**：固定位宽整数（\`i8\`–\`i128\`、\`u8\`–\`u128\`、\`isize\`/\`usize\`）禁止隐式宽窄或有/无符号转换（统一采用显式无损转换或可失败检查转换）；浮点类型 \`f32\`/\`f64\` 遵循 IEEE 754-2008 \`binary32\`/\`binary64\` 标准（见参考\[22\]）。常规整数算术（\`+\`、\`-\`、\`\*\`、\`/\`）在 Debug 原生轨道与 Release AOT 全模式统一执行溢出检查并在溢出时触发受控 \`trap\`（对齐第 7.4 节跨执行模式一致语义），同时参考 Rust 标准库提供显式 \`.wrapping\_\*\`、\`.saturating\_\*\`、\`.checked\_\*\`（返回 \`Option[T]\`）与 \`.overflowing\_\*\` 方法族供哈希、加密等底层算法显式选用（见参考\[23\]）。整数除零、有符号最小负数除以 -1（如 \`i32.MIN / -1\`）以及移位位数越界（小于 0 或大于等于位宽）在 Debug 原生轨道与 Release AOT 全模式均统一触发受控 \`trap\`，在 \`comptime\` 求值期统一作为编译期错误拒绝；浮点 \`==\` 遵循 IEEE 754 语义（\`NaN \!= NaN\`、\`-0.0 \== +0.0\`），全序比较与排序由标准库 \`.total\_cmp\` 提供。

```
@pure fn calc_discount(price: Cents, vip_level: u8) Cents {
    let mut rate = if vip_level >= 3 { 85 } else { 95 }
    if price >= 100_00 { rate -= 5 }
    return price * rate / 100
}

fn settle_order(mut tx: DbTx, order_id: u64) Result[Receipt, OrderErr | DbErr] {
    let order = try tx.get_order(order_id)
    if context.clock.now() > order.expire_at {
        context.trace.warn("order expired", (id: order_id))
        return OrderErr.Expired
    }
    let final_price = calc_discount(order.amount, order.vip_level)
    try tx.deduct_balance(order.user_id, final_price)
    return Receipt { order_id: order.id, paid: final_price }
}
```

设计要求：正常失败、取消与 trap 使用不同路径，但共享明确的资源清理责任。事务提交/回滚、I/O 取消确认和对象保留必须形成可检查协议；自然语言说明、日志和超时设置均不能替代这些义务。

## 6. 抽象体系与编译期元编程：Trait、共享泛型与 comptime

### 6.1 统一泛型语义与多态调用

以 Trait 表达能力契约，以类型元数据及 Witness Table 支持共享泛型。Debug 原生轨道与 Release AOT 采用相同语义，优化模式只改变实现策略，不能改变所有权、错误、效果与清理行为。
泛型参数与关联类型：多种输入关系可用 trait From[T]，由输入决定的输出可用关联类型，例如 Service[Req] 中的 Resp 与 Err。需要定义实现一致性、重叠实现、约束解析及公共契约变化规则，避免 Agent 依赖模糊的候选选择。v0.1 Trait 实现一致性（孤儿规则）：仅 trait 定义所在包或目标类型定义所在包有权声明对应的 impl Trait for T；静态禁止存在歧义的重叠实现与隐式特化择优，实现归属及关联类型约束统一写入 .bmeta 摘要，并在第 7.4 节运行时动态模块装载阶段执行同一冲突拒绝检查，确保任意导入顺序、链接顺序与 Debug 原生轨道与 Release AOT 分派结果唯一确定。
常量泛型（Const Generics）与定长值数组（\[N\]T）：支持在类型、Trait 与函数中声明编译期常量泛型参数（语法如 struct FixedVec[T, const N: usize] 或 fn zeros[const N: usize]() \[N\]u8），常量参数类型严格限定为基础整数（usize、u8–u64、i8–i64）、bool 与 char（禁止浮点与堆分配类型）。为保持 LL(1) 无回溯解析、可判定类型合一及共享泛型兼容，v0.1 类型实参位置仅允许字面量、具名 const 常量或外层单个 const 泛型标识符，不在类型签名中引入任意算术表达式（如 \[N + 1\]T 依赖类型求解，复杂静态容量计算统一在 comptime 函数内完成）。在 ABI 上，const N 直接作为标量值写入共享泛型 TypeMetadata 描述符（普通动态索引代码可共享同一份机器码，仅在需要精确栈帧内联尺寸的 \[N\]T / FixedVec[T, N] 布局处按 N 实例化尺寸）；当 T 为 @value 时，定长数组 \[N\]T 自动具备 @value、Eq/Hash（无浮点时）与 CopyFrom 性质。
* **受限常量实参身份、替换与推导（Const Value Identity, Substitution & Inference）**：
  * 每个通过形参类型校验的常量实参获得规范身份 **`(declared_scalar_type, canonical_scalar_value)`**：同一声明标量类型下不同合法拼写（如 `0x10`、`16` 或值为 `16` 的具名 `const`）特化为同一身份；不同标量类型保持区分。非常量标识符、越界值、负数数组长度及 `N + 1` 类表达式一律在代码生成前静态拒绝，非法数组尺寸/布局亦在分配或代码生成前报错。
  * 常量实参沿嵌套声明与 `[N]T` 替换；仅当存在精确结构证据（如实参 `[4]T` 匹配形参 `[N]T` 且所有出现位置一致）时才推导省略的常量参数，缺失证据须显式传参，v0.1 不执行代数方程求解。
  * **跨包特化键**：由定义声明的稳定身份与接口修订号、有序规范类型/常量实参及目标 ABI 档案共同构成（参见 [ABI 规范 §1](keel_v0.1_compiler_abi_spec.md#1-%E7%9B%AE%E6%A0%87%E6%8F%8F%E8%BF%B0%E7%AC%A6%E8%A7%84%E8%8C%83%E7%BC%96%E7%A0%81%E4%B8%8E%E5%85%BC%E5%AE%B9%E6%80%A7%E6%8C%87%E7%BA%B9)）；局部符号序号、源码拼写与并发工作线程顺序均不得进入特化键。公开签名所需的常量参数类型、值及其依赖项须写入 `.bmeta`。表达式后缀位置的括号消歧边界见 [文法规范 §5.1](keel_v0.1_grammar.md#51-%E5%85%AD%E5%A4%A7%E9%9B%B6%E6%AD%A7%E4%B9%89%E6%8A%A4%E6%A0%8F)。
受控运算符 Trait 与三层显式类型转换协议：（1）封闭运算符重载：Keel 仅允许通过实现 std.ops 预定义标准 Trait 重载固定算术、位运算与下标操作符——包括值运算 Add / Sub / Mul / Div / Rem / Neg、BitAnd / BitOr / BitXor / Not / Shl / Shr（面向 Decimal、Money、向量/矩阵等数值领域类型，强制保持与基础算术一致的绑定优先级，静态禁止用户发明自定义操作符符号；字符串与字节切片拼接专用 ++ 运算符以杜绝 + 的数值/文本歧义，相等与全序比较统一复用第 6.1 节 @pure 的 Eq 与 Ord Trait），以及容器下标访问 Index[Idx]（fn index(self, idx: Idx) Self.Output）与 IndexMut[Idx]（fn index\_mut(mut self, idx: Idx) mut Self.Output，越界在全模式统一触发受控 trap，并在借用返回元素期间冻结容器自身的结构性扩容/删除；明确不引入 Rust 式隐式 Deref 自动解引用强制转换链，确保方法解析对人类与 AI Agent 100% 局部透明）；（2）三层显式转换契约：禁止任何隐式数值宽窄或符号转换；关键字 as 严格收窄为底层标量截断/位扩展/浮点-整数强转（如 x as u32）及 unsafe 块内的裸指针转换；跨业务类型或小位宽向大位宽的编译期保证无损转换统一实现 @pure trait From[T]（自动获得对称 .into[U]() 辅助方法，如 i64.from(qty)）；可能越界或解析失败的窄化/跨格式转换统一实现 trait TryFrom[T]（type Err; fn try\_from(v: T) Result[Self, Self.Err]）。
**共享 ABI 基线与默认效果极性**：除方法入口外，共享泛型还传递类型身份、大小、对齐、参数/结果约定及编译器内建移动/引用计数释放操作（TypeMetadata 与 ValueOps，参考\[5\]）。在效果极性上，无阻塞观测/分配能力（如 context.trace）与挂起能力（may\_suspend）解耦：未加修饰的普通 Trait 方法、dyn Trait 与函数类型 fn(A) B 默认不挂起（non-suspending），可能挂起等待 I/O 或调度的抽象接口方法须显式标注 @may_suspend；标准库基础值契约 Eq、Hash、Ord 与 Display 的核心方法统一强制 @pure 契约。
impl Trait：普通泛型默认采用共享函数体与字典传参。已知具体类型且性能收益合理时可特化；运行时可链接模块应保留支持未知类型的共享入口。封闭世界 AOT 只有在证明入口不可达时才可删除，Release 不保证消除所有间接调用，Debug 也并非绝不生成类型专用代码。
dyn Trait：借用态动态多态可采用数据指针与见证表引用表示，但借用有效期、关联类型绑定及动态可调用方法集合必须先有语义规则；具体宽度与表示属于 ABI。dyn Trait 与 own dyn Trait 统一采用 16 字节胖指针 ABI { data\_ptr, vtable\_ptr }，因 vtable\_ptr 恒非零，Option[dyn Trait] 与 Option[own dyn Trait] 均享空位压缩（None 编码为 vtable\_ptr \== 0，保持 16 字节）。
own dyn Trait：表示持有态动态多态及相应清理责任，可用于异构容器。持有不等于“分配在当前请求 Arena”；存储选择、移动、析构和长期保留必须符合第 3 章协议。own dyn Trait 内存终生归属创建它的 MemManager（vtable 携带 TypeMetadata 与 Layout），在 GlobalSlabMgr/PoolMgr 中移除时走 free\_raw，在 ArenaMgr 中保持 O(1) 批量复位；凡携带 @must_use 外部资源清理义务的类型，静态禁止隐式装箱进未继承 Closer 的 own dyn Trait，须由 Trait 继承 Closer 并由容器显式循环关闭。
* **dyn 转换与动态可调用方法集（Dyn Conversion & Callable Method Set）**：
  * **转换准入**：构造 `dyn Trait` / `own dyn Trait` 时，必须存在无歧义的合规实现、满足全部 Trait 约束、完成关联默认解析并绑定所有在擦除接口中存活的关联类型；方法签名比较前先归一化投影类型。v0.1 要求动态可调用方法集至少包含 1 个方法。
  * **准入与排除方法集**：准入具备固定擦除调用签名的只读（`self`）与独占可变（`mut self`）接收者方法（含通过相同检查的默认方法），完整保留 `@may_suspend`、接收者权限与来源契约；返回关联于输入的 `@view` 仅在擦除后仍可表达并校验其来源与生命期时方予准入。静态排除静态方法、v0.1 消费接收者（`move self`）、方法级泛型（如 `fn map[T](...)`）、参数或返回值中的裸具体 `Self`（如 `fn clone(self) Self`）以及未绑定关联投影（如未绑定 `Item` 时返回 `Self.Item`）；被排除方法在具体类型上仍可正常调用，虚表仅按版本化元数据顺序发射准入方法槽位（物理表示与调用见 [ABI 规范 §2](keel_v0.1_compiler_abi_spec.md#2-keel-%E5%86%85%E9%83%A8%E8%B0%83%E7%94%A8%E7%BA%A6%E5%AE%9A%E9%9A%90%E8%97%8F%E6%93%8D%E4%BD%9C%E6%95%B0%E4%B8%8E%E6%89%80%E6%9C%89%E6%9D%83%E8%BE%B9%E7%95%8C)）。
  * **诊断区分**：编译器诊断必须明确区分实现不合规、缺失关联类型绑定、被排除方法不可动态调用、接收者权限冲突（如经由只读借用调用 `mut self` 方法）及 `@may_suspend` 效果违例。
泛型辅助方法：仅当辅助方法不可被单独重写且只依赖可擦除的核心接口时，才可静态编译为调用 dyn 核心的扩展函数。涉及 Self、泛型要求、关联类型或特殊返回布局的方法需单独规定动态调用方式；不支持的形式应明确报错，不能概括为自动消除所有对象安全限制。

### 6.2 类型化注解与受控 comptime 反射

元编程优先采用类型化注解与结构化反射，生成结果继续进入普通语义检查。派生器应能查询类型结构，但不获得任意修改解析器或绕过安全规则的能力。
类型化注解：@json(rename: "user\_id") 中的 json 由有类型的声明定义，参数与字段名由编译器验证。注解是否需要运行期保留由显式元数据策略决定，不笼统承诺全部注解零存储。Keel 将编译器内建注解（@value、@pure、@no_alloc、@mgr_policy、@cfg、@preview、@must_use、@deprecated、@allow、@test、@doctest）与用户自定义 comptime 注解（如 @json、@orm）统一在同一套小写蛇形 @name(...) 语法之下，全部面向编译期检查与派生，无运行期动态代理魔法。已启用声明上的未知注解名或非法注解参数一律作为编译期错误拒绝；编译器内建注解名受保留保护，用户自定义 comptime 派生不得绕过编译器验证自行授予 @value、@pure、@no_alloc 等安全属性保证。
**统一注解处理管线次序**：同一声明上的多枚注解严格按固定阶段处理：（1）@cfg(...) 条件裁剪先行求值，未命中目标配置的声明仅完成基础语法解析以供格式化工具处理，直接跳过后续注解展开与平台符号检查（区别于第 8.2 节两侧均做类型检查的业务 if build\_cfg 分支）；（2）@preview(...) 特性门禁校验，须由当前包 keel.mod 与工具链显式开启并记入 .bmeta 与构建身份，依赖包启用预览特性不会隐式向未开启该开关的调用方开放实验语义；（3）登记编译器内建属性，随后按声明顺序执行用户 comptime 派生展开，并对展开后的代码重新执行完整的类型、借用与 @value/@pure/@no_alloc 语义核验。
声明处派生：具体类型可在声明所在包生成可复用函数，下游按符号链接。依赖未知泛型 T 的字段、布局或常量时，必须在共享算法、实例化派生与特化之间明确选择；不能承诺所有反射只展开一次。 依赖未知类型实参的 comptime，不能仅凭普通共享入口承诺支持任意后加载类型。类型专用部分须由提供类型的模块预生成并经派生函数或见证入口提供，否则声明构建期实例化要求并限制调用范围；不把运行时编译作为隐式前提。
反射构造示意（meta.builder、init 与 finish 均为候选 API）：

```
@value struct orm {
    col: Option[String] = None,
    pk: bool = false,
}

trait TableRow {
    comptime fn table_name() String

    // 示例简化了标识符规则；正式派生器须校验列名、表名与主键数量。
    comptime fn select_by_pk_sql() String {
        let mut cols = ""
        let mut pk_col = "id"
        for i, f in meta.fields[Self]() {
            let tag = f.attr[orm]() orelse orm{}
            let cname = tag.col orelse f.name
            if i != 0 { cols = cols ++ ", " }
            cols = cols ++ cname
            if tag.pk { pk_col = cname }
        }
        return "SELECT " ++ cols ++ " FROM " ++ Self.table_name() ++ " WHERE " ++ pk_col ++ " = $1"
    }

    // 字段顺序已知时生成解码；失败须清理已初始化字段。
    fn decode(row: WireRow) Result[Self, DbErr] {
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
* **.bmeta 公共摘要**：包含导出签名、规范化类型身份与布局依赖、参数访问方式、返回值来源、错误集合、效果/能力及资源协议。可缓存传递类型闭包以减少重复读取，但复制 C 的布局到 B 并未消除 B 对 C 的真实依赖；相关改变仍须正确失效。文档注释、结构化示例与面向 Agent 的符号说明存入随包分发的独立伴生文件 .bdoc，绑定包版本、目标配置、工具链版本与 .bmeta 的规范化语义指纹。语义指纹排除纯文档文字及非语义源码位置；物理拆文件本身不保证所有元数据字节不变。文档、源码映射、调试信息与 doctest 依赖分别跟踪，具体失效规则见第 9.1 节。
* **依赖决议、keel.lock 与多主版本并存**：采用最小版本选择（MinVer），与内存章节的可变值语义分开称呼。keel.mod 声明直接依赖的同主版本最低兼容版本及包级能力白名单（Capability Manifest），工具链配对生成 keel.lock 记录精确解析版本与内容哈希（常规构建与 CI 默认严格按 keel.lock 执行可复现构建，依赖升级须显式运行 keel mod update）。不同主版本（如 v1 与 v2）具备独立包身份与符号命名空间，允许在同一依赖 DAG 中安全并存；同一主版本内由 MinVer 收敛至唯一版本。build.keel 按第 8 章声明构建图；图构造与步骤执行分别约束宿主访问，源码、工具链、目标、选项、派生器及显式输入统一进入可复现构建指纹。

### 7.2 编译流水线与开发 / 生产策略

1. 前端解析、类型求解与派生：源码形成可增量更新的语法树及符号图；类型查询与受限 comptime 按依赖求值，生成代码重新接受语义检查，并保留字段、注解和派生规则的来源映射。解析算法依据实际文法选择。
2. 共享核心表示（TIR）：承载类型、所有权/借用、资源清理、错误及效果信息，成为检查器与执行后端的共同依据。分支合流、循环、别名和跨调用摘要需要控制流与数据流分析，不承诺一次线性扫描完成全部验证；每项规则应有接受与拒绝的最小例子。
3. 依赖指纹：分别记录公共契约、编译期语义和实际消费的实现依赖。函数签名不变仅在调用方未依赖其效果变化、派生结果、内联体、特化体或其他实现事实时，才可能截断重新检查或编译。缓存失效依据真实依赖图。
4. 开发与生产采用相同检查规则：

| 编译维度 | 开发轨道（极速 Debug 原生编译） | 生产轨道（AOT / 优化构建） |
| :---- | :---- | :---- |
| 泛型处理策略 | 以共享泛型为基线，按需要生成专用实现 | 按类型信息与收益预算特化，保留必要共享入口 |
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

验证原则：首先保证失效正确，再测量解析、检查、comptime、代码生成、链接与启动的耗时。共享泛型、并行查询及缓存是可评估的策略，不预设某类编译架构违背物理规律，也不将绝对 50ms 作为未限定工作负载的保证。LLVM 属性的准确含义以官方语义为准，不能由 MVS 标签直接推出\[9\]。

### 7.4 极速 Debug 原生轨道、运行时链接与 Release AOT

取消独立运行期 Program VM（仅保留受限编译期 comptime 求值器），开发态通过极速 Debug 原生轨道直接生成机器码，与 Release AOT 共享同一套 TIR、类型布局、调用约定与数值/错误处理语义，彻底消除 VM↔AOT 混合调用桥接开销。
Debug 原生轨道与 Release AOT 必须对齐类型身份、数值及溢出规则、布局、调用约定、所有权交接、错误、取消与清理语义。调试信息、动态分派与闭包表示需保持一致，优化模式仅改变生成指令的效率，不改变源码语义。
运行时装载模块前验证格式、版本、目标 ABI、依赖身份、能力需求与公共契约。导出接口含共享泛型入口及必要见证信息，使调用方不必预知所有具体类型。实际符号解析和重定位机制按目标平台设计。
首版建议采用只增加模块、不重定义已绑定符号、类型身份或 Trait 实现的链接规则，冲突时拒绝装载。允许后加载实现的开放边界不能把当前已知实现集合当成全部实现；保留通用分派，已知具体类型仍可局部特化。ABI 校验本身不证明任意原生机器码安全，可信编译或隔离边界需显式声明。
模块卸载需要确认活跃帧、闭包、函数指针、对象的析构/见证表和其他代码引用均已释放。v0.1 可暂不支持卸载与在途热替换；不能把重新启动 Worker 当作已经实现这些能力。
**extern "c" FFI 与 unsafe 最小互操作契约**：v0.1 原生互操作聚焦目标平台标准 C ABI（extern "c"）与显式布局标量/@repr(c) 结构体，切片与字符串跨边界传递须显式拆分指针与字节长度并在调用期间维持活跃借用保活；可能阻塞内核线程的遗留 C FFI 调用须通过专用阻塞卸载线程池（如 ffi.offload\_blocking 或 @extern(abi: .c, blocking: true)）脱离协程调度器工作线程并在原生系统栈上执行；非阻塞常规 C FFI 调用默认经安全跳板切换至当前 Worker 原生系统栈以防撑爆协程栈；C 侧分配的内存须通过配对的外部释放函数封装于受管资源句柄的 close/defer 中归还，严禁混入 Keel MemManager 内存池直接回收；严禁 Keel trap 或外部异常跨越 extern "c" ABI 边界栈展开（边界处捕获异常直接转为受控故障隔离或进程中止）；外部原生线程未显式挂接运行域前不得直接访问协程 context；unsafe 块仅局部放行裸指针解引用、extern "c" 关联调用与底层布局原语，不关闭块外类型、初始化与借用检查，动态装载模块同样禁止隐式运行期全局构造函数。

## 8. 声明式构建系统：keel.mod 与 build.keel

### 8.1 可编程构建图与可验证输入

Keel 选择用本语言编写构建逻辑，以复用类型系统、IDE 与诊断设施。核心问题是输入和副作用能否被完整追踪。Cargo 的构建脚本通过文件、环境等变化声明控制重新执行\[14\]；遗漏输入可能导致应重建产物被错误复用。Keel 因此将图描述与步骤执行分开，分别约束输入、权限及缓存行为。
借鉴 Zig Build System 的步骤图与类型化构建接口\[10\]，build.keel 描述 Step DAG，调度器执行选定目标的依赖。Keel 拟进一步约束图构造与步骤执行环境；可复现性必须由输入闭包、工具身份及隔离共同保证，不能仅由“使用受限构建求值器”推出。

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
**受控构建步骤**：纯 Keel 构建及代码生成工具默认使用 BuildDomain 能力白名单，约束所有宿主调用、导入、动态模块、间接入口及 FFI。文件访问经声明的 LazyPath 视图；时间、随机、环境及外部进程不得成为隐式输入，确需使用时须按执行契约显式提供，否则拒绝。Linux、macOS 与 Windows 的一致性由共同语义和跨平台测试验收，不由机制名称自动保证。
**Linux 原生步骤**：使用明确配置的 Namespace 及文件、网络、环境限制，检查所需机制可用性，并验证工具运行依赖与可见输入。隔离不可用时明确失败，或按声明转为非缓存本地任务，不能静默降低保证。沙箱运行成功不等于输入闭包完整或结果确定；进入共享缓存还须满足完整步骤身份、执行契约和可信来源策略。\[11\]
**本地缓存同样要求正确输入**：macOS 与 Windows 首版可用临时工作目录和环境白名单运行原生工具，但这些措施本身不封闭宿主输入。无法满足缓存契约的步骤每次重新执行，可保留内容对象与日志，不得复用历史 Action Cache 结果来跳过执行。满足完整输入追踪及执行契约后才允许本地缓存复用，共享远程缓存另需满足隔离与信任要求。\[11\]

4. LazyPath 表达来源、生成文件及依赖，不证明工具只读取这些输入。可缓存 Step 只读声明输入，只写声明输出及临时目录，源码保持只读；传递导入、头文件、目录清单和动态发现依赖须在命中前纳入或验证。步骤键覆盖输入内容/路径、工具及运行依赖、参数、显式环境、工作目录语义、host/target、CPU/ABI、sysroot、选项、输出声明与相关执行策略。输入快照应与执行一致，失败或取消不发布不完整产物。\[11\]

可缓存构建与运行任务分开：编译及受控代码生成在满足缓存契约时可缓存；启动服务、交互命令和外部状态任务必须明确为不可缓存，缓存命中不能代替本次执行，依赖的编译产物仍可复用。任务权限单独声明；无法封闭或验证输入的任务不得复用本地或远程 Action Cache 结果，保留 CAS 内容对象不代表允许跳过执行。

5. 交叉编译区分 host 与 target：代码生成器为 host 构建，若输出依赖目标布局，须显式接收 target 信息。目标产物仅在本机兼容或配置了 runner 时运行。集成工具链可减少配置，但仍须匹配目标后端、链接器、头文件、sysroot、运行库及第三方依赖；静态链接按目标验证，生成可执行文件与封装容器镜像是两个步骤。\[15\]

```
package build

import std.build.{Build, LazyPath}

pub fn build(mut b: Build) void {
    let target = b.standard_target()
    let optimize = b.standard_optimize()

    // 1. 构建 API 为示意；选项生成 build_cfg，启用能力需校验 target 支持。
    let enable_uring = b.option[bool]("io_uring", "Use Linux io_uring backend") orelse false
    let max_conns = b.option[u32]("max_conns", "Max concurrent connections per core") orelse 65536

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

Keel 将文档与声明、符号及公共契约关联，供站点、语言服务和 Agent 复用。需要区分可由编译器核实的结构事实，以及仍需作者维护和测试验证的行为说明。

* **双层文档注释**：//\! 描述包职责与并发模型，/// 附着于具体声明。前端保留符号关联，keel doc、LSP 与 Agent 共享解析结果。文档载荷采用独立侧文件 .bdoc，按第 7.1 节绑定对应语义指纹；文档、接口语义、源码映射、调试信息与 doctest 分别记录真实依赖。仅修改未被程序或派生器消费的说明文字时，不使未依赖这些信息的机器码失效，但仍更新相关文档、位置信息及文档测试结果。若源位置、注释或生成数据被编译期逻辑实际消费，须按真实依赖重建；不能以“文档已拆文件”为由忽略该依赖。
* 符号内链：按所属作用域、目标版本和可见性解析 \[OrderItem\] 等引用；歧义要求显式消解。死链及公开文档指向私有项目产生文档诊断，公开与内部文档采用不同可见性配置。链接可解析不代表自然语言描述与实现一致。

### 9.2 自动展示契约与分析边界

keel doc 从已检查语义摘要提取事实，明确区分已验证契约、保守推导、作者说明及未知边界。动态分派、FFI 和运行时加载无法完整建模时，显示未知或受信任假设，不宣称掌握全部行为。

1. 错误集合：展示公开错误类型、变体及可定位的产生或传播位置。业务触发原因由作者说明或有限分析补充并标明来源，不能从任意函数体自动推导完整排障解释。
2. 访问与分配契约：展示只读借用、独占访问、移动责任及返回值来源。借用不直接等于整条调用零拷贝，pure 不等于必然可 comptime 执行，noalloc 按已定义范围解释；分配徽章使用实际 Manager 或分配能力契约，不固定为 RequestArena。
3. 效果摘要：分别展示 Context 能力、may\_suspend、may\_block、分配与外部副作用。间接调用、动态模块和未知 FFI 保守合并并标识边界；是否触碰 context.io 不能代替是否可能挂起的分析。
4. 派生结果：聚合公开 Trait 实现、关联类型、常量及派生代码，附来源、依赖与目标配置。只导出符合可见性策略的元数据，生成的 SQL、注解或内部符号不会自动成为公共文档内容。

### 9.3 可执行文档测试与人类 / Agent 双模产物

* **文档测试**：明确标注的 Keel 代码块按真实调用方的名称解析和可见性规则检查。兼容用例可合并构建以复用编译链接，但构建合并与执行隔离分别设计；compile\_fail、不同配置及全局状态用例可能单独编译或运行。Rust 2024 合并 doctest 后仍以独立进程运行用例\[12\]，不能据此推导协程具有同等隔离能力。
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
/// # fn demo(mut tx: DbTx) Result[void, OrderErr | DbErr] {
/// let receipt = try settle_order(mut tx, order_id: 10086)
/// assert(receipt.order_id == 10086)
/// # }
/// ```
pub fn settle_order(mut tx: DbTx, order_id: u64) Result[Receipt, OrderErr | DbErr] {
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

* Lint 级别：支持 allow、warn、deny、forbid 管理可配置诊断。类型正确性、确定初始化、借用安全及语言规定的必要资源规则不可通过 lint 降级。仓库可禁止子包放宽策略；对依赖、生成代码、命令行覆盖及发布构建的作用范围须明确。参考诊断属性机制\[13\]，但 Keel 的强制规则与策略规则分别定义。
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

fn sync_inventory(cache: ShardedMap, sku: []u8) Result[void, RpcError] {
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

### 11.1 test 块与白盒 / 黑盒测试

测试体系复用语言的类型、错误和资源协议，同时分别定义测试发现、执行隔离、失败报告与验证范围。test、fuzz、bench、test.sim 的语法及 API 均按候选设计逐步收敛。

* 同文件白盒单测：在包内源码声明 test 块，允许访问所在包内部声明，隐式返回 Result[void, AnyError] 并支持 try。普通 build 不执行测试专用语义分析、comptime 或代码生成，也不将测试链接进产物；源码识别、语法处理和 IDE 索引仍有成本。测试体的语法检查时机由前端规范明确。
* 黑盒集成与契约测试：tests/\*\_test.keel 作为外部调用包编译，通过公开契约访问目标包，不享有包内私有访问权限，用于验证接口易用性与封装边界。测试辅助导出与生产 API 的关系须明确。

### 11.2 分级隔离与可归属的资源检查

运行器区分构建复用、任务级并行与进程隔离。合编测试载荷可以减少构建成本，但不能据此推导各用例之间的全局状态或故障已经隔离。

1. **默认域级并行与按需进程隔离**：运行器为每个 test 装配独立 TestDomain，含专属 TestManager、随机种子、虚拟或受控时钟及资源账本。装配须核查 provider 的域归属、可变依赖与兼容性；独立包装对象不等于内部状态独立。在测试根入口通过 with (...) 覆盖 clock 等槽位时，应在服务投入使用前验证或重建依赖该槽位的 io、定时器等服务，不能留下两套不一致的时间或资源来源。单测需精确推进逻辑时间时，在测试块起始处局部构造 let mut clk \= ManualClock.new(start: 1000.sec) 并通过根级 with (clock: clk.view()) { ... } 注入只读时钟视图，由测试体直接调用 clk.advance(...) 推进，不引入隐式全局时钟控制器。
2. **共享及外部边界**：不可变数据和显式声明的共享 fixture 可按契约共享；宿主文件、真实网络服务等另需命名与清理边界。满足这些条件的用例可同进程并行，域级 DI 本身不构成对任意宿主行为的强沙箱。涉及未受控 C FFI、进程级信号/环境变量或无法安全复位的底层故障时，使用 @test(isolation: .process)。可恢复 trap 受第 5 章限制，跨任务状态损坏或清理失败时停止复用当前 Worker；超时先取消，待任务与在途 I/O 按协议收尾后再回收存储。
3. **资源审计**：记录归属于用例的受管对象、借用/保留、任务、连接、分配及在途 I/O，并与初始基线和声明的共享 fixture 对照。TestDomain 的管理服务自身不直接算用户对象泄漏，但其关闭与资源归还仍须完成；生产根 Manager 常驻不意味着测试域可以跳过销毁。只有声明并受套件清理契约管理的共享资源可排除在单用例审计之外。未声明增长、未结束任务或未归还句柄使测试失败，不能靠清空域账本隐藏遗留占用。不能安全复位时更换 Worker；诊断提供已记录的创建/保留位置，并说明未覆盖的 FFI 与外部资源。
4. 结构化断言：expect\_eq 为具有明确比较语义的值生成字段差异；句柄、不透明 FFI、内部可变对象须明确比较身份、快照还是业务值，不递归比较任意可达图。expect\_snapshot 的表示需稳定处理地址、时间与随机字段，更新基线应显式呈现差异。

### 11.3 属性模糊测试与延迟基准

* 覆盖率引导 fuzz：类型化入口需要定义输入编码、生成器与约束，不承诺任意类型都可自动构造。迭代间按协议完成任务、借用及 I/O 收尾并恢复 Manager 等状态，Arena 只可优化部分临时分配；不可恢复故障更换隔离 Worker。失败材料保存输入/编码版本、测试工件、种子、初始状态、故障配置及预算。仅对可稳定重放的失败进行有预算的收缩，保持同一失败性质，不保证全局最小；确认后的语料进入 testdata/fuzz/ 回归集。
* bench 从样本集报告吞吐、P50/P99/P99.9、最大值、样本量、时长及重复波动，样本不足时标记不确定性。记录预热、并发、到达模型、硬件及构建模式；服务基准说明排队和超时计量，避免压测端停顿造成遗漏。真实耗时不使用 SimClock，CPU 周期只在支持时采集。分配按明确口径区分对象创建、池复用、实际存储申请、存活量、峰值与待回收量；零分配门禁声明范围，时间门禁基于受控环境和重复测量。
* **基准的设置与回调失败**必须传到运行器并标记为失败，不能静默计作成功样本。被测输入及结果应通过经验证的优化屏障保持实际计算，黑箱 API 名称仍属候选；明确计时是否包含结果销毁与资源归还，不能因丢弃结果而漏测清理成本。

### 11.4 有明确模型边界的确定性仿真

test.sim 在受控环境中复用业务逻辑，检查调度、时间、网络及存储故障。ContextFrame 提供替换入口，但全局 Manager 初始状态、调度选择、哈希随机化、外部线程和绕过接口的系统调用也必须受约束。
借鉴 FoundationDB 与 TigerBeetle 的仿真方法\[7\]\[16\]，Keel 拟提供可控事件调度与基础设施模型。该能力须逐项实现和验证，不能仅由 context 白名单推出；同一工具链中的真实系统集成测试仍承担模型未覆盖行为的验证。

1. **首版（v0.1）三层仿真边界**：（a）确定性建模层包含单线程可控协程调度器、独立节点 DomainContext 与 SimManager、单调/墙上虚拟时钟及节点漂移、确定性 PRNG（标准库 Map / Set 默认哈希种子统一派生自当前运行域 context.rng，单测与仿真自动继承确定性种子）、虚拟 TCP/UDP 接口与声明了持久化语义的虚拟存储；（b）标准接口复用层允许依赖已建模网络、存储及其他能力的纯 Keel HTTP、RPC、状态机与二进制协议进入仿真；（c）排除层包含真实数据库服务端进程（如 PostgreSQL/Redis）、未建模的原生 C FFI 系统调用与真实多核硬件内存序竞态。SimRuntime 对未建模能力直接拒绝，由真实环境集成测试覆盖。
2. **网络故障分层**：TCP 提供有序字节流，UDP 提供保留边界的数据报\[17\]\[18\]。TCP 模型支持分段读取、延迟、背压、半关闭、连接失败及网络分区；包层丢失和乱序须转换为符合 TCP 接口的交付或失败行为，不得直接重排或静默删除应用字节流中的中间字节。UDP 可注入丢失、重复与乱序，RPC 独立消息顺序另行建模。每种故障标明作用层次，socket API 级模型不等于完整 TCP 协议栈。
3. **存储与掉电边界**：区分可见但未持久化、已确认持久化及崩溃后恢复的状态，声明文件数据、元数据、目录项、写入原子单位和操作完成点。fsync 作用于模型指定对象，不隐含全局事务或目录项持久化；例如 Linux 文件 fsync 不保证所在目录中的文件目录项已持久化\[19\]。失败的同步不视为成功完成，部分写及在途 I/O 在崩溃切点的结果遵守所选模型。模拟掉电与正常关闭分别执行：宿主仍需回收模拟器资源，但不得替已崩溃节点执行额外 flush 或业务 defer。v0.1 SimStorage 采用精简 POSIX 文件子集，以 4KB 页为最小原子写单位，并显式区分文件数据 fsync 与父目录项（文件创建及 rename）fsync：模拟掉电切点按确定性种子随机丢弃或重排未完成 fsync 的脏页与未同步目录项，已完成 fsync 的数据与目录项严格持久化保留。
4. 虚拟时间：无可运行计算、相关任务均等待未来事件时，推进至下一事件。计算及事件处理仍消耗真实 CPU，实际加速比取决于负载。单调时间、墙上时间和节点偏差分别建模，deadline 不随墙上时钟回拨倒退；不固定承诺纳秒推进或千倍加速。
5. 确定性重放：固定测试工件、依赖/模拟器版本、初始状态、输入、配置、种子与受支持环境后，要求可观察仿真行为可重复。失败包还保存 Manager 重建信息、逻辑内存预算、事件/虚拟时间限额，必要时保存决策轨迹。宿主 OOM、OS 中止及真实墙钟超时单独归类；单个 u64 种子不保证跨版本、跨平台或指令级复现，跨平台支持须单独验证。\[16\]
6. **跨运行域（Domain）隔离与仿真节点代理边界**：编译器与检查器静态禁止跨不同 Domain（如不同虚拟节点、子测试域或隔离 Worker）直接传递或共享受管堆引用 T 及底层 OS 资源句柄，跨域交互仅允许传递深层不可变 @value 值、独立地址值或经序列化/代理封装的消息。控制面 u.spawn\_node(...) 返回强类型节点代理 NodeProxy[Svc]，其方法调用在仿真框架内自动路由并切换至目标节点的独立 DomainContext 与 SimManager 执行，Universe 统一管理虚拟节点生命周期。同时，task.scope 按第 4.2 节定案的 Fail-Fast 契约自动将未单独 join 子任务的非预期错误向上传播并使测试失败，仅由 ignore\_net\_err 显式消费预期网络传输错误。

```
import std.testing.{expect_eq, sim}

// 1. 同文件单测；结束后执行约定范围的资源审计。
test "discount boundary calculation" {
    try expect_eq(calc_discount(price: 100_00, vip_level: 3), 80_00)
}

// 2. 覆盖率引导 fuzz；迭代间恢复状态并完成资源收尾。
fuzz "order binary frame roundtrip" (raw: []u8) {
    if let Ok(frame) = OrderFrame.decode(raw) {
        let encoded = frame.encode()
        let decoded_again = try OrderFrame.decode(encoded)
        try expect_eq(decoded_again, frame)
    }
}

// 3. 仿真仅覆盖已建模能力；本例检查故障重试后的幂等结果。
test.sim "idempotent settlement under packet loss and clock skew" (mut u: sim.Universe) {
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

补充风险：若业务或第三方库在进程内绕过 `context.manager` 私自维护模块级原生静态可变状态（如 C FFI 内部全局缓存），仍会击穿同进程 `TestDomain` 隔离。对此，Keel 在语言层禁止未受控模块级可变全局变量，并将含 FFI 的包通过 `keel.mod` 能力清单显式标记，默认导向子进程隔离测试。

### 12.2 按验收门槛推进的 MVP 路线

1. 阶段一：核心语义、检查与最小工具闭环
   以现代 C++（直连 LLVM C++ API 与 Arena 内存池）构建 Stage-0 宿主编译器 keelc，冻结 LL(1) 零回溯 EBNF 文法，跑通前端容错解析、keel check 静态检查与极速 Debug 原生代码生成闭环。先确定赋值、借用、错误及基本数值规则，建立接受/拒绝的最小例子。实现解析、类型检查、公共摘要、结构化诊断、Debug 原生生成器与 test 原型；同步提供最小 inspect/doc 输出和符号链接验证。comptime 先验证预算、依赖与来源，不同时追求复杂优化。
2. 阶段二：全局 Manager、结构化并发与受控测试
   实现对象访问/关闭/回收、任务取消、join 交接与在途 I/O 清理。确定测试资源归属和隔离边界，尽早加入可控调度、时钟、随机与 I/O 仿真原型；上线小规模、事实链明确的 lint。建立最小共享泛型/模块 ABI，并覆盖请求、长连接及后台任务。
3. 阶段三：单平台 AOT、构建图与工程工具
   接入现成后端，验证 Debug 原生↔AOT、模块装载和 ABI；实现 build.keel 的受限图构造、可验证的 Step 执行和完整缓存键。以真实依赖失效为基础引入 CAS、语言服务复用、文档测试、机器文档与保守的增量测试选择。暂不同时承诺双 ISA 自研后端、卸载与在途热替换。
4. 阶段四：性能、验证范围与生态验收
   按渐进式切分路线完成 C++→Keel 编译器自举验证（关联 [Issue \#33](https://github.com/jihuayu/keel/issues/33)）：以确定性 Keel IR（.kir / C ABI）为切分边界，Stage-1 率先使用纯 Keel 重写 Frontend（Lexer/Parser/AST）、Sema（多包符号表、双向类型推导、Trait/效果/借用检查）、Keel IR Lowering 与 Driver，静态链接复用现有 C++ 后端库（libkeel\_backend.a：TirAnalyzer + LlvmBackend(LLVM 23\) + 内嵌 lldELF）与运行时，完成 Stage-0 → Stage-1 → Stage-2 → Stage-3 固定点验证（确保 Stage-2 与 Stage-3 产出的序列化 Keel IR 及目标二进制字节级一致）。依据真实瓶颈安排特化、优化后端及增量链接，扩大 fuzz/bench 与仿真适配范围。记录硬件、负载、样本量、冷/热缓存、内存与恢复行为；验收 AI 首次正确率和修复成本。自研双后端、深度 LLVM 优化、热修补与自举由证据驱动，不绑定固定月份或未经测量的 80ms 目标。

## 13. 面向 AI coding 的语言语义与检查器

### 13.1 目标与设计基线

Keel 将 AI coding 视为主要开发方式之一。语言与工具链应支持“查询真实契约、组合已有能力、局部修改、检查、修复”的流程，使生成代码的正确性依赖可执行规则，而非模型对项目惯例的猜测。源码保持适合人类阅读与审阅的文本形式；机器接口从同一套编译器语义模型产生。第 8–11 章分别规定构建、文档、检查与测试的实现边界，本章规定它们共同服务的语言语义与验收原则。
Vercel UI SDK 用原语契约约束行为组合，并提供运行结果检查与 Agent 交互接口\[1–4\]。Keel 借鉴其组织方式：行为组合对应标准库协议，声明带来的约束对应语言检查义务，版本化文档与语义工具对应 Agent 的实际依赖查询。以下是针对 Keel 的设计提案，不是 UI SDK 已经提供的编程语言能力。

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

* **容器内部布局与闭包捕获细则**：在已冻结 @value 深层不可变值语义、方案 A 显式 `ref T` 受管引用与纯值 `struct`、@view struct 栈专用视图、String / Bytes UTF-8 与原子引用计数切片及 CopyFrom 契约的基础上，闭包整绑定捕获与跨挂起视图检查已定案于第 5.1 节；Stage-0 编译器继续细化标准容器迭代器借用守卫开销消除。
* **阻塞 C FFI 隔离与内核异步 I/O 回收水线**：在已冻结 extern "c" 边界、取消传播与收尾超时页冻结规则的基础上，结合 Linux io\_uring / epoll 与平台异步后端实测阻塞 FFI 专用卸载线程池水位及 Chunk 冻结告警阈值。
* **共享泛型见证表与动态装载 ABI 细节**：在已冻结孤儿规则、默认非挂起 Trait 极性与 .bmeta 摘要指纹的基础上，敲定 TypeMetadata、ValueOps 与 meta.builder 的二进制编码细节及跨平台符号重定位格式。
* **性能基准与验收度量**：以明确硬件平台、工作负载、并发规模和冷/热缓存状态测量 Debug 原生编译延迟、协程栈物理页水位、Chunk 页池复用率及 P99/P99.9 尾延迟，以实测数据驱动特化与优化策略。
* **已收敛的构建、文档、检查与测试基线（2026-11-24 确认）**：（1）普通 build\_cfg 分支均做名称、类型与依赖检查，平台底层实现按 target 源文件绑定，支持配置另行验证；（2）纯 Keel 构建工具使用受控构建环境，Linux 原生步骤采用规定隔离配置，满足完整缓存与信任契约后进入共享缓存；（3）未处理 Result[T, E] 属不可降级语言错误，有意忽略须显式表达并遵守载荷清理规则；（4）文档采用独立 .bdoc，doctest 默认合编并在 Debug 原生轨道中执行；（5）根默认管理器（mem / task / err）在运行域入口注入并支持任务级 with 局部派生，闭包默认采用调用点 context，支持 TestDomain、多节点仿真及条件成立时的 AOT 去虚化；（6）DST 首版覆盖虚拟时钟、PRNG、分层 TCP/UDP 故障与明确持久化模型，拒绝未建模能力；（7）采用 @value struct / @value enum 的深层不可变值语义、..base 展开更新及逻辑复制，并统一使用无 null 的 Option[T]（Some / None 与 orelse），表示优化须满足类型及 ABI 条件；（8）确立 let 纯栈构造与 new 堆对象自动接管模型（默认挂靠继承自全局的 context.mem，赋值给特定 mgr 对象时由目标 mgr 自动就地接管，编译器通过过程内逃逸与归属推断在首次创建时直接分配至唯一目标 mgr）；（9）取消源码层显式 Ref[T] 包装，统一直接以 T / Option[T] 书写普通可变 struct 受管引用（由编译器按 @value 内联平铺 vs. 普通 struct 8 字节受管引用槽位区分，并支持控制流合流栈→堆自动提升）；同时将所有编译期修饰、条件编译、生命周期策略、诊断属性与 comptime 派生大一统为全小写蛇形 @annotation 体系（@value、@pure、@no_alloc、@mgr_policy、@cfg、@preview、@must_use、@allow、@test、@doctest、@json、@orm 等）；（10）确定块级 defer 契约（不引入 errdefer；退出点建立借用、声明行禁 move、块内禁未处理 Result[T, E] 与 try 跳出、二次 trap 记录并升级不吞主故障）；确定栈上普通可变 struct 显式 move（附最后使用点零拷贝优化与 mut 重赋值恢复）、Option[T] 默认借用与幂等 close(mut self) + 置 None（不引入 .take()，兼容各类自动/池化 mgr），以及堆对象终生单 mgr 归属铁律（仅实现 CopyFrom 等迁移 Trait 的类型可通过 target\_mgr.copy\_from 跨 mgr 复制独立副本）；（11）确定结构体禁嵌裸切片、零拷贝借用视图使用栈专用 @view struct，不可变 String / Bytes 采用 SSO + 原子引用计数不可变切片；确定 task.scope 未 join 子任务 Fail-Fast 取消并传播首个非取消业务错误，Supervisor.spawn\_detached 返回 Result[void, SpawnErr] 实施背压且禁捕获请求栈借用；确定遵循 IEEE 754-2008 浮点标准与参考 Rust 的数值体系（禁隐式转换、Debug 原生 / Release AOT 全模式常规整数算术溢出统一 trap，并提供 .wrapping\_\* / .saturating\_\* / .checked\_\* / .overflowing\_\* 显式方法族）。（12）统一所有 Manager 为实现标准 Manager Trait 的普通 struct（移除魔法全局/子二元割裂与 group 概念），确立“本体在堆、守卫在栈（出栈自动 destroy，未借用前可跨协程显式 move 移交）”模型；精简 Manager 核心契约为分配（含 @mgr_accepts 准入）、destroy、stats 与默认返回 true 的零开销 validate，并确立批量创建实体（协程与堆对象）统一由管理器池化托管的底座。（13）将管理器升级为正交可组合的能力 Trait 家族（MemManager、TaskManager、ErrorManager），单个普通 struct 可按需实现多项能力并通过 with (mgr) 静态展开绑定对应 context 槽位，原 Supervisor 统一为实现 TaskManager + ErrorManager 的标准 struct；确立“业务内部显式 ADT（Result[T, E] + try）+ 边界 ErrorManager（on\_err / on\_trap）统一接管”的异常流分层；取消 using 关键字全部统一为 with (...)，并支持框架与用户通过 @value @context_value 注入强类型不可变自定义 context 数据（context.get[T]() -\> Option[T]）。（14）明确语言核心仅定义 TaskManager 并发契约，默认并发模式属标准库实现选择（默认提供 .isolated 跨核均衡与 .local 核亲和，第三方库可自由实现 TaskManager）；确立 Vec/Map 动态缓冲区自动由当前 context.mem（或推断目标 mgr）托管，另提供纯栈 FixedVec[T, N] 服务 @no_alloc 路径；取消 discard\_err 原语统一用显式 catch \|\_\| {} 忽略预期错误，并确立普通 trap 单协程熔断、持共享写锁 trap（锁中毒）或不可恢复二次清理故障升级 Worker 重启的隔离红线；（15）固化 MemManager、TaskManager、ErrorManager 与 CopyFrom 四个核心标准 Trait 的 v0.1 候选签名（见附录 A.9），明确 TaskManager 保持执行形态中立（v0.1 采用无染色池化有栈协程，保留未来对封闭非递归路径编译期降级为固定堆槽位无栈状态机的扩展边界，不引入 async/await 语法染色）；（16）取消 E\!T 前缀错误语法，统一采用与 Option[T] 对称的 Result[T, E]（支持 Result[T, ErrA \| ErrB] 错误联合与 try/catch），保证全语法 LL(1) 零回溯解析性能；确立现代 C++ 宿主编译器（规划自举），取消独立运行期 Program VM（仅保留编译期 comptime 求值器），统一采用极速 Debug 原生编译轨道 + Release AOT 双轨执行架构。（17）冻结核心内存 ABI、可见性、效果极性与确定性测试细则：普通可变 struct 跨函数统一具备引用身份并配受管槽位/块头运行期读写借用计数守卫（重入写冲突触发受控 trap）；new T 仅在语法级直接目标上下文执行目标 MemManager 原位分配（独立 let x \= new T 一律归当前 context.mem），且向共享长命池晋升或 copy\_from 同步扣减当前请求 context.budget 累计晋升配额；64 位 8 字节受管引用采用“对象虚拟地址指针（None 为全零）+ 固定对齐 Chunk/Slab 页头元数据旁表”ABI（destroy 推进代际归还运行时页池而不直接 munmap）；64 位有栈协程采用预留稳定虚拟地址空间 + 守护页 + 按需物理页提交与 MADV\_FREE 懒回收；不开放用户自定义隐式 RAII Drop Trait（仅编译器/标准库内建栈守卫自动释放且禁 new 入堆，业务资源统一采用 @must_use + 幂等 close(mut self) + 块级 defer，保障 ArenaMgr.destroy 纯 O(1) 批量复位）；解耦观测/分配与挂起，未修饰 Trait 方法、dyn Trait 与 fn 默认不挂起（可挂起接口显式标 @may_suspend），标准库 Eq / Hash / Ord / Display 核心方法强制 @pure；目录即独立包、pub struct 字段默认私有（含私有字段时禁包外字面量构造与 ..base 展开更新）、禁隐式引用未声明传递依赖、keel.mod 配对 keel.lock 锁定哈希且允许不同主版本在 DAG 中并存；String 强制维持 UTF-8 编码不变量，不含浮点 @value 默认支持结构 Eq / Hash，@derive(copy\_from) 递归深拷贝遇引用环触发 trap；单测受控时钟采用局部 ManualClock.new + 根级 with (clock: clk.view()) 注入，静态禁止跨 Domain 传递受管堆引用或 OS 句柄（test.sim 的 spawn\_node 返回强类型 NodeProxy[Svc]），并确立 SimStorage 的精简 POSIX 4KB 页原子写 + 文件与父目录分离 fsync 掉电模型。
* **已收敛的构建、文档、检查与测试基线（2026-11-24 确认）**：（1）普通 build\_cfg 分支均做名称、类型与依赖检查，平台底层实现按 target 源文件绑定，支持配置另行验证；（2）纯 Keel 构建工具使用受控构建环境，Linux 原生步骤采用规定隔离配置，满足完整缓存与信任契约后进入共享缓存；（3）未处理 Result[T, E] 属不可降级语言错误，有意忽略须显式表达并遵守载荷清理规则；（4）文档采用独立 .bdoc，doctest 默认合编并在 Debug 原生轨道中执行；（5）根默认管理器（mem / task / err）在运行域入口注入并支持任务级 with 局部派生，闭包默认采用调用点 context，支持 TestDomain、多节点仿真及条件成立时的 AOT 去虚化；（6）DST 首版覆盖虚拟时钟、PRNG、分层 TCP/UDP 故障与明确持久化模型，拒绝未建模能力；（7）采用 @value struct / @value enum 的深层不可变值语义、..base 展开更新及逻辑复制，并统一使用无 null 的 Option[T]（Some / None 与 orelse），表示优化须满足类型及 ABI 条件；（8）确立 let 纯栈构造与 new 堆对象自动接管模型（默认挂靠继承自全局的 context.mem，赋值给特定 mgr 对象时由目标 mgr 自动就地接管，编译器通过过程内逃逸与归属推断在首次创建时直接分配至唯一目标 mgr）；（9）取消源码层显式 Ref[T] 包装，统一直接以 T / Option[T] 书写普通可变 struct 受管引用（由编译器按 @value 内联平铺 vs. 普通 struct 8 字节受管引用槽位区分，并支持控制流合流栈→堆自动提升）；同时将所有编译期修饰、条件编译、生命周期策略、诊断属性与 comptime 派生大一统为全小写蛇形 @annotation 体系（@value、@pure、@no_alloc、@mgr_policy、@cfg、@preview、@must_use、@allow、@test、@doctest、@json、@orm 等）；（10）确定块级 defer 契约（不引入 errdefer；退出点建立借用、声明行禁 move、块内禁未处理 Result[T, E] 与 try 跳出、二次 trap 记录并升级不吞主故障）；确定栈上普通可变 struct 显式 move（附最后使用点零拷贝优化与 mut 重赋值恢复）、Option[T] 默认借用与幂等 close(mut self) + 置 None（不引入 .take()，兼容各类自动/池化 mgr），以及堆对象终生单 mgr 归属铁律（仅实现 CopyFrom 等迁移 Trait 的类型可通过 target\_mgr.copy\_from 跨 mgr 复制独立副本）；（11）确定结构体禁嵌裸切片、零拷贝借用视图使用栈专用 @view struct，不可变 String / Bytes 采用 SSO + 原子引用计数不可变切片；确定 task.scope 未 join 子任务 Fail-Fast 取消并传播首个非取消业务错误，Supervisor.spawn\_detached 返回 Result[void, SpawnErr] 实施背压且禁捕获请求栈借用；确定遵循 IEEE 754-2008 浮点标准与参考 Rust 的数值体系（禁隐式转换、Debug 原生 / Release AOT 全模式常规整数算术溢出统一 trap，并提供 .wrapping\_\* / .saturating\_\* / .checked\_\* / .overflowing\_\* 显式方法族）。（12）统一所有 Manager 为实现标准 Manager Trait 的普通 struct（移除魔法全局/子二元割裂与 group 概念），确立“本体在堆、守卫在栈（出栈自动 destroy，未借用前可跨协程显式 move 移交）”模型；精简 Manager 核心契约为分配（含 @mgr_accepts 准入）、destroy、stats 与默认返回 true 的零开销 validate，并确立批量创建实体（协程与堆对象）统一由管理器池化托管的底座。（13）将管理器升级为正交可组合的能力 Trait 家族（MemManager、TaskManager、ErrorManager），单个普通 struct 可按需实现多项能力并通过 with (mgr) 静态展开绑定对应 context 槽位，原 Supervisor 统一为实现 TaskManager + ErrorManager 的标准 struct；确立“业务内部显式 ADT（Result[T, E] + try）+ 边界 ErrorManager（on\_err / on\_trap）统一接管”的异常流分层；取消 using 关键字全部统一为 with (...)，并支持框架与用户通过 @value @context_value 注入强类型不可变自定义 context 数据（context.get[T]() -\> Option[T]）。（14）明确语言核心仅定义 TaskManager 并发契约，默认并发模式属标准库实现选择（默认提供 .isolated 跨核均衡与 .local 核亲和，第三方库可自由实现 TaskManager）；确立 Vec/Map 动态缓冲区自动由当前 context.mem（或推断目标 mgr）托管，另提供纯栈 FixedVec[T, N] 服务 @no_alloc 路径；取消 discard\_err 原语统一用显式 catch \|\_\| {} 忽略预期错误，并确立普通 trap 单协程熔断、持共享写锁 trap（锁中毒）或不可恢复二次清理故障升级 Worker 重启的隔离红线；（15）固化 MemManager、TaskManager、ErrorManager 与 CopyFrom 四个核心标准 Trait 的 v0.1 候选签名（见附录 A.9），明确 TaskManager 保持执行形态中立（v0.1 采用无染色池化有栈协程，保留未来对封闭非递归路径编译期降级为固定堆槽位无栈状态机的扩展边界，不引入 async/await 语法染色）；（16）取消 E\!T 前缀错误语法，统一采用与 Option[T] 对称的 Result[T, E]（支持 Result[T, ErrA \| ErrB] 错误联合与 try/catch），保证全语法 LL(1) 零回溯解析性能；确立现代 C++ 宿主编译器（规划自举），取消独立运行期 Program VM（仅保留编译期 comptime 求值器），统一采用极速 Debug 原生编译轨道 + Release AOT 双轨执行架构。（17）冻结核心内存 ABI、可见性、效果极性与确定性测试细则：普通可变 struct 跨函数统一具备引用身份并配受管槽位/块头运行期读写借用计数守卫（重入写冲突触发受控 trap）；new T 仅在语法级直接目标上下文执行目标 MemManager 原位分配（独立 let x \= new T 一律归当前 context.mem），且向共享长命池晋升或 copy\_from 同步扣减当前请求 context.budget 累计晋升配额；64 位 8 字节受管引用采用“对象虚拟地址指针（None 为全零）+ 固定对齐 Chunk/Slab 页头元数据旁表”ABI（destroy 推进代际归还运行时页池而不直接 munmap）；64 位有栈协程采用预留稳定虚拟地址空间 + 守护页 + 按需物理页提交与 MADV\_FREE 懒回收；不开放用户自定义隐式 RAII Drop Trait（仅编译器/标准库内建栈守卫自动释放且禁 new 入堆，业务资源统一采用 @must_use + 幂等 close(mut self) + 块级 defer，保障 ArenaMgr.destroy 纯 O(1) 批量复位）；解耦观测/分配与挂起，未修饰 Trait 方法、dyn Trait 与 fn 默认不挂起（可挂起接口显式标 @may_suspend），标准库 Eq / Hash / Ord / Display 核心方法强制 @pure；目录即独立包、pub struct 字段默认私有（含私有字段时禁包外字面量构造与 ..base 展开更新）、禁隐式引用未声明传递依赖、keel.mod 配对 keel.lock 锁定哈希且允许不同主版本在 DAG 中并存；String 强制维持 UTF-8 编码不变量，不含浮点 @value 默认支持结构 Eq / Hash，@derive(copy\_from) 递归深拷贝遇引用环触发 trap；单测受控时钟采用局部 ManualClock.new + 根级 with (clock: clk.view()) 注入，静态禁止跨 Domain 传递受管堆引用或 OS 句柄（test.sim 的 spawn\_node 返回强类型 NodeProxy[Svc]），并确立 SimStorage 的精简 POSIX 4KB 页原子写 + 文件与父目录分离 fsync 掉电模型。
* **Context 通用内联与文件系统/网络能力分层基线（2026-11-25 确认）**：（19）明确将 `context.io` 收敛为底层异步调度驱动（IoEngine），高层文件能力与网络能力分别通过独立 `context.fs` 与 `context.net` 槽位暴露以实现精确能力隔离；`context.fs` 支持在 `TaskScope` 中单调收窄（Monotonic Attenuation），且文件/目录关闭与清理原语在取消态 `defer` 中走受控收尾预算（等价 `.shielded`）；TIR → Release AOT 引入通用 Context 槽位去虚化与内联优化 Pass（关联 GitHub Issue [\#26](https://github.com/jihuayu/keel/issues/26)、[\#27](https://github.com/jihuayu/keel/issues/27) 与 [\#31](https://github.com/jihuayu/keel/issues/31)）。
* **闭包逃逸托管、dyn Trait ABI、Iterator/gen fn 与 v0.1 平台分级基线（2026-11-25 确认）**：（20）(a) 闭包全量静态逃逸分析：不逃逸栈驻留、逃逸自动归对应目标 MemManager 托管并纳入 mgr-graph，无需额外 own fn 语法；(b) dyn Trait / own dyn Trait 冻结 16 字节胖指针与 vtable\_ptr \== 0 空位压缩，无 Drop 下由 Trait 继承 Closer 拦截 @must_use 资源漏关；(c) for 循环基于标准 Iterator Trait 区分只读 iter() / 可变 iter\_mut() / 消费 into\_iter() 与 for try；封闭非递归且状态帧 ≤ 4KB 的 gen fn 编译为栈上 @view 状态机，超限或递归自动落入 context.mem 固定堆帧；(d) 明确 v0.1 目标平台分级：Tier-1 生产一等目标 Linux x86\_64/aarch64、Tier-2 开发机一等目标 macOS aarch64、Tier-3 Windows x86\_64 延后至 v0.2（v0.1 仅保持标准库接口跨平台中立）。关联 GitHub Issue [\#8](https://github.com/jihuayu/keel/issues/8)、[\#9](https://github.com/jihuayu/keel/issues/9)、[\#33](https://github.com/jihuayu/keel/issues/33) 与 [\#34](https://github.com/jihuayu/keel/issues/34)。
* **底层内存分配器、密码学底座、零反射 JSON/SQL 与云原生可观测性基线（2026-11-25 确认）**：（21）(a) 确立 std.alloc 底层字节/页分配器（Allocator 支持 try\_resize 原地扩缩容，64KB 对齐 ChunkPool 支持 MADV\_FREE 水位懒回收与收尾超时 freeze\_chunk 页冻结）与上层 std.mem 正交分层，默认静态内嵌 mimalloc（mi\_heap\_t 隔离堆）并提供 FaultInjectAllocator 支撑 OOM 恢复单测（[Issue \#29](https://github.com/jihuayu/keel/issues/29)）；(b) std.encoding.json 明确摒弃 serde 通用 Visitor 与 Content 堆缓冲树，采用具体 JsonReader/JsonWriter + mark/rewind 零缓冲两遍扫描、强类型 @json(...)、内置三态 Patch[T] 与挂靠请求 ArenaMgr 的 O(1) 销毁 JsonValue（[Issue \#30](https://github.com/jihuayu/keel/issues/30)）；(c) std.net 引入独立 context.net 槽位（OsNet/SimNet/DeniedNet）、TcpStream.split 栈借用双工拆分与纯 Keel 异步 DNS / TLS 1.3 状态机，底层密码学算子与 X.509 静态内嵌 FIPS 140-3 认证的 AWS-LC 与轻量 BLAKE3，配防泄漏清零护栏 SecretBytes（[Issue \#31](https://github.com/jihuayu/keel/issues/31)、[\#34](https://github.com/jihuayu/keel/issues/34)）；(d) std.sql 采用零堆 @view SqlTemplate 防注入模板、基于 std.meta 的 FromRow 编译期派生、栈绑定 gen fn 流式游标 query\_stream 及取消/异常协议帧不明时的 Tainted 物理连接销毁逐出（[Issue \#32](https://github.com/jihuayu/keel/issues/32)）；(e) std.obs 统一 context.trace、编译器内建 with (trace: span) 作用域守卫（出块自动插桩 span.end）、零装箱短路 log"..."、每核分片 OpenMetrics 与常驻环形飞行记录仪 jfr（[Issue \#35](https://github.com/jihuayu/keel/issues/35)）。
* **语言内核类型系统与借用/ABI 闭环补全基线（2026-11-25 确认）**：（23）(a) 确立跨函数返回 @view struct / \[\]T 的零生命周期参数规则（默认绑定全部可借用输入参数，多源子集使用 @borrow(param) 显式标注并写入 .bmeta）；(b) 确立高阶函数类型三档调用契约 fn(A) B \<: fn mut(A) B \<: fn move(A) B 与统一 16 字节胖指针 ABI（Option 享 code\_ptr \== 0 空位压缩，C 回调专用 8 字节 @extern(abi: .c) fn）；(c) 确立受限常量泛型 \[T, const N: usize\] 与定长数组 \[N\]T（标量常量参数、禁类型级算术依赖表达式、融入共享泛型 TypeMetadata）；(d) 确立封闭标准运算符 Trait（std.ops 算术/位运算与 Index/IndexMut，禁自定义符号与隐式 Deref）及 as / From / TryFrom 三层显式转换分工；(e) 引入 std.core.Frozen[T: @value]（8 字节非空 ARC 盒装，计入创建点 context.budget 且独立于局部 ArenaMgr）完备支持递归不可变 ADT；(f) 冻结错误联合字典序紧凑判别式 ABI、类型/变体双层穷尽 match 以及 AnyError 的 SSO/ARC 跨请求池安全存储；(g) 明确 Atomic[T] 1–8 字节标量约束、unsafe impl Send / Share 绑定 .unsafe 能力审计，以及 Handle[T] 作为库级 8 字节非零代际索引值类型的边界。
* **编译器渐进式自举切分基线（2026-11-25 确认）**：（22）确立以确定性序列化 Keel IR（.kir / C ABI）作为首版自举切分边界：Stage-1 用纯 Keel 重写前端、Sema 与 Keel IR Lowering，静态链接复用 C++ libkeel\_backend.a（TirAnalyzer + LLVM 23 + 内嵌 lldELF）与 C 运行时，执行 Stage-2 \== Stage-3 双重固定点门禁（[Issue \#33](https://github.com/jihuayu/keel/issues/33)）。

下列资料用于说明设计来源与核查具体机制；Keel 的语义、API 和实现路线仍以本文的明确约束与待决项为准，不能把其他系统的保证直接移植为本语言的保证。
\[1\] [Vercel UI SDK：原语定义与契约检查](https://ui-sdk.dev/docs/core/kernel/define-a-primitive)。借鉴声明约束和行为组合的组织方式。
\[2\] [Vercel UI SDK：测试与模式检查](https://ui-sdk.dev/docs/core/testing)。区分静态约束、运行结果检查和完整正确性保证。
\[3\] [Vercel UI SDK：连接 Agent](https://ui-sdk.dev/docs/agents/connect-an-agent)。借鉴通过真实语义接口观察和执行，而不是猜测内部结构。
\[4\] [Vercel UI SDK：与 Agent 构建](https://ui-sdk.dev/docs/agents/build-with-an-agent)。借鉴按项目实际版本获取文档与按需查询。
\[5\] [Swift ABI：Type Metadata](https://github.com/swiftlang/swift/blob/main/docs/ABI/TypeMetadata.rst)。供类型元数据与值操作设计参考；不表示 Keel 必须采用相同布局。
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
\[20\] [Rust std::option：Representation](https://doc.rust-lang.org/std/option/#representation)。借鉴逐类型、带条件的表示保证；不直接推定 Keel 的 Handle 或 dyn Trait 布局。
\[21\] [Rust std::alloc::handle\_alloc\_error](https://doc.rust-lang.org/beta/std/alloc/fn.handle_alloc_error.html)。供默认无错分配表面、OOM 进程中止与显式可失败分配 API 的分工边界参考。
\[22\] [Rust Reference：Numeric types](https://doc.rust-lang.org/reference/types/numeric.html)。供固定位宽整数与 IEEE 754-2008 binary32/binary64 浮点类型规范参考。
\[23\] [The Rust Programming Language：Data Types（Integer Overflow）](https://doc.rust-lang.org/book/ch03-02-data-types.html)。供显式 wrapping\_\* / checked\_\* / overflowing\_\* / saturating\_\* 算术方法族设计参考（Keel 在全模式统一溢出 trap 以保持 Debug 原生轨道与 Release AOT 语义一致）。

## 附录 A：Keel 核心语法与工程特性样例集（v0.1 候选）

说明：本附录汇总规范正文（第 1–13 章）及当前讨论中的核心语法，用于审阅语言风格、AI coding 局部可读性与机制组合。关键字、优先级及 API 名称仍属 v0.1 候选；闭包默认使用调用点 context 等本轮明确的语义选择已同步正文。省略号、业务服务和测试 fixture 表示待补齐的工程上下文，不代表片段已经编译验证；no\_run 仍须完成名称、类型和资源检查，不能用它跳过缺失依赖。

### A.1 包、导入、代数类型与模式匹配

```
package order.service

import std.time.Duration
import infra.http.{HttpRequest, HttpResponse}

// 深层不可变值结构体 (@value struct) + 无 null 的 Option[T] 默认值 (None)
@value pub struct OrderItem: Json {
    pub sku: String,
    pub qty: u32,
    pub note: Option[String] = None,
}

// 深层不可变代数枚举 (@value enum)
@value pub enum PayStatus {
    Pending,
    Paid(tx_id: u64, at: i64),
    Failed(reason: String),
}

// 穷尽 match + Option 解包 + 方括号泛型；以下 @pure 示例以公开效果契约为前提。
// 标准库 Display.fmt 强制具备 @pure 契约（见第 6.1 节），配合 to_str 与不可变字符串拼接可直接满足 @pure 函数体检查。
@pure pub fn summarize[T: Display](item: OrderItem, status: PayStatus, tag_prefix: T) String {
    let tag = match status {
        .Pending => "waiting",
        .Paid(tx_id, _) => "ok:" ++ tx_id.to_str(),
        .Failed(r) => r,
    }
    let memo = item.note orelse "none"
    return tag_prefix.fmt() ++ ":" ++ tag ++ "/" ++ memo
}
```

### A.2 深层不可变值类型（@value struct）、无 Ref\[T\] 受管引用与 MVS 契约

```
// 1. @value struct：逻辑按值复制；满足存储与并发不变量后自动 Send + Share，仅简化不可变内容的写冲突检查。
@value pub struct Money {
    pub currency: u16,
    pub cents: i64,
}

@value pub struct OrderSnapshot {
    pub order_id: u64,
    pub total: Money,
    pub coupon: Option[String] = None,
}

@pure pub fn apply_fee(snap: OrderSnapshot, fee_cents: i64) OrderSnapshot {
    let next_total = Money { cents: snap.total.cents + fee_cents, ..snap.total }
    // 类 Rust 结构体展开更新语法（..snap），与上下文 `with` 关键字零冲突
    return OrderSnapshot { total: next_total, coupon: Some("FEE_APPLIED"), ..snap }
}

// 2. 普通 struct：承载可变状态或受管句柄 Handle[T]，严格执行 MVS 三种参数契约
struct Account {
    id: u64,
    balance: i64,
    stream: Option[TcpStream] = None, // 独占 OS 资源句柄；Handle/资源为 None 预留编码，满足 Option 零额外字宽
}

fn inspect(acc: Account) i64 { return acc.balance }          // 默认只读借用
fn deposit(mut acc: Account, delta: i64) void { acc.balance += delta } // 双向强制标记 `mut`
fn archive(move acc: Account) void { ... }                   // 显式 `move` 转移所有权

// 3. 栈构造 (let) vs. 堆创建 (new) 自动接管与跨 Manager 生命周期策略
struct Session {
    uid: u64,
    prof: OrderSnapshot,            // 值槽位：栈值赋入时自动复制进本 Session 所属 mgr
    recent_ord: Option[Order],      // 受管堆引用槽位
}


fn handle_checkout(mut conn_sess: Session, stack_snap: OrderSnapshot) void {
    // 栈 -> mgr 堆对象：自动复制迁入 conn_sess 所属的 conn_mgr
    conn_sess.prof = stack_snap

    // 目标驱动自动接管与归属推断：无需写 conn_mgr.new(...)，直接由 conn_sess 所属的 conn_mgr 原位分配接管
    conn_sess.recent_ord = Some(new Order { id: 88, cents: 199_00 })

    // 独立创建局部 ArenaMgr：本体在堆、轻量守卫在栈，离开作用域时栈守卫自动触发 destroy()
    let req_mgr = ArenaMgr.create(budget: 64.kb)
    with (mem: req_mgr) {
        let temp_ord = new Order { id: 89, cents: 50_00 } // 自动归 req_mgr 管
        // 堆 -> 堆跨 mgr 独立深拷贝要求实现 `CopyFrom` Trait；受管引用传递不改变终生内存归属
        conn_sess.recent_ord = Some(conn_mgr.copy_from(temp_ord))
    }
}

// 可选附加生命周期策略（可在 keel.mod 或策略文件中启用，不侵入业务结构体签名）：
//@mgr_policy(lifetime: Global > ConnPool > Request)

// 开启后，直赋 `conn_sess.recent_ord = Some(temp_ord)` 将被拦截，提示显式使用 `conn_mgr.copy_from(temp_ord)`。
fn demo_mvs() void {
    let snap1 = OrderSnapshot { order_id: 9, total: Money { currency: 840, cents: 5000 } }
    let snap2 = apply_fee(snap1, 100) // snap1 为 @value struct，传参后依然有效，可继续读取

    let mut a = Account { id: snap1.order_id, balance: snap2.total.cents }
    let _ = inspect(a)
    deposit(mut a, 50)
    let mut moved_a = move a          // 栈上普通 struct 须显式 move 转移所有权
    a = Account { id: 10, balance: 0 } // `mut a` 被 move 后重新赋值，恢复为已初始化状态
    archive(move moved_a)             // `moved_a` 所有权已转移，后续不可再访问
    archive(move a)
    let mut acc = Account { id: 1, balance: 100, stream: Some(TcpStream.connect("127.0.0.1:8080")) }
    if let Some(mut s) = acc.stream {  // 默认独占可变借用，不消耗原 Option[TcpStream]
        s.write_all("ping") catch |_| {}
    }
    if let Some(mut s) = acc.stream {    // 借用式幂等 close(mut self) + 置 None，无需 .take()
        s.close() catch |e| context.trace.warn("close failed", (err: e))
        acc.stream = None
    }
}

// 4. 零拷贝栈视图结构体（@view struct）：仅限栈帧使用，禁止 new 到任何 mgr 或逃逸借用源
@view struct HeaderView {
    name: []u8,
    value: []u8,
}
```

### A.3 结构化错误联合（Result\[T, E\]）、消费硬规则与 defer

```
enum OrderErr { Expired, InsufficientBalance }
enum DbErr { Timeout, Deadlock }

// 多错误联合 + try 无损子集拓宽；仅保留块级 defer（不引入 errdefer），在作用域退出点建立借用
pub fn settle_order(mut tx: DbTx, order_id: u64) Result[Receipt, OrderErr | DbErr] {
    // 块级 defer 逆序执行；清理失败须在块内显式 catch |_| {} 处理，在取消态下使用受控收尾预算
    defer {
        tx.abort_if_uncommitted() catch |_| {}
    }

    // 本例提取不借用 tx 的标量快照，结束只读视图后再修改和提交事务。
    let (saved_id, user_id, amount, expire_at) = {
        let order = try tx.get_order(order_id)
        (order.id, order.user_id, order.amount, order.expire_at)
    }
    if context.clock.now() > expire_at {
        return OrderErr.Expired
    }
    try tx.deduct_balance(user_id, amount)
    try tx.commit()
    return Receipt { order_id: saved_id, paid: amount }
}

// 不可降级的错误消费硬规则（属于 keel check 硬错误，不可 @allow）
fn error_consumption_rules(mut tx: DbTx) void {
    // settle_order(mut tx, 1)              // 编译错误：未处理 Result[T, E]
    // let _ = settle_order(mut tx, 1)      // 编译错误：禁止用普通 `let _` 静默吞错

    // 合法方式 1：显式 catch 捕获处理或明确丢弃
    let receipt = settle_order(mut tx, 1) catch |err| {
        context.trace.warn("settle failed", (err: err))
        return
    }

    // 合法方式 2：统一使用显式 catch |_| {} 忽略预期失败（不引入额外 discard_err 原语）
    emit_best_effort_metric(receipt.order_id) catch |_| {}
}
```

### A.4 context 依赖注入、分级作用域与 pure 约束

```
// @pure 函数：静态禁止触碰任何 context 槽位与外部状态
@pure pub fn calc_discount(price: Cents, vip_level: u8) Cents {
    let mut rate = if vip_level >= 3 { 85 } else { 95 }
    if price >= 100_00 { rate -= 5 }
    return price * rate / 100
}

// 1. 域级根装配（with）：仅允许在运行域入口一次性注入 manager / io / clock / rng
pub fn main() Result[void, ExitErr] {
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
fn handle_request(req: HttpRequest) Result[HttpResponse, HttpErr] {
    with (
        deadline: 250.ms,  // 入块时换算成单调钟截止，并与父截止取较早者。
        trace: context.trace.span("http.order", (path: req.path)),
    ) {
        // 显式业务服务创建会话，并通过借用式幂等 close() 确保退出时释放
        let now = context.clock.now()
        let mut session = try auth_svc.create_session(req.token, now)
        defer { session.close() catch |_| {} }
        return try dispatch(req, session)
    }
}

@value @context_value pub struct AuthContext {
    pub tenant_id: u64,
    pub user_id: u64,
}

fn handle_auth(req: HttpRequest) Result[HttpResponse, HttpErr] {
    with (AuthContext { tenant_id: 100, user_id: 42 }) {
        let auth = context.get[AuthContext]() orelse return HttpErr.Unauthorized
        return try process_user_request(auth.user_id)
    }
}
```

### A.5 闭包（Closure）与结构化并发（task.scope / Supervisor）

```
// 闭包默认采用调用点传递 context（不隐式捕获创建点的 TaskScope）
// 函数类型支持 `@pure` 约束，禁止传入带 I/O 或随机副作用的回调
fn sort_by[T](mut items: []mut T, cmp: @pure fn(T, T) Ordering) void {
    ...
}

pub fn fetch_dashboard(uid: u64) Result[Dashboard, RpcErr | CancelErr] {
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
        audit_client.record_view(uid) catch |_| {}
    }) catch |e| context.trace.warn("audit task dropped under backpressure", (err: e))

    return Dashboard { profile: profile, orders: orders, unread: unread }
}

struct HttpMgr: MemManager, TaskManager, ErrorManager { ... }

fn start_server() Result[void, ExitErr] {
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
@value pub struct orm {
    pub col: Option[String] = None,
    pub pk: bool = false,
}

pub trait TableRow {
    comptime fn table_name() String

    // 具体 Self 已知时反射字段与注解，生成常量 SQL；须记录相应类型及注解依赖。
    // 本例省略标识符、重复列及主键数量校验，正式派生器须验证。
    // 依赖具体 Self 的派生入口由类型提供方生成，或显式要求构建期实例化。
    comptime fn select_by_pk_sql() String {
        let mut cols = ""
        let mut pk_col = "id"
        for i, f in meta.fields[Self]() {
            let tag = f.attr[orm]() orelse orm{}
            let cname = tag.col orelse f.name
            if i != 0 { cols = cols ++ ", " }
            cols = cols ++ cname
            if tag.pk { pk_col = cname }
        }
        return "SELECT " ++ cols ++ " FROM " ++ Self.table_name() ++ " WHERE " ++ pk_col ++ " = $1"
    }

    // 部分初始化：try、取消及规定的 trap 路径按协议清理已初始化字段。
    fn decode(row: WireRow) Result[Self, DbErr] {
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

fn write_static(w: impl Writer, data: []u8) Result[void, IoErr] { ... }       // 共享泛型，AOT 可特化
fn write_borrowed(w: dyn Writer, data: []u8) Result[void, IoErr] { ... }      // 借用态动态多态
fn register_chain(mut chain: List[own dyn Middleware], move m: own dyn Middleware) void { ... }
```

### A.7 声明式构建图（build.keel）、文档注释与诊断属性

```
// --- build.keel：受限构建求值器中构造 Step DAG，LazyPath 显式连接输入输出 ---
package build

import std.build.{Build, LazyPath}

pub fn build(mut b: Build) void {
    let target = b.standard_target()
    let optimize = b.standard_optimize()

    let enable_metrics = b.option[bool]("metrics", "Enable Prometheus exporter") orelse true
    let mut opts = b.add_options()
    opts.add("enable_metrics", enable_metrics)

    // 纯 Keel 代码生成器作为 host 目标构建并在受控 BuildDomain 能力白名单下运行，输入输出由 LazyPath 追踪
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
/// fn inspect_guard(guard: LockGuard) void {
/// }
/// ```
@must_use("lock guard releases immediately if dropped without binding")
pub struct LockGuard {
    key: String, // 字段默认私有，防止包外字面量伪造锁守卫；内建栈守卫静态禁止 new 入堆
    }

// 局部放宽可配置 lint 时语法强制要求附带 `reason`
@allow(lint.tail_latency.large_copy, reason: "cold admin path bounded to < 1 req/min")
fn export_audit_snapshot(cfg: LargeConfig) void {
    ...
}
````

### A.8 测试、模糊测试、基准与确定性仿真（keel test）

```
import std.testing.{expect_eq, sim, black_box}

// 1. 同文件白盒单测：自动注入独立 TestDomain（专属 TestManager）并执行资源审计
test "discount boundary calculation" {
    try expect_eq(calc_discount(price: 100_00, vip_level: 3), 80_00)
}

// 2. 局部构造受控时钟控制器，并在测试根入口通过 with 注入只读 Clock 视图
test "session expires after 30 minutes" {
    let mut clk = ManualClock.new(start: 1000.sec)
    with (clock: clk.view()) {
        let mut sess = try create_session(uid: 42)
        defer { sess.close() catch |_| {} }
        clk.advance(31.min)
        try expect_eq(is_expired(sess), true)
    }
}

// 3. 涉及原生 FFI 或进程级信号时显式声明子进程硬隔离
@test(isolation: .process, timeout: 5.sec)
test "ffi legacy compressor roundtrip" {
    ...
}

// 4. 覆盖率引导模糊测试与 P999 微基准
fuzz "order frame decode roundtrip" (raw: []u8) {
    if let Ok(frame) = OrderFrame.decode(raw) {
        let encoded = frame.encode()
        try expect_eq(try OrderFrame.decode(encoded), frame)
    }
}

bench "order frame decode latency" (mut b: Bench) {
    let sample = load_fixture_frame()
    // 候选 iter 契约：可失败回调的错误传播为基准失败；black_box 是优化屏障。
    try b.iter(|| {
        let frame = try OrderFrame.decode(black_box(sample))
        let _ = black_box(frame)  // try 已消费错误；成功值仍按自身资源规则清理。
    })
}

// 5. 多节点确定性仿真（DST）：每个虚拟节点自动注入独立 DomainContext 与 SimManager
test.sim "idempotent settlement under packet loss" (mut u: sim.Universe) {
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
}
```

### A.9 核心管理与复制标准 Trait 契约（v0.1 候选签名）

```
–- 1. 内存托管核心契约：ArenaMgr 仅需实现 alloc_raw / destroy / stats，其余自带零开销默认实现
@value pub struct Layout { pub size: usize, pub align: usize }

@value pub struct MgrStats {
    pub used_bytes: usize,
    pub budget_bytes: Option[usize] = None,
    pub live_objects: u64,
    pub pending_reclaim: u64,
}

pub trait MemManager {
    // 编译期类型准入钩子（默认全部接纳；也可由 @mgr_accepts(...) 注解自动生成）
    comptime fn accepts[T]() bool { return true }

    // 对象安全的核心分配原语；`new T { ... }` 与 `Vec` 扩容均映射至此
    fn alloc_raw(mut self, layout: Layout, meta: TypeMetadata) Result[SlotPtr, AllocErr]

    // 可选单对象释放钩子（ArenaMgr 默认空实现；Pool / RC / LRU 管理器按需重写）
    fn free_raw(mut self, ptr: SlotPtr, layout: Layout) void {}

    // 引用有效性守卫（默认恒返回 true，去虚化时常量折叠为零开销；Arena/池化管理器可查 Chunk 页头代际旁表 O(1) 核验）
    @pure fn validate(self, ptr: SlotPtr) bool { return true }

    // 栈守卫离开作用域时自动触发的销毁回调
    fn destroy(mut self) void

    // 可观测性与单测资源审计快照
    fn stats(self) MgrStats
}

// 2. 协程与任务托管核心契约：支持载体无关 Waker 与挂起底座
@value pub enum ConcurrencyMode {
    Local,       // 单核亲和事件循环：同 mgr 协程免 move、免锁
    Isolated,    // 跨核工作窃取：每协程独立子池，无并发写冲突免 move
    SharedSync,  // 管理器自身提供同步 / Actor 保证
}

@value pub enum SpawnErr { Overloaded, ShuttingDown, BudgetExceeded }

// 载体无关唤醒句柄 (Waker) 与当前执行载体钩子 (CarrierHooks)
@value pub struct Waker {
    ptr: rawptr,
    vtable: &WakerVtable,
}

pub struct CarrierHooks {
    pub current_waker: fn() Waker,
    pub park: fn(timeout: Option[Duration]) void,
    pub sleep_until: fn(deadline: Instant) void,
}

pub trait TaskManager {
    comptime fn concurrency_mode() ConcurrencyMode

    // 泛型便捷入口（动态分派经由对象安全的底层 spawn_raw 原语擦除）
    fn spawn[T](mut self, f: fn() T) Result[TaskHandle[T], SpawnErr]

    // 优雅停机：拒绝新任务、发出取消信号并等待在途协程收尾
    fn shutdown(mut self, timeout: Duration) void

    fn task_stats(self) TaskStats
}

// 3. 错误与故障接管契约：业务内部显式 ADT（Result[T, E] + try），边界由 ErrorManager 统一兜底
@value pub enum TrapAction {
    IsolateTask,     // 默认：仅熔断回收当前单协程
    PoisonAndAbort,  // 持共享写锁期间发生 trap：标锁中毒或升级重启当前 Worker
}

@value pub struct TrapInfo {
    pub kind: TrapKind,
    pub holding_shared_lock: bool,
    pub trace: StackTrace,
}

pub trait ErrorManager {
    type TopErr = AnyError

    // 接管冒泡到协程顶层的可预期业务错误（ADT）
    fn on_err(mut self, err: Self.TopErr) void

    // 接管非预期受控 trap，默认按锁中毒红线决策
    fn on_trap(mut self, info: TrapInfo) TrapAction {
        if info.holding_shared_lock { return .PoisonAndAbort }
        return .IsolateTask
    }
}

// 4. 跨 MemManager 复制门控契约：无需显式传入 mgr，自动在当前 context.mem 中构造独立副本
pub trait CopyFrom {
    // @value struct / @value enum 由编译器自动实现；普通 struct 须显式 impl 或 @derive(copy_from)
    fn copy_from(src: Self) Self
}

// 标准库扩展方法示意：跨 mgr 独立深拷贝统一借由 `with (mem: target)` 完成
pub fn copy_into[M: MemManager, T: CopyFrom](mut target: M, src: T) T {
    with (mem: target) {
        return T.copy_from(src)
    }
}
```
