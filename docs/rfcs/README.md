# Keel RFC 索引

五仓拆分后，[`keel`](../../README.md) 维护核心编译器、标准库、运行时、WASM 工具链和观测服务。[`keel-script`](https://github.com/jihuayu/keel-script) 维护脚本运行时，[`keel-data`](https://github.com/jihuayu/keel-data) 维护数据库、缓存和消息客户端，[`keel-ui`](https://github.com/jihuayu/keel-ui) 维护 UI、View 后端和预览工具，[`keel-text`](https://github.com/jihuayu/keel-text) 是基于 UI 和数据仓的独立写作应用。RFC 编号按仓库解读，例如下表的 RFC-0009 是核心缓存提案，`keel-script` 的同号 RFC 描述脚本运行时。

核心仓提交 `43380b1c` 移除了可选 UI 构建目标和 `KEEL_ENABLE_UI_SIM`、`KEEL_ENABLE_VIEW_BACKEND` 开关。表中的「迁至 `keel-ui`」指独立仓中有对应实现。「核心归档，`keel-ui` 部分落地」指扩展提案曾依赖的可选栈已从核心退役，独立仓已实现表中列出的部分。`keel-ui` 当前源码以 `kovar-ui` 为工具名。

## RFC 矩阵

| RFC | 主题 | 当前状态 | 源码与构建证据 |
| :--- | :--- | :--- | :--- |
| [RFC-0001](0001-wasm-backend-and-core-runtime.md) | WebAssembly 后端、核心运行时和 Stackless ABI | **核心已实现** | `keel_codegen`、`keel_rt_core`、`keel_rt_wasm` 及 CTest 的 `wasm32`、`wasm64`、WASI Preview 2 和 Stackless 协程测试。另见[模态内核规范](../design/v1-modal-kernel.md)和[协程内存分级](../design/coro-memory-tiers.md)。 |
| [RFC-0002](0002-deterministic-wasm-chunking.md) | 确定性 WASM 分块、CAS 复用和加载 | **核心已实现** | `keelc wasm pack-base`、`std/wasm/loader` 和 `keelc_wasm_layered_node_tests`。另见[构建规范](../keel_v0.1_build_spec.md)。 |
| [RFC-0003](0003-explicit-ui-model-and-agent-lints.md) | 显式视图模型与 UI 格式化和 lint | **迁至 `keel-ui`** | 独立仓 `x/ui` 中的视图和属性类型，以及 `tools/kovar_ui` 中的 `ui_fmt`、`ui_lint` 和 `kovar_ui_fmt_lint_tests`。 |
| [RFC-0004](0004-agent-first-ui-architecture.md) | UI 信号、渲染管线和无头仿真 | **迁至 `keel-ui`** | 独立仓 `x/ui/reactive.kova`、`src/ui/layout_pipeline.cpp`、`kovar_ui_sim` 和 `kovar_ui_sim_pipeline_tests`。 |
| [RFC-0005](0005-stateful-fast-refresh.md) | 保状态快速刷新与开发宿主 | **迁至 `keel-ui`** | 独立仓 `kovar-ui dev`、`kovar_dev` 和快速刷新、开发守护进程及 Redbox 测试。 |
| [RFC-0006](0006-agent-first-debug-perf-observability.md) | 调试、性能分析与线上观测 | **核心已实现** | `keelc build --timings`、Crash Packet 解码、`keel_obs`、独立的 `keel-obsd` 和 mTLS 测试。另见[设计总纲](../DESIGN_GOALS.md)和[编译器 ABI 规范](../keel_v0.1_compiler_abi_spec.md)。 |
| [RFC-0007](0007-ai-guided-wasm-code-splitting.md) | 基于交互轨迹的 WASM 分块与源码改写 | **核心已实现** | `--wasm-trace`、`--apply-plan`、`std/wasm/loader/keel-trace-recorder.mjs` 和 `keelc_wasm_ai_split_e2e_tests`。 |
| [RFC-0008](0008-split-view-backend-ssr-and-native-shell.md) | ViewHIR、流式 SSR、KView 运行时和原生宿主 | **迁至 `keel-ui`** | 独立仓 `kovar_view_backend`、`kovar_kview_rt`、Web resume loader、SSR 测试和桌面宿主目标。 |
| [RFC-0009](0009-multi-zone-low-io-storage.md) | 四区目录路由和四态物理存储 | **核心草案** | 构建器已有 CAS。四区路由及 `KPK1` 等存储格式仍是提案，跟踪编号见 RFC 正文。 |
| [RFC-0010](0010-agent-ui-behaviors-and-bridge.md) | Agent UI 行为原语、`AgentSchema` 和语义桥 | **核心归档，`keel-ui` 部分落地** | 独立仓有 `x/ui/behaviors`、`AgentSchema`、`KVW1` 的 `AGNT` 段、Agent bridge 测试和 `kovar-ui verify`。原提案保留完整跨端语义与验收目标。 |
| [RFC-0011](0011-native-first-all-platform-hosts-and-self-drawing.md) | 原生优先宿主和 `Canvas`、`Shader`、`GpuView` 自绘 | **核心归档，`keel-ui` 部分落地** | 独立仓有三级自绘源码与测试，以及桌面、Android 和 iOS 宿主目标。各端的原生构建和行为覆盖取决于宿主配置与实测记录。 |

核心功能的目标及测试注册见[核心 CMake 配置](../../CMakeLists.txt)。UI 的命令、平台选项和验收流程见[独立 UI 仓文档](https://github.com/jihuayu/keel-ui)。各 RFC 中的历史命令、基准和验收记录对应当时的版本。
