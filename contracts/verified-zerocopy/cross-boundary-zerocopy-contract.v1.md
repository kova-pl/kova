# 正式语言合同 C8：跨边界验证零拷贝、异步 I/O 保活与外部缓冲 TCB 契约（v1.0）

- **合同编号**：`kova.contract.cross-boundary-zerocopy.v1`
- **关联专题与工单**：PSC 02 `T4` · `P-KOV-126`（`KOV-1133`–`KOV-1139`）
- **裁决状态**：**Adopt（拒绝结构体生命周期参数传染；采用局部 `bind[T]` + 持久 `SharedBuffer(offset, len)` 双层分工、`.bmeta` 参数来源掩码、异步 I/O 操作持有制与 `ExternalBufferCapsule` 恰好一次释放 TCB）**

## 1. 结构体视图与跨包来源摘要（KOV-1133..1136 · `E0980`）

1. **禁止用户自定义结构体携带显式生命周期参数**：局部零复制投影用 `bind[T]`（`C1`）；需存入结构体/容器或跨边界返回的持久零复制载体统一采用 `SharedBuffer` + `(offset: u32, len: u32)` 值句柄。
2. **跨函数返回借用视图**：同步函数从 `ref` 形参返回借用切片时，`.bmeta` 导出 `return_borrows_param_mask: u32`；来源经 `dyn`/未标注回调或多源不可区分时标 `UnknownConservative` 并报 **`E0980`**。

## 2. 跨挂起点与异步 I/O 操作持有保活（KOV-1137 · `E0981`）

- 对齐 `rt/io/in_flight_op.keel`（`KOV-743`）：借用态 `ref [u8]` 或 `bind[T]` 严禁跨挂起点或交由异步 I/O 使用（报 **`E0981`**）；异步 I/O 必须按值移交 `Block` / `SharedBuffer`，在 `Submitted` 与取消排水态 `OrphanedCanceling`（`kernel_owns_buffer == 1`）期间锁定禁止用户态读写与区域回收，直至终态 `CompletedReady` / `OrphanQuiesced`。

## 3. `mmap` / Arrow C Data Interface / FFI 外部缓冲区 TCB（KOV-1138..1139 · `E0982`）

- 外部缓冲区统一封装进 `std.bytes.ExternalBufferCapsule`：拒绝外部可写未封条共享映射（`WritableExternalMappingForbidden` / `E0948`），并通过 `EXT_STATE_ACTIVE -> EXT_STATE_RELEASED` 状态机保证 `ArrowArray.release` / `munmap` 回调**恰好执行一次**（重入或释放后访问报 **`E0982`**）。
