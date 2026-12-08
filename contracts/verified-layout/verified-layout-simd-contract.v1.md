# 正式语言合同 C3：可验证物理布局、四维位有效性与受证 SIMD 授权契约（v1.0）

- **合同编号**：`kova.contract.verified-layout-simd.v1`
- **关联专题与工单**：PSC 02 `T7` · `P-KOV-144`（`KOV-1251`, `KOV-1253`, `KOV-1254`）
- **裁决状态**：**Adopt（严禁 `@repr(.c)` 自动推导 POD；维持无证明 `@simd` 挂起，仅凭四项 Witness 授权 `LiaMvsContract`）**

## 1. 四维位有效性拆分与五步零复制挂载（`E0945`–`E0948`）

1. `E0945`：缺少溢出安全边界校验 `offset + count * sizeof(T) <= len` 或 `alignof(T)` / `64B` 对齐证明；
2. `E0946`：目标类型不满足 `AnyBitPattern`（`bool`、`char`、`enum`、指针/引用禁止裸字节挂载，`@repr(.c)` 不构成豁免）；
3. `E0947`：目标类型不满足 `NoUninitPadding`（含字段间或尾部对齐空洞禁止裸字节挂载或整块哈希）；
4. `E0948`：底层缓冲不满足 `ImmutableBackingKeepalive`（外部可变 `mmap` 或未冻结切片拒绝零拷贝证明）。

## 2. `StringView16`（16B, align 8）、同接口 AoS/SoA 替换与受证 SIMD（`E0949`）

- `StringView16 { len: u32, prefix4: [u8; 4], inline_or_aux: u64 }`：`<=12B` 全内联，`>12B` 存经挂载期验界的 `(pool_id, offset)`。
- 仅当 `range_witness && align_witness && disjoint_witness && trap_free_loop_body` 全部成立时签发后端 `LiaMvsContract` 向量化许可，否则报 `E0949` 回退标量路径。
