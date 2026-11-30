# RFC-0015：前端单态化等价函数合并、安全 Thunk ICF 与面向 CAS 的并行 LLVM 后端管线

| JEP / RFC 元数据 | 内容 |
| :--- | :--- |
| **RFC Number** | 0015（格式参考 [OpenJDK JEP 2](https://openjdk.org/jeps/2)） |
| **Title** | 前端单态化等价函数合并、安全 Thunk ICF 与面向 CAS 的并行 LLVM 后端管线 |
| **Author / Owner** | Keel Frontend, Build-CAS & Codegen Team |
| **Type** | Feature |
| **Scope** | Compiler (`stage1/generics.keel` · `src/build/` · `src/codegen/llvm_backend.cpp`) |
| **Status** | Draft |
| **Tracking Issue** | [#104](https://github.com/jihuayu/keel/issues/104) |
| **Target Release** | Keel / Kova v0.3.0 – v1.0 |
| **Component** | `stage1` · `keel_build` (CAS) · `keel_codegen` |
| **Relates-To** | Issues `#92` (Binary Size) · `#93` (Compile/Run Perf) · `#98` (Fast-Path Bootstrap & Tiered CI) · RFC-0002 (WASM Chunking) |
| **Created / Updated** | 2026-11-30 |

## 1. Summary

在 Stage-1 / KIR 降级阶段引入基于强连通分量（SCC）与底层 ABI 布局指纹的**泛型单态化等价函数合并（Generic Equivalence Coalescing）**，在嵌入 LLD 中开启保持函数指针唯一性与离线符号化精度的 **`safe_thunks` 相同代码折叠（Safe ICF）**，并通过协程调试元数据 O(Function) 局部克隆防护与面向 CGU CAS 的多实例并行 LLVM 后端（MCLink 模式），同步削减泛型密集型工程的产物体积与后端编译延迟。

## 2. Goals

1. 在进入 LLVM IR 优化管线之前，识别并合并所有在语义操作与底层 ABI 布局上完全同构的泛型单态化实例（如 `Vec[*User]` 与 `Vec[*Order]`、`Option[NonNullPtrA]` 与 `Option[NonNullPtrB]`），从源头减少送入 LLVM 的函数总数。
2. 在内嵌 LLD（ELF / Mach-O / COFF / Wasm）中启用安全级别相同代码折叠（`--icf=safe` 及 `safe_thunks` 等价跳板），在不破坏函数地址比较语义的前提下消除跨模块/标准库重复机器码。
3. 保证经过前端泛型合并或链接期 ICF 折叠后的函数，在 Crash Packet v2（RFC-0006）与 Debug Sidecar 中依然能精准符号化还原到逻辑调用链。
4. 修复无栈协程（`CoroSplitPass`）与完整调试信息（`DIBuilder`）共存时的模块级元数据扫描隐患，并将单包大模块拆分至确定性多 CGU 工作窃取后端池，充分利用多核降低后端墙钟耗时。

## 3. Non-Goals

1. 不将 Keel 泛型改为类似 Go GCShape 字典传递或 Swift Witness Table 的默认装箱/间接虚表多态——对布局异构的值类型（如 `Vec[i32]` vs `Vec[i128]` 或含不同内联方法的 `Trait` 约束泛型），100% 保持零开销静态单态化特化。
2. 不启用会破坏 C/Keel 函数指针相等性语义的激进 `--icf=all`（除非函数未取地址且明确标记为 `unnamed_addr`）。

## 4. Success Metrics

1. **泛型产物体积与 WASM 分块缩减**：重度使用 `Vec[T]`、`HashMap[K, V]`、`SlotMap[V]` 与 `Result[T, E]` 的工作区（如 `keelc` Stage-1 自身与 `keel-ui`），送入 LLVM 的函数数量减少 `15%–25%`，最终 `.text` 与 WASM `.wasm` 分块体积额外缩减 `8%–15%`。
2. **后端编译提速**：50 包中型项目在 CGU CAS 冷未命中时的 LLVM 后端墙钟编译时间降低 `>= 30%`；含协程且开启 `-g` 的模块在 `CoroSplitPass` 阶段耗时增幅相对 LineTablesOnly 控制在 `<= 10%`。
3. **跨 Worktree 确定性**：100% 保持相同输入产出字节级一致（bit-identical）的目标文件与可执行文件，不破坏 `stage2 == stage3` 自举固定点。

## 5. Motivation

### 5.1 代码库现状短板审计（`jihuayu/keel @ 8bea5cd6`）

1. **前端盲目全量单态化膨胀**：在 `stage1/generics.keel` 中，每组不同的表面类型实参都会实例化独立的具名函数并排入同一发射队列，随后全量送入 `LlvmBackend`。在系统与业务代码中，大量泛型容器存储的是各类指针、引用、不透明句柄（如 `SlotId` / `Fd` / `i64` 包装类型）或无自定义方法的零成本新类型（Newtype）。这些实例降级为 LLVM IR 后拥有**逐字节完全一致的指令流**，却让 LLVM `PassBuilder` 重复执行了成百上千次内联、寄存器分配与指令选择。
2. **链接期 ICF 完全未开启**：核查 `src/codegen/llvm_backend.cpp` 的全平台 LLD 参数（ELF 第 5660–5695 行、Mach-O 第 5560–5575 行、COFF 第 5615–5628 行、Wasm 第 5235–5245 行），仅开启了 `--gc-sections` / `-dead_strip`，**没有任何一处传递 `--icf=safe` 或函数未取地址标记 `unnamed_addr`**。大量仅符号名不同但机器码完全一致的序列化/错误处理桩代码原封不动地留在了最终二进制中。
3. **无栈协程与完整 DWARF 叠加隐患 + 单模块串行编译**：`llvm_backend.cpp:4754` 的 `run_coroutine_passes` 在存在 `may_suspend` 契约时对整个 `llvm::Module` 运行 `CoroSplitPass`。正如 2026 EuroLLVM 披露，函数克隆处理调试信息时极易因遍历模块级全局编译单元元数据而退化为 `O(Module)` 复杂度；同时当单个包代码量增长（如 `stage1/parser.keel` 达 392 KB）且缓存冷启动时，单 `LLVMContext` 串行代码生成成为编译延迟的头号瓶颈。

### 5.2 LLVM DevMtg 2025–2026 前沿契机

Google Carbon 团队在 2025 US LLVM 发表的 *Optimizing generic code lowering to LLVM-IR through function equivalence coalescing* 证明了：**在前端降级到 LLVM IR 的入口处做等价合并，比等生成完庞大 IR 后再跑 LLVM `MergeFunctionsPass` 快得多且省内存**；Meta/Apple 在 2025 EuroLLVM 分享的 `safe_thunks` ICF + GSYM/DWARF 合并符号扩展解决了代码折叠与崩溃符号化之间的矛盾；Modular Mojo 团队在 2025 EuroLLVM 展示的 **MCLink** 则验证了在保持生成代码零变化的前提下并行化 LLVM 后端管线的可行性。

## 6. Description

### 6.1 基于双层规范指纹与 SCC 的前端泛型等价合并

在 KIR → LLVM IR 降级入口（或 `stage1/hir_kir.keel` 发射收尾阶段）引入确定性的 **Generic Equivalence Coalescer（GEC）**：

1. **条件准入**：仅对由泛型模板单态化生成的函数实例启用（用户手写的不同名独立业务函数不在此阶段合并，留给链接期 ICF，以确保调试断点直观）。
2. **两级规范指纹（Two-Tier Canonical Fingerprint）**：
   - **Level-1 布局与签名指纹（Layout Signature Hash）**：将参数与返回值的表面 `SemTypeId` 映射为底层 ABI 规范类型（例如：所有不可变引用 `&A`/`&B` 统一归并为 `ptr_ro`；所有同尺寸对齐且无特殊位填充的透明整数包装归并为 `i64`），结合函数的内存/异常效应属性计算 `BLAKE3-128`。
   - **Level-2 指令体与调用图强连通分量指纹（Body & SCC Hash）**：遍历 KIR 基本块指令流，将局部变量编号按出现序归一化（De Bruijn 索引化），对直接调用的非递归目标混入其合并后代表元 ID；遇到相互递归的泛型函数组，采用 Tarjan 算法提取强连通分量（SCC），对整个 SCC 做不动点联合哈希迭代。
3. **合并物化策略**：
   - 若等价类内所有实例均**未被取函数指针**（`!hasAddressTaken`），仅向 `llvm::Module` 发射**唯一一份**代表函数体 `__keel_coalesced_<hash>`（标记 `unnamed_addr`），其余单态化符号直接重写调用目标指向该代表函数。
   - 若某实例被取作函数指针，生成一条零栈帧 `musttail` 1 指令跳转桩（Thunk）以严格保持函数指针地址唯一性。

### 6.2 内嵌 LLD `safe_thunks` ICF 与多映射离线符号化

1. **全量标注 `unnamed_addr` / `local_unnamed_addr`**：在 `LlvmLowerer` 创建 `llvm::Function` 与只读全局常量（字符串字面量、静态切片表、虚表）时，凡未参与函数指针地址相等比较的实体一律打上 `unnamed_addr` 属性，显式授权链接器直接合并而无需额外跳转桩。
2. **全平台 LLD 安全 ICF 开启**：
   - ELF (`lld::elf`): Release 默认追加 `--icf=safe`；
   - Mach-O (`lld::macho`): Release 默认追加 `-icf=safe`；
   - COFF (`lld::coff`): Release 默认追加 `/OPT:ICF`；
   - WebAssembly (`lld::wasm`): Release 默认追加 `--icf=safe`。
3. **Crash Packet v2 合并符号保真**：当 GEC 或 LLD ICF 将函数 `A`、`B` 折叠至同一物理地址区间 `[start_pc, end_pc)` 时，在 `write_release_sidecar`（`llvm_backend.cpp:5704`）生成的离线符号清单 `ObsManifest` 中，将该地址区间关联为有序候选集 `[primary_symbol, merged_aliases...]`，解码器结合上层调用帧（Caller Site）的静态调用边精确消歧出真实被调泛型特化名！

### 6.3 面向全局 CAS 的确定性子模块并行后端（Keel-MCLink）与协程调试快径

```mermaid
flowchart LR
    KIR["Package KIR Module"] --> GEC["GEC 泛型等价合并 (去重 15%-25%)"]
    GEC --> PART["按调用图连通度与权重确定性切分 N 个 CGU"]
    PART --> CAS["查询 ~/.cache/keel 全局 CAS (BLAKE3 键)"]
    CAS -->|"未命中 CGU 并行分发"| POOL["独立 LLVMContext 工作线程池 (Coro + Opt + EmitObj)"]
    CAS -->|"已命中 CGU 直接零拷贝映射"| LINK["进程内 Embedded LLD (ThinLTO + Safe ICF)"]
    POOL --> LINK
```

1. **确定性 CGU 平衡切分**：当单个包的去重后 KIR 指令数超过阈值（默认 `4,000` 条 KIR 指令，如 `stage1/parser.keel`），按调用图亲和性（将高频互调的小函数聚入同一分片以保内联收益）确定性切分为 $K \in [2, 16]$ 个编译生成单元（CGU）。每个 CGU 在独立线程独占自己的 `llvm::LLVMContext` 与 `TargetMachine` 并行完成优化与 `.o`/`.bc` 生成，彻底绕开 LLVM 单 `LLVMContext` 锁限制。
2. **协程调试克隆复杂度防护**：在 `run_coroutine_passes`（`llvm_backend.cpp:4754`）前后接入 `--timings` 细分计数器；对生成的协程辅助函数使用 `DebugInfoFinder` 局部作用域挂载而非全模块重扫描，并在 `-O0` 快速开发构建中对未打断点的内部协程恢复块默认采用 `LineTablesOnly` 轻量级调试粒度，根绝百倍编译毛刺。
3. **LLVMCAS 内容寻址存储对齐预留**：当前 `~/.cache/keel` 已实现 CGU 级 CAS。在目录元数据头预留 LLVM Action Cache 摘要槽位，以便在 LLVM 24+ 上游 `LLVMCAS` 默认稳定后无缝对接增量 DWARF 段与 ThinLTO 导入缓存。

## 7. Alternatives

| 备选方案 | 优势（Pros） | 局限与缺点（Cons） | 结论 |
| :--- | :--- | :--- | :--- |
| **方案 A：完全依赖 LLVM 内置 `MergeFunctionsPass`** | 无需在 Stage-1 / KIR 写指纹逻辑 | 此时已经把所有重复泛型实例完整构建成了庞大的 `llvm::Function` 并跑完了前端降级，浪费了大量内存与前端/早期 Pass 时间 | **否决** |
| **方案 B：改用类似 Go 1.18+ GCShape + 字典参数的运行时泛型** | 编译速度最快，代码体积最小 | 每次调用泛型函数多传隐藏字典指针且阻碍特化内联，导致数值/集合热循环比静态单态化慢 10%–30%，违背 Keel 追平 Rust 目标 | **否决** |
| **方案 C（本提案）：前端 GEC 指纹合并 + `unnamed_addr` + LLD `--icf=safe` + 多 CGU 并行后端** | 兼顾零运行时字典开销、编译期提前减负、链接期兜底去重以及崩溃栈精准还原 | 需要在离线 Sidecar 解码器中增加一步基于调用点静态边的合并符号消歧 | **采纳** |

## 8. Testing

1. **泛型合并语义与指针唯一性测试（`test_generic_coalescing`）**：构造 `Vec[*A]` vs `Vec[*B]`（未取地址，断言合并为同一符号）与 `fn_ptr_a as usize != fn_ptr_b as usize`（已取地址，断言通过安全 Thunk 保持指针不等）。
2. **多核并行字节确定性测试（`test_parallel_cgu_determinism`）**：对 `stage1` 分别以 `--jobs=1`、`--jobs=4`、`--jobs=16` 连续编译 5 次，比对最终二进制 SHA-256 必须 100% 完全一致。
3. **协程 `-g` 编译耗时回归门禁**：构造含 200 个 `stackless` 挂起函数的压力包，断言开启完整 DWARF 5 时的编译耗时不超过 `-gline-tables-only` 的 `1.25×`。

## 9. Risks and Assumptions

1. **风险：不同表面类型虽然大小/对齐相同，但携带不同的填充字节（Padding）或有效位掩码（niche），误合并引发 `memcmp`/枚举判别错误**。**缓解**：GEC 的 Level-1 布局指纹严格编码每个字段的精确偏移、有效位范围（niche layout，如 `OPT_REF` 非空优化）、对齐与浮点/整数寄存器分类（SysV/AAPCS64 ABI eightbyte 分类）；凡分类有丝毫差异一律禁止合并。
2. **风险：单包切分多 CGU 后损失跨 CGU 内联收益**。**缓解**：切分器优先按静态调用边权重聚类（Min-Cut 启发式），且在 Release 下配合 RFC-0014 的进程内 ThinLTO 自动跨 CGU 导入热小函数。

## 10. Dependencies

- **前置依赖**：`stage1/generics.keel`、`src/build/` 全局 CAS（`~/.cache/keel`）与 RFC-0006 `ObsManifest` 离线符号化格式。
- **下游协同**：直接减轻 **RFC-0014** ThinLTO 阶段需处理的模块规模，并为 **RFC-0002 / RFC-0007** 的 WASM 分块进一步压缩基础包字节数。

## 11. References & Source Evaluation

1. **[OpenJDK JEP 2: JEP Template](https://openjdk.org/jeps/2)** — 标准提案结构参考。
2. **Alina Sbirlea — *Optimizing generic code lowering to LLVM-IR through function equivalence coalescing*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）**
   - **优点（Pros）**：Carbon 编译器团队提出的 SemIR + LLVM 类型双指纹 + SCC 递归等价判定算法，直接在生成 LLVM IR 之前掐断模板/泛型重复代码，同时改善编译速度与包体积。
   - **局限（Cons）**：若源语言高度依赖函数体内联类型反射（如取类型名字符串 `type_name[T]()`），等价率会下降；**Keel 取舍**：将包含 `std.meta.type_name[T]` 等依赖表面类型名的编译期常量纳入 Level-2 指令体字面量哈希，自动隔离需要区分名字的函数，其余纯结构操作 100% 合并。
3. **Alex Borcan & Kyungwoo Lee — *Advances in Function Merging and Symbolication*（[2025 EuroLLVM Program](https://llvm.org/devmtg/2025-04/)）**
   - **优点（Pros）**：`safe_thunks` 在常规安全 ICF 之上进一步挖掘体积收益，并通过扩展调试/GSYM 属性解决了移动端/服务端长期头疼的“开启 ICF 后线上崩溃栈张冠李戴”痛点。
   - **局限（Cons）**：标准 DWARF 新增合并属性在旧版外部调试器中未必立即识别；**Keel 取舍**：Keel 拥有自研可控的 `ObsManifest` 与 `keelc debug decode`（RFC-0006），可直接在自有 Sidecar 中原生落地调用边消歧，零外部工具滞后。
4. **Weiwei Chen — *Parallelizing the LLVM Pipeline with MCLink*（[2025 EuroLLVM Program](https://llvm.org/devmtg/2025-04/)）**
   - **优点（Pros）**：Mojo 团队针对“前端快、LLVM 后端成总耗时瓶颈”的实战解法，在不改变生成代码质量的前提下利用多核显著压缩后端延迟。
   - **局限（Cons）**：并行启动多个 `TargetMachine` 会增加编译期瞬时 RSS 内存峰值（尤其结合 Keel 最近在 `5620cfe3` 刚修复的多目标检查 RSS 上限问题）；**Keel 取舍**：将并行后端工作线程纳入 `keel_driver` 统一的全局内存配额调度器（`RSS Budget Semaphore`），在小内存机器上自动回退并发度。
5. **Artem Pianykh — *Attack of the Clones: Speeding Up Coroutine Compilation*（[2026 EuroLLVM Agenda](https://discourse.llvm.org/t/2026-eurollvm-developers-meeting-agenda/89725)）& Steven Wu — *LLVMCAS: Content-Addressable Storage for Faster, Sounder Builds*（[2026 US LLVM Program](https://discourse.llvm.org/t/announcing-the-2026-llvm-developers-meeting-program/91470)）**
   - **优点（Pros）**：精准揭示了协程分割与全量调试信息交互时的百倍性能悬崖，以及编译器原生内容寻址存储对增量确定性构建的价值。
   - **局限（Cons）**：`LLVMCAS` 在上游不同目标格式上的全链路覆盖仍在持续完善；**Keel 取舍**：保持 Keel 现有的高速 KIR/CGU 全局 CAS 为主干，将协程调试防护先行落地，并以插件式后端缓存接口渐进对接 `LLVMCAS`。
