# keelc (Stage-0 C++23 Bootstrap Compiler Skeleton)

`keelc` 是 **Keel（龙骨）v0.1** 的 Stage-0 宿主编译器前端骨架（C++23），用于在自举前快速验证 `keel_v0.1_grammar.md` 词法/语法、诊断协议与后续类型检查 / Fast Debug 后端的接入。整体设计保持轻量、扁平、易替换。

## 目录结构

- `include/keel/source.hpp`：源码缓冲、行列映射与 8 字节 `Span`
- `include/keel/diag.hpp` / `src/diag.cpp`：结构化诊断（人类终端格式 + `--format=json`）
- `include/keel/token.hpp` / `include/keel/lexer.hpp` / `src/lexer.cpp`：12 字节扁平 Token、37 个保留关键字、嵌套块注释与 Go/Swift 风格 ASI
- `include/keel/arena.hpp` / `include/keel/ast.hpp`：索引句柄（32-bit `NodeId`）+ 扁平 `std::vector` Arena AST 与 S-expr 风格的 AST Dump
- `include/keel/parser.hpp` / `src/parser.cpp`：LL(1) 递归下降声明/类型/语句解析 + Pratt 表达式解析器 + 语句级错误恢复
- `src/main.cpp`：命令行入口（`keelc check <file> [--format=json] [--dump-ast]`）
- `tests/`：单元测试与正反例 `.keel` 夹具
- `docs/keel_v0.1_grammar.md`：冻结版 Keel v0.1 EBNF 文法参考

## 构建与测试

```bash
cmake -S . -B build -DCMAKE_BUILD_TYPE=Debug
cmake --build build -j
ctest --test-dir build --output-on-failure
```

## CLI 使用示例

```bash
./build/keelc check tests/pass/order_service.keel --dump-ast
./build/keelc check tests/fail/bad_syntax.keel
./build/keelc check tests/fail/bad_syntax.keel --format=json
```
