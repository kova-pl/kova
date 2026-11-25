# keelc (Stage-0 C++23 + Static LLVM 23 + Embedded LLD)

`keelc` 是 **Keel（龙骨）v0.1** 的 Stage-0 宿主编译器（C++23），**静态链接 LLVM 23 并内嵌 `lld` ELF 链接器**：编译出的 `keelc` 二进制本身不依赖系统 `libLLVM.so` / `liblld.so`，也不调用外部 `cc` 或 `ld` 进程。

## 设计规范文档 (`docs/`)

- [`docs/keel_v0.1_language_spec.md`](docs/keel_v0.1_language_spec.md) — Keel 语言架构与工程设计规范（v0.1 草案）
- [`docs/keel_v0.1_stdlib_spec.md`](docs/keel_v0.1_stdlib_spec.md) — Keel 标准库架构与模块全景设计规范（v0.1 草案）
- [`docs/keel_v0.1_build_spec.md`](docs/keel_v0.1_build_spec.md) — Keel 构建系统与包管理器架构设计规范（v0.1 草案）
- [`docs/keel_v0.1_annotations_spec.md`](docs/keel_v0.1_annotations_spec.md) — Keel 编译期注解体系与编译器提示生效机制深度规范（v0.1 草案）
- [`docs/keel_v0.1_grammar.md`](docs/keel_v0.1_grammar.md) — Keel v0.1 冻结文法规范（EBNF 与前端解析契约）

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
keel_codegen  (include/keel/codegen,  src/codegen)  ── Static LLVM 23 (IR → .o) + 进程内 lldELF 链接器 + 溢出检查内建指令
      ▲
keel_driver   (include/keel/driver,   src/driver)   ── 多文件 ModuleLoader (拓扑排序/循环依赖检测) + CLI (check / build / run)

keel_rt       (src/runtime/keel_rt.c)               ── 静态运行时 (Arena MemManager、context.mem/ctx 栈、keel_trap、I/O)
```

## 构建与测试

构建 `keelc` 本身需要 C++23 编译器与 LLVM 23 / LLD 23 静态开发库（`llvm-23-dev`、`liblld-23-dev`、`libpolly-23-dev`）；生成的 `keelc` 二进制运行时**零 LLVM/LLD 动态库依赖**：

```bash
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j
ctest --test-dir build --output-on-failure
readelf -d build/keelc | grep NEEDED
```

## CLI 使用示例

```bash
# 1. 编译 Hello World 原生可执行文件并运行
./build/keelc build examples/hello.keel -o build/hello
./build/hello

# 2. 运行多文件综合 Demo（跨文件 import、Arena MemManager + new 堆分配、..base、move、if let、泛型 impl[T]、Trait 约束、安全整数运算）
./build/keelc run examples/multifile_app/main.keel

# 3. 运行全特性单文件 Demo（泛型、match、with/context.get[T]()、错误联合 + try/catch + defer）
./build/keelc run examples/full_features_demo.keel

# 4. 查看 LLVM 23 IR 输出
./build/keelc check examples/hello.keel --emit-llvm
```
