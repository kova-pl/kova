# keelc (Stage-0 C++23 + Static LLVM 23 + Embedded LLD)

`keelc` 是 **Keel（龙骨）v0.1** 的 Stage-0 宿主编译器（C++23），**链接 LLVM 23 并内嵌 `lld`（支持 ELF / Mach-O / COFF 多目标链接）**：编译出的 `keelc` 二进制不依赖外部 `cc` 或 `ld` 进程（Linux 下静态链接实现零 `libLLVM.so` / `liblld.so` 依赖）；同时仓库 `stage1/` 已包含通过三阶段固定点验证的纯 Keel 自举编译器（`keelc-stage1`）。

## 语言教程与官方文档 (`docs/`)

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
keel_driver   (include/keel/driver,   src/driver)   ── 多文件 ModuleLoader (拓扑排序/循环依赖检测) + CLI (check / build / run)

keel_rt       (src/runtime/*.c)                     ── 静态运行时 (Arena MemManager、context.mem/ctx 栈、有栈协程、keel_trap、I/O)
stage1        (stage1/*.keel)                       ── 纯 Keel 自举前端与 KIR v2 发射器（通过三阶段固定点校验）
```

## 构建与测试

构建 `keelc` 需要 C++23 编译器与 LLVM 23 / LLD 23 开发库（macOS 使用 Homebrew `llvm` + `lld`；Linux 静态链接实现零 `libLLVM.so` / `liblld.so` 依赖）：

```bash
# 使用预设构建（macOS arm64 / Linux x86_64 / Windows x64）
cmake --preset macos-arm64-release
cmake --build --preset macos-arm64-release

# 运行全部 10 个 CTest 测试套件（前端、管线、构建系统、虚拟线程/同步/异步 I/O/OsFs/内存/崩溃符号化、FFI 与工具链）
ctest --preset macos-arm64-release --output-on-failure

# 验证 Stage-0 -> Stage-1 -> Stage-2 == Stage-3 字节级自举不动点（5/5）
bash scripts/verify_bootstrap.sh build/macos-arm64-release

# 验证 Stage-0 与 Stage-1 全量一致性门禁（214/214）
bash scripts/verify_stage1_parity.sh build/macos-arm64-release --gate=all

# 运行零 GC 原生 Release (-O3) 性能基准
bash benchmarks/run_benchmarks.sh build/macos-arm64-release
```

## CLI 与开发工具链示例

```bash
# 1. 编译运行零 GC、零 unsafe 的并发 HTTP + JSON + OpenMetrics 订单微服务
./build/macos-arm64-release/keelc build --release examples/backend_service/main.keel -o /tmp/order_api
/tmp/order_api

# 2. 运行多文件综合 Demo 与纯 Keel 标准库运行时 Demo（虚拟线程 + select + Channel + Reactor + OsFs）
./build/macos-arm64-release/keelc run examples/multifile_app/main.keel
./build/macos-arm64-release/keelc run tests/fixtures/runtime_vthread/std_runtime_demo.keel

# 3. 格式化、静态检查、文档提取、AI Agent 语义内省与 C 头文件互操作
./build/macos-arm64-release/keelc fmt --check examples/backend_service/main.keel
./build/macos-arm64-release/keelc lint examples/backend_service/main.keel
./build/macos-arm64-release/keelc doc std/http/http.keel
./build/macos-arm64-release/keelc inspect examples/backend_service/main.keel
./build/macos-arm64-release/keelc build --emit-c-header /tmp/keel_exports.h <source.keel>
./build/macos-arm64-release/keelc bindgen <input.h>
```

## Release (`-O3`) 零 GC 实测基准（Apple Silicon）

| 基准负载 | 规模 | 吞吐（ops/sec） | 平均延迟（ns/op） |
| --- | ---: | ---: | ---: |
| 虚拟线程 MPMC Channel + `select` | 10,000 次传输 | **2,188,662** | **456.9 ns** |
| 纯 Keel SHA-256 + BLAKE3 | 1,000 对哈希 | **287,108** | **3,483 ns** |
| 线性时间 `O(n·s)` Thompson NFA 正则 | 5,000 次匹配 | **171,821** | **5,820 ns** |
| 环回 HTTP + 每请求 `ArenaMgr` + JSON 校验 | 2,000 请求 | **11,497** | **86.9 µs** |
