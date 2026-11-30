# RFC-0004：基于模态 `MemManager` 的无闭包 Solid 2.0 信号内核、四级防重排重绘管线与 Headless Trace 仿真规范

- **RFC 编号**：0004（修订版：融合无闭包惰性信号与分级防重排重绘渲染管线）
- **状态**：Historical（内容记录曾以可选 UI 套件实装并通过 v1.0 门禁；该可选栈及其 CMake switches 已在 `43380b1c` 移除）
- **归属模块**：标准/官方 UI 套件 `ui.reactive`、`ui.layout`、`ui.pipeline`、`ui.base`、`ui.sim`
- **前置与关联文档**：[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（R1–R7 七条黄金法则）、[RFC-0001（WASM 后端）](0001-wasm-backend-and-core-runtime.md)、[RFC-0003（零新语法显式视图模型）](0003-explicit-ui-model-and-agent-lints.md)、[RFC-0008（同构 HIR 双轨分流与独立视图后端）](0008-split-view-backend-ssr-and-native-shell.md)
- **后续依赖提案**：[RFC-0005（三路径亚百毫秒级保状态快速刷新）](0005-stateful-fast-refresh.md)、[RFC-0010（无头行为原语、编译期 AgentSchema 与跨端语义桥）](0010-agent-ui-behaviors-and-bridge.md)、[RFC-0011（原生优先全平台宿主与 Canvas/Shader/GpuView 三级渐进自绘）](0011-native-first-all-platform-hosts-and-self-drawing.md)

> **历史说明**：本提案曾随 Keel v1.0 作为可选模块化 UI 套件（`ui.*`）落地（无闭包 Solid 2.0 `SlotMap` 信号、7 个 `std/ui/base.keel` 无障碍控件、四级防重排管线与 `SimWindow`：10k 节点绘制 `0.042 µs`、布局 `0.875 µs`、0 堆分配），非 UI 服务端/CLI/WASM 工程零构建与零体积成本。该可选 UI 套件及其 CMake switches 已在 `43380b1c` 移除；下文命令与 API 均保留为历史设计记录。

---

## 1. 背景与架构演进：从“每帧全树重建”迈向“单次挂载 + 静态分级信号直刷”

主流跨平台与前端 UI 框架在面对复杂桌面工作台（如高频行情终端、多栏编辑器）与 AI Coding Agent 自动编写场景时，普遍受困于四类结构性瓶颈：

1. **全树重跑与虚拟 DOM Diff 税（React / 朴素每帧重建 MVU）**：当万级节点窗口中仅有一个单元格数值跳变时，自顶向下重跑视图函数或对比属性会产生无谓的 CPU 抖动；在本机保留模式原生控件（`AppKit` / `Win32` / `GTK 4`）与真实 DOM 上，最理想的更新复杂度应严格正比于实际变动槽位数 $O(\Delta)$，而非视图总节点数 $O(N)$。
2. **早期响应式系统的隐式副作用死锁（Solid 1.x / 未受限 Effect）**：传统JS 信号库每个派生节点均在 GC 堆上分配闭包，且允许在单个 `Effect` 内边隐式追踪读取、边写回其他信号，极易诱发 AI Agent 写出隐蔽的重算死循环。
3. **局部数据更新诱发全局重排与连坐重绘（Layout Thrashing & Layer Repaint）**：即便信号精准更新了单个文本节点，若缺少刚性重排隔离墙（Relayout Boundary）、动静图层分离（Repaint Boundary）与单向帧批处理，仍会触发整窗 Flexbox 重算与同层大面积无辜背景重绘。
4. **昂贵脆弱的视觉回归验证**：Agent 改完界面往往依赖起窗截图加多模态模型肉眼猜测，缺乏毫秒级断言“某次点击仅触发 1 条原生视图更新且 0 次多余重排”的确定性工具。

结合 **SolidJS 2.0 最新演进的读写分离惰性信号思想**、**Flutter / Blink / Zed GPUI 的重排重绘隔离算法** 以及 **Keel v1.0 世界分级模态 `MemManager` 内核（R1–R7）**，本提案确立 **「组件初始化只运行一次（Run-Once Blueprint）+ `SlotMap` 零闭包 Push-Pull 信号图 + 四级脏水位防重排管线 + 双线程 `MountBatch` 零阻塞提交」** 核心架构。

---

## 2. 四层模态内存孤岛与零闭包 Solid 2.0 信号内核（`ui.reactive`）

### 2.1 内存世界正交映射（120Hz 渲染路径 0% GC、0 堆闭包）

```mermaid
flowchart LR
    subgraph Persistent["跨帧持久态"]
        Frz["FrozenIsland[Theme / FontFallbacks]<br/>O(1) 冻结 · 引擎线程与 UI 主线程零锁共享"]
        Mut["MutIsland[AppStore]<br/>业务状态 + SlotMap 连续数组信号图<br/>(Signal / Memo / EffectSlot / OwnerScope)"]
    end

    subgraph Ephemeral["单帧提交瞬态 (Frame ArenaMgr)"]
        Frm["单帧线性 ArenaMgr<br/>承载增量布局盒 · 文本折行临时段 · MountBatch<br/>移交主线程后 O(1) 整块复位"]
    end

    Mut -->|"Pull 脏槽位 (ref 只读模态)"| Frm
    Frz -->|"ref frozen Theme"| Frm
```

1. **零堆闭包的 `SlotMap` 连续信号图**：
   - 所有 `Signal[T]`、`Memo[T]`、视图属性订阅槽 `BindingSlot` 与生命周期作用域 `OwnerScope` 均紧凑存储在 `MutIsland` 内部的 `SlotMap` 连续数组中，向组件层仅暴露 **8 字节纯值代际句柄**（`{ idx: u32, gen: u32 }`）。
   - 订阅依赖边采用定长结构体数组上的**侵入式双向索引链表**（与 `alien-signals` / Solid 2.0 核心同源），彻底消除传统 JS 信号框架成千上万个堆分配闭包对象与 GC 扫描停顿，CPU L1/L2 缓存局部性达到极致。
2. **组件只运行一次（Run-Once）与 `OwnerScope` 树级回收**：
   - 每个 `@view` 组件在挂载时仅执行一次以建立初始视图树并将显式 `Rx[T]` 槽位（见 [RFC-0003](0003-explicit-ui-model-and-agent-lints.md) §2.3）挂入对应信号链表；后续状态更新直接从信号跳至具体控件属性槽，**绝不重跑组件函数**。
   - 动态条件分支（`When`）与键值列表行（`Each`）各自持有独立的 `OwnerScope` 索引头；当分支卸载或列表行移除时，沿作用域单链表在 $O(K)$ 时间内一次性将内部注册的全部信号订阅边与关联子 `TaskScope` 退回空闲池，100% 杜绝悬垂刷新与监听器泄漏。

### 2.2 Push-Pull 惰性求值与 Glitch-Free 自动批处理

吸收 Solid 2.0 的双相调度模型，严格分离“标脏通知”与“派生求值”：

- **Push 阶段（写入时 0 计算）**：在事件回调或异步协程中调用 `sig.set(new_val)`（默认通过 `Eq` 比较，相等则直接短路）时，仅将直接下游标为 `Dirty`、传递下游标为 `MaybeDirty`，并将受影响的叶级视图绑定槽推入当前帧脏队列。同一事件内连续写入 20 次信号，仅产生位标记开销，自动合并为帧末 **1 次提交（Automatic Batching）**，天然消除菱形依赖中间态闪烁（Glitch-free）。
- **Pull 阶段（帧提交按需重算）**：帧提交开始时，仅对脏队列中实际挂载在可见树上的槽位向上回溯检验 `Memo` 链；若上游 `Memo` 重算后值未改变（如 `total_cents` 从 `101` 变为 `102`，但 `memo(|| total_cents.get() / 100)` 仍为 `1`），立即截断下游视图更新。

### 2.3 编译器静态守护的读写分离 `Effect` 与无染色 `AsyncSignal`

1. **强制两段式 `create_effect`（根除重算死循环）**：
   对齐 Solid 2.0 RC 将追踪读与副作用写彻底拆分的演进，Keel 在类型签名上利用模态引用静态锁死权限：
   ```keel
   pub fn create_effect[T: Eq](
       // 前半段：纯追踪读取，编译器静态强制 @no_suspend 且对状态只读，严禁篡改其他 Signal！
       compute: @no_suspend fn() -> T,
       // 后半段：非追踪执行，仅当前半段返回值发生变化时在独立未追踪作用域调用
       apply: fn(T) -> void,
   ) -> EffectHandle
   ```
2. **无染色一等异步信号 `AsyncSignal[T]` 与并发 Transition**：
   结合 Keel 无染色协程与 R7 粘性电平取消，`create_async` 在后台子 `TaskScope` 中拉取远程或磁盘数据；在 Transition 模式下，新路由或筛选条件的数据未就绪前界面保持响应旧完好快照（Deferred Commit，零白屏撕裂），若用户中途快速切换条件，前序在途协程自动 `0ns` 粘性取消。

---

## 3. 四级防重排重绘渲染管线与双线程 `MountBatch` 协议（`ui.pipeline`）

借鉴 Flutter（`RelayoutBoundary` / `RepaintBoundary` / `OffsetLayer`）、Chromium LayoutNG、Zed GPUI（`Layout -> Prepaint -> Paint`）及 Native Shell 的跨线程批处理经验，建立软硬协同的 120Hz 渲染流水线：

```mermaid
flowchart TD
    Dirty["脏信号槽队列 (Frame Commit 触发)"] --> Classify["按 RFC-0008 编译期静态标注的四级脏水位分流"]

    Classify -->|"Tier 0: transform / opacity / scroll"| T0["DIRTY_COMPOSITE<br/>0 重排 · 0 重绘 · 直改合成层矩阵"]
    Classify -->|"Tier 1: bg / color / border / shadow"| T1["DIRTY_PAINT<br/>0 重排 · 复用上帧 Bounds 重录所属 RepaintBoundary"]
    Classify -->|"Tier 2: 动态文本 / 尺寸 / 内外边距"| T2["DIRTY_LAYOUT<br/>沿父链止步于最近刚性 RelayoutBoundary 局部重排"]
    Classify -->|"Tier 3: When 分支 / Each 增删移动"| T3["DIRTY_TREE<br/>OwnerScope 卸载 + LIS 最小移动协调 + 局部重排"]

    T2 & T3 --> Pre["Prepaint 阶段：更新命中热区 Hitbox · 焦点环 · 滚动裁剪"]
    Pre & T1 & T0 --> Batch["打包单帧唯一 MountBatch 跨线程单跳移交 UI 主线程"]
```

### 3.1 编译期预证的「重排隔离墙（Relayout Boundary）」

当某叶节点发生 `DIRTY_LAYOUT` 变更（如计数器数字位数变化）时，若任由脏标记冒泡至根窗口，将导致昂贵的全树 Flexbox 重算。本架构实行**编译期静态预标 + 运行期即时截断**：
- 凡具有显式固定宽高、由父容器紧约束决定尺寸（`sizedByParent == true`，如占满剩余空间的 `flex: 1` 面板、滚动视口 `Scroll` / `VirtualList`）或脱离常规流（绝对定位 `Overlay`）的容器，由 [RFC-0008](0008-split-view-backend-ssr-and-native-shell.md) 视图后端在编译期直接标记为**刚性 `RelayoutBoundary`**（在 Web 端同步自动输出 CSS `contain: size layout`）。
- 内部子节点尺寸变动时，直接将该隔离墙节点入队执行子树内增量 Flex/Grid 布局，**冒泡在隔离墙处 100% 原地终止**，使万级节点复杂界面中的局部文本跳变布局开销稳定在 `< 0.05ms`。

### 3.2 动静分离「重绘隔离层（RepaintBoundary）」与文本塑形缓存

1. **自动与显式 `RepaintBoundary`**：滚动视口、高频动画节点，以及视图后端静态识别出的“高频信号节点紧邻大面积纯静态兄弟子树”边界，自动提升为独立图层（自绘后端对应独立保留式 `DisplayList` / 离屏缓存纹理；桌面原生后端对应独立 `CALayer` / `DirectComposition` 视觉层；Web 后端对应 `contain: paint`）。平移或局部闪烁时，静态复杂背景 **0 次重绘复用**。
2. **LRU 文本塑形缓存（`ShapedTextCache`）**：针对桌面 UI 头号 CPU 瓶颈（CoreText / DirectWrite / HarfBuzz 字形塑形与折行计算），引擎线程维护按 `(24B String 内容指纹, FontKey, 字号, 宽度约束桶)` 索引的塑形结果缓存；只要容器缩放未跨过实际折行边界，直接 $O(1)$ 复用已计算的包围盒与字形序列（Glyph Runs）。

### 3.3 防 Layout Thrashing 单向流水线与「UI 主线程零等待」铁律

1. **语法级根除强制同步重排（Layout Thrashing）**：框架不提供类似浏览器 `el.offsetWidth` 的任意时刻阻塞式几何回读 API，彻底消灭“改样式—读宽高—再改样式”引发的单帧十余次推翻重排。需要依据容器最终像素尺寸绘制的自定义图表（`Canvas`），统一在布局敲定后的 `Prepaint / Paint` 回调参数中接收只读 `Bounds`。
2. **双线程解耦与原生动画直驱**：
   - **引擎线程（Engine Thread）**：运行业务逻辑、Push-Pull 信号图、文本塑形缓存与增量 Flex/Grid 布局，每帧结束生成唯一一份扁平二进制 **`MountBatch`**（仅含实际变化的增删移动与属性差量）单跳发送给主线程；
   - **平台 UI 主线程（Main Thread）**：单次应用 `MountBatch` 更新原生视图，并基于系统帧时钟（`CADisplayLink` / 系统合成器时钟）以 **120Hz 独立驱动声明式弹簧/阻尼/关键帧动画（`Anim[f32]`）与滚动联动（`scroll_value`）**。主线程**永不等待逻辑线程**——纵使逻辑线程正在处理重负载任务，列表惯性滚动、手势拖拽与过渡动画依然保持满帧丝滑。

---

## 4. 一等公民 Headless 确定性仿真与 `--trace` 操作计量（`ui.sim`；历史 `keel-ui sim --trace`）

内置无需显示器、无需窗口服务器（X11/Wayland/Quartz）与无需浏览器的纯内存测试引擎 `SimWindow`，在 Linux CI 或本地毫秒级运行与真机 100% 相同的信号图、增量布局与 `MountBatch` 管线：

```keel
test "order_row_toggle_is_paint_only_with_single_op" {
    let mut sim = SimWindow.mount(OrderApp.init_mock(1000), Viewport { w: 1280, h: 800 })
    sim.clear_trace()

    try sim.click_by_role(Role.Option, name: "订单 #1005")

    // 1. 精确性能退化门禁（对标 NSH 的 `--trace` 指令计量）：勾选单行仅产生 1 条背景色更新指令，且 0 节点重排！
    assert_eq(sim.last_commit_mount_ops(), 1)
    assert_eq(sim.last_commit_relayout_nodes(), 0)
    assert_eq(sim.frame_heap_allocs(), 0)

    // 2. 自动几何与无障碍不变量检查（免截图、免多模态模型猜测）：
    assert(!sim.has_layout_overflow())
    assert(!sim.has_overlapping_hitboxes())
}
```

---

## 5. 验收门禁（Acceptance Gates）

1. **细粒度 $O(\Delta)$ 更新门禁**：在挂载 10,000 个节点的复杂仪表盘基准中，更新单个叶节点 `Signal[i64]`（位于刚性 `RelayoutBoundary` 内），单次帧提交耗时 `<= 0.15ms`、`MountBatch` 指令条数严格为 `1`，持久堆增长为 `0 B`。
2. **静态效应与无泄漏门禁**：在 `create_effect` 的 `compute` 闭包内尝试写入任何 `Signal` 100% 编译报错；反复切换 `When` 分支与增删 `Each` 列表 10,000 次后，`SlotMap` 活跃订阅槽位数与初始基线严格一致（零监听器泄漏）。
3. **跨后端布局与语义一致性门禁**：同一套应用在 `SimWindow`、本机桌面原生宿主与 Web/SSR 端执行相同交互序列，产出的元素包围盒与无障碍角色树 100% 一致。
