# 研究：基于值域证明的 `@no_panic` 负效应准入与反 `wrapping_*` 静默投毒验证（KOV-1321 · S3-4）

## 背景与动机

Kova 默认对整型算术生成 `ArithmeticOverflow` Trap，从根源上消除了 NATS `uint64` 静默下溢类线上事故。若在缺少编译期值域证明（Range/Interval Proof）支撑的情况下直接开放静态 `@no_panic` 注解，编码 Agent 为了通过编译门禁，极易将正常检查算术 `a - b` 批量改写为 `wrapping_sub` 或 `builtin.lossy_to`，把显式 Trap 退化为更危险的静默数值腐烂。

## 核心设计方案

1. **Z3 区间/仿射值域证明先行消除冗余 Trap 分支**：
   - 复用本分支已落地的 Z3 仿射区间证明器（`tools/fv_verify/affine_interval_prover.py`），对有界计数循环 `for i in 0..n` 中的 `i + 1`、已通过 `ValidatedFrame.verify_column_window` 校验的协议偏移 `byte_offset + span_bytes` 以及掩码位运算 `(x & 0xFF) + 1` 自动证明无溢出，在不改写源码的前提下静态消去 Trap 分支。
2. **绑定 `KOV-1317` `Escape-Hatch Diff` 的反静默投毒硬门禁**：
   - 任何未来申请准入 `@no_panic` 的包，必须同时通过 `Escape-Hatch Diff` 校验：`wrapping_*_delta == 0` 且 `lossy_casts_delta == 0`；一旦检测到通过增加 `wrapping_*` 换取 `@no_panic` 编译通过，R1 门禁直接拒合。

## 影响仓库与写集范围

- `repo:kovar`：`docs/rfcs/no_panic_range_proof_research.md`、`tests/research/range_proof_no_panic.kova`（**达标前严禁将 `@no_panic` 暴露为稳定语言注解**）。

## 备选方案与否决理由

- **否决方案**：允许函数标注 `@no_panic` 并只要不含显式 `panic()`/`+`/`-`（全改用 `wrapping_*`）即算通过。否决理由：直接诱发 Agent 静默投毒，违背 Kova 算术安全初衷。

## 验收门禁与开放问题

- 在核心协议与列存窗口探针上测量值域证明自动消去率（目标 `>= 85%` 常规循环/窗口算术免手工改写）且 `Escape-Hatch Diff` `wrapping_*` 增量为 `0`。
