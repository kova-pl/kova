# KOV-2089 · 位置调用与标签语法基线

基于 `0dbab6b2b`，Windows，`kova 0.5.0`（stage1 self-hosted）。这是现状回归测试，不是命名参数的设计规范。**交换标签不会交换实参**：`pair(b: 1, a: 2)` 得到 102 而非 201。未知、重复标签也没有触发检查错误。

## 从源码到绑定

1. `compiler/kova_syntax_expr.kova:373` 的 `parse_arg_list` 在允许标签和 `mut` 的调用上下文（见 :1489）按出现顺序追加参数。普通表达式直接入列；`IDENT : expr` 包成 `AST_EXPR_ARG`，flags 为 2，`data0` 是驻留的标签名，`data1` 是值。`mut expr` 是另一分支，设置 `AST_FLAG_MUT`，`data0` 为 `AST_NONE`，`data1` 为值。
2. `compiler/kova_hir_check_closures.kova:2907` 的 `unwrap_call_arg` 对包装节点只返回 `data1` 和 `AST_FLAG_MUT` 是否置位，普通节点返回原节点和 false。**标签在这里不再传给绑定逻辑**，但语法树仍可供格式化使用。
3. `compiler/kova_hir_check_call.kova:861` 的 `check_call_expr` 在 :1936 附近按 `a_start + ai` 取实参并解包，按 `crow.extra_start + ai` 取对应形参，保留 `HIR_EFLAG_MUT_ARG`。这条路径不按 `data0` 查找或重排形参。

## 独立探针

每例单独定义被调用者。普通 `pair(a: i64, b: i64)` 返回 `a * 100 + b`，由程序退出码观察顺序。下表的 0/1 是工具退出码，最后一列是程序结果，不是构建状态。

| 调用或对照 | fmt | check | build | 运行结果 |
| --- | --- | --- | --- | --- |
| `pair(1, 2)` | 0 | 0 | 0 | 102，a=1、b=2 |
| `pair(a: 1, b: 2)` | 0 | 0 | 0 | 102，a=1、b=2 |
| `pair(foo: 1, bar: 2)` | 0 | 0 | 0 | 102，a=1、b=2 |
| `pair(b: 1, a: 2)` | 0 | 0 | 0 | 102，a=1、b=2 |
| `pair(a: 1, a: 2)` | 0 | 0 | 0 | 102，a=1、b=2 |
| `pair(1, b: 2)`、`pair(a: 1, 2)` | 0 | 0 | 0 | 均为 102，a=1、b=2 |
| `pair(mut y, 2)`、`pair(uid: x, mut y)`（对应可变形参） | 0 | 0 | 0 | 均为 102，第一位 1、第二位 2 |
| `pair(a: mut y, 2)`、`pair(mut a: y, 2)` | 0 | 1 | 1 | 未运行；首个语法错误 E0101，另有级联诊断 |
| 方法、泛型函数、函数指针、闭包（各自独立） | 0 | 0 | 0 | 各为 102，第一位 1、第二位 2 |
| 结构体字段字面量（反序字段） | 0 | 0 | 0 | 201，a=2、b=1 |

`tests/migrated_l3/positional_call_labels.json` 逐例记录源文件、完整源码、表达式范围（行、列从 1 起，第三项为长度）、格式化结果、检查诊断及位置、构建和运行结果。定位诊断用原始源码而非格式化副本。退出码解码只适用于这些小整数。两种同一实参叠加标签和 `mut` 的写法失败，不能据此推断相邻参数不能分别使用标签和 `mut`。未定义符号或链接失败也不能证明标签被拒绝。

## 相似语法与调用扫描

- `tests/migrated_l3/test_frontend.py:285`、`:295` 的 `FormatterTests.test_v01_grammar_and_fmt` 保留 `pair(uid: x, mut y)` 格式化证据。原测试不判断绑定；本套件另用已定义函数验证运行结果。
- `tests/m24_combined_e2e_test.kova:18` 的 `@json(rename: "low")` 是注解配置；`tests/lsp/closed_aliases.kova:65` 的 `with (mem: arena)` 是上下文绑定。两者只作源码分类，不属于调用参数。结构体字段则由独立运行对照验证按名赋值。
- 在基线提交上扫描已跟踪调用及代码生成文本，区分声明、注解、注释、字符串和实际调用。首参数同一行带标签的 `.kova` 粗筛排除声明等后得到 9 行，属于注释或字符串，包括 `tests/stage1_conformance/build_script_test.kova:73` 的 `b.add_exe(name: ...)` 和 `tests/stage1_conformance/kova_syntax_bracket_recovery_test.kova:292` 的 `calc(type: 1)` 等测试输入。编译器和 Python 中也有 ABI 注释、调试元数据等非调用命中。此扫描不能排除跨行、后续参数或动态拼接的调用。

```powershell
git grep -nE '\w+\(\w+: ' 0dbab6b2b -- '*.kova' | rg -v 'fn |@|macro |struct |enum |extern '
git grep -nE '\w+\(\w+: ' 0dbab6b2b -- 'tests/*.py' 'compiler/*.kova'
```

## 复现（仓库根目录，PowerShell）

```powershell
$compiler = 'C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe'
$test = 'tests/migrated_l3/test_positional_call_labels.py'
python $test $compiler
python $test $compiler --record "$env:TEMP\kov-2089-stage1.json"
python $test ..\kova\build\win-rel\stage1-seed-bin\kova-seed.exe --record "$env:TEMP\kov-2089-seed.json"
```

单例可将 JSON 中的源码放在独立目录的 `main.kova`，运行 `& $compiler fmt main.kova`，恢复原文后依次运行 `& $compiler check main.kova --format=json`、`& $compiler build main.kova -o probe.exe`，仅构建成功后运行 `./probe.exe; $LASTEXITCODE`。更新基线前应审阅临时 JSON 的差异。

Seed 同报 0.5.0，但不作为本套件的通过标准：方法和泛型样例观察到 fmt 返回 2、源码未变，check 返回 0，build 返回 1，`lld-link` 缺少 `keel_domain_boot`，因此未验证这些样例在 Seed 上的运行绑定。
