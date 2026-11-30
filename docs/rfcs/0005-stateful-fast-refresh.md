# RFC-0005：三路径亚百毫秒级保状态快速刷新（含免 LLVM 亚毫秒视图热刷）与 `isolate` 崩溃自愈协议

- **RFC 编号**：0005（修订版：整合独立视图后端免 LLVM 热刷与 `SlotMap` 信号状态迁移）
- **状态**：Historical（内容记录曾以可选 UI 栈实装并通过 v1.0 门禁；该可选栈及其 CMake switches 已在 `43380b1c` 移除）
- **归属模块**：`keel_driver`（历史 `keel-ui dev` 守护模式）、`stage1/view_backend`（历史）、`std.meta` (`comptime` 状态与信号图迁移器)、`keel_rt` (`dlopen` / `.kview` 热替换 + `std.err.isolate`)
- **前置与关联文档**：[RFC-0002（确定性 WASM 分块）](0002-deterministic-wasm-chunking.md)、[RFC-0004（无闭包信号与防重排管线）](0004-agent-first-ui-architecture.md)、[RFC-0008（同构 HIR 双轨分流与独立视图后端）](0008-split-view-backend-ssr-and-native-shell.md)、[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（R1 闭世界定理与 R7 `isolate`）、GitHub Issue #63（三层动态快链）

> **历史说明**：本提案曾随可选 UI 栈落地：`@state` `StateLayoutFingerprint`、`keel-ui dev` Path 0 免 LLVM 热刷（50 包 **P50 `1.95 ms` / P95 `2.17 ms`**）、Path A/B 状态迁移与回滚，以及 Redbox 的 `--agent-stream` JSONL 结构化诊断流。该可选 UI 栈及其 CMake switches 已在 `43380b1c` 移除；下文命令与 API 均保留为历史设计记录。

---

## 1. 背景与原生语言热重载的历史顽疾

快速刷新（Stateful Fast Refresh）直接决定了人类开发者与 AI Coding Agent 迭代验证界面的反馈速率。传统系统编程语言（C++ / Rust）在做桌面端热重载时长期受困于三大瓶颈：

1. **调个边距也要跑一遍 LLVM 与链接器**：即便只改了一个按钮的内边距或文案，纯原生方案（如 Native Shell 的纯 Rust 模式）也必须重新走完 LLVM 代码生成与二进制链接甚至重启整个进程，而混合方案为了获得毫秒级热更又被迫塞入一整个 QuickJS 虚拟机。
2. **状态结构体演进即段错误（ABI Drift Segfault）**：只要向业务状态或组件新增、删除或重排一个字段，旧堆内存偏移立即与新动态库指令错位，触发段错误闪退并丢失当前全部交互上下文。
3. **业务代码缺陷导致宿主窗口连坐闪退**：迭代中偶发的数组越界、除零或断言失败会直接杀死整个原生桌面窗口与 GPU/字体上下文，每次冷启动恢复耗时数秒。

依托 [RFC-0008](0008-split-view-backend-ssr-and-native-shell.md) 的**同构 HIR 双轨分流后端**、[`v1-modal-kernel.md`](../design/v1-modal-kernel.md) 的 **R1 `MutIsland` 闭世界定理**、**`comptime std.meta` 编译期反射** 与 **R7 `std.err.isolate`**，Keel 在单一语言无第三方脚本虚拟机的前提下，实现 **纯视图修改 `1–2ms` 免 LLVM 秒刷、改逻辑 `< 80ms` 原位热切、改结构体字段零崩溃迁移、业务 `trap` 窗口永不闪退** 的工业级热刷新体验。

---

## 2. 核心架构设计

### 2.1 常驻薄宿主 +「视图字节码 / 逻辑动态库」双通道热插拔

在历史 `keel-ui dev` 守护模式下，桌面原生宿主与 Web/SSR 开发宿主均将常驻底座与可热替换业务层物理分离：

```mermaid
flowchart LR
    Watch["keel-ui dev 增量守护<br/>(Stage-1 QuerySession；已移除)"] -->|"仅改 @view / Style (1-2ms 免 LLVM)"| VPatch["增量 .kview 视图包 / HTML+CSS 补丁"]
    Watch -->|"改普通业务 fn / 状态结构 (50-80ms)"| LPatch["单 CGU 编译 + 内嵌 LLD 快链<br/>(libapp_gen_N.dylib / chunk_gen_N.wasm)"]

    subgraph Host["常驻不重启薄宿主 (Dev Host Shell)"]
        Win["OS 原生窗口 (AppKit/Win32/GTK4) + ShapedTextCache"]
        RT["唯一共享 libkeel_rt (ChunkPool + 信号调度器)"]
        Island["持久 MutIsland[AppStore] + SlotMap 信号池"]
        Iso["std.err.isolate 故障隔离护栏"]
    end

    VPatch -->|"帧间静默点热替视图蓝图"| Host
    LPatch -->|"帧间静默点原子切换 Vtable / 迁移快照"| Host
```

- **常驻宿主（Host Shell）**：持久持有操作系统原生窗口、IME 输入上下文、`ShapedTextCache` 字体塑形缓存以及全局唯一的 `libkeel_rt_shared`（严格遵守 Issue #63 §2.2.1，杜绝线程局部存储分裂）。
- **双通道最小增量编译**：文件保存或 Agent 写入补丁后，`QuerySession` 精确比对变更符号类别——若变更仅落在 `@view` 或 `@pure` 样式函数内且未改变 `.bmeta` 状态结构体布局，直接旁路跳过整个 LLVM 与 LLD 阶段！

### 2.2 基于双轨后端与 R1 闭世界定理的三路径保状态协议

所有热替换操作严格在**两帧之间的静默安全点（Quiescent Point）**执行——此时无活跃渲染帧且无挂起在临界区的可变借用，根据 **R1 闭世界定理**，外部栈帧指向 `MutIsland[AppStore]` 内部的裸指针数量严格为 `0`。运行时按变更指纹自动分流三条路径：

| 热刷新路径 | 触发条件 | 编译与替换动作 | 端到端耗时与状态保留效果 |
| :--- | :--- | :--- | :--- |
| **路径 0：免 LLVM 纯视图/样式热刷（占界面调优 ~70%）** | 仅修改 `@view` 布局结构、`Props` 常量、`Style` 或静态文案；业务函数与状态结构体指纹未变 | **不唤醒 LLVM、不重链动态库**；`keel_view_backend` 直接重产 `.kview` 视图包（或 SSR/Web 模板与 CSS 差包），宿主对变更组件树执行增量 Re-bind | **`1–5ms` 瞬时生效**；`MutIsland` 与 `SlotMap` 中全部 `Signal[T]` 当前值、原生输入框光标选区及 `Scroll` 滚动偏移 100% 原位保留 |
| **路径 A：业务逻辑零拷贝原位热切（占逻辑调优 ~25%）** | 修改了事件回调、`update`、`memo` 派生逻辑或私有业务函数，但 `StateLayoutFingerprint` 完全未变 | 重编受影响单个 CGU 并经内嵌 LLD 快链出 `libapp_gen_N`（Web 端重链对应 `chunk_*.wasm`），**不触碰 `MutIsland` 任何内存字节**，原子切换函数表并重求值脏 `Memo` | **`50–90ms`**；全部持久业务状态、大集合、`Signal` 句柄池与无关在途协程 100% 零损耗保留 |
| **路径 B：结构化状态与信号图热迁移（占模型演进 ~5%）** | 新增、删除或重排了 `AppStore` 结构体字段或新增了 `Signal[T]` 槽位，`StateLayoutFingerprint` 改变 | 1. 粘性取消旧代际在途协程；<br/>2. 调用 `comptime std.meta.fields[T]` 自动合成的 `export_snapshot` 导出标量、容器与各具名 `Signal` 当前值；<br/>3. 重建新 `MutIsland` 并调用新库 `import_snapshot` 回填 | **`60–100ms`**；同名同类型字段与同名 `Signal[T]` 当前值精确继承，**新增字段/新 `Signal` 自动填入 Zig 风格纯默认值**，已删字段安全回收，零段错误 |

> **悬垂代际卸载保护**：旧代际动态库仅在其关联协程的侵入式 `cleanup_top` 清理链全部执行完毕、且热迁移中引用的静态只读字符串切片已通过 `evacuate` 拷入新岛后才执行 `dlclose`，100% 杜绝野函数指针与悬垂字面量读取。

### 2.3 基于 R7 `std.err.isolate` 的崩溃不闪退与 Agent 自动修复闭环

在历史 `keel-ui dev` 宿主中，每次执行业务事件回调、信号 Pull 重算与 `.kview` 帧提交均包裹在 `std.err.isolate` 净洁故障边界内：

1. **宿主窗口零闪退与状态回滚**：若新刷入的代码触发数组越界（`BoundsCheck`）、除零、整数溢出或显式 `panic`，`ErrorManager` 立即拦截故障并沿 `cleanup_top` 完成局部资源清理，自动回滚至上一帧完好的 `AppStore` 快照；原生桌面窗口保持存活并在顶层 `Overlay` 渲染内置诊断覆盖层（Redbox）。
2. **面向 AI Agent 的实时遥测流（历史 `keel-ui dev --agent-stream`；当前无等价命令）**：宿主同步将捕获的 `TrapInfo`（经 DWARF 5 与 `.kview` 源映射还原后的精确源码路径、行号、触发事件序列及当前组件层级栈）以单行结构化 JSON 推送至标准流 / MCP 套接字，使 AI Coding Agent 在百毫秒内读取真实崩溃现场并保存补丁自动自愈恢复。

---

## 3. 验收门禁（Acceptance Gates）

1. **免 LLVM 亚十毫秒视图热刷门禁**：在含 50 个包的中型桌面工程中修改某 `@view` 组件的 `Style` 间距、颜色与静态文本，验证历史 `keel-ui dev` 未触发任何 LLVM IR 代码生成与 LLD 链接，从文件保存到窗口完成 `MountBatch` 局部刷新的端到端耗时 **P95 `<= 10ms`**，且同页输入框焦点与信号计数值不丢失。
2. **状态与信号结构演进零崩溃门禁**：在应用运行且多个 `Signal` 处于非初始值、输入框持有文本时，向状态结构体插入带默认值的新 `Signal` 字段并删除旧字段，触发路径 B 热刷新后进程无崩溃（ASan 零告警），原有信号值与新增默认值均正确渲染。
3. **故障隔离自愈门禁**：向 `memo` 派生函数注入越界访问触发 `TrapInfo`，验证原生桌面窗口不退出并展示诊断 `Overlay`；修复代码保存后窗口自动消除红框并恢复故障前交互状态。
