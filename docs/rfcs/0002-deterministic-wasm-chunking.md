# RFC-0002：确定性可复用 WASM 分块打包、泛型单态化归属与零级联失效流式加载协议

- **RFC 编号**：0002
- **状态**：Implemented（已实装并通过 v1.0 门禁）
- **归属模块**：`keel_build` (`src/build/step_dag.cpp`, `global_cache.hpp`)、`stage1/` (`keelc_s1.keel`, `bmeta.keel`, `aggregates.keel`)、`keel_codegen` (`llvm_backend.cpp`)、前端微加载器 `std/wasm/loader`
- **前置与关联文档**：[RFC-0001（WASM 后端与核心运行时）](0001-wasm-backend-and-core-runtime.md)、[`docs/keel_v0.1_build_spec.md`](../keel_v0.1_build_spec.md)、[`docs/keel_v0.1_compiler_abi_spec.md`](../keel_v0.1_compiler_abi_spec.md)、GitHub Issue #63（三层聚合动态快链）

---

## 1. 背景与核心痛点：为什么现有语言的 WASM 产物都是“巨石包”？

当前主流非 JS 语言（Rust、Go、Dart/Flutter、C# Blazor）编译为 WebAssembly 时，普遍产出数 MB 乃至数十 MB 的单体 `.wasm` 产物，导致浏览器首屏网络下载阻塞，难以达到原生 ES Module 按需加载的秒开体验。即使尝试使用通用打包器或 `wasm-ld -shared` 拆分，也会遭遇两个致命瓶颈：

1. **全程序裁剪引发的「哈希雪崩（Hash Cascade）」**：
   若基础块（如 `std_json.wasm` 或 `common.wasm`）的导出内容依赖上层业务“实际调用了哪些符号”反向裁剪，则业务在任意子页面新增一行调用，就会改变公共块的二进制内容与哈希，进而级联破坏入口包与其他未修改页面的缓存，同时导致本地 Release（`-O3`）缓存无法跨项目复用。
2. **当前 `keelc` 全程序合并编译与自增 ID 隐患**：
   - `stage1/keelc_s1.keel:546-553` 当前将入口与全部 `import` 依赖源码合并至同一 `CompilerState` 生成单份全程序 KIR；
   - `src/codegen/llvm_backend.cpp:779, 1527` 使用单次编译顺序自增的 `type_id++` 与局部 `context_type_id`，若拆分为独立编译的 `.wasm` 包，在共享线性内存中会发生 ID 撞号或跨版本顺延漂移；
   - `include/keel/ir/analysis.hpp:68` 的 `ContextDevirtSummary` 默认假设 `closed_world = true`，在动态懒加载新分块时会违反开世界多态契约。

---

## 2. 设计目标

1. **首屏原生 JS 级轻量体验**：首屏必需产物（`keel_rt_core.wasm` + `entry.wasm` + 微加载器）gzip 后总传输体积控制在 **`35–65 KB`** 以内，配合 `WebAssembly.compileStreaming` 实现边下载边编译。
2. **Release 分块 100% 确定性与双端复用**：
   - **构建侧复用**：基础库与领域包在 `-O2`/`-O3` 下编译生成的 `.wasm` 分块直接存入 `~/.cache/keel` 全局 CAS，跨 Git Worktree、跨不同项目构建 **0ms 直接复用**；
   - **浏览器 CDN 侧零级联失效**：修改底层包的私有实现（`.bmeta` 的 `semantic_fingerprint` 未变，仅 `link_fingerprint` 改变）或修改某一叶节点路由包时，其余未改动分块保持**字节级 100% 不变**，永久命中 `Cache-Control: immutable` 强缓存。
3. **跨分块零拷贝内存共享**：所有分块共享同一个 `WebAssembly.Memory` 与函数表，Keel 的 `ref T`、`ref frozen T`（`FrozenIsland`）与 24B `String` 跨包传递 **0 序列化、0 拷贝**（摒弃 WASM Component Model 跨实例线性内存深拷贝的高昂 UI 税）。

---

## 3. 核心架构规范

### 3.1 与 Issue #63 同构的三层确定性分块拓扑（3-Tier Chunk Layering）

延续 Issue #63 原生动态快链的分层思想，避免“100 个微包打成 100 个碎请求”的 HTTP/PIC 损耗，Release WASM（`--target=wasm32-unknown-unknown --release --wasm-chunks=layered`）采用三层确定性分块：

```mermaid
flowchart TD
    IM["importmap.json (~500B)<br/>逻辑模块名 -> 内容哈希 URL + 并行预取清单"]
    subgraph L0["L0：编译器恒定底座块 (跨全网/全项目同版本恒定)"]
        RT["keel_rt_core.<abi_fp>.wasm (~25KB)"]
        STD["std_core.<bmeta_fp>.wasm (~25KB)"]
    end
    subgraph L1["L1：自底向上独立封包的领域/依赖块 (命中 ~/.cache/keel CAS)"]
        JSON["std_json.<chunk_key>.wasm"]
        UIKIT["ui_kit.<chunk_key>.wasm"]
    end
    subgraph L2["L2：应用入口与 lazy import 路由叶块 (块内全量 -O3 LTO)"]
        ENTRY["entry.<hash>.wasm (首屏壳)"]
        PAGE1["chunk_dashboard.<hash>.wasm"]
        PAGE2["chunk_editor.<hash>.wasm"]
    end

    ENTRY --> RT
    ENTRY --> STD
    PAGE1 --> UIKIT
    PAGE2 --> UIKIT
    PAGE2 --> JSON
    IM -.->|"流式解析寻址"| ENTRY
    IM -.->|"Promise.all 并行拉取"| PAGE2
```

1. **严禁反向裁剪污染稳定层（Bottom-Up Hermetic Sealing）**：
   对于任意 `L0` / `L1` 可复用分块 $C$，其全局 CAS 缓存键严格定义为：
   $$\text{ChunkKey}(C) = \text{BLAKE3}\big(\text{target\_abi\_fp} \parallel \text{opt\_level} \parallel \text{sources}(C) \parallel \{ \text{bmeta.semantic\_fp}(D) \mid D \in \text{direct\_deps}(C) \}\big)$$
   - **关键性质**：$\text{ChunkKey}(C)$ **既不依赖谁调用了 $C$，也不依赖下游依赖包 $D$ 的私有函数体实现**！
   - 编译 $C$ 时对包内私有函数启用 `-O3 --gc-sections` 死代码消除，保留全部 `pub` 导出符号，以 `lld::wasm::link` 的 `-experimental-pic -shared` 产出带标准 `dylink.0` 段的独立 `.wasm`。
2. **逻辑导入名与 `importmap.json` 解耦**：
   WASM 二进制内部导入段仅记录规范包身份（如 `(import "keel:ui_kit@a1b2c3d4" "keel_fn_Button" ...)`），物理带哈希 URL 统一收纳于构建产出的 `importmap.json`（`< 1 KB`）。因此，热修 `std_json` 内部逻辑只需替换 `std_json.<new>.wasm` 与 `importmap.json`，全站其余 `.wasm` 字节纹丝不动。

### 3.2 根除跨块漂移：64 位语义指纹 ID 与开世界去虚化边界

1. **确定性 `TypeId` 与 `ContextSlotId`（对齐 Issue #63 §2.2.2）**：
   废弃 `src/codegen/llvm_backend.cpp:779` 的自增 `type_id++` 及局部递增上下文键，全量替换为：
   $$\text{TypeId}(T) = \text{BLAKE3\_64}(\text{pkg\_fingerprint} \parallel \text{"::"} \parallel \text{canonical\_mangled\_name}(T))$$
   跨 WASM 分块的一切 `TypeMetadata`、`Key[T]` 查找、`AnyError` 错误域判别均按 64 位整数值比较，严禁依赖全局变量线性内存地址判等。
2. **分块级去虚化门禁**：
   在按包/分块独立编译模式下，`ContextDevirtSummary::closed_world` 对跨分块 `pub trait` 自动置为 `false`（仅对分块内部私有 `trait` 保持闭世界单态去虚化），保证后续动态流式加载的新分块能够安全注册新的 `dyn Trait` 实现虚表。

### 3.3 泛型单态化确定性归属法则（Coherence Home Rule）

为在 v1.0 单态化模型下避免多个 `.wasm` 分块重复实例化同一泛型（如 `Vec[String]`）且无需全程序协调扫描，确立以下纯局部可计算的归属规则：

1. **同源/基础类型预置归属（Definition-Site Home）**：若泛型 `G[T1..Tn]` 及其全部类型实参均定义在标准库或同一分块 $C_0$ 内（如 `Vec[u8]`、`Vec[i64]`、`Vec[String]`、`Map[String, i64]`），则该特化符号 `specialized_name` 唯一归属并由 $C_0$（或 `std_core.wasm`）实例化导出；一切上层分块遇到该特化时直接生成 `extern` 符号导入。
2. **最高拓扑所有者归属（Topmost Type-Owner Home）**：若类型实参包含业务分块公开类型（如 `Vec[Order]`，其中 `Order` 定义于 `L1` 分块 `domain_order`），且 `domain_order` 本身可见 `Vec`，则可在 `domain_order` 中显式或按导出的序列化契约托管；若实参含当前 `L2` 叶分块私有类型，则特化实例设为 `internal` 留在本叶分块内并参与完整 `-O3` 内联。
3. **短小热访问器 `.bmeta` 内联**：长度 `<= 16` 条 KIR 指令且仅操作公开布局的契约方法（如 `Slice.len`、`Option.unwrap_or`、`Handle` 判等）标 `@inline` 随 `.bmeta` 跨块内联，兼顾分块独立性与高频热循环零间接调用开销。

### 3.4 语言层显式懒分块语法与类型安全防撕裂

遵循 `v1-modal-kernel.md` 公理 1（拒绝黑盒隐式拆分），提供包级显式懒加载修饰：

```keel
package app.shell

lazy import app.pages.analytics

// 切换路由在可挂起的 update 协程中执行：
pub fn on_navigate_analytics(state: ref mut AppState) -> Result[void, WasmLoadErr] {
    // 首次调用自动挂起当前 Stackless 协程，触发浏览器并行 compileStreaming；
    // 已加载分块则 0ns 同步命中内存表直接调用：
    let init_data = try analytics.mount_initial_state()
    state.route = Route.Analytics(init_data)
    return Ok()
}
```

- **编译期防 UI 撕裂硬约束**：凡经 `lazy import` 引入的跨包调用，编译器静态赋予 `may_suspend` 效应并包裹加载错误通道（或通过 `try wasm.ensure_loaded(analytics)` 显式前置检出）。由于 UI 视图函数（`@view`）强制静态禁止挂起（`@no_suspend`，见 [RFC-0003](0003-explicit-ui-model-and-agent-lints.md) / [RFC-0004](0004-agent-first-ui-architecture.md)），AI Agent 若误在渲染中途直接调用未加载的懒分块，**编译器直接报效应违规错误**，从根源消除 React `<Suspense>` 渲染半截挂起导致的界面闪烁与状态撕裂。
- **零瀑布流微加载器（`< 3 KB` JS）**：编译器生成的 `importmap.json` 为每个懒分块预展开其传递依赖的 `L1` 分块集合；微加载器在挂起点一次性发起 `Promise.all(chunks.map(url => WebAssembly.compileStreaming(fetch(url))))`，并行下载、流式编译、按 `dylink.0` 追加静态数据段与 `__indirect_function_table` 槽位后立即唤醒 Keel 协程。
- **内存孤岛干净卸载**：每个懒加载页面的动态状态封装在独立 `MutIsland[PageState]` 中；用户离开重型页面时，销毁该 `MutIsland` 即可将全部 64KB 块 $O(1)$ 退回共享 `ChunkPool` 供后续页面复用（代码段保留于浏览器引擎 JIT 页缓存中）。

---

## 4. 验收门禁（Acceptance Gates）

1. **字节级可复现与跨项目复用门禁**：构建两个不同业务仓库但共同依赖 `std.json` 与 `ui_kit` 的 Release WASM 工程，验证第二个工程直接命中 `~/.cache/keel` 中的 `.wasm` 分块，且两工程产出的 `std_json.<key>.wasm` SHA-256 100% 相同。
2. **零级联失效门禁**：修改底层分块 `std.json` 内部非内联函数体（保持 `.bmeta` 公开签名不变），验证重构建耗时仅含 `std.json` 单包编译，且上层 `entry.wasm` 与全部 `chunk_*.wasm` 文件哈希零变化。
3. **首屏预算与流式加载门禁**：含 1 个主壳与 5 个懒加载功能页的基准应用，首屏 `.wasm` + JS Loader 总 gzip 体积 `<= 60 KB`，路由懒分块切换无串行请求瀑布流。
