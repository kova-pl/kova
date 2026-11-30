# RFC-0003：面向 AI Agent 编写与人类审阅的零新语法显式视图模型、跨平台属性契约与静态整洁度门禁规范

- **RFC 编号**：0003（修订版：正式取代早期声明式语法糖脱糖草案）
- **状态**：Historical（内容记录曾以可选 UI 栈实装并通过 v1.0 门禁；该可选栈及其 CMake switches 已在 `43380b1c` 移除）
- **归属模块**：`std/ui`（`Props` 契约与 `Rx[T]` 类型）、`stage1/`（`fmt.keel`, `sema_json.keel`, `lint` 静态门禁）
- **前置与关联文档**：[`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md)、[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（公理 1 局部上下文可判定性）、[`docs/keel_v0.1_grammar.md`](../keel_v0.1_grammar.md)、`include/keel/ir/ir.hpp`
- **后续依赖提案**：[RFC-0004（无闭包 Solid 2.0 信号与四级防重排管线）](0004-agent-first-ui-architecture.md)、[RFC-0008（同构 HIR 双轨分流与独立视图后端）](0008-split-view-backend-ssr-and-native-shell.md)、[RFC-0010（无头行为原语、编译期 AgentSchema 与跨端语义桥）](0010-agent-ui-behaviors-and-bridge.md)、[RFC-0011（原生优先全平台宿主与 Canvas/Shader/GpuView 三级渐进自绘）](0011-native-first-all-platform-hosts-and-self-drawing.md)

> **历史说明**：本提案曾随可选 UI 栈落地（`std/ui/`、规范化 `fmt`、5 项 `keelc lint` UI 门禁、Stage-1 `@view fn` 派发与 `--emit-sema-json ui_views`），并严格保持对 Keel 冻结文法的**零扩容边界**与对非 UI 工程的零编译/零体积开销。该可选 UI 栈及其 CMake switches 已在 `43380b1c` 移除；下文命令与 API 均保留为历史设计记录。

---

## 1. 背景与架构取舍复盘：为什么彻底放弃“省字符 UI 语法糖”？

在面向人类手敲代码的传统前端与客户端框架（JSX/TSX、SwiftUI、Kotlin Jetpack Compose）中，语言层往往引入大量专用语法糖以少敲几个字符。但对照 [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) **第一公理（局部上下文可判定性优先于省几个关键字）** 与 [`keel_v0.1_grammar.md`](../keel_v0.1_grammar.md) 的编译器硬约束，以下四类表面语法糖对「AI Agent 主写 · 人类专家审阅」的工作流实为负资产，**本规范正式决定全部不予引入**：

1. **放弃词法隔离 `<Tag>` / JSX 模式**：避免在 `stage1/lexer.keel`、`fmt.keel` 与 LSP 中维护双套词法状态机及流式未闭合标签错误恢复。
2. **放弃无括号尾随块（`Scroll { ... }`）**：在 `keel_v0.1_grammar.md` §3.6 中，`Ident '{' ... '}'` 已唯一归属结构体字面量（`StructLit`）。引入无括号尾随块会导致空块 `Spacer {}` 在零符号表依赖的上下文无关解析阶段无法消歧。
3. **放弃 SwiftUI 式块后修饰器（`Column { ... }.padding(16)`）**：当容器包含数十行子视图时，决定该容器是否为重排隔离墙（如 `flex: 1`、定宽高）及背景样式的关键属性被淹没在末尾 `}` 之下，既违背人类自顶向下审阅直觉与大模型自回归因果生成顺序，又与 `keel_v0.1_grammar.md` §2.2 的 `}` 行尾自动分号插入（ASI）形成脆弱耦合。
4. **放弃多层前导点省略（如 `.{ ... }` 藏匿结构体名）与隐式延迟求值魔法**：AI Agent 写出完整结构体类型名（如 `BadgeProps`）耗时趋近于零；而省略类型名或让普通实参表达式在后台被编译器偷偷改写为惰性闭包，会迫使人类在纯文本 Git Diff 中反向猜测类型归属，并彻底混淆“仅首帧执行一次的常量”与“运行期高频触发重绘的响应式订阅点”。

---

## 2. 核心设计：100% 现有冻结语法的显式视图模型

对 `stage1/parser.keel` 与 `include/keel/ir/ir.hpp` 的核查证实：Keel **现有的函数位置调用、具名结构体字面量（配合 `9c545ca` 已落地的 Zig 风格纯结构体字段默认值）、结构体展开 `..base`、切片字面量 `[...]` 与标准闭包 `|| ...`** 已完备支持高可读性声明式 UI，**前端词法与语法实现 0 行修改**。

### 2.1 具名 `Props` 结构体 + 显式派生前置 + 扁平子函数拆分

所有视图原语与自定义组件统一接收单个具名 `Props` 结构体参数（缺省字段自动填入编译期纯默认值），布局与样式属性置于上方，子节点列表显式收纳于末尾 `children: [...]` 切片中：

```keel
@view
pub fn order_panel(state: ref OrderViewModel) -> UiNode {
    // 1. 动态派生逻辑统一提在函数顶部，显式标 memo，一眼锁定重算依赖源
    let header_title = memo(|| f"活跃订单总额：¥{state.total_cents.get() / 100}")

    // 2. 纯文本自足的具名结构体树：类型名、属性名、动静边界与 children 层次一目了然
    return Column(ColumnProps {
        gap: 12,
        style: Style {
            padding: Edges.all(16),
            flex: 1.0,
        },
        children: [
            Text(TextProps {
                text: header_title.rx(),       // 显式 .rx()：标明运行期细粒度订阅槽
                font: FontToken.TitleMd,       // 显式枚举类型：脱离 IDE 看 PR Diff 零猜测
                color: ColorToken.FgPrimary,
            }),
            When(WhenProps {
                cond: state.is_empty.rx(),
                then_view: || EmptyHint(EmptyHintProps {
                    text: Rx.const("暂无匹配订单"),
                }),
                else_view: || order_list_section(state),
            }),
        ],
    })
}

@view
fn order_list_section(state: ref OrderViewModel) -> UiNode {
    return VirtualList(VirtualListProps[OrderRowModel, OrderId] {
        items: state.orders,
        row_height: 56,
        key: |item| item.id,
        render_row: |item| order_row_card(item),
    })
}
```

### 2.2 零运行期链表的可复用样式组合（基于已实装 `..base` 展开）

无需引入 SwiftUI 的 `ViewModifier` 包装类或 Jetpack Compose 的运行期 `Modifier.then` 堆链表，组件库与业务设计系统直接通过返回纯值 `Style` 结构体的 `@pure` 函数定义预设样式，调用端利用 `include/keel/ir/ir.hpp:71` 已实装的结构体展开语法（`..base`）实现**单盒属性合并与后写覆盖先写**：

```keel
@pure
pub fn card_surface_style(elevated: bool) -> Style {
    return Style {
        padding: Edges.all(16),
        radius: 12,
        bg: Rx.const(ColorToken.SurfaceCard),
        border_width: 1,
        border_color: Rx.const(ColorToken.BorderSubtle),
        shadow: if elevated { ShadowToken.Md } else { ShadowToken.None },
    }
}

// 调用端显式展开并局部覆盖内边距，编译期在 View Backend 100% 拍扁为单节点属性表：
let custom_style = Style {
    padding: Edges.symmetric(12, 20),
    ..card_surface_style(true)
}
```

> **视图树深度透明守则**：`Style` 仅修改当前单一宿主节点的盒模型、绘制与合成属性，绝不暗中插入父级包装节点（杜绝套娃 `<div>` 或冗余原生 `NSView`/`HWND`）。凡需增加外层结构节点（如右上角徽标浮层）的封装，必须显式定义为接收 `children` 的独立 `@view` 组件。

### 2.3 动静 100% 显式分界的 `Rx[T]` 绑定槽与防脱钩类型规则

为彻底根除隐式响应式系统中“组件初始化提前解构导致界面静默失活”的高频缺陷，视图动态属性统一采用显式泛型枚举/句柄类型 `Rx[T]`：

| 构造形式 | 运行期语义 | 人类审阅与编译器行为 |
| :--- | :--- | :--- |
| **`Rx.const(value)`**（或纯静态字段如 `gap: 12`） | 首帧挂载设值一次（Set-Once），**0 订阅边、0 后续检查** | 编译器在 SSR 与 `.kview` 后端直接常量折叠进静态模板池 |
| **`sig.rx()` / `memo.rx()`** | 绑定已有 `Signal[T]` 或 `Memo[T]` 的 8B `SlotMap` 句柄 | 零闭包分配，运行期按信号图精确点对点直刷目标控件属性 |
| **`Rx.bind(|| expr)`** | 显式内联轻量派生绑定闭包 | 编译器在 [RFC-0008](0008-split-view-backend-ssr-and-native-shell.md) 视图后端提取依赖槽并静态标注脏等级 |

- **编译期防提前求值门禁（`E_UI_UNTRACKED_RX`）**：在 `@view` 函数的普通语句位置（非 `memo(|| ...)` 或 `Rx.bind(|| ...)` 追踪闭包内），禁止对 `Rx[T]` / `Signal[T]` 进行隐式读取；若业务确实仅需提取首帧快照值而不跟随后续更新，必须显式调用 `.peek_once()`，将“漏跟信号”从运行期隐蔽 Bug 转化为 100% 编译期类型错误。

### 2.4 全平台同次类型检查的平台专属属性命名空间（取代 `#ifdef`）

借鉴 Native Shell（NSH）的跨端隔离经验，95% 跨端一致的语义属性位于 `Props` 顶层；针对操作系统独有材质与窗口能力（如 macOS 毛玻璃 `NSVisualEffectView`、Windows 11 Mica 背板、桌面无边框窗口拖拽区 `window_drag`、Web SEO/链接属性），严禁使用条件编译切碎视图树，统一收敛于类型化可选平台属性字段：

```keel
Container(ContainerProps {
    style: toolbar_style,
    desktop: Some(DesktopProps { window_drag: true }),
    macos: Some(MacOsProps { backdrop: MacBackdrop.HeaderView }),
    windows: Some(WinProps { backdrop: WinBackdrop.Mica }),
    children: [ ... ],
})
```

- **单机全平台静态核验**：开发者或 AI Agent 在任意操作系统（如 Linux 容器）执行单次 `keelc check` 时，编译器同时完成 `macos`、`windows`、`desktop`、`web` 全部字段与枚举的类型检查；目标平台视图后端在生成产物时自动剥离非目标平台字段（运行期零字节开销）。

---

## 3. 防“乱七八糟”的工具链静态治理（`fmt` · `lint` · `sema-json`）

既然不靠缩减字符美化代码，工具链通过强确定性排版与结构复杂度门禁保证 AI Agent 产出的千行级 UI 工程始终清晰易读：

```mermaid
flowchart LR
    Src["AI Agent 编写显式 Props 视图源码"] --> Fmt["keelc fmt 规范化排序<br/>(布局/Style -> 平台包 -> 事件 -> children 垫底)"]
    Fmt --> Lint["keelc lint 静态门禁<br/>(嵌套深度 <= 4 · 派生前置 · void 事件契约)"]
    Lint --> Sema["--emit-sema-json<br/>(导出完整 Props 默认值与脏等级 Schema)"]
```

1. **结构体字段规范化重排（`stage1/fmt.keel`）**：对 `@view` 组件构造中的无副作用纯字面量字段，格式化器支持按「标识与数据字段 $\to$ `style` $\to$ 平台属性包 $\to$ `on_*` 事件槽 $\to$ `children`」标准顺序对齐折行，彻底消除字段乱序拼凑感。
2. **五大 UI 静态门禁规则（`keelc lint`）**：
   - `ui-max-nesting-depth`：单个 `@view` 函数内部视图字面量嵌套深度超过 **4 层**时发出结构化重构诊断，引导 AI Agent 拆分为语义清晰的具名私有 `@view` 子函数；
   - `ui-inline-complex-compute`：禁止在 `Props` 字段值位置直接内联含多分支 `match` 或循环的复杂计算，要求提炼为函数顶部的具名 `let xxx = memo(|| ...)`；
   - `ui-non-void-handler`：强制所有 `on_*` 交互事件字段的函数类型返回 `void`（禁止设计同步阻塞 UI 主线程等待布尔返回值的拦截回调，拦截条件须预挂载为 `can_pop: Rx[bool]` 等响应式属性）；
   - `ui-missing-list-key`：禁止对动态集合使用无稳定 `key` 的全量数组重建映射，强制走 `Each` 或 `VirtualList`；
   - `ui-suspending-view`：静态拦截 `@view` 内部任何直接调用 `may_suspend` 函数的行为。
3. **面向 AI Agent 的零幻觉组件索引（`--emit-sema-json`）**：导出每个 `@view` 组件关联 `Props` 结构体的全部字段名、类型、默认值表达式、是否要求 `Rx[T]` 包装及对应的重排/重绘脏水位等级，使 Agent 无需通读组件实现即可一次写对全部属性。

---

## 4. 验收门禁（Acceptance Gates）

1. **零语法与零中端 IR 侵入验证**：在 `stage1/lexer.keel`、`stage1/parser.keel` 与 `include/keel/ir/ir.hpp` **0 新增语法产生式与 0 新增 IR 节点**的前提下，完整通过嵌套容器、`..Style` 展开、`Rx[T]` 绑定、`When`/`Each` 控制流及跨平台属性包的类型检查与 `stage2 == stage3` 自举固定点验证。
2. **静态防呆覆盖率门禁**：针对提前未追踪读取 `Rx[T]`、事件回调返回非 `void`、视图嵌套超限及未知样式枚举的负向测试集，100% 在 `keelc check` / `keelc lint --format=json` 阶段产出精确字节跨度诊断。
