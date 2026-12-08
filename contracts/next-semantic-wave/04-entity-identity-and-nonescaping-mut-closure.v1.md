# 正式语言合同 C4：对象身份（`EntityStore[T]`）与非逃逸原地可变借用闭包契约（v1.0）

- **合同编号**：`kova.contract.entity-lease-closure.v1`
- **关联专题与工单**：PSC 02 `T5` · `P-KOV-127`（`KOV-1140`–`1144`）
- **裁决状态**：**Adopt 方案 D（标准库 `EntityStore[T]` + 语言层最小非逃逸 `fn(mut T) -> R` 原地槽位借用）**；**Reject** 默认 GhostCell 品牌生命周期

## 1. 标准库 `EntityStore[T]` 合同

- `EntityId { store_id: u32, index: i64, generation: u64 }`：纯值代际句柄，拦截跨实例串用（`ForeignStoreHandle`）与过期访问（`StaleOrDeletedHandle`）。
- 槽位租约位（`0` 空闲 / `>0` 共享读 `read` / `-1` 独占写 `modify`）配合 `defer` 保证异常退栈必释放；双节点环图更新走规范序 `modify_pair`（同槽报 `AliasedPairHandle`）。

## 2. 语言层最小合同：非逃逸原地借用闭包 `fn(mut T) -> R`（`E0943`）

- 闭包自身不逃逸、闭包内从 `mut T` 派生的 `ref` / `bind[V]` 不逃逸、持有槽位借用期间不跨越协程挂起点；消除 `SlotMap.get` + `set` 整值拷贝。
