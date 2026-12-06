# TRV-R14 独立复验与分项能力采用 ADR（KOV-856）

- **基线 SHA**：`main @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`
- **硬门槛复验**：10 类证据攻击套件 **零误接受（0/10）**；普通 `build` / `check` 保持零外部 solver/LLM 依赖；所有证据按声明等级（`smt_verdict` / `checkable_certificate` / `bounded_oracle` / `lean_source_generated`）严格分列。

## 分项能力四态裁决与产品交接（Backlog，不自动 Ready 或排期）

| 能力项 | 来源工单 | 裁决 | 证据等级 | 承接项目 / 任务 | 适用范围与剩余 TCB |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 类型化契约前端 AST | `KOV-845` | **Adopt** | `checkable_certificate` | `P-KOV-90` (`FV-F1/F2`) | 最小 Bool/Int/`MathInt`/纯 predicate 子集，带完整 `SourceSpan` |
| 真实源码自动降低与 Z3 VC | `KOV-846/850` | **Adopt** | `smt_verdict` | `P-KOV-90` (`FV-F5`) / `P-KOV-91` | 标量/枚举/分支受支持子集；未建模构造显式 `unsupported` |
| 独立 Proof Checker + 原子 CAS | `KOV-848` | **Adopt** | `checkable_certificate` | `P-KOV-90` (`FV-F7`) | 10 类攻击零误接受；失败/`unknown` 绝不入缓存 |
| 所有权分析结果证书 + 小检查器 | `KOV-857` | **Adopt** | `checkable_certificate` | `P-KOV-91` (`CPA-C3/C4`) | 受支持 CFG 边 transfer + join + 循环不动点核验 |
| 小核心 `vcgen_sound` + 独立差分 | `KOV-858` | **Adopt** | `smt_verdict` | `P-KOV-90` (`FV-F5`) | 混合模式：规则可靠性证明 + 独立 oracle 防同源共错；解析器留在 TCB |
| Lean 4 Scaffold 与 LLM Agent 路由 | `KOV-847/849/855` | **Inconclusive** | `lean_source_generated` | `P-KOV-89` 后续实测 | 确定性 `scaffold-only` 与有界路由已闭环；真实 Lean 4 内核重检与付费 LLM B/C 消融待宿主与预算批准 |
| 无栈协程/并发全局证明 | `KOV-854` | **Unsupported** | `bounded_oracle` | 非阻塞远期研究 | 仅深度 8 有界 BFS 可行性，不升级为全局安全/活性定理 |
