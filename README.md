# keelc (Stage-0 C++23 + LLVM 23 Bootstrap Compiler)

`keelc` 是 **Keel（龙骨）v0.1** 的 Stage-0 宿主编译器（C++23 + **LLVM 23**），采用严格单向依赖的 6 层模块架构，直接将 Keel IR 降级为 LLVM IR 并通过 LLVM `TargetMachine` 生成原生目标文件（`.o`）与可执行文件。

## 模块架构

```text
keel_common   (include/keel/common,   src/common)   ── SourceFile, Span, DiagEngine (Human + JSON), Arena
      ▲
keel_frontend (include/keel/frontend, src/frontend) ── 12B Token, Lexer+ASI, Arena AST, LL(1)+Pratt Parser
      ▲
keel_sema     (include/keel/sema,     src/sema)     ── TypePool, SymbolTable, 泛型单态化, impl 方法, Result/mut/match/context 校验
      ▲
keel_ir       (include/keel/ir,       src/ir)       ── Typed IR, LIFO defer + context 清理, 错误联合提升, IR Dumper
      ▲
keel_codegen  (include/keel/codegen,  src/codegen)  ── LLVM 23 原生后端 (Keel IR → LLVM IR → verifyModule → TargetMachine .o)
      ▲
keel_driver   (include/keel/driver,   src/driver)   ── CLI 编排 (check / build / run)

keel_rt       (src/runtime/keel_rt.c)               ── 静态原生运行时 (I/O、字符串拼接、线程局部 @context_value 栈)
```

## 依赖与构建

需要支持 C++23 的编译器与 **LLVM 23**（`llvm-23-dev`）：

```bash
cmake -S . -B build -DCMAKE_BUILD_TYPE=Debug
cmake --build build -j
ctest --test-dir build --output-on-failure
```

## CLI 使用示例

```bash
# 编译 Hello World 原生可执行文件并运行
./build/keelc build examples/hello.keel -o build/hello
./build/hello

# 直接运行全特性 Demo（泛型、match 模式匹配、with/context.get[T]()、Result/错误联合/try/catch、defer LIFO、impl、for 区间）
./build/keelc run examples/full_features_demo.keel

# 查看 LLVM 23 IR 输出
./build/keelc check examples/hello.keel --emit-llvm

# 语法与语义检查（支持 --syntax-only / --format=json / --dump-ast / --dump-ir）
./build/keelc check tests/fail/unhandled_result.keel --format=json
```
