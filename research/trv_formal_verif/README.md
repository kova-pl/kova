# Kovar 形式化验证研究（TRV-00 / TRV-01 隔离 PoC）

本目录是 `lane/trv-formal-verif` 独立泳道上的隔离研究原型，严格对应 Linear 文档 **TRV-00**、**TRV-01** 与工单 `KOV-842` – `KOV-858`。

## 严格隔离边界

- **零生产侵入**：不修改 `stage1/`、`src/`、`std/`、`rt/` 或 `CMakeLists.txt`，普通 `build` / `check` 零外部 solver/LLM 依赖。
- **诚实可信边界**：区分 `smt_verdict`、`checkable_certificate`、`kernel_checked`、`bounded_oracle` 与 `unsupported`；模型内命题、源码提取与后续代码生成分别登记。
- **研究 `Done` ≠ 生产采用**：所有结论按能力独立给出 `Adopt / NoGo / Inconclusive / Unsupported`。

## 目录结构（Stacked PR 演进）

- `r0_baseline/`（`KOV-842`）：基线采集、历史 `e78f88f` 与当前 `main` 支持矩阵、三项目边界与预登记预算。
- `r1_semantics/`（`KOV-843`）：独立操作语义、冻结定理、前提责任与 TCB 边界。
- `r2_corpus/`（`KOV-844`）：冻结语料、pilot/holdout 家族划分、五类负例与独立 oracle。
- `r3_contract_ast/`（`KOV-845`）：`@requires` / `@ensures` / `@invariant` / `@decreases` 类型化契约前端 PoC。
- `r4_lowering/`（`KOV-846`）：真实 `stage1/*.keel` 自动提取、Verification IR、VC 生成与 Z3 求解。
- `r5_scaffold/`（`KOV-847`）：确定性 Lean 4 Proof Scaffold 生成、分支分解、归纳模板与 scaffold-only 基线。
- `r6_checker/`（`KOV-848`）：独立 Proof & Counterexample Checker、公理白名单、CAS 凭据与 10 类攻击套件。
