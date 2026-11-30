# RFC-0011：对齐 NSH 与 Expo Exact 的「原生优先 + 三级渐进自绘」全平台架构（Tier 0 Web/macOS/Win · Tier 1 Linux/Android/iOS）规范

- **RFC 编号**：0011
- **状态**：Historical（设计记录 · 依赖的可选 UI 栈及其 CMake switches 已在 `43380b1c` 移除）
- **归属模块**：历史 `std/ui`（`ui.keel`, `style.keel`, `platform.keel`, 新增 `idiom.keel`, `canvas.keel`, `shader.keel`, `gpu_view.keel`, `hatch.keel`）、`stage1/`（`ui_view_hir.keel` WGSL 静态校验与首帧常量烘焙）、`ui/`（`include/keel/ui/mount_batch.hpp`, `layout_pipeline.hpp`, 新增 `prepared_text.hpp`, `canvas_ops.hpp`, `gpu_surface.hpp`）、`ui_host/`（Tier 0 `web` / `macos_host` / `win32_host` 演进；Tier 1 `gtk4_host` / `android_host` / `ios_host` 及可选嵌入目标 `gpui_embed` / `tui_host`）与 `keel_driver`（历史 `keelc ui verify / evidence / package`、`src/driver/lint_tool.hpp` 新增 `W1228`–`W1229`）；上述可选 UI 栈已在 `43380b1c` 移除
- **前置与关联文档**：[`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md)、[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（R1–R7 模态孤岛）、[RFC-0003（显式视图模型）](0003-explicit-ui-model-and-agent-lints.md)、[RFC-0004（`SlotMap` 信号与四级防重排管线）](0004-agent-first-ui-architecture.md)、[RFC-0005（三路径保状态热刷）](0005-stateful-fast-refresh.md)、[RFC-0008（`ViewHIR` / `.kview` 双轨后端与桌面原生宿主）](0008-split-view-backend-ssr-and-native-shell.md)、[RFC-0010（无头行为原语、编译期 `AgentSchema` 与跨端语义桥）](0010-agent-ui-behaviors-and-bridge.md)

---

## 1. 背景与核心范式：深度对齐 Longbridge NSH 与 Expo Exact

2026 年跨平台客户端领域的两项标杆工作——**Longbridge Native Shell（`NSH`）** 与 **Expo `Exact`**——不约而同地终结了过去十年“Electron 重内存 WebView”与“Flutter 抛弃全部系统控件纯自绘”的二元对立，收敛出一套高度契合 AI 时代的新一代 **All-Platform 原生优先混合范式**：

1. **Write CSS Semantics, Ship the Platform（布局标准统一，系统原生优先，零跨端违和感）**：
   - 作者与 AI Coding Agent 使用统一、熟知的 Web 标准布局词表（Flexbox / CSS Grid、标准属性名）与响应式信号编写一份源码；
   - **优先级铁律为 `Author > Platform > CSS Default`（Zero Tells 零破绽原则）**：凡是作者未显式硬编码的视觉与交互细节，各端全部使用该操作系统真正的原生视图、原生滚动物理、原生文本输入与系统级导航栏——Web 输出真实 DOM + CSS，macOS 走 `AppKit`，iOS 走 `UIKit`，Linux 走 `GTK 4 + GSK`，Android 走原生 `EditText`/弹窗 + 硬件加速 `RenderNode`/原生视图，Windows 走单窗保留树 `Direct2D + DirectComposition` + 原生输入法/文件框。判断标准只有一个：**熟悉该平台母语体验的用户能否看出破绽？**
2. **首帧零脚本阻塞 + 引擎线程一次系统排版 + 主线程永不等待**：
   - 首帧静态常量在编译期直接烘焙进视图计划（Baked First Frame），冷启动首帧上屏前执行 `0` 行重型脚本；
   - 文本由引擎线程调用平台原生字体引擎（`CoreText` / `DirectWrite` / `Pango` / `StaticLayout`）**仅排版一次**并缓存，UI 主线程只做无阻塞挂载与绘制，并独立在系统 VSync 上跑满 120Hz 原生动画。
3. **不妥协的三级渐进自绘与底层逃生舱（`Canvas` · `Shader` · `GpuView` · `Hatch`）**：
   - 在原生视图树内部按需挂载 **2D 指令录制 `Canvas`**、**编译期校验 WGSL `Shader` 图层**与**独立渲染线程零拷贝 `GpuView`**（按需链接，不用则零体积税），并通过类型安全的 **`Hatch`（原生访问舱口）**直接获取底层真实系统视图对象（严守公开 SDK API，100% 符合 Apple App Store 审核规范 2.5.1）。

### 1.1 Keel UI 对齐 NSH + Expo Exact 后的独特语言级优势

| 关键架构维度 | Longbridge NSH | Expo Exact | **Keel UI（`RFC-0008` + `RFC-0010` + `RFC-0011`）** |
| :--- | :--- | :--- | :--- |
| **视图与业务语言边界** | TSX（跑在内置 QuickJS GC 堆）+ Rust `nshm` 双语言双堆 | `.contract` 专用视图 DSL + TS（Hermes 字节码）/ Rust 双工具链 | **100% 单一安全 Keel 语言**（`Stage-1 Typed HIR` 在 `@view` 出口分流，`.bmeta` 同进程按偏移零拷贝直读，**`0` QuickJS/Hermes 虚拟机税、`0` 新 DSL 割裂**；插件热扩展可选挂纯 Keel `x.script.ts`） |
| **系统组件与平台呈现** | AppKit / UIKit / Win32+D2D / GTK4 / Android Views / Web HTML + GPUI/TUI 嵌入 | Web DOM (~20KB) / AppKit / UIKit / Android HWUI+原生输入 / Win & Linux Painter | **完整对齐**：Tier 0 首发 **Web DOM/SSR + macOS AppKit + Windows Win32/D2D/DComp**；Tier 1 扩展 **Linux GTK4 + Android 原生视图/RenderNode + iOS UIKit**，保留 GPUI/TUI 嵌入轨 |
| **按需自绘三剑客** | `Canvas`（含 `OffscreenCanvas` & `DamageScan`）+ `Shader` (WGSL) + `GpuView` (`wgpu`) | Canvas 2D + 完整 SVG + 按需分包 `wgpu` 着色器与游戏层 | **完整对齐三级自绘**（`std.ui.canvas` + 编译期校验 `std.ui.shader` + 零拷贝合成 `std.ui.gpu_view`），未导入时 **0 字节二进制体积增量** |
| **Agent 开发验证闭环** | `nsh test --trace`（审计挂载指令数）+ Agent Skills | 10 指令全端驱动器 + `Seekable Clock` + `verify` + 后台免抢焦点运行 + `evidence` 账本 | **合二为一**：融合 Exact 后台免抢焦点受控时钟驱动/`verify`/`evidence` 账本 + NSH `--trace` 指令数门禁 + 编译器单次报全 20 条可修复诊断 |
| **运行态人机共居能力** | 宿主能力沙箱与签名 `.nshpkg` | 声明式 `grants` 权限门禁 | **独创编译期 `KVW1` `AGNT` 零爬取语义桥**（[RFC-0010](0010-agent-ui-behaviors-and-bridge.md) `snapshot`/`query`/`act` + WebMCP/MCP/AppIntents + 双焦点零抢占 + `undo_source(.Agent)`） |

---

## 2. 平台分级适配路线（Tier 0 $\to$ Tier 1）与「Write CSS, Ship Platform」规则

### 2.1 Tier 0 与 Tier 1 全平台宿主矩阵

共享同一套响应式图、[RFC-0010](0010-agent-ui-behaviors-and-bridge.md) `std.ui.behaviors` 无头行为状态机、以浏览器裸 `<div>` 为对齐基准（Layout Parity Oracle）的 CSS Flexbox/Grid 布局核以及 `MountBatch` 批协议，分两梯队交付：

| 梯队 | 目标平台 | 原生视图与合成底座 | 引擎线程系统排版（`TextEngine`） | 原生滚动、输入法（IME）与公开 API 红线 | 独立打包与嵌入形态 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Tier 0（首发）** | **Web** | 浏览器真实 `HTML + 原子 CSS`（首帧 `0 B` 阻塞脚本，运行时微核 `< 5.5 KB` gz） | 浏览器原生排版引擎（零冗余布局器下发） | 原生滚动与粘性定位、原生 `<input>`/`<textarea>`、浏览器密码填充 | 静态站点 / 流式 SSR / `createKeelRoot` |
| **Tier 0（首发）** | **macOS**（14+） | `AppKit`（翻转坐标 `wantsLayer` `NSView` + `CoreAnimation` + `NSVisualEffectView`） | `CoreText`（引擎线程生成不可变 `CTFrame`，主线程仅调 `CTFrameDraw`） | 原生 `NSScrollView`（触控板橡皮筋回弹）+ 托管 `NSTextField`/`NSTextView`；**严守 Apple 公开 SDK API** | 独立 `.app` 或嵌入 `KeelAppView`（`NSView`） |
| **Tier 0（首发）** | **Windows**（10 1809+ / 11） | 单窗保留树 `Win32 + Direct2D` Flip 交换链 + 按需多层 `DirectComposition` | `DirectWrite`（引擎线程生成字形运行，主线程 `DrawGlyphRun`） | 精确触控板/滚轮滚动 + `TSF`/`Imm32` 输入法 + 原生文件框 + `DWM Mica` & Win11 Snap Layouts | 独立 `.exe` 或嵌入 `KeelAppHwnd` |
| **Tier 1（扩展）** | **Linux**（GTK 4.14+） | `GTK 4`（轻量 `KeelGtkView` 按核心 `Bounds` 布局 + `GskRenderNode` 硬件绘制） | `Pango`（引擎线程排版纯数据字形串，主线程提交 `GskTextNode`） | 原生 `GtkScrolledWindow` + `GtkIMContext`（Wayland `text-input-v3`）+ D-Bus XDG Portals | Flatpak / AppImage 或 `KeelGtkWidget` |
| **Tier 1（扩展）** | **Android**（API 28+） | 硬件加速 `RenderNode` / 原生 `ViewGroup` 混合挂载 + Material 3 波纹与原生弹窗 | `StaticLayout`（引擎线程经批量缓存预排版，单次 `ByteBuffer` 跨 JNI 提交） | 原生滚动视图（像素粘性区间自动重同步）+ 原生 `EditText` + Compose 日期选择器 | `.apk` / `.aab` 或嵌入 `KeelView`（`.aar`） |
| **Tier 1（扩展）** | **iOS / iPadOS**（16+） | `UIKit`（`UIView` + `CALayer` 连续圆角 + 原生 `UINavigationBar` / `UITabBar` / `UISheet`） | `CoreText`（与 macOS 共享 `keel_apple_common` 排版、图像解码与无障碍切分） | 原生 `UIScrollView` + 原生 `UITextField`/`UITextView`（放大镜/通行密钥/触感）；**严守公开 SDK API** | `.ipa` 或嵌入 `KeelUIView`（`.xcframework`） |
| *可选嵌入轨（历史设计，从未实装）* | *GPUI / Terminal* | *Zed GPUI `SurfaceElement` 或终端 `Cell` 字符网格（遵循终端配色带约定）* | *GPUI `WindowTextSystem` / 字符格* | *同一份 `@view` 嵌入现有 GPUI 桌面软件或在 SSH/CLI 终端直接交互运行* | *`KeelGpuiView` / 提案设想的历史 `keelc run --target=tui`（当前无等价目标）* |

### 2.2 四条跨端一致性与零破绽硬规则

1. **`Author > Platform > CSS Default` 零破绽呈现与数字排版规则**：
   - 作者显式撰写的 `Style` 属性最高优先；未指定颜色、字号与控件外框时，各宿主自动退回该系统原生控件母语外观（如 iOS 导航栏按钮自动继承 UIKit 系统动态着色，桌面菜单弹出为紧凑浮层而手机端自动呈现为底部 `Sheet`）。
   - **动态数字强制等宽（`tabular-nums`）**：表格数值列与原地跳变的计数器/行情字段默认推荐 `FontVariantNumeric.TabularNums`（映射 Apple `CoreText` 数字等宽特性、Android `Paint.setFontFeatureSettings("tnum")`、Windows `DWRITE_FONT_FEATURE_TAG_TABULAR_FIGURES` 与 Web `font-variant-numeric: tabular-nums`），配合编译期脏等级降级，数值跳变 **`0` 次文本重排**。
2. **引擎线程一次排版（Layout Text Once）与首帧常量烘焙（Zero-Script Boot）**：
   - `stage1/ui_view_hir.keel` 在编译期将首帧纯常量树与初始默认值直接烘焙进 `.kview` 静态表，应用启动首帧绘制前无需等待任何动态模块初始化；
   - 运行期文本折行与测量仅在引擎线程 `ShapedTextCache` 中发生，产出不可变 `PreparedTextHandle` 随单帧唯一 `MountBatch` 移交主线程直绘。
3. **公开 SDK 红线与类型安全原生访问舱口（`Hatch` & `NativeComponent`）**：
   - Apple 宿主源码严禁调用私有方法、读取未公开键值或硬编码私有类名字符串（内置 CI 静态扫描门禁 `inspect-public-api`，确保 App Store 审核零风险）；
   - 当业务确需操作平台底层真实对象（如挂载原生手势识别器、配置 `UINavigationController` 细节或内嵌 `MKMapView`），通过显式 **`hatch: Option[HatchKey[T]]`** 获取宿主创建的真实 `NSView`/`UIView`/`HWND`/`HTMLElement` 引用，或通过类型受检的原生组件槽接入，绝不污染跨端核心树。
4. **跨平台静态同检与人体工学门禁（`W1228`–`W1229`）**：
   - `std/ui/platform.keel` 补齐 `ios`、`android`、`mobile` 属性包（含 CSS 环境变量映射 `SafeAreaInsets` 与 `KeyboardInset`），单次 `keelc check` 全平台同检且**单次运行全量汇报最多 20 条独立诊断（禁绝 Fail-Fast 单次只报一错拖慢 Agent 循环）**；
   - 新增 `W1228`（`ui-mobile-touch-target`，拦截移动端 `< 44×44pt` 热区）与可选严格规则 `W1229`（`ui-hardcoded-tell`，对标 Exact `no-tells` 审计裸写像素/色值）。

---

## 3. 原生视图树内的「三级渐进自绘体系」（`Canvas` · `Shader` · `GpuView`）

与 NSH 和 Expo Exact 完全对齐：当业务在原生应用内需要完全自主的像素绘制、着色器材质或 120Hz 高吞吐图形时，按复杂度在同一棵原生视图树中直接混用三级自绘原语（全部遵循 **Pay-Only-For-What-You-Use 按需链接原则**）：

```mermaid
flowchart TD
    Tree["同一棵 Keel @view 原生视图树<br/>(默认由真实 AppKit / UIKit / Win32+D2D / GTK4 / Android / DOM 承载)"]

    Tree -->|"常规控件 / 导航 / 表单 / 列表"| Nat["平台原生组件轨 (Zero Tells)<br/>真实原生输入法 · 原生回弹滚动 · 系统弹窗与无障碍"]
    Tree -->|"Level 1: 交互图表 / 矢量图形 / 海报生成"| Cnv["Canvas 2D & OffscreenCanvas<br/>引擎侧录制紧凑 CanvasOp + 同步 is_point_in_path<br/>动画槽直绑 + DamageScan 脏矩形局部原生 2D 回放"]
    Tree -->|"Level 2: 动态流光 / 着色器卡片背景"| Shd["Shader 视图 (编译期校验 WGSL)<br/>单函数 fn shade(uv: vec2f) -> vec4f<br/>绘于原生背景之上、原生子控件之下，离屏自动休眠"]
    Tree -->|"Level 3: 代码编辑器 / 终端 / 3D / 海量图元"| Gpu["GpuView (独立渲染线程 + 零拷贝合成)<br/>IOSurface / 分层 IDCompositionVisual / GdkDmabufTexture / WebGPU<br/>主线程与引擎线程双零阻塞"]
```

### 3.1 第一级自绘：保留式指令录制 2D 画布与离屏光栅（`std.ui.canvas`）

1. **紧凑二进制录制与引擎线程零跨桥命中检测**：
   - `Canvas` 在读取的信号或自身布局宽高变化时，于引擎线程将路径（含 SVG `Path2D`）、变换、渐变、阴影及支持 `tabular-nums` 的文本绘制编码进线性 `Frame ArenaMgr` 的 `CanvasOp` 序列；
   - **`measure_text` 与 `is_point_in_path` / `is_point_in_stroke` 直接在引擎线程本地几何重放算出精确布尔结果**——点击或悬停复杂图表扇区时无需跨线程往返询问平台 UI 线程。
2. **原生动画槽直驱与 `DamageScan` 局部重绘**：
   - 任何数值与颜色参数均支持绑定原生动画节点 `Anim[f32]`；动画过渡期间无需重跑绘制闭包，平台主线程直接在 VSync 时钟上插值，并通过 `DamageScan` 计算受影响包围盒，在 macOS/iOS（`redraw_rect`）与 Windows（保留后备缓冲脏区）上仅执行**局部裁剪重绘**；
   - `OffscreenCanvas` 在后台工作队列复用同一套平台渲染器导出 PNG/WebP（Windows 采用 Direct3D 事件查询异步回读避免卡顿 UI 线程，Web 自动执行远角像素探针防御移动端浏览器画布尺寸静默丢帧，请求带进程级原子 ID 防热重载串号）。

### 3.2 第二级自绘：编译期静态校验的 `Shader` 图层（`std.ui.shader`）

容器可通过 `ShaderView` 挂载一段最高 `64 KiB` 的受检 WGSL 程序 `fn shade(uv: vec2f) -> vec4f`（内置 `keel.size`、`keel.time`、`keel.scale` 与最高 `4096 B` 的类型化 `Uniforms`）：
- **原生子控件无缝叠放**：着色器结果绘制在该节点的背景之上、其内部真实原生子视图（如原生按钮、输入框、标题）之下，天然继承连续圆角裁剪；
- **编译期双遍定位与静态功耗门控**：`stage1` 在编译期完成 WGSL 语法、签名与 `Uniforms` 偏移校验，错误直接定位至 Keel 源码行列；若静态分析确认未读取 `keel.time`，该图层仅在挂载或参数变更时绘制单帧，且滚出视口外时自动停止渲染。

### 3.3 第三级自绘：独立渲染线程零拷贝 `GpuView`（`std.ui.gpu_view`）

针对多光标代码编辑器、240Hz 终端、3D 建模视口、游戏画布或 `remote-paint` 流，开放独立渲染线程上的 `GpuRenderer` 接口（按需分包，未使用的应用零 GPU 管线体积）：
- **macOS & iOS**：渲染线程直接输出至硬件 `IOSurface`，零拷贝挂载为原生视图底层 `CALayer.contents`；
- **Windows（按需分层 `DirectComposition` 彻底根除 Airspace 遮挡）**：对齐 NSH `compose` 架构——无 `GpuView`/`WebView2`/毛玻璃的普通窗口仅用单交换链零额外开销；一旦挂载 `GpuView` 或 `WebView2`，宿主自动在 `DirectComposition` 树中将其独立视觉层精准夹在前后两层 `Direct2D` 交换链之间并同步传递裁剪与透明度，**确保后序兄弟控件、下拉菜单、模态弹窗与 AI 审批浮条 100% 正常绘制在 `GpuView` 和 `WebView2` 之上**；
- **Linux / Android / Web**：Linux 走 GTK 4.14+ `GdkDmabufTexture`（回退 `GdkMemoryTexture`），Android 走硬件 `SurfaceControl` / `AHardwareBuffer`，Web 走独立 `<canvas>` `WebGPU`。

---

## 4. 原生边界细节打磨与 AI 开发/运行双闭环强化

### 4.1 原生宿主交互防坑准则（对齐 NSH & Exact 实战门禁）

1. **托管原生输入框事件旁路监听**：在 macOS（`NSTextField`/`NSTextView`）、iOS 与 Android 表面安装根级非拦截指针监听，确保点击原生输入框内部时，外部打开的浮层仍能立即触发 [RFC-0010](0010-agent-ui-behaviors-and-bridge.md) `OutsidePress` 收起，并精准区分“单击获焦全选”与“拖拽划词保留选区”。
2. **触控板 `< 64ms` 轻点视觉脉冲与弹窗退场毛玻璃保活**：macOS 触控板同帧按下抬起自动保持 `64 ms` `:active` 态（受 `UiClock` 管控，测试驱动模式零等待立即释放）；带系统毛玻璃的模态框关闭时立即移出焦点链但保留原生层级至淡出结束，杜绝材质闪黑。
3. **后台免抢焦点 Agent 驱动模式（Non-Activating Accessory Drive）**：对齐 Expo Exact 的开发体验——当 Coding Agent 在本机后台运行提案中的 `keelc ui-agent macos/windows` 执行自动化验证或截图时，被测原生宿主默认以 **Accessory 非激活模式**（macOS `NSApplicationActivationPolicyAccessory` / Windows `WS_EX_NOACTIVATE` 离屏合成）运行，**绝不弹窗抢走人类开发者正在敲代码的编辑器窗口焦点**（仅在专门测量系统激活态强调色 ΔE00 时显式开启激活标志；该命令从未实装，依赖栈已移除）。
4. **可追溯多端验证证据账本（提案中的 `keelc ui evidence`；从未实装，依赖栈已移除）与颜色保真度矩阵**：每次在 `sim`、`web`、`macos`、`windows`、`linux`、`ios`、`android` 上运行驱动或提案中的 `keelc ui verify`，自动在 `.keel-cache/ui-evidence.jsonl` 记录构建内容指纹与通过凭证；源码改动后旧凭证自动标为 `stale`，PR 检查清晰列出尚未被当前构建验证覆盖的目标宿主，并通过自动化像素对比审计主题强调色在各端原生控件上的 ΔE00 保真等级（`exact` / `best-effort`）。

---

## 5. 分阶段落地路线与硬预算门禁（Speed & Quality Gates）

### 5.1 分阶段实施计划（Tier 0 先行 $\to$ Tier 1 全覆盖）

1. **Phase 1（Tier 0 原生底座打磨：Web + macOS `AppKit` + Windows `Win32/D2D/DComp` + `Canvas`/`Shader`）**：
   - 以浏览器裸 `<div>` 为对齐基准升级 `LayoutPipeline`（完整 Flexbox + CSS Grid + 安全区/键盘环境变量），实装引擎线程一次排版 `PreparedText`（`CoreText` / `DirectWrite` / Web）与编译期首帧常量烘焙；
   - 完善 `macos_host`（公开 API 门禁、托管输入框监听、`NSScrollView`、`64ms` 脉冲、`Accessory` 免抢焦点驱动）与 `win32_host`（Flip 交换链局部重绘、按需分层 `DirectComposition`、`DWM Mica` & Snap Layouts、`TSF` IME）；
   - 落地跨三端 `std.ui.canvas`（`DamageScan` + 同步 `is_point_in_path` + `OffscreenCanvas`）、编译期受检 `std.ui.shader` 与 `Hatch` 访问舱口。
2. **Phase 2（`GpuView` 零拷贝管线、工作台重组件与 Tier 0 `verify`/`evidence` 门禁）**：
   - 落地独立渲染线程 `std.ui.gpu_view`（macOS `IOSurface`、Windows `DirectComposition` 共享交换链、Web `WebGPU`），交付按需加载的 `DockArea`、`DataTable`、`CodeEditor` 与 `DiffView`；
   - 打通 [RFC-0010](0010-agent-ui-behaviors-and-bridge.md) 跨 Web/macOS/Windows 的 `snapshot`/`query`/`act`、提案中的 `keelc ui verify` 与 `keelc ui evidence` 账本（从未实装，依赖栈已移除）。
3. **Phase 3（Tier 1 全平台扩展：Linux `GTK 4` + Android + iOS `UIKit` + 统一打包 CLI）**：
   - 完善 `gtk4_host`（`Pango` 预排版 + `GskTextNode` + `GdkDmabufTexture` `GpuView` + XDG Portals）；
   - 共享 `keel_apple_common` 交付 `ios_host`（`UIKit` 原生栏/底部 `Sheet`/触感/通行密钥 + `.xcframework`）；
   - 交付 `android_host`（`StaticLayout` 预排版 + 单次 `ByteBuffer` JNI `Mounter` + 原生 `EditText`/粘性滚动恢复 + `.aar`），上线提案中的 `keelc ui package` 全平台构建与可选 `gpui`/`tui` 嵌入目标（从未实装，依赖栈已移除）。

### 5.2 持续集成硬预算门禁（对标 Exact `RULES.md` 与 NSH `performance.md`）

| 预算项 | 硬性门禁目标 |
| :--- | :--- |
| **冷启动至首帧可交互（Cold Start）** | Tier 0 桌面原生 **P50 `<= 60 ms`**；Tier 1 移动原生 **P50 `<= 100 ms`**；首帧前业务脚本执行量 **`0 B`**。 |
| **保存至界面呈现热刷（Save-to-Present）** | 历史 `keel-ui dev` Path 0 视图/样式/着色器修改 **P50 `<= 5 ms` / P95 `<= 15 ms`**；Path A 逻辑快链 **`<= 80 ms`**（当前无等价命令）。 |
| **Web 运行时与首包体积** | 流式 SSR 首屏阻塞 JS/WASM **`0 B`**；`keel-ui-resume` 核心运行时 **`<= 5.5 KB` gz**（远低于 Exact `~20 KB` 与 React 19 `~81 KB`）。 |
| **单帧挂载开销（`--trace` 门禁）** | 10,000 节点页面修改单行选中态或等宽数字文本，`MountBatch` 操作条数 **`<= 2`**，文本重排次数 **`0`**，UI 主线程等待引擎线程时间 **`0 ms`**。 |
| **快速门禁壁钟耗时（Warm Gate）** | 单包单行修改后的增量 `keelc check + lint + 受影响 UI 单元门禁` 热缓存总耗时 **`<= 5 s`**（严守 Exact `<= 30s` 铁律并留出 6 倍余量），且一次运行报全所有独立错误。 |
