# ADR-D1：原生 Debug 消费边界、目标 ABI 与 FunctionArtifact v0.1 契约

- **关联工单**：`KOV-343`（`https://linear.app/jihuayu/issue/KOV-343`）
- **版本与里程碑**：`v0.5.1 — 后端 ADR 与 LLVM 受控 PoC`（`research:design`）
- **状态**：`Design Accepted for Experimental Slicing`（**注意：本 ADR 定案仅冻结研究与切片契约，不代表原生 Debug 后端已生产可用，亦不改写 `v0.5.1` 默认 LLVM 后端路径**）
- **固定源码审计基线**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`
- **关联设计依据**：
  - `01｜共享语义、缓存身份与编译资源基础设计`（`https://linear.app/jihuayu/document/01共享语义缓存身份与编译资源基础设计-9ba587afa8dd`）
  - `02｜原生 Debug 后端、ABI 与函数级增量设计`（`https://linear.app/jihuayu/document/02原生-debug-后端abi-与函数级增量设计-81af5b804b79`）
  - `05｜研究参考、证据边界与实验登记`（`https://linear.app/jihuayu/document/05研究参考证据边界与实验登记-a476af4e6353`）
  - `07｜远期交付路线、跨模块契约与验收门禁`（`https://linear.app/jihuayu/document/07远期交付路线跨模块契约与验收门禁-d34b2dbc14c5`）
- **上下游契约关联**：消费 `KOV-324`（增量语义查询）、`KOV-289`（确定性身份）、`KOV-97`（本地产物存储）、`KOV-332`（LLVM lowering 上移边界）与 `KOV-323`（D0 既有 Debug 分片 CGU 增量基线）；为下游 `KOV-344`（D2 UI 热更新协议）、`KOV-345`（D3 LLVM 同 ABI 函数补丁 PoC）及 `N-01..N-12` 实验提供统一函数产物输入。

## 1. 背景与核心研究问题

当前 Kovar 编译器采用全程序闭世界单模块编译管线：纯 Kovar Stage-1 前端（`stage1/*.keel`）完成语法解析、模态所有权检查（R1–R7）与 `TypedHIR/HirCfg` 构建，序列化为文本 `KIR 2` 后交由 C++20 `LlvmLowerer`（`src/codegen/llvm_backend.cpp`，9,665 行）及 `llvm_stackless.cpp`（988 行）生成目标机器码并调用内嵌 LLD 23 链接。

在日常交互式开发（单函数编辑-检查-运行、测试迭代、UI 状态保持热更新）中，即便开启现有 `-O0` 分片 CGU 缓存（`src/codegen/llvm_backend.cpp:9349-9448`），仍受三项结构性限制：

1. **后端语义耦合未闭合**：结构体/枚举尺寸对齐（`stage1/target_layout.keel:80` -> `keel_backend_layout_open`）、C/FFI ABI 寄存器与 `sret`/`byval` 分类（`src/codegen/llvm_exports.inc:66-293`）、跨岛逃逸辅助函数（`src/codegen/llvm_evacuate.inc:1-222`）与无栈协程状态机拆分（`src/codegen/llvm_stackless.cpp:168-420`）仍留在 C++/LLVM 层；若直接编写第二后端而不先上移这些职责，必然产生两套分叉的语言语义权威。
2. **缺乏后端无关的函数级可重定位产物契约**：现有 CGU 缓存键（`kir_cache_digest`，`llvm_backend.cpp:9357`）绑定整段分片原始 KIR 文本与进程临时路径，未分离稳定逻辑身份（`LogicalItemId`/`InstanceId`）与内容版本（`BodyRevision`/`ActionKey`），无法直接复用于跨工作树缓存（`F-10`）和同 ABI 热补丁装载（`D2`/`D3`）。
3. **代码生成、链接与安装包体积经常被混谈**：即便某个函数可由纯 Kovar 后端直接生成 ELF `.o`，也不自动消除系统链接器/LLD 耗时，更不等于发行版 SDK 已无需可选 LLVM Release 组件。

本 ADR 解决的核心问题是：**在不引入第二语义权威的前提下，冻结共同语义消费面、首轮目标 ABI 契约与 `FunctionArtifact v0.1` schema，使纯 Kovar 原生 Debug 后端、LLVM 极薄桥接层、跨项目缓存与热替换共享同一可验证底座。**

## 2. 架构选项比较与裁决

| 候选路线 | 核心机制 | 优势 | 风险与拒绝/限定理由 | D1 裁决 |
| :--- | :--- | :--- | :--- | :--- |
| **选项 A：纯 Kovar 直出后端 + 允许有界局部 `LoweredFunction` pass** | 消费 Stage-1 统一产出的 `LoweredFunction`（已脱糖 CFG、显式布局、显式 ABI 槽位与清理链），在函数内运行线性复杂度局部 pass（临界边拆分、稳定栈帧分配、冷 trap 块外提、受限局部寄存器缓存），直接输出 `FunctionArtifact` 与标准目标对象 | 零第三方重依赖、完全受控于纯 Kovar 自举代码库、局部 pass 显著改善栈帧膨胀与调试映射可读性 | 需把当前散落在 `llvm_*.{cpp,inc}` 的布局/ABI/逃逸/协程拆分先行上移到 Stage-1（由 `KOV-332`/`KOV-358`/`KOV-359` 分步承接） | **采纳为主方向** |
| **选项 B：全编译器字面单趟直出（Single-Pass Compiler 约束）** | 解析源码的同时一遍发射机器码，禁止中间 CFG 或函数内多趟扫描 | 理论上单文件冷启动分配最少 | Kovar 具备跨函数类型推导、模态世界流分析（`move_flow.keel`）、泛型单态化、`meta.size_of` 编译期求值与非词法清理链；字面单趟要么阉割语言语义，要么被迫回填大量脆弱跳转补丁 | **拒绝作为约束**（允许函数级有界局部 pass） |
| **选项 C：Copy-and-Patch 预编译二进制模板拼接后端** | 离线用 Clang/LLVM 编译 C/IR 算子模板库，运行期按字节拷贝 stencil 并打重定位补丁 | 算子级机器码质量接近 `-O1` 且拼接极快 | 模板矩阵随目标架构 × ABI × 类型宽度组合增长，且与调试行表/DWARF 局部变量位置配合需专门实测；不预设其优于或劣于手写直出，交由独立实验工单验证 | **不在本单预设结论，归属远期独立实验 `KOV-84`** |
| **选项 D：引入 Cranelift / QBE / 第三方编译后端库** | 通过 Rust/C FFI 接入外部中端 IR 与寄存器分配器 | 省去手写指令编码与寄存器分配初始工作量 | 违背 Kovar 去外部重工具链与纯 Kovar 自举治理方向（`v0.4.2 De-C++`），增加跨语言构建、FFI 序列化拷贝与长期上游跟进负担 | **拒绝** |
| **选项 E：仅依赖现有 LLVM `-O0` 分片 CGU 缓存** | 维持 `build_sharded_objects`（2–16 分片）+ 内嵌 LLD | 已在主干可用，覆盖全语言特性 | 单次冷失配仍需初始化 `TargetMachine` 与 `SelectionDAG/FastISel`，且无法剥离 Debug 核心包的重型 C++/LLVM 体积 | **保留为 `KOV-323`（D0）近期生产对照基线** |

## 3. 共同语义消费边界与现状源码审计台账

### 3.1 三层下降边界（严禁第二语义权威）

所有后端（纯 Kovar 原生 Debug 后端与 LLVM Release/全特性桥接后端）必须严格在 **层 2（`LoweredModule` / `LoweredFunction`）** 之后分流，绝不允许任何后端自行重算类型推导、模态借用、字段偏移或 ABI 分类：

1. **层 1 — 语言语义权威（Stage-1 `TypedHIR` + `HirCfg`）**：完成名称解析、泛型单态化、R1–R7 模态世界规则、移动与 `errdefer`/`using` 义务检查及编译期 `comptime_vm` 求值。
2. **层 2 — 共同语义下降契约（`LoweredFunction v0.1`）**：将所有隐式语言协议显式化为后端无关的数据结构：确定性 `LayoutDescriptor`、目标调用约定分类后的物理参数/隐藏参数（`sret_ptr`/`closure_env_ptr`/`coro_frame_ptr`）、受检算术溢出分支 + `keel_trap_with_kind` 冷调用、`keel_evacuate.<type>` 逃逸 thunk、4-word 运行时清理链（`keel_cleanup_push`/`disarm`/`unwind_to`）以及 `dyn Trait` 虚表布局。
3. **层 3 — 目标机器发射与容器适配（`FunctionArtifact v0.1` -> ELF/Mach-O/COFF/CodeUnit）**：原生后端执行函数内局部栈槽/寄存器分配、指令编码、`.eh_frame` 与 DWARF 行表/变量位置生成；LLVM 桥接后端将同一份 `LoweredFunction` 机械映射为 LLVM IR 以执行 `-O2/-O3` 全局优化或补齐尚未原生化的特性。

### 3.2 `jihuayu/keel @ 8bea5cd6` 十二项语义生产者审计结果

完整机器可读台账见 `research/d1_native_debug/abi_and_capability_matrix.json`。核心事实摘要如下：

| 编号 | 语义域 | 现状真实生产者（文件与行号） | 尚存 C++/LLVM 耦合点 | 现状事实状态 | D1 消费边界裁决 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `S01` | `TypedHIR` 与显式 CFG 终结符 | `stage1/hir.keel:1-140`, `stage1/hir_cfg.keel:6-120` | 无 | `available` | 直接作为层 1 唯一输入 |
| `S02` | R1–R7 模态世界与移动/清理流 | `stage1/hir_modal.keel:7-180`, `stage1/move_flow.keel:8-140` | 无 | `available` | 层 1 静态证毕，后端零重检 |
| `S03` | 结构体/枚举/闭包尺寸对齐与偏移 | `stage1/target_layout.keel:9-115` | `runtime_abi.keel:53-57` 调 `keel_backend_layout_open/get` -> `llvm_backend.cpp:9205-9227` (`llvm::DataLayout`) | `llvm_coupled` | 在 Stage-1 实现纯 Kovar `TargetLayout`，通过 `KOV-359 (N-02)` 与 LLVM `DataLayout` 做逐字节差分对拍 |
| `S04` | C/FFI ABI 寄存器、`sret`、`byval` 与扩展 | `src/codegen/llvm_exports.inc:66-293` | `c_abi_argument` 与 `emit_c_export` 全在 C++ | `llvm_coupled` | 上移至 Stage-1 `AbiClassifier`，产出 `FunctionArtifact.contracts.abi_signature`（`KOV-332`/`KOV-359`） |
| `S05` | 24B German `String`/集合/枚举跨岛逃逸 | `stage1/evacuation.keel:11-120`, `llvm_evacuate.inc:1-222` | `keel_evacuate.<mangled>` 辅助函数在 C++ 合成 | `llvm_coupled` | 在层 2 显式生成 `evacuation_thunk` 函数产物，双后端发射同名同 ABI 符号（`KOV-358`） |
| `S06` | 4-word 运行时清理链与 `isolate` 展开 | `stage1/native_cleanup.keel:9-140`, `native_isolate.keel:14-120` | 仅局部变量挂靠 `llvm_backend.cpp:427` | `available` | 原生后端直接复用显式运行时调用链（零 C++ Itanium EH personality 依赖） |
| `S07` | 受检算术溢出、除零、越界与类型化 trap | `llvm_backend.cpp:1011,2084-2105,2523-2545` | 使用 `llvm.sadd.with.overflow.*` 内建 | `experimental` | 层 2 显式降级为带溢出标志跳转 + 冷块调用 `keel_trap_with_kind(i32, ptr)` |
| `S08` | 闭包捕获环境布局与入口包装 thunk | `target_layout.keel:62-71`, `llvm_backend.cpp:2761-2795` | `closure_entries_` 在 C++ 合成 | `experimental` | 统一为 16B 胖对 `{code_ptr, env_ptr}`，以 `closure_entry` + 伴随逃逸/析构 thunk 产物组表达 |
| `S09` | `dyn Trait` 胖指针与 Witness 虚表 | `stage1/dyn_traits.keel:32-240`, `llvm_backend.cpp:1810-1895` | `emit_vtables` 与 `vtable_thunks_` 在 C++ | `llvm_coupled` | 上移至 `LoweredModule` 只读数据段与 shim thunk 产物（`KOV-358`） |
| `S10` | 无栈协程帧计算与挂起状态机 | `src/codegen/llvm_stackless.cpp:168-420` | 深度绑定 `llvm.coro.id/size/begin/suspend/end` | `llvm_coupled` | **D1/G1–G3 明确标为 `unimplemented`**；须待 `KOV-332`/`KOV-358` 将状态机拆分上移至 Stage-1 后再开启原生支持，严禁静默伪装支持 |
| `S11` | DWARF 行表、局部变量位置与崩溃符号化 | `llvm_backend.cpp:613-735`, `debug_decode.cpp:29-338` | 依赖 `llvm::DIBuilder` 与 `llvm::symbolize` | `llvm_coupled` | `FunctionArtifact` 携带逻辑 `source_map` 与栈槽描述；ELF 适配器直写 `.eh_frame` 与 DWARF5 子集（`KOV-364 N-08`） |
| `S12` | `-O0` 分片 CGU 缓存与可执行链接 | `llvm_backend.cpp:8876,9037,9349-9498,5570-5885` | 内嵌 `lld::elf/macho/coff::link` | `available` | 严格分离「对象生成」「链接器路径」「SDK 安装包体积」三轴，由 `KOV-323` 提供分片增量对照输入 |

## 4. 三层粒度契约：函数/闭包单元 vs 源码块 vs 机器基本块

为避免把缓存粒度、调试粒度与重定位粒度混为一谈，本 ADR 冻结以下三层严格区分的契约：

| 维度 | 函数 / 闭包入口单元（`FunctionArtifact` / `InstanceId`） | 源码区域（`SourceRegionId`，`sreg:N`） | 机器基本块（`MachineBlockId`，`mbb:N`） |
| :--- | :--- | :--- | :--- |
| **物理与契约边界** | 遵循标准调用约定（栈帧 16B 对齐、被调用者保存寄存器契约、明确定义的入参/出参与隐藏参数） | 词法块、`match` 分支、`using`/`errdefer` 清理作用域、内联表达式区间 | 后端指令选择、临界边拆分或冷 trap 外提产出的连续指令区间 |
| **跨编译稳定性** | **高**：函数体内部编辑不改变 `LogicalItemId` 与 `InstanceId`；若签名/布局未变则 `PublicContractDigest` 与 `abi_signature_digest` 亦保持不变 | **中**：随局部语句增删发生行号平移，但逻辑作用域树可做 AST diff 映射 | **低**：寄存器分配策略、栈槽偏移或条件跳转反转都会改变基本块切分与活跃寄存器集合 |
| **能否作为独立缓存与重定位补丁单元** | **是（近期唯一采用粒度）**——天然匹配 ELF/Mach-O/COFF 符号重定位、函数指针同一性及热更新 `CodeUnit` 替换边界 | **否（近期不采用）**——将源码块拆成独立可替换机器码需将所有跨块局部变量提升为逃逸上下文结构，破坏寄存器与栈帧局部性（留待 `KOV-375 H-07` 实证评估） | **绝不采用**——机器基本块强耦合宿主的物理寄存器存活集、标志位（`EFLAGS`/`NZCV`）与栈指针瞬时偏移，跨版本补丁代价与出错风险极高 |
| **在 `FunctionArtifact v0.1` 中的位置** | 顶层独立产物（或 `grouping` 关联的闭包/协程产物组） | `payload.source_map.regions[]`（服务断点、覆盖率与细粒度失效定位） | `payload.source_map.machine_blocks[]`（服务冷热布局、`.eh_frame` 区间与 `sreg` 逆向栈回溯） |

## 5. 首轮实验宿主 Target 与六平台 ABI 矩阵

### 5.1 首轮完整实验宿主 Target 选择：`x86_64-unknown-linux-gnu`（ELF64 + SysV AMD64）

D1 选定 **`x86_64-unknown-linux-gnu`** 作为原生 Debug 后端的首轮完整实验宿主 target（`T0-linux-x86_64`），理由如下：

1. **验证基础设施一致**：Swarm 自动化验证节点、GitHub Actions Linux Runner 与 `jihuayu/kovar-benchmarks` 云端基准机均为 `x86_64-unknown-linux-gnu`，可直接与 `E0` 采集器及 GDB/LLDB/readelf/llvm-dwarfdump 对拍。
2. **容器与调试链路最正交**：ELF64 + `.eh_frame` + DWARF5 无需处理 macOS `Mach-O` 强制 ad-hoc 代码签名与 `N_OSO` 外部 `.o` 留存约束（见 `llvm_backend.cpp:9435,9465`），也无需在首轮绑定 Windows COFF `.pdata`/`.xdata` SEH 展开表与 PDB 生成。
3. **ABI 边界覆盖代表性强**：SysV AMD64 同时包含 6 整数寄存器（`rdi..r9`）、8 浮点寄存器（`xmm0..xmm7`）、`<=16B` 双八字节（eightbyte）寄存器分类及 `>16B` 隐藏 `sret`（占用 `rdi` 导致后续参数整体右移）与 `byval` 栈传参，能在首轮就把“源码签名 vs 物理 ABI 签名”契约压实。

> **平台推进节奏**：首轮实验跑通 `T0 (x86_64-unknown-linux-gnu)` 后，第二顺位在 `KOV-359 (N-02)` 联合验证 `T1 (aarch64-unknown-linux-gnu)` 与主力开发机 `T2 (aarch64-apple-darwin)` 的 AAPCS64/DarwinPCS 分类与 Mach-O 适配，随后再扩展 `T4 (x86_64-pc-windows-msvc)`；`T3 (x86_64-apple-darwin)` 与 `T5 (aarch64-pc-windows-msvc)` 保持延后或暂不支持。

### 5.2 为什么「源码签名相同」绝不足以证明 ABI 兼容？

结合 `src/codegen/llvm_exports.inc:66-166` 的真实分类规则，任意两版编译产物或热更新补丁若只比较源码级签名字符串（如 `fn process(cfg: Config, flag: bool) -> Outcome`），在以下五类常见演进中会发生**静默寄存器错位或栈破坏**：

1. **隐藏返回指针（`HiddenSret`）翻转**：在 SysV64 / AAPCS64 上，当 `Outcome` 从 `16B`（`DirectRegPair`：`rax, rdx` 或 `x0, x1`）新增一个 `u8` 字段变为 `24B` 时，源码函数签名一字未改，但物理 ABI 插入隐藏首参 `sret_ptr`（SysV64 占用 `rdi` 并将原首参推入 `rsi`；AAPCS64 占用专用 `x8`；Win64 则在 `>8B` 或非 2 的幂尺寸如 `12B` 时即翻转 `rcx`）。
2. **结构体内叶节点类型或对齐变化**：在 SysV64 上，同样是 `16B` 结构体，`{ i64, f64 }` 通过 `(rdi, xmm0)` 传递，而 `{ i64, i64 }` 通过 `(rdi, rsi)` 传递；在 AAPCS64 上，`{ f32, f32, f32 }` 作为 HFA 通过 `(s0, s1, s2)` 传递，一旦把其中一个字段改为 `u32` 则整体退化为通用整数寄存器打包。
3. **窄整数零/符号扩展（Sub-32-bit Extension）差异**：DarwinPCS 要求 `<32-bit` 整数由调用方完成 `sext32`/`zext32`（`llvm_exports.inc:79-82`），而标准 Linux AAPCS64 允许高 32 位未定义。
4. **运行时清理链与协程挂起协议变化**：普通同步函数与带 `may_suspend` 协程轮询入口（携带 `coro_frame_ptr` 与 `CoroPollStatus_i32` 返回值）或 4-word 清理链回调在栈展开与取消轮询上完全不同。
5. **函数指针同一性（Function Pointer Identity）与闭包胖对**：被取地址导出供比较的函数符号（`address_exports`）必须具备唯一规范入口（`canonical_symbol_required`），热替换时只能更新函数转发表或跳转桩而不能让既有函数指针比较失真；闭包统一采用 16B `{code_ptr, env_ptr}`，捕获环境尺寸变更虽不改 `{code_ptr, env_ptr}` 调用形态，却会破坏旧实例环境读取与 `keel_evacuate` 辅助函数（`03_closure_env_cleanup.json`）。

因此，`FunctionArtifact v0.1` 强制要求同时记录并区分 `source_signature_digest` 与融合了目标调用约定、完整依赖 `layout_digest`、隐藏参数表、清理/运行时协议版本与函数指针同一性模式的 **`abi_signature_digest`**。

## 6. `FunctionArtifact v0.1` 规范与黄金样例

### 6.1 核心结构不变量（由 `artifact_validator.py` 强制校验）

1. **稳定逻辑身份与内容摘要严格解耦**：
   - `identity.logical_item_id`（如 `item:pkg.math::checked_linear_step`）与 `identity.instance_id`（单态化实例或合成 thunk ID）在函数体编辑前后保持恒定；
   - `body_revision`、`public_contract_digest`、`action_key` 与 `artifact_digest` 均采用 `sha256:<64-hex>`，严禁将内容哈希碎片混入 `logical_item_id` 或 `instance_id`。
2. **零工作树路径、零进程瞬时地址污染**：
   - 严禁出现 `/Users/...`、`/home/...`、`/working_dir/...`、`/tmp/...`、`C:\...` 或 `0x7f...`/`0x55...` 进程内指针；
   - 源码映射统一使用包相对逻辑路径（如 `pkg:math/src/linear.kova`），所有跨符号引用统一通过符号名 + `relocations[]` 表达。
3. **诚实能力覆盖标记（严禁静默回退伪装）**：
   - `contracts.semantic_coverage.silent_llvm_fallback_forbidden` 恒为 `true`；
   - 当特性处于 `unsupported` 或 `unimplemented` 时，`payload.code_sections` 必须为空数组 `[]`，且必填 `unsupported_features` 与承接工单 `followup_issue_or_experiment`。

### 6.2 四份黄金样例覆盖面（`research/d1_native_debug/examples/`）

- `01_scalar_checked_add.json`：普通函数 `pkg.math::checked_linear_step`，展示 `TypedHIR/CFG` 受检整数算术、溢出冷分支重定位至 `keel_trap_with_kind`、`Result[i64, MathErr]` 16B `(rax, rdx)` 返回以及 `sreg` 与 `mbb` 分离映射（`status: "supported"`）。
- `02_aggregate_ffi_sret.json`：`@export("c")` 边界函数 `pkg.wire::pack_packet_header`，展示 32B 返回结构体触发 SysV64 隐藏首参 `sret_ptr (rdi)`、24B 入参走 `byval` 栈槽、`u8` 入参 `zext32` 右移至 `rsi`，直观证伪“源码签名相同即 ABI 兼容”（`status: "experimental"`）。
- `03_closure_env_cleanup.json`：逃逸闭包入口 `pkg.ui::make_counter_handler$closure#0`，展示隐藏 `closure_env_ptr (rdi)`、32B 捕获环境 `{ String(24B), i64(8B) }`、Stage-1 4-word 运行时清理链（`keel_cleanup_top/push/disarm/unwind_to`）及伴随逃逸 thunk 组（`status: "experimental"`）。
- `04_coroutine_poll_group_unsupported.json`：无栈协程入口 `pkg.net::fetch_header_async$coro_ramp` 及其 `$coro_resume`/`$coro_destroy` 产物组，诚实记录当前帧布局与挂起状态机仍耦合于 `src/codegen/llvm_stackless.cpp:168-420`，显式标注 `status: "unimplemented"` 并指向 `KOV-332` 与 `KOV-358 (N-01)`。

## 7. LLVM 差分验证语料与三维能力矩阵

为杜绝“部分子集跑通就宣称可替代 LLVM”或“单文件生成 `.o` 就宣称零工具链体积”，D1 建立以下正交验证矩阵（机器可读定义见 `abi_and_capability_matrix.json`）：

### 7.1 差分验证语料分层（对接 `E0` `C0–C7`）

- **`DC-01` 标量与控制流核（对应 `C0`）**：64/32/8 位整数、布尔、浮点、短路分支、循环与递归，对比原生 ELF64 与 LLVM `-O0` 的进程退出码、标准输出及 `keel_trap_with_kind` 错误码。
- **`DC-02` 值聚合与模态引用核（对应 `C1`/`C2`）**：结构体、带标签/niche 枚举、`Option`/`Result`、切片边界检查与 24B German `String` 只读视图。
- **`DC-03` 跨 ABI 边界对拍核（对应 `C2`/`C3`）**：**原生编译 caller -> Clang/LLVM 编译 callee** 与 **Clang/LLVM 编译 caller -> 原生编译 callee** 双向交叉调用，覆盖 `1B/2B/4B/8B/12B/16B/24B/32B` 结构体、奇数对齐字段、HFA 浮点簇与 9+ 参数栈溢出。
- **`DC-04` 闭包、4-word 清理链与 `isolate` 核（对应 `C2`/`C5`）**：正常返回、`Result` 提前返回与 `isolate` 捕获 trap 三条路径下 `errdefer`/`using` 逆序执行次数与内存零泄漏验证。
- **`DC-05` 显式阻断特性门禁核（对应 `C3`/`C5`/`C6`）**：包含无栈协程、`dyn Trait` 虚表及 `wasm32` 目标的负向测试集，验证原生后端在未实现前 **100% 返回结构化能力诊断或按显式声明路由至 LLVM 通道**，绝不生成损坏机器码或静默混算进原生速度分母。

### 7.2 生成 · 链接 · 安装体积三维状态表

| 维度 | 子项 | LLVM 后端现状 | 原生 Debug 后端（D1 定案后目标态） | 验证出口 |
| :--- | :--- | :--- | :--- | :--- |
| **1. 代码生成（Codegen）** | 标量/控制流/受检算术/值结构体/`sret`/闭包/4-word 清理链 | `supported` | `experimental`（首轮仅限 `x86_64-unknown-linux-gnu`） | `KOV-358 (N-01)` / `KOV-359 (N-02)` / `KOV-361 (N-04)` |
| **1. 代码生成（Codegen）** | `dyn Trait` 虚表、跨岛集合逃逸、无栈协程状态机 | `supported` | `unimplemented`（待 Stage-1 上移完成后解锁） | `KOV-332` / `KOV-358 (N-01)` |
| **1. 代码生成（Codegen）** | `-O2/-O3` 全局向量化优化、`wasm32` 后端 | `supported` | `unsupported`（长期由可选 LLVM Release 组件承担） | 设计排除项 |
| **2. 链接路径（Linking）** | 内嵌 LLD 23 全平台链接 | `supported` | `supported`（标准 SDK 可直接用内嵌 LLD 链接原生 `.o`） | `KOV-323 (D0)` / `KOV-362 (N-06)` |
| **2. 链接路径（Linking）** | 宿主系统链接器（`ld`/`ld64`/`link.exe`）与热补丁内存装载 | `experimental` | `experimental`（分别面向轻量包与热重载，不混为一谈） | `KOV-345 (D3)` / `KOV-365 (N-09)` / `KOV-370 (H-02)` |
| **3. 安装体积（Packaging）** | 完整版 SDK（含 LLVM/LLD） vs 轻量版 `core-debug-lite`（不含 LLVM） | 完整版 `supported` | 轻量版 `unimplemented`（须证明自举链与可选插件下载闭环后才可声称减重） | `KOV-367 (N-11)` / `KOV-159` |

## 8. 待定项处置与后续分阶段实现切片（`G1`–`G5`）

| 待定设计项 | 本 ADR 处置结论 | 承接工单 / 实验 |
| :--- | :--- | :--- |
| Stage-1 独立 `TargetLayout` 与 `AbiClassifier` 上移 | 采纳，先在 `x86_64-unknown-linux-gnu`、`aarch64-linux`、`aarch64-darwin`、`x86_64-windows-msvc` 四目标与 LLVM `DataLayout` 100% 对拍零偏差 | `KOV-332`, `KOV-359 (N-02)` |
| `LoweredFunction` 最小闭合边界（含逃逸 thunk 与受检算术） | 采纳，协程状态机上移前显式标 `unimplemented` | `KOV-358 (N-01)` |
| 函数内寄存器分配复杂度（全栈槽 vs 局部缓存 vs 简化线性扫描） | 待实验量化编译耗时与 `-O0` 运行耗时权衡后再定默认档 | `KOV-361 (N-04)` |
| `FunctionArtifact` 磁盘容器（直接标准 ELF `.o` + sidecar 元数据 vs 独立自定义容器转 `.o`） | 待实验对比序列化/链接器直喂开销后拍板 | `KOV-362 (N-06)` |
| 原生 DWARF5 行表、栈槽变量观察与 `.eh_frame` 展开可靠性 | 待 GDB/LLDB 与崩溃符号化盲测达标后解锁 | `KOV-364 (N-08)` |
| 同 ABI 热补丁装载与 UI 状态保活协议 | 直接复用本单 `FunctionArtifact.identity` 与 `contracts.abi_signature` | `KOV-344 (D2)`, `KOV-345 (D3)` |
| Copy-and-Patch 模板后端是否值得引入 | 不在本单预设结论，独立立项评估收益/模板维护成本 | `KOV-84` |

### 下游最小实现切片与门禁路线

1. **切片 `G1`（纯 Kovar 布局与 ABI 分类器，`KOV-359`）**：在不改后端代码生成的前提下，用纯 Kovar 实现 `TargetLayout` 与 `AbiClassifier`，对 `DC-02`/`DC-03` 随机生成结构体做 10,000 组交叉对拍，尺寸/对齐/字段偏移/寄存器分类与 LLVM `DataLayout` + `Clang` 100% 一致。
2. **切片 `G2`（`LoweredFunction` 闭合与 `T0` 最小 ELF64 发射，`KOV-358` + `KOV-362`）**：在 `x86_64-unknown-linux-gnu` 上打通 `DC-01`–`DC-04` 子集的 `FunctionArtifact v0.1` 生成与双向 C/LLVM 交叉链接运行，未支持特性 100% 触发结构化阻断诊断。
3. **切片 `G3`（调试、展开与函数级缓存接入，`KOV-364` + `KOV-357`）**：验证断点命中、参数/局部变量读取、trap 栈回溯与跨工作树 `FunctionArtifact` 缓存命中零误命中。
4. **切片 `G4`（与 `KOV-323` D0 基线的端到端配对基准，`KOV-368 N-12`）**：在相同支持分母上对比原生 Debug 通道与既有 LLVM 分片 CGU 通道的冷/热增量编译耗时、峰值进程树 RSS 与磁盘写入字节；未通过 `confirm` 门禁前绝不切换默认 `--debug` 后端。
5. **切片 `G5`（第二架构扩面与可选 LLVM 分包验证，`KOV-367 N-11`）**：扩展 `aarch64-apple-darwin` / `aarch64-unknown-linux-gnu` 并实测 `core-debug-lite` 分包净体积与按需安装 Release 插件体验。
