# ADR-R4：对象身份与访问权限分离——基于 `std.collections.SlotMap` 的四方案对照与语言边界裁决

- **关联项目 / 工单**：`P-KOV-127`（`KOV-1140`–`1145`）
- **固定基线 SHA**：`91d0b9b`（`main`）
- **独立实验分支**：`exp/r4-identity-object-graphs`（隔离缓存命名空间 `0.4.5-exp-r4-graph`，零 C/Cxx 新增）
- **核心裁决**：**默认采用方案 D（`EntityStore[T]` + 短时作用域访问许可 `modify` / `modify_pair`）**；底层直接复用并增强现有 `std/collections/slotmap.keel`，**拒绝**把 GhostCell 品牌生命周期引入默认 UI/业务编程模型。

## 1. 对现有 `std/collections/slotmap.keel` 的三项真实源码缺口定位

直接审计 `std/collections/slotmap.keel` 发现 Kova 已实现 32 位永久退役防回绕的 `SlotMap[T]`（第 69–76 行 `generation == 0` 永久封槽），但若直接用于 UI 多窗口文档、LRU 与编译器 IR 图，存在 **3 项必须补齐的工程缺口**：
1. **跨实例 Handle 串用漏洞**：现行 `SlotKey { index: i64, generation: u64 }` 不含 `store_id`，导致 `WindowA` 发放的首个 `SlotKey(0, 1)` 传给 `WindowB` 的 `SlotMap` 时会静默改坏 `WindowB` 的第 0 号对象；`EntityId` 绑定 `store_id: u32` 后 100% 拦截（`ForeignStoreHandle`）。
2. **`get` + `set` 整值拷贝与丢失更新风险**：现行 `SlotMap.get`（第 125 行）按值拷贝返回 `Option[T]`（对应 `KOV-1127` `OP05` 陷阱），大 `Document` 结构体每次修改需拷出再 `set` 覆写；若回调中途触发嵌套更新则发生静默丢失更新。
3. **缺少槽位级活跃租约位（防同节点重入与回调期自删，放行异节点并发/嵌套修改）**：若像方案 A（`MutIsland`）那样锁死整岛，则修改 `doc1` 时无法联动更新相邻节点 `doc2`（如双向链表 LRU 摘除或父子组件同步）；`EntityStore[T]` 使用**每槽位 `lease_state`**（`0` 空闲、`>0` 共享读、`-1` 独占写）+ `modify_pair(a, b)`（拦截 `a == b` 自别名），既支持循环图双节点原地改边，又 100% 拦截同节点重入写与回调期 `remove(doc1)` UAF。

## 2. 哪些能力留在标准库，哪些必须上升到语言层？

| 能力需求 | 归属层级 | 理由 |
| :--- | :---: | :--- |
| `EntityId`（`store_id + index + generation`）、`EntityStore[T]`、槽位 `lease_state`、`modify` / `modify_pair` | **标准库 `std.collections`** | 无需新增任何关键字或区域生命周期参数，UI 组件只保存 POD `EntityId`（可跨 `hir_modal_type_can_cross` 自由传递） |
| GhostCell 编译期品牌 Token（方案 C） | **拒绝作为默认语言特性** | 迫使每个 UI 组件、事件处理器与路由层穿透携带 `'brand` 参数（极高 C 类非局部传播负担，违反 `KOV-1160` 局部可决定性准则） |
| **原地借用闭包（`fn(mut T)` / `fn(ref T)` 非逃逸参数）** | **必须上升到语言层** | 使 `store.modify(id, |mut doc| doc.insert(...))` 直接在 `SlotMap.values` 底层数组槽位原地修改 `T`，彻底消除 `get/set` 的按值搬移并静态禁止 `doc` 引用逃逸出闭包（与 R1 `E0933` 共享同一非逃逸规则） |
