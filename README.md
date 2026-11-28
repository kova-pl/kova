# Keel (`keelc` v1.0 — Self-Hosted Stage-1 + Static LLVM 23 + Embedded LLD)

**Keel（龙骨）** 是一门面向高吞吐后端服务与 AI 协同开发时代的静态编译型系统编程语言。对外 `keelc` 已是**自举后的 Stage-1 单前端纯 Keel 编译器**（链接 LLVM 23 并内嵌 `lld` 支持 ELF / Mach-O / COFF / WebAssembly 多目标链接，零外部 `cc`/`ld` 依赖；C++ `keelc-bootstrap` 冻结为只读源码自举种子）。

> **[Keel（龙骨）设计总纲 (`docs/DESIGN_GOALS.md`)](docs/DESIGN_GOALS.md)** & **[Keel v1.0 最终架构规范 (`docs/design/v1-modal-kernel.md`)](docs/design/v1-modal-kernel.md)** —— 所有语言、标准库、运行时、缓存构建与工具链演进的最高准则与定稿契约：
> 1. **无全局 GC 尾延迟抖动**：基于世界分级模态 `MemManager` 孤岛（`MutIsland`/`FrozenIsland`/`SlotMap` + 0%-RC 24B German `String` SSO `<= 23B` 零分配），确保高负载高吞吐后端可预测的微秒级尾延迟；
> 2. **Go 级体验与亚秒级开发循环**：免 `<'a>` 无染色并发、定义点受检单态化泛型、`.bmeta` Early Cutoff、用户级全局 CAS 缓存（`~/.cache/keel`）跳过文本 KIR 反序列化，实现**多 Git Worktree 100% 复用**；
> 3. **面向 AI 时代**：以 **AI Agent 为默认第一代码作者**，提供基于 Stage-1 Typed HIR 的渐进式 `tidy` / `lint` / `inspect` + **开发者逐条确认闭环**，拒绝隐式黑盒魔法（如隐式 AOP 织入）；
> 4. **库作者高上限 + 业务开发者低犯错率**：底层开放零开销系统控制力（`unsafe`/`UnsafeCell`/`@unique IoBuf`），上层提供 `using`/`errdefer`、崩溃净洁 `isolate` 与透明声明式组合。

## v1.0 已交付核心能力与架构收敛

> **全量门禁验证通过（`v0.2.0` · `62476f2b`）**：**46/46 CTest PASS · `stage2 == stage3` 字节级自举固定点（Stage-1 唯一前端 + Stage-2 自举）· Stage-0 C++ 零残留审计通过 · 13/13 LSP stdio · `package_release.sh` 核心包验证通过 · 全部 8 项 RFC（RFC-0001 至 RFC-0008）已实装**
>
> **外围生态独立仓库**：脚本扩展（`jihuayu/keel-script`）、数据库驱动（`jihuayu/keel-data`）与 UI/View/Dev 预览栈（`jihuayu/keel-ui`）已从核心编译器仓库拆分为独立项目。

### 默认 v1.0 核心 vs 可选按需模块（消融收敛）
- **默认 v1.0 核心（零额外体积/构建税）**：可变值语义（MVS）+ Tier 1 `Arena` + Tier 4 `Shared` + 有栈纤程运行时 + 24B German `String`（`<= 23B` SSO 零分配）+ Stage-1 自举单前端（冻结 Stage-0 C++ 自举种子）+ 零开销全命中全局 CAS（跳过文本 KIR 物化：500 包 Worktree-2 **16/16 CGU 命中，`kir_deserialize_us = 0`**，9/9 缓存自测通过）。
- **按需启用配置与模块（Opt-in）**：Tier 2 `Region` / Tier 3 `Pinned` / Slab / `io_uring`；`keel-obsd` 独立 mTLS TLS 1.3 观测守护进程；基于真实轨迹的 AI 辅助 WASM 分块 `--apply-plan`（带首载净收益门禁）。

### 核心语言与工具链
- **语言人体工学与编译期安全**：支持真短路求值 `&&`/`||`、多元素元组 `(A, B, C)`、注解 `Option[T]` 默认值、编译期 `@no_alloc` / `@no_suspend` / `@effects_of(f)` 静态约束、`@unique` 线性句柄、`for x in slice/array`、`while let`、结构体字段简写、开放切片边界（`s[..i]` / `s[i..]` / `s[..]`）、后缀错误传播 `?`、泛型 `assert_eq`、`eprintln`、广义 `@derive(Json)` 与 `f"{x:?}"` 调试格式化插值。
- **统一可组合 `Manager` 模型**：提供 `MemManager`（`ArenaMgr` / `QuotaArenaMgr` / `PoolMgr` / `LocalGcMgr`）、`TaskManager`（`TaskMgr` / `LimitMgr`）、`ErrorManager`（`ServiceErrMgr` / `StrictErrMgr` + `std.err.isolate` 单协程隔离恢复）、三合一复合 `with (http_mgr)` 挂载与 `std.alloc`（`Allocator` / `FixedBufferAllocator` / `SystemAllocator` / `FaultInjectAllocator`）。
- **受控 `comptime` 与编译期反射**：支持 `comptime` 复合字面量、`comptime for`、`std.meta` 类型信息反射与 `meta.builder[T]()` 结构化构建。
- **AI 时代渐进式质量、Debug 与可观测性（RFC-0006）**：`keelc inspect ai-context --json`、`keelc lint --ack`、`keel.baseline.json`、`@allow(rule, reason)`、`--ai-hints`、`keelc build --timings` Chrome Trace、DWARF 5 / Split DWARF / Crash Packet v2 离线符号化与独立 mTLS TLS 1.3 `keel-obsd` 集群守护进程。
- **WebAssembly 后端与 AI 轨迹分块（RFC-0001 / 0002 / 0007）**：`wasm32`/`wasm64` + `lldWasm`、确定性可复用分块 + `pack-base` + SRI、`rt_wasm_math.o`（**2,754 B** stripped gz，通过 202,688 项 MPFR 位精确校验）、WASI Preview 2 时钟与随机源（`rt_wasip2.c`），以及带净收益门禁的 `--apply-plan`（真实冷路径包首载 gzip **-51.4%**）。
- **开箱即用标准库**：涵盖 `std.testing`、`std.rand`、`std.uuid`、`std.regex`（Thompson NFA）、`std.url`、`std.signal`、`std.process`、`std.alloc`、`std.io`、`std.err.AnyError`、`std.obs`、`std.json`、`std.cli.CliApp`、`std.sync`、`std.collections`（含 `SlotMap`）、`std.resilience`、`std.http`（SSE/WebSocket/`HttpTestClient`）、`std.os`、`std.fs`、`std.time`、`std.text`、`std.math`、`std.sql`。`x.sql`、`x.sqlite`、`x.pg`、`x.mysql`、`x.redis` 和 `x.kafka` 由独立的 `keel-data` 项目提供。

## 语言教程与官方文档 (`docs/`)

- **[Keel（龙骨）设计总纲 (`docs/DESIGN_GOALS.md`)](docs/DESIGN_GOALS.md)** — 语言与工具链最高设计原则与演进铁律
- **[Keel v1.0 世界分级模态 `MemManager` 内核最终架构规范 (`docs/design/v1-modal-kernel.md`)](docs/design/v1-modal-kernel.md)** — 已锁定的 v1.0 最终目标架构（R1–R7 七条黄金法则、砍除清单、Spring AOP 三层透明替代与 Stage-1 Typed HIR 演进路线）
- **[Keel 中文官方文档中心 (`docs/README.md`)](docs/README.md)** — 学习路径导航（涵盖《Keel 编程语言指南》、专题深潜与 Effective Keel 最佳实践）
- **在线网页版文档（`gh-pages` 分支 / GitHub Pages）** — 独立发布于 `gh-pages` 分支根目录（`index.html`），包含章节目录树、全文即时检索、明/暗/护眼主题切换、Keel 语法高亮与交互式“实例学 Keel”视图
- **分章阅读指南 (`docs/guide/`)**：
  1. [快速上手与工具链导览](docs/guide/01-getting-started.md)
  2. [基础语法、标量类型与控制流](docs/guide/02-basics-and-control-flow.md)
  3. [三轨复合类型、代数枚举与模式匹配](docs/guide/03-compound-types-and-patterns.md)
  4. [可变值语义（MVS）与统一 Manager 内存模型](docs/guide/04-memory-mvs-and-managers.md)
  5. [对称错误处理与分层故障隔离](docs/guide/05-error-handling-and-faults.md)
  6. [Trait 多态、泛型、闭包与受控 comptime](docs/guide/06-traits-generics-and-comptime.md)
  7. [隐式 Context 依赖注入与无染色结构化并发](docs/guide/07-concurrency-and-context.md)
  8. [开箱即用标准库与生产级微服务实战](docs/guide/08-stdlib-and-backend-walkthrough.md)
  9. [确定性测试、DST 仿真、同语言构建与 C FFI](docs/guide/09-testing-dst-build-and-ffi.md)
  10. [Effective Keel —— 地道编码惯用法与速查手册](docs/guide/10-effective-keel.md)
- **专题深潜（与 `gh-pages` 第 6–7 章同步）**：
  - [隐式 `context` 与作用域依赖注入](docs/guide/06-context.md) — `DomainSlot` / `ScopedSlot`、`Key[T]`、`.bmeta`、`@pure` 与工程红线
  - [统一 `Manager` 架构与自定义 Mem / Task / Error 管理器](docs/guide/07-custom-managers.md) — `MemManager`（`ArenaMgr` / `QuotaArenaMgr` / `PoolMgr` / `LocalGcMgr`）+ `std.alloc`、`TaskManager`（`LimitMgr`）、`ErrorManager`（`ServiceErrMgr` / `StrictErrMgr` + `std.err.isolate`）与三合一 `HttpMgr` 复合挂载

## 底层架构设计规范 (`docs/`)

- **[`docs/design/v1-modal-kernel.md`](docs/design/v1-modal-kernel.md)** — **Keel v1.0 世界分级模态 `MemManager` 内核最终架构规范（权威定稿）**
- [`docs/design/coro-memory-tiers.md`](docs/design/coro-memory-tiers.md) — Keel 四层协程与连接内存架构规范（含 Tier 1–4 演进与 v1.0 `cleanup_top` 对齐）
- [`docs/keel_v0.1_language_spec.md`](docs/keel_v0.1_language_spec.md) — Keel 语言架构与工程设计规范（含 v1.0 收敛基线修订）
- [`docs/keel_v0.1_stdlib_spec.md`](docs/keel_v0.1_stdlib_spec.md) — Keel 标准库架构与模块全景设计规范（v0.1 草案）
- [`docs/keel_v0.1_build_spec.md`](docs/keel_v0.1_build_spec.md) — Keel 构建系统与包管理器架构设计规范（v0.1 草案）
- [`docs/keel_v0.1_annotations_spec.md`](docs/keel_v0.1_annotations_spec.md) — Keel 编译期注解体系与编译器提示生效机制深度规范（v0.1 草案）
- [`docs/keel_v0.1_grammar.md`](docs/keel_v0.1_grammar.md) — Keel v0.1 冻结文法规范（EBNF 与前端解析契约）
- [`docs/keel_v0.1_compiler_abi_spec.md`](docs/keel_v0.1_compiler_abi_spec.md) — Keel v0.1 编译器 ABI、内部调用约定与离线故障符号化规范（草案）
- [`docs/keel_v0.1_compiler_query_spec.md`](docs/keel_v0.1_compiler_query_spec.md) — Keel v0.1 编译器包内增量与并行语义查询引擎规范（草案）

## 模块架构

```text
keel_common   (include/keel/common,   src/common)   ── SourceFile, Span, DiagEngine (Human + JSON), Arena
      ▲
keel_frontend (include/keel/frontend, src/frontend) ── 12B Token, Lexer+ASI, Arena AST, LL(1)+Pratt Parser
      ▲
keel_sema     (include/keel/sema,     src/sema)     ── TypePool, SymbolTable, 泛型单态化/impl[T]/Trait 约束, move/@pure/Result/new 校验
      ▲
keel_ir       (include/keel/ir,       src/ir)       ── Typed IR, LIFO defer + context/mem 清理, 错误联合提升, if let 降级
      ▲
keel_codegen  (include/keel/codegen,  src/codegen)  ── LLVM 23 (IR → .o) + 进程内 lld (ELF/Mach-O/COFF) 链接器 + DWARF 5 / Split DWARF + CGU CAS 缓存
      ▲
keel_driver   (include/keel/driver,   src/driver)   ── 多文件 ModuleLoader (拓扑排序/循环依赖检测)、项目发现、`keelc fetch`、JSON-RPC 2.0 LSP 与统一 CLI

keel_rt       (src/runtime/*.c)                     ── 静态运行时 (私域无锁 64KB Arena、分片异步 Reactor TCP/UDP/DNS、动态 OpenSSL 3 TLS、内嵌 ACID WAL SQL、有栈协程)
stage1        (stage1/*.keel)                       ── 纯 Keel 自举前端与 KIR v2 发射器（通过三阶段固定点校验）
```

## 构建、验证与发布打包

构建 `keelc` 需要 C++23 编译器与 LLVM 23 / LLD 23 开发库（macOS 使用 Homebrew `llvm` + `lld`；Linux 静态链接实现零 `libLLVM.so` / `liblld.so` 依赖）：

```bash
# 使用预设构建（macOS arm64 / Linux x86_64 / Windows x64）
cmake --preset macos-arm64-release
cmake --build --preset macos-arm64-release

# 运行全部 CTest 测试套件（前端、管线、构建系统/fetch、虚拟线程/同步/异步 TCP&UDP/OsFs/公网 DNS&TLS/Arena 内存/内嵌 WAL SQL/崩溃符号化、FFI 与 LSP）
ctest --preset macos-arm64-release --output-on-failure

# 验证 Stage-0 -> Stage-1 -> Stage-2 == Stage-3 字节级自举不动点（5/5）
bash scripts/verify_bootstrap.sh build/macos-arm64-release

# 验证 Stage-0 与 Stage-1 全量一致性门禁
bash scripts/verify_stage1_parity.sh build/macos-arm64-release --gate=all

# 验证零依赖 VS Code 插件的 stdio JSON-RPC 2.0 LSP 握手与诊断
node editors/vscode/test_lsp_stdio.mjs build/macos-arm64-release/keelc

# 一键复现跨语言基准测试（Keel -O3 vs Go 1.27.3 vs Rust 1.96.1 vs Apple Clang 21）
bash benchmarks/cross_lang/run_all.sh

# 复现 50 包增量与跨 Worktree 构建基准
python3 scripts/bench_incremental_monorepo.py --keelc build/macos-arm64-release/keelc

# 打包可重定位的发行归档与 SHA256SUMS.txt（macOS/Linux 使用 .sh，Windows 使用 .ps1）
bash scripts/package_release.sh build/macos-arm64-release v1.0.0
```

## CLI、项目工程与 IDE/LSP 工具链

```bash
# 1. 创建新项目、拉取/锁定路径与 Git 依赖，并基于 keel.mod 自动发现构建、运行与测试
./build/macos-arm64-release/keelc init my_service
./build/macos-arm64-release/keelc fetch my_service
./build/macos-arm64-release/keelc build my_service
./build/macos-arm64-release/keelc run my_service
./build/macos-arm64-release/keelc test my_service

# 2. 启动标准 Content-Length JSON-RPC 2.0 语言服务器（可配合 editors/vscode/ 零依赖扩展接入）
./build/macos-arm64-release/keelc lsp

# 3. 编译运行零 GC、零 unsafe 的并发 HTTP + JSON + OpenMetrics 微服务、公网/TLS/泛型容器与持久化 SQL 示例
./build/macos-arm64-release/keelc build --release examples/backend_service/main.keel -o /tmp/order_api
/tmp/order_api
./build/macos-arm64-release/keelc run tests/fixtures/std_sql_real_demo.keel
./build/macos-arm64-release/keelc run tests/fixtures/std_eco_demo.keel

# 4. 格式化、渐进式 lint 与基线确认、文档提取、AI 语义内省与 C 头文件互操作
./build/macos-arm64-release/keelc fmt --check examples/backend_service/main.keel
./build/macos-arm64-release/keelc lint --ai-hints examples/backend_service/main.keel
./build/macos-arm64-release/keelc lint --ack examples/backend_service/main.keel
./build/macos-arm64-release/keelc doc std/http/http.keel
./build/macos-arm64-release/keelc inspect examples/backend_service/main.keel
./build/macos-arm64-release/keelc inspect ai-context --json examples/backend_service/main.keel
./build/macos-arm64-release/keelc build --emit-c-header /tmp/keel_exports.h <source.keel>
./build/macos-arm64-release/keelc bindgen <input.h>

# 5. 查看/校验共享全局缓存（默认 ~/.cache/keel；--global-cache-dir 可指向隔离目录）
./build/macos-arm64-release/keelc cache info --format=json
./build/macos-arm64-release/keelc cache verify
```

## 跨语言、WASM 与增量构建实测基准（Apple M2 Max · `3f97e3d` / `51007d8`）

空载环境下实测（Apple M2 Max · 12 逻辑核 · 64 GiB RAM · macOS 27.0.1，`git_dirty: false`，1 轮预热 + 3 轮正式测量中位数，`run_all.py --rounds 3 --wasm-closure --verify-sync`），完整原始数据、工具链 SHA-256 与复现说明见 [`benchmarks/cross_lang/results.md`](benchmarks/cross_lang/results.md) 与 [`benchmarks/cross_lang/README.md`](benchmarks/cross_lang/README.md)：

| 基准负载 | 核心指标 | Keel `-O3` | Go 1.27.3 | Rust 1.96.1 | Apple Clang 21 |
| --- | --- | ---: | ---: | ---: | ---: |
| **B1 · MPMC 4-Worker 扇入** | 吞吐（ops/s） / 耗时 / RSS | **5,617,978** · 17.80 ms · **2.56 MiB** | 7,797,271 · 12.82 ms · 4.59 MiB | 5,447,798 · 18.36 ms · 1.98 MiB | 7,599,771 · 13.16 ms · 1.70 MiB |
| **B2 · 256 MiB 驻留堆尾延迟** | P50 / P99 / P99.9 / RSS | **23.00 / 31.00 / 39.00 µs** · **259.47 MiB**（0 GC） | 18.21 / 28.08 / 51.00 µs · 634.25 MiB（4 GC） | 19.17 / 26.75 / 34.21 µs · 259.89 MiB | 24.21 / 31.92 / 39.04 µs · 259.22 MiB |
| **B3 · HTTP/1.1 Keep-Alive（32 并发）** | QPS / P50 / Server RSS | **68,530** · **410.54 µs** · **6.31 MiB** | 67,073 · 417.42 µs · 19.48 MiB | 72,014 · 408.08 µs · 2.95 MiB | 72,127 · 407.71 µs · 2.83 MiB |
| **B3 · HTTP/1.1 Keep-Alive（64 并发）** | QPS / P50 / Server RSS | **72,824**（+6.3%）· **775.83 µs** · **10.44 MiB** | 71,381 · 806.29 µs · 20.03 MiB | 74,488 · 808.79 µs · 3.83 MiB | 74,322 · 806.33 µs · 3.89 MiB |
| **B4 · SHA-256 + BLAKE3 + NFA** | 耗时 / Peak RSS | **3.85 ms**（#1）· **1.81 MiB** | 14.58 ms · 4.30 MiB | 3.97 ms · 1.83 MiB | 4.16 ms · 1.66 MiB |
| **B5 · 派发与 MVS 迭代（500 万次）** | Direct / MVS Iter / Plain | **11.33 / 11.29 / 11.27 ms** | 13.19 / 13.29 / 13.14 ms | 11.38 / 11.36 / 11.29 ms | 11.35 / 11.31 / 11.28 ms |
| **B6 · 冷编译时间与裁剪体积（B4+B2）** | 编译耗时 / 裁剪体积 | **132.76 ms (`-O0`)** · 352.76 ms (`-O3`) / **83.43 KiB** | 2,245.54 ms / 2,308.62 KiB | 288.63 ms (`debug`) · 283.33 ms (`release`) / 398.89 KiB | 155.53 ms / 33.32 KiB |

**WASM 首载体积与独立微核（`3f97e3d` / `51007d8`）**：
- `Standalone -Oz (return 42)`：**1,200 B gz**（2,229 B raw） · `keel_rt_core`：**6,923 B gz**（16,424 B raw） · `keel_rt_core + std_core (L0)`：**7,544 B gz**（18,083 B raw，`<= 8 KB` 预算）
- `L0 + loader + host JS`：**10,360 B gz**（25,168 B raw） · 分层应用冷运行（含 manifest 与按需分块）：**78,391 B gz**（200,098 B raw） · 独立无宿主 `binary64` 数学库 `rt_wasm_math.o`：**2,754 B** stripped gz（202,688 项 MPFR 位精确校验）

**50 / 200 / 500 包单体仓库增量与多 Worktree 构建（16 CGU · `-O0` · 全局 CAS 缓存，Worktree-2 16/16 CGU 命中且 `kir_deserialize_us = 0`）**：

| 规模 | 源码行数 | 冷编译 (`wall_ms`) | 叶包改动 (`wall_ms`) | 根接口改动 (`wall_ms`) | Worktree 2 冷编译 (`wall_ms`) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **50 包** | 16,244 LOC | 320.6 ms | **111.1 ms** | 273.1 ms | **85.3 ms** |
| **200 包** | 64,997 LOC | 993.5 ms | **299.0 ms** | 945.7 ms | **214.6 ms** |
| **500 包** | 162,506 LOC | 2,641.9 ms | **777.2 ms**（< 1s） | 2,522.6 ms | **586.4 ms**（< 1s） |

### `v0.2.0` 空载 3 轮基准摘要（`62476f2b` · Apple M2 Max）

- **B7（JSON & CoW）**：50,000 条 JSON 记录 **218,149 rec/s**（235.989 ms）；`shared_read` **116.58M ops/s**；`fork_write` **6.67M ops/s**（所有校验和精确匹配）。
- **B8（C10K I/O & 纤程）**：1,000 连接 **42,327.0 QPS**（53.63 KiB/conn）、5,000 连接 **73,047.5 QPS**（48.19 KiB/conn）、10,000 连接 **43,568.3 QPS**（46.45 KiB/conn，0 errors）；10,000 纤程创建+归约 **20.764 ms**。
- **B9（UI SSR / Resume）**：核心仓库已剥离 UI/View 栈，相关基准迁移至 `jihuayu/keel-ui`。
- **B10（500 包单体增量）**：冷编译 **3,193.35 ms**、叶包改动 **504.05 ms**（15/16 CGU 命中）、Worktree-2 冷编译 **210.69 ms**（16/16 CGU 命中，`kir_deserialize_us = 0`）。
- **B11（WASM `wasm32-wasip2`）**：compute 体积 **8,030 B**（4,828 B gz），冷编译+实例化 **0.267 ms**；Workload B **1.06M/s**（V8 265.06 k/s）；Workload C **31.41M/s**（`0.000e+00` 相对误差）。
- **B12（错误路径 & `keel-obsd` 开销）**：0% / 1% / 50% 错误率 **2.390 / 2.461 / 2.681 ns/call**（对比 C++ try/catch 50% 错误率 `2,742.807 ns/call`）；`live_obsd` **69,139 QPS**（`+1.23%` vs `obs=off` `68,297 QPS`，P50 `384.96 µs`，10,513 事件全量回收）。
- **B13（自举编译器吞吐 & LSP）**：Stage-1 自举编译（37,120 SLOC）**92,002.864 ms**（403.47 LOC/s）；持久 LSP P50：`initialize` **20.43 ms**、`completion` **10.76 ms**、`definition` **17.44 ms**、`hover` **19.77 ms**。
