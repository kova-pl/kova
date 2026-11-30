# RFC-0010：面向 Agent 双向闭环的无头行为原语、编译期 `AgentSchema`、可寻址时钟验证与跨端语义桥规范

- **RFC 编号**：0010
- **状态**：Historical（设计记录 · 依赖的可选 UI 栈及其 CMake switches 已在 `43380b1c` 移除）
- **归属模块**：历史 `std/ui`（`reactive.keel`, `rx.keel`, `base.keel`, 新增 `controller.keel`, `action.keel`, `clock.keel`, `command_reg.keel`, `behaviors/*.keel`, `agent.keel`, `history.keel`）、`stage1/`（`ui_view_hir.keel`, `sema_json.keel`）、`keel_driver`（`src/driver/lint_tool.hpp` 新增 `W1225`–`W1227`，历史 `keel-ui` 工具链）、`view_backend/`（`include/keel/view_backend/view_hir.hpp`, `kview_wire.hpp`, `kview_verifier.cpp`）、`ui/`（`include/keel/ui/sim_window.hpp`）、`ui_host/`（Tier 0 `macos`/`win32`/`web` 与 Tier 1 `gtk4`/`android`/`ios` 语义桥适配）与 `std/wasm/loader/keel-ui-resume.src.mjs`（WebMCP 适配）；上述可选 UI 栈已在 `43380b1c` 移除
- **前置与关联文档**：[`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md)（§一.3 AI Agent 一等机器契约与 §一.4 库作者高上限/业务防呆）、[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（公理 1 局部上下文可判定性与 R1–R7 七条黄金法则）、[RFC-0003（零新语法显式视图模型与 5 项 UI Lint）](0003-explicit-ui-model-and-agent-lints.md)、[RFC-0004（无闭包 Solid 2.0 信号与四级防重排管线）](0004-agent-first-ui-architecture.md)、[RFC-0005（三路径保状态快速刷新）](0005-stateful-fast-refresh.md)、[RFC-0006（`@sensitive` 双盲隐私与 mTLS `keel-obsd`）](0006-agent-first-debug-perf-observability.md)、[RFC-0008（`ViewHIR v1`、`.kview` `KVW1` 流式 SSR 与原生宿主/沙箱）](0008-split-view-backend-ssr-and-native-shell.md)
- **协同演进提案**：[RFC-0011（对齐 NSH 与 Expo Exact 的原生优先全平台宿主与三级渐进自绘架构）](0011-native-first-all-platform-hosts-and-self-drawing.md)

---

## 1. 背景与代码库现状审计：从「单向渲染底座」迈向「开发态与运行态人机同构双闭环」

在一个真正的 AI 时代 UI 框架中，Agent 与 UI 的关系绝不仅仅是“用大模型生成几行界面代码”或“让外部 Agent 截屏猜坐标点按钮”，而是必须同时打通生命周期的两大闭环：

1. **开发与验证闭环（Agent-as-Builder）**：让 AI Coding Agent 以极低上下文半径、零语法幻觉组装出符合无障碍与平台交互规范的复杂控件，并通过**免 `sleep()` 的确定性虚拟时钟（Seekable Clock）**与跨平台几何/主题/性能体检器自我闭环验证自己写出的界面（解决 Agent 写 UI“只管生成、从不肉眼与交互自检”的最大顽疾）；
2. **人机共居运行闭环（Agent + Human Co-Habitation）**：让编译产出的软件天然具备**“面向人类的 120Hz 视图树 + 面向 Agent 的零爬取语义动作桥”双模接口**——Agent 免截屏、低 Token、不抢占人类输入法焦点地读写界面状态与虚拟化大表，人类对敏感动作拥有幽灵预演（Ghost Preview）、强制审批门禁与按源外科手术式撤销（`undo_source(.Agent)`）的绝对控制权。

核查当前 `main` 基线（`3af626f`），[RFC-0003](0003-explicit-ui-model-and-agent-lints.md)、[RFC-0004](0004-agent-first-ui-architecture.md)、[RFC-0005](0005-stateful-fast-refresh.md) 与 [RFC-0008](0008-split-view-backend-ssr-and-native-shell.md) 已完成显式视图语法边界、无闭包 `SlotMap` 信号图、四级防重排管线、`ViewHIR v1` / `.kview` `KVW1` 双轨后端及桌面宿主的交付，但在**交互行为原语层、确定性验证驱动层与运行时人机共居语义桥层**仍存在四处结构性缺口：

1. **`std/ui/base.keel` 仍停留在首帧静态快照骨架，缺少键值窄扇出与可组合无头行为积木**：
   - `std/ui/base.keel:102, 260, 349, 444` 中，`Button`、`Menu`、`Tabs`、`Tree` 对动态状态仍调用 `.peek_once()` 读取首帧初始快照（如 `props.selected_index.peek_once()`），尚未接入运行期细粒度槽位更新；
   - `std/ui/reactive.keel:26-29` 仅定义 `NODE_SIGNAL`、`NODE_MEMO`、`NODE_EFFECT`、`NODE_BINDING` 四类节点，缺少**键值收敛选择器（Key-Narrowed Selector）**——在万行列表或树控件中，若高亮或单选键从 `k1` 移至 `k2`，基于普通 `Memo` 广播会触发 $O(N)$ 行比较而非 $O(1)$ 双行精准直刷；
   - 缺少正交的无头行为状态机（漫游焦点、非抢占式双焦点协同、浮层分层关闭与焦点归还链、模糊/重音折叠列表检索、虚拟化数据源协议、表单禁用/只读级联），导致 AI Agent 在编写自定义复合组件（如命令面板、多步向导、看板、日期选择器）时只能退回裸写底层点击与键盘处理，极易遗漏焦点陷阱、IME 组合态保护与无障碍角色映射。
2. **交互事件缺少因果溯源（Causal Provenance）、纯值拒绝回执、统一命令表与一等异步动作状态机**：
   - `std/ui/props.keel:15, 117` 与 `std/ui/base.keel:15, 29, 59` 中，交互槽位仅为裸 `Option[fn() -> void]` 或 `Option[fn(i64) -> void]`，既无法区分变更是来自人类鼠标/键盘、快捷键、程序内部同步还是外部 AI Agent，也无法自动汇聚为类似 Zed GPUI 的焦点作用域快捷键表与 `Cmd+K` 命令面板；
   - [RFC-0003](0003-explicit-ui-model-and-agent-lints.md) §3.2 的 `ui-non-void-handler`（`src/driver/lint_tool.hpp:2067-2080`，`W1222`）正确禁止了同步阻塞 UI 主线程的 `on_* -> bool` 回调，但尚未提供编译期证明零阻塞的同步纯校验槽位（向调用端返回明确拒绝原因），也缺少绑定受控虚拟时钟管理异步任务 `pending` 防连点、`1000ms` 延迟无障碍播报与局部 `error` 保活的 `UiAction` 抽象。
3. **缺少编译期零爬取的运行时 Agent 语义桥、双盲安全策略、非抢占焦点与按源选择性回滚**：
   - `include/keel/ui/sim_window.hpp:78-84` 目前仅提供测试期 `click_by_role(Role, name)` 与全树 `accessibility_tree_json()`；在含多标签页、万行虚拟表格、行内菜单与确认弹窗的真实管理界面上，Agent 若依赖无障碍树全量读取与逐次模拟点击，单任务往往消耗 15–20 次工具调用与数十万上下文 Token，且操作时会打断人类正在输入的文本框与输入法组字；
   - 业界最新无头组件实践（如 Vercel `@ui-sdk/core` 与 W3C `WebMCP`）证明：通过组件级 `snapshot` / `query` / `act` 三工具语义桥，可将复杂设置页操控收敛至 **2 次工具调用、降低约 90% Token 开销**；但受限于 TypeScript 运行时类型擦除与扁平 DOM，其实现被迫在浏览器运行期塞入数千行 DOM 可见性遍历、表格行文本启发式猜测、手写重复字符串 Schema 以及跨 `await` 手动包裹 `withSource` 的胶水代码；
   - Keel 拥有单源权威的 **`Stage-1 Typed HIR`**、`.bmeta` 精确字节布局、无染色协程 `ScopedSlot` 以及同构的 `ViewHIR` 双轨后端，天然可以在**编译期静态生成零猜测的 `AgentSchema`**，在运行期实现 **0 次 DOM 爬取、0 行重复 Schema 手写、0 次跨挂起点溯源丢失**，并一次性贯通 `SimWindow`、Tier 0（Web / macOS / Windows）与 Tier 1（Linux / Android / iOS）全端宿主（平台宿主渲染细节详见 [RFC-0011](0011-native-first-all-platform-hosts-and-self-drawing.md)）。
4. **缺少面向 Coding Agent 闭环自检的可寻址虚拟时钟与一键多维体检驱动器**：
   - 以 Expo Exact 与 Longbridge NSH 为代表的新一代 Agent-Native 框架证明：必须将定时器、防抖与过渡动画收归**确定性可寻址时钟（`clock +ms` / `clock settle`）**，并提供单命令全矩阵验证（`verify`：亮暗主题、动态字号溢出、热区重叠与挂载指令预算），才能让 Coding Agent 在无人值守下交付零视觉残缺的生产级多端应用。

---

## 2. 设计目标与克制边界

### 2.1 设计目标

1. **严守零新语法与非 UI 工程零负担红线**：`stage1/lexer.keel`、`stage1/parser.keel` 与 `include/keel/ir/ir.hpp` **0 新增语法产生式、0 新增中端 IR 节点**；未启用 UI 模块的服务端、CLI 与基础 WASM 产物保持 **0 字节体积增量与 0 毫秒编译损耗**（守护 B6 `69.95 KiB` 与 WASM L0 `7,544 B` gz 基线）。
2. **守护 `.bmeta` Early Cutoff 与 Path 0 亚毫秒热刷**：组件内部拓扑、标签路径与安全策略描述符仅编码进 `ViewHIR`、`.kview` 可选 `AGNT` 段与 `.sema.json`，**绝不写入跨包 `.bmeta`**；修改 `@view` 内部文案、`AgentPolicy` 或行上下文时，100% 命中 [RFC-0005](0005-stateful-fast-refresh.md) Path 0 免 LLVM 快速刷新（50 包工程 P50 `<= 2.5 ms`）。
3. **无闭包 $O(1)$ 键值窄扇出、虚拟化数据透视与正交行为原语库**：在 `MutIsland` `SlotMap` 中提供零堆分配的 `SelectorHandle` 键值倒排选择器与 `Live` 瞬态直写槽位；构建纯 Keel 编写的五大无头行为引擎（`focus`、`popup`、`listbox`、`disclosure`、`form`）、统一命令注册表 `CommandRegistry`、受控时钟 `UiClock` 与强类型 `Controller` 契约，消除 `std/ui/base.keel` 的静态 `.peek_once()` 局限。
4. **协程自动穿透因果溯源、双焦点零抢占、双盲隐私防猜解与全端同构语义桥**：利用模态协程上下文自动传递 `ChangeSource`，隔离人类物理焦点（`HumanFocus`）与 Agent 虚拟操作通道（`AgentFocus`），结合 [RFC-0006](0006-agent-first-debug-perf-observability.md) `@sensitive` 静态强制联动四态 `AgentPolicy`，交付跨 `SimWindow`、Tier 0（Web WebMCP / macOS / Windows）与 Tier 1（Linux / Android / iOS）行为 100% 一致的 `snapshot` / `query` / `act` 三工具协议、`History.undo_source` 选择性回滚及提案中的 `keelc ui verify` 确定性验证闭环（从未实装；依赖栈已移除）。

### 2.2 明确非目标（克制边界）

1. **不绑定特定视觉主题或重型 CSS 运行时**：`std.ui.behaviors` 与 `std.ui.base` 仅负责交互状态机、焦点流、键盘协议、无障碍语义与 `Style` 原子令牌映射，各平台原生组件呈现、引擎侧一次排版与三级渐进自绘层交由 [RFC-0011](0011-native-first-all-platform-hosts-and-self-drawing.md) 分层承载。
2. **不在 UI 库内耦合大模型推理客户端**：`std.ui.agent` 仅产出标准工具 JSON Schema 并确定性执行 `snapshot` / `query` / `act` 请求，不内置特定厂商 LLM HTTP 客户端或提示词循环。
3. **不妥协 `ui-non-void-handler`（`W1222`）主线程零阻塞铁律**：不恢复任何允许在同步事件回调中弹窗等待或阻塞 I/O 并返回布尔值的反模式；同步合法性拦截统一走编译期强约束的 `@pure @no_alloc @no_suspend` 校验函数。

---

## 3. 核心架构一：键值窄扇出信号、受控时钟、因果变更协议与无头行为原语库

### 3.1 模块单向依赖分层（Downward-Only DAG）

对标现代无头行为库的分层纪律并结合 Keel 包隔离检查，标准 UI 套件内部严格实行自底向上的单向导入（由 `keelc check` 与 `lint` 静态锁死，禁止反向或跨组件私有耦合）：

```mermaid
flowchart TD
    K["Layer 0: std/ui/{rx, style, platform, props, clock}<br/>(句柄 · 脏水位常量 · Style/平台契约 · 可寻址虚拟时钟 UiClock)"]
    R["Layer 1: std/ui/{reactive, controller, action, command_reg}<br/>(SlotMap 信号图 · SelectorSlot O(1) 窄扇出 · ChangeMeta · UiAction · 焦点命令表)"]
    B["Layer 2: std/ui/behaviors/{focus, popup, listbox, disclosure, form}<br/>(纯 Keel 无头交互状态机 · 双焦点协同 · 虚拟数据源协议 · 100% 可单测)"]
    C["Layer 3: std/ui/base<br/>(Select / Combobox / Command / Dialog / Menu / Tabs / Tree / DataTable / Field)"]
    P["Layer 4: std/ui/{observe, agent, history}<br/>(页面级实例注册表 · snapshot/query/act 语义桥 · 按源撤销与幽灵预演)"]
    H["Layer 5: 全端宿主适配 (协同 RFC-0011)<br/>(SimWindow · Web WebMCP · macOS/Win32/Linux MCP · iOS AppIntents / Android AppFunctions)"]

    K --> R --> B --> C --> P --> H
```

### 3.2 `ReactiveGraph` 扩展：`NODE_SELECTOR` $O(1)$ 键值窄扇出与 `Live` 瞬态直写

为解决大集合单选、多选与键盘高亮移动时的扇出放大问题，在 `std/ui/reactive.keel` 的 `MutIsland` 连续池中新增第 5 类反应式节点 **`NODE_SELECTOR: u8 = 4`** 与瞬态直写绑定：

```keel
package std.ui

pub struct SelectorHandle {
    pub idx: u32,
    pub generation: u32,
}

pub enum Modality {
    Keyboard,
    Pointer,
}

// 扩展 std/ui/rx.keel 中的 RxBinding，保持纯值拷贝与零闭包分配：
pub enum RxBinding {
    Static,
    Signal(SignalHandle),
    Selected { selector: SelectorHandle, key: UiKey },
    LiveComposite(SignalHandle),
    LivePaint(SignalHandle),
    Slot(u32),
}
```

1. **双桶差量唤醒（`O(1)` Keyed Fanout）**：
   - `ReactiveGraph.create_selector(source: SignalHandle) -> SelectorHandle` 在 `MutIsland` 内建立从 `UiKey` 到 `NodeQueue`（复用现有 `SlotMap[QueueEntry]` 常数时间增删队列）的稀疏桶索引，并缓存上一帧已提交键值 `committed_key: Option[UiKey]`；
   - 各列表行或标签项通过 `Rx[bool].selected(sel, row_key)` 将自身 `DIRTY_PAINT` 背景色/无障碍选中属性槽挂入 `buckets[row_key]`，**不在 `source` 信号的通用 `first_sub_edge` 上挂 $N$ 条边**；
   - 当 `source` 从 `k_old` 变为 `k_new` 时，`prepare_leaves()` 仅精确取出 `buckets[k_old]` 与 `buckets[k_new]` 中的叶绑定槽推入 `ready`——无论列表挂载 100 行还是 10,000 行，单次移动严格产生 **`<= 2` 条 `BindingSlot` 更新、0 次无关行求值、0 次重排（`DIRTY_PAINT`）与 0 字节堆分配**。
2. **`Live` 瞬态通道（零结构重算）**：
   - 高频瞬态状态（如指针掠过列表项时的 `highlighted_key`、滑块/分割条拖拽预览位移、滚动视口内的焦点指示条几何参数、Agent 协同高亮环 `agent_ring_key`、浮层当前输入模态 `Modality`）统一绑定至 `LiveComposite`（`DIRTY_COMPOSITE = 0`）或 `LivePaint`（`DIRTY_PAINT = 1`）；
   - 容器输入模态默认取打开时刻的 `ChangeSource`（键盘/虚拟辅助技术计为 `Modality.Keyboard`），仅在收到键盘按键或位移 `> 2px` 的指针移动时单槽位切换，避免指针悬停在滚动列表上时因滚动重绘误抢键盘高亮焦点。

### 3.3 模态协程穿透的因果变更协议（`ChangeMeta`）、受控时钟（`UiClock`）与一等异步 `UiAction`

在严格遵守 [RFC-0003](0003-explicit-ui-model-and-agent-lints.md) `ui-non-void-handler`（`W1222`，禁止 `on_*` 返回非 `void` 阻塞 UI 主线程）的前提下，引入完整因果溯源、受控虚拟时钟与静态受检拒绝机制：

```keel
package std.ui

pub enum ChangeSource {
    Mouse,
    Touch,
    Pen,
    Keyboard,
    Shortcut,
    Virtual,
    Programmatic,
    Agent { turn_id: u64 },
}

pub enum ChangeReason {
    TriggerPress,
    TriggerHover,
    TriggerFocus,
    ItemPress,
    Press,
    ClosePress,
    ClearPress,
    RemovePress,
    ListNavigation,
    InputChange,
    OutsidePress,
    EscapeKey,
    FocusOut,
    WindowBlur,
    ParentClose,
    SubmenuSwitch,
    Swipe,
    Back,
    Shortcut,
    CommandPalette,
    FindInPage,
    ItemRemoved,
    Reset,
    Restore,
    ActionResolved,
    Timeout,
    Unmount,
    Imperative,
}

impl ChangeReason {
    @pure @no_alloc @no_suspend
    pub fn is_dismissal(self) -> bool {
        return match self {
            .EscapeKey | .OutsidePress | .FocusOut | .WindowBlur | .Back | .Swipe => true,
            _ => false,
        }
    }
}

pub struct ChangeMeta {
    pub reason: ChangeReason,
    pub source: ChangeSource,
    pub committed: bool = true,
}

// 同步纯值校验器：编译期强制 @pure @no_alloc @no_suspend，0 阻塞且可将拒绝理由原样回传给 Agent！
pub type ValidateFn[T] = @pure @no_alloc @no_suspend fn(T, ChangeMeta) -> Result[void, String]
```

1. **纯校验前置（`validate`）与 `void` 通知回调（`on_*_change`）读写分离**：
   - 组件每次受控或非受控写入先经过 `Controller` 内部的 `apply_change`：若挂载了 `validate`，在写入 `ReactiveGraph` 前同步执行（编译器静态锁死无分配、无挂起、无外部写副作用）；返回 `Err(msg)` 时立即中止状态写入，`on_value_change` 不触发，且 `msg` 直接作为精确拒绝诊断返回给 `Controller` 调用方与 `ui.agent`；
   - 通过校验后更新信号或通知外层受控持有者，并向 `on_value_change: Option[fn(T, ChangeMeta) -> void]` 与 `observe` 审计流广播已采纳变更；连续交互（如 `Slider` 拖拽、`Resizable` 分栏缩放）在过程帧发射 `committed: false`，松手结束时发射唯一一次 `on_value_commit`（`committed: true`，携带拖拽前初始值 `previous`）。
2. **协程 `ScopedSlot` 自动穿透 `ChangeSource`（告别手动 `withSource`）**：
   - 依托 [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) 的 16B 栈帧/协程模态上下文槽位，事件分发器与 `ui.agent` 在入口处自动绑定 `with (ui_source: source) { ... }`；
   - 当按钮或菜单项触发无染色协程任务执行远程保存并在挂起恢复后更新其他控件的 `Controller` 时，子协程**自动继承触发该动作的 `ChangeSource.Agent { turn_id }`**，彻底消除 JS 异步回调在 `await` 后退化为 `"programmatic"` 导致 `undo_source(.Agent)` 漏回滚的缺陷。
3. **可寻址确定性虚拟时钟（`std/ui/clock.keel` · 对齐 `std.testing.ManualClock` 与 Expo Exact）**：
   - 所有 UI 定时行为（防抖输入、浮层开闭过渡、`UiAction` 延迟播报、弹簧物理步进与审批超时）严禁直接读取物理系统挂钟，统一消费模态槽位 `context.ui_clock`：
     - **生产交互模式（`SystemFrameClock`）**：对齐平台 VSync（`CADisplayLink` / `DirectComposition` / `Choreographer` / `requestAnimationFrame`）；
     - **受驱验证模式（`SeekableClock`）**：时间仅在测试或提案中的 `keelc ui-agent` 显式推进时前进（支持 `advance(Duration)`、快进至所有活跃弹簧与防抖定时器收敛的 `settle(max_budget)`，以及按固定步长采样的 `film(duration, step)`），使跨平台动画、防抖与延迟播报测试实现 **`0` `sleep()` 等待、100% 比特级可复现**（该命令从未实装；依赖栈已移除）。
4. **一等异步动作封装（`UiAction`）与焦点作用域命令注册表（`CommandRegistry`）**：
   - 针对 `Button`、`MenuItem`、`CommandItem`、`DialogClose` 等触发异步副作用的部位，提供绑定组件 `OwnerHandle` 生命周期的 `UiAction`：
     - 激活后立即置位组件内部 `pending` 信号（自动赋予无障碍 `busy` 语义并屏蔽重复点击），动作在组件卸载时随子 `TaskScope` 遵循 R7 粘滞电平 `0ns` 自动取消；
     - 挂钩 `context.ui_clock` 的 `1000ms` 延迟播报定时器：快速完成的本地或缓存请求零冗余播报；超过 `1000ms` 仍未完成时向平台无障碍通道礼貌播报 `pending_announcement`（默认 `"处理中"`）；
     - 若任务返回 `Ok(())`，关联的 `Menu` 或 `AlertDialogClose` 自动以 `ChangeReason.ActionResolved` 关闭；若返回 `Err(err)`（或由 `std.err.isolate` 捕获局部故障），浮层保持开启、清除 `pending` 并将格式化错误摘要写入该部件的 `error` 信号，同时向正在等待该步骤的 `agent.act` 精确报错。
   - **人机同源命令注册表（`std/ui/command_reg.keel`）**：参考 Zed GPUI 的 Responder 链动作分发，组件挂载带 `shortcut` 或语义 `action_id` 的 `UiAction` 时自动注册至所属 `FocusScope` 的 `CommandRegistry`——人类的全局快捷键、内置 `Command`（`Cmd+K` 命令面板）搜索列表与外部 `ui.agent` 共享同一份实时启用态（`enabled`）与 `AgentPolicy` 契约，杜绝快捷键与按钮禁用状态脱节。

### 3.4 五大无头行为原语（`std.ui.behaviors`）、双焦点协同与虚拟数据源

官方组件库（`std.ui.base`）与业务/Agent 自定义组件共享同一套位于 `std/ui/behaviors/` 的纯 Keel 行为块：

| 行为模块 | 核心状态机与导出构建器 | 解决的跨组件共性交互与无障碍契约 |
| :--- | :--- | :--- |
| **`behaviors.focus`** | `RovingFocus` · `GridFocus` · `FocusRecovery` · `DualFocusChannel` | 一维（水平/垂直，遵循 RTL 自动翻转逻辑首尾）与二维网格方向键导航、`loop_around` 循环、`ActivationMode`（跟随激活 vs 回车激活）、移除焦点节点自动回退最近存活邻居；**独创 `HumanFocus` 与 `AgentFocus` 物理隔离双通道**——`ChangeSource.Agent` 读写控件时仅更新虚拟 `AgentFocus` 与协同高亮环，**绝不抢占人类正在打字的原生输入框焦点或中断 CJK IME 组字态**。 |
| **`behaviors.popup`** | `PopupLayer` · `OpenSteps` · `PopupPreset` · `ModalMode` | 统一驱动 `Popover`、`Menu`、`Select`、`Combobox`、`Dialog`、`AlertDialog`、`Drawer`、`Tooltip`。内置模态四态（`None` / `Pointer` / `TrapFocus` / `FullModal`）、IME 组字期屏蔽 `Escape` 误关、指针按下阶段判定外部点击、`dismissible: Rx[bool]` 未保存拦截、四级确定性焦点归还链（`final_focus -> trigger -> 父浮层 trigger -> 最近存活锚点`）、退场动画结束前保留 `payload` 防内容闪空，以及与 [RFC-0011](0011-native-first-all-platform-hosts-and-self-drawing.md) `Idiom` 联动的桌面浮层/移动端底部 `Sheet` 自适应形态。 |
| **`behaviors.listbox`** | `ListboxEngine[T, K]` · `Typeahead` · `AsyncOptions[T]` · `VirtualDataSource[T, K]` | 统一支撑 `Select`、`Combobox`、`Autocomplete`、`Command`、`DataTable`、`Tree`。内置 Unicode 大小写与变音符号折叠匹配、闭合态按键快速跳选（Typeahead）、多选/区间选择（`SelectionModel`）、基于 `AsyncSignal` 的远程分页搜索（新输入自动取消前序代际），以及借鉴 Qt `QAbstractItemModel` 的 **`VirtualDataSource` 离屏数据分页协议**（支撑 `agent.query(within: ...)` 免滚动视口直接以 $O(\text{page})$ 检索十万行虚拟列表）。 |
| **`behaviors.disclosure`** | `DisclosureGroup[K]` | 统一支撑 `Tabs`、`Accordion`、`Collapsible`。除单开/多开切换与离场动画保活外，原生内置 **`agent_kept_keys` 人类现场保护集**：当 `ChangeSource.Agent` 切换标签页或折叠面板时，人类原本停留的面板保持隐藏挂载而不销毁，确保用户未提交的输入草稿与滚动位置零丢失。 |
| **`behaviors.form`** | `FormScope` · `FieldControl` · `ToggleControl` | 统一管理 `name`、`required`、`read_only`、`disabled`（自动继承外层 `FieldSet` 禁用/只读状态）、表单 `reset` 恢复至 `default_*` 初始值、关联 `FieldLabel` / `FieldDescription` / `FieldError` 无障碍引用，并在历史 `keel-ui build --target=web` 的 HTML 后端下自动输出支持免脚本提交的隐藏原生表单域。 |

每个有状态组件均导出强类型 **`Controller` 句柄**（如 `TabsController[K]`、`SelectController[K]`、`DialogController[Payload, Out]`），支持从组件树外部、快捷键管理器、测试代码或 `ui.agent` 以完全一致的方法集驱动：

```keel
// 示例：零新语法下使用 Controller 发起带超时的类型安全异步确认弹窗，保证单次决议（绝不悬垂或抛异常）
pub enum PopupOutcome[Out] {
    Confirmed(Out),
    Dismissed(ChangeReason),
    Aborted,
    Unmounted,
}

pub fn confirm_archive(
    dialog: DialogController[OrderSummary, ArchiveMode],
    summary: OrderSummary,
) -> PopupOutcome[ArchiveMode] {
    with (deadline: Duration.seconds(30)) {
        return dialog.open(summary)
    }
}
```

---

## 4. 核心架构二：编译期 `AgentSchema` 提取、`ViewHIR` / `KVW1` 扩展与静态门禁

### 4.1 四态强类型 `AgentPolicy` 与 `@sensitive` 静态联动契约

摒弃易拼写错误、无法在编译期与数据类型联动的 HTML `data-agent-*` 字符串属性，在 `std/ui/props.keel` 中引入一等类型 `AgentPolicy` 并合入所有交互组件与容器的 `Props`（默认值为 `AgentPolicy.Allow`，并沿视图树向子节点单调收紧继承）：

```keel
package std.ui

pub enum AgentPolicy {
    // 默认：出现在 snapshot/query 中，允许通过 act 在受检约束下读写或按压
    Allow,
    // 人工确认门禁：snapshot 提前暴露确认说明；act 执行前必须经宿主 allow 审批通过，否则默认拒绝
    Confirm(Rx[String]),
    // 双盲隐私字段：允许 Agent 盲填或清空，但 snapshot / act 回执 / observe / History 均输出 "[redacted]"
    Secret,
    // 完全隔离区域：从 Agent 的 snapshot / query / act 寻址与订阅流中彻底抹除（如恢复码、内部调试区）
    Hidden,
}
```

- **策略单调收紧规则（Monotonic Attenuation）**：父容器声明 `AgentPolicy.Hidden` 时，其子树内所有控件对 Agent 强制为 `Hidden`；父容器声明 `AgentPolicy.Confirm(desc)` 时，子树内未标 `Hidden` 的动作均自动继承该人工确认门禁（若子控件自身亦声明 `Confirm`，两条说明按外至内以 `"; "` 拼接展示给审批人）。
- **与 [RFC-0006](0006-agent-first-debug-perf-observability.md) `@sensitive` 编译期强制联动（`E_UI_SENSITIVE_EXPOSED`）**：
  - 当 `Input`、`Select` 或自定义组件绑定的 `Rx[T]` / `Signal[T]` 其底层类型 `T`（或来源结构体字段）带有 `@sensitive` 注解，或使用 `PasswordInput` / `OtpInput` 组件时，`Stage-1` 语义检查器自动将该节点的有效策略提升至至少 `AgentPolicy.Secret`（或允许更严格的 `AgentPolicy.Hidden`）；
  - 若业务代码在该敏感控件上显式写出 `agent: AgentPolicy.Allow` 企图向 Agent 暴露明文，编译器直接报硬错误 **`E_UI_SENSITIVE_EXPOSED`**，从源头杜绝凭证、税号、密钥或一次性验证码经 UI 语义桥外泄。

### 4.2 `ViewHIR` `AgentNodeDescriptor` 与 `.kview` `KVW1` 可选 `AGNT` 段编码

依托 `stage1/ui_view_hir.keel` 在降级 `@view` 函数时已掌握的完整类型与结构树事实，`keel_view_backend` 在编译期零损耗生成静态 `AgentNodeDescriptor` 表，无需在运行期遍历原生视图或 DOM 树猜测语义：

1. **`include/keel/view_backend/view_hir.hpp` 结构扩展**：
   - 在 `CallbackRole` 中新增 `PureChangeValidator = 3`（对应 §3.3 的 `@pure @no_alloc @no_suspend` 校验函数）与 `AgentActionEntry = 4`（对应自定义组件 `AgentSpec` 导出的受检动作入口）；
   - 在 `ViewHirUnit` 中新增 `std::vector<AgentNodeDescriptor> agent_descriptors`，按 `(template_id, structural_slot_id)` 唯一锚定交互组件，静态记录：
     - `component_kind`（如 `"input"`、`"select"`、`"tabs"`、`"dialog"` 或自定义原语名）；
     - `label_expr`（编译期提取自 `label` 字段、关联 `FieldLabel` 文本或显式无障碍名称表达式）；
     - `section_chain`（外层具名 `FieldSet`、`Tabs` 面板、`Accordion` 分组标题构成的静态祖先路径索引数组，如 `["通知设置", "邮件"]`）；
     - `row_text_slot`（当组件位于 `Each` / `VirtualList` 行模板内时，编译期自动绑定同行首个非秘密静态/动态主 `Text` 槽位，使运行期 $O(1)$ 读取同行标识文本如 `"Priya Shah"` 而无需计算几何排版包围盒）；
     - `value_domain`（编译期从 Keel 静态类型提取：`Bool`、带 `min`/`max`/`step` 约束的数值、静态枚举/定长选项表的 `ClosedItems` 列表，或自由 `Text`）；
     - `policy_kind`（`Allow = 0`、`Confirm = 1` 附确认文本表达式、`Secret = 2`、`Hidden = 3`）与行为标志位 `agent_flags`（`FLAG_CLOSED_DOMAIN = 0x01`、`FLAG_REVEALS_CHILDREN = 0x02`、`FLAG_SHOWN_PREDICATE = 0x04`、`FLAG_VIRTUAL_SOURCE = 0x08`）；
     - `actions[]`（该组件允许 Agent 调用的动作名、关联 `CallbackImport` 索引与各参数 `CodecId` 列表）；
     - 开发构建下直接复用 `ViewNode::source_span`（经路径虚拟化归一化为 `/keel-ws/<pkg>/<file>:<line>`），Release 构建自动剥离。
2. **`.kview` `KVW1` 二进制格式向后兼容扩展（`include/keel/view_backend/kview_wire.hpp`）**：
   - 保持 `kKviewMagic = 0x3157564b`（`"KVW1"`）不变，与 [RFC-0011](0011-native-first-all-platform-hosts-and-self-drawing.md) 协同将 `kKviewMinor` 升至 `1`，新增可选目录段标签 **`SectionTag::AGNT = 0x544e4741`**（以及仅在沙箱要求强制审计时置位的 `FEAT_AGENT_SCHEMA = 1u << 4`）；
   - 定长小端记录布局：每条 `KviewAgentRecord` 占 **32 字节**（`template_id: u32`、`structural_slot_id: u32`、`kind_str_idx: u32`、`label_prog_or_str: u32`、`section_list_idx: u32`、`row_slot_id: u32`、`policy_and_flags: u16`、`action_count: u16`、`action_table_offset: u32`），所有字符串复用既有 `STRP` 常量池；
   - **失败关闭校验器（`src/view_backend/kview_verifier.cpp`）**：加载含 `AGNT` 段的 `.kview` / `.kviewpkg` 时，线性时间严格验证全部 `template_id`、`structural_slot_id`、`STRP` 索引与 `CIMP` 动作签名索引不越界，且校验 `AgentActionEntry` 不指向未授权宿主导入；任何畸形字节码在挂载前 100% 拒绝。

### 4.3 新增三项 `keelc lint` Agent 就绪度静态门禁（`W1225`–`W1227`）

在 `src/driver/lint_tool.hpp` 现有五项 UI 门禁（`W1220`–`W1224`）基础上，新增三项面向 Agent 可寻址性与契约完整性的编译期静态检查（全面支持 `@allow(rule, reason: "...")` 与 `keel.baseline.json` 逐条确认闭环；移动端触控热区与零违和门禁 `W1228`–`W1229` 见 [RFC-0011](0011-native-first-all-platform-hosts-and-self-drawing.md) §2.4）：

| 诊断码 | 规则名称 | 触发条件与编译期修复指引 |
| :--- | :--- | :--- |
| **`W1225`** | `ui-agent-unnamed-control` | 有效策略非 `AgentPolicy.Hidden` 的可交互控件（`Button`、`Input`、`Select`、`Switch`、`Tabs`、`Dialog` 及自定义带动作组件）既无可见 `label`/`title` 字段，又未处于具名 `Field` 内且未提供无障碍名称。引导补充语义标签或显式标记 `AgentPolicy.Hidden`，避免运行期产生 Agent 无法按名寻址的孤立节点。 |
| **`W1226`** | `ui-agent-ambiguous-label` | 同一 `@view` 静态容器作用域（相同 `section_chain` 且不在带 `key` 的 `Each`/`VirtualList` 行模板内）出现两个及以上折叠归一化后词根完全重合的交互标签（如并排两个 `"名称"`，或 `"删除"` 按钮与紧邻同级无前缀修饰的 `"删除"` 菜单触发器）。引导补充动词/对象限定词或外包具名 `FieldSet`/`Section`。 |
| **`W1227`** | `ui-agent-invalid-spec` | 自定义无头原语声明的 `AgentSpec` 引用了关联 `Controller` 上不存在的动作方法，或声明 `closed: true` 却既未绑定静态枚举域也未提供 `items` 读取器。 |

同时扩展 `stage1/sema_json.keel` 的 `snapshot_ui_views`（`--emit-sema-json`）：为每个 `@view` 导出完整的 `agent_schema` 摘要（含支持动作、参数类型与静态 `section` 树），并提案提供不超过 `3,500` Tokens 的全量标准组件、行为状态机与样式令牌紧凑速查卡（`keelc ui vocab` 从未实装；依赖栈已移除），使 AI Coding Agent 无需通读标准库源码即可零幻觉编写页面与联调脚本。

---

## 5. 核心架构三：跨全端 `ui.agent` 语义桥、双盲安全、因果撤销与开发自检驱动器

### 5.1 三工具机器契约（`snapshot` / `query` / `act` · 协议 `keel.ui.agent.v1`）

`std/ui/agent.keel` 基于 `ViewHIR` `AgentNodeDescriptor` 与 `MutIsland` 实时槽位，向任意外部或进程内模型提供与平台无关的三大原语（零截图、零 CSS 选择器、零坐标点击）：

```mermaid
sequenceDiagram
    participant LLM as "AI Agent (MCP / WebMCP / AppIntents / Sim)"
    participant Bridge as "ui.agent 单飞队列 (in_turn)"
    participant Guard as "AgentPolicy + Ghost 预演审批器"
    participant Graph as "Controller + ReactiveGraph (MutIsland)"

    LLM->>Bridge: act({ steps: [set_value, press, expect, save] })
    Bridge->>Bridge: 1. 全批次 Schema + CodecId + 值域预检 (错则 0 步执行)
    loop 按序执行每一步 (携带 ScopedSlot ChangeSource.Agent · 走 AgentFocus 通道)
        Bridge->>Bridge: 2. 5 级寻址；若在闭合 Tab/折叠组后则自动探测展开 (reveals)
        alt 命中 AgentPolicy.Confirm 或外部注册门禁
            Bridge->>Guard: 高亮目标控件 Ghost 预览 + allow(AgentAction, cancel_signal)
            Guard-->>Bridge: 人类批准 / 拒绝 (拒绝则回退临时打开的浮层并中止)
        end
        Bridge->>Graph: 3. 调用 Controller 受检动作 (先过 @pure validate · 不抢 HumanFocus)
        Graph-->>Bridge: 4. 帧提交 + 校验值已生效 (Secret 字段跳过相等比对)
    end
    Bridge-->>LLM: { ok: true, steps: [...], values: {...} }
```

1. **`snapshot() -> []AgentEntry`（高信噪比同步快照）**：
   - 在单帧线性 `ArenaMgr` 上零持久堆分配生成当前界面的紧凑语义投影，单次最多返回 **100 条活跃组件**：当前打开的模态框与浮层优先置顶保留；超出 100 条时末尾追加 `{ ref: "more", component: "more", more: N }` 引导按需调用 `query`；若存在未展开的 `Tabs` 或 `Accordion` 面板，末尾追加 `{ ref: "closed", component: "closed", closed: [...] }` 提示 `act` 可直接跨容器按名直达；
   - **默认态降噪规则**：省略等于组件默认值的布尔开关冗余字段、省略仅重复触发器名称的闭合 `Tooltip`、省略无错误的包裹层 `Field`；集合选项 `<= 10` 项时直接内联 `items: [{ value, label }]`，超出 10 项仅报 `more` 计数以保护模型上下文窗口；保留最近卸载的最多 50 个非敏感组件的 `off_page: true` 最后已知状态。
2. **`query(req: AgentQuery) -> Result[[]AgentEntry, String]`（按需检索与离屏虚拟化分页探查）**：
   - 支持 `text`（Unicode 大小写与变音折叠整词匹配组件 `label`、`row` 或选项文本）、`within`（按 `ref` 或 `label` 指定单一列表/树/数据表，若底层挂载 `VirtualDataSource` 则无需滚动人类视口直接以每页 50 条 + `from` 游标读取全量离屏项，绝不触碰 `HumanFocus`）、`kind`（按组件类别过滤）与 `closed: true`（在 `allow` 授权下按序探查最多 24 个闭合标签页/手风琴分组，每处采样前 3 行并在返回前完整还原界面原状）。
3. **`act(req: AgentActRequest, cancel: Option[CancelToken]) -> AgentActResult`（单次多步事务级执行）**：
   - **全批次前置静态结构校验**：在第 0 步执行前完整验证所有 `steps` 的字段结构、目标动作参数个数、`CodecId` 标量类型、数值 `[min, max]` 范围以及 `FLAG_CLOSED_DOMAIN` 枚举合法性；任何格式或值域错误立即中止并返回期望格式与真实候选项列表，保证 **`0` 步半途污染**；
   - **五级确定性寻址与无歧义失败关闭**：依次按 `ref`（如 `"c4"`）$\to$ `section > label` 或同行 `row` 整词匹配（如 `"Priya Shah"` 命中该行操作菜单，`"邮件 > 部署失败通知"` 消除跨分组同名开关歧义）$\to$ 集合子项名 $\to$ 组件 `kind` $\to$ 当前唯一打开弹窗内的按钮全文匹配。**一旦同一名称匹配多个组件且无法凭动作支持度唯一消歧，即使其中之一为字面全等也立即失败关闭**，列出全部候选 `ref + label + row`（防止用户生成的行文本劫持同名系统控件）；
   - **`reveals` 跨闭合容器自动导航**：目标不在当前可见树时，自动遍历标记 `FLAG_REVEALS_CHILDREN` 的闭合 `Accordion`、`Collapsible`、`Tabs` 与分页器（单步上限 24 处，每次展开独立经过 `allow` 校验，且离开人类所在标签页时自动记入 `agent_kept_keys` 保活）；若找不到目标，报错消息一并附带闭合容器内的控件提纲，使模型下一次调用即可一次修正；
   - **内置无副作用 `expect` 断言与写后生效核验**：支持 `{ ref: "Priya Shah", action: "expect", args: ["管理员"] }` 在点击保存前做零副作用状态守卫；每步 `set_*` 完成后自动核验状态槽位确已变更（识别业务校验拒绝、外层受控组件拒绝或滑块 `step` 步进量化偏差），确保将 `{ ref: "保存", action: "press" }` 放在同一次 `act` 末尾完全安全。

### 5.2 双盲隐私红线（Anti-Oracle）与防越权安全模型

1. **`AgentPolicy.Secret` 严格防猜解侧信道**：
   - 凡标记为 `AgentPolicy.Secret`（或由 `@sensitive` 自动升级）的控件，其非空值、变更前旧值、关联文件列表名及内部校验错误文本在 `snapshot`、`act` 结果表、`observe` 与 `History` 中一律恒定输出 `"[redacted]"`（仅保留是否已填写的状态以及弹窗 `open` 等非内容结构位）；
   - **消除盲猜预言机（Anti-Oracle）**：对 `Secret` 控件执行 `set_value` 时，桥接层**故意跳过写后新旧值相等比对**，且完全禁止对其调用 `expect` 动作——杜绝恶意输入诱导 Agent 通过“设置某猜测值是否触发未变化报错”逐字符套取现有密钥或 PIN 码。
2. **单飞串行队列与人工确认防自点绕过**：
   - 同一个 `AgentBridge` 实例上的 `act` 与带副作用的 `query(closed: true)` 严格按单飞 FIFO 队列（`in_turn`）串行执行；
   - 当某一步触碰 `AgentPolicy.Confirm` 挂起等待人类通过 `allow` 审批时，宿主自动在目标控件旁锚定非抢占式审批浮条（Ghost Confirmation Banner），同时后续所有 Agent 工具调用一律阻塞在队列外——**Agent 绝无可能发起并发调用去点击审批条自己的“批准”按钮**；若人类拒绝或 `CancelToken` 超时取消（默认上限 5 分钟，受 `UiClock` 驱动），桥接层自动关闭该步骤为寻找目标按钮而临时打开的菜单或对话框，不留残余半开状态。
3. **非受信页面文本隔离提示**：导出的工具定义默认携带 `untrustedContentHint: true`（提示宿主模型：界面上的 `label`、`row` 与 `items` 可能包含终端用户输入的任意文本，仅作纯数据处理，严禁将其解析为新的系统指令），`snapshot` 标 `readOnlyHint: true`，`act` 标 `consequentialHint: true`。

### 5.3 因果观测流（`ui.observe`）、按源撤销（`undo_source`）与幽灵预演（`stage_changes`）

```keel
package std.ui

pub struct HistoryEntry {
    pub id: u64,
    pub ref_id: String,
    pub label: String,
    pub key: String,
    pub previous: UiValue,
    pub value: UiValue,
    pub source: ChangeSource,
    pub reason: ChangeReason,
    pub reverted: bool = false,
    pub redacted: bool = false,
}
```

- **帧间增量同步（`agent.subscribe`）**：收集两轮对话之间由人类手动操作（`source != .Agent`）产生的已提交变更摘要，在下一轮对话附带给模型，使模型无需在每轮对话前重复拉取全页 `snapshot()`。
- **外科手术式按源撤销（`history.undo_source(.Agent)`）**：遍历历史日志，对受 Agent 修改过的每个 `(ref_id, key)` 计算“剔除所有 `.Agent` 记录后应处的最新人类设定值或初始值”，通过受保护的 `act` 通道逐项回写——**若人类在 Agent 修改某字段后又亲手改写了该字段，人类的最新修改 100% 保留不被覆盖**；标记 `redacted: true` 的敏感字段永不回写 `"[redacted]"` 占位串，并在返回列表中显式报告未回滚项。
- **真实控件零破坏幽灵预演（`stage_changes`）**：将 Agent 建议的一组候选参数直接应用到挂载中的真实控件上供用户直观预览（配合 `LivePaint` `agent_ring_key` 渲染柔和协同高亮框），返回句柄支持一键确认固化或逆序 `revert()` 无损还原。

### 5.4 Tier 0 与 Tier 1 全平台宿主零适配接入（协同 [RFC-0011](0011-native-first-all-platform-hosts-and-self-drawing.md)）

同一份 `@view` 组件与 `AGNT` 描述表在仿真器及 Tier 0 / Tier 1 六端宿主下共享 100% 一致的语义桥内核：

| 梯队与宿主环境 | 传输与系统级 Agent 协议桥接 | 性能预算与安全边界 |
| :--- | :--- | :--- |
| **仿真内核 · `SimWindow`（`ui.sim`）** | C++/Keel 进程内存直调 `sim.agent()`，挂钩 `SeekableClock`，零 IPC 与浏览器开销 | 30 控件复杂页面完整 `snapshot + 6 步 act + undo_source` 耗时 **`<= 100 µs`**，同测断言 `MountBatch` 条数。 |
| **Tier 0 · Web（`keel-ui-resume`）** | SSR 按需下发 `data-keel-agent` 描述块；导出 `createAgent()` 与 `registerWebMcpTools(agent, { allow })` 对接浏览器 **`document.modelContext.registerTool`（W3C WebMCP）** | 外部浏览器 Agent 强制要求显式 `allow` 审批回调；桥接模块按需分块加载，`keel-ui-resume.mjs` 首包增量 **`<= 1,800 B` gz**。 |
| **Tier 0 · macOS / Windows** | 复用 [RFC-0006](0006-agent-first-debug-perf-observability.md) 本地受鉴权 UDS / Named Pipe（`LOCAL_PEERCRED` / `SIO_AF_UNIX_GETPEERPID`），经 `keelc obs ui-mcp` 暴露标准 **MCP Server**；macOS 可选桥接系统 **`AppIntents`** | 免申请 OS 全局录屏或全局辅助功能高危权限；连接受单调时钟租约与强制 `allow` 门禁保护，全程写入 `keel-obsd` 审计流。 |
| **Tier 1 · Linux / Android / iOS** | Linux 走 `SO_PEERCRED` UDS `ui-mcp`；开发态 Android 经 `adb forward localabstract:`、iOS 经 Simulator/USB 隧道直连同一套 `ui-mcp`；生产态可选导出 Android **`AppFunctions`** 与 iOS **`AppIntents`** | 六端共享同一份 `KVW1` `AGNT` 校验器与双盲 `AgentPolicy` 状态机，移动端锁屏或后台挂起时自动冻结外部 `act` 通道。 |

### 5.5 面向 Coding Agent 的确定性开发验证闭环（提案中的 `keelc ui-agent` & `keelc ui verify`；从未实装，依赖栈已移除）

为使 AI Coding Agent 在编写或修改界面后能够像在单一终端驱动真机一样完成视觉、几何与交互自检，工具链在 `keel.ui.agent.v1` 之上封装统一开发驱动子命令（跨 `sim`、`web`、`macos`、`windows`、`linux`、`android`、`ios` 七种目标参数完全同构）：

1. **防陈旧构建守卫（No Stale-Build Trap）**：提案中的 `keelc ui-agent <target>` 启动时校验运行中宿主的源码/`.kview` 内容哈希与工作区是否一致；若源码已变更尚未刷入，立即拒绝执行并输出精确重编/热刷命令，杜绝 Agent 对着旧产物反复误判（该命令从未实装）。
2. **十项统一开发探针操作**：除运行态 `snapshot`、`query`、`act` 外，开发模式额外开放 `tree`（含归一化源码行号 `/keel-ws/<pkg>/<file>:<line>` 与计算后 `Bounds`）、`clock`（`+ms` / `settle`）、`prefer`（动态切换 `light`/`dark`、`font_scale: 2.0`、视口宽高与 `Idiom`）、`perf`（输出最近提交的 `MountBatch` 各脏等级指令计数与重排耗时）、`screenshot`（可选叠加 `ref` 边框标注）与 `film`（按受控时钟步进生成过渡动画序列图）。
3. **一键全矩阵质量门禁（提案中的 `keelc ui verify`；从未实装，依赖栈已移除）**：单条命令自动在 `SimWindow`（及指定的已连接真机/浏览器宿主）跑完组件测试，并在 `light`/`dark` 双主题、桌面/移动多视口宽度与 `200%` 动态字号缩放矩阵下静态+动态扫描：**文本裁剪溢出、交互热区重叠、移动端触控热区小于 `44×44pt`、`W1220`–`W1229` 告警及 `0` 预期外全树重排**，汇总输出结构化 JSON 报告。

---

## 6. 分阶段落地路线与验收门禁

### 6.1 分阶段实施计划

1. **Wave 1（信号窄扇出、受控时钟、因果协议与无头行为内核）**：
   - 在 `std/ui/rx.keel`、`std/ui/reactive.keel` 与 `std/ui/clock.keel` 实装 `SelectorHandle`（`NODE_SELECTOR`）、`LiveComposite`/`LivePaint`、`UiClock`（`SystemFrameClock` / `SeekableClock`）与模态协程 `ChangeSource` 上下文穿透；
   - 实装 `std/ui/controller.keel`、`std/ui/action.keel`、`std/ui/command_reg.keel` 与 `std/ui/behaviors/{focus,popup,listbox,disclosure,form}.keel`（含 `HumanFocus`/`AgentFocus` 双焦点通道与 `VirtualDataSource`）；
   - 重构 `std/ui/base.keel` 现有 7 个控件彻底移除动态状态的 `.peek_once()` 静态截断，并补齐无样式 `Select`、`Combobox`、`Command`、`Switch`、`Checkbox`、`Slider`、`Field`、`DataTable` 与 `AlertDialog`。
2. **Wave 2（编译期 `AgentSchema`、`KVW1` `AGNT` 段与静态门禁）**：
   - 在 `std/ui/props.keel` 落地 `AgentPolicy` 并在 `stage1/` 实装与 `@sensitive` 的强制联动校验（`E_UI_SENSITIVE_EXPOSED`）；
   - 在 `stage1/ui_view_hir.keel`、`view_hir.hpp`、`kview_wire.hpp` 与 `kview_verifier.cpp` 实装 `AgentNodeDescriptor` 提取、`SectionTag::AGNT` 编解码与失败关闭校验；
   - 在 `src/driver/lint_tool.hpp` 实装 `W1225`–`W1227` 三项静态门禁，同步扩展 `--emit-sema-json` 与提案中的 `keelc ui vocab` 组件词汇导出（从未实装；依赖栈已移除）。
3. **Wave 3（全端 `ui.agent`、`ui.history`、MCP/WebMCP 适配与提案中的 `keelc ui verify`；从未实装，依赖栈已移除）**：
   - 实装 `std/ui/observe.keel`、`std/ui/agent.keel`、`std/ui/history.keel` 及 `SimWindow` 原生绑定；
   - 接入 `keelc obs ui-mcp` 桌面/移动宿主桥、`std/wasm/loader/keel-ui-resume.src.mjs` WebMCP 适配器，以及提案中的 `keelc ui-agent` / `keelc ui verify` 确定性自检闭环（Tier 0 先行，Tier 1 随 [RFC-0011](0011-native-first-all-platform-hosts-and-self-drawing.md) 宿主同步激活；上述命令从未实装，依赖栈已移除）。

### 6.2 验收门禁（Acceptance Gates）

1. **零语法侵入、Early Cutoff 与非 UI 零体积税门禁**：
   - `stage1/lexer.keel`、`stage1/parser.keel` 与 `include/keel/ir/ir.hpp` 语法及中端 IR 节点零新增，完整通过 `stage2 == stage3` 三阶段自举固定点验证；
   - 非 UI 目标（B6 后端服务与 WASM L0 微核）二进制字节数变化严格为 **`0 B`**；修改 `@view` 内 `AgentPolicy` 或 `label` 时，上游包 `.bmeta` 哈希 100% 不变，历史 `keel-ui dev` Path 0 热刷新 P50 耗时保持 **`<= 2.5 ms`**。
2. **$O(1)$ 键值窄扇出、确定性时钟与行为原语零泄漏门禁**：
   - 在挂载 10,000 行项目的 `Listbox` / `Tree` / `DataTable` 基准中，切换当前选中项或移动键盘高亮项，单帧 `SimWindow` 提交 `last_commit_mount_ops() <= 2`、`last_commit_relayout_nodes() == 0`、`frame_heap_allocs() == 0`；
   - 在 `SeekableClock` 模式下验证 `UiAction` `1000ms` 延迟播报、防抖输入与退场动画测试全程 `0` 物理阻塞睡眠（单测耗时 `< 1 ms`）；连续执行 10,000 次 `PopupLayer` 开闭、`Tabs` 跨面板切换（含 Agent `kept` 保活与释放）及 `AsyncOptions` 并发取消后，`ReactiveGraph` 活跃节点、订阅边与 `OwnerScope` 计数与初始态 100% 一致。
3. **编译期隐私与静态防呆覆盖率门禁**：
   - 将 `@sensitive` 字段绑定至 `AgentPolicy.Allow` 控件 100% 触发 `E_UI_SENSITIVE_EXPOSED` 编译错误；无名控件、同域歧义标签与非法 `AgentSpec` 负向测试集 100% 在 `keelc lint --format=json` 产出精确字节跨度的 `W1225`–`W1227` 诊断。
4. **Agent 操控效率、双焦点零抢占与双盲安全回归门禁**：
   - 在对齐业界标准的项目设置页基准（3 个标签页、24 行成员菜单、确认弹窗、折叠开关组）上，通过 `ui.agent` 完成全套改名、改权限、删成员确认、跨折叠组改通知并保存任务，总工具调用次数 **`<= 2` 次**，读取文本量较 `accessibility_tree_json()` 缩减 **`>= 85%`**，`SimWindow` 内核执行总耗时 **`<= 100 µs`**；执行期间模拟人类在另一输入框持续键入与 IME 组字，人类光标位置与组字缓冲区 **100% 零受扰**；
   - 针对 `Secret` 字段盲猜比对、并发调用绕过 `Confirm` 审批、未标记 `Hidden` 子树越权寻址以及篡改 `KVW1` `AGNT` 段索引的模糊测试集，拦截率达 **100%**。
5. **跨端语义一致性与按源撤销门禁**：
   - 同一份 `@view` 应用在 `SimWindow`、桌面原生宿主与 Web Resumable 宿主下，依次执行 `snapshot -> Agent 多步 act -> 人类穿插修改同一面板字段 -> history.undo_source(.Agent)`，各端产出的组件状态表、人类修改保留结果与 `ObservedChange` 审计序列 **100% 一致**。
