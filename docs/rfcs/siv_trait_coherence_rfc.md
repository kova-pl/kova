# RFC：SIV 包身份下的 Trait Impl 归属、孤儿规则与跨包一致性（KOV-1368）

**状态**：规范冻结。基线为 `dev/0.4.7` 的 `b28911b570b787169a3430c9d932e8d631325710`。

## 背景与范围

本 RFC 冻结限定包名下 nominal trait impl 的源代码和 `.bmeta` 一致性。本文中的 MUST 表示实现与产物必须满足的要求。现有编译器提供包限定名、源代码孤儿检查及 impl 模式匹配。本 RFC 定义的 canonical impl 记录、扩展标记和双来源诊断由一致性 oracle 验收，当前编译器尚未实现这部分契约。固有 impl、旧式平坦名字查找以及非 nominal receiver 的现有行为沿用各自规则。

## 1. Canonical ownership and orphan rules

- `PackageId` 是依赖解析器选定的、区分大小写的完整包身份。项目根包取 `mod.kova` 的 `name`，依赖取与生产方 `name` 匹配的 `package`。解析器在每个包身份内选择版本及来源。依赖键、import 别名、挂载路径、缓存路径和 SemVer 字符串均不参与 `PackageId` 比较。见 [依赖选择](../../compiler/host_project_build_deps.kova) 和 [包路径验证](../../std/sys/workspace/workspace.kova)。
- trait 的 `trait_pkg` 取原始 trait 声明的 `PackageId`。nominal receiver 的 `type_pkg` 取原始 struct 或 enum 声明的 `PackageId`，包括泛型 receiver 的外层声明。类型实参的归属不参与孤儿判断。`impl_pkg` MUST 取包含 `impl` 声明的包。
- 判定前 MUST 递归解析透明别名、公开重导出及 import 绑定。它们只提供到同一声明的名字，永远不能转移归属。`pub type Alias = upstream.T` 保留 `upstream.T` 的身份，另行声明的 nominal wrapper 拥有自己的身份。canonical 符号沿用 `package_symbol(owner, name)` 的 `$pkg.<owner UTF-8 字节长度>_<owner><name UTF-8 字节长度>_<name>`，其中 `owner` 为 `PackageId`。根命名空间的 `name` 为声明名，包内其他命名空间使用原始声明的点分限定名。根命名空间由包入口的源码命名空间确定。见 [限定包名](../architecture/qualified-package-imports.md)、[包符号与 import 解析](../../compiler/parser_imports.kova)、[trait 索引](../../compiler/state_symbols.kova)、[别名解析](../../compiler/aggregates_helpers.kova) 和 [元数据透明别名](../../compiler/bmeta_emit.kova)。
- 每条 impl MUST 满足 `impl_pkg == trait_pkg || impl_pkg == type_pkg`。否则 MUST 在该声明报告 `E0720`。先检查归属，再比较合法 impl 的覆盖范围。源代码入口是 `register_trait_impl` 和 `impl_has_local_owner`。见 [trait impl 注册](../../compiler/parser_meta_ct_traits.kova)。

## 2. SIV cross-major-version isolation

`pkg` 和 `pkg/v2` 是不同的 `PackageId`，其各自定义的 `Tr` 和 `T` 也是不同声明。比较 MUST 保留 `/v2`，即使同一仓库或项目根名发布了两个包。`pkg/v2` 为 `(pkg.Tr, pkg.T)` 提供 impl 时，两个声明都属于 `pkg`，MUST 报 `E0720`。同样，`pkg` 为 `(pkg/v2.Tr, pkg/v2.T)` 提供 impl 也 MUST 报 `E0720`。两个包各自实现自己的 `(Tr, T)` 可以共存。相同 `PackageId` 的多版本或多来源冲突仍由依赖解析阶段处理。见 [SIV 解析与链接回归](../../tests/siv_prelink/test_siv_prelink.py)。

## 3. Overlap and deterministic diagnostics

在已解析的依赖闭包中，收集所有可见的合法源代码 impl 和导入记录，然后按 `canonical_impl_id` 去重。同一 ID 的记录 MUST 具有相同的 canonical key 与归属。同一声明经由 diamond 中两条路径传入，仍然只有一条 impl。不同 ID 即使来自同一包、具有相同 head 或相同方法体，也表示不同声明。

不同 ID 的 impl 在 trait 身份相同且 receiver 相等或按第 4 节可统一时发生重叠。对每个无序冲突对 MUST 产生一条 `E0721`。每条诊断包含两个来源，先按 `(impl_pkg, file, line, column, end_line, end_column)` 排序这两个来源，再按两个来源组成的元组排序全部冲突诊断。字符串比较无符号 UTF-8 字节，坐标按整数比较。不得以第一条访问到的 impl 决定唯一赢家、主位置或报告顺序。改变依赖声明、遍历、导入记录顺序 MUST 得到相同的 canonical 诊断字节。

`E0721` 的 canonical 文本由以下三行组成，使用 UTF-8、LF，末行也以 LF 结束。`<...>` 表示替换字段。第一条来源同时是主位置。命令行渲染可以附加上下文。

```text
error[E0721]: overlapping trait implementations
  <impl_pkg> <file>:<line>:<column>-<end_line>:<end_column>
  <impl_pkg> <file>:<line>:<column>-<end_line>:<end_column>
```

当前 `bmeta_read_impl` 从 `summary.package` 获取来源包，`imported_impl` 返回首个匹配记录，诊断只有当前元数据文件的位置。源代码 `record_trait_conflict` 也只存储一侧位置。该实现提供 `E0721` 的既有语义，双来源与排序采用本节契约。见 [导入记录解码](../../compiler/bmeta_decode.kova) 和 [源代码冲突记录](../../compiler/dyn_traits.kova)。

## 4. Generic coverage and `.bmeta` wire schema

### Generic coverage

泛型 impl 只覆盖 Stage-1 已支持的有限、一级 receiver 模式。外层必须是可解析的 nominal receiver，trait 是已解析的 trait 声明，每个 impl 参数必须由 receiver 固定。比较两个 head 时先将两边变量分开，再结构统一 receiver。相同 nominal 构造子要求相同声明、相同实参数量并逐项统一；变量保持重复出现的等式约束，并执行 occurs check。非变量原子只按规范值相等匹配。该过程只在有限类型树上运行。

trait bounds 仍用于已有的实例化检查，MUST NOT 用来证明两个有共同 receiver 的 head 互斥。具体 impl 和覆盖它的泛型 impl 也相互重叠。不得进行优先级选择、特化回溯、开放式 trait 求解或执行任意 comptime 谓词来决定覆盖关系。receiver 无法固定的泛型参数使用现有 `E0724`。见 [模式统一](../../compiler/generics.kova)、[泛型实例化](../../compiler/parser_types_sigs.kova) 和 [bounds 检查](../../compiler/dyn_traits.kova)。

### Wire schema

沿用 `.bmeta` 的 `version: 1` envelope 和 `summary.impls` 数组。现有 `bmeta_collect_impl` 为声明或模板写出 `name`、`trait` 和 `type`，并跳过模板实例。保留这三个字符串作既有签名与显示用途。`summary.package` 仍是 `bmeta_decode` 用来构造源码 `package` 声明的点分命名空间，可能与含 `/v2` 的 `PackageId` 不同。coherence MUST 从包解析结果绑定记录中的 `PackageId`。本契约的 producer MUST 在 `summary.required_extensions` 中声明 `siv_trait_coherence_v1`，并为每个受本 RFC 涵盖的 impl 写出下列字段。转发必须保留原记录的身份和来源。模板只写一条记录，实例化不产生新 impl ID。见 [版本和 fingerprint 封装](../../compiler/bmeta_manifest.kova)、[impl 写出](../../compiler/bmeta_emit.kova)、[包名载入](../../compiler/loader.kova) 和 [元数据解码](../../compiler/bmeta_decode.kova)。

| 字段 | JSON 类型 | 规范值 |
| --- | --- | --- |
| `trait_pkg` | string | trait 原始声明的 `PackageId` |
| `type_pkg` | string | receiver 外层 nominal 声明的 `PackageId` |
| `impl_pkg` | string | impl 原始声明的 `PackageId`，在定义产物中等于解析器选定的产物所属包身份 |
| `origin` | object | `file` 字符串及 `line`、`column`、`end_line`、`end_column` 四个正整数 |
| `canonical_impl_id` | string | 来源元组 `[impl_pkg,file,line,column,end_line,end_column]` 的 canonical JSON |
| `canonical_key` | array | `[trait_symbol,receiver_term]`，其中 `trait_symbol` 为第 1 节定义的包符号 |
| `canonical_key_hash` | string | `canonical_key` 的 canonical JSON 字节做 FNV-1a-64，输出 16 位小写十六进制 |
| `sort_key` | array | `[canonical_key_hash,canonical_json(canonical_key),impl_pkg,file,line,column,end_line,end_column]` |

`origin.file` MUST 是相对 `impl_pkg` 包根的源文件路径，以 `/` 分隔，禁止空段、`.`、`..`、反斜杠及控制字符。坐标从 1 开始，列按 UTF-8 字节计，跨度从 `impl` 关键字开始，至打开 impl body 的 `{` 之前结束（半开区间）。换机器、缓存目录或依赖挂载目录 MUST 不改变来源。同一已解析包快照内，来源元组标识一个声明。

`receiver_term` 为零起始的变量整数，或 `[constructor,arguments]`。变量按照在 receiver 中从左到右首次出现的顺序编号，重复出现使用同一个整数。nominal constructor 使用第 1 节的包符号，`arguments` 为声明顺序的规范化实参。对应 Stage-1 的 `pattern_parts` 和引用匹配，其他递归构造子为 `Option`、`Result`、`error_union`、`ref`、`ref mut` 和 `ref frozen`，子项保持类型系统顺序。原子用无实参的 `[atom,[]]`，如 `["i64",[]]`。已有的 concrete 常量实参用 `["const",[[scalar,[]],[bits,[]]]]`，`scalar` 是标量 `bmeta_type` 名，`bits` 是其无符号 64 位十进制位模式字符串。其余在 Stage-1 仅能做相等比较的闭合类型，使用 `bmeta_type` 的规范拼写并将其中的 nominal 名替换为包符号。每条记录的 receiver 根 MUST 为 nominal constructor。模式编码不增加源码语法。见 [类型编码](../../compiler/bmeta_emit.kova) 和 [聚合类型解析](../../compiler/aggregates_parse.kova)。

Canonical JSON 使用 UTF-8，数组元素间只插入 `,`，整数用无前导零的十进制。字符串使用 JSON 转义，`"` 与 `\` 必须转义，U+0000 至 U+001F 用小写 `\u00xx`，其余字符直接编码。FNV-1a-64 与 `bmeta_fingerprint` 使用相同算法，初值 `14695981039346656037`，每字节先 XOR，再乘 `1099511628211` 并取模 `2^64`。这项 hash 独立于 envelope fingerprint。读取者 MUST 使用完整 canonical key 比较相等性，hash 相撞不能合并记录。`summary.impls` 按 `sort_key` 升序排列，字符串按 UTF-8 字节比较，整数按数值比较。包、ID、hash、排序键和来源 MUST 与声明及推导值一致。

### Compatibility and diagnostic codes

| Code | 本契约中的含义 |
| --- | --- |
| `E0720` | 已解析 impl 的 trait 和 nominal receiver 都由其他包定义，包括透明别名绕过和跨 major 孤儿。Canonical 文本沿用 `file:line:column: error[E0720]: trait or nominal receiver must be defined in the current package`。 |
| `E0721` | 两个不同 canonical impl 覆盖同一 trait/receiver，格式见第 3 节。 |
| `E0724` | 现有泛型 impl 参数无法由 receiver 固定，沿用 impl 契约校验码。 |
| `E0890` | 读取者不支持必需元数据扩展或版本，或在 canonical 校验需要记录时只取得 legacy metadata。 |
| `E0891` | 扩展已声明但 canonical 记录缺失完整字段、字段或来源不一致，或无法解析记录引用的声明。相同 ID 携带不同 canonical 内容也使用此码。 |

旧版读取器通过 `bmeta_check_requirements` 为未知必需扩展报告 `E0890`。历史 `impls` 及 decode 兼容的 `trait_impls`、`receiver` 或文本 head 继续适用于旧模式。需要 canonical 校验时 MUST 从源代码重建或取得带扩展的元数据，不能从旧 head、导入位置或 `.bmeta:1:1` 合成 impl ID 和来源。由扩展提供的、结构有效但违反孤儿规则的记录仍报告 `E0720`。见 [元数据要求及兼容解码](../../compiler/bmeta_decode.kova)。

## 一致性验收

标准库 `unittest` 运行 `tests/conformance/coherence_siv/` 一致性矩阵的纯 Python 参考 oracle，覆盖别名孤儿、SIV 跨 major 孤儿、双来源冲突及依赖排列不变性、双 major 合法共存及 diamond 去重。矩阵以解析后的声明、绑定和来源为输入。重叠场景使用显式的 canonical record 图，便于独立验收 coherence 消费端。一个普通包图中，trait 和 receiver 的两个定义方如果都从源码引用对方，会先遇到依赖环检查。

```sh
python3 -B -m unittest -v tests/cli/test_siv_trait_coherence_spec.py
python3 scripts/audit_stage1_boundaries.py
```
