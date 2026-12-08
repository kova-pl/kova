# 正式语言合同 C2：可组合内存模态、`Block -> SharedBuffer` 与层级预算契约（v1.0）

- **合同编号**：`kova.contract.composable-mem-modalities.v1`
- **关联专题与工单**：PSC 02 `T5` · `P-KOV-128`（`KOV-1146`–`1148`）+ `P-KOV-144`（`KOV-1250`, `KOV-1252`）
- **裁决状态**：**Adopt（保持 `MemManager` 密封 TCB，框架在受封 Provider 之上组合，编译器统一核验 A1–A5 公理；64 组三维组合筛出 25 Adopt / 19 Conditional / 20 Reject）**

## 1. 密封 TCB 与五条共享公理（A1–A5）

- **A1 来源可信与非伪造（`E0940`）**：`MemManager` 保持密封，禁止从整数伪造裸地址；`UnknownConservative` 一律拒绝。
- **A2 可变独占与共享互斥（`E0941`）**：`SharedRefBlock` 严禁签发 `OwnedUnique` 或 `ExclusiveMut`；同岛 `IslandScoped` 绝不隐含 `noalias`。
- **A3 前缀初始化与单调不可逆冻结（`E0941`）**：`BufferBuilder[T] -> Block[T] -> SharedBuffer[T]` 仅对 `[0, initialized_prefix_len)` 暴露读取与析构；冻结后不可逆（除非 `ref_count == 1` 唯一消费重建）。
- **A4 保活严格支配访问期（`E0942`）**：`active_leases > 0` 或借用存活时禁止释放、回收槽位或重置 `Arena`。
- **A5 单一精确析构归属（`E0944`）**：`ArenaBulk` / `LocalGcRealm` 禁止混绑单对象 `UniqueOwner` 独立释放。

## 2. 层级预算 `BudgetNode` 与 `AllocationGroupId` 去重（KOV-1252）

- `reserve(bytes) -> Result[Reservation, BudgetErr]` 沿父链原子预扣；未提交退栈由 `Drop` 100% 退回；`SharedBuffer` 跨子域/跨任务共享按 `AllocationGroupId` 在最近公共祖先只计 `1x` 物理字节。
