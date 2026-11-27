# RFC-0006：轻量级 JavaScript 目标后端（`js-esm`）架构与语义边界规范

- **RFC 编号**：0006
- **状态**：Planned / Optional Draft（候选可选后端提案 · 待 v1.0 P0/P1 与 RFC-0001/0002 主线稳定后按需评估）
- **归属模块**：`stage1/`（新增 `js_codegen.keel`, `js_dts_sourcemap.keel`；接入 `keelc_s1.keel`, `bmeta.keel`）、`keel_build`（`src/build/step_dag.cpp`, `.js_ffi` 能力门禁）、`std/`（跨平台子集与 WinterCG 宿主适配层）、微运行时 `std/js/keel_rt.mjs`
- **前置与关联文档**：[`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md)、[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)、[RFC-0001（WASM 后端与核心运行时）](0001-wasm-backend-and-core-runtime.md)、[RFC-0002（确定性可复用 WASM 分块）](0002-deterministic-wasm-chunking.md)、[`docs/keel_v0.1_build_spec.md`](../keel_v0.1_build_spec.md)、[`docs/keel_v0.1_annotations_spec.md`](../keel_v0.1_annotations_spec.md)

---

## 1. 摘要与核心定位

本提案为 `keelc` 设计一条与 LLVM 原生 / WebAssembly 后端平行的**轻量级 JavaScript 目标后端（`--target=js-esm`）**。其定位**不是**在 JavaScript 中模拟整台 64 位原生服务器或替代 [RFC-0001](0001-wasm-backend-and-core-runtime.md) / [RFC-0002](0002-deterministic-wasm-chunking.md) 的 WebAssembly 路线，而是作为**「超小体积、零跨堆胶水的 WASM 互补目标」**：

通过显式裁剪**有栈切栈、常规算术全模式溢出 `trap`、以及 C ABI 原生内存互操作（`@extern(abi: .c)` / `@repr(.packed/.c)`）**三项重度底层包袱，在 `stage1` 完成类型检查、模态孤岛验证（[`v1-modal-kernel.md`](../design/v1-modal-kernel.md) R1–R7）与移动分析（`move_flow.keel`）之后的**高层类型化 KIR / Typed HIR**（对应 `include/keel/ir/ir.hpp` 结构化节点）之上，直接发射符合现代 JS 引擎单态隐藏类（Monomorphic Hidden Classes / Shapes）偏好的原生 **ES2022+ 模块（`.mjs`）**与同源 **TypeScript 类型声明（`.d.ts`）**。

在该裁剪边界下，单个 Keel 业务模块经前端打包器摇树（Tree-shaking）后的最小产物体积可压至 **`0.5–3 KB`**（内置微运行时 `keel_rt.mjs` gzip 后 `< 1.5 KB`，内存分配器代码为 **`0` 字节**），与浏览器 DOM、Web API、Node/Bun 及 Cloudflare Workers 等边缘运行时实现字符串、`Uint8Array` 与 `Promise` 的**零拷贝直通**。

---

## 2. 价值论证：为什么在 WASM 之外引入 `js-esm`？

即使 `RFC-0001` 与 `RFC-0002` 已经将首屏核心 WASM 运行时与确定性分块体积压至 `35–65 KB` 量级，在真实的 Web 生态、边缘计算与跨端 SDK 场景中，纯 WASM 路线依然存在三道由虚拟机物理模型决定的结构性壁垒，这也是 MoonBit、Gleam、Scala.js 等现代静态语言在 WASM 之外专门维护一等 JS 后端的根本原因：

### 2.1 消除 WASM 的「20 KB 地板体积税」与「跨堆序列化墙」

1. **线性内存地板开销**：任何非玩具级 WASM 模块由于运行在隔离的线性字节数组（`WebAssembly.Memory`）之上，必须携带页块分配器（`keel_rt_core` 的 64 KB 页池）与跨边界编解码胶水。若开发者只想将 40 行的参数校验器、路由规则或权限状态机发布给第三方前端应用使用，携带数十 KB 的 `.wasm` 二进制与异步实例化流程（`WebAssembly.instantiate`）显得过于沉重，且无法被 Vite / esbuild / Rollup 按单个导出函数做语法级 Tree-shaking。
2. **跨堆边界拷贝损耗**：在 I/O 与文本编排型负载（如读取 HTTP JSON 请求、操作 DOM 树属性、读写 Cloudflare Workers KV / Headers / D1）中，WASM 必须在「宿主 V8 GC 堆」与「WASM 线性内存」之间反复执行 `TextEncoder.encodeInto` / `TextDecoder.decode` 与字节拷贝。而在 `js-esm` 目标下，Keel 对象直接驻留于宿主 GC 堆，跨边界传参退化为**寄存器级对象引用传递（0 拷贝、0 序列化）**。

### 2.2 兑现面向 AI Coding 的「全栈单源契约闭环」

[`DESIGN_GOALS.md`](../DESIGN_GOALS.md) 与 [`v1-modal-kernel.md`](../design/v1-modal-kernel.md) 确立了以 AI Agent 为默认第一代码作者的设计原则。在真实云原生工程中，后端微服务运行于 Linux 原生环境，而管理后台、客户端 SDK、边缘网关鉴权与表单预校验运行于 JS 引擎。若缺少轻量 JS 目标，团队与 Agent 往往被迫维护「后端一套 Keel 结构体 + 前端一套 TypeScript 接口与 Zod 校验」的双份代码，极易出现枚举变体遗漏、字段重命名失步或边界条件不一致。

引入 `js-esm` 后，同一份纯安全 Keel 包（包含纯值 `struct`、`@json(...)`、`@validate(...)`、穷尽 `match` 与 `Result[T, E1 | E2]` 对称错误契约）可一键双发为**后端原生机器码**与**前端零依赖 `.mjs` + `.d.ts` 包**，彻底消灭跨语言契约漂移。

### 2.3 免链接器的原生按包分块与毫秒级热反馈

在 `js-esm` 目标下，**每个 Keel 包（Package）天然对应一个独立的 `.mjs` ES Module 文件**。依托 `.bmeta` Level-1 头文件契约与 Early Cutoff，修改单个函数内部实现时完全无需唤醒 `lld` 二进制链接器，仅需数毫秒重新写出当前包的 `.mjs` 文本即可交由浏览器原生 `<script type="importmap">`、Vite HMR 或纯浏览器内 Playground Worker 即时执行。

---

## 3. 引入的额外成本与隐性风险账本

引入第二套代码生成后端并非零成本。为避免多后端演进拖慢核心编译器迭代，必须在架构评审阶段明确算清以下四项真实工程成本并设立硬性防线：

### 3.1 头号风险：双语义方言漂移（Semantic Dialect Drift）

- **风险根源**：一旦 `js-esm` 放弃常规算术溢出 `trap`、擦除 `MemManager` 物理内存边界并采用宿主 UTF-16 字符串，同一段无 `unsafe` 的 Keel 代码在极端边界输入下（例如 `i32.MAX + 1`、依赖非 ASCII 字节下标的切片、或单元测试中故意测试 `QuotaExceeded` 内存熔断的用例），会出现 **Native/WASM 触发受控 `trap`、而 `js-esm` 静默产出浮点/宿主 GC 结果** 的分叉。
- **架构对冲成本**：必须在规范层正式确立 **`RelaxedJsProfile`（受控松弛语义档位）**，将允许偏离原生严格模式的语义严格锁死在第 5.2 节列出的 **5 条显式规则**内，严禁后续无序开口子；同时将编译器 Conformance 测试集划分为 `portable`（要求 Native / WASM / JS 三端差分测试输出 100% 逐字符一致）与 `strict-abi`（溢出 `trap`、内存配额、裸布局专项验收）。

### 3.2 标准库宿主适配层（`std` Platform Shims）的双轨维护税

- **成本拆解**：纯算法与数据结构标准库（`std.core`、`std.collections`、`std.encoding.json`、`std.iter`、`std.semver`、`std.validate`）可直接由 Keel 源码编译为 `.mjs`，边际维护成本趋近于零；但触碰底层系统原语的模块（`std.time`、`std.rand`、`std.crypto`、`std.net.http` 客户端）无法链接 C 语言 `AWS-LC` 或 Linux `io_uring`，必须通过 `build.keel` 按 `target` 绑定一套对接 WinterCG / Web 标准（`SubtleCrypto`、`crypto.getRandomValues`、`fetch`、`performance.now`）的薄适配层。
- **管控红线**：严格实施标准库三级准入制（第 5.3 节），**绝不在 `js-esm` 中模拟 POSIX 文件系统、原始 TCP/UDP 套接字或服务端数据库连接池**。

### 3.3 数值边界转换与 MVS 写时克隆微开销

- **成本拆解**：`i64`/`u64` 映射为原生 `BigInt` 保证了 64 位雪花 ID、纳秒时间戳与 64 位 `TypeId` 不丢精度，但 JS 引擎禁止 `BigInt` 与 `Number` 混合运算，代码生成器必须在 `IrCast` / `From` 转换节点精准插入 `BigInt(x)` 与 `Number(x) | 0`；同时，局部 `let mut` 纯值结构体在未被 `move_flow.keel` 证明为最后一次使用（Last-Use）时需发射一次原型浅克隆 `$clone()`。

### 3.4 长期工程代码量总账预估

| 模块组成部分 | 实现语言与仓库挂载位置 | 预估代码规模 | 长期维护负担评级 |
| :--- | :--- | :--- | :--- |
| 高层 KIR / Typed HIR → ES2022+ 生成器 | 纯 Keel（`stage1/js_codegen.keel`） | `1,400–1,800` 行 | 低（与结构化 IR 节点一一对应，无寄存器分配） |
| 同源 `.d.ts` 声明发射与 SourceMap v3 | 纯 Keel（`stage1/js_dts_sourcemap.keel`） | `400–600` 行 | 极低（直接消费 `bmeta` 公开符号与 `Span`） |
| 超薄微运行时 `keel_rt.mjs` | 无依赖标准 ES2022（`std/js/keel_rt.mjs`） | `180–240` 行（gzip 约 `1.2 KB`） | 极低（无内存页池、无协程栈切换器） |
| `std.*` WinterCG / Web 宿主适配桩 | Keel + `@extern(abi: .js)` | `800–1,200` 行 | 中低（仅覆盖时钟、随机、WebCrypto、`fetch`） |
| **合计新增工程体量** | — | **约 `2,800–3,800` 行** | **可控（纯 Stage-1 旁路挂接，0 行 C++ 后端改动）** |

---

## 4. 选型决策矩阵：什么时候该使用 `js-esm`？

开发者与 AI Agent 在配置目标三元组时，遵循以下明确的分工边界：

| 评估维度 | 原生目标（`linux/macos`） | 标准 WASM 目标（`wasm32`，RFC-0001/0002） | 轻量 JS 目标（`js-esm`，RFC-0006） |
| :--- | :--- | :--- | :--- |
| **最小单包交付体积** | 数百 KB 至数 MB（静态单二进制） | `15–45 KB`（含 `keel_rt_core` 线性页池） | **`0.5–3 KB`**（原生函数级 Tree-shaking） |
| **与 JS / DOM / Edge API 互调** | 不适用 | 需跨线性内存编解码与字节拷贝 | **零拷贝直通**（原生 `string` / `Uint8Array`） |
| **64 位密集算术与位运算吞吐** | 峰值原生速度（`1.0x`） | 接近原生（约 `0.6x–0.85x`，支持 SIMD） | 偏慢（`BigInt` 约 `0.1x–0.3x`，无 SIMD） |
| **模态内存岛物理隔离与配额** | 100% 物理隔离 + `BudgetLedger` 硬配额 | 100% 物理线性内存页池 + 硬配额 | **静态检查保留、运行期委托宿主 GC** |
| **常规算术溢出保证** | 全模式确定性 `ArithmeticOverflow` `trap` | 全模式确定性 `ArithmeticOverflow` `trap` | **松弛快速模式**（仅除零与 `.checked_*` 检查） |
| **复用 C 库（如 `AWS-LC`）** | 原生静态内嵌 | `clang --target=wasm32` 编译复用 | **不支持**（改调宿主 `SubtleCrypto` 等） |
| **单包重编与热刷新耗时** | Debug 三层快链 `< 100ms` | 需经 `lld::wasm::link` 链接 | **`< 10ms`**（直出 `.mjs` 文本，免链接器） |

### 4.1 明确推荐使用 `js-esm` 的四大场景

1. **前后端同源共享的领域模型、协议校验与轻量 SDK**：将纯值 `struct`、`@json`、`@validate`、业务状态机编译为 `< 5 KB` 的零依赖 NPM 包（自带 `.d.ts`），供前端工程或 Node/Bun 服务直接导入。
2. **I/O 与字符串编排型边缘函数（Edge Serverless）**：在 Cloudflare Workers、Vercel Edge、Deno Deploy 中编写路由聚合、JWT/HMAC 鉴权、A/B 规则计算与 SSE 流式转发（零拷贝对接宿主 `Request` / `Response` / `ReadableStream`）。
3. **高频宿主对象交互与薄渲染桥接**：需要高频操作浏览器 DOM、Canvas 2D/WebGPU 上下文或第三方 JS 组件实例，且不希望承担高频 JS↔WASM 跨界调用与字符串拷贝成本的胶水模块。
4. **纯浏览器端免后端即时编译预览（Playground / 在线教程沙箱）**：将 `stage1` 编译至浏览器 Worker 后，用户输入 Keel 源码即可在数毫秒内直出 `.mjs` 通过 Blob URL `import()` 运行。

### 4.2 明确不建议使用 `js-esm` 的场景（必须选 `wasm32` 或 `Native`）

1. **密码学哈希/对称加密热循环、数据压缩（`zstd`/`gzip`）、音视频图像像素处理与重度 `u64` 位运算**。
2. **依赖 `@repr(.packed)` / `@repr(.c)` 或精确字节内存布局的二进制网络线协议与存储引擎**。
3. **强依赖「常规算术溢出自动触发 `ArithmeticOverflow` `trap`」或「单租户 `QuotaExceeded` 精确内存字节熔断」的安全关键计算**（在 `js-esm` 中处理金额须使用 `std.math.decimal` 或显式 `.checked_*` 方法）。
4. **多节点确定性分布式故障仿真（`test.sim`）**：统一在原生目标运行以确保与线上服务端 100% 语义同构。

---

## 5. 语义边界与 `RelaxedJsProfile` 契约

为杜绝灰色地带，`--target=js-esm` 执行严格的**「编译期静态硬拒绝红线 + 5 项显式运行期语义松弛契约」**。

### 5.1 编译期静态硬拒绝红线（Hard Compile-Time Rejections）

当目标设为 `js-esm` 时，Stage-1 Sema 与构建图检查器无条件静态拒绝以下四类特性：

- **`E-JS01`（禁止裸指针 `unsafe` 操作）**：拒绝一切 `*T` / `*mut T` 裸指针解引用、指针算术与地址强转（标准库容器内部除外，由平台特化层安全提供）。
- **`E-JS02`（禁止未提供 JS 替代绑定的 `@extern(abi: .c)` 与 `links_native`）**：凡包或其可达依赖闭包包含 `@extern(abi: .c)` 或 `links_native` 原生库声明，且未在 `build.keel` 中为 `target.arch == .js` 绑定纯 Keel / `.js` 实现源文件时，在构建图阶段直接报错阻断。
- **`E-JS03`（禁止物理内存布局指令 `@repr(.packed)` 与 `@repr(.c)`）**：JS 对象无连续线性字节表示；二进制线协议须通过 `std.encoding.binary` 在 `Bytes` / `[]u8`（`Uint8Array` + `DataView`）上显式读写。`@repr(.transparent)` 与枚举判别式宽度 `@repr(.u8 | .u16 | ...)` 正常支持。
- **`E-JS04`（禁止多线程抢占式调度器与内核 DMA 原语）**：拒绝实例化 `OsThreadTaskMgr`、`WorkStealingTaskMgr` 及 `@unique IoBuf` 内核 `io_uring` 接口；运行域统一收敛至单线程事件循环 `LocalTaskMgr`。

### 5.2 显式受控的 5 项运行期语义松弛（`RelaxedJsProfile`）

除以下 5 项显式松弛外，Keel v1.0 的核心静态契约——包括**模态引用格编译期防逃逸（R1–R2）、零 `null` `Option[T]`、未消费 `Result[T, E]` 硬错误、`using`/`errdefer`/`defer` 确定性清理（R6）、纯净故障隔离 `std.err.isolate` 与粘性电平取消（R7）**——在 `js-esm` 下 **100% 完整生效**：

1. **`R-JS1`（常规算术溢出不触发 `trap`）**：`IrBinary` 的常规 `+`、`-`、`*` 直接发射原生 JS 运算符，不插入溢出分支。**保留底线**：整数除零（`rhs == 0`）仍确定性抛出 `KeelTrap(TrapKind.DivisionByZero)`（防止静默产生 `Infinity`/`NaN`）；显式 `IrIntOp`（`.checked_*`、`.wrapping_*`、`.saturating_*`）严格保持与原生后端逐位一致的精确行为。
2. **`R-JS2`（模态内存岛物理分配擦除与宿主 GC 托管）**：`MutIsland`（`ArenaMgr` / `LocalGcMgr`）与 `FrozenIsland` 在编译期照常执行 R1–R5 封闭激活与防逃逸检查，但在运行期物理对象分配直接交由宿主 JS 引擎分代 GC 管理：`freeze(move m)`、`evacuate` 与 `ArenaMgr.destroy()` 编译为零拷贝透传或空操作（Debug 模式下 `freeze` 可选调用浅层 `Object.freeze` 辅助排障），不执行字节级 `BudgetLedger` 硬熔断。**注意**：可复用槽位池 `SlotMap[Tag, T]` 属于纯数据结构，在 `js-esm` 下依然完整保留 `{ idx: u32, gen: u32 }` 代际递增校验，过期 `Handle[Tag]` 访问 100% 确定性返回 `None`！
3. **`R-JS3`（目标指针字宽固定为 32 位）**：与 `wasm32` 一致，`st.target_config.pointer_width = 32`，`usize` / `isize` 按 32 位整数建模并映射为原生 JS `number`，与 `Array.length` 及 `Uint8Array.byteLength` 天然零转换对齐。
4. **`R-JS4`（`String` 采用宿主不可变 `string` 与按需 UTF-8 转换）**：`String` 直接映射为宿主不可变字符串（摆脱 24B German 字符串在纯 JS 中手工模拟字节头的重开销），`++` 与 `==` 直接编译为原生 `+` 与 `===`；调用 `.utf8_bytes()` 时经全局共享 `TextEncoder` 生成 `Bytes`（`Uint8Array`）。跨平台代码应使用字符迭代或标准子串搜索 API，避免硬编码非 ASCII 字节偏移。
5. **`R-JS5`（单线程协作式事件循环执行）**：运行于 JS 单线程 Run-to-completion 模型，任务切换仅发生在 `may_suspend == true` 的 `await` 挂起点。

### 5.3 标准库（`std.*`）三级支持矩阵

| 准入等级 | 覆盖标准库模块 | 在 `js-esm` 下的实现策略 |
| :--- | :--- | :--- |
| **Tier-A：100% 零改动直编** | `std.core`, `std.meta`, `std.err`, `std.iter`, `std.collections`（含 `SlotMap`/`LruCache`）, `std.bytes`, `std.str`, `std.fmt`, `std.math`（含 `Decimal`）, `std.semver`, `std.encoding.*`（`json`/`toml`/`csv`/`binary`/`base64`/`hex`/`url`）, `std.uuid`, `std.validate`, `std.schema` | 纯 Keel 源码直接经 `js_codegen.keel` 编译为独立 `.mjs` 分块并缓存于全局 CAS |
| **Tier-B：WinterCG / Web 薄适配** | `std.time`（`performance.now` / `Date`）, `std.rand`（`crypto.getRandomValues`）, `std.sync`（单线程 `CoMutex` / 4 类 `Channel` / `SingleFlight`）, `std.task`（`task.scope` / `LocalTaskMgr`）, `std.crypto`（桥接 `SubtleCrypto` + 纯 Keel `blake3`）, `std.net.http.HttpClient`（桥接 `fetch` + `AbortSignal`）, `std.obs`（控制台 / OTLP JSON） | 在 `build.keel` 中按 `target.arch == .js` 绑定轻量 `@extern(abi: .js)` 适配源文件 |
| **Tier-C：编译期静态拒绝** | `std.alloc`（`MimallocAllocator`/`OsPageAllocator`）, `std.os.process`, `std.os.signal`, `OsFs`（保留内存版 `MemFs` 与只读 `EmbedFs`）, 原始套接字 `TcpListener`/`UdpSocket` | 导入触碰宿主 OS 内核描述符的类型时直接由能力与目标检查器拦截 |

---

## 6. 编译器实现方案：从高层 KIR 到 ES2022+

### 6.1 编译管线切入点与复用 RFC-0002 单态化归属

```mermaid
flowchart LR
    SRC[".keel 源码"] --> SEMA["Stage-1 Frontend & Sema<br/>(Typed HIR + R1-R7 + move_flow)"]
    SEMA --> BMETA[".bmeta 头文件契约<br/>(Early Cutoff + CAS)"]
    SEMA --> KIR["高层结构化 KIR<br/>(ir.hpp 节点树)"]
    KIR -->|"native / wasm32"| LLVM["libkeel_backend.a<br/>(LLVM 23 + lld)"]
    KIR -->|"--target=js-esm"| JS["stage1/js_codegen.keel"]
    JS --> OUT["<pkg>.<chunk_key>.mjs<br/>+ <pkg>.d.ts + SourceMap v3"]
```

1. **零 C++ 侵入与按包独立 `.mjs` 分块**：`js_codegen.keel` 直接遍历包级高层结构化 KIR，上游依赖包仅读取 `.bmeta` 生成标准 ESM `import * as $dep from "./<dep>.mjs"`。每个包的 CAS `ChunkKey` 计算公式及**泛型单态化确定性归属法则（Coherence Home Rule）** 100% 复用 [RFC-0002 §3.1–§3.3](0002-deterministic-wasm-chunking.md)，彻底杜绝多个 `.mjs` 分块重复生成 `Vec[String]` 等公共特化代码，同时享受浏览器 `Cache-Control: immutable` 零级联失效缓存。
2. **统一 64 位语义指纹 ID**：`IrContextGet`、`IrWithExpr`（`Key[T]` 槽位查找）以及错误联合 `E1 | E2` 跨包判别，统一复用 RFC-0002 定义的 `BLAKE3_64(pkg_fingerprint || "::" || canonical_name)`（在 JS 中以 `BigInt` 十六进制字面量如 `0x8f3a...b1n` 或预注册 `Symbol.for(...)` 表示），完全消除跨模块自增 ID 冲突。

### 6.2 核心类型与 `ir.hpp` 节点映射规范（V8 JIT 友好表示）

为确保生成的 JS 代码充分命中 V8 / JavaScriptCore 的内联缓存（Inline Cache）与隐藏类优化，严格遵循两条物理表示准则：**（1）非嵌套 `Option[T]` 采用 `T | null` 零分配空位压缩；（2）所有 `struct` 编译为构造函数固定顺序赋值的 ES `class`**。

| Keel 类型 / `ir.hpp` 节点 | 生成的 ES2022+ 表示 | 关键语义与引擎优化细节 |
| :--- | :--- | :--- |
| `i8`..`i32`, `u8`..`u32`, `usize`, `isize` | `number` | `IrBinary` `+`/`-` 直发；`i32` 乘法发 `Math.imul(a, b)` 防超 $2^{53}$ 丢精度；整除发 `$rt.divI32(a, b)`（含除零 `trap` 与向零截断）；`IrIntOp` 按位宽精确执行 |
| `i64`, `u64`, `i128`, `u128` | `bigint`（如 `100n`） | 原生精确大整数算术；整除 `$rt.divI64(a, b)` 拦截 `0n` 除零；`wrapping_*` 发 `BigInt.asIntN` / `asUintN` |
| `String` / `IrTemplate` | `string` / 模板字面量 `` `${...}` `` | `++` 发 `+`；`f"id={id}"` 直接发射原生 JS 模板字符串，零中间数组分配 |
| `Bytes`, `[]u8`, `[]mut u8` | `Uint8Array` | `IrSliceSub` `b[s..e]` 发 `b.subarray(s, e)`（O(1) 共享底层 `ArrayBuffer` 零拷贝视图） |
| `Vec[T]`, `[N]T`, `IrSliceLit` | `Array` | 越界访问触发 `KeelTrap(TrapKind.BoundsOutOfRange)`；结构迭代走 32 位 `version` 计数防遍历期篡改（对齐 R4） |
| 非字节切片 `[]T`, `[]mut T` | `$rt.Slice`（`{ arr, off, len }`） | 过程内不切片的整数组只读传参可直接内联解包 |
| 纯值 `struct` / 岛内受管 `struct` | `class Name { constructor(...) }` | 构造函数固定顺序初始化全部字段；纯值结构体生成原型 `$clone()` 方法；`ref mut T` / `ref frozen T` / `ref T` 全部零开销擦除为直接对象引用 |
| **非嵌套 `Option[T]`（`IrWrap::Some/None`）** | **`T \| null`（零装箱空位压缩！）** | `None` → `null`，`Some(v)` → `v`（**0 次堆对象分配**）；仅当 `T` 自身可为 `null`（如 `Option[Option[U]]`）时外层退化为 `{ $s: v }` 盒装 |
| 无载荷 `enum` | 整数常量 `0, 1, 2...` | `IrMatch` 直接降级为原生整数 `switch (v)`，命中紧凑跳转表 |
| 带载荷 `enum`（`IrEnumLit`） | `{ $: tag, f0, f1... }` | 按 `v1-modal-kernel.md` R4 执行拷贝析出绑定至局部 `const`，天然防别名覆写 |
| `Result[T, E1 \| E2]`（`IrWrap::Ok/Err`, `IrTry`） | `{ $: 0, v }` 或 `{ $: errId, e }` | `Ok` 判别式恒为 `0`；`IrWidenError` 映射为编译期常量错误类型 ID 标注，零堆分配 |
| `dyn Trait`（`IrMakeDyn`, `IrDynCall`, `IrVtable`） | `{ d: obj, v: VTABLE_CONST }` | 模块顶层按 `IrVtable` 生成 `Object.freeze({ m0: fn0, ... })` 静态常量虚表 |

### 6.3 控制流提升、MVS 写时克隆与独占可变参数回写

1. **零 IIFE 的表达式语句提升（Expression Lifting）**：
   针对值位置的 `IrIfExpr`、`IrMatch`、`IrCatch`、`IrOrelse` 与 `IrWithExpr`，代码生成器绝不生成慢速闭包 `(() => { ... })()`（既分配闭包又阻断外层 `await` 与 `IrTry` 早退），而是在当前语句前提升声明 `let _t0;`，将各分支 `tail` 表达式编译为 `_t0 = ...;`，保持 100% 扁平单函数控制流。
2. **依托 `move_flow.keel` 的最小化纯值克隆**：
   - 不可变 `let` 纯值结构体与 `ref frozen T`：所有字段不可修改，赋值与传参**一律直接共享 JS 引用，0 次克隆**；展开更新 `IrStructLit { spread_base }` 直接按字段读取构造新 `new S(...)`。
   - 局部 `let mut` 纯值结构体：仅当源变量未被 `move_flow` 标记为最后一次使用且发生按值复制修改时，调用原型方法 `src.$clone()`。
3. **MVS 独占 `mut` 参数多值回写（Copy-in / Copy-out）**：
   对于带纯值或标量 `mut` 参数的函数 `fn advance(mut pos: usize, mut snap: Cursor) -> Result[Token, LexErr]`（不含天然具备堆引用身份的 `ref mut T`），由于 MVS 静态保证了调用期间无其他别名观察中间态，后端将其规范化为返回数组 `[ret, pos, snap]`，调用点发射解构赋值 `[_r0, pos, snap] = advance(pos, snap)`。

### 6.4 静态 `may_suspend` 自动染色、`ScopedSlot` 原型链与 `using`/`errdefer`

1. **基于 `.bmeta` + `@effects_of` 的精准 `async`/`await` 发射**：
   - `may_suspend == false`（含显式 `@no_suspend` 与 `@pure`）：生成普通同步 `function`，调用点零 `Promise` 开销；
   - `may_suspend == true`：生成 `async function`，仅对 `may_suspend` 子调用（含 `IrSelect` 与挂起通道操作）前缀 `await`；
   - 高阶效应多态 `@effects_of(f)`：若单态化或内联后已知实参闭包不挂起则走同步直调；经动态回调接口传入可挂起函数类型时统一 `await cb($ctx, ...)`（JS 原生兼容 `await` 同步返回值）。
2. **O(1) 原型链 `DomainSlot` / `ScopedSlot` 传递**：
   触碰上下文的函数接收隐藏首参 `$ctx`（纯计算无上下文依赖的叶子函数直接省略 `$ctx`）。`IrWithExpr` 编译为 `const $ctx_1 = $rt.withSlots($ctx, ...)`，内部通过 `Object.create($ctx)` 原型继承未修改槽位（单调收紧槽 `deadline` 取 `Math.min`，逃逸闭包在构造时绑定 `AttenuationCap` 快照），出词法块自动丢弃局部变量 `$ctx_1`，物理零栈恢复开销。
3. **`using`、`errdefer` 与 `std.err.isolate` 降级**：
   - `IrTry` 节点已由前端携带 `cleanup_on_err` 语句序列，在 `_t0.$ !== 0` 分支内先按序执行 `errdefer` 再 `return _t0`；
   - 移动撤防 `using let mut res = ...` 编译为附带布尔撤防标志 `let _armed_0 = true;` 的 `try { ... } finally { if (_armed_0) ... }`，在 `move res` 分支置 `_armed_0 = false`；
   - `std.err.isolate(body)` 在编译期已由 R7 静态阻断外层 `mut` 捕获并将父 `MutIsland` 降级为 `TempRo`，运行期仅需用 `try { return { $: 0, v: body($ctx) }; } catch (e) { if (e instanceof $rt.KeelTrap) return { $: 1, e: e.info }; throw e; }` 拦截 `KeelTrap`，即可实现 **100% 零脏数据的单任务故障隔离**。

### 6.5 端到端转译对照示例

**输入 Keel 源码**：

```keel
package edge.coupon

pub struct Coupon {
    pub code: String,
    pub discount_cents: i64,
}

pub enum QuoteErr {
    InvalidAmount,
    Expired(code: String),
}

@pure @no_suspend
pub fn calc_payable(subtotal: i64, c: Option[Coupon]) -> i64 {
    let off = match c {
        Some(v) => v.discount_cents,
        None => 0,
    }
    let rest = subtotal - off
    return if rest > 0 { rest } else { 0 }
}

pub fn quote_order(subtotal: i64, raw_code: Option[String], repo: CouponRepo) -> Result[i64, QuoteErr | DbErr] {
    if subtotal <= 0 {
        return Err(QuoteErr.InvalidAmount)
    }
    let coupon: Option[Coupon] = match raw_code {
        Some(code) => Some(try repo.find_active(code)),
        None => None,
    }
    return Ok(calc_payable(subtotal, coupon))
}
```

**编译产出的 `edge_coupon.mjs`**：

```javascript
import * as $rt from "./keel_rt.mjs";

export class Coupon {
  constructor(code, discount_cents) {
    this.code = code;
    this.discount_cents = discount_cents;
  }
  $clone() {
    return new Coupon(this.code, this.discount_cents);
  }
}

export const QuoteErr = {
  InvalidAmount: () => ({ $: 0x419c8012e4b01101n }),
  Expired: (code) => ({ $: 0x419c8012e4b01102n, code }),
};

// @pure @no_suspend：无 $ctx 首参、Option[Coupon] 走 null 空位压缩、零 Promise 分配
export function calc_payable(subtotal, c) {
  const off = c !== null ? c.discount_cents : 0n;
  const rest = subtotal - off;
  return rest > 0n ? rest : 0n;
}

// 可挂起函数：自动发射 async/await，IrTry 早退与表达式提升完全扁平化
export async function quote_order($ctx, subtotal, raw_code, repo) {
  if (subtotal <= 0n) {
    return { $: 1, e: QuoteErr.InvalidAmount() };
  }
  let coupon;
  if (raw_code !== null) {
    const _t0 = await repo.find_active($ctx, raw_code);
    if (_t0.$ !== 0) return _t0;
    coupon = _t0.v;
  } else {
    coupon = null;
  }
  return { $: 0, v: calc_payable(subtotal, coupon) };
}
```

---

## 7. 超薄微运行时（`keel_rt.mjs`）与 `@extern(abi: .js)` 互操作协议

### 7.1 `keel_rt.mjs` 五大最小原语（gzip 后 `< 1.5 KB`）

1. **`KeelTrap` 与除零/越界守卫**：`class KeelTrap extends Error { constructor(kind, msg) { ... } }`（与业务 `Result` 值通道严格物理隔离，防止 `catch |_| {}` 误吞运行期缺陷），附带 `divI32`、`divI64`、`boundsCheck`。
2. **原型链 `ScopedSlot` 与粘性电平取消（对接原生 `AbortController`）**：实现 `withSlots`、`withDeadline` 与 `withCancelShield`；内部取消位一旦触发即永久置粘性 `canceled = true`（对齐 R7），且底层直接持有标准 `AbortController`，令宿主 `fetch(url, { signal: $ctx.signal })` 零胶水自动响应 Keel 超时与取消。
3. **`taskScope` 结构化并发协调器**：约 70 行代码完整实现 `task.scope` Fail-Fast 协议——任一子任务返回未处理 `Err` 或抛 `KeelTrap` 时立即调用组级 `abort()`，经 `Promise.allSettled` 等待全部同组子任务跑完各自的 `using`/`errdefer`/`defer` 清理块后，再向上返回首个非取消错误。
4. **`Slice` 子视图与纯值结构哈希/相等（`value_equality.keel` 对接）**：提供非字节数组切片包装 `Slice`，以及供纯值 `struct` 作 `Map`/`Set` 键使用的结构化相等与 32 位哈希混合辅助（解决原生 JS `Map` 按对象地址判等导致值类型键查找失效的问题）。
5. **按需摇树的显式精确算术库**：导出 `checkedAddI32`、`checkedAddI64`、`saturatingAddI32`、`f64TotalCmp` 与共享 `TextEncoder`/`TextDecoder` 辅助；业务未调用时由打包器 100% 摇树剔除。

### 7.2 零胶水宿主互操作：`@extern(abi: .js)`、`.js_ffi` 审计与同源 `.d.ts`

对齐 [`keel_v0.1_annotations_spec.md`](../keel_v0.1_annotations_spec.md) 与 [`keel_v0.1_build_spec.md`](../keel_v0.1_build_spec.md) 的供应链权限审计体系，扩展 `.js` 外部 ABI 与包级 `.js_ffi` 能力白名单：

```keel
// keel.mod 须显式声明 capabilities: [.js_ffi]；依赖包升级新增 .js_ffi 时由 keel update 阻断提示审计！

// 1. 不透明宿主引用类型（编译期禁止字段猜测与值克隆，运行期零包装直传宿主对象）
@extern(abi: .js)
pub struct JsRequest

@extern(abi: .js)
pub struct JsResponse

// 2. 绑定外部 ESM 模块同步函数
@extern(abi: .js, module: "./dom_bridge.mjs", symbol: "setText")
@no_suspend
pub fn dom_set_text(selector: String, text: String) -> void

// 3. 绑定返回 Promise 的宿主全局异步函数：自动 await 并将 JS 异常收敛为结构化 JsHostErr
@extern(abi: .js, global: true, symbol: "fetch", catch_promise: true)
pub fn host_fetch(req: JsRequest) -> Result[JsResponse, JsHostErr]
```

同时，`stage1/js_dts_sourcemap.keel` 为每个编译出的包自动生成 `<pkg>.d.ts`（将 `i32`/`f64` 映射为 `number`、`i64` 映射为 `bigint`、非嵌套 `Option[T]` 映射为 `T | null`、`may_suspend` 函数映射为 `Promise<...>`），使外部 TypeScript 工程调用 Keel 模块时获得零 `any` 的完整类型检查与 IDE 自动补全。

---

## 8. 验证策略与三阶段验收门禁（Acceptance Gates）

本提案属于不阻塞 v1.0 核心与 `RFC-0001`/`0002` 主线的正交可选扩展，启动实施时按以下三道门禁验收：

1. **Gate 1：核心语言子集转译、三端差分一致性与微体积门禁**
   - 落地 `stage1/js_codegen.keel` 核心节点降级与 `< 1.5 KB`（gzip）的 `keel_rt.mjs`；
   - 建立 `tests/conformance/portable/` 三端差分测试门禁：同一批纯算法、容器、模式匹配、纯值 `struct`、`SlotMap` 与 `@json` 用例在 `native`、`wasm32` 与 Node/V8 `js-esm` 下输出 **100% 逐字符一致**；
   - 验证含公开 DTO 与 `@json` 解码器的独立包经 `esbuild --bundle --minify` 摇树后总体积 **`<= 3 KB`**。
2. **Gate 2：无染色异步、`task.scope` 取消清理、`.d.ts` 与 SourceMap 门禁**
   - 跑通静态 `may_suspend` 自动 `async/await` 染色、`using`/`errdefer`/`defer` 逆序清理、`std.err.isolate` 单任务熔断以及 `task.scope` + `AbortController` 粘性取消集成测试；
   - 验证生成的 `.d.ts` 通过 `tsc --strict` 零错误校验，且抛出的 `KeelTrap` 堆栈经 SourceMap v3 准确还原至 `.keel` 原始源码文件名与行号。
3. **Gate 3：`build.keel` 集成、`E-JS01..04` 门禁与边缘实战验收**
   - 打通 `keel build -Dtarget=js-esm`、包级 CAS 分块复用、`E-JS01`–`E-JS04` 静态拒绝诊断及 `keel.mod` `.js_ffi` 供应链权限膨胀审计；
   - 完成 Tier-B WinterCG 标准库适配，交付一个同源编译双发至 **Linux 原生容器**与 **Cloudflare Workers（`js-esm`）** 的共享鉴权/协议校验基准模块并验证零跨堆字符串拷贝。
