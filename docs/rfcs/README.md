# Keel 架构演进提案（RFCs）目录与模块路线图

> **定位**：本目录存放面向 **Keel 后 v0.2 / v1.0 生态扩展** 的模块化架构征求意见稿（Request for Comments）。
> 所有提案均严守 **[Keel 设计总纲 (`docs/DESIGN_GOALS.md`)](../DESIGN_GOALS.md)** 与 **[Keel v1.0 世界分级模态 `MemManager` 内核规范 (`docs/design/v1-modal-kernel.md`)](../design/v1-modal-kernel.md)** 确立的五大第一性公理与 R1–R7 七条黄金法则——**绝不破坏无全局 GC 热路径、`.bmeta` 亚秒级 Early Cutoff、局部上下文可判定性以及 AI Agent 一等机器契约**。

---

## 一、桌面/Web 双端 UI 与可复用分块 WASM 提案矩阵

围绕「**以 AI Agent 为默认第一代码作者，构建兼具原生性能、亚百毫秒级保状态热刷新与原生 JS 级按需分块流式加载的桌面/Web 应用生态**」，按编译器、构建链接器、前端语法、UI 运行时与开发工具链五个正交模块拆分为 **RFC-0001 至 RFC-0005**：

| RFC 编号 | 标题 | 归属子系统 / 模块 | 状态 | 前置依赖与关联规范 |
| :--- | :--- | :--- | :--- | :--- |
| **[RFC-0001](0001-wasm-backend-and-core-runtime.md)** | WebAssembly 目标后端（`wasm32`/`wasm64`）、无 OS 核心运行时与跨模块 Stackless ABI | `keel_codegen` · `stage1` · `keel_rt_core` | Draft | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) P0/P1 · [`coro-memory-tiers.md`](../design/coro-memory-tiers.md) |
| **[RFC-0002](0002-deterministic-wasm-chunking.md)** | 确定性可复用 WASM 分块打包、泛型单态化归属与零级联失效流式加载协议 | `keel_build` · `lldWasm` · `bmeta` · Loader | Draft | RFC-0001 · [`keel_v0.1_build_spec.md`](../keel_v0.1_build_spec.md) · Issue #63 |
| **[RFC-0003](0003-declarative-ui-syntax-desugaring.md)** | 面向 AI Agent 的声明式视图语法（尾随子块与词法隔离 `ui` 块）及零 IR 扩容脱糖 | `stage1/lexer` · `parser` · `fmt` · LSP | Draft | [`keel_v0.1_grammar.md`](../keel_v0.1_grammar.md) · `include/keel/ir/ir.hpp` |
| **[RFC-0004](0004-agent-first-ui-architecture.md)** | 基于模态 `MemManager` 的 Agent-First 双端 UI 核心架构与 Headless 确定性仿真 | `ui.core` · `ui.layout` · `ui.render` · `ui.sim` | Draft | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7 · RFC-0001 · RFC-0003 |
| **[RFC-0005](0005-stateful-fast-refresh.md)** | 亚百毫秒级保状态快速刷新（Stateful Fast Refresh）与 `isolate` 崩溃不闪退恢复协议 | `keel_driver` · `std.meta` · Dev Host | Draft | RFC-0002 · RFC-0004 · Issue #63 |

---

## 二、模块依赖拓扑与推荐落地顺序

```mermaid
flowchart LR
    V1["v1.0 模态内核 P0/P1<br/>(Typed HIR + 清除 handle:i64)"] --> RFC1["RFC-0001<br/>WASM 后端 + keel_rt_core<br/>+ 跨包 Stackless ABI"]
    RFC1 --> RFC2["RFC-0002<br/>确定性可复用 WASM 分块<br/>(CAS 复用 + importmap)"]
    V1 --> RFC3["RFC-0003<br/>声明式 UI 前端语法糖<br/>(0 IR 节点新增)"]
    RFC1 --> RFC4["RFC-0004<br/>模态 UI 内核 + 帧级 Arena<br/>+ Headless 确定性单测"]
    RFC3 --> RFC4
    RFC2 --> RFC5["RFC-0005<br/>双端保状态快速刷新<br/>(MutIsland 快照 + isolate)"]
    RFC4 --> RFC5
```

1. **阶段一（底座解耦，与 v1.0 P0/P1 同向合流）**：落地 **RFC-0001**，在清理 `stage1`/`std` 64 位裸句柄假设的同时，拆出纯内存/无栈协程核心库 `keel_rt_core`，打通 `lldWasm` 单包产物与跨模块 Stackless ABI。
2. **阶段二（分块复用与前端视图表达并行推进）**：
   - 后端构建侧落地 **RFC-0002**，将全程序合并 KIR 升级为按包/层组独立产出 PIC 模块，与 Issue #63 原生三层动态快链共用同一套确定性 `TypeId` 与全局 CAS 基础设施；
   - 前端语法侧独立落地 **RFC-0003**，在不触碰中端 IR 与 LLVM 代码生成器的前提下交付声明式 UI 语法糖、幂等格式化与 LSP 补全。
3. **阶段三（双端 UI 运行时与热刷新闭环）**：落地 **RFC-0004** 与 **RFC-0005**，打通原生桌面（`SDL3` + GPU/矢量后端）与浏览器 WASM 双端渲染指令协议、Headless 确定性测试以及 `< 100ms` 保状态快速刷新。
