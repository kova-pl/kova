# RFC-0003：面向 AI Agent 的声明式视图语法（尾随子块与词法隔离 `ui` 块）及零 IR 扩容脱糖规范

- **RFC 编号**：0003
- **状态**：Planned / Deferred（远期规划储备 · 目前不做）
- **归属模块**：`stage1/` (`lexer.keel`, `parser.keel`, `fmt.keel`, `fmt_layout.keel`, `sema_json.keel`)、`editors/vscode/` (LSP & TextMate 语法高亮)
- **前置与关联文档**：[`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md)、[`docs/keel_v0.1_grammar.md`](../keel_v0.1_grammar.md)、`include/keel/ir/ir.hpp`、`stage1/templates.keel`
- **后续依赖提案**：[RFC-0004（双端 UI 核心架构）](0004-agent-first-ui-architecture.md)

> **排期状态说明（远期规划储备 · 目前不做）**：
> 本提案属于远期架构设计储备，旨在提前验证桌面/Web UI 生态与 Keel v1.0 模态内核、现有中端 KIR 及 WASM 分块 ABI（RFC-0001 / RFC-0002）的正交兼容性。**当前阶段不纳入研发实现排期**，待编译器核心与可复用 WASM 分块管线落地稳定后再行评估启动。

---

## 1. 背景与核心问题

在以 AI Agent 为主要代码编写者的桌面与 Web UI 开发中，视图层代码占据了 60% 以上的源码行数与上下文 Token。如果在现有纯结构体/切片字面量上手写深层嵌套视图树，会产生明显的数组方括号、枚举包装与字段名样板噪音；而若盲目照搬外部生态语法，则容易触碰两大陷阱：

1. **Swift `@resultBuilder` / 隐式宏黑盒陷阱**：通过隐藏控制流改写普通代码块，破坏 `v1-modal-kernel.md` 第一公理（局部上下文可判定性），导致 Agent 无法仅凭局部源码判断类型与分配成本。
2. **全文件裸 `<Tag>` JSX 词法污染陷阱**：在普通表达式位置允许无前缀 `<Tag>` 会与小于号运算符 `<` 产生前瞻冲突，拖慢手写 LL(1)+Pratt 解析器，并在流式编辑未闭合标签时严重干扰自举格式化器（`stage1/fmt.keel`）与 LSP 诊断恢复。

更为关键的工程约束是：**能否在不修改现有中端 IR（`include/keel/ir/ir.hpp` 及未来的 Stage-1 Typed HIR）与 LLVM 23 后端一行代码的前提下，提供媲美乃至优于 TSX 的类型安全声明式 UI 体验？**

---

## 2. 核心设计：零 IR 扩容的前端双模语法糖

对 `include/keel/ir/ir.hpp`（第 77–242 行）的审计证实：Keel 现有的 `IrStructLit`（配合 `9c545ca` 已落地的 Zig 风格纯结构体字段默认值）、`IrSliceLit`、`IrEnumLit`、`IrTemplate`、`IrIfExpr`、`IrMatch`、`IrWithExpr` 与 `IrForRange` **已经 100% 覆盖声明式视图树的全部语义原语**。

本提案确立 **「纯前端语法脱糖（Frontend-Only Desugaring）、零新增 IR 节点、零隐式运行期状态」** 原则，提供一套底层同构、互操作无缝的声明式表面语法：

### 2.1 一等主力语法：尾随子元素构造糖（Trailing Children Block）

无需引入任何 XML 闭合标签噪音（相比双闭合 `<Component>...</Component>` 可为 AI Agent 节省约 25% 生成 Token，并彻底消除漏写 `</div>` 错位报错），允许对接收子节点切片的视图组件使用尾随花括号子块：

```keel
@no_suspend
pub fn order_panel(state: ref OrderViewState) -> UiNode {
    return Column(Style { gap: 12, padding: 16 }) {
        Text(f"活跃订单 ({state.orders.len})", Style { size: 18, weight: .bold })

        if state.loading {
            Spinner { size: 24 }
        } else {
            match state.filter_empty() {
                true => EmptyHint { text: "暂无匹配订单" },
                false => List(Style { gap: 8 }) {
                    for item in state.orders {
                        OrderRow {
                            id: item.id,
                            amount_cents: item.amount,
                            on_select: Msg.SelectOrder(item.id),
                        }
                    }
                },
            }
        }
    }
}
```

**确定性静态判定规则（零 `@resultBuilder` 黑盒）**：
- 当且仅当被调用函数或构造器的最后一个形参具有显式标记了 `@ui_children` 的切片类型（如 `children: []UiNode`）时，允许在参数括号 `(...)` 后紧跟 `{ ... }` 子元素块（若其余参数全有默认值，允许简写为 `Column { ... }`）。
- 块内每一项求值类型为 `T`（满足 `T == UiNode` 或实现了显式 `IntoUiNode` 转换，绝不静默吞掉 `Result` 或普通整数，保留 `@must_use` 防漏消费保护！）的表达式、条件分支或 `for` 循环产出项，按源码词法顺序追加至帧级 `ArenaMgr` 分配的子切片中。

### 2.2 可选同构语法：词法隔离 `ui { ... }` 标签块（TSX 亲和模式）

考虑到大模型在海量 HTML/TSX 语料上的强先验，同时提供与 `stage1/templates.keel`（`sql"..."` / `cmd"..."`）一脉相承的 **显式前缀词法块 `ui { ... }`**。仅在 `ui { ... }` 作用域内部启用标签词法模式，外部 Keel 语法保持 100% 零污染：

```keel
@no_suspend
pub fn toolbar(can_save: bool, count: i64) -> UiNode {
    return ui {
        <Row gap={8} align={.center}>
            <Badge label={f"已选 {count} 项"} />
            {if can_save {
                <Button label="立即保存" primary on_click={Msg.Save} />
            } else {
                <Button label="立即保存" disabled />
            }}
        </Row>
    }
}
```

**严格脱糖等价性**：
- `<Button label="立即保存" primary on_click={Msg.Save} />` 在 AST 层直接脱糖为 `Button(ButtonProps { label: "立即保存", primary: true, on_click: Msg.Save })`：
  - 布尔裸属性 `primary` 等价于 `primary: true`；
  - 缺省属性100% 复用现有 Zig 风格纯结构体默认值（`E0804` 继续拦截非纯默认表达式）；
  - 属性展开 `{..base_props}` 直接映射为现有结构体 `..base_props` 语法。
- `ui { ... }` 产出的 `UiNode` 与尾随子块产出的 `UiNode` 类型完全同一，可在同一文件、同一表达式内任意混用。

---

## 3. 完整 KIR 脱糖映射表（证明后端与 IR 零改动）

```mermaid
flowchart TD
    A["表面语法<br/>Column(...) { ... } 或 ui { <Column>...</Column> }"] --> B["Stage-1 Parser / Desugar<br/>类型检查 Props 默认值与 @no_suspend 效应"]
    B --> C1["静态固定子节点<br/>-> IrSliceLit [e1, e2, e3]"]
    B --> C2["含动态 for 子节点<br/>-> IrBlock + Arena 预分配切片 + IrForRange"]
    B --> C3["{if ...} / {match ...}<br/>-> 现有 IrIfExpr / IrMatch"]
    B --> C4["组件环境注入<br/>-> 现有 IrWithExpr (16B 栈帧)"]
    C1 & C2 & C3 & C4 --> D["现有 KIR / Typed HIR<br/>(llvm_backend.cpp 0 行修改)"]
```

具体降级规则如下：

1. **纯静态定长子列表优化（Static Arity Fast Path）**：
   若子块内仅包含 $K$ 个确定单节点表达式（含 `if`/`match` 单节点分支，无动态 `for` 展开），直接降级为单个 `IrSliceLit`（长度 $K$），在当前活跃 `context.mem`（即单帧 `ArenaMgr`）中执行 **1 次连续定长分配**，零动态扩容拷贝。
2. **含 `for` 循环的子列表降级（Pre-Sized Loop Lowering）**：
   若子块内含 `for x in items { <Row .../> }`，前端自动计算静态子项数 $K + \text{items.len}$，生成一段纯标准 `IrBlock`：在帧 `ArenaMgr` 中按精确总长分配一次连续缓冲区，通过现有 `IrForRange` 顺序写入各槽位，块尾表达式返回只读切片 `[]UiNode`。
3. **上下文注入零组件树开销**：
   无需在 UI 树中发明类似 `<ThemeProvider>` 的虚拟包装节点；直接使用语言原生 `with (theme: dark_palette) { Column { ... } }`，直接映射至现有 `IrWithExpr`，运行期仅压入 16B 栈证据帧。

---

## 4. 工具链集成：`keelc fmt`、LSP 与 Agent `--emit-sema-json`

1. **自举格式化器（`stage1/fmt.keel` & `fmt_layout.keel`）**：
   - 尾随子块自动复用现有代码块缩进与结构体多行折行规则（改动量 `< 80` 行）；
   - `ui { ... }` 块当单行属性超过 `max_width` 时自动按每行一属性对齐折行，并幂等归一化自闭合标签 `<Tag ... />`。
2. **面向 AI Agent 的语义快照增强（`--emit-sema-json`）**：
   - 对每个 UI 组件导出完整的 `props_schema`（字段名、类型、是否有默认值、是否为 `Msg` 事件槽），使 AI Agent 无需翻阅组件实现源码即可 100% 消除虚构属性名（Hallucinated Props）错误。
   - 在 `keelc lint` 中内置 `ui-suspending-view` 与 `ui-frame-escape` 静态规则并提供字节偏移级建议。

---

## 5. 验收门禁（Acceptance Gates）

1. **后端零侵入验证**：在不改动 `src/codegen/` 与 `include/keel/ir/ir.hpp` 任何节点定义的前提下，通过 Stage-1 前端脱糖跑通嵌套组件、默认值覆盖、条件分支、`match`、列表 `for` 渲染与 `with` 主题透传全套一致性测试。
2. **自举与格式化幂等门禁**：`keelc fmt` 对尾随子块与 `ui { ... }` 块满足严格二次格式化字节幂等（`fmt(fmt(x)) == fmt(x)`），且 `stage2 == stage3` 自举固定点通过。
3. **帧分配效率门禁**：含 1,000 个动态列表行节点的 `view()` 函数在帧级 `ArenaMgr` 下执行，堆系统调用（`malloc`/`free`）次数严格为 `0`。
