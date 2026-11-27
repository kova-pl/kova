# Keel 架构演进提案（RFCs）目录与模块路线图

> **定位**：本目录存放面向 **Keel 后 v0.2 / v1.0 生态扩展** 的模块化架构征求意见稿（Request for Comments）。
> 所有提案均严守 **[Keel 设计总纲 (`docs/DESIGN_GOALS.md`)](../DESIGN_GOALS.md)** 与 **[Keel v1.0 世界分级模态 `MemManager` 内核规范 (`docs/design/v1-modal-kernel.md`)](../design/v1-modal-kernel.md)** 确立的五大第一性公理与 R1–R7 七条黄金法则——**绝不破坏无全局 GC 热路径、`.bmeta` 亚秒级 Early Cutoff、局部上下文可判定性以及 AI Agent 一等机器契约**。
>
> **当前排期边界（必读）**：
> - **近期推进（Active）**：**[RFC-0001](0001-wasm-backend-and-core-runtime.md)** 与 **[RFC-0002](0002-deterministic-wasm-chunking.md)**（WebAssembly 目标后端、`keel_rt_core` 拆分与确定性可复用 WASM 分块打包）。
> - **远期规划储备（Planned · 当前不做）**：**[RFC-0003](0003-explicit-ui-model-and-agent-lints.md)**、**[RFC-0004](0004-agent-first-ui-architecture.md)**、**[RFC-0005](0005-stateful-fast-refresh.md)** 与 **[RFC-0007](0007-split-view-backend-ssr-and-native-shell.md)**（零新语法显式 UI 模型、`SlotMap` 无闭包 Solid 2.0 信号与四级防重排管线、三路径保状态快速刷新、同构 HIR 双轨分流独立视图后端：流式 SSR HTML 与本机原生控件 `.kview`）仅作为架构前瞻与接口正交性验证存档，确保核心编译器 `Stage-1 Typed HIR` 与 WASM 分块演进提前预留干净切口，**现阶段不纳入开发排期**。（注：编号 `0006` 预留给独立评审中的可选后端提案。）

---

## 一、WASM 后端分块与双端原生 / SSR UI 提案矩阵

| RFC 编号 | 标题 | 归属子系统 / 模块 | 当前状态 | 前置依赖与关联规范 |
| :--- | :--- | :--- | :--- | :--- |
| **[RFC-0001](0001-wasm-backend-and-core-runtime.md)** | WebAssembly 目标后端（`wasm32`/`wasm64`）、无 OS 核心运行时与跨模块 Stackless ABI | `keel_codegen` · `stage1` · `keel_rt_core` | **Active Draft**（近期推进） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) P0/P1 · [`coro-memory-tiers.md`](../design/coro-memory-tiers.md) |
| **[RFC-0002](0002-deterministic-wasm-chunking.md)** | 确定性可复用 WASM 分块打包、泛型单态化归属与零级联失效流式加载协议 | `keel_build` · `lldWasm` · `bmeta` · Loader | **Active Draft**（近期推进） | RFC-0001 · [`keel_v0.1_build_spec.md`](../keel_v0.1_build_spec.md) · Issue #63 |
| **[RFC-0003](0003-explicit-ui-model-and-agent-lints.md)** | 面向 AI Agent 编写与人类审阅的零新语法显式视图模型、跨平台属性契约与静态整洁度门禁 | `std/ui` · `stage1/fmt` · `lint` · `sema_json` | **Planned**（远期规划 · 目前不做） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) 公理 1 · [`keel_v0.1_grammar.md`](../keel_v0.1_grammar.md) |
| **[RFC-0004](0004-agent-first-ui-architecture.md)** | 基于模态 `MemManager` 的无闭包 Solid 2.0 信号内核、四级防重排重绘管线与 Headless Trace 仿真 | `ui.reactive` · `ui.pipeline` · `ui.base` · `ui.sim` | **Planned**（远期规划 · 目前不做） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7 · RFC-0003 · RFC-0007 |
| **[RFC-0005](0005-stateful-fast-refresh.md)** | 三路径亚百毫秒级保状态快速刷新（含免 LLVM 亚毫秒视图热刷）与 `isolate` 崩溃自愈协议 | `keel_driver` · `view_backend` · `std.meta` · Dev Host | **Planned**（远期规划 · 目前不做） | RFC-0002 · RFC-0004 · RFC-0007 · Issue #63 |
| **[RFC-0007](0007-split-view-backend-ssr-and-native-shell.md)** | 同构 `Typed HIR` 双轨分流、独立视图后端（流式 SSR HTML 与本机原生控件 `.kview`）及模态沙箱 | `stage1/view_backend` · `keel_rt` · `ui.host_*` | **Planned**（远期规划 · 目前不做） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) P0 · RFC-0002 · RFC-0003 · RFC-0004 |

---

## 二、模块依赖拓扑与阶段划分

```mermaid
flowchart LR
    V1["v1.0 模态内核 P0/P1<br/>(Stage-1 Typed HIR + 清除 handle:i64)"] --> RFC1["RFC-0001 [近期]<br/>WASM 后端 + keel_rt_core<br/>+ 跨包 Stackless ABI"]
    RFC1 --> RFC2["RFC-0002 [近期]<br/>确定性可复用 WASM 分块<br/>(CAS 复用 + importmap)"]

    subgraph Future["远期规划储备（目前不做 · 零语法与零中端 HIR 扩容）"]
        RFC3["RFC-0003 [规划]<br/>零新语法显式 Props 视图<br/>+ AI 整洁度 Lint 门禁"]
        RFC7["RFC-0007 [规划]<br/>同构 HIR 双轨分流独立视图后端<br/>(流式 SSR HTML + 本机原生 .kview)"]
        RFC4["RFC-0004 [规划]<br/>SlotMap 无闭包 Solid 2.0 信号<br/>+ 四级防重排管线 + SimWindow Trace"]
        RFC5["RFC-0005 [规划]<br/>三路径保状态快速刷新<br/>(1-2ms 免 LLVM 视图热刷 + isolate)"]
    end

    V1 -.->|"共享同一套 Typed HIR 与 .bmeta"| RFC3
    V1 -.->|"按 @view 出口分轨"| RFC7
    RFC3 -.-> RFC7
    RFC3 -.-> RFC4
    RFC7 -.-> RFC4
    RFC2 -.->|"Web 按需恢复与分块热刷"| RFC7
    RFC2 -.-> RFC5
    RFC4 -.-> RFC5
    RFC7 -.->|"路径 0 免 LLVM 热刷"| RFC5
```

1. **当前焦点阶段（编译器 `Typed HIR` 底座与可复用 WASM 分块）**：
   - 随 v1.0 P0/P1 建立 `Stage-1 Typed HIR` 并清理 `stage1`/`std` 64 位裸句柄假设，落地 **RFC-0001**，拆出纯内存/无栈协程核心库 `keel_rt_core`，打通 `lldWasm` 单包产物与跨模块 Stackless ABI；
   - 紧接落地 **RFC-0002**，将全程序合并 KIR 升级为按包/层组独立产出 PIC 模块，与 Issue #63 原生三层动态快链共用同一套确定性 64 位哈希 `TypeId` 与全局 CAS 基础设施，交付 Release 可稳定复用的 WASM 分块能力。
2. **远期储备阶段（目前不做，零语法与零中端负担）**：
   - **RFC-0003、RFC-0004、RFC-0005 与 RFC-0007** 完整确立了「**前端语法 0 新增、中端 `Stage-1 Typed HIR` 100% 同构复用、后端按 `@view` 独立分流（流式 SSR HTML + 类 NSH 本机原生控件 `.kview` 字节码）、运行时 `SlotMap` 无闭包 Solid 2.0 信号与四级防重排重绘**」的闭环架构；
   - 由于视图表达完全建立在现有具名 `struct` 默认值、`..` 展开、切片与标准闭包之上，当前推进 P0 `Typed HIR` 与 WASM 分块无需预埋任何临时语法补丁，待主线稳定后可直接无损挂载独立 `view_backend` 与 `std/ui` 套件。
