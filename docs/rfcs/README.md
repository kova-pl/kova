# Keel 架构演进提案（RFCs）目录与模块路线图

> **定位**：本目录存放面向 **Keel v1.0 生态扩展** 的模块化架构规范（Request for Comments）。
> 所有提案均严守 **[Keel 设计总纲 (`docs/DESIGN_GOALS.md`)](../DESIGN_GOALS.md)** 与 **[Keel v1.0 世界分级模态 `MemManager` 内核规范 (`docs/design/v1-modal-kernel.md`)](../design/v1-modal-kernel.md)** 确立的五大第一性公理与 R1–R7 七条黄金法则——**绝不破坏无全局 GC 热路径、`.bmeta` 亚秒级 Early Cutoff、局部上下文可判定性以及 AI Agent 一等机器契约**。
>
> **当前排期状态（已全部纳入研发路线图）**：
> - **已实装 / 收尾集成（Implemented / Integrating）**：**[RFC-0001](0001-wasm-backend-and-core-runtime.md)**、**[RFC-0002](0002-deterministic-wasm-chunking.md)**（WebAssembly 后端、裁剪微核与确定性静态分块）、**[RFC-0006](0006-agent-first-debug-perf-observability.md)**（Agent-First 全栈 Debug、Perf 与线上动态观测）以及 **[RFC-0007](0007-ai-guided-wasm-code-splitting.md)**（基于真实交互轨迹的 AI 辅助 WASM 分块与 `--apply-plan` 改写）。
> - **已立项推进（Active Design -> Phased Rollout）**：**[RFC-0003](0003-explicit-ui-model-and-agent-lints.md)**、**[RFC-0004](0004-agent-first-ui-architecture.md)**、**[RFC-0005](0005-stateful-fast-refresh.md)** 与 **[RFC-0008](0008-split-view-backend-ssr-and-native-shell.md)**（原 PR #67 的 `0007`，合入时顺延编号为 `0008` 以避免与 `0007-ai-guided-wasm-code-splitting.md` 冲突）——零新语法显式 UI 模型、`SlotMap` 无闭包 Solid 2.0 信号与四级防重排管线、同构 HIR 双轨分流独立视图后端（流式 SSR HTML 与本机原生控件 `.kview`）以及三路径保状态快速刷新。作为可选模块化能力独立交付，确保非 UI 项目零编译与零体积税。

---

## 一、架构演进提案矩阵

| RFC 编号 | 标题 | 归属子系统 / 模块 | 当前状态 | 前置依赖与关联规范 |
| :--- | :--- | :--- | :--- | :--- |
| **[RFC-0001](0001-wasm-backend-and-core-runtime.md)** | WebAssembly 目标后端（`wasm32`/`wasm64`）、无 OS 核心运行时与跨模块 Stackless ABI | `keel_codegen` · `stage1` · `keel_rt_core` | **Implemented**（已实装） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) P0/P1 · [`coro-memory-tiers.md`](../design/coro-memory-tiers.md) |
| **[RFC-0002](0002-deterministic-wasm-chunking.md)** | 确定性可复用 WASM 分块打包、泛型单态化归属与零级联失效流式加载协议 | `keel_build` · `lldWasm` · `bmeta` · Loader | **Implemented**（已实装） | RFC-0001 · [`keel_v0.1_build_spec.md`](../keel_v0.1_build_spec.md) · Issue #63 |
| **[RFC-0003](0003-explicit-ui-model-and-agent-lints.md)** | 面向 AI Agent 编写与人类审阅的零新语法显式视图模型、跨平台属性契约与静态整洁度门禁 | `std/ui` · `stage1/fmt` · `lint` · `sema_json` | **Active**（设计评审与排期实现） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) 公理 1 · [`keel_v0.1_grammar.md`](../keel_v0.1_grammar.md) |
| **[RFC-0004](0004-agent-first-ui-architecture.md)** | 基于模态 `MemManager` 的无闭包 Solid 2.0 信号内核、四级防重排重绘管线与 Headless Trace 仿真 | `ui.reactive` · `ui.pipeline` · `ui.base` · `ui.sim` | **Active**（设计评审与排期实现） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7 · RFC-0003 · RFC-0008 |
| **[RFC-0005](0005-stateful-fast-refresh.md)** | 三路径亚百毫秒级保状态快速刷新（含免 LLVM 亚毫秒视图热刷）与 `isolate` 崩溃自愈协议 | `keel_driver` · `view_backend` · `std.meta` · Dev Host | **Active**（设计评审与排期实现） | RFC-0002 · RFC-0004 · RFC-0008 · Issue #63 |
| **[RFC-0006](0006-agent-first-debug-perf-observability.md)** | 面向 AI Agent 的全栈 Debug、Perf 与线上动态交互观测架构 | `stage1` · `keel_codegen` · `keel_driver` · `keel_rt` · `keel-obsd` | **Implemented**（收尾集成中） | [`DESIGN_GOALS.md`](../DESIGN_GOALS.md) · [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7 · [`keel_v0.1_compiler_abi_spec.md`](../keel_v0.1_compiler_abi_spec.md) |
| **[RFC-0007](0007-ai-guided-wasm-code-splitting.md)** | 基于真实交互轨迹的 AI 辅助 WASM 分块与源码改写 | `stage1` · `keel_codegen` · `keel_driver` · WASM loader | **Implemented**（已实装） | RFC-0002 |
| **[RFC-0008](0008-split-view-backend-ssr-and-native-shell.md)** | 同构 `Typed HIR` 双轨分流、独立视图后端（流式 SSR HTML 与本机原生控件 `.kview`）及模态沙箱 | `stage1/view_backend` · `keel_rt` · `ui.host_*` | **Active**（设计评审与排期实现） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) P0 · RFC-0002 · RFC-0003 · RFC-0004 |

---

## 二、模块依赖拓扑与阶段划分

```mermaid
flowchart LR
    V1["v1.0 模态内核 P0-P2<br/>(Stage-1 Typed HIR + 24B German String)"] --> RFC1["RFC-0001 [已实装]<br/>WASM 后端 + keel_rt_core<br/>+ 跨包 Stackless ABI"]
    RFC1 --> RFC2["RFC-0002 [已实装]<br/>确定性可复用 WASM 分块<br/>(CAS 复用 + pack-base)"]
    RFC2 --> RFC7["RFC-0007 [已实装]<br/>真实交互轨迹 + AI 辅助分块<br/>(--apply-plan + 净收益门禁)"]
    V1 --> RFC6["RFC-0006 [已实装]<br/>Agent-First Debug/Perf<br/>+ rt_obs_stub + keel-obsd"]

    subgraph UI["UI 与双端渲染主线（零新语法 · 独立可选模块）"]
        RFC3["RFC-0003 [已立项]<br/>零新语法显式 Props 视图<br/>+ AI 整洁度 Lint/Fmt 门禁"]
        RFC8["RFC-0008 [已立项]<br/>同构 HIR 双轨分流独立视图后端<br/>(流式 SSR HTML + 本机原生 .kview)"]
        RFC4["RFC-0004 [已立项]<br/>SlotMap 无闭包 Solid 2.0 信号<br/>+ 四级防重排管线 + SimWindow Trace"]
        RFC5["RFC-0005 [已立项]<br/>三路径保状态快速刷新<br/>(1-5ms 免 LLVM 视图热刷 + isolate)"]
    end

    V1 -->|"共享同一套 Typed HIR 与 .bmeta"| RFC3
    V1 -->|"按 @view 出口分轨"| RFC8
    RFC3 --> RFC8
    RFC3 --> RFC4
    RFC8 --> RFC4
    RFC2 -->|"Web 按需恢复与分块热刷"| RFC8
    RFC2 --> RFC5
    RFC4 --> RFC5
    RFC8 -->|"路径 0 免 LLVM 热刷"| RFC5
```

1. **已落地底座（v1.0 内核 + RFC-0001 / 0002 / 0006 / 0007）**：
   - 完成世界分级模态 `MemManager` 内核、24B German `String` 统一值 ABI、裁剪微核 WASM（L0 `<= 8 KB` gzip）与 `pack-base` 外部静态包、Agent-First Debug/Perf/线上观测与 mTLS `keel-obsd`，以及带首载净收益门禁的 AI WASM 分块改写。
2. **新立项双端 UI 与渲染主线（RFC-0003 / 0004 / 0005 / 0008）**：
   - 先完成架构设计评审与接口契约锁定，随后按「**RFC-0003 显式视图模型与 Lint/Fmt** $\to$ **RFC-0004 零闭包信号与防重排/`SimWindow` 内核** + **RFC-0008 双轨视图后端（SSR HTML + `.kview` 本机宿主/沙箱）** $\to$ **RFC-0005 三路径热刷新与 `isolate` 自愈**」分波次并行落地，全程严守 0 词法/语法扩容与非 UI 工程零开销原则。
