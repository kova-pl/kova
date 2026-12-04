# ADR-N-01：`LoweredFunction` 闭合边界与按函数显式「自研后端 + LLVM」混合分流验证（`KOV-358`）

- **状态**：`Adopted`（采纳按显式能力白名单分流的混合编译架构：支持子集走自研 ELF64 直出，未上移特性如无栈协程显式路由 LLVM `-O0`，严禁静默吞错；不自动修改 `v0.5.1` 默认开关）
- **关联工单**：`KOV-358`（`N-01`）
- **关联设计文档**：`02`（原生 Debug 后端、ABI 与函数级增量设计）、`05`、`07`、`08`
- **基线源码修订**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 背景与阶段 A 语义及混合互调门禁（`hybrid_lowering_oracle_report.json`）

`research/n01_lowered_fn_hybrid/run_n01_experiment.py` 针对 `ADR-D1` 定义的 `DC-03`–`DC-05` 核完成了原生机器码直出与混合分流闭环验证：

1. **闭包环境与跨岛逃逸 Thunk 共用**：原生发射的 `kov_closure_add_scaled` 与 `keel_evacuate_string24`（拷贝 24B German `String` 并置位冻结标记位）被 LLVM 编译的协程回退分片直接跨模块调用，结果逐比特精确（返回值 `142`）。
2. **`using` / `errdefer` 严格逆序 LIFO 清理链**：正常退出路径按 `[20, 10]` 逆序析构，提前错误返回路径按 `[22, 10]` 执行 `errdefer` 与外层 `using`，零漏调、零重复析构。
3. **显式分流与严禁静默回退守卫**：`stackless_coroutine` 函数显式路由至 `llvm_explicit_fallback` 并计入 `toolchain_gap_records`（`common_supported_cases = 36 / 40`）；当向已声明支持的标量函数注入内部编码故障时，路由器立即抛出 `NATIVE_CODEGEN_BUG_SILENT_FALLBACK_FORBIDDEN` 阻断构建，绝不用 LLVM 掩盖自研后端缺陷。

## 2. `confirm-20261204-r1` 40 函数混合模块构建+链接实测（`n=30` 配对事件）

| 对照方案（相对全量分片 LLVM `-O0` 基线 `A`） | `wall_ms` 中位相对变化 (`95% CI`) | 绝对耗时节省 | 写出字节 `os_write_bytes` | 临时盘块 `scratch_allocated_bytes` |
| :--- | :---: | :---: | :---: | :---: |
| **`B_hybrid_90native_10llvm`（36 原生 + 4 协程走 LLVM）** | **`-45.03%`** (`[-45.32%, -44.33%]`) | **`-57.43 ms`** | **`-54.37%`** (`-4,032 B`) | **`-46.67%`** (`-28,672 B`) |

## 3. 裁决结论

**采纳按函数显式能力分流的渐进演进路线**：无需等待无栈协程状态机等全部底层重特性完成 Stage-1 上移，即可通过二进制 ABI 兼容的混合链接提前释放 `90%+` 常规函数的编译提速。
