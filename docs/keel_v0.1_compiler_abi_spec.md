# Keel v0.1 编译器 ABI、内部调用约定与离线故障符号化规范（草案）

本文档定义 **Keel（龙骨）v0.1** 跨独立编译产物的二进制接口契约、内部调用与所有权交接约定，以及无分配致命故障采集与离线符号化协议。本规范与 [主语言规范](keel_v0.1_language_spec.md)、[注解规范](keel_v0.1_annotations_spec.md) 及 [构建规范](keel_v0.1_build_spec.md) 正交配合：产物读取器与链接/装载器无需了解编译器内部查询引擎即可校验 ABI 兼容性。

---

## 1. 目标描述符、规范编码与兼容性指纹

### 1.1 目标与产物描述符（Target & Artifact Descriptor）

每个独立编译的 Keel 产物（目标文件、静态库、动态装载模块或可执行镜像）必须携带版本化的规范描述符，包含以下字段：

| 字段类别 | 规范字段 | 说明 |
| :--- | :--- | :--- |
| **协议版本** | `schema_version`、`keel_abi_major`、`keel_abi_minor` | 标识描述符格式版本与 Keel ABI 主/次版本号 |
| **目标平台** | `target_triple`、`endianness`、`pointer_width`、`data_layout` | 规范化目标三元组、字节序、指针宽度与对齐/布局规则 |
| **调用与指令集** | `calling_conv_profile`、`required_cpu_features` | 目标 PCS 档案及代码生成所依赖的必选 CPU 特性集合 |
| **运行时与元数据** | `runtime_abi_version`、`public_layout_rev`、`dict_rev` | 运行时 ABI 版本、公开类型布局修订号与泛型字典布局修订号 |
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
2. **调用点 `ContextFrame`**：传递当前域级指针与任务级派生帧（参见 [语言规范 §5.1](keel_v0.1_language_spec.md#51-%E9%9A%90%E5%BC%8F%E4%B8%8A%E4%B8%8B%E6%96%87implicit-context%E7%BB%93%E6%9E%84%E5%8C%96%E4%BE%9D%E8%B5%96%E6%B3%A8%E5%85%A5%E4%B8%8E%E5%88%86%E7%BA%A7%E4%BD%9C%E7%94%A8%E5%9F%9F)）。
3. **泛型字典（Generic Dictionaries）**：按类型参数与 Trait 约束的声明顺序排列（含受限常量泛型参数规范值与 `TypeMetadata`/`ValueOps`）。
4. **闭包环境或方法接收者（Closure Env / Receiver）**：若为带捕获闭包则传入 `env_ptr`，若为方法则传入 `self` / `mut self` / `move self`。
5. **显式源码参数**：按源码声明顺序依次排列。

直接结果返回、栈对齐、调用方/被调方保存寄存器及溢出（spill）义务完全遵循对应目标平台的原生 PCS；有栈协程切换点必须完整保存与恢复调度器载体状态。

### 2.3 C 边界与所有权/清理交接契约

* **C 入口与跳板边界**：`@extern(abi: .c)` 导入与 `@export` 导出入口严格遵守目标平台 C ABI；由 Keel 生成的跳板在进入 Keel 域前负责建立合法的 `ContextFrame` 与栈切换契约（参见 [注解规范 §4.5](keel_v0.1_annotations_spec.md#45-%E5%8E%9F%E7%94%9F-c-ffi-%E4%B8%8E%E6%9C%89%E6%A0%88%E5%8D%8F%E7%A8%8B%E5%AE%89%E5%85%A8%E4%BA%A4%E4%BA%92%E6%B3%A8%E8%A7%A3extern-%E4%B8%8E-export)）。
* **借用与 `move` 交接**：只读与 `mut` 参数在整个调用期间保持借用状态；`move` 参数成功交接后，**唯一清理义务在被调方入口处转移给被调方**，调用方不得重复清理。
* **完整结果初始化**：无论是正常返回还是返回 `Result[T, E]` 错误变体，被调方都必须按规范布局初始化唯一且完整的结果槽位；带 `@borrow` 标注的借用返回值其来源证明跨调用边界保留。
* **确定性清理与禁跨 C 展开**：活跃所有者按块级 `defer` 与 `ErrorManager` 协议执行幂等清理；**绝不存在隐藏的用户析构函数（Drop）、重复 `close` 或跨 C 边界的栈展开（Unwind）**。

---

## 3. 原始故障记录与离线调试符号化

### 3.1 定长原始故障包（Raw Trap Packet）

当协程或任务触发受控 `trap`（如越界、除零、借用守卫冲突或显式 `panic`）时，**v0.1 确定性采集一个版本化、固定容量的预分配致命故障包并中止进程**（可恢复的单任务隔离 `IsolateTask` 延后至 v0.2）。该原始故障包包含：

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
