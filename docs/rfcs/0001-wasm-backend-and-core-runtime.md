# RFC-0001：WebAssembly 目标后端（`wasm32` / `wasm64`）、无 OS 核心运行时与跨模块 Stackless ABI

- **RFC 编号**：0001
- **状态**：Implemented（已实装并通过 v1.0 门禁）
- **归属模块**：`keel_codegen` (`src/codegen/llvm_backend.cpp`, `llvm_stackless.cpp`)、`stage1/` (`annotations.keel`, `state.keel`, `keelc_s1.keel`)、`keel_rt` (`src/runtime/`)、`CMakeLists.txt`
- **前置与关联文档**：[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)、[`docs/design/coro-memory-tiers.md`](../design/coro-memory-tiers.md)、[`docs/keel_v0.1_compiler_abi_spec.md`](../keel_v0.1_compiler_abi_spec.md)
- **后续依赖提案**：[RFC-0002（确定性可复用 WASM 分块）](0002-deterministic-wasm-chunking.md)、[RFC-0004（无闭包信号与防重排 UI 管线）](0004-agent-first-ui-architecture.md)

---

## 1. 背景与真实代码现状审计

为支持 Keel 编译至浏览器前端、WebGPU/Canvas 应用、桌面端沙箱插件以及轻量边缘运行时，需要将 WebAssembly 纳入 `keelc` 一等编译目标。

对当前仓库（基线 `6ac04f2`）的源码审计表明，**70% 的重型底层设施已经就绪**：
1. **LLVM 23 目标支持**：`CMakeLists.txt:243` 已链接 `${LLVM_TARGETS_TO_BUILD}`，主流 LLVM 23 发行版默认包含 `WebAssembly` 代码生成后端。
2. **位置无关代码（PIC）默认开启**：`src/codegen/llvm_backend.cpp:194` 创建 `TargetMachine` 时已默认启用 `llvm::Reloc::PIC_`。
3. **Tier 4 无栈协程已跑通**：`src/codegen/llvm_stackless.cpp`（基于 LLVM 23 Switched-Resume `CoroSplit`）与 `src/runtime/rt_stackless.c`（基于 512B 分段线性块 `keel_async_slab_t`）已通过测试，天然避开了 WebAssembly 无法在用户态篡改硬件机器栈指针（`sp`）的限制。

但当前实现中存在 **4 处明确的宿主原生 64 位强耦合**，阻塞了交叉编译至 WASM：
1. **后端目标与 LLD 驱动硬编码宿主平台**：
   - `stage1/keelc_s1.keel:434` 与 `src/driver/driver.cpp:739` 已解析 `--target=`，但 `src/codegen/llvm_backend.cpp:170` 的 `create_native_target_machine()` 仍写死 `llvm::InitializeNativeTarget()` 与 `llvm::sys::getDefaultTargetTriple()`；
   - `CMakeLists.txt:207-216` 与 `llvm_backend.cpp:81-87, 4128` 通过 `#if defined(__APPLE__) / _WIN32 / __linux__` 编译期互斥宏仅链入单一宿主 LLD 驱动（未链入 `lldWasm`）；
   - `llvm_backend.cpp:7496` 的 `cgu_key_material` 未纳入 `target_triple`，存在交叉编译污染本地 CGU 缓存的风险。
2. **Stage-1 与 KIR 的 64 位指针/句柄宽度泄漏**：
   - `stage1/annotations.keel:482` 与 `stage1/state.keel:926` 使用宿主 `sizeof(usize) * 8`（在 64 位开发机上恒为 `64`）推导目标 `usize`/`isize` 位宽；
   - `stage1/parser.keel:4994` 将 `malloc` 返回值绑定为 `i64`，`llvm_backend.cpp:1951` 将外部 `malloc` 声明为 `ptr(i64)`（在 `wasm32` 下 C ABI `malloc(size_t)` 参数为 `i32`，会导致 `wasm-ld` 函数签名不匹配报错）；
   - `llvm_backend.cpp:645` 将切片固定为 `{ptr, i64}`，第 `3718` 行 `RuntimeCarrierQuery` 直接判断 `if (getPointerSizeInBits() != 64) return;`。
3. **运行时 `keel_rt` 单体打包了 OS 与硬件汇编依赖**：
   - `src/runtime/rt_stack.c:24` 含 `_Static_assert(sizeof(void*) == 8)`、`x86_64`/`aarch64` 裸汇编 `keel_ctx_switch` 及 `mmap`/`mprotect`；
   - `CMakeLists.txt:96` 将 POSIX 线程、Socket/epoll/kqueue（`rt_io.c`）、动态 OpenSSL（`rt_tls_dyn.c`）、SQL（`rt_sql.c`）与 `sigsetjmp` 全部编入单一 `libkeel_rt.a`。
4. **Stackless 协程要求全程序单 Module 可见**：
   - `llvm_backend.cpp:7729` 注释明确指出 `LlvmStacklessPass` 当前依赖在单一 `llvm::Module` 内看见完整的 `spawn` 根与可挂起调用子图，尚不支持跨独立编译模块（或跨 CGU 分片）的无染色异步调用。

---

## 2. 设计目标与非目标

### 2.1 设计目标
1. **三档标准目标三元组支持**：
   - `wasm32-unknown-unknown`：主力通用浏览器 UI / WebGPU / 嵌入式沙箱目标（零 WASI 垫片依赖，首包运行时体积 `<= 30 KB`）；
   - `wasm64-unknown-unknown`：64 位线性内存（Memory64）目标，面向桌面端内嵌 Wasmtime 宿主插件与大于 4GB 数据处理场景；
   - `wasm32-wasip2`：面向服务端边缘容器与 CLI 工具的完整 WASI Preview 2 目标。
2. **100% 保持无染色并发体验**：业务代码无需引入 `async`/`await` 关键字，在 WASM 目标下自动通过 `LlvmStacklessPass` 降级为状态机并挂接宿主事件循环（如浏览器 `Promise` / `requestAnimationFrame` 唤醒）。
3. **打通跨编译单元 Stackless 调用约定**：依托 `.bmeta` 中的 `may_suspend` 契约实现模块级独立 Stackless 降级，同时解锁 WASM 多包分块（RFC-0002）与原生多 CGU 并行 Stackless 编译。

### 2.2 非目标（Non-Goals）
- **不在首版依赖浏览器尚未全平台普及的实验性提案**：不依赖 WebAssembly Stack Switching（JSPI）或 WasmGC；Keel 自身的模态 `MemManager` 在线性内存（Linear Memory）上的确定性效率与跨模块零拷贝能力显著优于托管 WasmGC 对象。
- **不在 `wasm32-unknown-unknown` 中模拟阻塞式 POSIX 文件系统或原始 TCP Socket**：网络与存储通过显式 `DomainSlot` 宿主能力接口注入。

---

## 3. 核心架构设计

### 3.1 目标三元组管线与内嵌 `lldWasm` 接线

```mermaid
flowchart LR
    CLI["keelc build --target=wasm32-unknown-unknown"] --> S1["Stage-1 前端<br/>按 target.pointer_width 推导 usize"]
    S1 --> KIR["目标感知 KIR<br/>(含 TargetDescriptor 指纹)"]
    KIR --> TM["LLVM 23 TargetMachine<br/>(WebAssembly + Reloc::PIC_)"]
    TM --> CGU["跨目标隔离 CGU Cache<br/>key 含 target_triple"]
    CGU --> LLD["内嵌 lld::wasm::link<br/>链入 libkeel_rt_core_wasm.a"]
```

1. **构建系统与链接器（`CMakeLists.txt` & `llvm_backend.cpp`）**：
   - 在 `CMakeLists.txt` 中除宿主 LLD 驱动（`lldELF` / `lldMachO` / `lldCOFF`）外，常驻链入 **`lldWasm`**（声明 `LLD_HAS_DRIVER(wasm)`），使任意平台上的单文件 `keelc` 均具备零外部工具链交叉生成 `.wasm` 的能力。
   - 新增 `create_target_machine(std::string_view target_triple, ...)`，初始化原生目标与 WebAssembly 目标（`LLVMInitializeWebAssemblyTarget*`）。
   - 在 `kir_backend.h` 的 `keel_backend_link_kir_ex` / `keel_backend_link_shared_kir_ex` 增补 `const char* target_triple` 参数；当 `llvm::Triple(target_triple).isWasm()` 为真时，路由至 `lld::wasm::link`。
   - 将规范化后的 `target_triple` 混入 `llvm_backend.cpp:7496` 的 `cgu_key_material`，确保同机切换原生与 WASM 编译时 CGU 缓存严格物理隔离。

### 3.2 `wasm32` / `wasm64` 核心类型数据布局（Data Layout）对齐

对齐 [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R2–R4，明确指针位宽参数化规则（设字长 $W = \text{pointer\_width} / 8$，在 `wasm32` 下 $W = 4$，`wasm64` 下 $W = 8$）：

| Keel 类型 | `wasm64` / 原生 64 位布局 | `wasm32` 布局 | 编译器改造要点 |
| :--- | :--- | :--- | :--- |
| `usize` / `isize` | `i64` (8B) | `i32` (4B) | 修复 `stage1/annotations.keel:482` 与 `state.keel:926`，统一读取 `st.target_config.pointer_width` |
| `ref T` / `ref mut T` / `ref frozen T` | 8B 非空 `ptr` | 4B 非空 `ptr` | `Option[ref T]` 同样保持全零空位压缩（4B） |
| `[]T` / `[]mut T` 切片 | `{ ptr, usize }` (16B) | `{ ptr, usize }` (8B) | 将 `llvm_backend.cpp:645` 的 `{ptr_ty(), i64_ty()}` 修正为 `{ptr_ty(), intptr_ty()}` |
| `String` / `Bytes`（German 布局） | 24B（SSO `<= 23B`，`4B len + 4B prefix + 16B ptr/inline` 或三字布局） | **固定 16B 或统一 24B**：采用 **统一 24B 值布局**（`wasm32` 下 `ptr` 占低 4B、高 4B 置零，SSO 容量保持 `<= 23B` 完全一致） | 保持跨 32/64 位源码常量折叠与 SSO 边界行为 100% 一致，消除平台分支差异 |
| `SlotMap` 句柄 `Handle[Tag]` | `{ idx: u32, gen: u32 }` (8B) | `{ idx: u32, gen: u32 }` (8B) | 纯标量结构体，32/64 位天然二进制同构 |
| `dyn Trait` | `{ ptr, ptr }` (16B) | `{ ptr, ptr }` (8B) | `llvm_backend.cpp:699` 已使用 `{ptr_ty(), ptr_ty()}`，天然自适应 |
| C 标准库分配接口 (`malloc`/`calloc`) | `ptr(i64)` | `ptr(i32)` | `llvm_backend.cpp:1951` 统一按 `getIntPtrType(ctx_)` 声明 `size_t` 参数 |

> **与 v1.0 P0/P1 路线协同**：`v1-modal-kernel.md` P1 已确立彻底清除 `std/` 与 `stage1/` 中的 `handle: i64` 裸指针强转。在 P1 完成前，可通过 `wasm64-unknown-unknown` 提前跑通端到端测试；P1 完成后，`wasm32-unknown-unknown` 自然零截断收敛。

### 3.3 运行时双层物理拆分：`keel_rt_core` vs. `keel_rt_sys`

将现有 `src/runtime/` 拆分为两个正交静态归档目标：

1. **`keel_rt_core`（Freestanding / WASM 完备核心，目标编译体积 `<= 25 KB`）**：
   - 包含模块：`rt_mem.c`（页分配后端抽象）、`rt_types.c`、`rt_collections.c`、`rt_stackless.c`、纤程级侵入式 `cleanup_top` 清理链与 `TrapInfo` 定长采集包。
   - **线性内存 64KB Chunk 分配器适配**：WebAssembly 线性内存页大小**恰好原生定义为 `65536` 字节（64 KiB）**！在 `wasm32-unknown-unknown` 下，`keel_chunk_pool_acquire_64k` 直接封装 `__builtin_wasm_memory_grow(0, 1)`，天然获得 64KB 对齐内存块，甚至无需额外的 `malloc` 对齐浪费或 `mmap` 系统调用。
   - **无线程单核模式**：在未开启 SharedArrayBuffer `atomics` 的默认浏览器目标下，`KEEL_THREAD_LOCAL` 退化为模块静态全局槽位，原子引用计数（仅 `FrozenIsland` 岛级 RC）退化为普通非原子读写。
2. **`keel_rt_sys`（原生 OS 扩展层）**：
   - 包含模块：`rt_stack.c`（64 位硬件汇编上下文切换与 `madvise` 栈回收）、`rt_sched.c`（多线程工作窃取调度器）、`rt_io.c`、`rt_fs.c`、`rt_net_public.c`、`rt_http_tls.c`、`rt_sql.c`、`rt_os_crypto.c`。
   - 仅在原生目标（Linux / macOS / Windows）或适配后的 `wasip2` 子集中按需链入。

### 3.4 跨模块 / 跨 CGU 标准 Stackless 协程 ABI

为彻底解除 `llvm_backend.cpp:7729`“Stackless 必须在单 Module 内看到完整调用图”的限制：

1. **契约真源唯一化**：`.bmeta` 已记录每个公开函数与 Trait 方法的 `may_suspend: bool`。在 WASM 目标（`--coro-mode=stackless`）下：
   - 凡 `may_suspend == false`（含 `@no_suspend` / `@pure`）的函数，保持标准同步调用约定，零协程帧开销；
   - 凡 `may_suspend == true` 的函数，无论其定义在当前模块还是外部导入包，统一发射标准 **Keel Stackless 入口签名**：
     ```c
     // 返回值：0 = 已完成（结果已写入 ret_slot 或寄存器），1 = 已挂起（待宿主/调度器唤醒叶帧）
     uint32_t keel_sl_fn_<mangled_name>(keel_async_slab_t* slab, ContextFrame* ctx, /* ...params, Ret* out */);
     ```
2. **宿主事件桥接（Host Promise / Waker ABI）**：
   - `keel_rt_core` 导出极简的 3 个 C ABI 调度钩子：`keel_wasm_wake(uint32_t waker_id)`、`keel_wasm_Step()` 与 `keel_wasm_alloc_bytes(size_t len)`。
   - 当 WASM 内的 Keel 协程等待浏览器 `fetch`、定时器或懒加载子模块（RFC-0002）时，将当前 `keel_async_frame_hdr_t` 注册为 `waker_id` 并返回 `1 (Pending)` 交还浏览器主线程；JS `Promise.then` 触发时调用 `keel_wasm_wake(waker_id)` 从叶子帧直接恢复执行。

---

## 4. 对 AI Agent 与构建性能的影响

- **零心智分裂**：Agent 编写的纯计算、数据结构、JSON 解析、状态管理与声明式视图代码在原生与 WASM 之间 **100% 源码级共享**，无 `#ifdef` 宏污染。
- **增量编译提速**：跨模块 Stackless ABI 落地后，原生 Release/Stackless 构建同样不再受单 Module 限制，可全面启用多 CGU 并行编译与全局 CAS 复用。

---

## 5. 分阶段实施与验收门禁（Acceptance Gates）

1. **Gate 1（工具链与 `wasm64` 探路）**：`keelc build --target=wasm64-unknown-unknown` 使用内嵌 `lldWasm` 产出可在 Node.js / Wasmtime 中运行的 `.wasm` 模块，算术、结构体默认值、枚举匹配与 `ArenaMgr` 测试全绿。
2. **Gate 2（`wasm32` 位宽洁净门禁）**：修复 Stage-1 与 `llvm_backend` 全部 64 位硬编码，`keelc build --target=wasm32-unknown-unknown --release` 产出的 `hello + ArenaMgr + Vec/Map` 最小模块经 `wasm-opt` / gzip 后体积 `<= 35 KB`，且通过 `wasm-validate` 严格类型校验。
3. **Gate 3（跨模块无染色异步门禁）**：两个独立编译的 WASM 模块跨边界调用 `may_suspend` 函数并在宿主异步回调后精确恢复，同时守住 `stage2 == stage3` 原生自举固定点零回退。
