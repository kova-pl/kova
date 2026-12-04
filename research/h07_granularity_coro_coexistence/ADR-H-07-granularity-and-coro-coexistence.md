# ADR-H-07：函数级 vs 源码子块级热补丁粒度裁决（`Rejected`）与挂起无栈协程跨世代共存协议

- **状态**：子块级热补丁粒度 **`Rejected`**（保留 `D1` 函数级 `CodeUnit` 基线）；无栈协程帧头钉住跨世代共存协议 **`Adopted`**（`confirm-20261204-r1`）
- **关联工单**：Linear [`KOV-375`](https://linear.app/jihuayu/issue/KOV-375) · 闭环 `ADR-D1 §4` 与 `ADR-H-01` 待定项
- **实验登记**：`research/runs/H-07/{pilot-20261204-r1,confirm-20261204-r1}/`

## 1. 源码子块级热更新粒度的实证否决（`B_subfunction_escaped_env_block` -> `Rejected`）

- **实验对照**：在真实 `LLVMJITLink + UDS` 通道上对比整函数替换（`A_function_code_unit`，循环变量保持寄存器驻留）与源码子块提取（`B_subfunction_escaped_env_block`，将跨块局部变量装箱至 `BlockEnv` 结构体并通过 `DevCtx` 间接槽位跳入子块）。
- **`confirm` (`n = 30`) 实测结果**：子块提取仅减少 `112 B`（`-9.93%`）目标文件读取，但在热更新后执行 `1.5M` 次内层循环核时，因寄存器溢出为内存读写加间接调用，端到端 `补丁提交 + 帧计算` 中位耗时反而恶化 **`+55.05%`**（`95% CI [+53.28%, +56.29%]`）。
- **结论与重启触发条件（`revisit_trigger`）**：正式**否决**子块级热补丁粒度，锁定 `FunctionArtifact` 函数级为唯一热更边界；仅当未来单函数体积超过 `64 KiB` 自动生成代码且非热循环路径时才重新评估函数冷热拆分。

## 2. 挂起无栈协程（`$coro_ramp / $coro_resume / $coro_destroy`）跨世代共存证明

- **帧头不变量协议**：协程帧头部固定前 4 个机器字为 `(resume_fn, destroy_fn, pinned_slab_id, suspend_state)`，帧尾部局部变量布局随各世代自由演进。
- **实测验证（`coro_coexistence_oracle_report.json`）**：第 1 代协程（`32B` 帧）在 `await` 点挂起期间，通过 UDS 热更新第 2 代协程（`56B` 不兼容扩容帧）；新旧两个协程实例交错 `resume` 均精确产出期望值（`123` 与 `1560`），且第 1 代协程执行完 `destroy_fn` 释放 `pinned_slab_id` 的瞬间即刻触发旧世代 Slab `munmap` 回收，零缓冲区越界、零内存泄漏。
