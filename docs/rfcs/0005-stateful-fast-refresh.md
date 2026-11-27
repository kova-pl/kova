# RFC-0005：亚百毫秒级保状态快速刷新（Stateful Fast Refresh）与 `isolate` 崩溃不闪退恢复协议

- **RFC 编号**：0005
- **状态**：Planned / Deferred（远期规划储备 · 目前不做）
- **归属模块**：`keel_driver` (`keelc dev` 守护模式)、`std.meta` (`comptime` 状态迁移器)、`keel_rt` (`dlopen` / WASM 模块热替换 + `std.err.isolate`)
- **前置与关联文档**：[RFC-0002（确定性 WASM 分块）](0002-deterministic-wasm-chunking.md)、[RFC-0004（模态 UI 架构）](0004-agent-first-ui-architecture.md)、[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（R1 闭世界定理与 R7 `isolate`）、GitHub Issue #63（三层动态快链）

> **排期状态说明（远期规划储备 · 目前不做）**：
> 本提案属于远期架构设计储备，旨在提前验证桌面/Web UI 生态与 Keel v1.0 模态内核、现有中端 KIR 及 WASM 分块 ABI（RFC-0001 / RFC-0002）的正交兼容性。**当前阶段不纳入研发实现排期**，待编译器核心与可复用 WASM 分块管线落地稳定后再行评估启动。

---

## 1. 背景与原生语言热重载的历史顽疾

快速刷新（Fast Refresh / Stateful Hot Reload）是决定桌面与前端 UI 开发体验（以及 AI Agent 实时预览验证效率）的胜负手。然而现有原生系统语言（C++ / Rust）通过 `dlopen` 做热重载时一直困于两大死穴：

1. **结构体布局演进即崩溃（ABI Drift Segfault）**：只要开发者或 Agent 给 `AppState` 新增、删除或重排了一个字段，旧堆内存中的指针偏移立刻与新动态库指令错位，触发立即段错误闪退，丢失全部当前界面交互上下文。
2. **代码缺陷导致宿主连坐闪退**：开发迭代中难免写出数组越界、除零或断言失败；传统原生进程一旦 panic/abort，整个桌面窗口连同 GPU 上下文直接销毁，每次重启耗时数秒。

依托 Keel 的 **`.bmeta` Early Cutoff + CGU 分片缓存 + 内嵌 LLD 共享库快链（Issue #63）**，叠加上 **R1 `MutIsland` 闭世界定理、`comptime std.meta` 编译期结构化反射与 R7 `std.err.isolate`**，Keel 能够在原生桌面与 Web WASM 双端实现 **端到端 `50–120ms` 延迟、改状态结构体也不崩、业务 `trap` 窗口永不闪退** 的工业级快速刷新。

---

## 2. 核心架构设计

### 2.1 常驻微内核宿主 + 可热插拔业务插件双进程/沙箱分离

在 `keelc dev` 模式下，应用自动按 Issue #63 的三层动态架构拆分运行：

```mermaid
flowchart LR
    Watch["keelc dev 增量守护<br/>(Stage-1 QuerySession + CGU Cache + 内嵌 LLD)"] -->|"50-100ms 产出新 dylib / wasm"| Host

    subgraph Host["常驻不重启薄宿主 (Dev Host Shell)"]
        Win["OS 窗口 + GPU 上下文 + 字体缓存"]
        RT["唯一共享 libkeel_rt (ChunkPool + 调度器)"]
        Island["持久 MutIsland[AppState]"]
        Iso["std.err.isolate 故障隔离护栏"]
    end

    subgraph Plugin["可热替换业务层 (libapp_gen_N.dylib / chunk_gen_N.wasm)"]
        Vtable["HotAppVtable<br/>{ layout_fp, view_fn, update_fn, export_snapshot, import_snapshot }"]
    end

    Host <-->|"静默点原子切换 Vtable"| Plugin
```

- **常驻宿主（Host Shell）**：持有原生操作系统窗口、IME 状态、GPU 设备纹理缓存以及全局唯一的 `libkeel_rt_shared`（严格遵守 Issue #63 §2.2.1，杜绝 `KEEL_THREAD_LOCAL` 分裂）。
- **热插拔业务层**：每次文件保存或 AI Agent 写入补丁后，`keelc dev` 仅重编受影响的单个 CGU 分片并链出带代际号的 `libapp_gen_N.{dylib,so,dll}`（Web 端则增量重链对应 `chunk_<name>.<hash>.wasm` 并通过 WebSocket 推送 HMR 消息）。

### 2.2 基于 R1 闭世界定理与 `std.meta` 的双路径状态保持协议

热替换严格在**两帧之间的静默安全点（Quiescent Point）**执行——即当前帧 `view()` 已退出、且活跃 `update` 未处于临界区。根据 [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) **R1 闭世界定理**，此时栈帧与外部容器中指向 `MutIsland[AppState]` 内部的裸指针数量**数学保证严格为 `0`**，唯一入口即为 `island.root`！

编译器为 `keelc dev` 入口自动通过 `comptime meta.fields[T]`（已实装于 `we57_pos_meta_builder.keel`）递归计算 `StateLayoutFingerprint` 并合成快照迁移函数，运行时自动分流两条路径：

| 热刷新场景 | 触发条件 | 执行动作与耗时 | 状态保留效果 |
| :--- | :--- | :--- | :--- |
| **路径 A：零拷贝原位热切（占日常修改 ~90%）** | 修改了 `view()` 样式/布局、`update()` 逻辑或私有函数，`StateLayoutFingerprint` 完全未变 | **不触碰 `MutIsland` 任何内存字节**，直接原子替换 `HotAppVtable` 函数指针并触发立即重绘（耗时 **`< 1ms`**） | 100% 原位零损耗保留（含大数组、句柄池与在途任务） |
| **路径 B：结构化演进热迁移（增删改 `AppState` 字段）** | 新增、删除或重排了 `AppState` 及其嵌套纯值结构体的字段，`StateLayoutFingerprint` 改变 | 1. 取消旧代际在途挂起协程；<br/>2. 调用旧库 `export_snapshot(island.root)` 序列化至临时缓冲；<br/>3. 销毁旧 `MutIsland`，调用新库 `import_snapshot` 在新岛构建新 `AppState`（耗时 **`1–5ms`**） | 同名同类型字段精确回填；**新增字段自动填入 Zig 风格结构体纯默认值**；已删字段安全丢弃，彻底告别 Segfault |

> **悬垂代际卸载保护**：旧动态库仅在其关联的在途协程 `cleanup_top` 全部跑完、且无残留常量字符串切片（`STATIC_LITERAL` 在热迁移时由 `evacuate` 归一化拷入新岛）后才执行 `dlclose`，100% 杜绝卸载旧代码段引发的野指令指针跳转。

### 2.3 基于 R7 `std.err.isolate` 的崩溃不闪退与 Agent 自动修复闭环

在 `keelc dev` 宿主中，每一次调用插件的 `update()` 与 `view()` 均包裹在 `std.err.isolate` 净洁故障边界内：

1. **宿主窗口零闪退**：若新刷入的代码触发数组越界（`BoundsCheck`）、整数溢出（`Overflow`）或显式 `panic`，`ErrorManager` 拦截故障并沿 `cleanup_top` 完成局部清理，自动回滚至上一帧已知完好的 `AppState` 快照，窗口保持存活并在顶部渲染内置诊断覆盖层（Redbox Overlay）。
2. **面向 AI Agent 的实时遥测流（`keelc dev --agent-stream`）**：
   宿主立即将捕获的 `TrapInfo`（经 DWARF 5 符号化后的源码文件路径、行号、触发消息序列 `last_msgs` 与组件栈）以单行 JSON 事件推送到开发标准流 / MCP 套接字，供 AI Coding Agent 秒级读取真实崩溃现场并再次保存热刷修复。

---

## 3. 验收门禁（Acceptance Gates）

1. **亚百毫秒端到端热刷新门禁**：在含 50 个包的中型 UI 工程中修改单个页面组件的 `view()` 布局，从源码落盘到窗口完成新帧绘制的端到端壁钟耗时（含增量检查、单 CGU 编译、LLD 动态快链与函数表热切）**P95 `<= 100ms`**。
2. **结构体演进零崩溃门禁**：在应用运行且输入框持有文本、计数器处于非零状态时，向 `AppState` 插入带默认值的新字段并删除旧字段，触发热刷新后进程无崩溃（ASan 零告警），原有字段值与新增默认值均正确渲染。
3. **故障隔离自愈门禁**：向 `view()` 注入越界访问触发 `TrapInfo`，验证宿主窗口不退出并展示诊断层；随后修复越界代码保存，窗口在 `< 100ms` 内自动恢复正常渲染且保留故障前状态。
