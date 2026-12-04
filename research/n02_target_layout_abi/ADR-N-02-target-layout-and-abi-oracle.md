# ADR-N-02：独立 Stage-1 `TargetLayout` 与四目标 `AbiClassifier` 差分对拍及性能验证（`KOV-359`）

- **状态**：`Adopted`（切片 `G1` 通过：四目标 `1,200 / 1,200` 逐字节对拍零偏差，同口径查询耗时降低 `-92.90%`；不自动改写 `v0.5.1` 默认产品路径，上移实现归属 `KOV-332`）
- **关联工单**：`KOV-359`（`N-02`，承接 `KOV-343` `ADR-D1` 切片 `G1`）
- **关联设计文档**：`02`（原生 Debug 后端、ABI 与函数级增量设计）、`05 §7`、`07`、`08`
- **基线源码修订**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 背景与源码解耦目标

当前 Stage-1 前端在 `stage1/target_layout.keel:80` 与 `stage1/runtime_abi.keel:53-57` 中仍通过 C 桥接 `keel_backend_layout_open/get` 反向回调 `src/codegen/llvm_backend.cpp:9205-9227` 的 `llvm::DataLayout`，且 C/FFI 结构体传递分类耦合在 `src/codegen/llvm_exports.inc:66-293`。在启动原生 Debug 后端与函数级独立缓存前，必须证明零 LLVM 依赖的算法能跨主流目标架构 100% 复现 `Clang/LLVM` 的布局与 ABI 规则。

## 2. 四目标平台 `1,200` 对差分对拍门禁（`differential_oracle_report.json`）

`research/n02_target_layout_abi/target_layout_and_abi.py` 独立实现了标量、定长数组、嵌套结构体、Kovar `24B` German `String`、`16B` Slice、同构浮点聚合（HFA）及混合八字节聚合的尺寸、对齐、字段偏移与返回值传递分类，并与真实 `clang++-22 -target <triple> -O1 -S -emit-llvm` 逐项比对：

| 目标平台 Triple | 调用约定规则特征 | 复合类型数 | 寄存器直返数 | 隐藏 `sret` 数 | `Clang/LLVM` 偏差数 |
| :--- | :--- | :---: | :---: | :---: | :---: |
| `x86_64-unknown-linux-gnu` | SysV64 双八字节 `INTEGER`/`SSE` 归并，`>16B` 走 `RDI` `sret` | `300` | `114` | `186` | **`0`** |
| `aarch64-unknown-linux-gnu` | AAPCS64 `1..4` 元素 `f32`/`f64` HFA 直返（含 `24B` `3×f64`），其余 `>16B` 走 `X8` `sret` | `300` | `115` | `185` | **`0`** |
| `aarch64-apple-darwin` | DarwinPCS 聚合规则对齐 AAPCS64，小整数调用方扩展 | `300` | `115` | `185` | **`0`** |
| `x86_64-pc-windows-msvc` | Win64 仅尺寸严格属于 `{1, 2, 4, 8}` 走 `RAX` 直返（如 `6B` 结构体亦须 `RCX` `sret`） | `300` | `57` | `243` | **`0`** |

## 3. 配对性能实测与版本修订记录（`r1` 完整保留 + `r2` 同口径确认）

- **修订历史透明记录（遵循 `05 §7` 与 `research/README.md` 规则）**：`r1` 中基线 `A` 仅跑单目标而 `B` 跑满四目标（1 vs 4 非对称负载），虽 `B` 仍快 `-73.88%`，但未达 `-80%` 门禁，已原样保留于 `confirm-20261204-r1`（`inconclusive`）；修正为四目标对称负载后递增为 `r2`（`pilot-20261204-r2` 与 `confirm-20261204-r2`）。
- **`confirm-20261204-r2`（`15` 会话块，`n=30` 配对事件，每事件计算完整 `1,200` 对）**：
  - `wall_ms` 中位相对变化：**`-92.90%`**（`95% CI [-92.95%, -92.77%]`，绝对节省 `-312.61 ms`）；
  - 峰值进程树 RSS 相对变化：**`-81.87%`**（`-56,000 KiB`）。

## 4. 裁决与下游承接

采纳纯算法 `TargetLayout + AbiClassifier` 作为 Stage-1 唯一布局与 ABI 权威来源（后续由 `KOV-332` 迁入 `stage1/target_layout.keel`），并为下游 `KOV-361`（`N-04` 寄存器分配）与 `KOV-362`（`N-06` ELF64 `.o` 直出）提供精确槽位与 ABI 输入。
