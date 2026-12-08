# ADR-R6：MVS 渐进消除内存成本、DPS 别名/异常安全门禁与 `.bmeta` 传递成本契约

- **关联项目 / 工单**：`P-KOV-125`（基于 `KOV-1127` / `KOV-1160` In Review 基线，覆盖 `KOV-1128`–`1131`）
- **固定基线 SHA**：`91d0b9b`（`main`）
- **独立实验分支**：`exp/r6-mvs-cost-semantics`（隔离缓存命名空间 `0.4.5-exp-r6-mvs-cost`，零 C/Cxx 新增；保持 Linear `KOV-1128`–`1130` 既有阻塞关系不变，待 `1127`/`1160` 签收后直接消费）
- **核心裁决**：**Adopt（显式 MVS + 四级受证物理降级 + `.bmeta` 传递成本摘要 + 机械 `@no_alloc` 硬契约）**；**Reject** 默认隐式 CoW。

## 1. 源码级根因审计（衔接 `KOV-1127` 六大成本陷阱）

1. **`hir_kir_concat_helper`（`stage1/hir_kir.keel:211-249`）**：当拼接结果 `> 23` 字节（越过 24B German `String` SSO 阈值）时，后端调用 `keel_buf_new_with_prefix` 分配临时前缀缓冲，再经 `keel_copy_bytes` + `keel_str_value_copy` 执行二次拷贝。
2. **`lia_can_reuse_struct_slot`（`stage1/llvm_ir_analysis_passes.keel:694`）**：目前仅覆盖普通结构体槽位复用，未覆盖唯一拥有缓冲（`String` / `Bytes` / `Vec`）在 `last_use` 下的原地追加复用（Storage Reuse）。
3. **`@no_alloc` 现行检查过于浅层（`stage1/driver_fmt_lint.keel:513`）**：目前仅作为 lint 警告 `W1208` 扫描表层分配，未作为跨 `.bmeta`（`stage1/bmeta_emit.keel:140`）传递的编译器硬证明契约，无法拦截 `OP02`（`>23B` 字符串拼接）、`OP06`（未预留 `Vec.push`）和 `OP12`（跨包无摘要调用）。

## 2. 四级物理降级的两条关键负例安全红线（`KOV-1129`）

在保持 `fn process(input: String) -> String` 公开值语义 100% 不变的前提下：
- **Storage Reuse（0 分配，仅写新增字节）**：必须同时满足 `input` 独占拥有 + 最后一次使用（`last_use`）+ **不存在活跃的只读 `bind`/切片借用**（否则原地改写会破坏活跃只读视图！）。
- **DPS（调用方结果槽直构，0 分配）**：**发现并封堵两条高危负例**：
  1. **输入/输出槽别名负例**：如 `x = process(x)`，若结果槽与输入参数共享同一地址，边读边写会毁坏输入源，必须退回独立槽或 Move Elision；
  2. **异常/取消中途部分写入负例**：如 `x = try fallible_build()`，若被调函数写入半截后返回 `Err` 或触发取消，直接写目标槽会污染调用方既有状态或触发未初始化析构，DPS 仅在无别名新槽或完成态原子提交时放行。

## 3. 为什么拒绝隐式 CoW，选择机械成本契约（`KOV-1128` / `KOV-1131`）
- 隐式 CoW 迫使 Agent 跨整条调用链猜测运行期 `refcount == 1` 是否成立（典型 C 类非局部推理）；
- 在 Kova 中保留单一显式 MVS 语义，由编译器自动完成受证 DPS / Storage Reuse，并在 `.bmeta` 导出 `{Exact | Bounded | Unknown}` 分配/拷贝摘要；开发者只需在热路径写机械化 `@no_alloc`（遇到 `Unknown` 报 `E0960` fail closed，超额报 `E0961` 并给出 `reserve`/`Buf`/`move` 定点修复提示），无需学习第二套所有权语法。
