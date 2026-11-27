# Keel 构建系统与包管理器架构设计规范（v0.1 草案）

关联主规范：[Keel 语言架构与工程设计规范（v0.1 草案）](https://docs.google.com/document/d/1rfz3STur27hhL6app6clck6Ar0FFs2_U8Obciaxg0y4/edit?usp=drivesdk&ouid=116442753431227441648)（第 7 章模块系统与 `.bmeta` 公共摘要、第 8 章声明式构建系统基线）。

文档定位：本文档专门展开 Keel 语言的**同语言可编程构建系统（`build.keel`）与确定性包管理器（`keel.mod` / `keel.lock` / `keel.work`）**完整工程设计。核心理念是吸收 [Zig Build System](https://ziglang.org/learn/build-system/) **"用语言自身编写类型化 Step DAG 构建图"** 的一等可编程体验，结合 [Go Modules](https://go.dev/ref/mod) 的最小版本选择（`MinVer`）、[Cargo Sparse Registry](https://doc.rust-lang.org/cargo/reference/registries.html) 的高性能稀疏索引，以及 [Bazel Hermeticity](https://bazel.build/basics/hermeticity) 的输入密封与内容寻址缓存（CAS），在根除 CMake / Makefile / Shell / `build.rs` 碎片化的同时，守住服务端工程的可复现构建、供应链安全与 AI Coding 可静态自省边界。

## 1. 跨生态构建与包管理体系深度对标

### 1.1 主流工具链架构取舍全景对比

现代系统与后端语言的构建及包管理方案在"易用性、可编程灵活性、可复现密封性、大规模依赖治理"四个维度上存在显著张力。下表对比主流方案与 Keel 的设计坐标：

| 设计维度 | Rust Cargo（Cargo.toml + build.rs） | Zig（build.zig + build.zig.zon） | Go Modules（go.mod / go.sum） | Bazel（Action Cache / CAS） | Keel（keel.mod + build.keel） |
| :---- | :---- | :---- | :---- | :---- | :---- |
| **清单与脚本载体** | 外部 TOML 清单 + 命令式黑盒 `build.rs` 二进制 | ZON 同构数据字面量 + Zig 语言编写 `std.Build` Step DAG | 极简文本指令 `go.mod` + 源码 `//go:generate` 外部命令 | Starlark 方言（`BUILD` / `MODULE.bazel`），独立于业务语言 | Keel 同构纯数据 `keel.mod` + Keel 语言编写 `build.keel` Step DAG |
| **常规项目样板成本** | 极低（目录约定即开箱构建） | 中等（小型库亦需手写约 25–40 行 `build.zig` 样板） | 极低（目录即包，零构建脚本） | 高（须显式维护细粒度 `BUILD` 规则与工具链配置） | 极低（80% 常规包免写 `build.keel` 享默认图；复杂工程无缝接管） |
| **构建图求值安全性** | 低（[build.rs](https://doc.rust-lang.org/cargo/reference/build-scripts.html) 编译为宿主机原生程序直接运行，拥有完整网络/文件权限） | 低（`build.zig` 编译为宿主机构建运行器执行，图构造期可任意访问宿主环境） | 中（`go build` 受控，但 `go generate` 执行任意宿主 Shell 命令） | 高（编译期分析与 [Sandboxing](https://bazel.build/docs/sandboxing) 隔离，但 [Workspace 规则](https://bazel.build/remote/workspace) 仍可能泄漏宿主状态） | 高（`build.keel` 图构造运行于编译器受限 `comptime` 求值器 `BuildEvalDomain`，禁网禁宿主写盘） |
| **代码生成与输入追踪** | 脆弱（靠向 stdout 打印 `cargo::rerun-if-changed` 文本指令与 `mtime` 时间戳，共享非清空 `OUT_DIR`） | 强（[LazyPath](https://ziglang.org/learn/build-system/) 显式连接工具输入与缓存目录输出，不污染源码树） | 弱（生成物常直接提交至 Git，缺少构建图级输入输出追踪） | 极强（每个 Action 显式声明输入与输出文件哈希） | 强（继承 `LazyPath` 强类型数据流边，步骤缓存键使用 BLAKE3 内容哈希而非 `mtime`） |
| **条件编译与配置传递** | 弱类型（[Cargo Features](https://doc.rust-lang.org/cargo/reference/features.html) 全局字符串可加性合并 + `#[cfg]` 未激活分支跳过类型检查） | 强类型（`b.option` 自动生成 `--help`，经 `addOptions` 生成类型化模块） | 文件级构建标签（`//go:build`）与平台文件名后缀 | `select()` 配置分支与平台约束 | 强类型（`b.option[T]` 生成 `build_cfg` 模块且普通分支双侧全量类型检查；平台实现按 `target` 绑定源文件） |
| **包分发与版本决议** | 中心化 [Sparse HTTP 索引](https://doc.rust-lang.org/cargo/reference/registries.html) + SemVer SAT 回溯求解 | 无中心注册表（[Unboxed: Zig](https://nesbitt.io/2026/07/09/unboxed-zig.html)），纯 URL + 内容多哈希定址，无版本求解器 | 模块代理 + [最小版本选择 MVS](https://go.dev/ref/mod) + 主版本路径后缀 `/v2` | Bzlmod（采用 MVS）+ 外部仓库哈希锁定 | 双模支持（Sparse HTTP 索引 + 去中心化 URL/Git 哈希），同主版本 `MinVer` + 跨主版本免改源码并存 |
| **供应链权限管控** | 无语言级能力清单（第三方包与 `build.rs` 可静默发起网络连接或链接未知 FFI） | `paths` 白名单与 64 位 `fingerprint` 防恶意抢注，无包级系统权限约束 | 无包级系统能力约束 | 规则级工具链与沙箱约束 | 一等公民（`keel.mod` 强制声明 `net`/`fs`/`env`/`proc`/`ffi`/`unsafe` 能力白名单，升级时执行权限增量审计） |

### 1.2 为什么坚定选择 Zig 路线而摒弃 Cargo `build.rs`

[Cargo 的构建脚本机制](https://doc.rust-lang.org/cargo/reference/build-scripts.html) 在纯 Rust 小型项目中隐藏了构建复杂度，但在涉及 Protobuf/SQL 代码生成、C/C++ 混合编译、多平台交叉构建与企业级远程缓存时暴露出四个结构性缺陷：

1. **字符串协议与"先运行才知道怎么编译"的黑盒困境**：`build.rs` 与 Cargo 之间通过向标准输出打印 `cargo::rustc-link-lib=...`、`cargo::rustc-cfg=...` 等无类型文本行，以及读写 `OUT_DIR`、`DEP_<LINKS>_<KEY>` 等无类型环境变量通信（详见 [Outputs of the Build Script](https://doc.rust-lang.org/cargo/reference/build-scripts.html)）。IDE 语言服务（`rust-analyzer`）与 AI Agent 如果不真正在宿主机上编译并运行第三方依赖的 `build.rs`，就无法获知生成的代码路径与条件编译符号。
2. **共享脏目录 `OUT_DIR` 与 `mtime` 缓存失效隐患**：Cargo 明确规定在重构建之间不清空 `OUT_DIR`，且 `cargo::rerun-if-changed` 仅依赖文件系统最后修改时间戳（`mtime`）判定变化（若遗漏声明则回退为扫描整个包目录，详见 [Change Detection](https://doc.rust-lang.org/cargo/reference/build-scripts.html)）。一旦脚本遗漏某个头文件或环境变量输入，就会直接复用陈旧产物造成难以排查的跨机器构建不一致。
3. **交叉编译时的宿主/目标语义混淆**：由于 `build.rs` 本身是运行在宿主机上的二进制，开发者极易在脚本内误用编译期 `#[cfg(target_os = "...")]`（实际检测的是宿主机而非目标平台），必须改读字符串环境变量 `CARGO_CFG_TARGET_OS`（详见 [Inputs to the Build Script](https://doc.rust-lang.org/cargo/reference/build-scripts.html)）。
4. **全局 Feature 合并引发的依赖污染**：[Cargo Features](https://doc.rust-lang.org/cargo/reference/features.html) 假定所有特性开关严格可加（Additive），在依赖图中对同一包的特性取并集。尽管 Resolver v2 隔离了 `build-dependencies` 与非目标平台特性，但业务菱形依赖中一旦出现互斥后端或非可加特性，仍会导致远端依赖意外改变行为或编译失败。

相比之下，[Zig Build System](https://ziglang.org/learn/build-system/) 给出了极其优雅的解法：**构建脚本本身不直接执行编译或文件改写，而是用本语言的类型系统在内存中拼装一张有向无环步骤图（Step DAG）**。代码生成器（如 proto\_gen）只是图中目标设为 b.host 的一个普通可执行产物节点，其输出通过强类型的 LazyPath 直接连向主服务节点的模块输入——没有外部 Shell/Python 依赖、没有 stdout 魔法字符串、没有硬编码临时路径，交叉编译与并行缓存天然融为一体。

### 1.3 Keel 在 Zig 基础上的三项关键工程演进

Keel 完整继承 Zig"同语言声明式构造 Step DAG + `LazyPath` 数据流连线 + 强类型构建选项"的内核，同时针对大规模后端团队的痛点做出三项关键演进：

1. **用受限 `comptime` 构建图求值器堵住宿主机逃逸漏洞**：Zig 的 `build.zig` 仍作为普通宿主机原生进程运行，图构造期间可随意读写宿主文件或发起网络请求；[Bazel 远程缓存实践](https://bazel.build/remote/caching) 也表明宿主环境变量（如 `$PATH`）和 `/usr/bin` 未追踪工具是破坏跨机缓存命中的头号元凶。Keel 将 `build.keel` 的 `pub fn build(mut b: Build) void` 限定在编译器内置的\*\*确定性构建图求值域（`BuildEvalDomain`）\*\*中执行：禁止网络访问、禁止启动外部进程、禁止读取未声明宿主环境变量，工作区文件探测自动纳入图缓存指纹。IDE 与 AI Agent 可在零安全风险下毫秒级求值任意第三方包的构建图。
2. **"零配置默认图 + 按需可编程接管"消除小型包样板代码**：在 [Zig 构建指南](https://ziglang.org/learn/build-system/) 中，哪怕最简单的单库包也需要手写 `build.zig` 注册模块、目标、优化级别与测试步骤。Keel 采用渐进式设计：仅含 `keel.mod` 与 `src/` 的常规库或服务由编译器自动合成标准 Step DAG（直接支持 `keel build`、`keel test`、`keel run`）；当项目需要自定义选项、代码生成、多二进制组装或 C/FFI 编译时，添加同目录 `build.keel` 即可无缝接管并精细编排构建图。
3. **补齐确定性版本决议与企业级包管理闭环**：[Zig 的 `build.zig.zon`](https://github.com/ziglang/zig/blob/master/doc/build.zig.zon.md) 仅提供 URL 与多哈希映射，刻意不设版本求解器与中心索引（参见 [Unboxed: Zig](https://nesbitt.io/2026/07/09/unboxed-zig.html)），在数十个微服务共享基础库时难以统一治理菱形依赖与安全补丁。Keel 保留 Zig 的同构数据语法、64 位防篡改 `fingerprint` 与内容哈希真源，同时引入 [Go Modules 的最小版本选择（`MinVer`）](https://go.dev/ref/mod)、[Cargo 的稀疏 HTTP 索引协议](https://doc.rust-lang.org/cargo/reference/registries.html)、跨主版本免改源码并存，以及包级系统能力白名单（Capability Manifest）审计。

## 2. 整体分层架构：四类核心载体与两阶段执行模型

### 2.1 核心工程文件与职责边界

Keel 工具链将"静态包身份/权限元数据""确定性版本锁""可编程构建图"与"多包工作区"解耦为职责单一、全部采用 Keel 同构语法的四类文件（彻底告别 TOML、YAML、JSON、Makefile 混用）：

| 文件名称 | 是否必需 | 语法形态 | 核心职责边界 | 执行与安全约束 |
| :---- | :---- | :---- | :---- | :---- |
| `keel.mod` | 必需（包根标志） | Keel 纯值结构体字面量子集（类 [build.zig.zon](https://github.com/ziglang/zig/blob/master/doc/build.zig.zon.md)） | 声明包名、64 位 `fingerprint`、语义版本、最低 Keel 版本、打包 `paths` 白名单、系统能力清单 `capabilities` 及直接依赖（`deps` / `dev_deps` / `build_deps`） | 纯语法解析（AST 字面量提取），零代码执行，毫秒级供索引器与安全审计工具读取 |
| `keel.lock` | 自动生成并提交（应用与工作区必交，纯库推荐提交） | 规范化有序 Keel 数据记录 | 锁定整棵依赖 DAG 的精确解析版本、BLAKE3 目录树内容哈希、来源镜像提示及各依赖包的能力清单快照 | 常规构建与 CI 默认启用 `--locked` 严格校验；内容哈希是包内容的唯一真源 |
| `build.keel` | 可选（复杂构建按需添加） | 标准 Keel 源码（入口 `pub fn build(mut b: Build) -> void`） | 声明强类型构建选项 `b.option[T]`、组装多产物（二进制/静态库/动态库）、编排 `b.host` 代码生成器、C/FFI 编译链接与自定义自动化 Step | 图构造运行于无网络、无外部进程的 `BuildEvalDomain`；生成的 Step DAG 交由独立隔离执行器并发调度 |
| `keel.work` | 可选（Monorepo 根标志） | Keel 纯值结构体字面量子集 | 聚合本地多个子包 `members`、统一全仓 `MinVer` 依赖决议、配置本地覆盖 `overrides`、企业私有注册表镜像与共享远程缓存策略 | 纯数据解析；工作区内所有子包共享同一份 `keel.lock` 与 `.keel-cache` 内容寻址存储 |

### 2.2 图构造期（Graph Eval）与步骤执行期（Step Run）两阶段隔离

这是 Keel 兼顾"Zig 式图灵完备表达力"与"[Bazel 式密封可复现缓存](https://bazel.build/basics/hermeticity)"的核心架构支点：

1. **阶段一：受控图构造期（Graph Construction in `BuildEvalDomain`）**
   * 编译器前端解析 `keel.mod`、`keel.lock` 与 `build.keel`（若无 `build.keel` 则加载内置标准模板），对 `build.keel` 执行完整的名称解析、类型检查与借用检查。
   * 在编译器内置的受限 `comptime` 求值器（`BuildEvalDomain`）中运行 `build(mut b)`，设有明确的求值步数与内存配额上限（防死循环卡死 IDE）。
   * **严格输入封闭**：`b` 上下文仅暴露命令行显式传入的 `-D` 选项、目标三元组（`target` / `b.host`）、已解析依赖图元数据及包根目录下的受控只读路径句柄（`b.path(...)`）。凡在图构造期调用 `b.glob(...)` 或检查文件存在性的操作，其目录快照哈希自动记入**构建图缓存键（Graph Key）**；下次命令参数、相关清单及探测目录未变时，直接跳过图求值，秒级加载持久化的二进制 Step DAG！
2. **阶段二：按需裁剪与并行步骤执行期（Step DAG Scheduling & Execution）**
   * 调度器以用户请求的目标 Step（默认为 `install`，或 `run`、`test`、`check`、自定义步骤名）为终点，反向求取最小可达依赖闭包——未被选中的二进制、代码生成器和平台产物零编译、零执行（与 [Zig 按需 Step DAG](https://ziglang.org/learn/build-system/) 行为完全一致）。
   * 静态环路与输出冲突检测：在启动任何子任务前，校验全图无依赖环、无缺失 `LazyPath` 生产者、无两个 Step 写入同一安装目标路径。
   * 拓扑并行与缓存短路：对可达闭包内的每个可缓存 Step 计算精确 **Action Key**，依次查询本地 `.keel-cache` 与配置的团队远程缓存；未命中时在对应隔离环境（纯 Keel `BuildDomain` 或系统级 Namespace 沙箱）中执行，并将产物写入内容寻址存储（CAS）。

### 2.3 约定优于配置的默认目录与生成目录规范

借鉴 Cargo 的清爽目录体验与 [Zig .zig-cache / zig-out 的缓存与安装分离原则](https://ziglang.org/learn/build-system/)，Keel 标准包布局如下：
order-gateway/
├── keel.mod              \# 包身份、能力白名单与直接依赖清单
├── keel.lock             \# 精确版本、BLAKE3 内容哈希与能力审计锁
├── build.keel            \# （可选）可编程构建图；缺省时按约定自动合成
├── src/
│   ├── lib.keel          \# 库包默认根入口（若存在则合成库目标）
│   └── main.keel         \# 可执行包默认根入口（若存在则合成同名 exe 目标）
├── tools/                \# （可选）随包编写的纯 Keel 代码生成/辅助工具（按 b.host 编译）
├── tests/                \# 黑盒集成与契约测试（仅访问公开 pub 接口）
├── benches/              \# 吞吐与 P999 尾延迟基准套件
├── .keel-cache/          \# 本地 Action Cache、TIR/.bmeta 与中间生成物（严禁提交 Git，随时可删）
└── keel-out/             \# 默认安装前缀目录（可通过 keel build -p / --prefix 覆盖，严禁硬编码）
├── bin/
├── lib/
└── include/

**零样板自动合成规则**：当包目录不存在 `build.keel` 时，编译器根据 `src/lib.keel` 和 `src/main.keel` 的存在性自动合成包含 `install`、`run`（若含 `main.keel`）、`test`（同文件白盒 `test` 块 + `tests/*_test.keel` 黑盒测试）、`bench` 与 `doc` 的标准构建图，并自动挂载 `keel.mod` 中声明的所有 `deps`。用户可通过 `keel build --eject-build` 一键将当前隐式默认图导出为等价的显式 `build.keel` 文件，平滑过渡到复杂工程定制。

## 3. 同语言可编程构建系统：build.keel 与 std.build 详解

### 3.1 核心构建图 API 与 Step 类型体系

`std.build` 标准库以纯值类型与受管构建节点提供清晰、正交、IDE 友好的构建原语，完全遵循主规范的默认纯值 `struct`、无 `null` `Option[T]`（配合 `orelse`）与显式可变借用 `mut` 语义：

1. **编译产物节点（`CompileStep`）**：
   * `b.add_exe(...)`：编译可执行二进制。
   * `b.add_lib(...)`：编译库产物（通过 `linkage: .static | .dynamic | .keel_mod` 指定静态库 `.a`、带语义版本号软链的动态库 `.so`/`.dylib`/`.dll` 或纯 Keel 模块产物）。
   * `b.add_test(...)` / `b.add_bench(...)`：将测试或基准编译为可独立配置的编译节点（可链接特定 C 库或注入模拟选项），再通过 `b.add_run_artifact(...)` 建立"编译 → 执行"两阶段显式边（对齐 [Zig 编译与运行测试解耦模型](https://ziglang.org/learn/build-system/)，当交叉编译目标无法在本机执行且未配置 runner 时可仅验证测试编译而不阻塞构建）。
2. **工具与运行节点（`RunStep`）**：
   * `b.add_run_artifact(exe)`：运行本构建图内编译产出的工具（如纯 Keel 编写的 `proto-gen`）或目标程序。
   * `b.add_system_cmd(["protoc", ...])`：显式调用宿主系统外部工具（须在 `keel.mod` 或构建策略中声明允许宿主工具依赖；规范优先推荐用纯 Keel 编写工具以保持零外部依赖与完整跨平台可复现性）。
   * **缓存极性严格区分**：凡通过 `add_output_file` / `capture_stdout` 产生确定性文件输出且输入全部封闭的 `RunStep`（如代码生成、资源打包）标记为**纯构建转换步骤（Cacheable Action）**；凡绑定到顶层 `run`、交互式命令或带外部网络/状态副作用的 `RunStep` 强制标记为 **`side_effect: true`（Never Cached）**，确保 `keel build run` 每次真实启动程序（其前置依赖的二进制编译产物仍正常走缓存复用）。
3. **文件合成与安装节点（`WriteFilesStep` / `InstallStep`）**：
   * `b.add_write_files()`：在 `.keel-cache` 隔离目录内创建虚拟文件集或拼装发布归档目录，每个生成文件与父目录本身均返回独立 `LazyPath`（参考 [Zig WriteFiles 与 LazyPath 设计](https://ziglang.org/learn/build-system/)）。
   * `b.install_artifact(exe)` / `b.add_install_file(src_lazy, dest_rel_path)`：声明安装到用户 `--prefix`（默认 `keel-out`）的内容。构建脚本静态禁止直接拼接或写入宿主绝对输出路径。

### 3.2 LazyPath：类型化延迟路径与隐式依赖连线

传统构建脚本最容易出错的地方是手动管理生成文件的先后顺序与路径字符串：A 步骤把文件写进 `"target/gen/order.pb.keel"`，B 步骤再去读 `"target/gen/order.pb.keel"`，一旦忘记声明 B 依赖 A，并发构建就会偶发找不到文件或读到上一次的旧文件。
Keel 直接采用 [Zig 的 LazyPath 抽象](https://ziglang.org/learn/build-system/) 从类型系统层面消灭这一类 Bug：

```
// 1. 源码静态路径句柄（自动纳入输入哈希追踪）
let proto_in: LazyPath = b.path("api/order_v1.proto")

// 2. 纯 Keel 编写的生成器工具（显式指定为宿主机 b.host 架构编译）
let proto_gen = b.add_exe(
    name: "proto-gen",
    root: b.path("tools/proto_gen.keel"),
    target: b.host,
    optimize: .release_fast,
)

// 3. 运行生成器并捕获输出为 LazyPath（实际驻留于 .keel-cache 内容寻址目录）
let mut gen_step = b.add_run_artifact(proto_gen)
gen_step.add_arg("--proto")
gen_step.add_file_arg(proto_in)
let generated_keel: LazyPath = gen_step.add_output_file("order_v1.pb.keel")

// 4. 将 LazyPath 作为生成模块挂载给主服务，自动建立 DAG 依赖边
srv.add_generated_module("order_pb", generated_keel)
```

* **不可伪造性**：`LazyPath` 是内部字段私有的不可变纯值 `struct`，只能由 `b.path(...)`（工作区只读源码）、`dep.path(...)`（上游依赖包内只读资源）、`run_step.add_output_file(...)`、`write_files.add(...)` 或 `exe.emitted_bin()` 产生。
* **源码树只读铁律**：常规构建全过程严格保持 `src/` 等源码目录只读。确需将低频变动的生成代码写回版本库时，必须使用专门的 `b.add_update_source_files()` 并挂载至独立命名步骤（如 `keel build update-proto`），编译器静态禁止默认 `install` 或 `test` 步骤依赖任何修改源码树的节点（防止并发与缓存污染，对齐 [Zig Mutating Source Files in Place 约束](https://ziglang.org/learn/build-system/)）。

### 3.3 强类型构建选项（`b.option[T]` → `build_cfg`）与双分支全检

Keel 彻底摒弃 C 预处理器文本宏与 Cargo 弱类型字符串 `cfg`，统一采用端到端强类型选项：

1. **自文档化 CLI 与类型校验**：在 `build.keel` 中声明：

```
let backend = b.option[IoBackend]("io_backend", "Async I/O engine (.epoll | .uring | .kqueue)") orelse .epoll
let max_conns = b.option[u32]("max_conns", "Max connections per worker") orelse 65536
```

   运行 `keel build --help` 时，工具链直接求值 `build.keel` 并自动渲染出带枚举可选值、默认值的项目专属帮助菜单（如 `-Dio_backend=[epoll|uring|kqueue]`、`-Dmax_conns=[u32]`）；命令行传入非法类型或未知枚举值时在图构造期直接给出结构化报错。



2. **生成强类型只读模块 `build_cfg`**：通过 `let mut opts = b.add_options()` 与 `srv.add_options("build_cfg", opts)`，业务代码直接 `import build_cfg` 读取编译期已知的强类型常量（如 `build_cfg.max_conns` 类型即为 `u32`）。
3. **告别"改个开关才发现另一分支写错了"**：如主规范第 8.2 节所定，业务代码中的 `if build_cfg.enable_metrics { ... } else { ... }` 两侧分支**均执行名称解析、类型检查与效果检查**，仅在 TIR 常量折叠与机器码生成阶段裁剪未激活分支，彻底解决传统 `#ifdef` / `#[cfg]` 未激活代码长期腐烂的问题。操作系统与指令集架构的底层系统调用差异，则在 `build.keel` 中根据 `target.os` / `target.arch` 将对应平台实现文件（如 `sys_linux.keel` / `sys_macos.keel`）绑定至同一接口契约。

### 3.4 一等交叉编译与原生 C / FFI 集成契约

服务端开发经常需要在 macOS ARM64 开发机上一键交叉构建运行于 Linux x86\_64/ARM64 容器（`gnu` 或 `musl` 静态链接）的生产二进制（参考 [Clang Cross-Compilation 工具链要素](https://clang.llvm.org/docs/CrossCompilation.html) 与 [Zig 多目标发布构建](https://ziglang.org/learn/build-system/)）：

* **显式区分 `b.host` 与 `target`**：每个编译节点必须绑定明确的 `Target`（主产物默认使用 `b.standard_target()` 接收 `-Dtarget=x86_64-linux-musl` 等参数，构建期辅助工具显式传 `b.host`）。v0.1 发布期 ABI 门禁支持的目标档案为 **Linux `x86_64`（SysV）**、**Linux `aarch64`（AAPCS64）** 与 **macOS `arm64`（Darwin PCS）**；**Windows `x86_64`** 虽已具备宿主编译、COFF 代码生成与 CI 运行能力，但正式发布 ABI 兼容承诺延后至 v0.2（详见 [ABI 规范 §2.1](keel_v0.1_compiler_abi_spec.md#21-v01-%E6%94%AF%E6%8C%81%E7%9A%84%E7%9B%AE%E6%A0%87%E8%B0%83%E7%94%A8%E6%A1%A3%E6%A1%88)）。若某个代码生成器的输出与目标平台字宽或字节序相关，必须通过命令行参数或 `build_cfg` 显式向生成器传入 `target` 属性，严禁把生成器自身的 `usize` 当作目标平台字宽。
* **内置 C 编译与 `links` 唯一性防冲突**：针对需封装少量 C 代码或静态链接高性能 C 库（如 `zstd`、`uring`）的包，`CompileStep` 原生提供 `add_c_source_files(files: []LazyPath, flags: []String)` 与 `add_include_path(LazyPath)`，直接复用宿主编译器绑定的 Clang/LLVM C 前端与目标 sysroot 完成交叉编译，无需外部安装 CMake / autotools。
* **原生库符号唯一性守卫（借鉴 [Cargo `links` 机制](https://doc.rust-lang.org/cargo/reference/build-scripts.html) 并升级为强类型）**：凡编译或链接底层原生 C 库（如 `libz`、`libssl`）的封装包，必须在 `keel.mod` 声明 `links_native: Some("z")`；同一可执行产物的依赖闭包中若出现两个不同身份的包声明同一 `links_native` 名称，构建图检查器在编译前立即报错阻断，从根源杜绝 C 全局符号静默覆盖或链接期多重定义崩溃。
* **上游源码构建 vs. 系统发行版库双模式切换**：借鉴 [Zig 系统库集成策略](https://ziglang.org/learn/build-system/)，默认推荐通过 Keel 包依赖从锁定哈希的源码构建 C 库以保证跨平台 100% 可复现；同时支持运维或 Linux 发行版（Debian / Nix / Alpine）打包者传入 `keel build --system-libs`（或 `-fsys=zstd`），由构建脚本自动切换为 `link_system_library("zstd")` 走系统动态库。

## 4. 包管理器架构：`keel.mod`、`keel.lock` 与供应链安全治理

### 4.1 同构数据清单 `keel.mod` 与 64 位防劫持 `fingerprint`

借鉴 [Zig `build.zig.zon` 清单设计](https://github.com/ziglang/zig/blob/master/doc/build.zig.zon.md)，`keel.mod` 不发明外部配置文件语法，直接使用 Keel 语言的顶层匿名纯值结构体字面量子集（编译器前端复用同一套词法与 AST 解析器，天然支持注释、尾随逗号与 `keel fmt` 自动格式化）：

```
// keel.mod —— 纯声明式数据字面量（零图灵完备控制流、零函数调用）
.{
    name: "order_gateway",
    fingerprint: 0xa4f1_982c_3e71_00b2, // 首次 keel init 自动生成的 64 位全局唯一包身份指纹
    version: "1.2.0",
    keel: "0.1.0",                      // 最低要求的 Keel 语言与工具链版本（类 Go 1.21+ go 指令强制语义）

    // 包级系统能力白名单：未在此声明的能力，包内源码与直接/间接调用在 keel check 阶段静态拒绝！
    capabilities: [.net, .env],

    // 发布与内容哈希计算的显式文件包含白名单（排除无关大文件与本地配置干扰哈希）
    paths: ["keel.mod", "build.keel", "src", "api", "LICENSE", "README.md"],

    deps: .{
        http_core: .{ version: "1.4.2" },
        pg_wire: .{
            version: "2.1.0",
            options: .{ tls: true, max_prepared_stmts: 256 },
        },
        // 支持去中心化 URL + 哈希直接引入，或标定 lazy: true 仅在对应构建分支激活时按需下载
        uring_sys: .{
            version: "0.4.1",
            lazy: true,
        },
    },

    dev_deps: .{
        prop_gen: .{ version: "0.3.0" },
    },

    build_deps: .{
        proto_compiler: .{ version: "1.1.0" },
    },
}
```

核心字段设计依据：

1. **`name + fingerprint` 双重全局身份**：吸收 [Zig `fingerprint` 防分叉劫持机制](https://github.com/ziglang/zig/blob/master/doc/build.zig.zon.md)，`keel init` 创建新包时自动生成由 32 位随机 ID 与 32 位名称校验和组成的 64 位指纹，并写入 `.bmeta` 类型身份摘要。当某项目合法升级改名或迁移托管仓库时保持 `fingerprint` 不变即可识别为同一包演进；若第三方复刻（Fork）上游仍在维护的项目，必须运行 `keel mod regen-fingerprint` 生成新指纹，否则包管理器将拒绝恶意顶替原包身份的依赖投毒。
2. **严格的直接依赖可见性（禁止幽灵依赖）**：如主规范第 7.1 节已定案，`src/` 代码仅允许 `import` 当前 `keel.mod` 的 `deps` 中显式声明的模块键名（如 `import pg_wire.{Pool}`），静态禁止绕过 `keel.mod` 偷偷引用上游依赖的传递依赖（Phantom Dependencies）；`dev_deps` 仅对 `test` / `bench` 目标可见，`build_deps` 仅对 `build.keel` 及构建期工具可见，三者命名空间与编译缓存严格隔离。

### 4.2 版本决议算法：同主版本 `MinVer` + 跨主版本免改源码并存

Cargo 采用的通用 SemVer 区间 SAT 求解器在未锁定时倾向拉取最新兼容次版本（Maximal Version），常导致上游刚发布的新次版本在无人改动本仓代码的情况下引爆下游构建；而纯 URL+Hash 模式又缺乏自动汇聚公共底层库版本的能力。Keel 吸收 [Go Modules 的最小版本选择（Minimal Version Selection，本文中称 MinVer 以区分内存章节的可变值语义 MVS）](https://go.dev/ref/mod)，并改进 Go 在主版本升级时的工程摩擦：

1. **同主版本内确定性 `MinVer` 决议**：
   * `version: "1.4.2"` 的准确语义为"在同一兼容主版本族（`1.x`，对于 `0.y.z` 则为 `0.y` 次版本族）内，本包至少需要 `1.4.2`"。
   * 若服务 A 依赖 `B@1.2.0`（其要求 `log@1.1.0`）与 `C@1.0.0`（其要求 `log@1.3.0`），决议器无需访问远程注册表查询"当前发布了最新的 `log@1.9.0` 是什么"，直接在线性时间内取所有约束的最大下界 **`log@1.3.0`**！构建结果 100% 随输入清单确定，绝不随时间推移发生隐式漂移。
2. **跨主版本（`v1` vs `v2`）DAG 安全并存且免改业务源码路径**：
   * 在大型后端演进中，要求整棵依赖树瞬间从 `pg_wire v1` 同步切到 `pg_wire v2` 往往不切实际；而 [Go Modules 强制在每个 `.go` 源码文件 import 路径末尾硬编码 `/v2`](https://go.dev/ref/mod) 的做法导致主版本升级要全仓批量改源码。
   * 在 Keel 中，包的全局类型与符号身份由 `(name, fingerprint, major_version)` 共同唯一确定，因此 **`pg_wire` 的 `1.x` 与 `2.x` 在编译器与链接器眼中天然是两个互不冲突的独立包节点，可在同一依赖 DAG 中和平并存**。
   * 在单个包内部，源码统一写本地逻辑导入名（如 `import pg_wire`），具体映射到哪个主版本完全由该包自身的 `keel.mod` 决定；若某个迁移过渡包需要同时调用新旧两代接口做适配转换，只需在自己的 `keel.mod` 中用不同本地键名同时引入即可：

```
deps: .{
    pg_v1: .{ package: "pg_wire", version: "1.8.0" },
    pg_v2: .{ package: "pg_wire", version: "2.1.0" },
}
```

   * 若包 A 将 `pg_v1.Row` 传给期望 `pg_v2.Row` 的包 B，编译器类型检查器会清晰给出跨主版本类型不匹配诊断（指出 `pg_wire@1.8.0` 与 `pg_wire@2.1.0` 的版本来源路径），绝不发生运行期 ABI 错位踩踏。

### 4.3 类型化包配置参数（Package Options）替代全局字符串 Feature 合并

针对 [Cargo Features 全局合并痛点](https://doc.rust-lang.org/cargo/reference/features.html)，Keel 将包的可配置能力与第 3.3 节的 b.option[T] 完全打通：

* **声明端**：库作者在其 `build.keel`（或 `keel.mod` 的 `options_schema`）中声明公开的类型化选项及默认值（如 `tls: bool = false`、`hash_algo: HashAlgo = .xxh3`）。
* **消费端与冲突裁决**：
  * **可合并布尔开关（`@additive option`）**：对纯扩展型无状态能力（如额外导出 `Json` 编解码实现，不改变既有类型内存布局与函数行为），库作者可显式标为 `@additive`，多个上游依赖分别请求 `false` 与 `true` 时安全合并为 `true`（编译器在 `keel check --publish` 时验证 `@additive` 选项开启前后不破坏原有公开签名与结构体布局）。
  * **互斥/值参数选项（默认非可加）**：对枚举选择（如后端选 `.openssl` 还是 `.rustls`）或容量常数（如定长槽位数），若依赖图中两处传入不同值，若未显式配置统一覆盖，决议器在图构造阶段直接报告精确冲突路径，要求根包在 `keel.mod` 中显式拍板统一值（或对无全局静态状态的纯库按配置指纹分身实例化），彻底杜绝隐式合并导致的语义篡改。

### 4.4 双模包分发：稀疏 HTTP 注册中心 + 去中心化内容寻址 + 按需拉取

Keel 融合 [Cargo Sparse Registry](https://doc.rust-lang.org/cargo/reference/registries.html) 的企业工程效率与 [Zig 去中心化内容寻址](https://github.com/ziglang/zig/blob/master/doc/build.zig.zon.md) 的零基础设施自由度：

1. **默认稀疏 HTTP 注册协议（Sparse Registry）**：
   * 采用与 CDN 及企业内网代理极度友好的纯静态 HTTP 稀疏索引协议（`sparse+https://pkg.keel.dev/index/`）：客户端仅按包名请求单个轻量元数据文件（包含各已发布版本的 `fingerprint`、`MinVer` 依赖边、`capabilities` 摘要与归档包 BLAKE3 哈希），无需像早期 Cargo 那样克隆数 GB 的 Git 索引库。
   * 支持在 `keel.work` 或用户级配置中声明多命名注册表（如企业私有库 `corp = "sparse+https://artifacts.internal/keel/"`）与镜像源替换（Source Replacement），一键对接内网制品库。
2. **一等去中心化 URL / Git 依赖与哈希真源**：
   * 尚未发布到中心仓库的内部库、热修复分支或实验包，可直接在 `keel.mod` 中指定 `url: "https://.../archive.tar.zst"` 或 `git: "https://...", rev: "..."`。
   * 严格贯彻 [Zig "包来自哈希而非 URL"原则](https://github.com/ziglang/zig/blob/master/doc/build.zig.zon.md)：`keel fetch --save <url>` 下载归档后，按目标包 `keel.mod` 中的 `paths` 白名单过滤并计算规范化目录树的 **BLAKE3-256 多哈希** 写入 `keel.lock`，存入全局只读内容寻址包缓存 `~/.cache/keel/p/<blake3_hash>/`。后续无论从上游 URL、企业镜像还是本地 `vendor/` 目录获取，只要解压规范化后的 BLAKE3 哈希不匹配，一律硬错误中止！
3. **`lazy: true` 惰性依赖按需拉取**：
   * 借鉴 [Zig `lazy` 依赖机制](https://github.com/ziglang/zig/blob/master/doc/build.zig.zon.md)，平台专属后端（如仅 Linux 需要的 `uring_sys`、仅 Windows 需要的 `iocp_sys`）标为 `lazy: true` 后，在 macOS 上日常开发编译时仅校验锁文件元数据，**根本不会下载与解压无关平台的依赖包**，大幅压缩 CI 拉取耗时与磁盘占用（可通过 `keel fetch --all` 为全离线环境预热全部惰性包）。
4. **零配置离线归档（`keel vendor`）**：
   * 执行 `keel vendor` 将 `keel.lock` 中锁定的全部包按内容哈希导出至仓库 `./vendor/` 目录；构建器检测到与 `keel.lock` 匹配的本地 `vendor` 存储时自动启用全离线零网络构建，满足金融、政企与高密隔离机房构建要求。

### 4.5 供应链安全一等公民：包级能力清单（Capability Manifest）与升级审计

在传统生态中，引入一个看似无害的日期格式化库或 JSON 工具包，对方可能在内部或构建脚本里静默读取 \~/.ssh、环境变量密钥或向外网发起请求。Keel 将主规范第 5.3 节的包级能力清单深度嵌入包管理器闭环：

* **显式能力分类**：
  * `.net`：发起或监听真实网络套接字（连接 `context.net` / `context.io` 网络原语，关联 [Issue \#31](https://github.com/jihuayu/keel/issues/31)）。
  * `.fs`：读写宿主文件系统路径（连接 `context.fs` 文件系统能力槽位，关联 [Issue \#27](https://github.com/jihuayu/keel/issues/27)）。
  * `.env` / `.proc`：读取宿主进程环境变量或派生外部操作系统子进程。
  * `.ffi`：包含 `extern "c"` 外部原生函数声明或链接原生 C/系统库。
  * `.unsafe`：包内源码使用了 `unsafe { ... }` 块。
* **编译期传递守卫**：纯算法/协议包默认 `capabilities: []`（零特权）。若包 `A` 未声明 `.net` 或 `.ffi`，不仅 `A` 自身源码调用相关标准库接口会被 `keel check` 静态拦截，且若 `A` 调用了依赖包 `B` 中触碰 `.net` 效果（记录于 `B.bmeta`）的函数，同样必须在 `A` 的 `keel.mod` 中显式声明或由根应用授权！
* **`keel update` 权限膨胀阻断审计（Capability Escalation Gate）**：`keel.lock` 为每个锁定包记录其能力清单快照。当执行 `keel update` 升级某个直接或间接依赖（例如 `fast_str` 从 `1.0.2` 升至 `1.0.3`）时，若新版本相比旧锁文件**新增了 `.net`、`.fs`、`.env`、`.proc`、`.ffi` 或 `.unsafe` 权限**，CLI 默认阻断自动写入并高亮输出权限增量告警，要求开发者显式审阅确认（`--allow-capability-change`），在工程链路最前端拦截供应链投毒！

### 4.6 单仓多包工作区（`keel.work`）

面向后端常见的微服务单仓（Monorepo）或"核心库 + CLI + 插件集"仓库，根目录放置 `keel.work` 即可组建统一工作区（参考 [Cargo Workspaces](https://doc.rust-lang.org/cargo/reference/workspaces.html) 与 Go go.work）：

* **统一依赖图与单一 `keel.lock`**：工作区内所有成员包（`members: ["crates/*", "services/*"]`）共享同一次 `MinVer` 决议、同一份根级 `keel.lock` 与同一个 `.keel-cache` 编译缓存池，确保公共依赖在全仓只编译一次。
* **跨包本地无缝联调与发布校验**：成员包之间通过版本约束相互引用时，工作区内自动解析为本地源码路径实时增量重编；执行 `keel publish` 时工具链自动校验版本下界与打包 `paths` 完整性，防止漏发本地未声明文件。

## 5. 密封性沙箱、双层缓存（Action Cache + CAS）与极速增量编译

### 5.1 精确步骤缓存键（Action Key）与防投毒设计

吸取 [Bazel 远程缓存已知陷阱](https://bazel.build/remote/caching)（如 `$PATH` 环境变量泄漏导致跨机器零命中、未追踪系统编译器版本导致错误复用异构产物），Keel 的每个可缓存构建步骤（编译单元、受控代码生成、C 编译）的 Action Key（BLAKE3-256） 严格由以下封闭分量合成：

1. **工具身份哈希**：`keelc` 编译器与运行时精确版本/二进制哈希，或构建图内 `b.host` 生成器可执行文件的 CAS 内容哈希（若显式调用宿主系统工具，则包含该工具路径、版本号探测摘要及声明的靶向 sysroot 指纹）。
2. **输入内容树哈希（而非 `mtime`）**：所有声明的源码文件、挂载的 `LazyPath` 生成文件、上游依赖包的 **`.bmeta` 公共语义摘要哈希**（而非上游完整机器码哈希，以支撑 Early Cutoff！）。本地工作区使用 `(inode, size, mtime_ns)` 快速索引缓存文件的 BLAKE3 值，避免每次全量重算未改动大文件哈希，但进入缓存键判定的永远是真实内容哈希。
3. **编译语义参数**：规范化 `Target`（CPU 架构、特性集、OS、ABI）、优化轨道（Debug 原生轨道 vs Release AOT）、启用的 `@preview` 门禁、`@mgr_policy` 策略及传入该模块的 `build_cfg` 键值摘要。
4. **白名单环境变量**：默认向构建步骤注入纯净空环境（固定 `LANG=C.UTF-8`、`TZ=UTC`、虚拟化构建根目录路径以消除调试符号绝对路径差异 Reproducible Builds）；仅在 `build.keel` 中通过 `step.inherit_env("...")` 显式声明并纳入缓存键的变量才可透传。

### 5.2 分层执行隔离：为什么能放心启用团队远程缓存

| 步骤类别 | 典型场景 | 默认隔离执行机制 | 本地缓存策略 | 共享远程缓存准入条件 |
| :---- | :---- | :---- | :---- | :---- |
| **编译器内置原生步骤** | Keel 源码解析、检查、`comptime` 展开、TIR 生成机器码、内置 C 编译 | 进程内受控管线（仅按构建图已登记路径只读访问） | 默认开启 | 默认准入（天然 100% 输入封闭与路径无关） |
| **纯 Keel 代码生成步骤** | `tools/proto_gen.keel`、`sql_gen.keel`（`b.host` 产物） | 默认注入受限 `BuildDomain` 运行域：底层 I/O 仅挂载 `add_file_arg` 只读输入视图与 `add_output_file` 专属临时输出目录，禁网、禁时钟、禁随机源 | 默认开启 | 默认准入（无需 OS 特权容器即可跨 Linux / macOS / Windows 保证密封性！） |
| **外部系统工具步骤** | 调用外部 `protoc`、自定义脚本（`add_system_cmd`） | Linux 下默认启用 User/Mount/Net Namespace 沙箱（仅挂载声明的 `LazyPath` 输入输出，参考 [Bazel Sandboxing](https://bazel.build/docs/sandboxing)）；macOS/Windows 使用独立临时目录与清洗环境 | 仅当声明完整输入输出且未标 impure 时允许本地复用 | 仅在 Linux 强沙箱验证通过或可信 CI Runner 签名下允许写入远程缓存，防止本机未追踪宿主文件污染团队缓存 |
| **运行与副作用任务** | `keel run`、数据库迁移、容器推送（`side_effect: true`） | 正常宿主权限执行 | 永不跳过执行（前置编译产物照常复用） | 严禁进入 Action Cache |

这一分层设计带来了一个极佳的工程红利：**只要团队用 Keel 自身编写代码生成器（Zig 生态大力倡导的最佳实践），由于 Keel 运行时自身的 `context.io` / `context.clock` 受 `BuildDomain` 能力白名单强管控，哪怕在没有 Linux Namespace 沙箱的 macOS 和 Windows 开发机上，代码生成步骤也能天然获得 100% 密封性保证！**

### 5.3 与 `.bmeta` 公共摘要及极速 Debug 原生轨道的增量协同

构建系统与主规范第 7.2–7.4 节编译器管线深度咬合，最大化缩短"改一行代码 → 跑通单测/重启服务"的反馈回路（参考 [Rust 增量编译查询验证模型](https://rustc-dev-guide.rust-lang.org/queries/incremental-compilation-in-detail.html)）：

1. **包级两阶段产物拆分（`.bmeta` 纯头部契约 vs `.sema.json` 体推导遥测）**：编译包 `A` 时，前端完成类型、模态借用与效果检查后立即在数毫秒内产出两类物理分离的元数据：（a）**`A.bmeta` 公共头部契约摘要**——仅哈希显式声明的公开签名、错误联合、显式效应注解（`@pure`/`@no_alloc`/`@no_suspend`/`@effects_of`）、`pub` 字段布局与 `keel.mod` 能力清单；（b）**`A.sema.json` 函数体分析遥测**——承载函数体推导的 `may_suspend`、隐式触碰的 `context` 槽位、`mgr-graph` 边集与 AI Agent 内省数据，**绝不纳入跨包 Level-1 重编触发键**（参见 [v1.0 最终架构规范](design/v1-modal-kernel.md)）。下游依赖包 `B` 和 `C` 无需等待 `A` 的机器码生成完毕即可并行启动前端检查与代码生成！
2. **精准 Early Cutoff（契约未变截断重编）与单态化特化 CAS 复用**：
   * 当开发者修改包 `A` 内部某个函数的私有实现逻辑（未改变 `A.bmeta` 中的显式头部签名、布局与声明效应；私有字段变更不影响仅限于 `pub` 字段的 `std.meta.fields` 反射结果）时，`A.bmeta` 语义指纹严格保持不变——下游数十个依赖包的 Action Key 分毫不差，**零重新检查、零重新编译**，仅在极速增量链接阶段重新拼装 `A.o` 即可！
   * 针对 v1.0 **定义点受检 `[T: Trait]` + Typed HIR 单态化**生成的泛型特化体，编译器以 `(package_bmeta_hash, fn_id, canonical_concrete_type_args)` 为粒度存入全局只读 CAS（`~/.cache/keel`），确保相同特化跨包、跨 Git Worktree 100% 复用，兼顾 C/Rust 级零字典开销与 `< 1s` 增量编译。
3. **定向 C 绑定输入与 C 头文件输出（`keel bindgen` & `--emit-c-header`）**：
   * **导入绑定生成（`keel bindgen`）**：显式接收头文件列表、include 闭包、宏定义、C 语言模式、目标三元组（§3.4）及固定版本的 Clang/sysroot 身份作为确定性输入，输出按声明依赖拓扑排序且可跨工作树复现的 Keel `@extern(abi: .c)` 绑定文件。首版支持固定参数 C 函数、`void`、目标解析后的标量整数/浮点、指针（含不透明句柄）、简单 `typedef` 与可由 Clang 及类型系统验证字段布局的完整 C 结构体（按目标解析 `char`/`long`/`size_t` 与指针限定）；静态拒绝可变参数函数、将宏当作 API、位域、柔性数组、联合体（`union`）、不支持的调用约定、C++ 声明以及跨越公开 C 边界的 Keel 受管/`@view`/`dyn` 类型，必须在精确位置报错，**严禁静默替换为裸指针或发射残缺的绑定文件**。
   * **导出头文件发射（`keel build --emit-c-header`）**：直接消费经 [注解规范 §4.5](keel_v0.1_annotations_spec.md#45-%E5%8E%9F%E7%94%9F-c-ffi-%E4%B8%8E%E6%9C%89%E6%A0%88%E5%8D%8F%E7%A8%8B%E5%AE%89%E5%85%A8%E4%BA%A4%E4%BA%92%E6%B3%A8%E8%A7%A3extern-%E4%B8%8E-export) 校验的 `@export` 符号表，生成带目标平台宏守卫且可直接被 C 翻译单元 `#include` 编译链接的完整头文件，仅在全量校验通过后原子写出。

### 5.4 后 v0.1 后端演进与资格门禁（Post-v0.1 Backend Qualification Roadmap）

> [!NOTE]
> 本节属于**后 v0.1 演进路线图**，实验性后端选择不纳入 v0.1 发布基线。

1. **前置门禁**：必须先使用既有 C++ 后端与 C 运行时完成自举 Stage-2 == Stage-3 双重固定点比对，并将该自举路径保留为语义基准（Oracle）。
2. **LLVM-C 适配器试验**：仅在通过上述固定点门禁后，才可针对完全相同的序列化 Keel IR（`.kir`）与薄宿主边界开启 LLVM-C 适配器实验（仅在明确记录 LLVM-C 无法满足的需求后，才评估自研原生后端）。
3. **等价性与预算淘汰红线**：新后端必须在支持的目标档案（[ABI 规范 §§1–3](keel_v0.1_compiler_abi_spec.md)）上保证与基准完全一致的可观测运行结果、公共元数据、故障行为、清理语义、调用约定及跨后端混编链接，并在各自后端内满足构建可复现性（不同代码生成器产出的目标字节允许不同）。一旦出现修改自举阶段模型或 IR 语义、扩张宿主 API、未通过任意目标/等价性门禁，或超出**试验前预先锁定**的编译耗时、内存占用与产物体积预算，必须立即淘汰该方案。

## 6. 命令行工具链（CLI）与面向 AI Coding / IDE 的语义自省

### 6.1 统一命令行交互体验（`keel` CLI）

所有构建、包管理、检查、测试与审计统一收口于单一 `keel` 二进制，常用子命令保持直觉一致：

* **构建与运行**：
  * `keel build [step] [-Dopt=val] [-p dir] [--release=safe|fast|small]`：构建默认 `install` 步骤或指定命名步骤（注：无论何种 `--release` 模式，均严格保持主规范第 5.3 节规定的整数溢出 `trap` 与边界检查内存安全底线，仅调整内联、特化与体积权衡）。
  * `keel run [target] [-- args...]`：增量构建并立即启动目标可执行程序。
  * `keel check [--changed]` / `keel test [--filter ...] [--seed N]`：执行静态契约检查与分级隔离测试。
* **包与依赖治理**：
  * `keel init [--lib | --bin | --work]`：初始化包（自动生成 64 位 `fingerprint`）或工作区。
  * `keel add <pkg>[@ver] [--dev | --build | --lazy]` / `keel fetch --save <url>`：从稀疏索引或指定 URL 添加依赖并同步更新 `keel.mod` 与 `keel.lock`。
  * `keel update [pkg]`：在同主版本内升级依赖版本并自动运行**供应链能力增量审计（Capability Diff）**。
  * `keel vendor` / `keel audit`：导出离线源码缓存包；核验全部锁文件 BLAKE3 哈希、许可证策略、已知漏洞库及包级特权分布图。

### 6.2 面向 IDE 与 AI Agent 的零副作用构建图自省（超越 `cargo metadata`）

相比 [cargo metadata](https://doc.rust-lang.org/cargo/commands/cargo-metadata.html) 只能输出静态 Cargo.toml 依赖而看不见 build.rs 内部生成的模块与链接库，由于 Keel 的 build.keel 在纯确定性 `BuildEvalDomain` 中求值，LSP 与 AI Agent 可随时安全调用结构化自省命令：

```
# 1. 导出完整 Step DAG、生成模块映射（如 order_pb -> LazyPath）、所有 -D 选项 schema 与交叉编译目标
keel inspect build-graph --format=json

# 2. 导出全仓依赖决议树、多主版本并存节点及每个包声明/传递的系统能力（net/fs/env/proc/ffi/unsafe）
keel inspect deps --capabilities --format=json

# 3. 精准解释某个步骤为何缓存未命中（对比上一次构建的 Action Key 分量差异）
keel inspect cache-diff --step compile:order-gateway --format=json
```

所有构建自省命令复用 [注解规范 §6.3](keel_v0.1_annotations_spec.md#63-%E9%9D%A2%E5%90%91-ai-agent-%E7%9A%84%E8%AF%AD%E4%B9%89%E5%86%85%E7%9C%81%E5%8D%8F%E8%AE%AEkeel-inspect) 的版本化信封与 [查询规范 §§1–3](keel_v0.1_compiler_query_spec.md) 的快照语义，在载荷中完整记录输入指纹、`Early Cutoff` 命中状态，并明确区分请求的 `snapshot_id` 与实际读取的 `artifact_id`。

AI Agent 在修改代码前只需执行一次 `keel inspect build-graph --format=json`，即可完整掌握项目有哪些可构建目标、有哪些强类型 `build_cfg` 开关、哪些模块由哪段 `proto_gen.keel` 生成，彻底消除 Agent 盲猜构建配置与反复试错命令的成本。

## 7. 端到端完整工程样例

下面展示一个包含**多包工作区（`keel.work`）**、**包清单与能力声明（`keel.mod`）**、**密码学与权限锁文件（`keel.lock`）以及集成了纯 Keel Protobuf 代码生成器、强类型构建选项、多主版本依赖与多平台发布步骤的 `build.keel`** 完整闭环。

### 7.1 工作区根清单 `keel.work` 与服务包清单 `services/gateway/keel.mod`

```
// === 仓库根目录：keel.work ===
.{
    keel: "0.1.0",
    members: [
        "crates/proto_compiler",
        "crates/zstd_sys",
        "services/gateway",
    ],
    registries: .{
        default: "sparse+https://pkg.keel.dev/index/",
        corp: "sparse+https://artifacts.corp.internal/keel/index/",
    },
    remote_cache: .{
        url: "grpcs://cache.corp.internal:9092",
        mode: .read_only_local_ci_write, // 本地开发只读命中团队缓存，仅受信任 CI 写入
    },
}
```

```
// === services/gateway/keel.mod ===
.{
    name: "order_gateway",
    fingerprint: 0x7c31_e09a_44b8_12d5,
    version: "0.4.0",
    keel: "0.1.0",

    // 显式声明网关服务所需系统能力；未声明 .fs 故网关业务代码静态禁止直接读写本地磁盘文件
    capabilities: [.net, .env],

    paths: ["keel.mod", "build.keel", "src", "api", "tools"],

    deps: .{
        http_core: .{ version: "1.3.0" },
        pg_wire: .{
            version: "2.0.4",
            options: .{ tls: true },
        },
        // 渐进迁移期同时引入旧版 v1 客户端作双读比对，互不冲突且无需修改上游源码导入路径
        pg_legacy: .{
            package: "pg_wire",
            version: "1.9.2",
        },
        zstd_sys: .{ path: "../../crates/zstd_sys" },
        // 仅在 Linux 构建且启用 io_uring 时才真正按需拉取的惰性依赖
        uring_sys: .{ version: "0.2.1", lazy: true },
    },

    build_deps: .{
        proto_compiler: .{ path: "../../crates/proto_compiler" },
    },

    dev_deps: .{
        sim_faults: .{ version: "0.1.2" },
    },
}
```

### 7.2 锁文件 `keel.lock`（节选：哈希真源与能力审计快照）

// \=== keel.lock（由工具链自动生成与校验，请纳入版本控制）===
.{
lock\_version: 1,
packages: \[
.{
name: "pg\_wire",
fingerprint: 0x19a0\_55d2\_88c3\_77e1,
version: "1.9.2",
source: "sparse+https\://pkg.keel.dev/index/",
hash: "blake3-9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
capabilities: \[.net\],
deps: .{},
},
.{
name: "pg\_wire",
fingerprint: 0x19a0\_55d2\_88c3\_77e1,
version: "2.0.4",
source: "sparse+https\://pkg.keel.dev/index/",
hash: "blake3-4b227777d4dd1fc61c6f884f48641d02b4d121d3fd328cb08b5531fcacdabf8a",
capabilities: \[.net\],
options: .{ tls: true },
deps: .{
tls\_core: "1.1.0",
},
},
.{
name: "uring\_sys",
fingerprint: 0x55e2\_109f\_aa01\_33c9,
version: "0.2.1",
lazy: true,
source: "sparse+https\://pkg.keel.dev/index/",
hash: "blake3-e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
capabilities: \[.ffi, .unsafe\], // 升级时若能力集合变动将触发 keel audit / update 显式确认
links\_native: Some("uring"),
deps: .{},
},
\],
}

### 7.3 可编程构建脚本 services/gateway/build.keel

```
package build

import std.build.{Build, LazyPath, Target}

pub fn build(mut b: Build) void {
    // 1. 标准跨平台目标与优化轨道选项（自动注入 keel build --help）
    let target = b.standard_target()
    let optimize = b.standard_optimize()

    // 2. 项目专属强类型构建选项
    let enable_uring = b.option[bool]("uring", "Enable Linux io_uring backend on Linux targets") orelse false
    let max_conns = b.option[u32]("max_conns", "Max concurrent connections per worker") orelse 65536
    let use_uring = enable_uring and target.os == .linux

    let mut cfg = b.add_options()
    cfg.add("use_uring", use_uring)
    cfg.add("max_conns", max_conns)

    // 3. 编译运行于宿主机（b.host）的纯 Keel Protobuf 代码生成器，通过 LazyPath 输出类型化模块
    let proto_gen = b.add_exe(
        name: "order-proto-gen",
        root: b.path("tools/order_proto_gen.keel"),
        target: b.host,
        optimize: .release_fast,
    )
    proto_gen.add_dep("proto_compiler", b.build_dependency("proto_compiler"))

    let mut gen_step = b.add_run_artifact(proto_gen)
    gen_step.add_file_arg(b.path("api/order_v1.proto"))
    let order_pb_src: LazyPath = gen_step.add_output_file("order_v1.pb.keel")

    // 4. 组装主服务二进制，挂载生成模块、强类型配置与多主版本依赖
    let mut srv = b.add_exe(
        name: "order-gateway",
        root: b.path("src/main.keel"),
        target: target,
        optimize: optimize,
    )
    srv.add_options("build_cfg", cfg)
    srv.add_generated_module("order_pb", order_pb_src)
    srv.add_dep("http_core", b.dependency("http_core"))
    srv.add_dep("pg_wire", b.dependency("pg_wire"))
    srv.add_dep("pg_legacy", b.dependency("pg_legacy"))
    srv.add_dep("zstd_sys", b.dependency("zstd_sys"))

    // 仅当目标为 Linux 且开启 uring 时按需解析惰性依赖（macOS 开发时零下载、零编译）
    if use_uring {
        if let Some(uring_dep) = b.lazy_dependency("uring_sys") {
            srv.add_dep("uring_sys", uring_dep)
        }
    }

    b.install_artifact(srv)

    // 5. 注册非缓存本地运行步骤（keel build run -- --port 8080）
    let mut run_srv = b.add_run_artifact(srv)
    if let Some(args) = b.args() {
        run_srv.add_args(args)
    }
    b.step("run", "Build and start order-gateway locally").depend_on(run_srv.step())

    // 6. 注册测试与确定性仿真步骤（编译与执行两阶段解耦，交叉目标不兼容时仅验证编译）
    let mut unit_tests = b.add_test(root: b.path("src/main.keel"), target: target, optimize: optimize)
    unit_tests.add_options("build_cfg", cfg)
    unit_tests.add_generated_module("order_pb", order_pb_src)
    unit_tests.add_dep("sim_faults", b.dev_dependency("sim_faults"))

    let mut run_tests = b.add_run_artifact(unit_tests)
    run_tests.skip_foreign_checks = true
    b.step("test", "Run white-box unit tests and DST scenarios").depend_on(run_tests.step())
}
```

## 8. 分阶段落地路线与参考依据

### 8.1 与 `keelc` 演进对齐的四阶段交付计划

1. **M1（配合 Stage-0 宿主编译器闭环）**：实现 `keel.mod` 同构数据解析器、单包/本地 `path` 依赖图组装、80% 常规包免 `build.keel` 默认图合成，以及本地 `.keel-cache` 基于 BLAKE3 + `.bmeta` 指纹的增量缓存与 `keel build / run / test` 核心命令。
2. **M2（同语言 `build.keel` 与代码生成闭环）**：在编译器 `comptime` 求值器上跑通受限 `BuildEvalDomain`，落地 `std.build` 核心 API（`b.option[T]`、`add_options`、`LazyPath`、`b.host` 纯 Keel 工具生成步骤、内置 Clang/LLVM C 源码编译与 `links_native` 冲突检查）及 `keel inspect build-graph --format=json`。
3. **M3（包管理器完整决议与供应链审计闭环）**：上线同主版本 `MinVer` 决议器、跨主版本 DAG 并存、`keel.lock` 锁定、`lazy: true` 按需拉取、稀疏 HTTP 索引客户端（`keel add / update / vendor / audit`）、`keel.work` 多包工作区及包级 `capabilities` 权限膨胀阻断审计。
4. **M4（跨机远程缓存与交叉发布增强）**：接入 Linux Namespace 原生步骤强沙箱、兼容 gRPC 远程缓存协议（Action Cache + CAS）、多架构一键矩阵交叉打包与可复现构建（Reproducible Builds）字节级一致性验收。

### 8.2 核心参考依据

* **同语言构建图与包清单设计**：参考 [Zig Build System 官方指南](https://ziglang.org/learn/build-system/)（Step DAG 按需执行、`LazyPath` 生成文件管理、`b.option` / `addOptions` 强类型条件编译与多目标交叉构建）、[Zig `build.zig.zon` 规范文档](https://github.com/ziglang/zig/blob/master/doc/build.zig.zon.md)（同构数据字面量、64 位 `fingerprint` 防劫持、`paths` 白名单、内容哈希真源与 `lazy` 按需依赖）以及 [Unboxed: Zig 包管理架构剖析](https://nesbitt.io/2026/07/09/unboxed-zig.html)。
* **构建脚本边界、特性开关与稀疏注册表参考**：参考 [Cargo Manifest 格式规范](https://doc.rust-lang.org/cargo/reference/manifest.html)、[Cargo Build Scripts 参考手册](https://doc.rust-lang.org/cargo/reference/build-scripts.html)（`OUT_DIR` 状态残留、`rerun-if-changed` 变更检测与 `links` 原生库唯一性机制）、[Cargo Features 与 Resolver v2](https://doc.rust-lang.org/cargo/reference/features.html)、[Cargo Workspaces](https://doc.rust-lang.org/cargo/reference/workspaces.html)、[Cargo Sparse Registry 稀疏索引协议](https://doc.rust-lang.org/cargo/reference/registries.html) 及 [cargo metadata 命令规范](https://doc.rust-lang.org/cargo/commands/cargo-metadata.html)。
* **确定性最小版本选择与模块边界**：参考 [Go Modules Reference（Minimal Version Selection 与 `go.sum` 校验）](https://go.dev/ref/mod)。
* **输入密封性、沙箱隔离、远程缓存与增量编译**：参考 [Bazel Hermeticity 密封性原则](https://bazel.build/basics/hermeticity)、[Bazel Sandboxing 沙箱机制](https://bazel.build/docs/sandboxing)、[Bazel Remote Caching（Action Cache 与 CAS 分离及已知缓存污染问题）](https://bazel.build/remote/caching)、[Bazel Workspace 非密封性排查](https://bazel.build/remote/workspace)、[Rust 编译器增量查询与 Early Cutoff 机制](https://rustc-dev-guide.rust-lang.org/queries/incremental-compilation-in-detail.html) 以及 [Clang 交叉编译工具链指南](https://clang.llvm.org/docs/CrossCompilation.html)。
