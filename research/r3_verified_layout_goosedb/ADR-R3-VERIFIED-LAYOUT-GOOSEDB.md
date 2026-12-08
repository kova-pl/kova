# ADR-R3：可验证底层布局、`StringView16`/`ValidatedFrame` 零复制 Mount 与 AoS/SoA 渐进特化

- **关联项目 / 工单**：`P-KOV-144`（`KOV-1251`, `KOV-1253`, `KOV-1254`）
- **固定基线 SHA**：`91d0b9b`（`main`）
- **独立实验分支**：`exp/r3-verified-layout-goosedb`（隔离缓存命名空间 `0.4.5-exp-r3-layout`，零 C/Cxx 新增）
- **总体裁决**：**Adopt（拆分位有效性编译期事实 + 受检 Witness 零拷贝 Mount + 静态 Trait/只读 `bind` 局部表示替换）**；**Reject** 以 `@repr(.c)` 或笼统 `Pod` 自动授权零拷贝，**Reject** 直接复活未受检的 `@simd`/`@unroll`/`@prefetch`/`@multiversion` 注解。

## 1. 现有源码缺口审计（`std.bytes.wire`、`abi_verif_compact`、`annotations`）

1. **`std/bytes/wire/wire.keel` 的双重拷贝瓶颈**：现行 `verify_slice`（第 115 行）调用 `seal_frame(input)` 拷贝整帧，随后 `field_bytes`（第 99 行）每次调用 `self.frame.slice_owned(...)` 再次分配并拷贝列数据，无法满足 GooseDB 零拷贝列扫描。
2. **24B German `String` vs 16B `StringView16`**：Kova 内建 `String`（`stage1/abi_verif_compact.keel`）为 24 字节（`<= 23B` SSO，单条 64B cache line 仅容纳 2.66 个）；GooseDB 列式 `StringView16` 为 **16 字节**（4B `len` + 4B 内联前缀加速比较/排序 + 8B 内联尾段或 `(buf_id, offset)`），单条 64B cache line 恰好容纳 **4 个描述符**，带宽节省 33% 且零逐行析构开销。
3. **暂停注解核实（`KOV-1246` / `KOV-1254`）**：`stage1/annotations.keel:517-519` 已明确挂起 `@unroll`、`@simd`、`@prefetch`、`@multiversion`（`E0800`）；`stage1/llvm_ir_analysis_passes.keel:670` 已具备 `LiaMvsContract`（`alignment`, `dereferenceable_bytes`, `noalias`, `readonly`）。结论：**保持四个旧注解挂起**，仅通过已静态证明或入口一次性校验产生的不可伪造 Witness 向 `LiaMvsContract` 授权后端向量化属性，禁止任意 `@assume`。

## 2. 编译器最小新增能力（`stage1/layout_validity_facts.keel`）

将笼统 `Pod` 拆分为 5 项正交编译期能力事实：
- `BitwiseCopy`、`AnyBitPattern`（`i64`/`f64` 成立，而 `bool`、`enum`、指针句柄**不成立**，`E0946`）、`NoUninitPadding`（含对齐空洞的 `@repr(.c)` 结构体拒绝直接字节映射/哈希，`E0947`）、`LittleEndianWireSafe`、`StableBackingAddress`（外部可变 `mmap` 拒绝零拷贝挂载，`E0948`）。
- 配合 `ValidatedFrame.validate(move bytes)` 与 `LogicalIntColumn` 静态特化（`AoS -> SoA -> Dict/Constant`），安全代码在一次性校验后热循环零重复边界/对齐检查。
