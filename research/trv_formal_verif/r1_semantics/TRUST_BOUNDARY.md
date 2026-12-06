# TRV-R1 独立语义合同与可信边界（KOV-843）

## 1. 语义分层

1. **数学整数 vs 机器整数**：`MathInt`（无界 $\mathbb{Z}$）与 `MachineInt(bits, signed, overflow)` 严格分离；溢出行径显式区分为 `checked_error`、`checked_trap`、`wrapping`、`saturating`，**禁止**用 LLVM UB/poison 替代 Kovar 显式错误与陷阱语义。
2. **短路与出口**：`&&` / `||` 短路抑制右侧副作用与陷阱；函数出口统一记录 `RETURN / ERROR / TRAP / CANCEL / DIVERGE` 及清理轨迹 `cleanup_trace`。
3. **精确性 vs 保守安全性**：判定器（如 `hir_ref_subtype`、`hir_modal_outlives`）采用 **双向精确规格（`exact_biconditional`）**，从定义上拦截恒 `false` 退化实现。
4. **前提责任表**：每条 `requires` 明确归属 `caller`、`constructor` 或 `mutator`；输入域为空单列为 `infeasible`，绝不与合法不可达分支混算。

## 2. 证据等级与 TCB 分离

| 证据等级 | 含义 | 是否可标为小内核证明 |
| :--- | :--- | :--- |
| `kernel_checked` | 经独立固定版本内核重检（公理白名单受控） | 是 |
| `checkable_certificate` | 独立小型确定性检查器核验的证书 | 仅限证书模型边界内 |
| `smt_verdict` | Z3/SMT 求解结果或 unsat core | **否** |
| `bounded_oracle` | 有限域穷举或参考解释器对拍 | **否** |
| `lean_source_generated` | 已生成确定性 Lean 源码但尚未在 Lean 内核运行 | **否** |
| `unsupported` | 超出当前建模能力 | **否** |

- **三段结论分离**：模型内命题、源码到模型提取（`source_to_model` TCB）、后续代码生成语义保持（`codegen_preservation` TCB）分栏登记；`source_sha256` 只绑定身份，不证明提取正确。
