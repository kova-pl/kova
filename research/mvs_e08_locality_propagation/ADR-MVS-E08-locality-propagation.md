# ADR-MVS-E08：局部可决定性与非局部推理传播实证研究（Codex CLI 双模型实测）

- **关联工单**：`KOV-1166` (`[MVS-E08] 研究｜研究局部可决定性与非局部推理传播`)
- **所属项目**：`P-KOV-130` (`Kova MVS Research — Agent Engineering Evaluation`)
- **评测 Harness**：`codex-cli 0.174.0` (`wire_api = "responses"`, `https://s2a.jihuayu.site/v1`)
- **真实参测模型**：`auto/deepseek-v4.1-flash` 与 `group/gpt-6-luna`
- **研究结论状态**：`Adopt`

## 1. 实验设计（三层调用链跨度对照）

在 3 项涵盖切片提取、事务 Arena 批量提交与远程重构扰动的任务上，对比三种局部可决定性水平（共 18 条真实 Codex CLI 轨迹）：
- **`L1_SIGNATURE_SUFFICIENT`（0 跳，`min_context_files = 1`，远程重构爆炸半径 `= 0`）**：函数签名显式声明参数只读/所有权模式与 `@no_mutate` 契约，Agent 仅看签名即可安全调用；
- **`L2_CALLEE_BODY_INSPECTION`（1 跳，`min_context_files = 2`，远程重构爆炸半径 `= 1`）**：签名隐去副作用，Agent 必须阅读直接被调函数实现才能发现原地 `.clear()`、`.append(-1)` 或索引偏移；
- **`L3_CROSS_CHAIN_PROPAGATION`（3 跳，`min_context_files = 4`，远程重构爆炸半径 `= 3`）**：事实散落在 3 个跨模块文件（`parser -> codec -> arena` 或 `router -> bridge -> lease`）中，远端叶子模块常量变更会沿调用链静默传染。

## 2. 真实 Codex CLI 实验结果

| 模型 | 局部性等级 | 必需上下文下限 | 首次通过率 | 最终通过率 | 平均修复轮次 | 平均输出 Tokens | 平均推理 Tokens (`reasoning`) | 平均单任务耗时 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`auto/deepseek-v4.1-flash`** | **`L1_SIGNATURE_SUFFICIENT`** | `1` 文件 (`0` 跳) | **`100.0%`** (3/3) | `100.0%` | `0.00` 轮 | **`233.0`** | **`156.0`** | **`7.95s`** |
| **`auto/deepseek-v4.1-flash`** | **`L2_CALLEE_BODY_INSPECTION`** | `2` 文件 (`1` 跳) | **`100.0%`** (3/3) | `100.0%` | `0.00` 轮 | `736.0` | **`655.0`** (`4.2x`) | `13.35s` |
| **`auto/deepseek-v4.1-flash`** | **`L3_CROSS_CHAIN_PROPAGATION`** | `4` 文件 (`3` 跳) | **`66.7%`** (2/3) | `100.0%` | `0.33` 轮 | `856.3` | **`702.7`** (`4.5x`) | `17.02s` |
| **`group/gpt-6-luna`** | **`L1_SIGNATURE_SUFFICIENT`** | `1` 文件 (`0` 跳) | **`100.0%`** (3/3) | `100.0%` | `0.00` 轮 | **`75.3`** | `0.0` | **`6.27s`** |
| **`group/gpt-6-luna`** | **`L2_CALLEE_BODY_INSPECTION`** | `2` 文件 (`1` 跳) | **`100.0%`** (3/3) | `100.0%` | `0.00` 轮 | `80.3` | `0.0` | `9.42s` |
| **`group/gpt-6-luna`** | **`L3_CROSS_CHAIN_PROPAGATION`** | `4` 文件 (`3` 跳) | **`66.7%`** (2/3) | **`66.7%`** | `1.00` 轮 | `203.3` | `0.0` | `13.49s` |

## 3. 候选语言规则（由类型/签名/契约承担复杂性）

1. **签名完备性原则（`R1_SIGNATURE_COMPLETENESS`）**：跨函数与 `.bmeta` 跨包边界必须由签名完全决定参数是否被修改（`ro_view` vs `mut`）及是否逃逸，消除 `L2` 级「必须翻看被调函数体才能防原地篡改」的推理税（实测可为 DeepSeek 削减 `76.2%` 的思维链推理 Token）；
2. **禁止跨调用链隐式状态耦合（`R2_ZERO_IMPLICIT_VIEW_RETENTION`）**：只读视图禁止在被调链深处挂入全局或外部区域容器，将 3 跳 `L3` 降维为 0 跳 `L1`；
3. **签名不变性早停（`R3_EARLY_CUTOFF_ON_SIGNATURE_INVARIANCE`）**：当远端模块重构内部容器（如 `Vec` 换为 `FrozenSlab`）而签名契约未变时，调用方爆炸半径保持为 `0`。
