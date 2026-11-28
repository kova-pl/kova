# Keel (`keelc` v0.1.0 — Self-Hosted Stage-1 + KIR Bootstrap Seed + Static LLVM 23 + Embedded LLD)

**Keel（龙骨）** 是一门面向高吞吐后端服务与 AI 协同开发时代的静态编译型系统编程语言。对外 `keelc` 已是**自举后的 Stage-1 纯 Keel 编译器**（链接 LLVM 23 并内嵌 `lld` 支持 ELF / Mach-O / COFF 多目标链接，零外部 `cc`/`ld` 依赖；同时仓库已固化确定性 KIR 引导种子 `bootstrap/stage1_seed.kir`，支持 `-DKEEL_BOOTSTRAP_FROM_SEED=ON` 在不编译 C++ Stage-0 前端二进制的情况下直接冷启动自举）。

> **[Keel（龙骨）设计总纲 (`docs/DESIGN_GOALS.md`)](docs/DESIGN_GOALS.md)** · **[Keel v1.0 最终架构规范 (`docs/design/v1-modal-kernel.md`)](docs/design/v1-modal-kernel.md)** · **[Stage-0 退役与自举版本规范 (`docs/design/stage0-retirement.md`)](docs/design/stage0-retirement.md)** —— 所有语言、标准库、运行时、缓存构建与工具链演进的最高准则与定稿契约：
> 1. **无 GC（或可选单岛静默微 GC `LocalGcMgr`）**：基于世界分级模态 `MemManager` 孤岛（`MutIsland`/`FrozenIsland`/`SlotMap` + 0%-RC 24B `String`），确保高负载高吞吐后端无预期外尾延迟抖动；
> 2. **Go 级体验与亚秒级开发循环**：免 `<'a>` 无染色并发、定义点受检单态化泛型、`.bmeta` Early Cutoff、用户级全局缓存（`~/.cache/keel`）与**多 Git Worktree 极高复用**；
> 3. **面向 AI 时代**：以 **AI Agent 为默认第一代码作者**，提供基于 Stage-1 Typed HIR 的渐进式 `tidy` / `lint` / `inspect` + **开发者逐条确认闭环**，拒绝隐式黑盒魔法（如隐式 AOP 织入）；
> 4. **库作者高上限 + 业务开发者低犯错率**：底层开放零开销系统控制力（`unsafe`/`UnsafeCell`/`@unique IoBuf`），上层提供 `using`/`errdefer`、崩溃净洁 `isolate` 与透明声明式组合。

## v0.1.0 已交付核心能力

> **全量门禁验证通过**：**CTest 核心与代码生成套件全绿 · 5/5 自举固定点 (`stage2.kir == stage3.kir`) · 无 Stage-0 洁净室种子盲测通过 · 13/13 LSP · 500 包增量 < 0.8s**

- **无 Stage-0 前端 KIR 引导种子闭环**：提供 `bootstrap/stage1_seed.kir`（`1.57 MiB` 平台无关纯文本 KIR，`SHA-256: 0558791913951292b9e9d12a00a3e3afc4ce216997c2cec285501e2be8f5875c`）与纯 C11 加载器 `bootstrap/boot_from_kir.c`，配合 `scripts/extract_bootstrap_seed.sh` 与 `scripts/update_bootstrap_seed.sh` 支撑后续彻底清退 C++ Stage-0 前端。
- **语言人体工学与编译期安全**：支持真短路求值 `&&`/`||`、多元素元组 `(A, B, C)`、注解 `Option[T]` 默认值、编译期 `@no_alloc` / `@no_suspend` 静态约束、`@unique` 线性句柄、`for x in slice/array`、`while let`、结构体字段简写、开放切片边界（`s[..i]` / `s[i..]` / `s[..]`）、后缀错误传播 `?`、泛型 `assert_eq`、`eprintln`、广义 `@derive(Json)` 与 `f"{x:?}"` 调试格式化插值。
- **统一可组合 `Manager` 模型**：提供 `MemManager`（`ArenaMgr` / `QuotaArenaMgr` / `PoolMgr`）、`TaskManager`（`TaskMgr` / `LimitMgr`）、`ErrorManager`（`ServiceErrMgr` / `StrictErrMgr` + `TrapAction.IsolateTask` 单协程隔离恢复）、三合一复合 `with (http_mgr)` 挂载与 `std.alloc`（`Allocator` / `FixedBufferAllocator` / `SystemAllocator` / `FaultInjectAllocator`）。
- **受控 `comptime` 与编译期反射**：支持 `comptime` 复合字面量、`comptime for`、`std.meta` 类型信息反射与 `meta.builder[T]()` 结构化构建。
- **AI 时代渐进式质量闭环**：`keelc inspect ai-context --json` 输出机器可读的模块与上下文契约、`keelc lint --ack` 支持逐条确认收敛基线、`keel.baseline.json` 记录历史债务、`@allow(rule, reason)` 强制附带豁免理由、`--ai-hints` 输出结构化优化与架构提示。
- **原生调试与离线符号化**：发射 DWARF 5 调试信息，支持 macOS `N_OSO` / Linux ELF Split DWARF（`.dwo`）调试侧车与 crash packet v2 故障现场。
- **全局 CAS 缓存与并行 CGU `-O0`**：共享用户级内容寻址缓存（`~/.cache/keel`）与 16-CGU 并行代码生成；**500 包（162.5K LOC）单体仓库叶包改动 `777.2 ms`（< 1s），第二 Git Worktree 冷编译 `586.4 ms`（< 1s，16/16 CGU 命中）**。
- **39 包、23,399 LOC Go/Rust 级标准库**：涵盖 `std.testing`、`std.rand`、`std.uuid`（v4/v7 + ULID）、`std.regex`（线性时间 Thompson NFA）、`std.url`、`std.signal`、`std.process`、`std.alloc`、可组合 `std.io`（`Reader`/`Writer`/`BufReader`/`BufWriter`）、`std.err.AnyError`、`std.obs`（绑定 Logger/Span）、`std.json`（格式化与路径查询）、`std.cli.CliApp`（子命令）、`std.sync`（`Mutex[T]`/`SingleFlight`/`Watch`/`Oneshot`/`WaitGroup`/`Once`）、`std.collections`（`Deque`/`PriorityQueue`/`SlotMap`/`BoundedVec`/`HashSet`）、`std.resilience.RetryPolicy`、`std.http`（SSE/WebSocket/`HttpTestClient`），以及 `std.os`、`std.fs`、`std.time`、`std.text`、`std.math`、`std.pg`、`std.redis`、`std.sql`。

## 自举演进与版本发布规则（`0.x.0` vs `0.x.z`）

在 `0.x` 自举演进与去 C++ 周期内，发版版本号严格遵循 [`docs/design/stage0-retirement.md`](docs/design/stage0-retirement.md) 第 2 节规范：

- **破坏性自举更新 $\rightarrow$ 发布新的中版本（`0.x.0`，如 `0.2.0`、`0.3.0`）**：凡改动自举编译链并产生破坏性变更（如不兼容调整 KIR 指令格式、修改自举宿主 C-ABI、`stage1/` 编译器源码自身使用旧种子尚不支持的新语法、或切换引导种子载体），必须运行 `scripts/update_bootstrap_seed.sh` 滚动刷新 `bootstrap/stage1_seed.kir` 并递增**中版本号**。
- **非破坏性更新 $\rightarrow$ 发布小版本（`0.x.z`，如 `0.1.1`、`0.1.2`）**：凡在不改动当前 `0.x.0` 引导种子的前提下仍能直接自举构建最新 `stage1/` 并通过 `Stage-2 == Stage-3` 不动点校验的变更（Bug 修复、`std.*` 扩展、性能优化、LSP/工具链增强及未被 `stage1/` 自身采用的向后兼容特性），保持引导种子不变，直接递增**小版本号**。

## 语言教程与官方文档 (`docs/`)

- **[Keel（龙骨）设计总纲 (`docs/DESIGN_GOALS.md`)](docs/DESIGN_GOALS.md)** — 语言与工具链最高设计原则与演进铁律
- **[Keel v1.0 世界分级模态 `MemManager` 内核最终架构规范 (`docs/design/v1-modal-kernel.md`)](docs/design/v1-modal-kernel.md)** — 已锁定的 v1.0 最终目标架构（R1–R7 七条黄金法则、砍除清单、Spring AOP 三层透明替代与 Stage-1 Typed HIR 演进路线）
- **[Stage-0 C++ 退役、自举引导与编译器去 C++ 演进规范 (`docs/design/stage0-retirement.md`)](docs/design/stage0-retirement.md)** — 纯 Keel KIR 中枢终态管线、三种自举构建模式、「搭桥—过河—拆桥」滚动刷种协议与 `0.x.0` / `0.x.z` 版本治理铁律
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
  - [隐式 `context` 与作用域依赖注入](docs/guide/06-context.md) — 13 槽位双层 `ContextFrame`、`DomainScope` vs `TaskScope`、`Key[T]`、`.bmeta`、`@pure` 与工程红线
  - [统一 `Manager` 架构与自定义 Mem / Task / Error 管理器](docs/guide/07-custom-managers.md) — `MemManager`（`QuotaArenaMgr` / `PoolMgr`）+ `std.alloc`、`TaskManager`（`LimitMgr`）、`ErrorManager`（`ServiceErrMgr` / `StrictErrMgr` + `TrapAction.IsolateTask`）与三合一 `HttpMgr` 复合挂载

## 底层架构设计规范 (`docs/`)

- **[`docs/design/v1-modal-kernel.md`](docs/design/v1-modal-kernel.md)** — **Keel v1.0 世界分级模态 `MemManager` 内核最终架构规范（权威定稿）**
- **[`docs/design/stage0-retirement.md`](docs/design/stage0-retirement.md)** — **Stage-0 C++ 退役、自举引导与编译器去 C++ 演进规范**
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
keel_frontend (include/keel/frontend, src/frontend) ── 12B Token, Lexer+ASI, Arena AST, LL(1)+Pratt Parser [待随 P1 退役]
      ▲
keel_sema     (include/keel/sema,     src/sema)     ── TypePool, SymbolTable, 泛型单态化/impl[T]/Trait 约束 [待随 P1 退役]
      ▲
keel_ir       (include/keel/ir,       src/ir)       ── Typed IR, LIFO defer + context/mem 清理 [待随 P1–P3 退役]
      ▲
keel_codegen  (include/keel/codegen,  src/codegen)  ── LLVM 23 (IR → .o) + 进程内 lld (ELF/Mach-O/COFF) 链接器 + DWARF 5 / Split DWARF + CGU CAS 缓存
      ▲
keel_driver   (include/keel/driver,   src/driver)   ── 多文件 ModuleLoader、项目发现、`keelc fetch`、JSON-RPC 2.0 LSP 与统一 CLI

keel_rt       (src/runtime/*.c)                     ── 静态运行时 (私域无锁 64KB Arena、分片异步 Reactor TCP/UDP/DNS、动态 OpenSSL 3 TLS、内嵌 ACID WAL SQL、有栈/无栈协程)
stage1        (stage1/*.keel)                       ── 纯 Keel 自举前端、格式化器与 KIR 发射器（通过三阶段固定点校验）
bootstrap     (bootstrap/stage1_seed.kir, *.c)      ── 无 Stage-0 前端 KIR 引导种子与极简 C11 引导加载器
```

## 构建、自举验证与发布打包

构建 `keelc` 需要 C++23 编译器与 LLVM 23 / LLD 23 开发库（macOS 使用 Homebrew `llvm` + `lld`；Linux 默认静态链接实现零 `libLLVM.so` / `liblld.so` 依赖，本地开发亦可开启 `-DKEEL_LINK_LLVM_DYLIB=ON` 极速链接）：

```bash
# 1a. 使用预设构建（macOS arm64 / Linux x86_64 / Windows x64）
cmake --preset macos-arm64-release
cmake --build --preset macos-arm64-release

# 1b. 或使用 KIR 引导种子直接冷启动（跳过构建 C++ Stage-0 keelc-bootstrap）
cmake -S . -B build/seed-release -G Ninja -DCMAKE_BUILD_TYPE=Release -DKEEL_BOOTSTRAP_FROM_SEED=ON
cmake --build build/seed-release --target keelc

# 2. 运行全部 CTest 测试套件
ctest --preset macos-arm64-release --output-on-failure

# 3. 验证 Stage-1 -> Stage-2 == Stage-3 字节级自举不动点（5/5）
bash scripts/verify_bootstrap.sh build/macos-arm64-release

# 4. 提取/复核引导种子并运行无 Stage-0 洁净室盲测（破坏性更新时使用 scripts/update_bootstrap_seed.sh）
bash scripts/extract_bootstrap_seed.sh build/macos-arm64-release

# 5. 验证 Stage-0 与 Stage-1 全量一致性门禁及 VS Code LSP 握手
bash scripts/verify_stage1_parity.sh build/macos-arm64-release --gate=all
node editors/vscode/test_lsp_stdio.mjs build/macos-arm64-release/keelc

# 6. 一键复现跨语言与增量构建基准测试
bash benchmarks/cross_lang/run_all.sh
python3 scripts/bench_incremental_monorepo.py --keelc build/macos-arm64-release/keelc

# 7. 打包可重定位的发行归档（含 bin/keelc、lib/libkeel_rt.a、std/、bootstrap/）与 SHA256SUMS.txt
bash scripts/package_release.sh build/macos-arm64-release v0.1.0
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

## 跨语言与增量构建实测基准（Apple M2 Max · macOS arm64 · `cb42bbb`）

空载环境下实测（Apple M2 Max · 12 逻辑核 · 64 GiB RAM · macOS 27.0.1），完整原始数据、工具链 SHA-256 与复现说明见 [`benchmarks/cross_lang/results.md`](benchmarks/cross_lang/results.md) 与 [`benchmarks/cross_lang/README.md`](benchmarks/cross_lang/README.md)（B1–B6 为 1 轮预热 + 3 轮正式测量中位数）：

| 基准负载 | 核心指标 | Keel `-O3` | Go 1.27.3 | Rust 1.96.1 | Apple Clang 21 |
| --- | --- | ---: | ---: | ---: | ---: |
| **B1 · Vyukov 无锁 MPMC（4-Worker）** | 吞吐（transfers/s） / RSS | **6,096,074** · **2.11 MiB** | 8,724,322 · 4.61 MiB | 6,385,424 · 1.98 MiB | 8,722,737 · 1.70 MiB |
| **B2 · 256 MiB 驻留堆请求尾延迟** | P50 / P99 / P99.9 / RSS | **18.00 / 25.00 / 40.00 µs** · **259.44 MiB**（0 GC） | 13.96 / 23.25 / 47.33 µs · 617.86 MiB（3 GC） | 14.17 / 20.46 / 32.33 µs · 259.89 MiB | 17.83 / 25.17 / 37.12 µs · 259.22 MiB |
| **B3 · HTTP/1.1 Keep-Alive（32 并发）** | QPS / P99 / Server RSS | **66,213** · 1.30 ms · **4.33 MiB** | 74,196 · 1.22 ms · 19.42 MiB | 76,427 · 1.09 ms · 2.94 MiB | 77,322 · 1.05 ms · 2.81 MiB |
| **B3 · HTTP/1.1 Keep-Alive（64 并发）** | QPS / P99 / Server RSS | **58,193** · 2.95 ms · **6.73 MiB** | 77,694 · 2.03 ms · 19.77 MiB | 81,132 · 1.76 ms · 3.80 MiB | 80,242 · 1.76 ms · 3.89 MiB |
| **B4 · 纯源码 SHA-256 + BLAKE3 + NFA** | 耗时 / Peak RSS | **2.96 ms**（#1） · **1.70 MiB** | 11.51 ms · 4.28 MiB | 3.00 ms · 1.83 MiB | 3.24 ms · 1.66 MiB |
| **B5 · 派发、生成器与 Context（500 万次）** | Direct / Gen / Context | **8.46** / 9.84 / **9.77 ms** | 9.84 / 9.80 ms / — | 8.44 / 8.40 ms / — | 8.34 / 8.42 ms / — |
| **B6 · 冷编译时间与裁剪产物（B4+B2）** | 编译耗时 / 裁剪体积 | **101.66 ms (`-O0`)** · 226.63 ms (`-O3`) / **69.95 KiB** | 1,914.11 ms / 2,308.62 KiB | 241.67 ms / 398.89 KiB | 132.53 ms / 33.32 KiB |

**50 / 200 / 500 包单体仓库增量与多 Worktree 构建（16 CGU · `-O0` · 全局 CAS 缓存）**：

| 规模 | 源码行数 | 冷编译 (`wall_ms`) | 叶包改动 (`wall_ms`) | 根接口改动 (`wall_ms`) | Worktree 2 冷编译 (`wall_ms`) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **50 包** | 16,244 LOC | 320.6 ms | **111.1 ms** | 273.1 ms | **85.3 ms** |
| **200 包** | 64,997 LOC | 993.5 ms | **299.0 ms** | 945.7 ms | **214.6 ms** |
| **500 包** | 162,506 LOC | 2,641.9 ms | **777.2 ms**（< 1s） | 2,522.6 ms | **586.4 ms**（< 1s） |
