# 正式语言合同 C0：统一七维语义事实源（`TypedHIR / CFG / .bmeta` v2）与跨专项冲突总闸（v2.0）

- **合同编号**：`kova.contract.unified-semantic-facts.v2`
- **关联专题与工单**：PSC 02 `G1 / T8` · `KOV-1258`、`KOV-1307`（向后兼容 `KOV-324` v1）
- **裁决状态**：**Adopt（作为 C1–C6 正式进入主线的唯一公共语义底座）**

## 1. 七维正交事实结构（`stage1/hir_facts/fact_contract.kova`）

1. **D1 `TypeCapabilityFlagsV2`**：`BitwiseCopy`、`AnyBitPattern`、`NoUninitPadding`、`Evacuable`、`SendAcrossTask`、`UniqueLinear`、`HasInvariantSeal`；
2. **D2 `StorageStrategyKind`**：`StackOrValue`、`ArenaBulk`、`PoolGenerational`、`IndependentBlock`、`IslandHeap`、`MmapPinned`、`UnknownProvenance`；
3. **D3 `AccessModalityKind × KeepaliveKind`**：四类访问 × 五类保活；
4. **D4 `CanonicalPlaceIntervalFact`**：经 `vom_canonical_place` 展平的根路径、单绑定多贷款关联槽 `init_expr_slot`、常量半开区间 `[lo, hi)`；
5. **D5 `LayoutWitnessFact`**：尺寸、对齐、`@repr(.c)` 标记及范围/对齐/位有效/冻结保活四类 Witness；
6. **D6 `FnEffectCostFact`**：`.bmeta` v2 导出的分配上界、拷贝字节上界、挂起效应及非逃逸可变闭包参数掩码；
7. **D7 `PrefixCleanupQuiescenceFact`**：前缀初始化水位、单调不可逆冻结位、正常/异常/取消清理边与子任务取消静默屏障标记。

## 2. 三条全局铁律与六条跨专项冲突裁决法则（X1–X6）

- **G-FACT-1（`KFCT0007`）**：`UnknownConservative` 绝不授权任何优化，显式契约下保守报错闭合。
- **G-FACT-2（`KFCT0006`）**：同岛 `IslandScoped` `ref mut` 绝不隐含 LLVM `noalias`。
- **G-FACT-3（`KFCT0003`）**：CAS 与 `.bmeta` 指纹零瞬态指针/槽号。
- **X1（`C1 bind × C6 StorageReuse/DPS`）**：`active_readonly_bind_loans > 0` 时禁止对源根执行原地 `StorageReuse` 或重叠 `DPS`。
- **X2（`C1 bind × C4 fn(mut T)`）**：在 `EntityStore.modify` 闭包内派生的 `bind[V]` 严禁逃逸出闭包调用（`E0933` + `E0943`）。
- **X3（`C1 bind × C3 ValidatedFrame`）**：从 `ValidatedFrame` 列切片构造的 `bind[T]` 继承 `SharedFrozenBlock` 保活并受 `E0933` 约束。
- **X4（`C2 SharedBuffer × C5 partition_mut`）**：冻结共享缓冲块严禁切分可变写分区（`E0941`）。
- **X5（`C3 受证 SIMD × C5 区间不交 × C6 无 trap/@no_alloc`）**：`LiaMvsContract` 向量化许可必须三方证据同时齐备（`E0949`）。
- **X6（`C4 EntityStore × C5 TaskScope`）**：活跃实体槽位可变租约禁止跨任务发送或跨挂起点持有（`E0943` / `E0952`）。
