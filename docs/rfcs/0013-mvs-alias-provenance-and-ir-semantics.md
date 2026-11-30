# RFC-0013：MVS 与模态所有权语义向 LLVM IR 别名、值域与原始字节契约的无损传导

| JEP / RFC 元数据 | 内容 |
| :--- | :--- |
| **RFC Number** | 0013（格式参考 [OpenJDK JEP 2](https://openjdk.org/jeps/2)） |
| **Title** | MVS 与模态所有权语义向 LLVM IR 别名、值域与原始字节契约的无损传导 |
| **Author / Owner** | Keel Compiler & Codegen Team |
| **Type** | Feature |
| **Scope** | Compiler (`stage1/hir_kir.keel` · `keel_ir` · `keel_codegen`) |
| **Status** | Draft |
| **Tracking Issue** | [#100](https://github.com/jihuayu/keel/issues/100) |
| **Target Release** | Keel / Kova v0.3.0 – v1.0 |
| **Component** | `stage1` · `src/ir/lower.cpp` · `src/codegen/llvm_backend.cpp` |
| **Relates-To** | Issues `#78` (Pod/Zeroable) · `#85` (Wire Views) · `#93` (Perf Tracking) · `#94` (Static `dyn Trait`) |
| **Created / Updated** | 2026-11-30 |

## 1. Summary

建立一套从 Stage-1 Typed HIR / KIR 到 LLVM 23 IR 的确定性语义契约传导机制，将 Keel 语言级的可变值语义（MVS）独占借用、`@unique` 线性句柄、`MutIsland`/`FrozenIsland` 模态隔离、受检整数算术、虚表不可变性以及原始字节视图（Raw Byte Views）无损编码为 LLVM IR 属性与元数据，消除后端因回退至保守 C 指针别名假设而损失的向量化、循环外提与去虚拟化收益。

## 2. Goals

1. 为所有 MVS 可变借用（`borrow_mut_self` / `slice_mut:` / 独占可变参数）与 `@unique` 线性指针自动生成符合支配域安全边界的 `noalias`、函数内 `!alias.scope` / `!noalias` 元数据以及 `noundef` / `nonnull` / `dereferenceable(N)` 属性。
2. 为所有不可变借用（`borrowed` / `slice:`）与 `FrozenIsland` 只读快照指针生成精确的 `readonly`、`nocapture`（未逃逸时）及 `llvm::MemoryEffects` 函数级内存效应契约。
3. 在定义良好的有符号下标偏移、循环归纳变量与切片长度计算中精确补齐 `nsw` / `nuw` / `inbounds` 标记，解锁 LLVM VPlan 循环向量化器的完整能力。
4. 为 `dyn Trait` 胖指针虚表槽加载生成 `!invariant.load` 与函数指针 `nonnull noundef` 契约，支撑 Issue `#94` 在同一基本块与跨循环迭代中的二次去虚拟化与虚表常量传播（VCP）。
5. 为 `std.bytes` 与线速协议零拷贝强转（Issue `#78` / `#85`）定义防指针来源污染（Provenance-Safe）的原始字节降级契约，并将自定义标量优化 Pass 下沉覆盖至 `-O2` / `-Os`。

## 3. Non-Goals

1. 不在 Keel 表面语法引入任何类似 Rust `<'a>` 的显式生命周期泛型参数或新的用户侧指针修饰符。
2. 不启用基于 C/C++ 类型双关规则的激进 TBAA（Type-Based Alias Analysis）树——Keel 的别名保证应源自 MVS 与模态所有权的**结构化独占证明**，而非脆弱的 C 风格严格类型别名假设。
3. 不改变现有 C FFI（`extern "C"`）外部函数的调用约定或对未标注外部 C 指针强加 `noalias` 假设。

## 4. Success Metrics

1. **驻留堆与切片访存延迟（Issue `#93` B2）**：256 MiB 驻留对象图单请求 P50 延迟在不动运行时的前提下单独降低 `>= 8%`（与 RFC-0014 叠加后追平 Rust `19.17 µs`）。
2. **动态分派开销（Issue `#93` / `#94` B5）**：循环内重复调用同一 `dyn Trait` 接收者时，虚表二次加载消除率达到 `100%`，B5 `dyn Trait` 基准提速 `>= 10%`。
3. **自动向量化命中率**：在包含双切片读写（如 `dst: mut [f32], src: [f32]`）的内核基准中，LLVM LoopVectorize 无需运行时别名检查（`SCEV runtime alias check = 0`）直接生成 SIMD 主循环。
4. **可信零误编译**：全部 46/46 CTest、`stage2 == stage3` 自举固定点 100% 通过，且新增 IR 属性规则通过 Alive2 形式化语义等价验证（零 `unsound` 反例）。

## 5. Motivation

### 5.1 代码库现状短板审计（`jihuayu/keel @ 8bea5cd6`）

审计 `stage1/` 与 `src/codegen/llvm_backend.cpp` 可见，Keel 编译器前后端之间存在严重的**语义信息断崖**：

1. **`noalias` 与函数内作用域别名元数据完全空白**：`src/codegen/llvm_backend.cpp` 全文共 9,665 行，检索 `NoAlias` / `noalias` 命中数为 **0**。在 `emit_function`（`llvm_backend.cpp:1953-1963`）中，`fn.params` 已经携带了 `p.borrowed` 与 `fn.borrow_mut_self` 布尔位，而 `stage1/hir_kir.keel:48-50` 也已明确区分了 `slice_mut:` 与 `slice:`；但降级到 `llvm::Function` 参数时，既没有附加 `Attribute::NoAlias`、`Attribute::ReadOnly`、`Attribute::NoUndef`，也没有在内联后保留 `!alias.scope` 元数据。结果一旦函数同时接收可变目标切片与只读源切片，LLVM 必须保守假设二者可能部分重叠，被迫放弃向量化或插入昂贵的运行时区间重叠分支。
2. **整数溢出与指针边界语义缺失**：`llvm_backend.cpp` 全文仅出现 **1 处** `nsw` 相关调用。对于 `for i in 0..slice.len()` 等归纳变量递增与 `getelementptr` 索引运算，缺失 `nsw`/`nuw` 会阻碍 ScalarEvolution（SCEV）推导线性边界，直接削弱 VPlan 向量化器与 `ProveIntegerChecksPass` 的消界效果。
3. **自定义 Pass 仅限 `-O3` 且缺少 `dyn Trait` 虚表不变量**：在 `llvm_backend.cpp:4947-4970` 中，`LoopCallInlineBudgetPass`、`ProveIntegerChecksPass`、`HoistContextLookupPass` 与 `SelectedAggregateCallPass` 全部硬编码了 `if (opt != llvm::OptimizationLevel::O3) return;`，导致 `-O2`、`-Os` 与 WASM `-Oz` 完全享受不到上下文查找外提与边界消除；同时 `dyn Trait` 方法调用未标记虚表指针 `!invariant.load`，只要中间夹杂任意可能写内存的函数调用，LLVM 就必须重新从内存加载虚表指针与函数指针。
4. **原始字节拷贝的指针来源（Provenance）隐患**：在实现 `std.bytes` 零拷贝视图与 Pod 强转（Issue `#78` / `#85`）时，若将原始字节缓冲区按 `i8` 数组逐元素拷贝或混合整数/指针加载，在 LLVM 23 严格的指针来源模型下可能触发未定义行为（`poison` 传播）。

### 5.2 LLVM DevMtg 2025–2026 前沿契机

近两届大会清晰表明：现代静态语言超越 C/C++ 性能的关键在于**向 LLVM 显式输出前端独有的高级语义保证**。Nikita Popov 在 2026 EuroLLVM 的别名分析教程、Marcelo Domínguez 关于 Rust 强别名信息赋能后端优化的实测、Flang 团队引入 `nsw` 翻倍解锁循环向量化的案例，以及 US LLVM 2025 关于 LLVM IR `byte` 类型与 WPD 去虚拟化错失根因的研究，均为 Keel 提供了经过工业验证的直接蓝图。

## 6. Description

### 6.1 KIR v2.1 参数与返回值内存契约扩展

在 `stage1/hir_kir.keel` 与 `include/keel/ir/` 的函数签名及指令表示中，将 Stage-1 已证明的所有权与模态信息显式物化为四类正交修饰符，且**不改变 `.bmeta` 外部签名二进制布局**（所有修饰符由现有语言规则确定性推导）：

| Keel 语言构造 | Stage-1 证明来源 | KIR 标记 | 降级生成的 LLVM 23 IR 属性 |
| :--- | :--- | :--- | :--- |
| `mut self` / `mut x: T`（MVS 可变借用） | `hir_modal.keel` + 借用排他校验 | `param_excl_mut` | `noalias nonnull noundef align(A) dereferenceable(S)` |
| 不可变借用 `x: T`（大结构体传参） | `p.borrowed == true` | `param_shared_ro` | `readonly nonnull noundef nocapture align(A) dereferenceable(S)` |
| `s: mut [T]`（可变切片 `{ptr, len}`） | `HIR_TY_SLICE` (`slice_mut=true`) | `field0: ptr_excl` | 展开或通过函数入口 `!alias.scope` 标注底层 `ptr` 独占可写 |
| `s: [T]`（只读切片 `{ptr, len}`） | `HIR_TY_SLICE` (`slice_mut=false`) | `field0: ptr_ro` | 入口绑定 `!alias.scope` + 对该域只读，保证与任何 `slice_mut` 不别名 |
| `@unique` 返回句柄 / `Arena` 新分配指针 | `annotation_effects.keel` / 分配器原语 | `ret_fresh_unique` | 返回值附加 `noalias nonnull noundef align(A)` |
| `@pure` 函数（无 I/O、无可变全局状态） | `sema/effects.inc` / `@pure` 校验 | `fn_mem_argonly_ro` | `memory(argmem: read)` + `nosync nounwind willreturn`（无循环未知界时） |
| `FrozenIsland` 快照指针解引用 | `hir_modal.keel` 冻结孤岛证明 | `load_frozen` | 加载指令附加 `!invariant.load !{}` 元数据 |

### 6.2 跨内联存活的作用域别名元数据（Scoped NoAlias Emission）

单纯在 `llvm::Function` 参数上打 `noalias` 会在函数被内联（Inlining）时由 LLVM 自动转换为 `!alias.scope`，但对于以 `{ ptr, i64 }` 结构体按值传递的 Keel 切片（`slice:` / `slice_mut:`），LLVM 原生参数级 `noalias` 无法直接贴在非指针聚合类型上。为此在 `LlvmLowerer::emit_function` 中实现**聚合指针解包作用域注入**：

1. **ABI 边界**：对内部链接函数（`InternalLinkage`）的切片参数，在 KIR → LLVM IR 降级时直接标量化拆解为 `(ptr noalias noundef %s.ptr, i64 noundef %s.len)`（对 `slice:` 额外加 `readonly nocapture`）；对公开 C-ABI / 跨包导出函数，保持 `{ ptr, i64 }` 签名不变，但在入口块提取 `%s.ptr` 后立即通过 `llvm.experimental.noalias.scope.decl` 绑定函数实例级唯一 `MDNode` 域，并在该函数内所有经由该切片派生的 `load`/`store`/`memcpy` 上附加对应的 `!alias.scope` 与互斥 `!noalias` 集合。
2. **借用重借与局部逃逸安全边界**：当可变借用在函数体内部通过子调用传递（reborrow）时，子调用点继承父作用域而非声明与之互斥，严格遵守支配树活跃区间，杜绝类似早期 `rustc` 曾遭遇的自引用协程/回调误优化（并在协程挂起点自动截断跨 `llvm.coro.suspend` 的局部 `noalias.scope`）。

### 6.3 受检算术 `nsw`/`nuw` 与 VPlan 向量化友好降级

在 `LlvmLowerer` 中建立明确的整数溢出语义分级：

1. **编译器合成的索引与长度算术**：`for i in 0..n` 的计数器递增 `i + 1`（已知 `n <= I64_MAX` 且 `i < n`）、切片下标字节偏移 `idx * sizeof(T)`（已通过无符号边界检查 `idx u< len`，且 `Arena` / 地址空间保证总字节不超 `ISize_MAX`）统一发射 `add nuw nsw`、`mul nuw nsw` 以及 `getelementptr inbounds`。
2. **用户态整数算术**：Keel 明确定义为回绕语义的位/哈希运算（如 `wrapping_add` 或无符号密码学运算）保持不加 `nsw`/`nuw`；对语义规范定义为溢出 `trap` 的有符号算术，在经 `ProveIntegerChecksPass` 证明不可溢出的分支后原地补标 `nsw`，使下游 `LoopVectorize`（VPlan）获得无溢出归纳保证。
3. **Pass 管线分级覆盖**：调整 `llvm_backend.cpp:4947-4970` 的门禁条件，使 `HoistContextLookupPass`、`ProveIntegerChecksPass` 与 `SelectedAggregateCallPass` 在 `-O2`、`-O3`、`-Os` 下均启用（仅 `-O0` 与极端体积优先 `-Oz` 跳过激进内联预算 `LoopCallInlineBudgetPass`）。

### 6.4 支撑 Issue `#94` 的 `dyn Trait` 虚表不变量契约

Keel 的 `dyn Trait` 胖指针布局为 `{ ptr data, ptr vtable }`，其中 `vtable` 指向编译期生成的只读全局常量表（`unnamed_addr constant`）：

1. 所有生成的全局虚表统一标记为 `constant`、放入只读数据段，并为每个虚表槽函数指针保证非空。
2. 从 `dyn Trait` 提取 `vtable` 后的虚表槽读取指令 `load ptr, ptr %vtable_slot` 强制附加 `!invariant.load !{}` 与 `!nonnull !{}`、`!noundef !{}`。
3. 当函数标记为 `@pure` 或接收只读 `dyn Trait` 时，结合 `HoistContextLookupPass` 将循环不变量的虚表槽函数指针提取到循环前置块（Preheader），为 Issue `#94` 的二分支闭世界投机去虚拟化提供零额外内存读取的快路径。

### 6.5 原始字节安全表示（Provenance-Safe Raw Byte Lowering）

针对 `std.bytes.BytesView`、`Pod`/`Zeroable` 零拷贝反序列化（Issue `#78` / `#85`）：

1. 严禁将未知来源的原始内存拷贝降级为逐元素的类型化整数/指针循环，统一降级为 `llvm.memcpy.p0.p0.i64` / `llvm.memmove` 内建函数（LLVM 对内存内建函数保留完整的指针来源与未初始化 `poison` 字节语义）。
2. 在 `keel_ir` 中预留抽象原语 `KirType::RawByte`：在当前 LLVM 23 主线下映射为仅允许经由 `memcpy` / `bitcast` / 显式掩码访问的受限 `i8` 存储单元；一旦上游 LLVM 正式合入原生 `b8`（Byte Type）提案，仅需修改 `LlvmLowerer::llvm_type` 单点映射即可无缝切换，彻底根除 `i8` 算术折叠污染指针来源的风险。

## 7. Alternatives

| 备选方案 | 优势（Pros） | 局限与缺点（Cons） | 结论 |
| :--- | :--- | :--- | :--- |
| **方案 A：启用 C/C++ 风格全量 TBAA 类型树** | 实现简单，LLVM 现成基础设施成熟 | 对 `std.bytes` 零拷贝强转、Arena 内存池槽位复用与联合体极易产生隐蔽 UB 误编译，违背 Keel 低心智负担与安全底线 | **否决** |
| **方案 B：维持现状，仅靠程序员手写向量化内建函数** | 零误编译风险，编译器改动最小 | 浪费了 Keel MVS 与模态设计的最大编译期红利，业务代码切片循环与 `dyn Trait` 永久落后 Rust 15%–20% | **否决** |
| **方案 C（本提案）：基于 MVS/模态证明的 `noalias` + `!invariant.load` + 受检 `nsw`** | 100% 源自前端已验证的语义不变量，不依赖脆弱类型假设，内联前后均生效 | 需在无栈协程 `coro.suspend` 边界仔细截断局部别名作用域 | **采纳** |

## 8. Testing

1. **IR 契约回归测试（CTest `test_llvm_ir_contracts`）**：断言 `mut [T]` / `[T]`、`@unique`、`FrozenIsland`、`dyn Trait` 发射的 LLVM IR 精确包含预期的 `noalias`、`readonly`、`!alias.scope`、`!invariant.load` 与 `nsw`，且在 `CoroSplitPass` 挂起点跨块处无悬垂别名域。
2. **向量化备注门禁**：对双切片 SAXPY、字节扫描、矩阵点积等基准断言 LoopVectorize 成功向量化且无运行时重叠回退分支。
3. **自举与混沌压力测试**：执行 `stage1 -> stage2 -> stage3` 字节级一致性比对，并在开启 `--sanitize=address,undefined` 下跑通全套 46 项 CTest 与 DST 仿真。

## 9. Risks and Assumptions

1. **风险：无栈协程帧内跨挂起点指针别名失效**。若可变借用跨越 `coro.suspend` 挂起点并被存入协程帧，LLVM `CoroSplitPass` 切分出的 `.resume` 函数若误保留过宽的 `noalias`，可能在重入时引发错误重排。**缓解**：凡 `may_suspend == true` 的函数（见 `llvm_backend.cpp:4980`），仅对 `@no_suspend` 局部块或非跨挂起参数发射 `noalias`，跨挂起借用自动降级为普通指针。
2. **风险：C FFI 回调违背只读/独占契约**。**缓解**：凡跨越 `extern "C"` 传入或传出的裸指针一律豁免 `noalias` 与 `!invariant.load`。

## 10. Dependencies

- **前置依赖**：现有 `stage1/hir_modal.keel`、`stage1/move_flow.keel` 与 `src/codegen/llvm_backend.cpp`（LLVM 23）。
- **下游赋能**：直接为 **RFC-0014**（跨运行时内联后的二次别名化简）、**RFC-0015**（泛型函数等价归一化）及 **Issue `#94`**（静态 `dyn Trait` 去虚拟化）提供底层 IR 不变量；由 **RFC-0017** 的 Alive2 流水线提供形式化正确性背书。

## 11. References & Source Evaluation

1. **[OpenJDK JEP 2: JEP Template](https://openjdk.org/jeps/2)**
   - **来源**：OpenJDK 官方架构演进提案模板（Mark Reinhold）。
   - **优点（Pros）**：强制区分 `Goals` / `Non-Goals` / `Success Metrics` / `Alternatives` / `Risks`，防止设计发散与验收标准模糊。
   - **局限（Cons）**：原生 JEP 模板未强制要求对外部学术/工业参考文献逐条做优缺点审计；本系列 RFC 在第 11 节专门补齐了这一维度。
2. **Nikita Popov — *All About Alias Analysis*（[2026 EuroLLVM Agenda](https://discourse.llvm.org/t/2026-eurollvm-developers-meeting-agenda/89725)）**
   - **优点（Pros）**：由 LLVM 核心维护者系统厘清了 `BasicAA`、`ScopedNoAliasAA` 与 `MemoryEffects` 的交互边界及内联保真规则，指导意义极强。
   - **局限（Cons）**：LLVM 的 `!alias.scope` 元数据在深度内联时会导致指令元数据列表膨胀，略增编译期内存开销；**Keel 取舍**：仅对含指针字段的值传递聚合（如切片）生成作用域元数据，纯指针参数直接使用零元数据开销的参数级 `noalias`。
3. **Marcelo Domínguez — *GPU optimizations, and where Rust knows more than LLVM*（[2026 EuroLLVM Agenda](https://discourse.llvm.org/t/2026-eurollvm-developers-meeting-agenda/89725)）& Manuel Sebastian Drehwald — *Taming GPU programming in safe Rust*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）**
   - **优点（Pros）**：用量化实验证明了将前端所有权/借用别名模型传导至 LLVM IR 能带来 C/C++ 无法企及的显著加速。
   - **局限（Cons）**：Rust 的 Stacked Borrows / Tree Borrows 面对 `UnsafeCell` 与自引用结构时极其复杂，历史上多次因激进 `noalias` 触发 LLVM 误编译回滚；**Keel 取舍**：对含 `UnsafeCell` 或跨越协程挂起点的类型严格豁免 `noalias`，只吃确定性 100% 安全的红利。
4. **Yusuke Minato — *Leveraging "nsw" in Flang's LLVM IR Generation for Vectorization*（[2025 EuroLLVM Program](https://llvm.org/devmtg/2025-04/)）**
   - **优点（Pros）**：改动体量极小却直接打通 SCEV 与 LoopVectorize，使循环运算量减半以上。
   - **局限（Cons）**：一旦对可能合法回绕的用户表达式误加 `nsw`，会直接引入 `poison` 导致安全分支被静默删除；**Keel 取舍**：严格限定在编译器合成的受界索引与经 `ProveIntegerChecksPass` 证明无溢出的算术上标注。
5. **Pedro Lobo — *Byte Type: Supporting Raw Data Copies in the LLVM IR*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）**
   - **优点（Pros）**：从根源解决了用 `i8` 表示原始内存导致的指针来源丢失与类型双关误优化难题。
   - **局限（Cons）**：上游 LLVM 主线仍在推进完整合入周期，生态外围 Pass 适配尚在演进；**Keel 取舍**：在 `keel_ir` 先做 `RawByte` 抽象隔离并强制走 `llvm.memcpy` 内建函数，待上游完全稳定后再一键切换至原生 `b8`。
6. **Ehsan Amiri — *An investigation of missed devirtualization opportunities*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）**
   - **优点（Pros）**：精准揭示了即使在同一函数内有完整类型信息，缺乏严格别名与虚表不可变证明也会导致 0.5%–3.5% 的虚调用无法去虚拟化。
   - **局限（Cons）**：C++ 受制于对象生命周期内允许 placement-new 覆写虚表的历史包袱而难以根治；**Keel 取舍**：Keel 无 C++ 构造期虚表变异与原位异构 placement-new，可无负担直接发射最强级别的 `!invariant.load`。
