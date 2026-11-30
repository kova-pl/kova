# RFC-0008：同构 Typed HIR 双轨分流、独立视图后端（流式 SSR HTML 与本机原生控件 `.kview`）及模态沙箱规范

- **RFC 编号**：0008（合入 PR #67 时由 `0007` 顺延编号，避免与 [RFC-0007（AI 辅助 WASM 分块）](0007-ai-guided-wasm-code-splitting.md) 冲突）
- **状态**：Historical（内容记录曾以可选 view backend 实装并通过 v1.0 门禁；该可选栈及其 CMake switches 已在 `43380b1c` 移除）
- **归属模块**：`stage1/`（`@view` 子集校验器与 `view_backend/`）、`keel_rt`（轻量 `.kview` 帧执行器与 SSR 流式运行时）、桌面原生宿主桥接层（`ui.host_macos` / `ui.host_win32` / `ui.host_gtk4`）
- **前置与关联文档**：[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（P0 `Stage-1 Typed HIR` 与 `BudgetLedger`）、[RFC-0001](0001-wasm-backend-and-core-runtime.md)、[RFC-0002](0002-deterministic-wasm-chunking.md)、[RFC-0003（零新语法显式视图模型）](0003-explicit-ui-model-and-agent-lints.md)、[RFC-0004（无闭包信号与四级防重排管线）](0004-agent-first-ui-architecture.md)
- **后续依赖提案**：[RFC-0010（无头行为原语、编译期 AgentSchema 与跨端语义桥）](0010-agent-ui-behaviors-and-bridge.md)、[RFC-0011（原生优先全平台宿主与 Canvas/Shader/GpuView 三级渐进自绘）](0011-native-first-all-platform-hosts-and-self-drawing.md)

> **历史说明**：本提案曾随可选 view backend 落地：`ViewHIR v1`、`.kview` `KVW1` 失败关闭校验器、流式 SSR（1,000 节点 `31.17 µs` 无键 / `45.83 µs` 有键、0 堆分配）、`keel-ui-resume.mjs`（`3,463 B` gz）、RFC-8032 Ed25519 `.kviewpkg` 沙箱与 VM，以及 macOS AppKit/CoreText/CA、Win32 DWM Mica/Direct2D/DirectComposition 与 Linux GTK4/Pango/GSK 原生宿主，作为独立可选后端不污染非 UI 工程构建路径。该可选栈及其 CMake switches 已在 `43380b1c` 移除；下文命令与 API 均保留为历史设计记录。

---

## 1. 背景与核心洞察：同源 HIR 为什么要在后端分道扬镳？

采用 [RFC-0003](0003-explicit-ui-model-and-agent-lints.md) 的零新语法显式结构体与标准闭包模型后，UI 视图代码（如 `Column(ColumnProps { ... })`、`Each(EachProps { ... })`）与普通后端业务代码（如 `db.in_tx(|mut tx| { ... })`）在词法、语法、类型推导、模态引用检查乃至 **`Stage-1 Typed HIR`** 层面 **100% 同构**——全部由标准的 `Call`、`StructLit`、`SliceLit`、`Closure` 与 `If`/`Match` 节点组成，中端语义 IR 无需添加任何 UI 专属指令。

然而，在 `Typed HIR` 完成静态语义验证之后，视图函数与系统逻辑函数的物理目标截然不同：

1. **走通用 LLVM 机器码管线的冗余与局限**：一个典型视图组件中 75%–85% 是声明式静态树拓扑、样式常量与信号槽位映射。若全量送入 LLVM 编译为机器码或 `.wasm`，既会因大量标签与样式字面量撑大二进制体积、拖慢热刷新延迟（`50–100ms`），也无法直接产出零运行时的静态 `.html` / `.css` 资产，更无法在禁止加载未公证机器码的客户端环境中动态下发 AI 生成的界面插件。
2. **业界跨端原生方案的“双语言税”教训**：以 Native Shell（NSH）为代表的现代跨端原生 UI 框架证明了“一份声明式组件在桌面端驱动 `AppKit`/`Win32`/`GTK 4` 系统原生控件、在 Web 端输出 `HTML + CSS`、并支持签名包沙箱热加载”的极高工程价值；但受限于传统系统语言编译慢且缺乏视图专用后端，这类方案往往被迫分裂为 **「TSX（跑在内置 QuickJS GC 虚拟机上）+ Rust（跑在原生堆上）」双语言双内存堆架构**，承受跨虚拟机类型桥接损耗，或退回纯原生模式而丧失热更新与动态下发能力。

依托 Keel 的**单源异构编译（Single-HIR, Split-Backend）**架构，编译器只需在 `Stage-1 Typed HIR` 出口处按 `@view` 标记做一次干净分流，即可在 **100% 单一 Keel 语言、零 QuickJS 虚拟机、零跨堆序列化** 的前提下同时交付**极致流式 SSR HTML** 与**本机桌面原生控件应用**。

---

## 2. 双轨分流架构与 `.bmeta` 零拷贝握手协议

```mermaid
flowchart LR
    Src["单一 Keel 工程源码<br/>(业务状态 + @view 显式视图)"] --> HIR["Stage-1 Typed HIR<br/>(100% 同构节点 · 统一类型与模态校验)"]
    HIR --> Bmeta["共享 .bmeta 契约<br/>(结构体精确字节偏移 + Signal 槽位布局)"]

    HIR -->|"普通 fn / update / 协程"| LLVM["现有 KIR -> LLVM 23 后端<br/>(原生机器码 / RFC-0001 WASM)"]
    HIR -->|"@view fn (经合法子集门禁)"| VB["独立非 LLVM 视图后端 (keel_view_backend)<br/>(编译期展开 Props/Style · 静态折叠 · 脏等级标注)"]

    VB --> HTML["产物轨 A：SSR / SSG HTML + 原子 CSS<br/>(预合并 UTF-8 常量块 + 上下文安全转义)"]
    VB --> KView["产物轨 B：紧凑静态类型 .kview 字节码<br/>(驱动 AppKit / Win32 / GTK4 / GPU 宿主)"]

    Bmeta -.->|"同进程按偏移零拷贝直读"| LLVM
    Bmeta -.->|"同进程按偏移零拷贝直读"| KView
    Bmeta -.->|"单遍偏移直读流式输出"| HTML
```

### 2.1 `@view` HIR 合法子集守门员（Subset Gatekeeper）

与 `stage1/comptime_vm.keel` 在共享语法树上约束编译期可求值子集同理，分流口在将 `@view` 函数的 `Typed HIR` 送入 `keel_view_backend` 前执行百行级静态准入校验：

- **允许集合**：底层宿主视图原语与子 `@view` 组件调用、`Props`/`Style` 结构体构造与 `..` 展开（编译期自动内联 `@pure` 样式预设函数）、读取只读 `ViewModel` 字段与 `Rx[T]`/`Signal[T]`/`Memo[T]`、局部不可变 `let` 与 `memo(|| ...)`、纯标量算术比较、`f"..."` 字符串插值、结构化条件与 `Each`/`VirtualList`、以及构造返回 `void`（或派发纯值 `Msg`）的事件绑定句柄。
- **静态拒绝集合**：`unsafe` 裸指针读写、`extern "c"` 外部原生调用、`may_suspend` 阻塞 I/O、无界 `while` 循环以及对外部可变状态的写入（编译器报错引导将重型业务计算收敛至 `update` 或前置派生进 `ViewModel` / `Memo`）。
- **守住 `.bmeta` Early Cutoff**：视图后端严格保持**组件级局部编译（Intra-procedural Lowering）**——子组件调用在编译产物中保留为标准组件符号引用，绝不跨包内联展开子组件私有视图体；修改底层组件内部结构时，上游页面包的 `.bmeta` 100% 命中缓存短路。

### 2.2 以 `.bmeta` 为左右双后端的唯一二进制握手桥梁

尽管普通业务代码走 LLVM、视图代码走独立 `keel_view_backend`，两者在分流前共享完全一致的 `Stage-1` 类型布局表（`.bmeta`）：

- `keel_view_backend` 直接将 `state.total_cents` 或 `item.title` 编译为针对 `ViewModel` 原生指针的**精确字节偏移读取指令**（如 `READ_I64 offset=16`、`READ_STR24 offset=24`）；
- 在本机桌面进程或原生 SSR 服务进程内，LLVM 编译的业务层直接将 `MutIsland` / `ArenaMgr` 中的只读指针递交给视图执行器——**同一个进程地址空间按偏移零拷贝直读 24B German `String` 与标量，0 字节 JSON 序列化、0 次跨虚拟机包装对象分配**。

---

## 3. 产物轨 A：`View HTML Backend`（流式 SSR / SSG 与零闭包按需恢复）

当目标指定输出 Web / 服务端视图时（历史入口为 `keel-ui build --target=web`；当前无等价命令），`keel_view_backend` 将显式 `UiNode` 结构体 HIR 编译为极致吞吐的 HTML 流模板与静态样式资产：

### 3.1 跨层静态子树吞并（Static Subtree Coalescing）与零运行时原子 CSS

1. **多层嵌套常量拍扁**：编译器在 `Typed HIR` 上对不含动态 `Rx` 绑定的连续 `Column`、`Row`、`Text` 开闭标签与静态属性执行跨层常量传播，直接合并为单条连续的只读 UTF-8 字节串（`STATIC_HTML_CHUNK`）。运行期无需在堆或 Arena 中先实例化中间 `UiNode` 结构体再递归遍历，直接退化为对 HTTP 响应缓冲区的顺序 `memcpy`。
2. **编译期原子 CSS 提取**：组件中的静态 `Style` 字段与跨变体伪类（`hover`、`active`、`focus-visible`、暗色主题令牌）在编译期直接按属性归一化哈希生成去重类名（如 `.k_c4a9`），汇总输出为带内容指纹的静态 `.css` 文件或首屏内联 Critical `<style>` 块，运行期 **0 样式计算与字符串拼装开销**。
3. **纯静态页面构建期直出（SSG）**：若入口 `@view` 函数的入参均为编译期常量，直接由 `keelc build` 在构建阶段落盘静态 `.html` 与 `.css` 文件，可直接托管至任意静态 CDN。

### 3.2 类型驱动的上下文感知零冗余防 XSS 转义

依托 `Stage-1 Typed HIR` 的精确静态类型与属性槽语义位置，编译器自动分流转义策略：

- **免转义标量快车道**：孔位类型为 `i8..i64`、`u8..u64`、`f32`/`f64`、`bool` 或受检纯标识符枚举时，编译期静态证明不含 HTML 元字符，直接调用无分支快速数字/布尔写流函数；
- **强制上下文转义**：孔位类型为 `String` 时，按所在位置自动插入 `escape_html_text`（元素正文）、`escape_html_attr`（双引号属性）或 URL 协议白名单校验（`href`/`src`，拦截 `javascript:` 伪协议），从编译器层面根除漏写转义引发的 XSS 漏洞。

### 3.3 Pull-based Run-Once 流式 SSR 与客户端跳步恢复（Resumability）

1. **零订阅边单遍 SSR**：对齐 Solid 2.0 的 Pull-based Run-Once SSR 模型，服务端渲染时完全跳过信号订阅链表构造，仅在请求级 `ArenaMgr`（处理完请求后 $O(1)$ 整块复位，0 GC）中单向按偏移读取当前值直写网络流。
2. **同源锚点与零全量重跑恢复**：`View HTML Backend` 与客户端增量更新表共享同一套节点编号器，在动态条件/列表边界自动写入轻量注释锚点（`<!--k:slot_id-->`）并将交互回调纯值 `Msg` 编码为 `data-keel-msg`。浏览器首屏 **0ms 直接呈现静态 HTML**；后续既可配合 HTMX/表单做 **0 字节客户端脚本**服务端交互，也可配合 [RFC-0002](0002-deterministic-wasm-chunking.md) 的微加载器（或可选轻量脚本目标）仅对动态锚点执行跳步绑定，在用户真正点击时按需唤醒对应分块，无需像 React 水合那样在首屏重跑整棵组件树。

---

## 4. 产物轨 B：`View Native Backend`（`.kview` 字节码、本机原生控件与模态沙箱）

面向脱离浏览器的独立本机桌面应用（对标并升级 Native Shell `NSH`）及运行时动态界面加载场景，`keel_view_backend` 输出紧凑、平台中立、静态类型的 **`.kview` 视图字节码包**：

### 4.1 七大底层宿主原语与本机系统原生控件映射

为防止后端指令集随业务控件无限膨胀，`keel_view_backend` 底层严格锁定 **7 个平台中立宿主原语**——`View`（弹性/网格容器与手势框）、`Text`（支持嵌套富文本片段与省略截断）、`Image`、`Scroll`、`VirtualList`（原生单元格回收池）、`Input`（系统原生编辑框与多语言 IME）、`Canvas / Overlay`（2D/WGSL 自定义绘制与顶层锚定浮层）。诸如 `Button`、`Dialog`、`Popover`、`Menu`、`Tabs`、`Tree`、`DataTable` 等无样式行为与无障碍组件全部用纯 Keel 代码构建于标准库 `ui.base` 之上。

同一个 `.kview` 视图包在不同桌面宿主下直接驱动系统自身的原生视图层次（零内嵌 Chromium / WebView 内存税）：

| 宿主目标 | 原生视图与排版后端 | 交互与打包形态 |
| :--- | :--- | :--- |
| **macOS 桌面端** | `AppKit`（`NSView` / `NSTextField` / `NSVisualEffectView`）+ `CoreText` + `CoreAnimation` | 独立数 MB 级 `.app` 原生包，或作为 `KeelAppView` 嵌入现有 Mac 应用 |
| **Windows 桌面端** | `Win32` + `Direct2D` + `DirectWrite` + `DirectComposition` | 独立 `.exe` 原生应用，完整支持高分屏 DPI 缩放与系统输入法 |
| **Linux 桌面端** | `GTK 4` + `Pango` | 原生 Wayland / X11 桌面窗口，遵循系统主题与屏幕阅读器协议 |
| **GPU 自绘 / 终端 TUI** | 可插拔 `wgpu`/矢量自绘后端（对标 GPUI 嵌入）或终端字符网格后端 | 100% 复用同一份 `@view` 源码与信号更新管线 |

### 4.2 免 QuickJS 的无 GC `.kview` 帧执行器

本机宿主内置仅数百行 C/Keel 代码的确定性 `.kview` 执行器：
- **零虚拟机 GC**：不存在 JS 动态对象、原型链或垃圾回收器；组件初始化挂载与信号局部求值产生的临时字符串及布局盒全部在线性 `Frame ArenaMgr` 上分配，每帧生成 `MountBatch` 移交 UI 主线程后立即 $O(1)$ 清零。
- **双模式数据绑定**：本地静态链接/开发热刷模式下直接按 `.bmeta` 字节偏移零拷贝读取原生 `MutIsland`；远程动态加载模式下自动切换为基于 Schema 字段 ID 的受检只读槽位读取。

### 4.3 复用 v1.0 模态上下文的签名包与 AI 生成界面沙箱（`.kviewpkg`）

支持宿主在发布后按需加载由离线根证书认证、Ed25519 签名的 `.kviewpkg` 动态界面包（用于插件扩展、免发版 OTA 界面热更、或大模型按用户提问实时生成并由服务端校验签名的交互式原生卡片）。

无需另起炉灶发明沙箱配置体系，直接复用 [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) 已锁定的模态上下文槽位：
- **资源硬配额（`BudgetLedger` 扩展）**：在 `with (deadline: .millis(500), budget: view_quota)` 中扩展 `max_view_nodes`（默认上限 `200,000` 个存活原生节点，防止绕过内存配额耗尽系统句柄）、`max_view_depth`（最大嵌套深度 `1,024` 层）与单次事件 CPU 步数上限；超限仅中断当前视图包并保留最后完好画面，宿主进程绝不连坐退出。
- **能力单调收窄（Capability Attenuation）**：通过宿主传入的 `net.allow_egress` 域名白名单与存储作用域槽位严格限制动态界面包可访问的外部能力，且 Release `.kviewpkg` 字节码天然不含任何字符串动态求值（`eval`）入口。

---

## 5. 验收门禁（Acceptance Gates）

1. **双轨分流零污染门禁**：含混合后端业务逻辑与 `@view` 组件的多包工程，在 `Stage-1 Typed HIR` 阶段 100% 共享同一套语法树与类型检查路径，且 `src/codegen/llvm_backend.cpp` 无需新增任何 HTML 或 GUI 控件相关代码。
2. **流式 SSR 静态折叠与安全门禁**：多层静态容器嵌套的基准页面经 `View HTML Backend` 编译后，静态片段合并为最少数量的连续常量块；单核原生 SSR 渲染 1,000 节点动态列表耗时 `<= 50 µs`、请求期间堆 `malloc` 次数为 `0`，且 XSS 注入向量测试集 100% 自动转义拦截。
3. **本机原生跨端与沙箱门禁**：同一份 `.kview` 产物在 `SimWindow`、macOS/Windows/Linux 原生桌面宿主及 SSR HTML 后端下语义结构一致；构造死循环、超深嵌套（`> 1024` 层）与越权域名的恶意 `.kviewpkg` 在模态沙箱下 100% 被预算账本精准熔断，宿主零崩溃、零内存泄漏。
