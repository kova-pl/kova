# ADR-R2：MemMgr × Island 三维解耦、统一来源/权限事实与层级预算裁决

- **关联项目 / 工单**：`P-KOV-128`（`KOV-1146`–`1148`）、`P-KOV-144`（`KOV-1250`, `KOV-1252`）、`P-KOV-140`（`KOV-1258` 统一语义事实）
- **固定基线 SHA**：`91d0b9b`（`main`）
- **独立实验分支**：`exp/r2-composable-mem-modalities`（隔离缓存命名空间 `0.4.5-exp-r2-mem`，零 C/Cxx 新增）
- **核心裁决**：**Adopt（受封可信 Provider TCB + 5 条策略无关能力公理 + 三轴正交组合）**。

## 1. 对现有 `std/mem/mem.keel` 与 `rt/mem/island.keel` 的源码级审计发现

1. **耦合根因 1（`MutIsland` 绑定单一底层分配器）**：`std/mem/mem.keel:211` 的 `MutIsland.create` 硬编码调用 `keel_island_create_root`，导致对象域（`Island`）无法挂载到 `PoolMgr`、`QuotaArenaMgr` 或独立 `Block[T]` 上。
2. **耦合根因 2（`PoolMgr` 对齐上限与 ABA 缺口）**：`std/mem/mem.keel:539` 硬编码 `align > 16 { return 0 }`（直接阻塞 GooseDB 64B cache-line / SIMD 块），且 `free_slot(pointer: i64)` 仅靠 1-bit `occupancy` 防当次双释放，缺少 32-bit 代际号防槽位复用后的 ABA 悬垂。
3. **耦合根因 3（缺少前缀初始化 `BufferBuilder[T]` -> `Block[T]` -> `SharedBuffer[T]`）**：`std/bytes/bytes.keel:44` 依靠全量清零与非受检句柄别名（注释要求手工保证释放一次），缺少类型化前缀初始化、异常精确清理 `[0..initialized_len)` 及唯一拥有者 `freeze() -> retain()/slice()/try_thaw()`。
4. **耦合根因 4（扁平配额无层级与跨池共享去重）**：`QuotaArenaMgr`（`std/mem/mem.keel:317`）仅做单层字节累加，而 `rt/mem/island.keel:26` 的 `(island_id, island_epoch)` 去重目前仅支持 `IslandHeader` 固定 2 个导入槽位，尚未推广到通用 `Root -> Query -> Operator` 层级 `BudgetNode` 与 `SharedBuffer`。

## 2. 核心设计结论：框架可扩展性与 TCB 边界

- **编译器是否需要为每种内存管理策略单独写安全检查？—— 不需要。**
  在 `stage1/hir_facts/fact_contract.kova` 中统一扩展 `UnifiedStorageFact`，编译器只核验 **5 条与具体分配器无关的公理**（A1 真实来源与有效域支配、A2 可写无别名、A3 冻结单调性与 `refcount==1` 解冻、A4 零活跃租约才可 `reset`/回收、A5 已初始化前缀精确一次清理；`UnknownConservative` 一律拒绝）。
- **重要边界修正（TCB 不下放裸地址伪造）**：
  **保持 `MemManager` 密封**（不允许普通安全代码从整数伪造指针或自写未验证 `unsafe` 分配器绕过 TCB）；框架与数据库开发者在受检 Provider（`Arena`、`GenPool64`、`Block/SharedBuffer`、`LocalGcMgr`）之上自由组合 `MemPolicy`、`BudgetNode/Reservation` 与访问语义。spill/evict 决策保留在数据库算子层，绝不在分配器内回调任意用户闭包。
