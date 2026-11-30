# RFC-0016：面向 AI Agent 的结构化优化备注、遥测画像防腐门禁与 BOLT 链接后优化闭环

| JEP / RFC 元数据 | 内容 |
| :--- | :--- |
| **RFC Number** | 0016（格式参考 [OpenJDK JEP 2](https://openjdk.org/jeps/2)） |
| **Title** | 面向 AI Agent 的结构化优化备注、遥测画像防腐门禁与 BOLT 链接后优化闭环 |
| **Author / Owner** | Keel Observability, PGO/BOLT & Agent Tooling Team |
| **Type** | Feature |
| **Scope** | Compiler & Observability (`keel_codegen` · `keel_driver` · `keel-obsd`) |
| **Status** | Draft |
| **Tracking Issue** | [#106](https://github.com/jihuayu/keel/issues/106) |
| **Target Release** | Keel / Kova v0.3.0 – v1.0 |
| **Component** | `src/codegen/llvm_backend.cpp` · `src/driver/obs_tool.cpp` · `src/obs/` |
| **Relates-To** | Issues `#91` (MCP Agent REPL) · `#93` (B3 HTTP Keep-Alive Latency) · `#95` (`keel-obsd` Dynamic Dispatch PGO/ICP) · RFC-0006 |
| **Created / Updated** | 2026-11-30 |

## 1. Summary

打通 LLVM `RemarkStreamer` 与 `keelc inspect` / MCP Agent REPL 的结构化诊断链路，建立自定义 Pass 源码位置（`DebugLoc`）零丢失守卫与生产遥测画像陈旧度/漂移防腐门禁（Profile Hygiene Gate），并为高吞吐服务端目标（ELF AArch64 / x86_64，兼容 PAC/BTI 控制流完整性）提供可选的一键式 BOLT 链接后代码布局与软件预取优化闭环。

## 2. Goals

1. 消除 LLVM 优化管线对开发者与 AI Agent 的黑盒状态：通过 `keelc inspect remarks --json` 按函数或源码行精准输出内联决策、向量化成功/失败根因、寄存器溢出（Spill）计数及 `HoistContextLookupPass` 外提结果。
2. 强制要求 `keel_codegen` 内所有自定义变换 Pass 与降级例程 100% 保留或合成合规的 `DILocation`，确保基于硬件 PMU 或 `keel-obsd` 的采样反馈不会因源码行号丢失而误判冷热权重。
3. 为 Issue `#95` 的生产遥测反馈优化（ICP 间接调用提升与冷热块分层）构建严格的 **Profile Hygiene Gate**：自动检测控制流哈希漂移、采样量不足或陈旧画像，触发安全降级而非盲目劣化代码。
4. 引入类似 Clang 告警基线化与防回退（Backslide Prevention）的**性能契约棘轮门禁**：防止后续提交无意间导致核心热循环退化回标量代码或重新引入堆分配。
5. 支持服务端 Release 构建通过 `--emit-relocs` 对接 `llvm-bolt`（含 AArch64 PAC/BTI 加固二进制支持与缓存缺失预取注入），降低 B3 HTTP/1.1 Keep-Alive 等大二进制微服务的指令缓存（I-Cache）与数据缓存（D-Cache）停顿。

## 3. Non-Goals

1. 不将海量原始 LLVM YAML/Bitstream 备注全量倾倒进标准输出或 `.bmeta`——仅按查询范围过滤聚合为高信噪比、低 Token 消耗的结构化 JSON 供 AI Agent 与人类消费。
2. 不把 `llvm-bolt` 庞大的二进制重写器静态编译进基础版 `keelc` 单文件（避免 `keelc` 自身膨胀数十 MB）——采用内嵌 LLD 原生发射 `--emit-relocs` + `keelc optimize bolt` 自动发现/驱动工具链组件包中的 `llvm-bolt-23` 协同模式。

## 4. Success Metrics

1. **DebugLoc 保真率**：在开启 `-DKEEL_VERIFY_DEBUGLOC=ON` 的 CI 门禁中，`LoopCallInlineBudgetPass`、`ProveIntegerChecksPass`、`HoistContextLookupPass`、`SelectedAggregateCallPass` 与 `llvm_stackless.cpp` 产生的无归属丢失位置（dropped source locations）为 **`0`**。
2. **Agent 优化诊断闭环效率**：在 MCP REPL（Issue `#91`）中查询单个函数的优化摘要耗时 `<= 50 ms`、返回 JSON 体积 `<= 4 KiB`，准确覆盖内联、循环向量化、栈帧大小与堆/逃逸分配四类关键信号。
3. **遥测反馈零负优化（Issue `#95`）**：当源码修改导致控制流图（CFG）变更但沿用旧版 `keel-obsd` 采样画像时，防腐门禁 100% 识别不匹配函数并局部回退至静态启发式，杜绝性能倒退超过 `1%`。
4. **服务端吞吐与尾延迟提升（Issue `#93` B3）**：在复杂路由 HTTP 服务与 `keelc` 自身编译负载上，启用 PGO + BOLT 后相比纯 `-O3` 指令前端停顿（Frontend Bound）降低 `>= 15%`，端到端吞吐提升 `5%–12%`。

## 5. Motivation

### 5.1 代码库现状短板审计（`jihuayu/keel @ 8bea5cd6`）

1. **优化器对 AI Agent 完全失明**：检索 `src/codegen/llvm_backend.cpp` 可知，`LLVMRemarkStreamer`、`OptimizationRemarkEmitter` 与 `PassInstrumentation` 备注回调出现次数为 **0**。Keel 以“AI Agent 为第一作者”为核心卖点（RFC-0006），目前已具备语法/语义 `ai-context` 与运行态 `keel-obsd`，唯独缺了中间最关键的一环——**编译期优化归因**。当 Agent 尝试优化 B2/B3 热函数却没生效时，它不知道是因为存在未证明别名的内存写、还是调用开销超出了内联阈值、抑或触发了寄存器溢出，只能盲目猜测试错。
2. **自定义 Pass 缺少源码位置守卫，直接威胁 Issue `#95` 采样精度**：在 `llvm_backend.cpp:4946-4969` 与 `llvm_stackless.cpp` 中，多个自定义 Pass 会新建、移动或替换 `llvm::Instruction`。正如 Sony 团队在 2025 US LLVM 所警示，优化 Pass 哪怕在几条关键指令上无意丢弃了 `DebugLoc`，采样型 PGO 与 `keel-obsd` 地址映射就会把该指令的采样热度错误归零或串行摊派给邻居块，导致冷热块分裂把真正的热路径踢进 `.text.cold`！
3. **遥测驱动优化缺少“坏画像”熔断机制**：Issue `#95` 规划了基于 `keel-obsd` 零暂停虚表值采样的投机内联守卫（ICP）与哈夫曼冷热分层。但在高频迭代的多 Agent Worktree 开发模式下，生产环境回传的 `ObsManifest` 采样画像极易落后于最新代码提交；若无严格的函数级 CFG 指纹校验与置信度过滤，失配的投机守卫反而会多加一次无效分支预测失败。
4. **缺少优化防回退棘轮（Backslide Prevention）**：目前有 `@no_alloc` 静态效应检查，但对于 `@expect_vectorized` 或 `@hot_inline` 等性能敏感内核，一旦后续重构意外引入了阻碍向量化的分支，CI 会静默放行直到人工跑基准才发现。

### 5.2 LLVM DevMtg 2025–2026 前沿契机

2025 US LLVM 的 *Using and Improving Optimization Remarks* 与 *LLVM Advisor* 展示了如何将海量嘈杂的 LLVM 原始备注提炼为低噪声、可操作的函数级遥测；Sony 的 *Save Our Source-Locations* 提供了在 LLVM 20+ 中系统追踪缺失源码位置的原生机制；Google 在 2026 US LLVM 发表的 *When good profiles go bad, and how to fix them* 直指生产 PGO 画像腐化的诊断与修复；而 2025 US 与 2026 EuroLLVM 多篇关于 **BOLT**（含 CFI/PAC 二进制支持与 AArch64 SPE 数据预取）及 Clang **Issue Baselining & Backslide Prevention** 的报告，恰好补齐了 Keel 从编译期到链接后生产部署的最后一公里。

## 6. Description

### 6.1 结构化优化备注流与 MCP Agent 查询接口

1. **按需零开销捕获**：默认常规构建不开启备注序列化（零编译耗时税）；当执行 `keelc inspect remarks <target> [--fn <pattern>] --json` 或通过 Issue `#91` 的 MCP 原语 `compiler.inspect_remarks` 调用时，`LlvmBackend` 为目标 `LLVMContext` 挂载内存态 `llvm::remarks::RemarkStreamer`（Bitstream 格式过滤 `inline`、`loop-vectorize`、`slp-vectorizer`、`regalloc`、`licm`、`keel-hoist-ctx`、`keel-icp` 七个核心通道）。
2. **面向 Agent 的高信噪比聚合契约**：驱动层将底层 IR 级备注与 `ObsManifest` 的 `site_id` 对齐，去重折叠后输出紧凑 JSON：

| 输出字段 | 类型与含义 | AI Agent 典型修复动作 |
| :--- | :--- | :--- |
| `site_id` / `span` | 归一化包路径 + 行列号 + 单态化实例签名 | 精确定位到具体泛型特化与源码循环头 |
| `vectorization` | `vectorized(width=4, interleave=2)` 或 `missed(reason, blocking_line)` | 根据 `blocking_line` 拆分读写切片、消除循环携带依赖或提取纯计算子循环 |
| `inlining` | 被拒绝的高频调用点、调用代价 `cost` 与阈值 `threshold` | 拆分冷错误路径（`rt_err_cold` 模式）缩小热函数体使其自然跨过内联线 |
| `frame_and_spills` | 栈帧总字节数、协程帧大小（`CoroFrameEvidence`）、寄存器 `spills/reloads` | 减少跨挂起点存活的大聚合变量，降低协程帧内存占用 |
| `perf_ratchet_violations` | 违反 `@expect_vectorized` 或 `keel.perf.baseline.json` 的回退项 | 阻断 CI 合入，防止性能静默退化（Backslide Prevention） |

### 6.2 自定义 Pass 源码位置保真守卫（Source-Location Tracking）

1. **构造器强制继承**：在 `src/codegen/` 封装统一的 `KeelInstRewriter` 辅助类替代裸 `IRBuilder` 插入：凡由已有指令替换生成的新指令强制调用 `NewInst->setDebugLoc(OrigInst->getDebugLoc())`；凡在循环前置块合成的控制流/外提加载指令（如 `HoistContextLookupPass`），统一使用 `DILocation::getMergedLocation` 或绑定循环头 `DebugLoc`（标记列号 `0` 表达编译器合成但归属该循环，严格遵循 LLVM SamplePGO 归因规范）。
2. **CI Debugify 审计**：在 CTest 新增 `keel_codegen_debugloc_audit` 目标，利用 LLVM `Debugify` / 缺失位置追踪基础设施扫描优化前后的模块，任何自定义 Pass 引发非预期的 `DebugLoc` 丢弃即判定测试失败。

### 6.3 `keel-obsd` 遥测画像防腐门禁（Profile Hygiene Gate · 赋能 Issue `#95`）

```mermaid
flowchart LR
    OBSD["keel-obsd 线上零暂停采样 (vtable 分布 + 边热度)"] --> PROF["归一化 Profile Bundle (附 CFG 结构哈希)"]
    PROF --> GATE["keelc Profile Hygiene Gate (新鲜度/置信度校验)"]
    GATE -->|"CFG 哈希精确匹配且样本 >= N_min"| ICP["精确注入 !prof 分支权重 + dyn Trait ICP 守卫"]
    GATE -->|"CFG 局部变更但调用点签名存活"| FUZZY["锚点重映射 (降低先验权重 + 抑制冷段剥离)"]
    GATE -->|"严重漂移或样本稀疏"| DROP["安全熔断回退静态启发式 + 输出 Agent 告警"]
```

为防止腐化画像毒害代码生成，在消费 `keel-obsd` 回传画像时实施三级门禁：
1. **函数级结构指纹（Structural CFG Checksum）**：在 `ObsManifest` 中为每个函数记录不随行号平移改变的轻量级控制流与间接调用槽位拓扑哈希 `cfg_hash`（忽略注释、格式和纯局部重命名）。
2. **最小统计显著性门禁**：对 Issue `#95` 的 `dyn Trait` 投机内联守卫（ICP），仅当某 `site_id` 总采样次数 $N \ge 256$ 且第一名目标占比 $p_1 \ge 70\%$（单守卫）或前两名累计占比 $p_1 + p_2 \ge 85\%$（双守卫）时才发射投机比较分支；否则严禁插入守卫，避免分支预测器污染。
3. **陈旧画像部分锚定与防毒化保护**：当某函数 `cfg_hash` 发生失配（代码刚被修改），**严禁**对该函数应用基本块冷热分裂（Hot/Cold Splitting，防止将新写的热逻辑误判为 0 次执行而扔进冷页），并向构建诊断发射结构化 `W_STALE_PROFILE` 提示。

### 6.4 兼容 CFI/PAC 的一键式 BOLT 链接后优化与预取管线

针对部署在数据中心 Linux（x86_64 与 AArch64）上的高吞吐后端服务（如 `ai-gateway` 类网关或 B3 HTTP 服务）：

1. **链接期零侵入重定位保留**：在 `keelc build --release --bolt-ready` 模式下，内嵌 `lld::elf::link` 自动附加 `--emit-relocs`（不影响运行时内存映像，重定位表不加载进 `PT_LOAD` 段），并在 AArch64 开启 `-mbranch-protection=standard`（PAC/BTI）时确保发射兼容 LLVM 23 BOLT 重写器的重定位注解。
2. **闭环命令 `keelc optimize bolt`**：消费 Linux `perf`（LBR / ARM SPE）或 `keel-obsd` 转换出的二进制采样文件，调用工具链扩展包中的 `llvm-bolt` 执行 Ext-TSP 基本块重排、热函数聚类、冷代码页隔离以及（在 AArch64 SPE 画像可用时）长延迟缓存缺失指令的软件预取（Prefetch）注入，最后重新生成匹配的 `build_id` 与更新后的 `ObsManifest` Sidecar，确保线上崩溃符号化与 BOLT 后二进制 100% 同步！

## 7. Alternatives

| 备选方案 | 优势（Pros） | 局限与缺点（Cons） | 结论 |
| :--- | :--- | :--- | :--- |
| **方案 A：仅使用传统插桩式 PGO（`-fprofile-instr-generate`）替代 `keel-obsd` + BOLT** | 计数绝对精确，LLVM 原生支持 | 需要专门维护一套与生产流量一致的线下压测预热流水线，且插桩二进制有显著吞吐损耗，无法直接利用线上真实长尾分布 | **作为补充保留，不作唯一主线** |
| **方案 B：无条件信任线上回传画像直接喂给 LLVM SamplePGO** | 实现最省事 | 代码一旦迭代，失配行号会把热循环标冷，极易造成灾难性 P99 尾延迟劣化 | **否决** |
| **方案 C（本提案）：结构化 Remarks + DebugLoc 守卫 + 画像防腐三级门禁 + 可选 `--bolt-ready` 闭环** | 编译期对 Agent 全透明，运行态反馈安全可证伪，同时解锁超越编译期视野的链接后 I-Cache/预取收益 | BOLT 步骤需要额外维护重排后地址到 `ObsManifest` 的二次映射表 | **采纳** |

## 8. Testing

1. **Remarks JSON 契约测试（`test_inspect_remarks_json`）**：针对构造好的内联成功/失败、向量化成功/因别名失败用例，校验 `keelc inspect remarks --json` 输出字段、行号映射与跨 Worktree 虚拟化路径一致性。
2. **坏画像注入混沌测试（`test_profile_hygiene_gate`）**：故意将旧版本采样画像喂给反转了 `if/else` 分支的新版代码，验证 `cfg_hash` 门禁精准拦截冷热错置并发出 `W_STALE_PROFILE`，基准吞吐无负向跳水。
3. **BOLT + Sidecar 符号化端到端测试（Linux x86_64 / AArch64）**：对开启 `--bolt-ready` 的 HTTP 服务执行 `llvm-bolt` 重排后触发模拟 `trap`，验证 Crash Packet v2 解码出的源码行号与内联栈 100% 准确。

## 9. Risks and Assumptions

1. **风险：开启 `@expect_vectorized` 等性能棘轮在跨架构（如 x86_64 AVX2 vs 老旧无 SIMD 容器或 `wasm32`）下产生误报**。**缓解**：棘轮契约支持绑定目标特性谓词（如 `@expect_vectorized(arch = "x86_64 | aarch64")`），在未启用 SIMD 的目标三元组上自动跳过校验。
2. **风险：AArch64 开启 PAC/BTI 后旧版 BOLT 改写破坏返回地址签名**。**缓解**：严格锁定 LLVM 23 同版本 `llvm-bolt`（已合入 2026 EuroLLVM 报告的 CFI/PAC/BTI 支持），并在改写后自动执行冒烟自检。

## 10. Dependencies

- **前置依赖**：RFC-0006（`ObsManifest` 与 `keel-obsd` mTLS 守护进程）、Issue `#91`（MCP Agent REPL 协议框架）与 Issue `#95`。
- **上游依赖**：依赖 **RFC-0013** 提供准确别名信息以减少误报的“因内存冲突未向量化”备注。

## 11. References & Source Evaluation

1. **[OpenJDK JEP 2: JEP Template](https://openjdk.org/jeps/2)** — 标准提案结构参考。
2. **Tobias Stadler — *Using and Improving Optimization Remarks* & Miguel Cárdenas — *LLVM Advisor*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）**
   - **优点（Pros）**：确立了把晦涩的编译器内部启发式转化为“面向用户的低噪声性能提示 + 面向工具的函数级遥测”统一框架。
   - **局限（Cons）**：原始 LLVM Remarks 数量极其庞大（一个中型模块可达数十万条记录），直接喂给大模型会瞬间撑爆上下文窗口；**Keel 取舍**：在 `keel_driver` 层按 `site_id` 和严重度做预聚合折叠，仅向 Agent 暴露 Top-K 热点与明确可修复的阻塞原因。
3. **Stephen Livermore-Tozer — *Save Our Source-Locations*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）**
   - **优点（Pros）**：Sony 团队从根源指出了优化 Pass 静默丢弃 `DebugLoc` 对调试和采样 PGO 的长期腐蚀，并向 LLVM 贡献了自动追踪机制。
   - **局限（Cons）**：若在分支合并时草率保留其中某一条旧分支的行号，反而会制造错误的“跳跃行号”欺骗采样器；**Keel 取舍**：严格区分“一一替换继承原行号”与“跨分支合并调用 `getMergedLocation` 归零隐式行号”，并纳入 CI 自动化检查。
4. **Joel E. Denny & Mircea Trofin — *When good profiles go bad, and how to fix them*（[2026 US LLVM Program](https://discourse.llvm.org/t/announcing-the-2026-llvm-developers-meeting-program/91470)）**
   - **优点（Pros）**：直面持续交付场景下 PGO 画像随代码演化而失效/劣化这一工业界真实痛点。
   - **局限（Cons）**：通用编译器很难获知业务层语义重构意图；**Keel 取舍**：依托 Stage-1 Typed HIR 的结构化 `cfg_hash` 与最小样本置信门禁，实行“宁可局部退回静态 `-O3`，绝不带病激进重排”的保守安全准则。
5. **Paschalis Mpeis — *BOLT tutorial on AArch64*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）、Gergely Balint — *Enabling BOLT to optimize CFI-hardened binaries* & Shanzhi Chen / Wei Wei — *Leveraging BOLT to improve data prefetching for AArch64 binaries*（[2026 EuroLLVM Agenda](https://discourse.llvm.org/t/2026-eurollvm-developers-meeting-agenda/89725)）**
   - **优点（Pros）**：BOLT 在 LTO+PGO 之上仍能稳定榨出 5%–15% 的额外真实服务端性能（消除 I-Cache 缺失并注入硬件感知的 D-Cache 预取），且最新进展已攻克 AArch64 PAC/BTI 兼容难题。
   - **局限（Cons）**：仅支持特定原生二进制格式（主要为 Linux ELF x86_64/AArch64），且会改变最终指令物理偏移导致原调试符号失效；**Keel 取舍**：将 BOLT 定位为服务端发布构建的显式增强步骤（`keelc optimize bolt`），并由 `keelc` 自动重写同步 `ObsManifest` 物理偏移表。
6. **Usama Hameed — *Tracking Warnings at Scale: Issue Baselining and Backslide Prevention*（[2026 EuroLLVM Agenda](https://discourse.llvm.org/t/2026-eurollvm-developers-meeting-agenda/89725)）**
   - **优点（Pros）**：与 Keel 已有的 `keel.baseline.json` 理念高度契合，“防回退（Backslide Prevention）”能防止关键检查在重构中被静默关闭或劣化。
   - **局限（Cons）**：若基线绑定脆弱的物理行号，每次增删空行都会引发基线冲突；**Keel 取舍**：基线锚定在稳定的逻辑符号路径 + 语义块签名上，免疫无关排版改动。
