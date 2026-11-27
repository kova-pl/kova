# RFC-0004：基于模态 `MemManager` 内核的 Agent-First 双端 UI 核心架构与 Headless 确定性仿真规范

- **RFC 编号**：0004
- **状态**：Planned / Deferred（远期规划储备 · 目前不做）
- **归属模块**：标准/官方 UI 套件 `ui.core`、`ui.layout`、`ui.render`、`ui.sim`、`ui.host_native`、`ui.host_wasm`
- **前置与关联文档**：[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（R1–R7 七条黄金法则）、[RFC-0001（WASM 后端）](0001-wasm-backend-and-core-runtime.md)、[RFC-0003（声明式视图语法）](0003-declarative-ui-syntax-desugaring.md)
- **后续依赖提案**：[RFC-0005（亚百毫秒级保状态快速刷新）](0005-stateful-fast-refresh.md)

> **排期状态说明（远期规划储备 · 目前不做）**：
> 本提案属于远期架构设计储备，旨在提前验证桌面/Web UI 生态与 Keel v1.0 模态内核、现有中端 KIR 及 WASM 分块 ABI（RFC-0001 / RFC-0002）的正交兼容性。**当前阶段不纳入研发实现排期**，待编译器核心与可复用 WASM 分块管线落地稳定后再行评估启动。

---

## 1. 背景：为什么主流 UI 框架对 AI Coding Agent 处处设障？

现有桌面与前端 UI 体系普遍存在三类高频引发 AI Agent 幻觉与返工的结构性缺陷：
1. **隐式状态与副作用级联（React Hooks / Signals）**：`useEffect` 依赖数组遗漏、陈旧闭包（Stale Closures）、隐式响应式图触发不可预测的重算循环，违背局部上下文可判定性。
2. **借用检查与所有权死锁（Rust GUI）**：在自引用控件树、焦点环与异步回调写回 UI 状态时，`< 'a >` 生命周期传染与 `Rc<RefCell<T>>` 运行期动态借用极易导致编译死胡同或运行期 Panic。
3. **昂贵且脆弱的视觉验证闭环**：Agent 修改界面后往往需要启动真实图形窗口、截图并调用高延迟多模态模型猜测布局是否错位，缺乏毫秒级确定性语义断言手段。

Keel 已锁定的 **v1.0 世界分级模态 `MemManager` 内核（R1–R7）** 与 **无染色结构化并发**，恰好能在语言底座层面一次性根除上述三类缺陷。

---

## 2. 核心架构设计

### 2.1 四层内存孤岛与 120Hz 零 GC 帧生命周期映射

将桌面/Web 应用中的所有内存严格映射至四个职责正交的 `MemManager` 世界，实现 **120Hz 渲染路径 0% GC 扫描、0 次零碎 `free`、0 悬垂指针**：

```mermaid
flowchart LR
    subgraph Persistent["跨帧持久态"]
        Frz["FrozenIsland[Theme / Assets]<br/>O(1) 冻结 · 主线程与光栅化线程零锁共享"]
        Mut["MutIsland[AppState]<br/>唯一持久业务根 + SlotMap[WidgetTag, State]<br/>(仅在 update 协程激活可写)"]
    end

    subgraph Ephemeral["单帧瞬态 (每帧 8.3ms 预算)"]
        Frm["Frame ArenaMgr (Scratch)<br/>承载 UiNode 视图树 · Flex/Grid 布局树 · DisplayList<br/>帧提交后 O(1) 整块复位"]
    end

    Mut -->|"m.with_ref (只读 ref AppState)"| Frm
    Frz -->|"ref frozen Theme"| Frm
```

1. **持久业务态（`MutIsland[AppState]` + `SlotMap[WidgetTag, T]`）**：
   - 应用状态唯一收口于 `MutIsland[AppState]`（长驻复杂编辑图如富文本 AST / 画布节点图可选配 R5 单岛静默 `LocalGcMgr`，仅在帧间空闲静默期增量清扫，绝不侵入渲染阶段）。
   - 需要双向引用、焦点链或滚动偏移缓存的有状态原生控件统一存入 `SlotMap[WidgetTag, WidgetState]`，向视图层仅暴露 8 字节纯值代际句柄 `Handle[WidgetTag]`。
2. **单帧瞬态视图与布局树（`Frame ArenaMgr`）**：
   - 每帧开始时切换 `with (mem: frame_arena)`，将 `AppState` 以 R2 通用只读超类 `ref AppState` 传入 `view()`；
   - 视图节点树、文本测量临时缓冲、Flex/Grid 几何盒与最终扁平化绘制指令列表（`RenderCommandBuf`）全部在线性 `Frame ArenaMgr` 中 bump 分配，提交宿主渲染后端后直接 $O(1)$ 复位指针。
3. **静态资源与样式表（`FrozenIsland`）**：
   - 主题令牌、图标矢量路径、多语言词典在初始化后执行 `freeze(move theme_island)`，以零原子计数开销在主线程、后台布局线程与 GPU 提交线程间自由共享。

### 2.2 编译器静态守护的 Typed MVU（Model-View-Update）契约

```keel
pub trait App {
    type State
    type Msg: Eq

    fn init() -> Self.State

    // 1. 纯渲染契约：编译器静态禁止 I/O 挂起与持久态篡改
    @no_suspend
    fn view(state: ref Self.State) -> UiNode

    // 2. 无染色事件流转：原生允许协程挂起查库/调接口，受粘性取消保护
    fn update(state: ref mut Self.State, msg: Self.Msg) -> Result[void, AnyError]
}
```

- **纯值消息 `Msg` 取代捕获闭包**：交互属性（`on_click: Msg`、`on_input: fn(String) -> Msg` 无捕获构造器）强制使用满足 `ModeCrossing` 与结构相等 `Eq` 的纯值枚举，而非捕获外部引用的闭包。收益有三：
  1. **零配置子树剪枝（Structural Memoization）**：前后两帧若组件输入参数与 `Msg` 相等（`old_props == new_props`），直接跳过整棵子树的 `view()` 展开与重排；
  2. **100% 可序列化回放**：任何用户操作序列本身就是一段纯数据流 `[]Msg`；
  3. **零生命周期逃逸报错**：Agent 永远不会写出捕获了帧临时引用的悬垂回调。
- **异步竞态天然免疫（R1 协程锚定 + R7 粘性电平取消）**：
  在 `update` 中可直接编写顺序式异步逻辑（如流式读取本地 LLM 响应或发起 HTTP 请求）。每个页面/模态框绑定独立的子 `TaskScope`；当用户切换路由或关闭弹窗时，作用域触发粘性取消（`canceled = 1`），所有在途异步 I/O 0ns 短路退出，绝不会向已销毁的视图写回脏状态。

### 2.3 双端统一渲染底座协议（Thin Render Backend ABI）

Keel UI 核心库用纯 Keel 实现状态调度、事件命中测试（Hit-Testing）、焦点管理、无障碍树合成与确定性 Flex/Grid 布局算法，仅在最底层通过紧凑的 `@repr(c)` 指令缓冲对接平台宿主：

| 平台目标 | 窗口、输入法（IME）与剪贴板宿主 | 绘制执行后端 | 二进制体积与特点 |
| :--- | :--- | :--- | :--- |
| **原生桌面（macOS / Win / Linux）** | 薄 C 绑定 `SDL3`（完整原生多语言 IME 合成与高分屏 DPI 事件） | 可插拔：`ThorVG` / `Skia`（C ABI 矢量绘制）或 `wgpu-native` | 120Hz 原生硬件合成，支持独立脱离浏览器的数 MB 级原生安装包 |
| **浏览器 Web（WASM 分块端）** | 极薄 `< 3 KB` JS 事件/IME 桥接器 | 双模式：Canvas2D / WebGPU 绘制指令流，或语义增量 DOM 后端 | 与 RFC-0002 结合，首屏数十 KB 秒开，100% 复用同一套业务源码 |

### 2.4 一等公民 Headless 确定性 UI 仿真（`ui.sim`）

结合 Keel 原生 `test.sim` 确定性仿真体系，内置无需图形服务器（X11/Wayland/Quartz）与无需浏览器的纯内存测试驱动 `SimWindow`：

```keel
test "checkout_flow_layout_and_cancel" {
    let mut sim = SimWindow.create[CheckoutApp](width: 1280, height: 800)
    try sim.click_by_role(.button, name: "提交订单")
    // 断言异步加载态视图与无障碍语义树，0 毫秒等待、0 截图开销：
    assert(sim.has_role(.progressbar))
    assert_eq(sim.frame_heap_allocs(), 0)
    assert(!sim.has_layout_overflow()) // 自动检测文本截断或父容器溢出！
}
```

- **AI Agent 闭环利器**：`SimWindow` 内置自动几何不变量检查器（检测子盒溢出父容器、可点击热区互相遮挡、对比度违规与空标签），直接向 Agent 输出精确到源码组件行号的 JSON 诊断，将 UI 调试速度提升两个数量级。

---

## 3. 验收门禁（Acceptance Gates）

1. **静态效应防呆门禁**：在 `App.view()` 中调用任何 `may_suspend` 函数或尝试向 `AppState` 写入，编译器 100% 在编译期拦截报错。
2. **120Hz 帧延迟门禁**：10,000 节点虚拟滚动列表与高频动画场景在原生桌面与 `wasm32` Release 下，单帧布局+指令生成 P99 耗时 `<= 1.5ms`，帧间持久堆增长为 `0 B`。
3. **双端像素/几何一致性门禁**：同一套 `App` 源码在 `SimWindow`、原生桌面与 WASM 宿主下输入相同 `[]Msg` 序列，产出的布局包围盒坐标与无障碍语义树 JSON 100% 一致。
