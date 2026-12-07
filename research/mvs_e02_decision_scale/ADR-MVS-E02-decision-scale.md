# ADR-MVS-E02：语义决策复杂度四级量表（A/B/C/D）与决策依赖图 Schema

- **关联工单**：`KOV-1160` (`[MVS-E02] 研究｜建立语义决策复杂度量表与决策依赖图`)
- **所属项目**：`P-KOV-130` (`Kova MVS Research — Agent Engineering Evaluation`)
- **固定基线 SHA**：`124ce21dfb9fdcc7d0691e55cac282e20a47c7eb`
- **研究结论状态**：`Adopt`（作为后续 MVS 实验的统一测量契约，不改变生产编译器语义）

## 1. 背景与问题

在评估 Agent-First 语言特性时，若以代码行数（LOC）或注解标记数量（Token Count）作为核心指标，会混淆两类性质截然不同的负担：
1. **机械可确定标记（Type A）**：如 `@nosuspend`、`@no_alloc`，由局部函数签名唯一决定，可由确定性工具补全或校验；
2. **非局部语义推理（Type C）**：如隐式 CoW 唯一性猜测、跨调用链视图保活证明、多区域生命周期约束传播。

## 2. 实验与双盲标注结果

在 6 类典型负载 × 4 种表达变体（共 24 个决策切片）上应用 `mvs.e02.decision_graph.v1` Schema 进行双独立标注：
- **双盲一致率**：`95.83%`（23/24 切片完全一致，Cohen's $\kappa = 0.9167$）；唯一边界歧义项（`W6_UI_STATE_TRANSACTION__V3_IMPLICIT_COW_OR_VIEW` 的同模块 CoW 逃逸判定）已在 `uncertainty_note` 显式登记。
- **反直觉倒置揭示**：
  - `kova_mvs_explicit_mechanical` 表面上有 `5.0` 个标记，但 `count_C = 0.0`、最大上下文跨度仅为 `1.0`（单函数体）；
  - `implicit_cow_or_unchecked_view` 表面上仅有 `1.0` 个标记，但 `count_C = 2.0`、非局部边数 `2.0`、最大上下文跨度达 `3.0`（跨模块调用链）。

## 3. 决策与后续约束

- 采纳 `decision_graph_schema.json` 的六个未加权原始维度作为 `P-KOV-125` 至 `P-KOV-130` 所有实验的标准度量输出；
- 禁止使用未经校准的单一加权总分或单纯标记数量否决显式机械契约。
