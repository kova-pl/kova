# keelc (Stage-0 C++23 Bootstrap Compiler)

`keelc` 是 **Keel（龙骨）v0.1** 的 Stage-0 宿主编译器（C++23），按清晰的单向依赖分层拆分，便于后续自举时按模块平滑替换。

## 模块架构

```text
keel_common   (include/keel/common,   src/common)   ── SourceFile, Span, DiagEngine (Human + JSON), Arena
      ▲
keel_frontend (include/keel/frontend, src/frontend) ── 12B Token, Lexer+ASI, Arena AST, LL(1)+Pratt Parser
      ▲
keel_sema     (include/keel/sema,     src/sema)     ── TypePool, SymbolTable, Checker (Result/mut/@value/try/catch/orelse)
      ▲
keel_ir       (include/keel/ir,       src/ir)       ── Structured Typed IR, 块级 LIFO defer 展开, IR Dumper
      ▲
keel_codegen  (include/keel/codegen,  src/codegen)  ── Fast Debug C11 原生代码生成后端 (cc -O0)
      ▲
keel_driver   (include/keel/driver,   src/driver)   ── CLI 编排 (check / build / run)
```

## 构建与测试

```bash
cmake -S . -B build -DCMAKE_BUILD_TYPE=Debug
cmake --build build -j
ctest --test-dir build --output-on-failure
```

## CLI 使用示例

```bash
# 直接编译并运行端到端 Demo
./build/keelc run examples/order_demo.keel

# 编译为原生可执行文件（可加 --dump-ir / --emit-c 观察中间产物）
./build/keelc build examples/order_demo.keel -o build/order_demo
./build/order_demo

# 语法与语义检查（支持 --syntax-only / --format=json / --dump-ast / --dump-ir）
./build/keelc check tests/fail/unhandled_result.keel
./build/keelc check tests/fail/unhandled_result.keel --format=json
```
