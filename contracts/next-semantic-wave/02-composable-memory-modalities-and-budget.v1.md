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

## 4. Stage-1 编译器前端语法与表面写法落地（`2b040768`）

1. **作用域挂载与全模态 `.evacuate()`**：`with (mem: mgr) { let x = new T { ... }; mgr.evacuate(dto) }` 在 `stage1/parser.keel` 中从仅支持 `ArenaMgr` 扩展至所有受封 `MemManager`（`QuotaArenaMgr`、`PoolMgr`、`PolicyMgr`、`BudgetArenaMgr`、`GenPool64Mgr`）。
2. **`Island` 与 `MemManager` 参数化解耦**：`ProviderIsland[Root, Mgr].create(mgr, root)` 在 `stage1/hir_frontend.keel` 与 `stage1/parser.keel` 中接入词法激活 `island.with_mut(|root: ref mut Root| -> R { ... })` 与 `with_ref`；对槽位回收型池（`PoolMgr` / `GenPool64Mgr`）调用 `freeze(move island)` 在编译期直接报 **`E0944`**，而对整域回收型管理器（`ArenaMgr` / `QuotaArenaMgr` / `BudgetArenaMgr`）允许 O(1) 晋升为 `FrozenIsland[Root]`。
3. **`PSC S1` 块与共享缓冲语法**：`using let mut b = try BufferBuilder[T].create(...)` -> `try b.write_next(v)` -> `let blk = try b.finish()` -> `let shared = try blk.freeze()`，`SharedBuffer[T]` 在 `stage1/hir_frontend.keel` 中登记为 `ModeCrossing` 值句柄，可零复制跨出 `with_mut` / `with_ref` 边界。
