# C11：VOM 二阶段深水区裁决与 `kova-pl/ui` `@view` 细粒度组合合同（KOV-1222–KOV-1234）

- **实验分支**：`exp/r11-vom-wave2-ui-and-mutable-arbitration` @ `6742a501dd922777a998ac58bc6e2a2839fa93c4`
- **隔离缓存**：`.keel-cache/exp-r11-vom-wave2`
- **正式裁决**：
  1. **永久否决可写虚拟对象 `bind mut[T]`（`E0995`）**：避免多左值动态别名碰撞与 `MVS-E09` 实测 `5.77x` 多入口推理税；可变实体访问统一归口至 `C4` `EntityStore.modify` / `modify_pair`。
  2. **跨协程挂起与 `dyn Trait` / 跨包 ABI（复用 `E0933`）**：含栈借用字段的 `bind[T]` 仅限单态化栈调用树内标量化消解；仅当全部字段均为 `Owned` 或 `SharedBuffer` 值句柄时允许物化传递。
  3. **`@view fn` 与 `bind[T]` 正交组合**：保留 `@view fn` 作为增量记忆化组件边界，用 `bind[RowProps]` 替代整树 `ref Model` 传参，在 `05-ops-console-ui` 基准上将脏检查字段扇出削减 `85.71%`（`28 -> 4` 字段）且保持 `0` 堆 DTO 分配。
