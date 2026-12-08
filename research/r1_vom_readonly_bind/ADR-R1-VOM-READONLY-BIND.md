# ADR-R1：只读 `bind[T]` 虚拟对象模型（VOM）编译器原型与深度裁决

- **关联项目 / 工单**：`P-KOV-137`（`KOV-1217`, `KOV-1218`, `KOV-1219`, `KOV-1220`, `KOV-1221`；关联 `KOV-1216`, `KOV-1226`, `KOV-1258`）
- **固定基线 SHA**：`91d0b9b`（`main`）
- **独立实验分支**：`exp/r1-vom-readonly-bind`（隔离缓存命名空间 `0.4.5-exp-r1-vom` / `.keel-cache/exp-r1-vom`，零 C/Cxx 新增）
- **总体裁决**：**Adopt（仅限局部只读子集 + 受限静态 shape 特化调用进入 M2）**；跨包不透明 ABI / `dyn` / 跨挂起点 / 返回值逃逸 / 可变 `bind` 维持 **Unsupported / M5 独立研究**。

## 1. 编译器源码级四项核心验证结论

1. **能否复用现有 MVS 与 Place 分析而不引入第二套借用系统？—— 能，但发现并修复了 3 处关键编译器边界缺口**
   - 直接改造 `stage1/hir.keel`、`stage1/hir_cfg.keel`、`stage1/vom_bind.keel`、`stage1/parser_runtime_support.keel`：
     1. **多槽位贷款激活缺口修复**：原 `hir_cfg.keel:814` 假定单个 `let` 绑定最多只有 1 条 `op.loan`（`j == op.loan`），导致多字段 `bind[T](a: p.x, b: q.y)` 会误清空前序字段的活跃借用；实验分支为 `HirCfgLoan` 引入 `init_expr_slot` 关联，使单次 `HIR_EXPR_VIRTUAL_BIND` 可同时激活任意多条跨源/同源只读借用；
     2. **解除 `is_mut_self` 硬编码门限**：同步放开 `hir_cfg_projection` 与 `hir_cfg_check_projection` 的 `is_mut_self` 限制，复用同一套 `hir_cfg_places_overlap` 拦截祖先/子路径写入（`E0931`）与活跃期源 `move`/`destroy`/扩容失效（`E0932`），同时放行不相交兄弟字段写入（如绑定 `player.position` 期间修改 `player.hp`）；
     3. **不透明 `ref` 别名保守闭合（`KOV-1219`）**：原 `hir_cfg_places_overlap` 仅按 `first.slot == second.slot` 判重；对两个可能同源的不透明引用参数根，新增 `hir_cfg_opaque_roots_may_alias` 保守报 `E0934` fail closed。
2. **能否消除虚拟对象的额外分配和数据复制？—— 局部访问与受限静态调用能，跨不透明 ABI 必须显式拒绝而非偷偷拷贝！**
   - **关键深水区发现**：在现行 Kova `stage1` 中，普通结构体参数 `data: PlayerData`（`>= 64B` 触发 `W1207`）或 `ref PlayerData` 均假定**连续物理内存布局**。若把非连续虚拟对象 `bind[PlayerData]` 传给未特化的外部函数，后端若为了凑齐连续布局而在栈上偷偷构造临时 `PlayerData`，将**直接违背“禁止隐式 materialize / 零复制”原则**！
   - **裁决（`vom_classify_call_abi`）**：
     - 局部直接字段读取（`data.position.x`）与嵌套 `bind`（`vom_canonical_place`）100% 展平为源字段原地读取，零代理对象；
     - 模块内静态只读函数调用（不取整对象地址、无 FFI、叶子槽位 `<= 8`、单函数特化形状 `<= 4`）通过**静态虚拟形状特化**实现零拷贝调用；
     - 跨包不透明调用、`dyn Trait`、函数指针、FFI、`sizeof`、超特化预算调用一律 **fail closed（`E0933`）**，要求调用者显式写 `materialize(data)` 或构造 DTO。
3. **资源清理与混合字段不变量（`KOV-1220`）**：
   - `Bound(Place)` 槽位仅借用读权限、**零析构责任**；`Owned(Value)` 槽位（如显式 `clone(player.inventory)` 或标量字面量）由虚拟绑定作用域独占持有并在退出/异常时精确清理一次。
   - 跨包禁止绑定目标结构体的私有字段（`E0935`），禁止绑定 `@unique` 线性资源结构体（防绕过唯一性不变量）。
4. **对 Agent 编程体验的净收益**：
   - 消除为只读视图手写 wrapper struct / getter trait 的跨文件模板负担，同时保持普通构造 `PlayerData { ... }` 100% 独立值语义（同形同义、异义异形）。
