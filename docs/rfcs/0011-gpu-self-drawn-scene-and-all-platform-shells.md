# RFC-0011：全平台 120Hz GPU 自绘场景图（`keel_ui_gpu`）、极薄系统协议壳（Tier 0 Web/macOS/Win · Tier 1 Linux/Android/iOS）与 AI 视觉协同层规范

- **RFC 编号**：0011
- **状态**：Active Draft（设计定稿 · 待实装 · CMake Opt-in `-DKEEL_ENABLE_UI_GPU=ON`）
- **归属模块**：`std/ui`（`style.keel`, `platform.keel`, 新增 `idiom.keel`, `gpu.keel`, `ime.keel`, `hatch.keel`）、`ui/`（`include/keel/ui/mount_batch.hpp`, `layout_pipeline.hpp`, 新增 `gpu_scene.hpp`, `glyph_atlas.hpp`, `os_shell_abi.h`）、`ui_gpu/`（`metal_backend.mm`, `d3d12_backend.cpp`, `vulkan_backend.cpp`, `webgpu_backend.cpp`, `cpu_tile_raster.cpp`）、`ui_shell/`（Tier 0 `macos_shell.mm`, `win32_shell.cpp`, `web_canvas_host.mjs`；Tier 1 `wayland_x11_shell.cpp`, `android_shell.cpp`, `ios_shell.mm`）与 `keel_driver`（`keelc ui package`, `src/driver/lint_tool.hpp` 新增 `W1228`–`W1229`）
- **前置与关联文档**：[`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md)、[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（R1–R7 模态孤岛）、[RFC-0003（显式视图模型）](0003-explicit-ui-model-and-agent-lints.md)、[RFC-0004（`SlotMap` 信号与四级防重排管线）](0004-agent-first-ui-architecture.md)、[RFC-0005（三路径保状态热刷）](0005-stateful-fast-refresh.md)、[RFC-0008（`ViewHIR` / `.kview` 双轨后端）](0008-split-view-backend-ssr-and-native-shell.md)、[RFC-0010（无头行为原语、编译期 `AgentSchema` 与跨端语义桥）](0010-agent-ui-behaviors-and-bridge.md)

---

## 1. 背景与第一性原理复盘：为什么必须以「GPU 自绘 + 极薄原生协议壳」作为全平台主引擎？

在 [RFC-0008](0008-split-view-backend-ssr-and-native-shell.md) 的 v1.0 初始桌面宿主验证中，原生端尝试了类似 React Native / 早期 Native Shell（NSH）的**“宿主系统控件映射路线”**——即将 `MountBatch` 中的节点逐一实例化为 AppKit `NSView`、Win32/D2D 子层或 `GtkWidget`。然而，对照 **Zed（GPUI / Blade）**、**Warp**、**Qt 6（Qt Quick SceneGraph）**、**Chromium Viz / Electron** 与 **Expo Exact** 的工程实践，并在迈向 **Tier 0（Web、macOS、Windows）+ Tier 1（Linux、Android、iOS）** 全平台与 AI 深度协同时，“依赖各操作系统原生控件绘制界面”暴露出四大根本天花板：

1. **$6 \times$ 平台渲染语义分裂与复杂样式失真**：
   - 将圆角裁剪、内阴影、`Oklch` 渐变、背景毛玻璃、弹性滚动裁剪与仿射变换分别翻译到 `AppKit`、`Win32`、`GTK 4`、`UIKit`、`Android Views` 与 `DOM` 六套截然不同的保留式控件树上，每加一个视觉特性都要填平六端裁剪顺序、透明度合成与坐标原点差异；
   - 原生控件数量一旦突破 `5,000–10,000` 个（如多栏 IDE、密集金融行情表、节点画布），`NSView` / `GtkWidget` / JNI `android.view.View` 的对象分配与主线程遍历开销迅速击穿 `8.33 ms`（120Hz）帧预算。
2. **自定义 GPU 图元与普通控件之间的「Airspace（空域撕裂）」死结**：
   - 现代 AI 原生软件（如 Zed、Warp、Cursor、富交互终端、流式 Diff 编辑器、节点编排画布及 `remote-paint` 远程渲染器）需要在列表行、气泡卡片与输入框内部无缝混排代码高亮、贝塞尔连线、实时图表与自定义着色器；
   - 在系统原生控件树中局部挖洞嵌入 GPU 画布，在窗口高频缩放与惯性滚动时必然遭遇跨层同步延迟（Resize Lag）、Z 轴遮挡反转与离屏拷贝损耗；唯有像 **Zed GPUI / Warp** 那样**整窗共享唯一一块硬件交换链（Single-SwapChain Uber-Pass），用同一套 GPU 管线统一自绘所有按钮、文本、边框、阴影与画布**，才能实现零撕裂的 120Hz/240Hz 丝滑合成。
3. **AI Coding Agent 跨平台视觉自检的确定性缺失**：
   - 若界面由各 OS 原生控件绘制，运行在 Linux 无头容器中的 Coding Agent 根本无法获知该页面在 macOS、Windows 或 iOS 上的真实折行、圆角裁剪与视觉对比度；
   - 采用**统一 GPU 自绘管线**后，Linux CI 上的 `SimWindow`（挂载软件光栅化或 Vulkan `Lavapipe` 后端）与 macOS `Metal`、Windows `Direct3D 12`、iOS `Metal`、Android `Vulkan` 执行 **100% 同一套着色器数学公式与布局引擎**——Agent 在纯无头环境下即可产出像素级一致的快照与动画序列图（`film`）完成闭环视觉审计。
4. **AI 运行态共居视觉原语（Ghost Preview / 双焦点光标 / 行内流式补全）无法在黑盒原生控件内绘制**：
   - [RFC-0010](0010-agent-ui-behaviors-and-bridge.md) 定义了非抢占式 `AgentFocus` 协同焦点、`stage_changes` 幽灵预演与 `AgentPolicy.Confirm` 锚定审批。若输入框是封闭的 `NSTextField` 或 Win32 `EDIT` 控件，框架无法在人类光标旁以半透明虚影同框渲染 AI 建议补全、跨字段溯源连线或局部 Diff 高亮；自绘引擎则掌控每一个字形（Glyph）与像素层的混合权。

### 1.1 破解早期自绘框架（Flutter / 早期 QML）两大历史痛点的「Zed GPUI 范式」

传统自绘框架曾饱受两点诟病：**① 移动端/桌面端输入法（IME）与字体发虚违和**；**② Web 端强塞 2MB+ CanvasKit 导致首屏慢、无法 SEO 与 `Ctrl+F` 失效**。Keel UI 依托既有双轨架构给出彻底解法：

| 关键维度 | 传统纯自绘（Flutter） | 宿主控件映射（React Native / NSH） | **Keel UI 全平台方案（GPU 自绘场景图 + 极薄系统协议壳 + Web 双模）** |
| :--- | :--- | :--- | :--- |
| **窗口内部像素渲染** | Skia / Impeller 全自绘（引擎包体 10–20MB） | OS 原生 `UIView`/`NSView`/`HWND` 绘制 | **6 类实例化 GPU 超管线 100% 自绘**（仅针对 UI 图元定制，运行时增量 **`< 450 KB`**，零重型通用 2D 引擎包袱） |
| **字体栅格化与清晰度** | 早期自捆字体光栅器，桌面端笔画粗细与系统不一致 | 系统原生文本控件 | **调用各端原生字体光栅器（`CoreText` / `DirectWrite` / `FreeType+HarfBuzz`）生成灰阶/亚像素位图写入统一 GPU `GlyphAtlas`**，100% 保留系统原生字形微调（Hinting）与 Emoji/CJK 回退链 |
| **输入法（IME）与选区** | 自建通道早期易出现候选框漂移 | 依赖重量级原生输入框控件 | **像素与多光标/AI 虚影 100% GPU 自绘 + 极薄宿主实现无头系统输入协议**（`NSTextInputClient` / `TSF` / `zwp_text_input_v3` / `UITextInput` / `InputConnection`），原生拼音候选窗与移动端软键盘零误差锚定自绘光标 |
| **窗口材质与系统能力** | 常忽略桌面系统级窗口特性 | 原生支持 | **极薄原生壳接管窗口外框**：macOS 真红绿灯 + `NSVisualEffectView` 毛玻璃 + `NSMenu`；Win11 真 `DWM Mica` + `WM_NCHITTEST` 原生分屏浮层（Snap Layouts）；系统原生文件框与分享面板 |
| **Web（Tier 0）策略** | 强推重型 WASM Canvas，破坏文档流与首屏速度 | 映射 HTML DOM | **同源 `@view` 双模自选**：① **Web-DOM/SSR 轨**（`RFC-0008` `0 B` 阻塞脚本流式 HTML + 原子 CSS，浏览器自身 Blink/WebKit 即 C++ GPU 自绘引擎）；② **Web-GPU 自绘轨**（同一套 GPU 着色器直跑 `<canvas>` `WebGPU`，实现重型工作台跨端像素级一致） |

---

## 2. 平台分级矩阵（Tier 0 $\to$ Tier 1）与「造型自绘 · 范式入乡随俗」自适应体系

### 2.1 Tier 0 与 Tier 1 六端演进矩阵

整个渲染引擎 `88%+` 的代码（响应式信号、[RFC-0010](0010-agent-ui-behaviors-and-bridge.md) 无头行为状态机、列式 Flexbox/Grid 布局、保留式场景图、图元批处理、字形图集分配器与无障碍虚拟树差分）跨全平台 **100% 共享**；各平台仅需维护 **600–1,200 行极薄原生协议壳（OS Protocol Shell）** 与 **薄图形后端（Metal / D3D12 / Vulkan / WebGPU）**：

| 阶段梯队 | 目标平台 | 图形自绘后端 | 字体塑形与栅格源 | 极薄原生协议壳职责（Window · IME · A11y · System） |
| :--- | :--- | :--- | :--- | :--- |
| **Tier 0（首发）** | **Web** | **双模**：`WebGPU`（回退 `WebGL2`）自绘 **或** `RFC-0008` 原生 DOM/SSR | `OffscreenCanvas` / FontData 或浏览器原生排版 | `<canvas>` 指针/触控捕获、隐藏 `<textarea>` `CompositionEvent` IME 桥、Shadow ARIA 镜像树、`WebMCP` |
| **Tier 0（首发）** | **macOS**（14+） | **`Metal`**（单一 `CAMetalLayer` + `CADisplayLink` 120Hz ProMotion） | `CoreText`（`CTFont` / `CTLine` 亚像素栅格化） | `NSWindow`（红绿灯内嵌 + `NSVisualEffectView` 背板）、`NSMenu` 顶栏、`NSTextInputClient` IME、虚拟 `NSAccessibility` |
| **Tier 0（首发）** | **Windows**（10 1809+ / 11） | **`Direct3D 12`**（回退 `D3D11`，`DirectComposition` Flip 交换链） | `DirectWrite`（`IDWriteFontFace` ClearType/灰阶） | 单一 `HWND`、`DWM Mica/Acrylic`、`WM_NCHITTEST` 原生 Snap Layouts、Per-Monitor DPI v2、`TSF`/`Imm32` IME、虚拟 `UIA` |
| **Tier 1（扩展）** | **Linux**（Wayland / X11 / KMS） | **`Vulkan 1.3`**（无桌面 CI 自动回退 `Lavapipe` / `cpu_tile_raster`） | `HarfBuzz` + `FreeType` + `Fontconfig` | 原生 Wayland `xdg-shell` + `wp-fractional-scale-v1` + `zwp-text-input-v3`（Fcitx5/IBus）、`AT-SPI2`、D-Bus **XDG Portals** |
| **Tier 1（扩展）** | **Android**（API 28+） | **`Vulkan 1.1+`**（老旧设备回退 `GLES 3.0`，`AHardwareBuffer`） | `HarfBuzz` + `FreeType` + NDK `AFontMatcher` | `SurfaceView` / `ANativeWindow`、`Choreographer` 120Hz、无头 `InputConnection` + `CursorAnchorInfo`、预测性返回手势、虚拟 `AccessibilityNodeProvider`、`AppFunctions` |
| **Tier 1（扩展）** | **iOS / iPadOS**（16+） | **`Metal`**（与 macOS 共享 **95%** 渲染后端代码） | `CoreText`（与 macOS 100% 同源） | `UIWindow` 安全区/灵动岛避让、`CADisplayLink` 120Hz、无头 `UITextInput` + `UIEditMenuInteraction`（原生软键盘/菜单/通行密钥）、`UIFeedbackGenerator` 触感、虚拟 `UIAccessibility`、`AppIntents` |

> **与 `RFC-0008` 既有桌面宿主的平滑演进关系**：`main` 分支已实装的 `macos_host` / `win32_host` / `gtk4_host` 保留为轻量宿主控件兼容模式（`--ui-renderer=host-views`）；启用 `-DKEEL_ENABLE_UI_GPU=ON` 后，原生目标默认切换至本规范的 **`--ui-renderer=gpu` 全自绘管线**，两者消费完全相同的 `.kview` 与 `MountBatch` 上游产物，业务 `@view` 源码 **0 行改动**。

### 2.2 自绘引擎下的「造型统一可控 + 交互入乡随俗（`Author → Idiom → Token`）」

全部像素由 Keel UI 自绘，**绝不意味着在手机上生搬桌面右键小菜单，或在 Mac 上画出 Windows 标题栏**。借鉴 Longbridge NSH 与 Expo Exact 的跨端人体工学经验，在 `std/ui/idiom.keel` 与 `std/ui/platform.keel` 中引入编译期全端同检的交互范式契约：

```keel
package std.ui

pub enum Idiom {
    Desktop,
    Phone,
    Tablet,
    Web,
    Terminal,
}

pub struct IosProps {
    pub status_bar_style: StatusBarStyle = StatusBarStyle.Auto,
    pub haptics: HapticFeedback = HapticFeedback.Default,
    pub safe_area_edges: EdgeMask = EdgeMask.All,
}

pub struct AndroidProps {
    pub edge_to_edge: bool = true,
    pub predictive_back: bool = true,
    pub dynamic_color_seed: bool = false,
}
```

1. **单机六端静态同检**：在 `std/ui/ui.keel` 与 `include/keel/view_backend/view_hir.hpp` 中将 `PlatformMask` 扩展为 `u16`（新增 `PLATFORM_IOS = 0x20`、`PLATFORM_ANDROID = 0x40`、`PLATFORM_TUI = 0x80`），Linux 容器内一次 `keelc check` 同时校验 `macos`、`windows`、`linux`、`web`、`ios`、`android` 全部字段。
2. **`Author → Idiom → Theme Token` 三级默认优先级**：
   - 当 AI Agent 或开发者不显式硬编码像素尺寸与形态时，[RFC-0010](0010-agent-ui-behaviors-and-bridge.md) 的 `std.ui.base` 自绘控件自动按当前 `context.ui_idiom` 切换交互形态与人体工学参数：
     - **`Select` / `Menu`**：在 `Idiom.Desktop` 下自绘为带 `6px` 圆角、支持方向键速选与边缘防溢出翻转的紧凑锚定浮层（行高 `28px`）；在 `Idiom.Phone` 下自动切换为带顶部拖拽指示条、阻尼弹簧手势关闭与触感反馈的底部自绘模态抽屉（`BottomSheet`，最小行高 `48pt`）；
     - **物理滚动与快捷键惯例**：自绘 `Scroll` / `VirtualList` 在 macOS/iOS 启用橡皮筋越界回弹（Rubber-banding）与 `Cmd` 主修饰键映射，在 Windows/Linux 启用精确滚轮步进与 `Ctrl` 映射，在 Android 启用边缘拉伸发光/形变（Stretch Overscroll）物理曲线；
     - **感知均匀 `Oklch` 色彩令牌**：所有自绘背景、边框、阴影与状态态色基于 `Oklch(L, C, H, alpha)` 在编译期生成亮/暗双表，并可零成本混入系统强调色（macOS Accent Color / Windows Accent / Android Material You 壁纸取色）。
3. **新增两项跨平台人体工学 Lint 门禁（`W1228`–`W1229`）**：
   - **`W1228`（`ui-mobile-touch-target`）**：当工程目标含 `ios` 或 `android` 且可点击控件显式指定 `height < 44` 或 `width < 44`（且未设 `hit_slop` 外扩热区）时告警，防止桌面紧凑尺寸直接搬上手机导致误触；
   - **`W1229`（`ui-hardcoded-style-tell`，可选严格模式）**：对标 Expo Exact `no-tells` 规则，提示组件库作者优先使用 `SpaceToken` / `FontToken` / `ColorToken` 而非裸写魔数像素与十六进制色值。

---

## 3. 核心架构一：六图元实例化 GPU 自绘场景图（`keel_ui_gpu`）与布局/文本引擎 v2

### 3.1 从 `MountBatch` 到单遍 GPU 超管线（Single-Pass Uber-Renderer）

延续 [RFC-0004](0004-agent-first-ui-architecture.md) 的双线程无阻塞架构，引擎线程产出的 `MountBatch` 不再创建任何 OS 子控件，而是直接更新主线程保留式扁平场景图（`GpuRetainedScene`），并在每个 VSync 周期将可见视口内的图元按拓扑与裁剪栈编码进线性实例缓冲区（`InstanceArena`）：

```mermaid
flowchart LR
    Engine["引擎线程 (Engine Thread)<br/>SlotMap 信号 + SoA Flex/Grid 布局<br/>+ 原生塑形缓存 ShapedTextCache"] -->|"单帧唯一扁平 MountBatch"| Scene["保留式自绘场景图 (GpuRetainedScene)<br/>(RepaintBoundary 瓦片/图元缓存 + 120Hz 弹簧插值)"]

    subgraph GPU["单交换链 GPU 自绘超管线 (keel_ui_gpu · 每帧 <= 4 Draw Calls)"]
        P1["1. SdfQuad 批次<br/>(圆角框 · 任意粗细边框 · 解析高斯内外阴影 · Oklch 渐变)"]
        P2["2. AtlasGlyph 批次<br/>(R8 灰阶/亚像素 & RGBA8 彩色 Emoji 字形图集)"]
        P3["3. PathTile & CustomWgsl<br/>(SVG 图标 · 贝塞尔连线 · K线/编辑器 · 自定义着色器)"]
        P4["4. AiOverlay 协同层<br/>(AgentFocus 光环 · stage_changes 幽灵值 · 行内补全虚影)"]
    end

    Scene --> P1 --> P2 --> P3 --> P4
```

为什么不需要引入体积高达 15–30 MB 的 Skia？因为 GUI 界面的 **99.5% 视觉元素均可收敛为以下 6 类极简、免 CPU 三角剖分的 GPU 图元**：

| 图元类别 | 实例字节宽 | 核心着色器算法与零分配设计 |
| :--- | :--- | :--- |
| **1. `SdfQuadInstance`** | `64 B` | 片段着色器基于有符号距离场（SDF）单次解析计算**四角独立圆角、非均匀边框抗锯齿、解析误差函数（`erf`）高斯投影/内阴影**以及线性/径向 `Oklch` 渐变。**`0` 顶点剖分**，10,000 个带阴影卡片仅需 `640 KB` 实例缓冲与 **1 次 Instanced Draw**（GPU 耗时 `< 0.12 ms`）。 |
| **2. `GlyphInstance`** | `32 B` | 依托架式打包（Shelf-packing LRU）的 `2048×2048` **`R8` 单色/亚像素图集 + `RGBA8` 彩色 Emoji 图集**。文本字号缩放动画支持双线性距离场平滑过渡，停稳帧精准对齐物理像素网格（Pixel Snapping），彻底杜绝字体发糊。 |
| **3. `AnalyticClipNode`** | `48 B` | GPU Storage Buffer 维护树状圆角矩形 + 2D 仿射矩阵裁剪链（每个图元仅携带 `clip_id: u32` 在片段着色器内做 1–2 层 SDF 交集求值），**多层嵌套圆角滚动框 `0` 模板缓冲（Stencil）切换、合批永不断裂**。 |
| **4. `VectorPathBatch`** | 缓存复用 | 针对图标、流程图连线与折线图，在所属 `RepaintBoundary` 内使用轻量 CPU 扫描线/耳切剖分或 GPU Compute Vello-lite 瓦片化并缓存顶点段；静态图标跨帧 **`0` 重复计算**。 |
| **5. `SurfaceQuad`** | `48 B` | 零拷贝采样解码图片、视频硬件帧（`IOSurface` / `DXGI` / `AHardwareBuffer`）、`remote-paint` 纹理流，以及双遍降采样 Kawase 局部背景毛玻璃（`BackdropBlur`）。 |
| **6. `CustomGpuCallback`** | 按需链接 | 面向 `Canvas` / 代码编辑器 / 终端网格 / 3D 视口开放的底层类型安全渲染通道（`std/ui/gpu.keel`），支持编写受检 `@wgsl` 着色器直接向当前 RenderPass 提交自定义管线；未引用该模块的工程 **0 字节着色器编译器开销**。 |

### 3.2 `MountBatch` `KMB1` v1.1 二进制无损扩展与 AI 视觉协同原语

保持 `include/keel/ui/mount_batch.hpp` 现有 **44 字节定长 `KeelMountOp` 联合体**不变（零缓存行膨胀），将 `KEEL_MOUNT_VERSION` 升至 `2`，扩展操作码以支撑自定义 GPU 画布、输入法锚点与 [RFC-0010](0010-agent-ui-behaviors-and-bridge.md) 的 AI 人机共居视觉反馈：

- `KEEL_MOUNT_SET_TEXT_SELECTION = 8`：下发自绘输入框的光标偏移、选区起止字节区间、IME 预编辑下划线区间（`marked_range`）以及可选的 **AI 行内补全虚影字符串（`ghost_completion`）**；
- `KEEL_MOUNT_SET_AGENT_OVERLAY = 9`：下发 [RFC-0010](0010-agent-ui-behaviors-and-bridge.md) 的非抢占式 `AgentFocus` 协同脉冲光环、`stage_changes` 修改前后对比徽标以及跨组件因果溯源指示锚点；
- `KEEL_MOUNT_SET_CUSTOM_SCENE = 10`：引用同一进程零拷贝或共享内存中的 `CustomScenePacket`（支撑万行语法高亮编辑器、240Hz 终端字符网格与矢量画布）；
- `KEEL_MOUNT_BIND_NATIVE_HOLE = 11`：唯一保留的极少数外部重型系统视图逃生舱（如内嵌原生地图 `MKMapView`、系统相机预览或 `WKWebView`），通过在自绘 `SdfQuad` 层精准打透明合成孔位（Punch-through Compositor Hole）实现无遮挡叠加。

### 3.3 列式 SoA Flexbox + CSS Grid 布局核与 Unicode 多文种塑形缓存 v2

1. **列式 SoA（Structure-of-Arrays）Flexbox + CSS Grid 引擎**：
   - 升级 `src/ui/layout_pipeline.cpp`：将节点热字段（`style_flags`、`constraints`、`measured_size`、`computed_bounds`、`parent_child_links`）按列拆分为紧凑 64B 对齐连续数组，并完整补齐二维 **CSS Grid 子集**（`Fr` 弹性轨道、`MinMax`、`AutoFit` 响应式卡片网格与跨行列 `GridSpan`），彻底终结复杂仪表盘被迫多层套娃 `Row`/`Column` 的痛点；
   - 继续严守 [RFC-0004](0004-agent-first-ui-architecture.md) 的编译期刚性 `BOUNDARY_RELAYOUT_RIGID` 局部截断与无同步几何回读铁律。
2. **多文种 `ShapedTextCache` v2 与等宽数字免重排快车道**：
   - 补齐完整 **Unicode 双向文本算法（UAX #9 BiDi）**、中日韩标点避头尾折行（UAX #14）与字素簇光标步进（UAX #29，确保包含肤色修饰符的复合 Emoji 一次退格完整删除、绝不切碎 UTF-8）；
   - **`tabular_nums`（等宽数字）编译期降级优化**：当动态数值 `Text` 启用等宽数字特性且字符长度上限固定时，`keel_view_backend` 自动将其脏水位从 `DIRTY_LAYOUT` 降级为 **`DIRTY_PAINT`**——高频跳动的股票价格、倒计时与监控指标直接替换 `GlyphInstance` 图集纹理坐标，**全窗 `0` 次布局计算**！

---

## 4. 核心架构二：极薄系统协议壳（`keel_os_shell`）与 Tier 0 / Tier 1 六端实现规范

所有平台宿主共享统一的纯 C 边界头文件 `include/keel/ui/os_shell_abi.h`（仅 **22 个函数指针**，涵盖窗口生命周期、VSync 回调、指针/键盘/触控板手势流、无头 IME 协议、剪贴板/拖拽、无障碍增量树推送与系统原生门户），彻底消灭平台层业务逻辑散落。

### 4.1 无头系统输入法桥（Headless IME Bridge）——自绘输入框零违和的核心秘密

自绘界面中，**绝对不在窗口上叠加透明的原生 `<input>` / `NSTextField` / `EditText` 子视图**（那会导致字体重影與滚动错位），而是由 `std.ui.behaviors` 维护纯 Keel 文本缓冲区（24B German `String` / Rope），由 `keel_ui_gpu` 100% 自绘文字、选区背景、闪烁光标、IME 组字波浪下划线与 AI 灰字补全，同时由极薄壳向操作系统汇报光标物理矩形：

```mermaid
sequenceDiagram
    participant User as "用户敲击键盘 / 触屏软键盘"
    participant OS as "OS 原生输入法服务 (Pinyin / TSF / Wayland / UIKit)"
    participant Shell as "极薄系统协议壳 (keel_os_shell)"
    participant Engine as "Keel 文本状态机 + GPU 自绘管线"

    User->>OS: 键入拼音 "keel"
    OS->>Shell: setMarkedText("keel", selectedRange)
    Shell->>Engine: 提交 IME 预编辑事件 -> 更新 Input 信号槽
    Engine->>Shell: 帧提交 MountBatch (含 GPU 计算的精确光标像素 Rect)
    Shell-->>OS: firstRectForCharacterRange / CursorAnchorInfo = (x, y, w, h)
    OS-->>User: 系统原生候选词浮窗精准贴合在 GPU 自绘光标正下方！
```

- **macOS**：单一根 `KeelMetalView` 实现 `NSTextInputClient` 协议（`insertText:replacementRange:`、`setMarkedText:selectedRange:replacementRange:`、`firstRectForCharacterRange:actualRange:`），完美唤起苹果原生中英输入法、长按重音符号菜单与 `Ctrl+Cmd+Space` 表情面板；
- **Windows**：单一 `HWND` 对接 **Text Services Framework (`ITfContextOwner` / `ITfTextInputProcessor`)** 与 `ImmSetCandidateWindow` 兜底，100% 原生支持微软拼音/搜狗输入法光标跟随、`Win+.` 表情/剪贴板面板与触摸屏软键盘自动弹出；
- **Linux**：直接对接 Wayland `zwp_text_input_v3`（`set_surrounding_text` + `set_cursor_rectangle`）与 X11 `XIM` 兜底，无缝兼容 Fcitx5 与 IBus；
- **iOS & Android**：自绘输入框获焦时激活极薄无头响应器（iOS `UIView<UITextInput>` + `UIEditMenuInteraction`；Android 根 `SurfaceView.onCreateInputConnection` + `CursorAnchorInfo`），既弹出如假包换的系统软键盘、密码通行密钥（Passkeys/Autofill）自动填充条与原生拷贝/翻译水滴菜单，又保持框内像素 100% 由 `Metal`/`Vulkan` 120Hz 自绘！

### 4.2 虚拟无障碍树增量投影（Virtual Accessibility Projection）

由于窗口内只有唯一一个宿主根视图，极薄壳根据保留式场景图中有语义 `Role` 的节点按帧差量合成**操作系统虚拟无障碍对象树**（macOS `NSAccessibilityElement`、Windows `IRawElementProviderFragment`、Linux `AT-SPI2`、iOS `UIAccessibilityElement`、Android `AccessibilityNodeProvider`）：
- 无屏幕阅读器连接时，该投影处于**零开销休眠态（Lazy Activation）**，不在常规帧产生任何字符串拷贝或 COM/ObjC 对象分配；一旦系统开启 VoiceOver / Narrator / TalkBack 立即按需水合全树；
- AI Agent 则直接走 [RFC-0010](0010-agent-ui-behaviors-and-bridge.md) 的内存级 `AGNT` 语义桥（`<= 100 µs`），无需绕行缓慢的操作系统无障碍 IPC。

### 4.3 Tier 0 首发三端专属工程打磨（Web · macOS · Windows）

1. **Web 端双轨自适应（`keel-host-web`）**：
   - **Track W-GPU（`--web-renderer=gpu`）**：WASM 直接通过 `WebGPU`（无支持浏览器自动降级至 `WebGL2` Instanced Draw）运行与桌面端完全一致的 6 类着色器，配合 `ResizeObserver` `devicePixelContentBoxSize` 实现 Retina 屏点对点物理像素对齐；隐藏 `<textarea>` 捕获剪贴板与拼音组字，同时自动挂载 [RFC-0010](0010-agent-ui-behaviors-and-bridge.md) 的 `document.modelContext`（**WebMCP**）——既拥有桌面级 120Hz 自绘画布性能，又让浏览器端 AI Agent 免截屏精准操控！
   - **Track W-DOM（`--web-renderer=dom`，默认用于文档/电商/轻量后台）**：直接走 [RFC-0008](0008-split-view-backend-ssr-and-native-shell.md) 流式 HTML + 原子 CSS + `keel-ui-resume.mjs`，支持在同一页面内通过 `<canvas data-keel-gpu>` 局部混嵌 `WebGPU` 自绘组件。
2. **macOS 端零撕裂窗口缩放与 ProMotion（`macos_shell.mm`）**：
   - 采用 `CAMetalLayer.presentsWithTransaction = YES` 仅在用户拖拽改变窗口大小的同步帧与 `NSWindow` 几何边界原子锁步提交，彻底根除跨平台 GPU 自绘软件常见的“拖窗口右下角时右侧闪烁黑边/白边”顽疾；常规交互帧切回异步直通模式跑满 120Hz。
3. **Windows 端零 WinUI 3 负担与低延迟交换链（`win32_shell.cpp`）**：
   - 彻底摒弃冷启动慢且依赖庞杂运行时的 WinUI 3。采用单 `HWND` + `DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL` + **`DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT`**（将最大帧队列深度压至 `1`，指针跟手延迟降低 `8–16 ms`），通过 `IDCompositionDevice` 将透明交换链合成在系统 `DWM Mica` 背板之上，并精确响应 `WM_NCHITTEST` `HTMAXBUTTON` 激活 Windows 11 原生分屏布局菜单。

### 4.4 Tier 1 扩展三端与动态沙箱/打包工具链（Linux · Android · iOS）

1. **Linux 端零 GTK 依赖纯自绘（`wayland_x11_shell.cpp`）**：
   - 默认自绘宿主直接通过动态加载（`dlopen`）连接 `libwayland-client` / `libxcb` 与 `libvulkan`，**彻底解除对重量级 GTK4 运行时的硬依赖**，使单个静态编译的 Keel Linux 桌面应用体积压至 **`3–5 MB`** 且在任意发行版开箱即跑；文件选择、打开链接、全局快捷键与系统亮暗色监听统一经轻量 D-Bus 调用 **XDG Desktop Portals**。
2. **Android 与 iOS 端高刷移动体验（`android_shell.cpp` / `ios_shell.mm`）**：
   - 引擎与自绘核心编译为单一原生库（Android `libkeel_app.so` 打包进 `.apk`/`.aab`，iOS `KeelApp.xcframework`），Java/Kotlin 与 Swift 胶水层各自严格控制在 **`< 600` 行**；触控采样直接对齐 `Choreographer` / `CADisplayLink` 帧预测点（Motion Prediction），确保列表滑动跟手度媲美系统设置页。
3. **动态插件双沙箱与统一打包 CLI（`keelc ui package`）**：
   - 运行时动态下发的 AI 生成界面卡片或远程扩展直接消费 [RFC-0008](0008-split-view-backend-ssr-and-native-shell.md) + [RFC-0010](0010-agent-ui-behaviors-and-bridge.md) 的 `Ed25519` 签名 `.kviewpkg`（在同一套 GPU 自绘管线上以 120Hz 原生渲染，`BudgetLedger` 硬限节点与图元数）；若业务需要开放完整的第三方 TypeScript 插件生态（对标 VS Code / Raycast / NSH 扩展），可直接选配挂载纯 Keel 编写的 `x.script.ts` 模态沙箱，全程 **0 QuickJS/V8 外部 C 引擎依赖**。
   - 新增 `keelc ui package --target=<web|macos|windows|linux|android|ios>` 一键产出各平台签名分发产物。

---

## 5. 分阶段实施路线与量化性能门禁（Hard Budgets）

### 5.1 分阶段实施计划

1. **Phase 1（统一 GPU 场景图内核、`GlyphAtlas` 与 `SimWindow` 像素级光栅化底座）**：
   - 落地 `include/keel/ui/gpu_scene.hpp`、`glyph_atlas.hpp`、`os_shell_abi.h` 与 `MountBatch` v2 扩展指令；
   - 实装 SoA Flexbox + CSS Grid 布局核、`ShapedTextCache` v2（BiDi + CJK + `tabular_nums` 快车道）以及供 CI 无头像素回归使用的确定性 `cpu_tile_raster` / Vulkan `Lavapipe` 后端。
2. **Phase 2（Tier 0 全自绘首发：macOS `Metal` + Windows `D3D12/DComp` + Web `WebGPU`/SSR 双模）**：
   - 实装 `macos_shell.mm`（`CAMetalLayer` 零黑边同步缩放 + `NSTextInputClient` + 虚拟 `NSAccessibility` + `CoreText` 图集）、`win32_shell.cpp`（Waitable Flip 交换链 + Mica + Snap Layouts + `TSF` IME + 虚拟 `UIA` + `DirectWrite` 图集）与 `web_canvas_host.mjs`（`WebGPU` + `WebMCP`），全面跑通 [RFC-0010](0010-agent-ui-behaviors-and-bridge.md) 的 `keelc ui verify` 视觉/语义双闭环。
3. **Phase 3（Tier 1 全平台收官：Linux Wayland/Vulkan + iOS `Metal` + Android `Vulkan` + `keelc ui package`）**：
   - 实装零 GTK 依赖的 Linux 原生壳 + XDG Portals、复用 macOS Metal 内核落地 iOS 壳、基于 Vulkan + `InputConnection` 落地 Android 壳，打通 `W1228`–`W1229` 移动人体工学门禁与六端一键打包。

### 5.2 硬性能预算与验收门禁（Acceptance Gates）

所有核心指标纳入 CI 自动化基准回归（对标并超越 Expo Exact 与 Zed GPUI 门禁）：

| 验收维度 | 硬性量化预算指标 |
| :--- | :--- |
| **冷启动至首帧像素上屏（Cold Start）** | Tier 0 桌面端（macOS / Windows）**P50 `<= 50 ms`**；Tier 1 移动端（iOS / Android）**P50 `<= 90 ms`**；Web-DOM SSR 首帧阻塞脚本 **`0 B`**。 |
| **热刷新延迟（Save-to-Present）** | 修改 `@view` 布局、圆角阴影或颜色，经 `RFC-0005` Path 0 直刷 GPU 场景图上屏 **P95 `<= 8 ms`**（小于 1 个 60Hz 帧周期，状态与 IME 焦点 100% 保留）。 |
| **120Hz 渲染吞吐与合批效率** | 同屏挂载 **10,000 个带圆角边框、阴影与文本的自绘节点**，全窗首次合成 Draw Calls **`<= 4` 次**，GPU + CPU 主线程单帧提交总耗时 **`<= 1.8 ms`**；局部单信号更新耗时 **`<= 0.15 ms`**。 |
| **二进制体积与内存占用** | 启用 GPU 自绘的最小独立桌面原生应用（Release Strip）体积 **`<= 3.5 MB`**（对比 Electron `~150 MB`、Flutter `~18 MB`）；千节点窗口常驻物理内存（RSS）**`<= 24 MB`**。 |
| **无头像素一致性与 IME 零违和门禁** | 同一 `@view` 用例在 Linux `SimWindow` 离屏光栅与 macOS/Windows/WebGPU 端结构包围盒误差 **`0 px`**；中英日混合输入、Emoji 组合字素退格、窗口拖拽缩放与 `RFC-0010` `AgentFocus` 协同叠加测试集 **100% 零闪烁通过**。 |
