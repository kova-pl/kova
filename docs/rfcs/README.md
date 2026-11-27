# Keel 架构演进提案（RFCs）目录与模块路线图

> **定位**：本目录存放面向 **Keel 后 v0.2 / v1.0 生态扩展** 的模块化架构征求意见稿（Request for Comments）。
> 所有提案均严守 **[Keel 设计总纲 (`docs/DESIGN_GOALS.md`)](../DESIGN_GOALS.md)** 与 **[Keel v1.0 世界分级模态 `MemManager` 内核规范 (`docs/design/v1-modal-kernel.md`)](../design/v1-modal-kernel.md)** 确立的五大第一性公理与 R1–R7 七条黄金法则——**绝不破坏无全局 GC 热路径、`.bmeta` 亚秒级 Early Cutoff、局部上下文可判定性以及 AI Agent 一等机器契约**。
>
> **当前排期边界（必读）**：
> - **近期推进（Active）**：**[RFC-0001](0001-wasm-backend-and-core-runtime.md)**、**[RFC-0002](0002-deterministic-wasm-chunking.md)**（WebAssembly 目标后端、`keel_rt_core` 拆分与确定性可复用 WASM 分块打包）以及 **[RFC-0006](0006-agent-first-debug-perf-observability.md)**（面向 AI Agent 的全栈 Debug、Perf 与线上动态交互观测架构）。
> - **远期规划储备（Planned · 当前不做）**：**[RFC-0003](0003-declarative-ui-syntax-desugaring.md)**、**[RFC-0004](0004-agent-first-ui-architecture.md)** 与 **[RFC-0005](0005-stateful-fast-refresh.md)**（声明式 UI 语法糖、双端 UI 框架与保状态快速刷新）仅作为架构前瞻与兼容性验证存档，确保编译器与 IR/WASM 演进提前预留干净切口，**现阶段不纳入开发排期**。

---

## 一、架构演进提案矩阵

| RFC 编号 | 标题 | 归属子系统 / 模块 | 当前状态 | 前置依赖与关联规范 |
| :--- | :--- | :--- | :--- | :--- |
| **[RFC-0001](0001-wasm-backend-and-core-runtime.md)** | WebAssembly 目标后端（`wasm32`/`wasm64`）、无 OS 核心运行时与跨模块 Stackless ABI | `keel_codegen` · `stage1` · `keel_rt_core` | **Active Draft**（近期推进） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) P0/P1 · [`coro-memory-tiers.md`](../design/coro-memory-tiers.md) |
| **[RFC-0002](0002-deterministic-wasm-chunking.md)** | 确定性可复用 WASM 分块打包、泛型单态化归属与零级联失效流式加载协议 | `keel_build` · `lldWasm` · `bmeta` · Loader | **Active Draft**（近期推进） | RFC-0001 · [`keel_v0.1_build_spec.md`](../keel_v0.1_build_spec.md) · Issue #63 |
| **[RFC-0003](0003-declarative-ui-syntax-desugaring.md)** | 面向 AI Agent 的声明式视图语法（尾随子块与词法隔离 `ui` 块）及零 IR 扩容脱糖 | `stage1/lexer` · `parser` · `fmt` · LSP | **Planned**（远期规划 · 目前不做） | [`keel_v0.1_grammar.md`](../keel_v0.1_grammar.md) · `include/keel/ir/ir.hpp` |
| **[RFC-0004](0004-agent-first-ui-architecture.md)** | 基于模态 `MemManager` 的 Agent-First 双端 UI 核心架构与 Headless 确定性仿真 | `ui.core` · `ui.layout` · `ui.render` · `ui.sim` | **Planned**（远期规划 · 目前不做） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7 · RFC-0001 · RFC-0003 |
| **[RFC-0005](0005-stateful-fast-refresh.md)** | 亚百毫秒级保状态快速刷新（Stateful Fast Refresh）与 `isolate` 崩溃不闪退恢复协议 | `keel_driver` · `std.meta` · Dev Host | **Planned**（远期规划 · 目前不做） | RFC-0002 · RFC-0004 · Issue #63 |
| **[RFC-0006](0006-agent-first-debug-perf-observability.md)** | 面向 AI Agent 的全栈 Debug、Perf 与线上动态交互观测架构 | `stage1` · `keel_codegen` · `keel_driver` · `keel_rt` · `keel-obsd` | **Active Draft**（近期推进） | [`DESIGN_GOALS.md`](../DESIGN_GOALS.md) · [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7 · [`keel_v0.1_compiler_abi_spec.md`](../keel_v0.1_compiler_abi_spec.md) |
| **[RFC-0007](0007-ai-guided-wasm-code-splitting.md)** | 基于真实交互轨迹的 AI 辅助 WASM 分块与源码改写 | `stage1` · `keel_codegen` · `keel_driver` · WASM loader | **Active Draft**（近期推进） | RFC-0002 |

---

## 二、模块依赖拓扑与阶段划分

```mermaid
flowchart LR
    V1["v1.0 模态内核 P0/P1<br/>(Typed HIR + 清除 handle:i64)"] --> RFC1["RFC-0001 [近期]<br/>WASM 后端 + keel_rt_core<br/>+ 跨包 Stackless ABI"]
    RFC1 --> RFC2["RFC-0002 [近期]<br/>确定性可复用 WASM 分块<br/>(CAS 复用 + importmap)"]
    RFC2 --> RFC7["RFC-0007 [近期]<br/>交互轨迹与 AI 辅助分块"]
    V02["v0.2 现状基线 (cc223b8)<br/>Crash v2 · rt_sim · C stats"] --> RFC6["RFC-0006 [近期]<br/>Agent-First Debug/Perf<br/>与线上动态交互观测"]
    V1 --> RFC6

    subgraph Future["远期规划储备（目前不做）"]
        RFC3["RFC-0003 [规划]<br/>声明式 UI 前端语法糖"]
        RFC4["RFC-0004 [规划]<br/>模态 UI 内核 + Headless 仿真"]
        RFC5["RFC-0005 [规划]<br/>双端保状态快速刷新"]
    end

    V1 -.-> RFC3
    RFC1 -.-> RFC4
    RFC3 -.-> RFC4
    RFC2 -.-> RFC5
    RFC4 -.-> RFC5
```

1. **当前焦点阶段（WASM 底座、可复用分块与 Agent-First Debug/Perf/观测闭环）**：
   - 随 v1.0 P0/P1 清理 `stage1`/`std` 64 位裸句柄假设，落地 **RFC-0001**，拆出纯内存/无栈协程核心库 `keel_rt_core`，打通 `lldWasm` 单包产物与跨模块 Stackless ABI；
   - 紧接落地 **RFC-0002**，将全程序合并 KIR 升级为按包/层组独立产出 PIC 模块，与 Issue #63 原生三层动态快链共用同一套确定性 64 位哈希 `TypeId` 与全局 CAS 基础设施，交付 Release 可稳定复用的 WASM 分块能力；
   - 并行推进 **RFC-0006**：Phase 0 立即基于 v0.2 现状交付双轨安全崩溃落盘、Release 行表内联解码、DST 反例缩减与确定性逻辑 `bench --json`，随后随 v1.0 P0–P2 依次合流 `ObsManifest`、四阶段 `perf-lock` 棘轮与零 STW 线上动态交互控制面。
2. **远期储备阶段（目前不做，仅锁定架构边界）**：
   - **RFC-0003 ~ RFC-0005** 已验证对现有中端 KIR、v1.0 模态内核及 RFC-0001/0002 分块 ABI 零冲突兼容；待编译器 v1.0 核心与 WASM 分块管线成熟稳定后，再按需评估启动。
