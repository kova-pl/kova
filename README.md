# Keel (`keelc` v0.2 — Self-Hosted Stage-1 + Static LLVM 23 + Embedded LLD)

**Keel（龙骨）** 是一门面向高吞吐后端服务与 AI 协同开发时代的静态编译型系统编程语言。对外 `keelc` 已是**自举后的 Stage-1 纯 Keel 编译器**（链接 LLVM 23 并内嵌 `lld` 支持 ELF / Mach-O / COFF 多目标链接，零外部 `cc`/`ld` 依赖；C++ `keelc-bootstrap` 冻结为只读源码自举种子）。

> **[Keel（龙骨）设计总纲 (`docs/DESIGN_GOALS.md`)](docs/DESIGN_GOALS.md)** —— 所有语言、标准库、运行时、缓存构建与工具链演进的最高准则：
> 1. **无 GC（或可选 GC）**：确保高负载高吞吐后端不出现预期外尾延迟抖动；
> 2. **Go 级体验与亚秒级开发循环**：好上手、Debug 编译快、低磁盘占用、用户级全局缓存（`~/.cache/keel`）与**多 Git Worktree 极高复用**；
> 3. **面向 AI 时代**：注解驱动的渐进式 `tidy` / `lint` / `inspect` + **开发者逐条确认闭环**，为 AI Agent 提供结构化性能与模块构建线索；
> 4. **库作者高上限 + 业务开发者低犯错率**：底层开放零开销系统控制力，上层默认安全难犯错。

## 语言教程与官方文档 (`docs/`)

- **[Keel（龙骨）设计总纲 (`docs/DESIGN_GOALS.md`)](docs/DESIGN_GOALS.md)** — 语言与工具链最高设计原则与演进铁律
- **[Keel 中文官方文档中心 (`docs/README.md`)](docs/README.md)** — 学习路径导航（对标 Go / Rust 官方文档体系，涵盖 10 章《Keel 编程语言指南》、实例学 Keel 与 Effective Keel 最佳实践）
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

## 底层架构设计规范 (`docs/`)

- [`docs/keel_v0.1_language_spec.md`](docs/keel_v0.1_language_spec.md) — Keel 语言架构与工程设计规范（v0.1 草案）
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
keel_codegen  (include/keel/codegen,  src/codegen)  ── LLVM 23 (IR → .o) + 进程内 lld (ELF/Mach-O/COFF) 链接器 + 溢出检查内建指令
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

# 运行全部 12 个 CTest 测试套件（前端、管线、构建系统/fetch、虚拟线程/同步/异步 TCP&UDP/OsFs/公网 DNS&TLS/Arena 内存/内嵌 WAL SQL/崩溃符号化、FFI 与 LSP）
ctest --preset macos-arm64-release --output-on-failure

# 验证 Stage-0 -> Stage-1 -> Stage-2 == Stage-3 字节级自举不动点（5/5）
bash scripts/verify_bootstrap.sh build/macos-arm64-release

# 验证 Stage-0 与 Stage-1 全量一致性门禁（221/221）
bash scripts/verify_stage1_parity.sh build/macos-arm64-release --gate=all

# 验证零依赖 VS Code 插件的 stdio JSON-RPC 2.0 LSP 握手与诊断
node editors/vscode/test_lsp_stdio.mjs build/macos-arm64-release/keelc

# 一键复现跨语言基准测试（Keel -O3 vs Go 1.27.3 vs Rust 1.96.1 vs Apple Clang 21）
bash benchmarks/cross_lang/run_all.sh

# 打包可重定位的 v0.1.0 发行归档与 SHA256SUMS.txt（macOS/Linux 使用 .sh，Windows 使用 .ps1）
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

# 4. 格式化、静态检查、文档提取、AI Agent 语义内省与 C 头文件互操作
./build/macos-arm64-release/keelc fmt --check examples/backend_service/main.keel
./build/macos-arm64-release/keelc lint examples/backend_service/main.keel
./build/macos-arm64-release/keelc doc std/http/http.keel
./build/macos-arm64-release/keelc inspect examples/backend_service/main.keel
./build/macos-arm64-release/keelc build --emit-c-header /tmp/keel_exports.h <source.keel>
./build/macos-arm64-release/keelc bindgen <input.h>

# 5. 查看/校验共享全局缓存（默认 ~/.cache/keel；--global-cache-dir 可指向隔离目录）
./build/macos-arm64-release/keelc cache info --format=json
./build/macos-arm64-release/keelc cache verify
```

## 跨语言同台实测基准（Apple M2 Max · macOS arm64）

完整复现脚本、6 组负载源码与每轮原始数据见 [`benchmarks/cross_lang/results.md`](benchmarks/cross_lang/results.md) 与 [`benchmarks/cross_lang/README.md`](benchmarks/cross_lang/README.md)（1 轮预热 + 3 轮正式测量取中位数，Keel `-O3` 对比 Go 1.27.3、Rust 1.96.1 `--release` 与 Apple Clang 21 `-O3`）：

| 基准负载 | 核心指标 | Keel `-O3` | Go 1.27.3 | Rust 1.96.1 | Apple Clang 21 |
| --- | --- | ---: | ---: | ---: | ---: |
| **B1 · 4-Worker MPMC + `select`** | 吞吐（transfers/s） / RSS | **4.29M** · **2.17 MiB** | 8.84M · 4.69 MiB | 6.37M · 1.98 MiB | 8.25M · 1.70 MiB |
| **B2 · 256 MiB 驻留堆请求尾延迟** | P50 / P99 / P99.9 / RSS | **18.0 / 26.0 / 32.0 µs** · **259.5 MiB**（0 GC） | 14.0 / 22.0 / 45.4 µs · 619.7 MiB（4 GC） | 14.2 / 19.8 / 24.5 µs · 259.9 MiB | 17.9 / 24.8 / 29.2 µs · 259.2 MiB |
| **B3 · HTTP/1.1 Keep-Alive（32 并发）** | QPS / P99 / Server RSS | **62,835** · 1.46 ms · **5.75 MiB** | 70,154 · 1.28 ms · 19.45 MiB | 75,741 · 1.06 ms · 2.95 MiB | 75,272 · 1.06 ms · 2.81 MiB |
| **B3 · HTTP/1.1 Keep-Alive（64 并发）** | QPS / P99 / Server RSS | **58,922** · 2.94 ms · **9.38 MiB** | 76,432 · 2.08 ms · 19.73 MiB | 78,139 · 1.74 ms · 3.81 MiB | 78,236 · 1.77 ms · 3.91 MiB |
| **B4 · 纯源码 SHA-256 + BLAKE3 + NFA** | 耗时 / Peak RSS | **3.94 ms** · **1.77 MiB** | 11.59 ms · 4.34 MiB | 3.03 ms · 1.83 MiB | 3.06 ms · 1.66 MiB |
| **B5 · 派发、生成器与 Context（500 万次）** | Direct / Gen / Context | **8.50 / 8.40 / 9.92 ms** | 9.88 / 9.84 ms / — | 8.45 / 8.48 ms / — | 8.67 / 9.04 ms / — |
| **B6 · 冷编译时间与裁剪产物（B4+B2）** | 编译耗时 / 裁剪体积 | **84.5 ms (`-O0`)** · 238.5 ms (`-O3`) / **235.5 KiB** | 1,862.9 ms / 2,308.6 KiB | 236.6 ms / 398.9 KiB | 128.9 ms / 33.3 KiB |
