# ADR-MVS-E07：标记数量与语义推理复杂度 2×2 受控消融实验（Codex CLI 真实模型实测）

- **关联工单**：`KOV-1165` (`[MVS-E07] 研究｜受控消融：标记数量与语义推理复杂度分离`)
- **所属项目**：`P-KOV-130` (`Kova MVS Research — Agent Engineering Evaluation`)
- **评测 Harness**：`codex-cli 0.174.0` (`wire_api = "responses"`, `https://s2a.jihuayu.site/v1`)
- **真实参测模型**：
  1. `group/gpt-6-luna`（`GPT-6-Luna`，`reasoning_output_tokens = 0` 的快速直出模型）
  2. `auto/deepseek-v4.1-flash`（`Deepseek-V4.1-Flash`，开启 `max` 深度思维链推理的模型）
- **研究结论状态**：`Adopt`

## 1. 真实 Codex CLI 2×2 实验结果汇总

在 4 项代表性任务（`T1_HTTP_CONTENT_LENGTH`、`T2_LRU_PROMOTE_EVICT`、`T3_IR_CONST_FOLD`、`T4_DISJOINT_SLICE_DELTA`）× 4 个实验组 × 2 个模型（共 32 条真实 Codex 执行轨迹，含最多 2 轮编译/Oracle 诊断反馈修复）上的实测数据如下：

| 模型 | 实验分组 | 首次通过率 | 最终通过率 | 平均修复轮次 | 平均输出 Tokens | 平均推理 Tokens (`reasoning_output_tokens`) | 平均耗时 | 必需上下文跨度 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`group/gpt-6-luna`** | **Group A** (少标记 × 低推理) | **`100.0%`** (4/4) | `100.0%` | `0.00` 轮 | `146.5` | `0.0` | `8.08s` | `1` 模块 |
| **`group/gpt-6-luna`** | **Group B** (少标记 × 高非局部推理) | **`50.0%`** (2/4) | `50.0%` | `1.50` 轮 | `309.3` | `0.0` | `15.00s` | `2` 模块 |
| **`group/gpt-6-luna`** | **Group C** (多机械标记 × 低推理) | **`100.0%`** (4/4) | **`100.0%`** | **`0.00` 轮** | `184.5` | `0.0` | `9.42s` | `1` 模块 |
| **`group/gpt-6-luna`** | **Group D** (多标记 × 高非局部推理) | **`0.0%`** (0/4) | `0.0%` | `3.00` 轮 | `534.8` | `0.0` | `25.00s` | `2` 模块 |
| **`auto/deepseek-v4.1-flash`** | **Group A** (少标记 × 低推理) | **`100.0%`** (4/4) | `100.0%` | `0.00` 轮 | `710.0` | `557.3` | `12.60s` | `1` 模块 |
| **`auto/deepseek-v4.1-flash`** | **Group B** (少标记 × 高非局部推理) | **`100.0%`** (4/4) | `100.0%` | `0.00` 轮 | `1267.0` | **`1097.0`** | `20.45s` | `2` 模块 |
| **`auto/deepseek-v4.1-flash`** | **Group C** (多机械标记 × 低推理) | **`100.0%`** (4/4) | **`100.0%`** | **`0.00` 轮** | `760.5` | **`551.0`** | `12.56s` | `1` 模块 |
| **`auto/deepseek-v4.1-flash`** | **Group D** (多标记 × 高非局部推理) | **`100.0%`** (4/4) | `100.0%` | `0.00` 轮 | `1037.3` | `844.3` | `15.78s` | `2` 模块 |

## 2. 核心发现：两类模型以不同方式共同印证了你的假设

1. **在直出/快速模型（`group/gpt-6-luna`）上表现为「正确率断崖」**：
   - **Group C（多机械标记 + 低推理）** 首次通过率为 **`100.0%`**（与 Group A 完全一致，`0` 修复轮次）；虽然多了 6–8 行机械标记（`@nosuspend`、`@no_recursion`、`@deterministic`、`@mode(...)`），但每行输出仅增加 `38` 个 token（`184.5` vs `146.5`），对成功率产生 **零损耗**。
   - **Group B（少标记 + 高非局部跨函数推理）** 首次通过率跌至 **`50.0%`**（在 `T2_LRU_PROMOTE_EVICT` 和 `T4_DISJOINT_SLICE_DELTA` 上因被调函数 `helper_evict_window` / `helper_range_accumulate` 的原地突变与重叠写入陷阱连续 3 轮修复失败），输出 Token 翻倍至 `309.3`；
   - **Group D（多标记 + 高非局部契约推理）** 首次通过率更是直接跌至 **`0.0%`**（4 个任务在 3 轮内全部卡死在 `ContractError E0301` 跨模块区域树与位掩码合取条件上）。
2. **在长思维链推理模型（`auto/deepseek-v4.1-flash`）上表现为「隐性推理 Token 税翻倍」**：
   - 凭借长思维链（`reasoning_output_tokens`），`auto/deepseek-v4.1-flash` 在四组均达到了 `100%` 首次通过；
   - 但看思维链成本：**Group C（多机械标记）** 的平均推理 Token 仅为 **`551.0` tokens**（与 Group A 的 `557.3` tokens 几乎完全相同，耗时 `12.56s`）；而 **Group B（少标记但需阅读被调函数推断隐式副作用）** 的平均推理 Token 暴涨至 **`1097.0` tokens**（耗时 `20.45s`，是 Group C 的 **`1.99` 倍**）。
