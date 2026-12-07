# ADR-MVS-P01：Typed-HIR / KIR 隐式复制、移动、分配与代际计数源码级账本审计

- **关联工单**：`KOV-1127` (`[MVS-P01] 研究｜审计隐式复制、移动、分配与引用计数`)
- **所属项目**：`P-KOV-125` (`Kova MVS Research — Predictable Value Semantics`)
- **固定基线 SHA**：`124ce21dfb9fdcc7d0691e55cac282e20a47c7eb`
- **研究结论状态**：`Adopt`（作为 `P-KOV-125` 与 `P-KOV-126` 后续机制设计的实证基线）

## 1. 审计范围与源码锚点

直接核对 `stage1/hir_modal.keel` 与 `stage1/hir_kir.keel` 真实源码，将 `String`、`Bytes/Slice`、`Vec/Array`、`SlotMap`、泛型参数、返回值与跨模块 `.bmeta` 调用共 14 项核心操作拆分为：
- **语言语义必须发生的复制（Semantic Mandated Copy）**：如跨内存岛逃逸防护 `E0905`、枚举模式匹配防别名栈拷贝 `copy_to_stack` (`E0908`)；
- **后端降级物化（Backend Materialization）**：如 `hir_kir_concat_helper` 在拼接长度 `> 23` 字节时通过 `keel_buf_new_with_prefix` 分配临时前缀缓冲，先 `keel_copy_bytes` 再 `keel_str_value_copy` 的二次复制；以及泛型 `fn foo[T](x: T)` 单态化为大结构体时的按值物化。

## 2. Agent 无法局部判定的 6 个高危误判点（C 类 / B 类陷阱）

1. **`OP02_STRING_CONCAT_HEAP_SCRATCH`（C 类）**：`<= 23` 字节走 SSO 内联零分配，`> 23` 字节触发后端 scratch 分配与双倍字节拷贝，调用点签名不可见；
2. **`OP05_VEC_INDEX_GET_ELEMENT_READ`（B 类）**：`Vec.index_get(i)` 返回元素值拷贝而非借用引用，当元素为大结构体时易被 Agent 误判为零开销读取；
3. **`OP06_VEC_PUSH_CAPACITY_DOUBLING`（C 类）**：未显式 `reserve` 的循环 `push` 触发输入相关的摊还重分配与整块搬移；
4. **`OP07_ENUM_MATCH_PAYLOAD_STACK_COPY`（C 类）**：在可变上下文中匹配带载荷枚举要求 `copy_to_stack`（`E0908`）；
5. **`OP10_GENERIC_MONOMORPHIZED_VALUE_PARAM`（C 类）**：泛型值参数 `x: T` 在小标量与大聚合体单态化时的复制成本分叉；
6. **`OP12_CROSS_MODULE_BMETA_OPAQUE_CALL`（C 类）**：跨包 `.bmeta` 签名未携带分配/复制上界摘要时，Agent 必须深入被调模块源码才能判断成本。
