# RFC-0017：编译器可信验证（`keelc reduce` + 形式化翻译验证）与安全字节码 LLDB/MCP 原生调试架构

| JEP / RFC 元数据 | 内容 | 
| ----- | ----- | 
| **RFC Number** | 0017（格式参考 [OpenJDK JEP 2](https://openjdk.org/jeps/2)） | 
| **Title** | 编译器可信验证（`keelc reduce` + 形式化翻译验证）与安全字节码 LLDB/MCP 原生调试架构 | 
| **Author / Owner** | Keel Verification, Debuginfo & Developer Experience Team | 
| **Type** | Feature | 
| **Scope** | Tooling, Verification & Debug (`keel_driver` · `keel_codegen` · `tests/`) | 
| **Status** | Draft | 
| **Tracking Issue** | [#108](https://github.com/jihuayu/keel/issues/108) |
| **Target Release** | Keel / Kova v0.3.0 – v1.0 | 
| **Component** | `src/driver/` · `src/codegen/llvm_backend.cpp` · `src/codegen/debug_decode.cpp` | 
| **Relates-To** | Issues `#87` (Testing/Shrinkers) · `#91` (MCP Agent REPL) · RFC-0001 (WASM) · RFC-0006 (Observability) · RFC-0012 (Why3 Hunting) | 
| **Created / Updated** | 2026-11-30 | 

## 1. Summary

构建一套双翼可信与调试基础设施：一翼面向**编译器自身正确性**，提供感知多包模块边界与 KIR 语义的自动故障缩减器 `keelc reduce`，以及针对自定义 LLVM Pass 与降级规则的 Alive2 / SMT 形式化翻译验证流水线；另一翼面向**开发者与 AI Agent 活体调试体验**，内嵌零 Python 版本锁定的 **LLDB Formatter Bytecode** 原生支持 24B German `String`、`SlotMap`、`Option`/`Result` 可视化，完善超大二进制 Split DWARF 与 WASM 调试契约，并通过受控只读 **LLDB MCP** 桥接赋能 Agent 根因定位。

## 2. Goals

1. 提供内置 `keelc reduce` 命令，能够将引发编译器崩溃（ICE）、自举固定点不一致（`stage2 != stage3`）或运行时误编译（miscompile）的多文件 Keel 工程或 KIR 模块自动缩减为 `<= 30` 行的最小自包含复现用例。

2. 建立针对 `keel_codegen` 自定义 LLVM IR 变换（`ProveIntegerChecksPass`、`HoistContextLookupPass`、`SelectedAggregateCallPass`）及 RFC-0013 新增属性降级规则的 Alive2 翻译验证（Translation Validation）门禁，在 CI 中机械证明变换前后语义精细化（Refinement）成立。

3. 为所有编译产物（Debug 默认内嵌、Release 写入 Debug Sidecar）生成 **LLDB Formatter Bytecode**，使 macOS Xcode、VS Code `lldb-dap` 与命令行 LLDB 在**无需加载外部 Python 脚本、零代码执行安全风险、零 Python 版本冲突**的前提下，开箱即用渲染 Keel 核心数据结构。

4. 对齐 LLDB 新一代数据检查语言（DIL）所需的 DWARF 5 类型描述符规范，加速 IDE 变量窗口对 Keel 结构体/切片的亚毫秒级求值，并补齐 Split DWARF（`.dwo`/`.dwp`）与 `wasm32`/`wasm64` DWARF 映射。

5. 在本地开发与测试态打通 `keelc mcp`（Issue `#91`）与受控 LLDB-DAP / LLDB MCP 会话，支持 AI Agent 以结构化原语检查断点处模态内存状态而无需脆弱的 PTY 文本抓取。

## 3. Non-Goals

1. 不将重型 Z3 / Lean 定理证明器链接进日常用户侧 `keelc` 发行二进制——形式化翻译验证（Alive2）仅作为核心仓独立验证工具与夜间/PR CI 门禁运行。

2. 不在线上生产进程开放基于 `ptrace` 的 LLDB MCP 挂载——生产环境动态观测严格走 RFC-0006 已确立的零 STW、有界预算 `rt_obs_stub` + `keel-obsd` 通道；LLDB MCP 严格限定于本地/CI 调试与核心转储/故障复现沙箱。

## 4. Success Metrics

1. **故障自动缩减效率**：面对 `stage1` 规模（`> 1.5 MB` 源码）人为注入的后端崩溃或误编译种子，`keelc reduce` 在 3 分钟内自动产出语法/类型合法的最小单文件 Keel 或 KIR 用例（体积缩减率 `>= 99%`）。

2. **自定义 Pass 零未验证重写**：`llvm_backend.cpp` 内全部自定义 IR Pass 在测试集上的每个改写实例 100% 通过 Alive2 等价性/精细化校验（`0 failed, 0 unsound`）。

3. **开箱即用原生调试体验**：在全新环境直接用 `lldb ./app` 或 VS Code `lldb-dap` 停在断点处，`frame variable` 直接显示 `String` 文本内容（自动透明区分 `<= 23B` 内联 SSO 与 `> 23B` 堆指针）、`SlotMap` 有效元素与 `generation`、`Result::Ok(v)` / `Result::Err(e)`，单次变量展开延迟 `<= 2 ms`。

4. **覆盖率引导 LIT 回归沉淀**：将下游生态仓（`keel-ui`、`keel-data`、`keel-script`）触发的新后端代码路径自动缩减沉淀为核心仓单元测试，使 `src/codegen/` 分支覆盖率提升 `>= 12%`。

## 5. Motivation

### 5.1 代码库现状短板审计（`jihuayu/keel @ 8bea5cd6`）

1. **近万行后端降级与激进自定义 Pass 缺乏形式化护栏**：`src/codegen/llvm_backend.cpp` 已膨胀至 9,665 行，且包含 `ProveIntegerChecksPass`（消除整数范围/边界检查）、`SelectedAggregateCallPass` 等直接改写控制流与调用签名的自定义 Pass。目前正确性仅靠 `llvm::verifyModule`（只查 IR 类型语法，不查语义等价！）和常规功能测试兜底。随着 RFC-0013 进一步引入 `noalias`、`nsw` 和 `!invariant.load`，一旦某处边界条件考虑不周，极易埋下只在 `-O3` 特定内联组合下才爆雷的隐蔽误编译。

2. **缺少感知多模块与 KIR 结构的 Bug 缩减器**：传统基于文本行的 `C-Reduce` / `C-Vise` 对具备严格模块导入、模态块约束和强类型 KIR 的 Keel 代码极易产生海量无效语法碎片（正如 Google 在 2025 US LLVM 指出的 C++ Modules 缩减失效痛点）；同时当前仓库也未集成 `llvm-reduce` 的 KIR 对应层。

3. **LLDB 调试核心类型“全是裸字节”且受困于 Python 绑定**：Keel 引以为傲的 24B German `String`（4B len + 4B prefix + 16B inline payload 或 ptr）、带代数保护的 `SlotMap`、压缩非空指针 `OPT_REF` 以及标记联合体 `Result[T, E]`，在原生 LLDB 下只能看到一堆十六进制字节或内部联合槽位。若编写传统 LLDB Python 脚本格式化器，不仅用户每次要手工配置 `.lldbinit`，还会踩中 macOS / Linux / Windows 发行版 LLDB 内置 Python 版本不兼容（Python Revlock）与任意代码执行安全拦截（不受信任仓库禁用 `.lldbinit`）。

### 5.2 LLVM DevMtg 2025–2026 前沿契机

2025 EuroLLVM 的 *How to reduce an llvm bug*、2025 US LLVM 的 *Towards Automatic Reduction of Module Bugs* 与 2026 EuroLLVM 索尼团队的 *Coverage directed codebase reduction for the procedural generation of LIT tests* 构建了完整的现代编译器测试缩减方法论；2025 US LLVM 的 *Translation Validation for LLVM's RISC-V Backend*（在 AArch64 检出 44 个真实误编译、RISC-V 初测即检出 2 个）与 2025 EuroLLVM 的 *How to trust your peephole rewrites* 展示了自动化形式验证的威力；而在调试器侧，Apple/Google 在 2025–2026 连续推出的 **LLDB Formatter Bytecode**、**Breaking the LLDB/Python Revlock**、**DIL（Data Inspection Language）**、**LLDB MCP** 与 **WebAssembly Debugging in LLDB**，完美契合 Keel 的跨平台零配置与 AI 原生定位！

## 6. Description

### 6.1 三层感知型自动故障缩减器 `keelc reduce`

`keelc reduce --test <predicate.sh> <target>` 采用由粗到细的三阶段确定性 Delta Debugging 管线，复用 Issue `#87` 的 Shrinker 基础设施：

1. **Stage A · 模块与依赖图裁剪（Module-Graph Delta Pass）**：针对多包/多文件工程（对齐 `mod.kova` Workspace，Issue `#88`），沿 `ModuleLoader` 拓扑逆序尝试整文件剔除、未引用 `pub` 导出内联化以及跨包依赖扁平化合并为单文件重放包，直接解决传统缩减器在模块边界卡死的问题。

2. **Stage B · Typed HIR / KIR 结构化缩减（Semantic Pass）**：在保证类型检查或 KIR 校验通过的前提下执行语法树/CFG 变换：将复杂函数体替换为 `trap` 或零值返回 `ret zeroinitializer`、消除无关结构体字段、将泛型实例固化为单一标量类型、折叠死分支并剥离无关 `with (mgr)` 挂载层。

3. **Stage C · LLVM IR 尾部对接 `llvm-reduce`**：当故障定位在 `LlvmBackend` 优化或指令选择阶段时，自动导出触发故障的 CGU `.bc` 并链接系统 `llvm-reduce-23` 完成指令级最小化。

4. **覆盖率驱动测试提炼（可选离线工具 `scripts/extract_coverage_lit.py`）**：定期在跑完 5 个下游生态仓集成测试后，对比核心仓 `llvm-cov` 分支增量，自动将独有覆盖路径缩减为 `tests/codegen/reduced_*.kir` 最小回归测试。

### 6.2 自定义 Pass 与 IR 降级规则的 Alive2 翻译验证流水线

1. **Pass 前后快照钩子**：在 `llvm_backend.cpp` 编译开启 `-DKEEL_TV_DUMP_DIR=<dir>`（仅 CI 验证构建启用）时，围绕每个自定义 Pass（`ProveIntegerChecksPass`、`HoistContextLookupPass`、`SelectedAggregateCallPass`、`LoopCallInlineBudgetPass`）自动成对导出变换前后的单函数 LLVM IR（`before.ll` / `after.ll`）。

2. **SMT 精细化证明**：CI 流水线调用 `alive-tv` 验证 `after.ll` 是否是 `before.ll` 的严格精细化（即：未引入新的未定义行为 `UB`、未扩大 `poison` 传播域、返回值与内存状态在所有合法输入下完全等价）。

3. **与 RFC-0012 Why3 猎手联动**：对于 KIR → LLVM IR 初始降级阶段（如 RFC-0013 的切片解包与 `German String` 短串分支），编写参数化位向量 SMT 规约，验证边界长度（`len == 0`、`len == 23`、`len == 24`）下的内存读写安全。

### 6.3 零 Python 依赖的 LLDB Formatter Bytecode 与 DIL 友好 DWARF 5

```mermaid
flowchart LR
    CG["keel_codegen DIBuilder (DWARF 5)"] -->|"精确发射 DW_TAG_variant_part 与切片成员"| BIN["目标二进制 (.debug_info 或 Sidecar .dwp)"]
    FMT["Keel 内置核心类型字节码生成器"] -->|"写入受沙箱保护的 .lldbformatters 节"| BIN
    BIN --> LLDB["LLDB / Xcode / VS Code lldb-dap"]
    LLDB -->|"DIL 极速求值 + 安全字节码渲染"| UI["人类 IDE 变量树 & keels-mcp Agent 调试桥"]

```

1. **内嵌安全格式化字节码（`.lldbformatters` Section）**：

   * 采用上游 LLDB 引入的栈式安全字节码（无任意系统调用、有界循环步数、跨操作系统与 Python 版本完全解耦），由 `keel_codegen` 在 Debug 构建中直接写入目标文件专用节（ELF `.lldbformatters` / Mach-O `__DATA_CONST,__lldbformatters`），为以下 6 类高频核心类型提供原生 Summary 与 Synthetic Children：

     * `String`（24B German String）：检查长度字段 `len <= 23` 时直接读取结构体偏移 `4..27` 的内联字节串；`len > 23` 时读取偏移 `8` 处的堆指针，显示 `"hello world" (len=11, inline)` 或 `"..." (len=64, heap)`。

     * `Bytes` / `[T]` / `mut [T]`：渲染长度与前 $N$ 个有界元素子视图。

     * `Option[T]`（含非空指针压缩 `OPT_REF`）与 `Result[T, E]`：直接解析判别式展示 `Some(val)` / `None` 或 `Ok(val)` / `Err(code, msg)`。

     * `SlotMap[V]` 与 `Vec[T]`：跳过空闲槽位，对有效槽位一并显示 `[slot_idx @ gen=3]: value`。

2. **DWARF 5 对齐 DIL（Data Inspection Language）与超大工程 Split DWARF**：

   * 在 `llvm_backend.cpp` 的 `DIBuilder` 中，摒弃把枚举/Result 当不透明字节数组的粗糙描述，使用标准 DWARF 5 `DW_TAG_variant_part` 与精确字段名描述复合类型，使 LLDB DIL 无需启动缓慢的 Clang 表达式编译器即可在微秒级完成简单成员路径求值（`req.headers.len`）。

   * 修复超大二进制在 `--split-dwarf`（`llvm_backend.cpp:235` 已预留 `SplitDwarfFile`）下的 `.dwo` 相对路径虚拟化与可选 `llvm-dwp` 聚合打包，并补全 WASM 目标在开启 `--wasm-debug` 时源码映射与 DWARF 5 段的保留策略以适配 LLDB WebAssembly 调试。

### 6.4 本地受控只读 LLDB MCP 调试桥（赋能 Issue `#91`）

在 `keelc mcp`（Issue `#91`）的诊断门面下，新增本地沙箱调试桥接模式：

* 当测试套件中的某个用例失败或崩溃时，Agent 可调用结构化工具 `debug.inspect_failure(test_target, breakpoint_or_trap)`：底层以无交互批处理或连接 LLDB MCP / `lldb-dap` 协议启动目标测试进程，自动利用 §6.3 的字节码格式化器抓取当前协程帧、模态 `Arena`/`MutIsland` 统计水位及局部变量的**结构化脱敏 JSON 树**（严格执行 RFC-0006 `@sensitive` 字段自动打码），单次调用完成现场取证并自动回收调试子进程，杜绝僵尸进程与交互卡死。

## 7. Alternatives

| 备选方案 | 优势（Pros） | 局限与缺点（Cons） | 结论 | 
| ----- | ----- | ----- | ----- | 
| **方案 A：随发行包附带传统 `keel_lldb.py` Python 脚本格式化器** | 编写初期快，旧版 LLDB 也认识 | 用户需手动改 `.lldbinit` 授权信任脚本，且受困于宿主机 LLDB 链接的 Python 3.9–3.14 ABI 锁死（Revlock）与安全拦截 | **仅作旧版 GDB/LLDB 兜底导出，不作主方案** | 
| **方案 B：直接使用外部 C-Reduce / C-Vise 文本缩减 Keel 源码** | 零开发工作量 | 99% 的变异破坏 ASI 分号规则、模块导入或模态块配对，在大工程上耗时数小时仍无法缩减跨文件泛型 | **否决** | 
| **方案 C（本提案）：内置三层 `keelc reduce` + CI Alive2 验证 + 内嵌 `.lldbformatters` 字节码 + LLDB MCP 桥** | 安全零配置开箱即用、数学级防误编译、AI 与人类共享同一套高精度类型视图 | 需在 `keel_codegen` 维护一份紧凑的 LLDB 格式化字节码编码表（约 300 行 C++） | **采纳** | 

## 8. Testing

1. **`keelc reduce` 自检套件（`test_keelc_reduce`）**：构造跨 4 个包、含泛型与协程的模拟崩溃用例，验证 `keelc reduce` 自动收敛至单文件 `< 25` 行且仍精确触发同一错误码。

2. **Alive2 回归门禁（`ci-alive2-tv`）**：对 `tests/codegen/` 下全部核心优化用例运行 Pass 前后 Alive2 校验，任何新增 `ProveIntegerChecksPass` 或 `noalias` 规则必须零反例通过。

3. **LLDB 字节码渲染测试（`test_lldb_bytecode_formatters`）**：通过 `lldb --batch` 无 `.lldbinit` 裸跑测试二进制，断言 `String`（短串 5B 与长串 64B）、`Option`、`Result`、`SlotMap` 的格式化输出与预期字符串逐字匹配。

## 9. Risks and Assumptions

1. **风险：Alive2 在处理含复杂循环或外部运行时未知指针副作用的函数时求解超时（Z3 Timeout）**。**缓解**：设置单函数 `timeout = 10s` 与循环展开上界 `-tv-unroll=3`；对超时函数自动标记并交由 `keelc reduce` 生成的小型纯核单元测试覆盖。

2. **风险：宿主机安装的旧版系统 LLDB（`< LLVM 20`）尚不支持 `.lldbformatters` 字节码节**。**缓解**：老旧 LLDB 会安全忽略未知节而不会报错崩溃；同时提供 `keelc debug emit-gdb-lldb-scripts` 命令按需生成一份传统 Python 脚本供旧环境手动加载。

## 10. Dependencies

* **前置依赖**：`llvm_backend.cpp` 现有的 `DIBuilder` 与 `SplitDwarfFile` 底座、Issue `#87`（Shrinker 设计）及 Issue `#91`（`keelc mcp` 框架）。

* **横向保障**：作为安全网直接护航 **RFC-0013**（别名/算术属性）与 **RFC-0015**（泛型合并）的激进优化演进。

## 11. References & Source Evaluation

1. [**OpenJDK JEP 2: JEP Template**](https://openjdk.org/jeps/2) — 标准提案结构参考。

2. **Matthew Arsenault — *How to reduce an llvm bug*（[2025 EuroLLVM Program](https://llvm.org/devmtg/2025-04/)）、Maksim Ivanov — *Towards Automatic Reduction of Module Bugs*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）& Freya Fewtrell — *Coverage directed codebase reduction for LIT tests*（[2026 EuroLLVM Agenda](https://discourse.llvm.org/t/2026-eurollvm-developers-meeting-agenda/89725)）**

   * **优点（Pros）**：完整覆盖了从模块依赖解耦缩减、IR 结构缩减（彻底淘汰陈旧 `bugpoint`）到利用下游真实复杂工程反向提炼高覆盖率上游 LIT 单测的现代闭环。

   * **局限（Cons）**：纯覆盖率驱动生成若缺乏规模限制，容易往主仓塞入大量可读性极差的机械测试集；**Keel 取舍**：仅对触发了 `src/codegen/` 全新未覆盖基本块的缩减产物经人工/Agent 命名归档后合入回归集。

3. **Mitch Briles — *Translation Validation for LLVM's RISC-V Backend*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）& Siddharth Bhat — *How to trust your peephole rewrites*（[2025 EuroLLVM Program](https://llvm.org/devmtg/2025-04/)）**

   * **优点（Pros）**：实战证明即使是经过千锤百炼的成熟编译器后端仍潜伏着数十个微妙的误编译 Bug，而 Alive2 + Fuzzer / SMT 能以极低人力成本将其揪出。

   * **局限（Cons）**：SMT 求解开销高，无法在每次用户日常编译时实时运行；**Keel 取舍**：将其定位为 CI 离线验证门禁，专门盯防 Keel 自研 Pass 与前端契约降级边界。

4. **Dave Lee — *LLDB Formatter Bytecode: A Safe Target for Custom Data Formatters* & Jonas Devlieghere — *Breaking the LLDB/Python Revlock*（[2026 US LLVM Program](https://discourse.llvm.org/t/announcing-the-2026-llvm-developers-meeting-program/91470)）**

   * **优点（Pros）**：彻底终结了调试格式化器依赖宿主 Python 解释器带来的安全漏洞（打开恶意项目即执行任意 Python 代码）、启动缓慢与跨发行版 Python ABI 崩溃顽疾。

   * **局限（Cons）**：安全字节码表达能力受限，不适合执行极其复杂的图遍历或网络请求；**Keel 取舍**：Keel 的 `String`（24B SSO）、`Slice`、`Option`/`Result` 与 `SlotMap` 内存布局极其规整（O(1) 偏移判别），简直是为安全字节码量身定制的最佳场景！

5. **Ilya Kuklin & Caroline Tice — *The Data Inspection Language (DIL) in LLDB*（[2025 AsiaLLVM Agenda](https://discourse.llvm.org/t/2025-asiallvm-agenda/86081) & [2026 US LLVM Program](https://discourse.llvm.org/t/announcing-the-2026-llvm-developers-meeting-program/91470)）**

   * **优点（Pros）**：绕开重量级完整表达式编译器，使 IDE 调试面板展开简单成员表达式提速数倍且具备语言无关性。

   * **局限（Cons）**：要求编译器发射规范、无歧义的 DWARF 成员描述；**Keel 取舍**：在 `DIBuilder` 中严格对齐标准 DWARF 5 结构体与 `DW_TAG_variant_part` 布局，直接吃满 DIL 提速红利。

6. **Jonas Devlieghere — *LLDB MCP*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）& *The state of WebAssembly debugging in LLDB*（[2026 US LLVM Program](https://discourse.llvm.org/t/announcing-the-2026-llvm-developers-meeting-program/91470)）**

   * **优点（Pros）**：用标准 MCP 协议取代脆弱的命令行调试器文本抓取，天然适配编码 Agent 自动排障。

   * **局限（Cons）**：若放任 Agent 在调试器中随意执行写内存或任意宿主命令，可能绕过测试沙箱或泄露敏感凭据；**Keel 取舍**：在 `keelc mcp` 层对 LLDB MCP 进行能力裁剪（仅开放只读帧检查、断点采样与 `@sensitive` 自动脱敏过滤），实现既强大又可控的 Agent 调试闭环。