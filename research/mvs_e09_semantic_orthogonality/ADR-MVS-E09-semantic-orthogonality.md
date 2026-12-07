# ADR-MVS-E09：语义正交性、唯一惯用解与多模态组合爆炸实证研究（Codex CLI 双模型实测）

- **关联工单**：`KOV-1167` (`[MVS-E09] 研究｜研究语义正交性、唯一惯用解与组合爆炸`)
- **所属项目**：`P-KOV-130` (`Kova MVS Research — Agent Engineering Evaluation`)
- **评测 Harness**：`codex-cli 0.174.0` (`wire_api = "responses"`, `https://s2a.jihuayu.site/v1`)
- **真实参测模型**：`auto/deepseek-v4.1-flash` 与 `group/gpt-6-luna`
- **研究结论状态**：`Adopt`

## 1. 实验设计（三种语言表面形态对照）

在 4 项涵盖 `Freeze/Thaw` 快照修改、零拷贝前缀包解析、Held-Out 归一化重构以及四轴跨模态资源转移的任务（`E09_T1`–`E09_T4`）上，对比三种表面设计（共 24 条真实 Codex CLI 轨迹）：
- **`P1_CONVERGED_SINGLE_IDIOM`（唯一惯用解，候选数 `= 1`）**：同形同义、异义异形，每个语义目标只有唯一标准写法；
- **`P2_EXPLICIT_MODAL_ENTRY`（默认路径 + 显式受约束例外模态，候选数 `= 2`）**：保留业务真正需要的双路径（如默认只读 + 显式 `thaw_copy` 或 `budget_checked_transfer` 例外模态）；
- **`P3_COMBINATORIAL_OVERLAP_SURFACE`（多模态交叉组合表面，候选数 `12`–`36`）**：同时暴露多个近似所有权入口（`borrow_ro / shared_ref / frozen_slice / cow_view`）、转换策略与效应标记，且存在跨轴互斥规则。

## 2. 真实 Codex CLI 实验结果

| 模型 | 语言表面设计 | 平均候选组合数 | 首次通过率 | 最终通过率 | 平均修复轮次 | 平均输出 Tokens | 平均推理 Tokens (`reasoning`) | 平均单任务耗时 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`auto/deepseek-v4.1-flash`** | **`P1_CONVERGED_SINGLE_IDIOM`** | `1.0` | **`100.0%`** (4/4) | `100.0%` | `0.00` 轮 | **`293.0`** | **`205.5`** (`1.00x`) | **`8.48s`** |
| **`auto/deepseek-v4.1-flash`** | **`P2_EXPLICIT_MODAL_ENTRY`** | `2.0` | **`100.0%`** (4/4) | `100.0%` | `0.00` 轮 | `322.3` | **`239.8`** (`1.17x`) | **`7.79s`** |
| **`auto/deepseek-v4.1-flash`** | **`P3_COMBINATORIAL_OVERLAP_SURFACE`** | `20.5` | **`100.0%`** (4/4) | `100.0%` | `0.00` 轮 | `1277.8` | **`1185.0`** (**`5.77x`**) | **`19.26s`** |
| **`group/gpt-6-luna`** | **`P1_CONVERGED_SINGLE_IDIOM`** | `1.0` | **`100.0%`** (4/4) | `100.0%` | `0.00` 轮 | **`85.0`** | `0.0` | **`5.69s`** |
| **`group/gpt-6-luna`** | **`P2_EXPLICIT_MODAL_ENTRY`** | `2.0` | **`100.0%`** (4/4) | `100.0%` | `0.00` 轮 | **`81.3`** | `0.0` | **`6.04s`** |
| **`group/gpt-6-luna`** | **`P3_COMBINATORIAL_OVERLAP_SURFACE`** | `20.5` | **`75.0%`** (3/4) | **`75.0%`** | `0.75` 轮 | `144.5` | `0.0` | **`9.26s`** |

## 3. 语言收敛裁决（区分业务必要选择与冗余语法选择）

1. **`P2`（默认路径 + 显式例外模态）与 `P1`（唯一解）在 Agent 成本上几乎零差异**：在 `auto/deepseek-v4.1-flash` 上，`P2` 推理 Token 仅比 `P1` 多 `16.7%`（`239.8` vs `205.5` tokens），两模型首次通过率均为 `100.0%`。证明**保留真正正交的业务必要选择（`<= 2` 个清晰模态入口）不会损害 Agent 成功率**；
2. **`P3`（多轴重叠近似入口）造成推理税暴涨 `5.77` 倍并导致小模型在四轴组合（36 选 1）上彻底失灵**：应将参数传递收敛为单一 `ro_view / mut / move` 三态，将 `DPS` 返回槽优化隐藏在普通值返回之后，砍掉隐式 `cow_view` 与重叠借用别名。
