# TRV-R0 支持矩阵与工具链基线（KOV-842）

## 1. 仓库与提交基线

- **仓库**：`jihuayu/keel`
- **当前 `main` SHA**：`8bea5cd6179acd7510cce291e7e3dad055606f1b`（与 TRV-00 登记一致）
- **历史验证 PoC SHA**：`e78f88f0c54b895bae99b7d943f56e5ee5b7a4e2`（含 `scripts/obs_hunt/{kir_vc.py,vc_backends.py,proof_artifacts.py}`；**当前 `main` 不包含 `scripts/obs_hunt/`**，绝不把历史分支能力当成当前主线已集成）
- **隔离开发泳道**：`lane/trv-formal-verif`（基于 `main` 创建，写集严格隔离在 `research/trv_formal_verif/**` 与 `tests/test_trv_*.py`）

## 2. 宿主工具链实测状态

| 工具 | 状态 | 说明 |
| :--- | :--- | :--- |
| `python3` | 可用 (`3.11.2`) | 用于确定性提取、AST/IR/VC 原型与测试 |
| `z3` / `z3py` | 可用 (`5.4.1`) | 用于确定性 SMT 求解与反例生成（记录为 `smt_verdict`，不冒充小内核证明） |
| `lean` / `lake` | **当前沙箱缺失** | R5 可生成确定性 Lean 4 源码与 scaffold，明确标记 `lean_source_generated`，待具备 Lean 4 工具链的宿主执行独立 kernel replay |
| `why3` / `cvc5` / `alive-tv` | **当前沙箱缺失** | 如实登记，不伪造对应后端跑分 |

## 3. 能力支持矩阵（逐项一手源码证据）

| 能力项 | `main` 现状 | 一手证据 | 边界说明 |
| :--- | :--- | :--- | :--- |
| 注释契约前端 (`kir_vc.py`) | 仅历史 SHA | `e78f88f:scripts/obs_hunt/kir_vc.py` | 仅受限 Bool/Int、简单标量 while；缺字段/下标/old/量词/spec 函数 |
| SMT 后端 (`vc_backends.py`) | 仅历史 SHA | `e78f88f:scripts/obs_hunt/vc_backends.py` | 仅 QF_LIA；Why3 抽象 `val` 与 SMT unsat core 不可当作实际实现的内核证明 |
| 证明产物/CAS (`proof_artifacts.py`) | 仅历史 SHA | `e78f88f:scripts/obs_hunt/proof_artifacts.py` | 保留来源/scope/依赖/失败态不缓存设计，供 R6 复用 |
| `struct @invariant` | 运行期 `validate()` | `stage1/annotation_recipes.keel:246-256` | 生成普通运行期检查 `__keel_invariant_check`，不等价于静态对象不变量或循环归纳不变量 |
| `.bmeta` 证明摘要 | 缺失 | `stage1/annotation_recipes.keel` | 已有注解元数据，尚缺 typed logic AST 与可信证明凭据 |
| 真实编译器验证目标 | `main` 存在 | `stage1/hir_modal.keel:124,129,388`、`stage1/hir_cfg.keel:207,246` | `hir_ref_subtype`、`hir_adapt_ref`、`hir_modal_outlives`、`hir_cfg_unwind`、`hir_cfg_leave` |

## 4. 三项目职责边界

- **P-KOV-89（本研究）**：隔离 PoC、独立语料/oracle、scaffold/checker 研究与分项能力 ADR（不改生产代码）。
- **P-KOV-90**：语言契约与验证编译生产基础（承接 P-KOV-89 通过的能力裁决）。
- **P-KOV-91**：权限、区域森林、抽象分析、清理轨迹定理与事实消费。
