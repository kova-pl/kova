# WebPortableProfile v1、三模式正交边界与统一 TypedHIR 消费合同（KOV-695 / Web C1）

## 1. 源码基线与唯一归属声明

- **合同版本**：`web-portable-profile.v1`
- **核心编译器仓库**（`repo:kovar` -> `kova-pl/kova`）：基线提交 `ffa00842cd1f8b085ea75c797a48b40ec6a33988`（`main`）
- **UI 与 Web 交付仓库**（`repo:kovar-ui` -> `kova-pl/ui`）：基线提交 `7d99127472380c5ab545f739adc927893cf75616`（`main`）
- **唯一前端与语义源原则**：所有 Web 执行目标（`js-esm`、`wasm32`）与服务端宿主（`native`、`js-esm`、`wasm32`）严格共享 `stage1` 唯一词法、语法、类型推导、MVS 借用/值语义与 `TypedHIR + CFG` 事实导出（对接 `KOV-324` 最小事实消费契约），**严禁建设第二套独立 JS parser/sema 或方言分支**。
- **纯 Kova 演进约束**：新增语义门禁、配置契约与下游 Web 组件统一采用纯 Kova（`.kova` `v0.4.2` 统一语法）与标准 Web ESM/JSON 合同演进，不向遗留 C/C++ 视图后端追加耦合逻辑。

## 2. 渲染模式（RenderMode）与执行目标（ExecTarget）正交矩阵

`RenderMode` 描述**页面文档交付与生命周期拓扑**，`ExecTarget` 描述**可移植 Kova 代码编译后的指令载体**，二者严格正交：

| 客户端表面（`ClientSurface`） | 允许的 `RenderMode` | 允许的服务端渲染宿主 | 允许的客户端激活/常驻目标 | 核心约束 |
| :--- | :--- | :--- | :--- | :--- |
| `WebBrowser` | `ssg` / `ssr` / `spa` | `native` / `js-esm` / `wasm32`（`spa` 仅需静态壳） | 零 JS（纯静态 `ssg`/`ssr`）、`js-esm`、`wasm32`、显式混合 `js-esm + wasm32` | 同源视图在服务端 SSR 与浏览器接管下算术、UTF-8 与状态快照语义必须逐位等价 |
| `NativeDesktopOrMobile`（macOS / Windows / Linux / TUI） | **仅允许 `spa`**（违规报 `KWEB0008`） | 不适用（服务端 `native` SSR 服务于 `WebBrowser`，不改变非 Web 客户端分类） | `native`（或受控嵌入式 `wasm32` 插件） | 非 Web 客户端统一共享 `x.ui` 常驻 SPA 场景/路由模型，不引入 HTML/History API 依赖 |

## 3. 有限 TypedHIR 节点与标准库支持/拒绝矩阵（Fail-Closed）

未列入下表或未来新增但尚未完成三端等价验证的 `TypedHIR` 节点，一律按 **`Unknown -> RejectedCompileTime`（`KWEB0001`）** 阻断编译，绝不静默降级或生成未定义 JS 代码。

### 3.1 TypedHIR / CFG 节点矩阵

| 节点类别 | `native` | `wasm32` | `js-esm` | 等价语义与边界裁决 |
| :--- | :--- | :--- | :--- | :--- |
| `ConstScalar`（`bool`, `i8..i64`, `u8..u64`, `f32`, `f64`, `String`） | `SupportedIdentical` | `SupportedIdentical` | `SupportedIdentical` | `i64`/`u64` 在 `js-esm` 使用 `BigInt` + 精确位宽掩码；`i8..i32`/`u8..u32` 使用带位截断的整数运算 |
| `CheckedIntArith` / `WrappingInt64BigInt` | `SupportedIdentical` | `SupportedIdentical` | `SupportedIdentical` | 有界检查溢出返回确定性 `Trap` / `Result.Err`；有符号整除向零截断，除零与 `INT64_MIN / -1` 确定性 `Trap` |
| `FloatIeee754` | `SupportedIdentical` | `SupportedIdentical` | `SupportedIdentical` | 保留 `-0.0` 符号位（`1.0 / -0.0 == -inf`），跨边界序列化时将 `NaN` 载荷规范化为标准 quiet `NaN` |
| `Utf8StringOp` | `SupportedIdentical` | `SupportedIdentical` | `SupportedIdentical` | 字符串长度、切片与哈希统一以 **UTF-8 字节与 Unicode 标量边界**为准；禁止暴露 JS UTF-16 code unit 下标（`KWEB0005`），非标量边界切片确定性报错 |
| `StructEnumMvs` / `ClosureValueCapture` | `SupportedIdentical` | `SupportedIdentical` | `SupportedIdentical` | 遵循可变值语义（MVS）按值隔离，跨 JS/Wasm 边界不共享隐式可变别名 |
| `ControlFlowCfg` / `ResultMatchPropagate` | `SupportedIdentical` | `SupportedIdentical` | `SupportedIdentical` | `match`、`if`、`while`、`Result[T, E]` 显式分支展开，不依赖 C++ 异常栈展开 |
| `DeferDeterministicDrop` / `CancelTokenCheck` | `SupportedIdentical` | `SupportedIdentical` | `SupportedIdentical` | 作用域退出、错误早退与请求取消均按 LIFO 逆序确定性执行清理函数 |
| `OpaqueHostCapabilityCall` | `SupportedIdentical` | `SupportedIdentical` | `SupportedIdentical` | DOM、`Request`、`AbortSignal` 等宿主对象封装于句柄表，禁止裸宿主引用逃逸进纯值结构（`KWEB0009`） |
| `AsyncSuspendPoint` | `SupportedIdentical` | `AdapterRequired` | `AdapterRequired` | `js-esm` 映射 `async/await` 状态机；`wasm32` 由 `C3`/`R4` 经显式状态机或受控 JSPI 适配，未声明适配器时编译期拒绝 |
| `Simd128Intrinsic` | `SupportedIdentical` | `SupportedIdentical` | `RejectedCompileTime` | `SIMD128` 算子固定归属 `wasm32` / `native`，在 `js-esm` 目标报 `KWEB0001` 并提示显式划入 `@wasm_compute` 分区 |
| `RawPointerCast` / `InlineAsm` / `ExternC` | 允许于 `unsafe` 系统包 | 受限于线性内存运行时 | `RejectedCompileTime` | 可移植模块严禁裸指针转换（`KWEB0002`）与 `extern "C"`（`KWEB0003`） |

### 3.2 标准库导入矩阵

- **`SupportedIdentical`**：`std.collections`、`std.text`、`std.unicode`、`std.url`、`std.validate`、`std.uuid`、`std.hash`
- **`AdapterRequired`**：`std.time.monotonic`、`std.rand.seeded`、`std.web.host`（SSG 构建期必须注入确定性种子/固定时钟或显式退出 SSG）
- **`RejectedCompileTime`（`KWEB0004` / `KWEB0007`）**：`std.os`、`std.fs`、`std.process`、`std.net.tcp`、`std.net.udp`、无界同步阻塞 I/O

## 4. 对 KOV-28 与 KOV-151（原 RFC-0006 草案）的正式裁决与去重

| 历史条目 | 裁决结论 | 处置依据与替代合同 |
| :--- | :--- | :--- |
| `KOV-151`：RFC-0006 编号冲突（`KEEL-F20`） | **永久解绑去重** | `RFC-0006` 编号归属既有核心编译架构文档；Web 可移植子集、原生 ESM 发射与 JS/Wasm ABI 统一归口至 `Web 01` 与本合同 `contracts/web/web-portable-profile.v1.md`，不再新增冲突的 `RFC-0006` 副本 |
| `KOV-28`：基于 `TypedHIR` 发射可读无打包器标准 ESM | **采纳（纳入 `KOV-696` C2）** | 仅对通过 `WebPortableProfile v1` 校验的模块发射标准 ES2022 Module，待 `KOV-324` 事实消费接口就绪后实施 |
| `KOV-28`：`RelaxedJsProfile` 用 JS `Number`（53-bit）近似 `i64`/`u64` | **明确否决（`KWEB0006`）** | 同源 SSR（`native`/`wasm32`）与浏览器（`js-esm`）在雪花 ID、哈希、位掩码与金额分值超过 `2^53 - 1` 时会产生静默漂移；`i64`/`u64` 强制保持精确 64 位语义 |
| `KOV-28`：直接复用 JS UTF-16 `String.prototype.slice/length` 作为字符串原语 | **明确否决（`KWEB0005`）** | Emoji（代理对）与多字节中文会导致 SSR 与客户端索引错位及截断乱码；统一使用 UTF-8 字节/标量语义 |
| `KOV-28`：未实现节点回退输出 `throw new Error("todo")` 运行时桩 | **明确否决（`KWEB0001`）** | 违反「不输出假成功产物」原则，未知或不支持节点必须在编译期直接拒绝 |

## 5. 跨轨道最小公共身份合同（`WebSharedIdentity` v1）

为保障 `C2`（ESM 后端）、`U1`/`U6`（语义 HTML/CSS 与统一 SPA 路由）及 `S1`（`RoutePlan`/`RenderPlan`）零阻塞并行开发，冻结以下公共字段名与格式约束：

- `contract_version`：固定 `"web-portable-profile.v1"`
- `compiler_baseline_sha` / `ui_baseline_sha`：40 位小写十六进制 Git Commit SHA
- `build_id`：构建内容摘要标识（格式 `^[a-z0-9][a-z0-9._-]{3,63}$`），用于静态资源指纹与滚动发布防错配
- `abi_version`：无符号整数（当前为 `1`），标识 JS/Wasm/Resume 状态交换二进制与 JSON 协议主版本
- `state_schema_hash`：`sha256:<64hex>`，标识页面/组件可序列化状态结构指纹；SSR HTML 快照与客户端接管模块不一致时拒绝盲目接管并触发受控回退
- `view_template_id`：确定性视图模板标识（如 `vtpl_article_detail_v1`），决不依赖源码行号或内存地址
- `route_id`：逻辑路由唯一键（如 `route.docs.article`），供 `S1` `RoutePlan` 与 `U6` `SpaRouter` 共同索引
- `handler_id`：事件/动作稳定注册键（如 `hdl.comment.submit`），连接 HTML `data-kova-on-*` 与编译产物导出表
- `chunk_id`：按需加载模块标识（如 `chk_editor_wasm_01`），供 manifest 寻址而无需硬编码物理路径
