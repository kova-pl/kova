# C12：静态仿射区间证明、Lean 4 v2 桥接与分模态零开销泄漏止损正式合同（KOV-1155 / KOV-109 / KOV-324 v2）

- **关联工单**：`KOV-1155`、`KOV-1158`、`KOV-1255`（静态不交区间与分块合并）、`KOV-109`（`RFC-0019` 分模态零开销内存泄漏归因与在线止损）、`KOV-1149`–`KOV-1152`（循环对象图与驱逐边界）、`KOV-324` v2（TypedHIR 事实表形式化证明桥接）
- **固定基线 SHA**：`ad43a1fac8a3c14cd6da97e3c22d12a809aa9e7a`
- **隔离构建命名空间**：`.keel-cache/exp-r12-static-interval-lean4-v2`

## 1. 静态精化区间证明的有界准入（KOV-1155 / KOV-1158 / KOV-1255）

遵循 `PSC 02`「精化类型仅有限研究，Unknown 不授权优化」红线：
- **唯一准入的编译期消检子集**：无量词线性整数/仿射步长区间（`QF_LIA`：`[base + i * stride, base + i * stride + width)` 且 `width <= stride`、`last_end <= total_len`，以及递归二分 `split_at_mut(mid)`）；
- **编译期消检收益**：Z3 `QF_LIA` 证明 `UNSAT` 后，允许并行内核直接消去每次迭代的动态区间重叠检查与边界分支；
- **Fail-Closed 退路（`E0996`）**：凡遇到数据相关间接索引 `perm[i]`、非线性步长或求解超时 `Unknown`，一律报 **`E0996`** 并携带具体重叠/越界反例与 `D3` 修复提示（回退至 `C5` `buffer.partition_mut(k)` 动态受检见证）。

## 2. TypedHIR 事实表 v2 的形式化证明桥接（`KovarNextWaveV2.lean`）

在 `tools/fv_verify/lean4/KovarNextWaveV2.lean` 与 `tools/fv_verify/next_wave_v2_bridge.py` 中形式化了四条跨合同核心健全性定理（零 `sorry`、零自定义公理）：
1. `unknown_fact_never_authorizes_elision`：`TriFact.Unknown` 在任何优化门禁上恒求值为 `false`；
2. `task_scope_cancel_quiescence_sound`：父任务恢复写权限当且仅当 `activeWorkers = 0 ∧ kernelOwnsBuffer = false`；
3. `external_capsule_second_release_is_noop`：`ExternalBufferCapsule` 二次释放恒为幂等空操作，保证 FFI 回调至多一次；
4. `affine_stride_chunks_pairwise_disjoint`：`width <= stride ∧ i < j` 蕴含 `i * stride + width <= j * stride`。

## 3. 分模态零开销内存泄漏归因与在线止损（KOV-109 / KOV-1149–1152）

依托 `C2` 解耦出的四类存储模态，在 Release 模式**不增加任何每对象头部字节（0-byte per-object overhead）**：
- **`Arena`**：监控未重置世代计数（`arena_unreset_epochs >= 8` 触发熔断）；
- **`Pool / EntityStore`**：监控跨周期悬挂租约世代（`pool_stale_lease_epochs >= 16` 触发熔断）；
- **`SharedBuffer / Block`**：直接复用 `Budget` 子系统标签配额水位（触顶返回可恢复 `AllocError.ModalityLeakQuarantined`，单租户止损而不拖垮整进程）；
- **循环对象图静态护栏（`E0997`）**：在 `@bounded_memory` 服务模块中，若类型图存在强所有权闭环且既无 `WeakId` 回边又未绑定 `Budget` 硬上限，编译期直接报 **`E0997`**。
