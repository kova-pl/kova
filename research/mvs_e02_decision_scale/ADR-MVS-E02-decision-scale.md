# ADR-MVS-E02：语义决策复杂度四级量表（A/B/C/D）与双模型 Codex CLI 真实盲标

- **关联工单**：`KOV-1160` (`[MVS-E02] 研究｜建立语义决策复杂度量表与决策依赖图`)
- **所属项目**：`P-KOV-130` (`Kova MVS Research — Agent Engineering Evaluation`)
- **评测 Harness**：`codex-cli 0.174.0` (`wire_api = "responses"`, `https://s2a.jihuayu.site/v1`)
- **真实盲标模型**：
  - Rater 1：`auto/deepseek-v4.1-flash`（Thread ID `01a24ff8-fe2a-7690-aded-f030624aef33`，耗时 `104.389s`，`input_tokens=11496, output_tokens=8301, reasoning_output_tokens=7940`）
  - Rater 2：`group/gpt-6-luna`（Thread ID `01a24ff8-fe2b-7d23-9ae0-dc8b4cdbac0e`，耗时 `10.012s`，`input_tokens=12480, output_tokens=293`）
- **研究结论状态**：`Adopt`

## 1. 真实双模型盲标一致性结果

对 6 类负载（HTTP、LRU、IR、ECS、AsyncIO、UIState）共 24 个代码决策切片（`S01`–`S24`）分别使用 `auto/deepseek-v4.1-flash` 与 `group/gpt-6-luna` 独立盲标：
1. **A/B/C/D 主等级一致率**：**`100.00%`**（`24/24` 完全一致，Cohen's $\kappa = 1.0000$），分布为 `A=7, B=4, C=7, D=6`；
2. **四级上下文跨度（`context_span` 0/1/2/3）一致率**：**`83.33%`**（`20/24` 完全一致，Cohen's $\kappa = 0.7412$）；
3. **4 项真实跨度边界分歧（Uncertainty Items）**：
   - `S09`（`evict_lru_tail`）、`S13`（`fold_i64_add`）、`S24`（`email_contains_at_sign`）：两模型均标为 `D`（业务规则），但 `auto/deepseek-v4.1-flash` 因调用了同模块辅助函数标为 `span=2`（`same_module`），而 `group/gpt-6-luna` 认为业务规则在当前函数体即可判定，标为 `span=1`（`single_function`）；
   - `S22`（`CoWBuffer` 隐式写时复制）：两模型均标为 `C`（非局部推理），`auto/deepseek-v4.1-flash` 标 `span=2`（同模块引用追踪），`group/gpt-6-luna` 标 `span=3`（跨模块调用链观察者追踪）。
