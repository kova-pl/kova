# C12：静态仿射区间 Z3 消检、Lean 4 v2 桥接与分模态零开销内存止损合同（KOV-1155 / KOV-109 / KOV-324 v2）

- **实验分支**：`exp/r12-static-interval-and-lean4-v2` @ `62cdc74892a19a28f7dce46814aaf8ac0284f9a4`
- **隔离缓存**：`.keel-cache/exp-r12-static-interval-lean4-v2`
- **正式裁决**：
  1. **有界静态仿射区间证明（`KOV-1155` / `KOV-1158` / `KOV-1255`）**：仅对无量词线性整数/仿射步长区间（`QF_LIA`：`[base + i*stride, base + i*stride + width)` 且 `width <= stride`）在 Z3 证明 `UNSAT` 后消去运行期区间检查；非线性/间接索引 `perm[i]` 或 `Unknown` 一律按 fail-closed 报 **`E0996`** 并携带 Z3 反例与回退 `C5` `partition_mut` 的 `D3` 修复提示。
  2. **TypedHIR 事实表 v2 形式化定理模块（`KovarNextWaveV2.lean`）**：覆盖 `Unknown` 禁消检、`TaskScope` 双重静默条件、`ExternalBufferCapsule` 二次释放幂等以及仿射步长两两不交四条定理（零 `sorry`、零自定义公理）。
  3. **分模态零每对象头开销泄漏归因与在线熔断（`KOV-109` / `KOV-1149`–`1152`）**：Release 模式 `0` 对象头字节开销，按 `Arena` 未重置世代、`EntityStore` 悬挂租约世代、`SharedBuffer/Block` 子系统 `Budget` 水位分模态触发 `ModalityLeakQuarantined` 在线止损；`@bounded_memory` 模块中无 `WeakId` 且无 `Budget` 上限的强引用环直接报 **`E0997`**。
