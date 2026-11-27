# Keel 架构演进提案（RFCs）目录与模块路线图

> **定位**：本目录存放面向 **Keel 后 v0.2 / v1.0 生态扩展** 的模块化架构征求意见稿（Request for Comments）。
> 所有提案均严守 **[Keel 设计总纲 (`docs/DESIGN_GOALS.md`)](../DESIGN_GOALS.md)** 与 **[Keel v1.0 世界分级模态 `MemManager` 内核规范 (`docs/design/v1-modal-kernel.md`)](../design/v1-modal-kernel.md)** 确立的五大第一性公理与 R1–R7 七条黄金法则——**绝不破坏无全局 GC 热路径、`.bmeta` 亚秒级 Early Cutoff、局部上下文可判定性以及 AI Agent 一等机器契约**。
>
> **当前排期边界（必读）**：
> - **近期推进（Active）**：**[RFC-0001](0001-wasm-backend-and-core-runtime.md)** 与 **[RFC-0002](0002-deterministic-wasm-chunking.md)**（WebAssembly 目标后端、`keel_rt_core` 拆分与确定性可复用 WASM 分块打包）。
> - **远期与可选规划储备（Planned · 当前不做）**：**[RFC-0003](0003-declarative-ui-syntax-desugaring.md)**、**[RFC-0004](0004-agent-first-ui-architecture.md)**、**[RFC-0005](0005-stateful-fast-refresh.md)**（声明式 UI 语法糖、双端 UI 框架与保状态快速刷新）及 **[RFC-0006](0006-lightweight-js-backend.md)**（面向超小体积分发与零胶水互操作的轻量级 `js-esm` 目标后端）仅作为架构前瞻与语义边界存档，确保编译器与 IR/WASM 演进提前预留干净切口，**现阶段不抢占主线开发排期**。

---

## 一、WASM 分块、轻量 JS 目标与双端 UI 提案矩阵

| RFC 编号 | 标题 | 归属子系统 / 模块 | 当前状态 | 前置依赖与关联规范 |
| :--- | :--- | :--- | :--- | :--- |
| **[RFC-0001](0001-wasm-backend-and-core-runtime.md)** | WebAssembly 目标后端（`wasm32`/`wasm64`）、无 OS 核心运行时与跨模块 Stackless ABI | `keel_codegen` · `stage1` · `keel_rt_core` | **Active Draft**（近期推进） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) P0/P1 · [`coro-memory-tiers.md`](../design/coro-memory-tiers.md) |
| **[RFC-0002](0002-deterministic-wasm-chunking.md)** | 确定性可复用 WASM 分块打包、泛型单态化归属与零级联失效流式加载协议 | `keel_build` · `lldWasm` · `bmeta` · Loader | **Active Draft**（近期推进） | RFC-0001 · [`keel_v0.1_build_spec.md`](../keel_v0.1_build_spec.md) · Issue #63 |
| **[RFC-0003](0003-declarative-ui-syntax-desugaring.md)** | 面向 AI Agent 的声明式视图语法（尾随子块与词法隔离 `ui` 块）及零 IR 扩容脱糖 | `stage1/lexer` · `parser` · `fmt` · LSP | **Planned**（远期规划 · 目前不做） | [`keel_v0.1_grammar.md`](../keel_v0.1_grammar.md) · `include/keel/ir/ir.hpp` |
| **[RFC-0004](0004-agent-first-ui-architecture.md)** | 基于模态 `MemManager` 的 Agent-First 双端 UI 核心架构与 Headless 确定性仿真 | `ui.core` · `ui.layout` · `ui.render` · `ui.sim` | **Planned**（远期规划 · 目前不做） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7 · RFC-0001 · RFC-0003 |
| **[RFC-0005](0005-stateful-fast-refresh.md)** | 亚百毫秒级保状态快速刷新（Stateful Fast Refresh）与 `isolate` 崩溃不闪退恢复协议 | `keel_driver` · `std.meta` · Dev Host | **Planned**（远期规划 · 目前不做） | RFC-0002 · RFC-0004 · Issue #63 |
| **[RFC-0006](0006-lightweight-js-backend.md)** | 轻量级 JavaScript 目标后端（`js-esm`）架构与 `RelaxedJsProfile` 语义边界规范 | `stage1/js_codegen` · `keel_build` · `keel_rt.mjs` | **Planned / Optional**（候选规划） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) · RFC-0002 · `include/keel/ir/ir.hpp` |

---

## 二、模块依赖拓扑与阶段划分

```mermaid
flowchart LR
    V1["v1.0 模态内核 P0/P1<br/>(Typed HIR + 清除 handle:i64)"] --> RFC1["RFC-0001 [近期]<br/>WASM 后端 + keel_rt_core<br/>+ 跨包 Stackless ABI"]
    RFC1 --> RFC2["RFC-0002 [近期]<br/>确定性可复用 WASM 分块<br/>(CAS 复用 + importmap)"]

    subgraph Future["远期与可选规划储备（目前不做）"]
        RFC3["RFC-0003 [规划]<br/>声明式 UI 前端语法糖"]
        RFC4["RFC-0004 [规划]<br/>模态 UI 内核 + Headless 仿真"]
        RFC5["RFC-0005 [规划]<br/>双端保状态快速刷新"]
        RFC6["RFC-0006 [候选]<br/>轻量 js-esm 目标后端<br/>(KB 级摇树 + 零胶水互调)"]
    end

    V1 -.-> RFC3
    V1 -.-> RFC6
    RFC1 -.-> RFC4
    RFC2 -.->|"复用单态化归属与 64 位 TypeId"| RFC6
    RFC3 -.-> RFC4
    RFC2 -.-> RFC5
    RFC4 -.-> RFC5
```

1. **当前焦点阶段（WASM 底座与可复用分块）**：
   - 随 v1.0 P0/P1 清理 `stage1`/`std` 64 位裸句柄假设，落地 **RFC-0001**，拆出纯内存/无栈协程核心库 `keel_rt_core`，打通 `lldWasm` 单包产物与跨模块 Stackless ABI；
   - 紧接落地 **RFC-0002**，将全程序合并 KIR 升级为按包/层组独立产出 PIC 模块，与 Issue #63 原生三层动态快链共用同一套确定性 64 位哈希 `TypeId` 与全局 CAS 基础设施，交付 Release 可稳定复用的 WASM 分块能力。
2. **远期与可选储备阶段（目前不做，仅锁定架构与语义边界）**：
   - **RFC-0003 ~ RFC-0005**（双端声明式 UI 体系）与 **RFC-0006**（面向 `< 3 KB` NPM/Edge 零胶水分发的轻量 `js-esm` 后端及 `RelaxedJsProfile` 边界）均已验证对现有中端 KIR、v1.0 模态内核及 RFC-0002 分块归属法则零冲突兼容；待编译器 v1.0 核心与 WASM 分块管线成熟稳定后，再按需评估启动。
