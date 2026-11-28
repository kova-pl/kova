# Keel 架构演进提案（RFCs）目录与模块全景

> **定位**：本目录存放面向 **Keel v1.0 生态扩展** 的模块化架构规范（Request for Comments）。
> 所有提案均严守 **[Keel 设计总纲 (`docs/DESIGN_GOALS.md`)](../DESIGN_GOALS.md)** 与 **[Keel v1.0 世界分级模态 `MemManager` 内核规范 (`docs/design/v1-modal-kernel.md`)](../design/v1-modal-kernel.md)** 确立的五大第一性公理与 R1–R7 七条黄金法则——**绝不破坏无全局 GC 热路径、`.bmeta` 亚秒级 Early Cutoff、局部上下文可判定性以及 AI Agent 一等机器契约**。
>
> **交付状态（RFC-0001 至 RFC-0008 全部 8 项已实装并通过 v1.0 门禁；RFC-0010 至 RFC-0011 为设计定稿待实装；RFC-0012 v2 契约与 Track A/B/C/D 参考实现已对齐）**：
> - **WebAssembly 与分块链（Implemented）**：**[RFC-0001](0001-wasm-backend-and-core-runtime.md)**（WASM 后端、`keel_rt_core`、2,754 B gz `rt_wasm_math.o` 与 WASI Preview 2）、**[RFC-0002](0002-deterministic-wasm-chunking.md)**（确定性静态分块、`pack-base` 与 SRI）以及 **[RFC-0007](0007-ai-guided-wasm-code-splitting.md)**（真实交互轨迹与带净收益门禁的 `--apply-plan` 源码改写）。
> - **全栈 Debug / Perf / 线上观测与离线形式化猎虫**：**[RFC-0006](0006-agent-first-debug-perf-observability.md)**（Implemented：`keelc build --timings` Chrome Trace、Crash Packet v2 离线符号化与独立 mTLS TLS 1.3 `keel-obsd` 集群守护进程）与 **[RFC-0012 v2](0012-observability-guided-why3-hunting.md)**（Active Draft：统一 `TraceV1`/`VCV1`/`ResultV1`/`ProofArtifactV1` 契约、直接 Z3 SMT-LIB2 与 Why3 `.mlw` 双后端、`program`/bounded `trace` 双范围、真实轨迹归一化预测性并发猎虫与内容寻址 proof cache）。
> - **双端 UI 与独立视图后端（Implemented · CMake Opt-in `-DKEEL_ENABLE_UI_SIM=ON -DKEEL_ENABLE_VIEW_BACKEND=ON`）**：**[RFC-0003](0003-explicit-ui-model-and-agent-lints.md)**（`std/ui/`、规范化 `fmt`、5 项 `keelc lint` UI 门禁与 Stage-1 `@view fn` 派发）、**[RFC-0004](0004-agent-first-ui-architecture.md)**（无闭包 Solid 2.0 `SlotMap` 信号、7 个 `std/ui/base.keel` 无障碍控件、四级防重排管线与 `SimWindow`）、**[RFC-0005](0005-stateful-fast-refresh.md)**（`keelc dev` 三路径热刷、Path 0 免 LLVM 50 包 P50 `1.95 ms` 与 Redbox `--agent-stream` JSONL）以及 **[RFC-0008](0008-split-view-backend-ssr-and-native-shell.md)**（`ViewHIR v1`、`.kview` `KVW1` 校验、流式 SSR、`keel-ui-resume.mjs`、`Ed25519` `.kviewpkg` 沙箱及 macOS / Win32 / Linux GTK4 原生宿主）。非 UI 工程零编译与零体积税。
> - **Agent 双向闭环行为原语与「原生优先 + 三级自绘」全平台架构（Active Draft）**：**[RFC-0010](0010-agent-ui-behaviors-and-bridge.md)**（`SelectorHandle` $O(1)$ 键值窄扇出、可寻址虚拟时钟 `UiClock`、`HumanFocus`/`AgentFocus` 非抢占双焦点、五大 `std.ui.behaviors` 状态机、`KVW1` `AGNT` 描述段、`AgentPolicy` 双盲防猜解以及跨全端 `snapshot`·`query`·`act`、`undo_source` 与 `keelc ui verify` 闭环）与 **[RFC-0011](0011-native-first-all-platform-hosts-and-self-drawing.md)**（对齐 NSH 与 Expo Exact：`Author > Platform > CSS Default` 零破绽原生组件优先、引擎线程一次系统排版、`Canvas`·`Shader`·`GpuView` 三级按需自绘、`Hatch` 公开 API 舱口、后台免抢焦点验证与 Tier 0 `Web/macOS/Win` $\to$ Tier 1 `Linux/Android/iOS` 全平台宿主）。

---

## 一、架构演进提案矩阵

| RFC 编号 | 标题 | 归属子系统 / 模块 | 当前状态 | 前置依赖与关联规范 |
| :--- | :--- | :--- | :--- | :--- |
| **[RFC-0001](0001-wasm-backend-and-core-runtime.md)** | WebAssembly 目标后端（`wasm32`/`wasm64`）、无 OS 核心运行时与跨模块 Stackless ABI | `keel_codegen` · `stage1` · `keel_rt_core` | **Implemented**（已实装） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) P0/P1 · [`coro-memory-tiers.md`](../design/coro-memory-tiers.md) |
| **[RFC-0002](0002-deterministic-wasm-chunking.md)** | 确定性可复用 WASM 分块打包、泛型单态化归属与零级联失效流式加载协议 | `keel_build` · `lldWasm` · `bmeta` · Loader | **Implemented**（已实装） | RFC-0001 · [`keel_v0.1_build_spec.md`](../keel_v0.1_build_spec.md) · Issue #63 |
| **[RFC-0003](0003-explicit-ui-model-and-agent-lints.md)** | 面向 AI Agent 编写与人类审阅的零新语法显式视图模型、跨平台属性契约与静态整洁度门禁 | `std/ui` · `stage1/fmt` · `lint` · `sema_json` | **Implemented**（已实装） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) 公理 1 · [`keel_v0.1_grammar.md`](../keel_v0.1_grammar.md) |
| **[RFC-0004](0004-agent-first-ui-architecture.md)** | 基于模态 `MemManager` 的无闭包 Solid 2.0 信号内核、四级防重排重绘管线与 Headless Trace 仿真 | `ui.reactive` · `ui.pipeline` · `ui.base` · `ui.sim` | **Implemented**（已实装） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7 · RFC-0003 · RFC-0008 |
| **[RFC-0005](0005-stateful-fast-refresh.md)** | 三路径亚百毫秒级保状态快速刷新（含免 LLVM 亚毫秒视图热刷）与 `isolate` 崩溃自愈协议 | `keel_driver` · `view_backend` · `std.meta` · Dev Host | **Implemented**（已实装） | RFC-0002 · RFC-0004 · RFC-0008 · Issue #63 |
| **[RFC-0006](0006-agent-first-debug-perf-observability.md)** | 面向 AI Agent 的全栈 Debug、Perf 与线上动态交互观测架构 | `stage1` · `keel_codegen` · `keel_driver` · `keel_rt` · `keel-obsd` | **Implemented**（已实装） | [`DESIGN_GOALS.md`](../DESIGN_GOALS.md) · [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7 · [`keel_v0.1_compiler_abi_spec.md`](../keel_v0.1_compiler_abi_spec.md) |
| **[RFC-0007](0007-ai-guided-wasm-code-splitting.md)** | 基于真实交互轨迹的 AI 辅助 WASM 分块与源码改写 | `stage1` · `keel_codegen` · `keel_driver` · WASM loader | **Implemented**（已实装） | RFC-0002 |
| **[RFC-0008](0008-split-view-backend-ssr-and-native-shell.md)** | 同构 `Typed HIR` 双轨分流、独立视图后端（流式 SSR HTML 与本机原生控件 `.kview`）及模态沙箱 | `stage1/view_backend` · `keel_rt` · `ui.host_*` | **Implemented**（已实装） | [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) P0 · RFC-0002 · RFC-0003 · RFC-0004 |
| **[RFC-0010](0010-agent-ui-behaviors-and-bridge.md)** | 面向 Agent 双向闭环的无头行为原语、编译期 `AgentSchema`、可寻址时钟验证与跨端语义桥规范 | `std/ui` · `stage1/view_backend` · `lint` · `ui.sim` · `ui.agent` | **Active Draft**（待实装） | [`DESIGN_GOALS.md`](../DESIGN_GOALS.md) §一.3 · RFC-0003 · RFC-0004 · RFC-0005 · RFC-0006 · RFC-0008 |
| **[RFC-0011](0011-native-first-all-platform-hosts-and-self-drawing.md)** | 对齐 NSH 与 Expo Exact 的「原生优先 + 三级渐进自绘」全平台架构（Tier 0/Tier 1）规范 | `ui_host` · `std/ui` · `stage1` · `keel_driver` | **Active Draft**（待实装） | RFC-0003 · RFC-0004 · RFC-0005 · RFC-0008 · RFC-0010 |
| **[RFC-0012 v2](0012-observability-guided-why3-hunting.md)** | 可观测证据驱动的 `program`/bounded `trace` 双范围验证、Z3/Why3 双后端与并发轨迹预测猎虫 | `stage1` · `std/verify` · `keel_driver` · `keel_obs` · `scripts/obs_hunt` | **Active Draft**（v2 契约冻结 · Track A/B/C/D 参考实现已对齐） | [`DESIGN_GOALS.md`](../DESIGN_GOALS.md) §一.3 · [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7 · RFC-0006 · RFC-0007 |

---

## 二、模块依赖拓扑与架构分层

```mermaid
flowchart LR
    V1["v1.0 模态内核<br/>(Stage-1 Typed HIR + 24B German String)"] --> RFC1["RFC-0001 [Implemented]<br/>WASM 后端 + keel_rt_core<br/>+ 跨包 Stackless ABI"]
    RFC1 --> RFC2["RFC-0002 [Implemented]<br/>确定性可复用 WASM 分块<br/>(CAS 复用 + pack-base + SRI)"]
    RFC2 --> RFC7["RFC-0007 [Implemented]<br/>真实交互轨迹 + AI 辅助分块<br/>(--apply-plan + 净收益门禁)"]
    V1 --> RFC6["RFC-0006 [Implemented]<br/>Agent-First Debug/Perf<br/>+ --timings + mTLS keel-obsd"]
    RFC6 --> RFC12["RFC-0012 v2 [Active Draft]<br/>program/trace 双范围<br/>+ Z3/Why3 双后端<br/>+ proof cache 与轨迹猎虫"]

    subgraph UI["原生优先全平台 UI 与 Agent 双向闭环主线（零新语法 · Opt-in 独立模块）"]
        RFC3["RFC-0003 [Implemented]<br/>std/ui + 规范化 fmt<br/>+ 5 项 UI Lint 门禁"]
        RFC8["RFC-0008 [Implemented]<br/>ViewHIR v1 + .kview KVW1<br/>(流式 SSR + 视图字节码/沙箱)"]
        RFC4["RFC-0004 [Implemented]<br/>SlotMap 无闭包 Solid 2.0 信号<br/>+ 四级防重排管线 + SimWindow"]
        RFC5["RFC-0005 [Implemented]<br/>keelc dev 三路径保状态热刷<br/>(Path 0 P50 1.95ms + Redbox)"]
        RFC10["RFC-0010 [Active Draft]<br/>std.ui.behaviors + UiClock<br/>+ KVW1 AGNT + 跨端语义桥"]
        RFC11["RFC-0011 [Active Draft]<br/>原生组件优先 Tier 0/1 宿主<br/>+ Canvas/Shader/GpuView 自绘"]
    end

    V1 -->|"共享同一套 Typed HIR 与 .bmeta"| RFC3
    V1 -->|"按 @view 出口分轨"| RFC8
    RFC3 --> RFC8
    RFC3 --> RFC4
    RFC8 --> RFC4
    RFC2 -->|"Web 按需恢复与分块热刷"| RFC8
    RFC2 --> RFC5
    RFC4 --> RFC5
    RFC8 -->|"Path 0 免 LLVM 热刷"| RFC5
    RFC3 & RFC4 & RFC8 --> RFC10
    RFC6 -.->|"@sensitive 双盲 + 本地 MCP"| RFC10
    RFC5 -.->|"Path 0 热替 AGNT 与 GPU 场景"| RFC10
    RFC4 & RFC8 & RFC10 -->|"MountBatch v2 + 无头状态机 + AI 协同层"| RFC11
```

1. **核心与 WASM / 观测与形式化反刍底座（v1.0 内核 + RFC-0001 / 0002 / 0006 / 0007 / 0012）**：
   - 世界分级模态 `MemManager` 内核、24B German `String` 统一值 ABI、裁剪微核 WASM（`keel_rt_core + std_core` L0 **`7,544 B` gz** `<= 8 KB` 预算）与 `pack-base` + SRI、Agent-First Debug/Perf/线上观测与 mTLS `keel-obsd`、带首载净收益门禁的 AI WASM `--apply-plan` 分块改写（真实冷包首载 gzip **-51.4%**），以及由编译器/轨迹证据生成统一 `VCV1`、直接 Z3 本地验证与 Why3 CI 复核、内容寻址 proof cache 和 bounded concurrency witness 构成的长周期纠偏闭环（[RFC-0012 v2](0012-observability-guided-why3-hunting.md)）。
2. **原生优先全平台 UI 与 Agent 双向闭环主线（RFC-0003 / 0004 / 0005 / 0008 已实装 + RFC-0010 / 0011 待实装，Opt-in `-DKEEL_ENABLE_UI_SIM=ON -DKEEL_ENABLE_VIEW_BACKEND=ON` 按需启用）**：
   - 零新语法显式视图模型与 `keelc lint` 门禁、无闭包 `SlotMap` Solid 2.0 信号与 `SimWindow`（10k 节点绘制 **`0.042 µs`**、布局 **`0.875 µs`**）、`ViewHIR v1` 流式 SSR（1,000 节点 **`31.17 µs` 无键 / `45.83 µs` 有键，0 堆分配**）+ `keel-ui-resume.mjs`（**`3,463 B` gz**）+ Ed25519 `.kviewpkg` 沙箱、`keelc dev` Path 0 免 LLVM 热刷（50 包 **P50 `1.95 ms` / P95 `2.17 ms`**），以及面向 Agent 构建/自检与运行态人机共居的无头行为原语库、编译期 `AgentSchema` 语义桥（RFC-0010）与对齐 NSH 与 Expo Exact 覆盖 Tier 0（Web DOM/SSR / macOS `AppKit` / Windows `Win32+D2D+DComp`）至 Tier 1（Linux `GTK4` / Android 原生视图 / iOS `UIKit`）的原生优先宿主与 `Canvas`·`Shader`·`GpuView` 三级自绘体系（RFC-0011）。
