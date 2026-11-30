# RFC-0014：同源 Clang-23 运行时双轨归档（FatLTO）、跨 C-ABI ThinLTO 内联与紧凑展开表

| JEP / RFC 元数据 | 内容 |
| :--- | :--- |
| **RFC Number** | 0014（格式参考 [OpenJDK JEP 2](https://openjdk.org/jeps/2)） |
| **Title** | 同源 Clang-23 运行时双轨归档（FatLTO）、跨 C-ABI ThinLTO 内联与紧凑异步展开表 |
| **Author / Owner** | Keel Runtime, Build & Linker Team |
| **Type** | Feature |
| **Scope** | Runtime & Linker (`src/runtime/` · `CMakeLists.txt` · `src/codegen/llvm_backend.cpp`) |
| **Status** | Draft |
| **Tracking Issue** | [#102](https://github.com/jihuayu/keel/issues/102) |
| **Target Release** | Keel / Kova v0.3.0 – v1.0 |
| **Component** | `keel_rt` · `keel_rt_compact` · `keel_codegen` (Embedded LLD) |
| **Relates-To** | Issues `#92` (Compact Runtime & `.bss`/`.eh_frame` Diet) · `#93` (B1–B7 Perf/Size Parity) · `#96` (Prebuilt Dist) |
| **Created / Updated** | 2026-11-30 |

## 1. Summary

使用与 `keelc` 绑定的同版本 LLVM 23 `clang` 将 C 运行时（`libkeel_rt.a` / `libkeel_rt_compact.a`）构建为包含机器码与精简 ThinLTO Bitcode 的双轨归档（FatLTO Objects），在 Release 构建中由内嵌 LLD 打通 Keel 生成代码与运行时热路径的跨语言内联；同时移除 C 运行时非必要的 `-fexceptions` 编译标志，启用无栈展开裁剪与平台紧凑展开格式（Compact Unwind），一举攻克 Issue `#93` 的跨 C-ABI 调用开销与 Issue `#92` 的二进制体积膨胀。

## 2. Goals

1. 消除用户态 Keel 生成代码与 `src/runtime/rt_mem_arena.c`、`rt_mem_island.c`、`rt_collections.c`、`rt_bytes.c`、`rt_sync.c` 高频短函数之间的 C-ABI 黑盒边界，实现零手工重写 C 代码的跨语言自动内联与常量折叠。
2. 在 Debug / `-O0` 构建中零额外耗时地直接消费归档中的原生 `.o` 段；在 Release（`-O2`/`-O3`）构建中由内嵌 LLD 直接消费 `.llvm.lto` 段完成进程内 ThinLTO 优化。
3. 清理 `CMakeLists.txt:298-301` 中对全部 C 运行时无差别施加的 `-fexceptions`，按函数是否实际跨越 `trap` 非局部跳转精确分级，彻底裁除 `NoUnwind` C 叶子函数的 `.eh_frame` 冗余表。
4. 在 Mach-O（macOS arm64）与支持紧凑展开的 ELF 目标上优先发射紧凑展开描述符，并在内嵌 LLD 中启用常量字符串合并与符号表裁剪，将最小 Release 产物体积压入 3 个 16 KiB Mach-O 页以内。

## 3. Non-Goals

1. 不将整个 `src/runtime/*.c`（如异步 Reactor `rt_io.c`、SQLite 风格引擎 `rt_sql.c`、动态 TLS `rt_tls_dyn.c`）全部纳入 ThinLTO 内联范围——体积庞大的系统 I/O 冷路径维持纯原生目标码，避免拖慢 Release 链接时间。
2. 不要求最终用户在机器上安装 `clang-23`：预编译发布的工具链包（Issue `#96`）直接内置编译好的双轨 `libkeel_rt.a` 与 `libkeel_rt_compact.a`，内嵌 LLD 原生即可完成 ThinLTO 后端代码生成，依然维持**零外部 `cc`/`ld` 依赖**。
3. 不破坏 Crash Packet v2（RFC-0006）在致命 `trap` 或硬件信号（`SIGSEGV`/`SIGABRT`）时的 32 帧栈回溯能力。

## 4. Success Metrics

1. **跨语言延迟反超（Issue `#93` B2 & B1）**：B2 256 MiB 驻留堆请求 P50 延迟从 `23.00 µs` 降至 `<= 19.0 µs`（追平并略优于 Rust `19.17 µs`）；B1 四工作线程 MPMC `select` 吞吐缩小与 Go 差距 `>= 50%`。
2. **Release 二进制体积瘦身（Issue `#92` B6）**：macOS arm64 下 B6 基准 stripped 二进制从 `83.43 KiB`（5 个 16 KiB 页 + `__LINKEDIT`）压缩至 `<= 48 KiB`（3 个 16 KiB 页以内），`.eh_frame` 段字节数下降 `>= 75%`。
3. **编译耗时红线**：`-O0` 冷编译耗时零退化（保持 `~132 ms`）；`-O3` 冷编译耗时增幅控制在 `<= 15%`（`<= 405 ms`），并支持 `~/.cache/keel/thinlto/` 增量缓存二次命中。

## 5. Motivation

### 5.1 代码库现状短板审计（`jihuayu/keel @ 8bea5cd6`）

1. **C-ABI 硬墙锁死热路径（Issue `#93` 核心病根）**：在 `CMakeLists.txt:230-266` 中，`keel_rt_core` 与 `keel_rt_sys` 由宿主机默认 C 编译器直接编译为纯机器码 `.o` 并打包为 `libkeel_rt.a`。而在 `src/codegen/llvm_backend.cpp:5170-5180` 中，Keel 模块先通过 `TargetMachine::addPassesToEmitFile` 输出单一原生 `.o`，再交给 `lld::lldMain` 与 `libkeel_rt.a` 静态链接。这意味着哪怕 `keel_rt_arena_alloc_fast` 或 `keel_rt_channel_try_recv` 只有 8 条指令，编译器也必须生成完整的 SysV/AAPCS64 函数调用、保存调用者易失寄存器、打断循环向量化与别名传播。反观 Rust 标准库与分配器热路径全部以源码泛型/MIR/CGU 参与单态化或 ThinLTO 内联。
2. **一刀切 `-fexceptions` 制造海量无用展开表（Issue `#92` 直接诱因）**：查看 `CMakeLists.txt:298-301`：
   `target_compile_options(${runtime_objects} PRIVATE -fexceptions)` 被无差别施加在 `keel_rt_core_objects`、`keel_rt_sys_objects` 乃至本应极致精简的 **`keel_rt_compact_objects`** 上！与此同时，`llvm_backend.cpp:5663` 在 ELF 上无条件传入 `--eh-frame-hdr`。实际上，Keel v1.0 采用显式 `cleanup_top` 链表清理（Keel 函数本身标记为 `NoUnwind`），仅有极少数 `keel_rt_trap_try_call` / `isolate` 边界涉及受控跳转（`setjmp`/`longjmp` 或平台纤程切换），95% 以上的 C 运行时函数（如 `rt_bytes.c`、`rt_collections.c`、`rt_mem_arena.c`、`rt_ed25519.c`）绝无 C++ 异常抛出或栈展开穿过，却白白携带了庞大的 `.eh_frame` CFI 指令流，直接将 Mach-O 段推过 16 KiB 页边界。
3. **宿主机 C 编译器异构漂移**：`CMakeLists.txt:144` 为 WASM 专门查找了 `LLVM_TOOLS_BINARY_DIR` 下的 `clang-23`，但原生 `keel_rt` 却直接使用宿主默认 `CC`（在 Linux CI 上可能是 GCC，导致生成的归档根本无法与 LLVM 23 共享 Bitcode 格式）。

### 5.2 LLVM DevMtg 2025–2026 前沿契机

2025 US LLVM 的 *LT-Uh-Oh: Adventures using LTO with libc* 深入复盘了将底层 C 运行时纳入 LTO 时极易踩中的**编译器内建函数晚生成（late libcall emission）符号死锁**与内置函数自递归陷阱，为我们避开了致命深坑；Google 的 *Building C++ compiler runtimes on demand* 证明了用同源 Clang 工具链统一构建运行时带来的跨平台一致性与性能收益；而 2026 EuroLLVM 的 *Compact Unwind Information for ELF* 与 *STRTAB Hash & Slash* 则直接给出了削减展开表和字符串表体积的现代链接器方案。

## 6. Description

### 6.1 同源 Clang-23 双轨 FatLTO 热核归档架构

将 `src/runtime/` 显式划分为 **热核内联层（Hot Inlineable Kernel）** 与 **系统重IO层（System Cold Layer）**：

| 分层 | 包含源码文件 | 编译产物形态 | 链接期行为 |
| :--- | :--- | :--- | :--- |
| **Hot Kernel** (`keel_rt_hot`) | `rt_mem_arena.c`, `rt_mem_island.c`, `rt_types_core.c`, `rt_bytes.c`, `rt_collections.c`, `rt_sync.c` (快路径), `rt_stackless.c` | 使用 `LLVM_TOOLS_BINARY_DIR/clang-23` 开启 `-O3 -flto=thin -ffat-lto-objects` 编译 | `-O0`/`-O1` 读原生 `.text`（零 LTO 开销）；`-O2`/`-O3` 由 LLD 读取 `.llvm.lto` 段与用户模块联合 ThinLTO |
| **System Layer** (`keel_rt_sys_cold`) | `rt_io.c`, `rt_net_public.c`, `rt_http_tls.c`, `rt_tls_dyn.c`, `rt_fs.c`, `rt_sql.c`, `rt_debug.c`, `rt_os_crypto.c` | 纯原生机器码 `.o`（`-O2 -ffunction-sections -fdata-sections`） | 全优化级别直接走原生符号裁剪链接（`--gc-sections` / `-dead_strip`），零 LTO 编译税 |

为了在 Release 下让用户代码与 `keel_rt_hot` 实现真正的跨模块 ThinLTO：
- 在 `llvm_backend.cpp` 中，当 `opts.opt_level >= 2` 且开启默认 `lto = thin-runtime` 时，`LlvmBackend` 对用户 `llvm::Module` 执行预优化与 ThinLTO 模块摘要生成（`WriteBitcodeToFile` 附带 `ModuleSummaryIndex` 写入内存缓冲区或 CGU CAS 槽位），直接把用户 `.bc` 与 `libkeel_rt.a` 送入内嵌 `lld::elf::link` / `lld::macho::link` / `lld::coff::link` / `lld::wasm::link`，并传入 `--thinlto-cache-dir=<~/.cache/keel/thinlto>` 与 `--thinlto-jobs=auto`。

### 6.2 防御 LTO `libcall` 晚生成陷阱（吸取 US LLVM 2025 libc LTO 教训）

当 LLVM 后端代码生成器（SelectionDAG / GlobalISel）在 LTO 阶段之后把结构体赋值或大块清零降低为对 `memcpy`、`memset`、`memmove` 或软浮点辅助函数（如 `__divti3`）的隐式调用（late libcall）时，若这些符号本身由 Bitcode 提供且此前因表面无引用被 LTO 死代码消除，链接将直接报未定义符号失败；若 `memcpy` 的 C 实现又被 LLVM 识别为循环并改写回 `llvm.memcpy`，还会形成无限自递归。为此强制实施三条铁律：

1. **Freestanding / Libcall 豁免边界**：`keel_rt_hot` 中所有可能被后端隐式合成的底层原语（或显式内存操作包装器）一律放入独立的非 LTO 原生对象单元，或附加 `__attribute__((used))` + `-fno-builtin`。
2. **禁止运行时符号遮蔽系统 libc 原语**：`keel_rt` 内部绝不自行定义同名 `memcpy`/`memset`/`memcmp`（WASM 独立运行时 `rt_wasm_core.c` 的基础内存函数单独保持纯原生 `.o` 归档，不进 `.llvm.lto`）。
3. **版本严格锁死**：CMake 配置阶段校验用于编译 `keel_rt_hot` 的 `clang` 主次版本号与 `keelc` 静态链接的 `LLVM_PACKAGE_VERSION`（LLVM 23.x）精确一致，确保 Bitcode 读取 100% 兼容。

### 6.3 零异常展开表瘦身与栈回溯保真（对接 Issue `#92`）

彻底重构 `CMakeLists.txt:292-302` 的异常与展开表策略：

1. **全量移除默认 `-fexceptions`**：所有 C 运行时目标改用 `-fno-exceptions`。Keel 的 `isolate` 故障恢复走 `setjmp`/`longjmp` 或纤程上下文切换（`rt_coro.c`），并不依赖 C++ Itanium ABI `libunwind` 栈展开器（若有 C++ 测试宿主需捕获故障，仅在测试专用桥接层做边界转换，绝不污染生产 `libkeel_rt.a` 与 `libkeel_rt_compact.a`）。
2. **双档展开表分级**：
   - **`keel_rt_compact`（Release 紧凑轨，默认用于未开启连续采样的独立可执行产物）**：对全部 C 运行时与用户 IR 函数开启 `-fno-unwind-tables -fno-asynchronous-unwind-tables`（LLVM IR 层打 `nounwind`，不在 Function Attributes 添加 `uwtable`）；Crash Packet v2 在该档位下通过轻量的帧指针链（Frame Pointer Unwinding，叶子函数自动省略帧指针 `--frame-pointer=non-leaf`）完成纳秒级信号安全栈回溯，彻底清零 `.eh_frame` 与 `.eh_frame_hdr`！
   - **`keel_rt`（标准可观测轨）**：在 macOS arm64 上仅依赖 Mach-O 原生 32-bit `__compact_unwind` 节（单函数仅占 4–8 字节），抑制冗余 DWARF `__eh_frame` 生成；在 Linux ELF 上仅对非叶子可挂起/可陷入函数发射最小异步展开表，并在升级支持紧凑 ELF 展开表的目标上启用紧凑编码。
3. **段对齐与字符串表压缩**：在 `llvm_backend.cpp` 内嵌 LLD 调用中，为 ELF 补充 `-O2 --compress-debug-sections=zstd`（Debug Sidecar 时）及合并常量字符串（`-O2` SHF_MERGE 优化），为 Mach-O 补充 `-dead_strip -no_deduplicate`（Debug 快链）与 `-dead_strip -deduplicate_strings`（Release 紧凑链），并落实 Issue `#92` 提出的静态分配追踪表（`alloc_track`）编译期宏剥离，消除 `352 KiB` `.bss` 静态占位。

## 7. Alternatives

| 备选方案 | 优势（Pros） | 局限与缺点（Cons） | 结论 |
| :--- | :--- | :--- | :--- |
| **方案 A：把 `rt_mem_arena.c` 等热函数全部用 C++ `IRBuilder` 手写重写进 `llvm_backend.cpp`** | 无需 FatLTO，任何平台都可直接内联 | 破坏单一事实来源（C 运行时与手写 IR 两套逻辑极易语义分叉），大幅膨胀本已 9,665 行的 `llvm_backend.cpp` 维护负担 | **否决** |
| **方案 B：全量 Full LTO 链接全部 `keel_rt` 与用户代码** | 理论跨模块优化空间最大 | 单线程全程序合并导致编译耗时与峰值内存随包规模呈非线性暴涨，违背 Keel 亚秒/秒级构建目标 | **否决** |
| **方案 C（本提案）：同源 Clang-23 热核 FatLTO + 内嵌 LLD ThinLTO 缓存 + 紧凑展开分级** | C 源码保持唯一真源，Debug 零开销，Release 增量并行内联，同时彻底砍掉无用 `.eh_frame` | 构建 `keelc` 本身时需依赖同版本 `clang-23` 二进制产出预置运行时归档 | **采纳** |

## 8. Testing

1. **内联实证门禁（`test_runtime_thinlto_inlining`）**：编译调用 `Arena` 分配与 `SlotMap` 查找的基准程序，反汇编验证 Release `-O3` 下热循环内零 `bl _keel_rt_arena_alloc` 外部跳转指令。
2. **段体积预算门禁（`test_compact_binary_budget`）**：在 CI 中对 B6 基准产物运行 `llvm-size` / `llvm-readobj --sections`，硬性断言 `keel_rt_compact` Release 产物的 `.eh_frame` 大小为 `0 B`、`.bss <= 16 KiB`，总 stripped 体积在 macOS arm64 `<= 49,152 B`（3 页）、Linux x86_64 `<= 45 KiB`。
3. **Crash Packet v2 回溯一致性测试**：在 `keel_rt_compact`（`--frame-pointer=non-leaf`）与标准 `keel_rt` 两种模式下主动注入深层嵌套 `trap` 与 `SIGSEGV`，验证 `keelc debug decode` 还原的调用栈帧 100% 完整无断链。

## 9. Risks and Assumptions

1. **风险：开发者从源码构建 `keelc` 时宿主机只有 `libllvm-23-dev` 而未装 `clang-23`**。**缓解**：CMake 检测到未安装同版本 `clang-23` 时打印明确告警并自动回退至纯原生 `.o` 构建模式（功能 100% 可用，仅跳过跨运行时 ThinLTO）；而官方 Release / Preview 分发包（Issue `#96`）在受控 CI 中强制要求 `KEEL_REQUIRE_FATLTO_RT=ON`。
2. **风险：省略叶子函数帧指针导致最顶层故障帧丢失**。**缓解**：`--frame-pointer=non-leaf` 保证所有非叶子帧链表完整，最顶层崩溃叶子函数直接由信号上下文 `ucontext_t` 中的程序计数器（`RIP`/`PC`）和叶级链接寄存器（`LR` on AArch64）精确捕获。

## 10. Dependencies

- **前置依赖**：内嵌 LLD（`lldELF`、`lldMachO`、`lldCOFF`、`lldWasm` 已在 `CMakeLists.txt` 链接）及 Issue `#96` 预编译工具链打包脚本。
- **协同关系**：与 **RFC-0013** 协同——当 `keel_rt_hot` 内联进用户函数后，RFC-0013 注入的 `noalias` 能让 Arena bump-pointer 递增在多次连续分配间合并为单次指针加法（Allocation Coalescing）。

## 11. References & Source Evaluation

1. **[OpenJDK JEP 2: JEP Template](https://openjdk.org/jeps/2)** — 采用其标准提案生命周期与风险量化结构。
2. **Paul Kirth & Daniel Thornburgh — *LT-Uh-Oh: Adventures using LTO with libc*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）**
   - **优点（Pros）**：详尽披露了系统运行时开启 LTO 时由编译器隐式 `libcall`、内建函数识别循环与符号可见性引发的真实生产故障，极具实战避坑价值。
   - **局限（Cons）**：通用 C 标准库（`llvm-libc`）必须兼容任意第三方链接器脚本与动态符号重定位，包袱沉重；**Keel 取舍**：Keel 完全掌控内嵌 LLD 参数且仅对精选的 7 个热核 C 文件开启 FatLTO，避开了全量 libc LTO 的复杂角落。
3. **Brooks Moses — *Building C++ compiler runtimes on demand: Why and how*（[2025 US LLVM Agenda](https://discourse.llvm.org/t/2025-us-llvm-developers-meeting-full-agenda/87705)）**
   - **优点（Pros）**：证明了消除预编译黑盒二进制库、让运行时源码/IR 紧跟目标配置与 Sanitizer 变体按需参与构建能显著提升跨目标优化上限。
   - **局限（Cons）**：每次从 C 源码现场重编运行时对无庞大远程缓存的普通单机用户有冷启动惩罚；**Keel 取舍**：采用预构建 **FatLTO 双轨静态库** 折中方案——分发包已完成前端编译与 Bitcode 生成，用户侧仅在 Release 链接期跑极轻量的 ThinLTO 后端导入。
4. **Alexis Engelke — *Compact Unwind Information for ELF*（[2026 EuroLLVM Agenda](https://discourse.llvm.org/t/2026-eurollvm-developers-meeting-agenda/89725)）& Shoaib Meenai — *Compact unwind information on Android*（[2026 US LLVM Program](https://discourse.llvm.org/t/announcing-the-2026-llvm-developers-meeting-program/91470)）**
   - **优点（Pros）**：将异步展开信息从臃肿且解析缓慢的 DWARF 字节码压缩为定长描述符，大幅降低二进制体积并加速采样剖析器栈展开。
   - **局限（Cons）**：ELF 紧凑展开格式在外部老旧 GDB 或第三方系统级工具上的生态兼容仍在铺开；**Keel 取舍**：在 macOS 直接利用原生完备的 Mach-O `__compact_unwind`；在 Linux 为 `keel_rt_compact` 默认采用零展开表 + `--frame-pointer=non-leaf` 自研解码，完全不依赖外部 `libunwind`。
5. **Vy Nguyen — *STRTAB Hash & Slash: Reducing STRTAB size by hashing its entries*（[2026 EuroLLVM Agenda](https://discourse.llvm.org/t/2026-eurollvm-developers-meeting-agenda/89725)）**
   - **优点（Pros）**：针对长修饰符号占据目标文件高达 35% 体积的痛点给出哈希压缩思路。
   - **局限（Cons）**：直接对外部可见符号做单向哈希会破坏常规 `nm`/`objdump` 可读性；**Keel 取舍**：对单模块内部私有符号（`InternalLinkage`）在 Release Strip 下彻底剔除符号表条目，并将完整长符号映射移入离线 `ObsManifest` / Debug Sidecar。
