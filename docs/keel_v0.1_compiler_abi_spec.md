# Keel 编译器 ABI、内部调用约定与离线故障符号化规范（v0.1 草案 · v1.0 对齐）

本文档定义 **Keel（龙骨）** 跨独立编译产物的二进制接口契约、内部调用与所有权交接约定，以及无分配致命故障采集与离线符号化协议。本规范与 **[v1.0 世界分级模态内核最终规范](design/v1-modal-kernel.md)**、[主语言规范](keel_v0.1_language_spec.md)、[注解规范](keel_v0.1_annotations_spec.md) 及 [构建规范](keel_v0.1_build_spec.md) 正交配合：产物读取器与链接/装载器无需了解编译器内部查询引擎即可校验 ABI 兼容性。

> **v1.0 ABI 收敛要点（2026-11-27 锁定）**：
> 1. **纯 8 字节受管引用（零运行期代际/RefCell）**：`ref T` / `ref mut T` / `ref frozen T` 在 64 位目标下统一为 **纯 8 字节非空指针**（`Option[ref T]` 享零空位压缩），彻底取消正常路径上的 64KB Chunk 代际校验与隐式 `RefCell`（仅 `--sanitize=mem` 开启调试诊断）。
> 2. **0%-RC 24B German `String` / `Bytes`**：24 字节紧凑布局（SSO `<= 23B` | `STATIC_LITERAL` | `ISLAND_PTR` 归属 `context.mem`），全链路零原子引用计数。
> 3. **放弃默认共享泛型字典 ABI**：泛型采用**定义点受检 `[T: Trait]` + Typed HIR 单态化 + 按特化键 CAS 复用**，消除热循环隐式 VWT 字典参数；显式动态多态统一使用 16 字节 `dyn Trait` 胖指针。
> 4. **纤程级 `cleanup_top` 用户态清理**：用纤程侵入式栈链 `cleanup_top` + 用户态寄存器恢复替代 `siglongjmp`，既避免 LLVM DWARF 展开表的编译膨胀（维持 `NoUnwind` 与 `< 1s` Debug 构建），又确保 `defer` / `errdefer` / `using` / `TaskScope.join()` 完整执行且允许跨挂起/迁移。
> 5. **16B 栈帧 `with` 证据链表**：`with (...)` 槽位覆盖仅使用栈上 16 字节证据帧，零 `malloc`，天然兼容 `@no_alloc`。

---

## 1. 目标描述符、规范编码与兼容性指纹

### 1.1 目标与产物描述符（Target & Artifact Descriptor）

每个独立编译的 Keel 产物（目标文件、静态库、动态装载模块或可执行镜像）必须携带版本化的规范描述符，包含以下字段：

| 字段类别 | 规范字段 | 说明 |
| :--- | :--- | :--- |
| **协议版本** | `schema_version`、`keel_abi_major`、`keel_abi_minor` | 标识描述符格式版本与 Keel ABI 主/次版本号 |
| **目标平台** | `target_triple`、`endianness`、`pointer_width`、`data_layout` | 规范化目标三元组、字节序、指针宽度与对齐/布局规则 |
| **调用与指令集** | `calling_conv_profile`、`required_cpu_features` | 目标 PCS 档案及代码生成所依赖的必选 CPU 特性集合 |
| **运行时与元数据** | `runtime_abi_version`、`public_layout_rev`、`spec_abi_rev` | 运行时 ABI 版本、公开类型布局修订号与单态化特化键/动态虚表 ABI 修订号（v1.0 已取消默认共享泛型字典 `dict_rev`） |
| **平台与工具链来源** | `min_platform_version`、`min_runtime_version`、`toolchain_id`、`sysroot_id` | 最低平台/运行时版本要求，以及构建所用工具链/sysroot 身份 |

### 1.2 兼容性指纹 vs. 产物 ID

Keel 严格区分以下两个稳定标识：

1. **兼容性指纹（`compatibility_fingerprint`）**：
   * 仅由上述**影响二进制兼容性的字段**（协议版本、目标三元组、字节序、数据布局、调用约定档案、必选 CPU 特性、运行时 ABI 与布局/字典修订号）经规范定长编码（canonical length-delimited encoding）后通过指定密码学摘要（如 BLAKE3）计算得出。
   * **禁止纳入构建目录、宿主路径或 `sysroot` 本地文件系统路径**。两次在不同工作树中重建的产物，只要 ABI 相关字段一致，即拥有相同的 `compatibility_fingerprint`。
2. **产物 ID（`artifact_id`）**：
   * 唯一标识单次链接生成的二进制镜像及其配套调试数据（例如 ELF Build-ID 或 Mach-O UUID）。
   * 重建产物可以拥有不同的 `artifact_id`，同时保持完全相同的 `compatibility_fingerprint`。

### 1.3 装载与链接前兼容性校验

在产物消费、静态链接或动态模块装载前，编译器或运行时装载器必须在调用任何目标代码之前执行描述符校验：

* 遇到未知 `keel_abi_major`、不匹配的 `target_triple`/`data_layout`、宿主不支持的 `required_cpu_features` 或缺失的 `runtime_abi_version` 能力时，必须立即拒绝并输出**精确到具体失配字段**的结构化诊断，禁止静默降级或带病执行。

---

## 2. Keel 内部调用约定、隐藏操作数与所有权边界

### 2.1 v0.1 支持的目标调用档案

v0.1 冻结支持以下三类目标平台调用约定档案（参见 [构建规范 §3.4](keel_v0.1_build_spec.md#34-%E4%B8%80%E7%AD%89%E4%BA%A4%E5%8F%89%E7%BC%96%E8%AF%91%E4%B8%8E%E5%8E%9F%E7%94%9F-c--ffi-%E9%9B%86%E6%88%90%E5%A5%91%E7%BA%A6)）：

* **Linux `x86_64`**：System V AMD64 ABI（Tier-1 生产一等目标）
* **Linux `aarch64`**：AAPCS64（Tier-1 生产一等目标）
* **macOS `arm64`（`aarch64`）**：Darwin AAPCS64 PCS（Tier-2 开发机一等目标）
* **Windows `x86_64`**：宿主编译、COFF 目标文件生成与 CI 流水线已在仓库中持续运行，但 **v0.1 正式发布 ABI 兼容门禁仍将 Windows `x86_64` 延后至 v0.2**（须待调用约定、运行时、C 互操作、调试与标准库门禁全部通过后方予转正）

> 注：本节定义的是跨独立编译产物交换的**推荐目标档案**；具体入口档案与紧凑表示（如可调用值/`dyn`/错误联合/受管引用布局）须通过独立跨产物一致性测试后方可视为已认证实现。

### 2.2 内部 Keel 入口的逻辑操作数顺序

所有非 C 导出的内部 Keel 函数入口按以下统一逻辑顺序组织参数，但**仅传递当前入口档案实际需要的隐藏操作数**（对于间接调用或 `dyn Trait` 调用，所需入口档案由类型元数据静态确定）：

1. **间接结果地址（Indirect Result Location）**：当按类型与大小分类需要由调用方提供写入缓冲时传入（严格沿用目标 PCS 的指定机制，例如 AArch64 使用专用 `x8` 间接结果寄存器）。
2. **调用点 `ContextFrame`**：传递当前域级只读指针与任务级派生栈帧（`(domain_ptr, task_ptr)`，`with (...)` 仅在调用栈压入 16 字节零堆证据帧；参见 [语言规范 §5.1](keel_v0.1_language_spec.md#51-%E9%9A%90%E5%BC%8F%E4%B8%8A%E4%B8%8B%E6%96%87implicit-context%E7%BB%93%E6%9E%84%E5%8C%96%E4%BE%9D%E8%B5%96%E6%B3%A8%E5%85%A5%E4%B8%8E%E5%88%86%E7%BA%A7%E4%BD%9C%E7%94%A8%E5%9F%9F)）。
3. **泛型单态化入口与显式 `dyn Trait`**：v1.0 泛型函数按定义点受检 `[T: Trait]` 经 Typed HIR 单态化为具体类型符号（按 `(fn_id, concrete_type_args)` 在全局 CAS 中复用，**无隐式运行时泛型字典参数**）；仅当显式声明 `dyn Trait` / `own dyn Trait` 时传递 16 字节 `(data_ptr, vtable_ptr)` 胖指针。
4. **闭包环境或方法接收者（Closure Env / Receiver）**：若为带捕获闭包则传入 `env_ptr`（逃逸闭包额外携带 8B `AttenuationCap` 权限快照），若为方法则传入 `self` / `mut self` / `move self`（受管引用 `ref mut T` / `ref frozen T` / `ref T` 统一为纯 8 字节非空指针）。
5. **显式源码参数**：按源码声明顺序依次排列。

直接结果返回、栈对齐、调用方/被调方保存寄存器及溢出（spill）义务完全遵循对应目标平台的原生 PCS；有栈协程切换点必须完整保存与恢复调度器载体状态及纤程逻辑状态（含 `cleanup_top` 清理链与活跃 `LocalMut` 岛屿钉驻标记）。

### 2.3 核心值布局、C 边界与所有权/清理交接契约

* **核心内建表示（64 位目标）**：
  * **`ref mut T` / `ref frozen T` / `ref T`**：纯 8 字节非空虚拟地址指针（无运行期代际字、无隐式 `RefCell` 守卫字；`Option[ref T]` 享全零空位压缩；仅 `--sanitize=mem` 开启调试期内存检查）。
  * **`String` / `Bytes`**：24 字节 0%-RC German 布局（`SSO <= 23B` 内联 | `STATIC_LITERAL` 只读段切片 | `ISLAND_PTR` 归属当前 `context.mem` 孤岛），全生命周期零原子引用计数操作。
  * **`AnyError`**：独立不可变移动专用（Move-Only）冷 Slab 数据包，满足 `ModeCrossing`，可安全跨临时 `ArenaMgr` 销毁边界经 `try` 向上传播且不引用任何短命孤岛内存。
* **C 入口与跳板边界**：`@extern(abi: .c)` 导入与 `@export` 导出入口严格遵守目标平台 C ABI；由 Keel 生成的跳板在进入 Keel 域前负责建立合法的 `ContextFrame` 与系统栈（`systemstack`）切换契约（参见 [注解规范 §4.5](keel_v0.1_annotations_spec.md#45-%E5%8E%9F%E7%94%9F-c-ffi-%E4%B8%8E%E6%9C%89%E6%A0%88%E5%8D%8F%E7%A8%8B%E5%AE%89%E5%85%A8%E4%BA%A4%E4%BA%92%E6%B3%A8%E8%A7%A3extern-%E4%B8%8E-export)）。
* **借用与 `move` 交接**：只读与 `mut` 参数在整个调用期间保持借用状态；`move` 参数成功交接后，**唯一清理义务在被调方入口处转移给被调方**（同时自动撤防调用方 `using` 槽位），调用方不得重复清理。
* **完整结果初始化**：无论是正常返回还是返回 `Result[T, E]` 错误变体，被调方都必须按规范布局初始化唯一且完整的结果槽位；带 `@borrow` 标注的借用返回值其来源证明跨调用边界保留。
* **确定性用户态清理与禁跨 C 展开**：活跃所有者按块级 `defer` / `errdefer` / `using` 逆序执行幂等清理。受控 `trap` 隔离（`std.err.isolate`）统一采用**纤程级侵入式栈清理链 `cleanup_top` + 用户态寄存器恢复**（取代早期 v0.2 `siglongjmp`，且不发射 LLVM DWARF `invoke`/`landingpad` 表），保证全部函数维持 `NoUnwind` 与极速编译，同时在 `trap` 时完整执行 `defer` / `using` / `TaskScope.join()`；**绝不存在隐藏的隐式用户析构函数（Drop）、重复 `close` 或跨 C 边界的栈展开（Unwind）**。

---

## 3. 原始故障记录与离线调试符号化

### 3.1 定长原始故障包（Raw Trap Packet）与 `std.err.isolate`

当协程或任务触发受控 `trap`（强类型 `TrapKind`：区分外部边界限额 `QuotaExceeded` 与内部缺陷 `BoundsCheck` / `Overflow` / `DivByZero` / `ExplicitPanic` / `PoisonedLock` 等）时，运行时零分配填充版本化固定容量故障包（含 **`[8]usize` PC 快照**与 `holding_shared_lock` 标记），并调用当前 `ErrorManager.@no_suspend fn decide(self, info: TrapInfo, holding_shared_lock: bool) -> TrapDecision` 决策：

* 若决策为 `IsolateTask` 且处于 `std.err.isolate[T: ModeCrossing]` 崩溃净洁边界内，运行时沿当前纤程的 `cleanup_top` 链表逆序执行所有已注册清理器（含 `TaskScope.join()` 与已中毒写锁标记），然后用户态恢复至 `isolate` 帧并返回 `Err(TrapInfo)`；
* 若决策为 `AbortProcess` / `PoisonAndAbort` 或超出隔离边界，则输出预分配故障包并中止进程（v0.2 当前阶段以致命退出为默认兜底，v1.0 完成 `cleanup_top` 全量切换）。

该原始故障包包含：

* 包格式版本、`target_profile`、`trap_kind`
* 所属 `carrier_id`、`task_id` 与栈段代际号（`stack_segment_gen`）
* **故障指令指针（`fault_pc`）与返回地址序列分开记录**（确保离线符号化能准确归因调用点而非下一条指令）
* 受限帧列表或跨载体延续锚点（Continuation Anchor），每条记录携带 `artifact_id`（或模块索引）与模块内相对指令偏移（`rel_pc`）
* 显式截断标志或不可用原因码（如栈损坏、帧深度超限、跨载体任务正在运行等）

### 3.2 致命路径硬约束（Zero-Allocation Fatal Capture）

模块地址范围与故障采集缓冲区必须在故障发生前预注册并预分配。致命故障采集路径**严禁执行任何堆分配、加锁、动态符号查找或无界栈遍历**：

* 仅允许读取已预验证的模块映射表与已知存活范围内的栈内存；
* 即使遭遇栈溢出、栈帧损坏或中断，也必须能安全退化为**仅包含 `fault_pc` 与模块标识的最小可用故障包**，绝不因二次崩溃而丢失现场。

### 3.3 跨载体与挂起协程堆栈拼接

对于已安全挂起或跨核迁移的协程，调度器在挂起/迁移点发布版本化的延续锚点。采集器仅在**所有权、栈范围边界与 `stack_segment_gen` 全部匹配**时才拼接已停止的栈段；若目标任务正在另一载体上运行，则仅读取已知安全快照或写入显式 `Unavailable` 标记，**严禁在任务迁移后跟踪悬垂的旧栈指针**。

### 3.4 平台 DWARF 5 档案与离线符号化

离线符号化器（`keel inspect` / `keel debug` 诊断管线）通过故障包中的 `artifact_id` 与 `rel_pc` 匹配对应调试伴生文件（Sidecar）：

* **ELF（Linux `x86_64` / `aarch64`）**：采用 **DWARF 5**，通过 ELF Build-ID 索引分离调试数据（split debug sidecar）。
* **Mach-O（macOS `arm64`）**：采用 **DWARF 5**，封装于由 Mach-O UUID 精确匹配的 `.dSYM` 包内。

离线读取器必须展开 AOT 内联调用链（inline chain）、应用构建缓存的路径重映射规则，并对缺失或校验不匹配的调试信息显式标注 `[missing]` / `[mismatched sidecar]`。**Debug 原生轨道与 Release AOT 下的内联帧精确归因均作为对应平台的发布验收门禁。**
