# RFC-0012 v2：可观测证据驱动的双后端验证与并发预测猎虫

- **RFC 编号**：0012
- **版本**：v2（冻结 `rfc12-contract-v1` 交换格式）
- **状态**：Active Draft（Track A/B/C/D 原型已对齐）
- **归属模块**：`stage1/`（`emit-analysis` / KIR）、`std/verify/`、`keel_driver`、`keel_obs`、`scripts/obs_hunt/`
- **前置与关联文档**：[`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md)、[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)、[RFC-0006](0006-agent-first-debug-perf-observability.md)、[RFC-0007](0007-ai-guided-wasm-code-splitting.md)
- **取代**：`0012-observability-guided-why3-bug-hunting.md` 中“单一 Why3/MLCFG 闭环 + 无约束线上外推”的 v1 原型假设；旧文保留为历史草稿。

---

## 1. 摘要

RFC-0012 v2 将“线上正常流量 → 不变量候选 → 形式化反例 → 实跑复现”的闭环收敛为**一个类型化验证条件（VC）契约、两个求解后端、两种验证范围**：

1. **一个 VC**：编译器 KIR 与运行时轨迹最终都降到同一份 `VCV1`，不重复实现路径条件、整数宽度、变体判别和切片端点语义。
2. **两个后端**：本地直接执行 Z3 SMT-LIB2 CLI；CI 同时生成 Why3 `.mlw` 并由固定版本 Why3 驱动复核。
3. **两种范围**：`program` 只能报告 `proved` 或静态反例；`trace` 只在显式 bound 内报告 `witness` 或 `no_witness_within_bound`。轨迹搜索不得冒充全程序证明。
4. **一处缓存**：内容寻址的 proof artifact cache 只接受已验证且结论有效的求解结果；超时、`unknown`、`unsupported` 与工具错误永远不能成为缓存命中。
5. **默认失败关闭**：空 VC 集合、SMT `(error ...)`、`unknown`、意外 verdict、缺失期望 VC 一律使批处理失败。

v2 的首要可合并里程碑仍是**真实切片边界对**：同一个 `.keel` 函数在强 guard 下必须 `proved`，把上界从 `< len` 放宽为 `<= len` 后，Z3 必须给出 `i = len` 的 `countermodel`。

---

## 2. 证据边界与信任链

| 边界 | 责任 | 不可破坏的约束 |
| :--- | :--- | :--- |
| Compiler → VC | 读取版本化 `emit-analysis` / KIR 并降低为 `VCV1` | 每个 VC 必须指向 build、输入摘要、源位置与编译器操作；缺少宽度、符号性、溢出模式、端点约定、变体判别或所有权事实时必须报 `unsupported`，不得猜测 |
| Recorder → Trace | 将 `keel-obsd`、Flight Recorder、结构化日志归一化为 `TraceV1` | 保留 producer/version、事件 ID、task-local `seq`、生命周期限定对象、`peer` 因果边与截断/丢失标记；时间戳只能定位事件，不能单独构成跨任务 happens-before |
| Trace → Candidates | 从观测中提名谓词并生成有界 trace VC | `basis: "observation"` 只能出现在 `trace` scope；观测上界不得升级为全程序上界 |
| VC → Backend | Z3 SMT-LIB2 与 Why3 `.mlw` 消费同一 premises/goal | 后端选择发生在类型检查与语义降低之后；任何 SMT 语法错误、工具失败或后端分歧都不得被吞掉 |
| Backend → Cache/Report | 保存结果、模型/核心、查询与 replay provenance | 静态反例必须经过编译器语义校验；并发 witness 必须满足声明的运行时模型；缓存发布前必须通过契约与可缓存性校验 |

---

## 3. 冻结交换格式（`rfc12-contract-v1`）

**唯一 schema**：

```text
scripts/obs_hunt/rfc12_contract.schema.json
```

**纯 Python 结构/类型验证器**：

```text
scripts/obs_hunt/proof_artifacts.py
```

不依赖外部 `jsonschema` 包，也不依赖 Python `z3` wheel。schema 负责结构；验证器额外检查排序、引用、重复 ID、scope 约束与表达式类型。

### 3.1 `TraceV1`

必填字段：

| 字段 | 约束 |
| :--- | :--- |
| `version` | 整数 `1` |
| `producer` / `producer_version` | 非空字符串 |
| `build_id` | 非空字符串；用于绑定 capture identity |
| `complete` | 布尔值；缺失、截断、ring 丢失必须为 `false` |
| `events` | 事件数组 |

事件字段固定为 `id`、`task`、`seq`、`kind`、`object`、`peer`、`source`：

- `id`、`task`、`kind` 是非空字符串；
- `seq` 是 task-local 非负整数，且 `(task, seq)` 不得重复；
- `object` 是生命周期限定 ID 或 `null`，例如 `slot:7@generation:3`；不得用裸 slot/pointer ID 跨代际连接；
- `peer` 是有证据的匹配事件 ID 或 `null`；
- `source` 可保存 producer 原始位置/过滤信息或为 `null`。

后端专有证据保留在原 capture 中，由 `build_id + event id` 定位；`TraceV1` 只保存可移植事实。

### 3.2 `VCV1`

必填字段：

| 字段 | 约束 |
| :--- | :--- |
| `version` | 整数 `1` |
| `id` | 非空字符串 |
| `scope` | `program` 或 `trace` |
| `profile` | 非空语义 profile；当前有效值为 `QF_LIA` |
| `origin` | 至少包含 `build_id`、`input_digest`；可含 `operation_ids` / `event_ids` / `source` / `span` |
| `symbols` | 名称到 `Int` / `Bool` 的映射 |
| `premises` | `{id, basis, ref, expr}` 数组，ID 唯一 |
| `goal` | Boolean 表达式 |
| `bound` | `program` 必须为 `null`；`trace` 必须为非空显式 bound |

`origin.complete` 在 `trace` scope 必须存在。允许的 premise `basis` 为：

- `semantics`：编译器定义的操作语义；
- `path`：当前控制流路径条件；
- `contract`：`requires` / `ensures` / callee summary；
- `proved`：已验证的传递依赖，必须内嵌对应 program-scope `proved` artifact，并证明与 premise 完全相同的 typed goal；仅匹配 ID、名称或自报 `validated` 不足以授权；
- `observation`：仅 trace scope 可用的观测事实。

`origin.complete=false` 的 trace 捕获必须在任何求解前失败关闭为 `unknown`，不得产生或缓存 `witness` / `no_witness_within_bound`。

### 3.3 Expressions

表达式是 JSON 数组，操作符与类型如下：

| 表达式 | 参数类型 | 结果 |
| :--- | :--- | :--- |
| `["v", name]` | 已声明 symbol | symbol 的排序 |
| `["int", decimalString]` | 十进制字符串，如 `"-7"` | `Int` |
| `["bool", true]` | JSON boolean | `Bool` |
| `["and" / "or" / "implies", a, b]` | `Bool, Bool` | `Bool` |
| `["eq", a, b]` | 两个相同排序 | `Bool` |
| `["lt" / "le", a, b]` | `Int, Int` | `Bool` |
| `["add" / "sub", a, b]` | `Int, Int` | `Int` |
| `["not", a]` | `Bool` | `Bool` |
| `["ite", cond, then, else]` | `Bool`，两个同排序分支 | 分支排序 |
| `["mul_const", expr, coefficient]` | `Int` 表达式 + 整数字面量 | `Int` |
| `["in_bounds", i, len]` | `Int, Int` | `Bool`，`0 <= i < len` |
| `["in_slice", lo, hi, len]` | `Int, Int, Int` | `Bool`，`0 <= lo <= hi <= len` |

`mul_const` 可在任一侧放置系数，系数可为十进制字符串、JSON 整数或 `["int", decimalString]`；两侧同时是字面量时属于歧义输入，验证器拒绝。未知操作符、错误 arity、未解析变量、排序不匹配一律 `error`。

### 3.4 `ResultV1`

必填字段：`version=1`、`vc_id`、`scope`、`status`、`reason`、`evidence`。

| status | 含义 | 合法 scope |
| :--- | :--- | :--- |
| `proved` | premises 可行且 `A ∧ ¬G` unsat，编译器语义范围内成立 | 仅 `program` |
| `countermodel` | `A ∧ ¬G` sat，静态反例 | `program` |
| `witness` | bound 内找到轨迹反例 | `trace` |
| `no_witness_within_bound` | `A ∧ ¬G` 在显式 bound/profile 内 unsat | `trace` |
| `infeasible` | premises 本身 unsat | 两者 |
| `unknown` | 求解器超时/资源耗尽/无结论 | 两者 |
| `unsupported` | 缺少语义事实或 profile 不支持 | 两者 |
| `error` | 输入、SMT、工具或后端一致性错误 | 两者 |

`evidence` 保存查询、完整 transcript、manifest、model、unsat core、replay 结果与 solver identity。直接 Z3 成功只标注为 solver-checked；独立证书检查属于额外能力。

`evidence.unsat_core` 在所有后端统一为一个对象，而不是裸字符串数组：

```json
{
  "assertions": ["rfc12_premise_0", "rfc12_goal_negated"],
  "premise_ids": ["p0"],
  "includes_negated_goal": true,
  "minimal": true,
  "deletion_checks": [
    {
      "removed": "rfc12_premise_1",
      "remaining": ["rfc12_premise_0", "rfc12_goal_negated"],
      "status": "unsat"
    }
  ]
}
```

`proved` / `no_witness_within_bound` 的 core 必须包含 negated goal；`infeasible` 的 core 必须不包含。缓存发布前还要求非空、自洽的 feasibility/refutation/model/core 与 solver identity evidence；伪造 verdict、空 evidence 或与 evidence 矛盾的结论不得命中。

### 3.5 `ProofArtifactV1`

Proof artifact 是缓存发布单元，包含：

- `vc` 与 `result`；
- `cache_key` / `cache_key_algorithm`；
- `payload_digest`，绑定 `vc`、verdict、evidence、依赖、solver/driver 与 minimization provenance；
- solver binary/version/options/`timeout_seconds` 与可选 Why3 driver identity；
- 传递 contract/proof dependencies；
- prelude/emitter digests；
- unsat-core 最小化与 counterexample replay provenance；
- 当前 `source_map`；
- `validation = {validated: true, contract: "rfc12-contract-v1"}`。

`source_map` 将语义 origin/premise ref 映射到当前源位置；缓存命中时重新绑定当前 VC 的源跨度，而不是返回旧文件坐标。

---

## 4. Compiler/KIR → VC 降低

### 4.1 `Slice` / `Index`

仅当编译器证据明确给出长度、端点约定（当前为半开区间）、位宽、符号性与 checked/wrapping 行为时才降低：

- `Rfc12Bounds.in_bounds (i len: int) = 0 <= i < len`
- `Rfc12Bounds.in_slice (lo hi len: int) = 0 <= lo <= hi <= len`

必须覆盖 `i = len`、`len = 0`、负 signed index 与 `lo = hi = len`。端点或宽度缺失时，不生成猜测性 proof。

### 4.2 `Overflow`

checked `add` / `sub` 使用声明位宽与符号性生成机器边界条件；wrapping 操作必须显式建模为数学结果与机器结果之间的模关系。缺少 width/signedness/mode 时返回 `unsupported`。

### 4.3 `Variant` / `ErrorUnion`

使用编译器判别值、分支 refinement 与 early-return 路径。读取 payload 前必须证明当前变体匹配；错误传播、`errdefer`/cleanup 与零值 payload 都在路径条件中保留。缺失判别或 guard 时不得默认成功分支。

### 4.4 `Owned` / Contracts / Calls

`@requires`、`@ensures`、`@invariant` 与跨包 `.bmeta` summary 进入 premises；move/close/double-close/early-return cleanup 各自形成独立 obligation。缺失 alias/ownership/cleanup 模型时只报告受影响 obligation 的 `unsupported`，不污染其他 VC。

---

## 5. 双后端

### 5.1 直接 Z3 SMT-LIB2（本地可执行基线）

当前 profile 为 `QF_LIA`。prelude 固定：

```smt2
(set-option :print-success false)
(set-option :produce-models true)
(set-option :produce-unsat-cores true)
(set-logic QF_LIA)
```

`rfc12_in_bounds` 与 `rfc12_in_slice` 的 SMT 定义与 Why3 完全一致。每个 premise 使用 named assertion。

**两阶段检查**：

1. 检查 `A`：`unsat` → `infeasible`；`unknown`/`error` → 原样失败。
2. 仅当 `A` 可行，检查 `A ∧ ¬G`：
   - `unsat` → `program: proved` / `trace: no_witness_within_bound`；
   - `sat` → `program: countermodel` / `trace: witness`；
   - `unknown` → `unknown`。

只在观察到 `sat` 后请求 model，只在观察到 `unsat` 后请求 core。要同时检查 stdout、stderr、进程退出码与 timeout；任一 `(error ...)` 都使结果变成 `error`，即使同一次输出中还出现了 `sat`/`unsat`。

默认命令：

```bash
$RFC12_Z3 -smt2 -in
```

不得 `import z3`。

### 5.2 Why3 `.mlw`（CI 等价性门禁）

同一 `VCV1` 生成自包含 Why3 goal：

```why3
theory Rfc12Program
  use int.Int
  use keel_prelude.Rfc12Bounds

  goal vc_0: forall i len: int. 0 <= i -> i < len -> Rfc12Bounds.in_bounds i len
end
```

- `program` scope 证明 `A ⇒ G`；
- `trace` scope 的 `no_witness_within_bound` 同样表示 bound/profile 内无 `A ∧ ¬G`；
- 预置库中 `Rfc12Bounds` 使用 `predicate` 定义，不引入公理；
- 每个 VC 独立绑定 symbol，避免跨 VC 命名污染。

本地未安装 Why3 时只关闭 Why3 子门禁，不得伪造 `.mlw` 通过。CI 必须固定 Why3 1.x 与 driver 版本，执行 parse/type-check，并对正例运行配置好的 prover。Why3 driver 版本进入 cache identity。

---

## 6. 轨迹归一化与预测性并发猎虫

### 6.1 真实 producer 归一化

`trace_ingest` 支持：

1. `keel-obsd` causal-slice JSONL；
2. `rt_obs_stub` Flight Recorder `KOBS` capture；
3. 结构化 `std.obs.Logger` JSONL。

归一化必须：

- 保留 `producer` / `producer_version` / `build_id`；
- 对同一 task 按 capture 顺序建立非负 `seq`；
- 使用 `resource:identifier@generation` 等生命周期限定对象；
- 只把有 producer 证据的匹配关系写成 `peer`；
- 对截断、ring 丢失、缺失 peer 设置 `complete=false` 或使相关 claim 变为 `unknown`/inconclusive。

时间戳排列变化不得改变仅依赖 task-local order、spawn 与 `peer` 的结论。

### 6.2 Bounded trace 检查

`trace` scope 的 `bound` 必须明确，例如：

```json
{"kind": "schedule", "max_steps": 64, "max_schedules": 16, "timeout_ms": 2000}
```

允许的并发结论：

- **lock-order cycle candidate**：观察到嵌套锁序冲突，但尚未证明可达阻塞状态；
- **deadlock witness**：在声明的 progress/mutual-exclusion 模型下存在可达阻塞状态；
- **data-race candidate**：存在冲突访问且缺少 ordering；
- **witness**：在 bound 内给出完整因果切片与调度；超出 bound 只能是 `no_witness_within_bound`；
- **inconclusive**：capture 不完整、peer 缺失、生命周期不匹配或模型缺事实 → `unknown`/`unsupported`。

单条正常轨迹只能“提名”并发风险；不得把“发生过一次未阻塞”当成普遍安全性证明，也不得用全局 wall-clock 全序消除合法交错。

---

## 7. 内容寻址 sound proof cache

### 7.1 Cache identity

至少哈希以下内容：

1. 规范化、已类型检查的 premises 与 goal；
2. scope 与显式 bounds；
3. compiler semantic profile；
4. 传递 contract/proof dependencies；
5. prelude digest 与 emitter digest；
6. solver binary、版本、完整 options 与 effective `timeout_seconds`；
7. 存在 Why3 时的 driver identity；
8. `origin.input_digest`；
9. `scope="trace"` 时的 `build_id` 与 `complete`；
10. 每个 proved dependency 的 artifact/digest。

缓存键**不包含**纯源位置变化：文件路径、行号、列号、span 与 premise source ref 可在语义 obligation 不变时移动。VC ID 可重新绑定；premise ID 若变化则属于不同语义输入。

### 7.2 发布与读取

- 发布前验证 `VCV1`、`ResultV1`、`ProofArtifactV1`、语义 cache key 与 `payload_digest`；
- 只允许有效结论进入缓存；
- 在目标目录创建临时文件，写入后 `flush + fsync`，再 `os.replace` 原子发布；
- 查找只读取最终 artifact；中断产生的 `.tmp` 文件不得参与命中；
- 查找必须先确认 `artifact["cache_key"] == expected_key`，再重绑 VC ID/source；放在错误 key 路径下的自洽 artifact 仍是 miss；
- 损坏、篡改、payload digest 不匹配、无效 UTF-8、key 不匹配或 schema 失败的 artifact 一律视为 miss；
- 命中时重新生成 `source_map`，保留语义 ref 到当前源位置的映射。

### 7.3 不可缓存集合

以下结果永远不是 proof hit：

- `unknown`；
- `unsupported`；
- timeout；
- `error`；
- `origin.complete=false` 的 trace 结论；
- 任何带 SMT `(error ...)`、工具失败或 contradictory output 的“成功”结果。

### 7.4 最小化 provenance

对于 unsat：

- Z3 unsat core 默认只是 **sufficient subset**；
- 只有执行逐 assertion 删除检查后，才能标记 `deletion_check`；
- 只有删除检查通过后才能声明 `minimal=true`。
- `assertions` / `premise_ids` / `includes_negated_goal` / `deletion_checks` 必须作为同一个 Track C 兼容对象保存，artifact 构造不得丢弃删除检查 provenance。

对于 counterexample/witness：

- 记录 causal replay 状态（`passed` / `failed` / `budget_exhausted` / `not_attempted`）；
- 记录 shrink budget、实际 attempts、原始与收缩后的 causal event IDs；
- replay 失败不得被标记为已确认程序缺陷。

---

## 8. 失败关闭的批处理

单 VC CLI 退出码：

| 条件 | exit |
| :--- | :--- |
| `proved` / `no_witness_within_bound` | `0` |
| `countermodel` / `witness` | `1` |
| `infeasible` / `unsupported` / invalid input / schema error | `2` |
| `unknown` / SMT error / tool failure / backend disagreement | `3` |

批处理优先级不是普通数值最大值，而是：

```text
1 (countermodel/witness) > 2 (invalid/schema_error) > 3 (unknown) > 0 (proved)
```

因此 `witness + infeasible` 的 batch exit 是 `1`，不是 `2`；包含一个有效
countermodel 与一个 invalid record 的 batch 同样返回 `1`，同时保留 invalid
record 的失败详情。只有在没有任何 countermodel/witness 时，invalid/schema
error 才高于 `unknown`；普通数值大小不代表优先级。

批处理必须：

- 拒绝空结果集合；
- 拒绝重复 VC ID；
- 校验每条 `ResultV1`；
- 检测 SMT error evidence；
- 支持 expected VC ID 集合与 per-VC expected status；
- 任何 `unknown` / `unsupported` 都不能被视为成功断言；
- 保留每个 VC 的独立结果。

CI 若要求证明，必须同时断言 `scope=program` 与 `status=proved`；不能只看进程退出码。

---

## 9. CLI 与本地/CI 工作流

### 9.1 单 VC / 批 VC

```bash
RFC12_Z3=/opt/homebrew/bin/z3 python3 -m scripts.obs_hunt.solver_runner \
  --vc path/to/vc.json --out artifacts/
```

支持单 JSON、JSONL、列表文件或目录。每个结果保留 query/transcript/manifest。

### 9.2 Track D 参考 demo

```bash
RFC12_Z3=/opt/homebrew/bin/z3 python3 -m scripts.obs_hunt.run_all_demos
```

独立执行时验证：

- guarded slice → `proved`；
- weakened upper bound → `countermodel` 且模型中 `i = len`；
- ordered trace → `no_witness_within_bound`；
- reordered trace → `witness`；
- empty VC 集合、实际 Z3 `unknown`、SMT parse error 均被拒绝。

最终合入 Track A/B/C 后，同一命令还会：

- 通过 `trace_ingest` 归一化并校验三类真实 producer fixture；
- 通过 `kir_vc.invoke_compiler` 获取 live compiler analysis，保留并校验 lowering 产生的完整 VC 集合（不得只筛选 guarded/weak pair）；
- 直接 Z3 求解 compiler-derived guarded/weakened slice pair，要求分别为 `proved` / `countermodel`，且反例模型满足 premises、违反 goal、落在缺失上界的 boundary；
- 通过 `vc_backends` 对完整 lowered VC 集合连跑两遍，要求每个 VC 的 verdict 确定性一致、排除 `unknown`/`unsupported`/`error`，并为每个 VC 发射 Why3 goal；
- 通过 `solver_runner` CLI 按 Track C backend 的完整 verdict map 复算同一集合，逐 VC 校验状态与退出码。

### 9.3 本地与 CI 分工

**本地 Z3 基线**：

```bash
RFC12_Z3=/opt/homebrew/bin/z3 \
python3 -m unittest discover -s tests/obs_hunt -p 'test_proof_artifacts.py'
RFC12_Z3=/opt/homebrew/bin/z3 \
python3 -m scripts.obs_hunt.run_all_demos
```

**CI Why3 门禁**：

1. 固定 Why3 1.x、prover 与 driver；
2. 解析/类型检查所有 `.mlw`；
3. 对正例运行配置 driver；
4. 保留 solver/driver 版本到 result evidence 与 cache identity；
5. 与直接 Z3 verdict 分歧时失败，不得降级成 `unknown` 后放行。

---

## 10. 测试与验收

Track D 的冻结门禁覆盖：

- schema 结构、表达式排序、重复 symbol/premise ID、未知操作符；
- cache hit 与源位置重映射；
- semantic/profile/prelude/emitter/dependency/solver-version 失效；
- solver options/effective timeout、Why3 driver、capture input digest 与 trace build/completeness 失效；
- 错误 key 路径、payload digest 篡改、空/矛盾 proved evidence、中断写、损坏 artifact、invalid UTF-8 与 stray temp file；
- `unknown` / `unsupported` / timeout / error 不入缓存；
- proved premise 的 program-scope/exact typed goal/applicable assumptions 校验；
- Track C 兼容 unsat-core 对象、deletion-check vs sufficient-subset、replay shrink budget；
- batch 顺序 `1 > 2 > 3 > 0`；
- 空 VC、SMT error、`unknown`、缺失/多余 expected VC；
- 真实 `/opt/homebrew/bin/z3` 正负控制、完整 live compiler-derived VC 集合的确定性复算、guarded/weak boundary pair 与 demo PASS。

验收命令：

```bash
RFC12_Z3=/opt/homebrew/bin/z3 \
python3 -m unittest discover -s tests/obs_hunt -p 'test_proof_artifacts.py'

RFC12_Z3=/opt/homebrew/bin/z3 \
python3 -m scripts.obs_hunt.run_all_demos
```

两次执行都必须 100% PASS，且工作树在提交后 `dirty_files=0`。

---

## 11. 非目标与残余风险

1. 不把直接 Z3 `unsat` 宣称为经过独立 proof certificate 检查的数学证明。
2. 不把 trace 的 bounded no-witness 宣称为全程序安全。
3. 不在缺少位宽、别名、变体、生命周期或同步证据时猜测语义。
4. 不把 Why3 或 Z3 绑定进日常 `keelc build/check` 热路径。
5. 不在生产进程内运行归纳或 SMT；观测只在进程外低优反刍。
6. 不把全局时间戳、裸 handle ID 或单个正常样本当作并发结论的充分证据。

当 producer 缺失事实时，正确输出是**精确指出缺失字段与受影响 obligation**，而不是降级成看似成功的 `proved`。
