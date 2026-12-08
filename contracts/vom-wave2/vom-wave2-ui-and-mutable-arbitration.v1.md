# C11：VOM 二阶段深水区裁决（可写投影否决、跨边界规则与 `kova-pl/ui` `@view` 细粒度组合合同 · KOV-1222–KOV-1234）

- **关联工单**：`KOV-1222`–`KOV-1234`（`P-KOV-137` 二阶段扩展研究）、联动 `C1`（`KOV-1217`–`1221`）、`C4`（`KOV-1140`–`1144`）、`C8`（`KOV-1135`–`1137`）、`KOV-1167`（`MVS-E09`）
- **固定基线 SHA**：`ad43a1fac8a3c14cd6da97e3c22d12a809aa9e7a`
- **隔离构建命名空间**：`.keel-cache/exp-r11-vom-wave2`

## 1. 四项二阶段核心问题正式裁决

| 二阶段议题 | 裁决结论 | 核心证据与安全理由 | 诊断码 / 替代路径 |
| :--- | :--- | :--- | :--- |
| **1. 可写虚拟对象 `bind mut[T]`** (`KOV-1222`–`1224`) | **Reject（永久否决）** | 若允许 `bind mut[Pair](a: store[i].x, b: store[j].x)` 聚合多个可变左值，当 `i == j` 时立即破坏独占写不变量；且 `MVS-E09`（`KOV-1167`）实测表明增加重叠可变入口会让推理 Token 暴涨 `5.77x` | 触发 **`E0995`**；D3 修复提示引导使用 `C4` `store.modify(id, \|mut e\| ...)` 或按规范序加锁的 `store.modify_pair(id1, id2, ...)` |
| **2. `bind[T]` 跨协程挂起点** (`KOV-1225`) | **Reject 栈借用跨越 / Adopt 值快照提升** | 无栈协程挂起帧重排期间，寄存器/栈局部投影指针无法保持零分配不变性；只有全部字段均为 `Owned` 或 `SharedBuffer` 值句柄时才允许物化为普通结构体跨挂起传递 | 含栈借用字段跨挂起报 **`E0933`**（联动 `C8` `E0981`） |
| **3. 动态分派 `dyn Trait` 与跨包不透明 ABI** (`KOV-1226`–`1229`) | **Adopt 单态化消解 / Reject 含栈借用的不透明逃逸** | 包内单态化泛型函数 `fn render[V: CardSpec](v: V)` 可将 `bind[T]` 零分配标量化展开；跨越 `dyn Trait` 或跨包二进制边界时，仅允许全值句柄（`Owned`/`SharedBuffer`）具体化传递 | 含栈借用投影转 `dyn Trait` 报 **`E0933`** |
| **4. `kova-pl/ui` `@view` 迁移与正交组合** (`KOV-1230`–`1234`) | **Adopt 正交组合（不废除 `@view fn`，替代粗粒度整树 `ref Model` 传参）** | 对照 `05-ops-console-ui/src/view.kova`：原写法向子视图传 `model: ref ConsoleModel`（32+ 字段粗粒度订阅），改用 `bind[RowProps](...)` 传入 `@view fn` 后，响应式脏检查扇出从 `O(M)` 降至 `O(k)`（4 字段），且保持 `0` 堆 DTO 分配 | `@view fn` 负责组件增量记忆化，`bind[T]` 负责零复制只读属性切片，二者完全正交 |
