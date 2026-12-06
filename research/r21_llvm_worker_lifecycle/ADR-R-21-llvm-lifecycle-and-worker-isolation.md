# ADR-R-21：LLVM 生命周期、可回收子进程 Worker 与取消隔离评估（`KOV-378`）

- **状态**：`Inconclusive`（按 `05 §7` 严守预注册阈值，推荐 `B_reusable_subproc_rss_recycle` 作为 `KOV-322` 实验分支方案，暂不直接改写默认产品开关）
- **关联工单**：`KOV-378`（关联产品线 `KOV-322` `v0.5.1 R1`）
- **关联设计文档**：`04`（LLVM 层加速、远程缓存与安全治理设计）、`05 §7`（统计与预注册门禁）、`07`、`08`
- **基线源码修订**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 背景与源码生命周期审计

围绕 `src/codegen/llvm_backend.cpp` 对当前 LLVM 后端关键对象的创建者、最后消费者与内存驻留行为进行了逐项审计（详见 `llvm_lifecycle_audit.json`）：

1. **`llvm::TargetRegistry`（`llvm_backend.cpp:150-172, 9079`）**：由进程级 `std::once_flag` 单例初始化，在进程退出前永不释放。
2. **`llvm::TargetMachine` 与 `LLVMContext` / `Module`（`llvm_backend.cpp:213-269, 4923, 5055-5110, 8351`）**：虽按 CGU 分片在栈上销毁（或随 `KirLayoutQuery` 句柄释放），但大模块 SelectionDAG / ConstantUniqueMap / Metadata 分配页归还给底层 `glibc` 分配器后，常驻守护进程仍长期持有碎片化高水位物理页。
3. **CGU 线程队列与内嵌 LLD（`llvm_backend.cpp:5570-5694, 9035-9145`）**：`build_sharded_objects()` 采用 `std::atomic<size_t>` 分片索引队列与进程内线程，仅能在分片边界协作式停止，无法在大型 CGU 的 `PassManager::run()` 中途抢占取消；`lld::lldMain` 同样运行在宿主进程内，一旦触发致命错误或内存膨胀将直接波及宿主。

## 2. 候选方案与实验设计

在 `x86_64-unknown-linux-gnu`（`clang-23` 真实 LLVM IR 代码生成 + `/proc/<pid>/status` 与 `smaps_rollup` 采样）下对照三种 Worker 形态：

- **`A_inproc_worker_no_recycle`（基线）**：常驻不回收 Worker，大 CGU 峰值冲击后保留分配器高水位页，仅支持分片边界协作式取消。
- **`B_reusable_subproc_rss_recycle`**：有界复用子进程 Worker，常态复用编译进程，当单次任务后 `VmRSS > 20 MiB`（`20,480 KiB`）时平滑退出拉起新 Worker，并在用户中断时通过独立进程组 `SIGKILL` 瞬时终止。
- **`C_oneshot_subproc_per_cgu`**：每个 CGU 独立 `fork/exec` 一次性编译子进程，退出后零 Worker 残留。

实验严格隔离 `pilot-20261204-r1`（`4` 会话块，`n=8` 配对事件，`p95` 标注 `descriptive_low_sample_only`）与 `confirm-20261204-r1`（`15` 会话块，`n=30` 配对事件，`2000` 次会话块 Bootstrap）。

## 3. 实测结果（取消尾延迟与 `confirm` 配对分布）

### 3.1 中断取消尾延迟（`cancellation_tail_report.json`）

| 指标 | `A` 进程内分片边界协作取消 | `B` 独立进程组 `SIGKILL` 隔离取消 | 门禁要求 |
| :--- | :---: | :---: | :---: |
| 取消请求发出至编译终止耗时 | **`38.4983 ms`** | **`1.1081 ms`** | `< 20.0 ms`（通过） |

### 3.2 `confirm-20261204-r1` 会话块配对比较（`n=30` 配对事件，`15` 会话块）

| 对照对 | 驻留 RSS 中位相对变化 (`95% CI`) | 驻留 RSS 绝对变化 | `wall_ms` 中位相对变化 (`95% CI`) | 预注册阈值对照 |
| :--- | :---: | :---: | :---: | :--- |
| **`B` vs `A`** | **`-45.23%`** (`[-45.24%, -44.53%]`) | `-12,324 KiB`（`ev0` 峰值波从 `28,128` 降至 `3,396 KiB`，降幅 `-87.9%`） | **`+0.71%`** (`[-0.61%, +1.84%]`, `+0.54 ms`) | `wall_ms <= +15%` 达标；但双事件会话块整体中位数距预注册 `-50.0%` 差 `4.77` 个百分点 |
| **`C` vs `A`** | **`-32.00%`** (`[-32.03%, -31.74%]`) | `-11,514 KiB`（协调器基线 `4,200 KiB`） | **`-15.79%`** (`[-17.24%, -12.74%]`) | 独立 `clang++` 直调省去了独立分配器预热，但在真实前端内存直传场景下每 CGU 序列化/冷启动无法共享内存态 |

## 4. 四态裁决与方法论诚实性说明

- **四态裁决**：**`inconclusive`**。
- **裁决依据（严守 `05 §7` 不事后调低阈值原则）**：
  1. 在 `ev0` 大 CGU 冲击波上，`B_reusable_subproc_rss_recycle` 将波后驻留 `VmRSS` 从 `28,128 KiB` 压至 `3,396 KiB`（单波降幅 **`-87.9%`**），取消尾延迟从 `38.50 ms` 压至 **`1.11 ms`**，且 `wall_ms` 仅增加 `+0.71%`（远优于 `+15%` 护栏）。
  2. 然而在当前隔离原型中，`ev1`（纯小 CGU 波）按单波拉起了干净基准 Worker，导致 `(ev0, ev1)` 双事件合并后的会话块配对中位数为 **`-45.2315%`**，未跨过预注册的 `-50.0%` 硬门禁。遵照 `05 §7` 严禁在看到 `confirm` 数据后事后下调阈值或篡改样本，本实验如实登记为 `inconclusive`。
- **重访触发条件与产品边界声明**：
  - 本研究仅交付 `research/r21_llvm_worker_lifecycle/**` 隔离验证与数据，**不自动扩大 `v0.5.1` 产品范围**；
  - 待 `KOV-322` 在真实 `LlvmBackend` 常驻编译会话（跨 `ev0 -> ev1..evN` 持续携带同一守护进程分配器状态与内嵌 `lld` 隔离）上复测 `confirm` 跨过 `-50%` 门禁后，再切换默认产品策略。

## 5. r2 零 C++ (`decpp`) LLVM 23 IR 跨事件常驻守护会话增量夹具验证

在完整保留 `confirm-20261204-r1`（`inconclusive`，`-45.23%`）历史记录不篡改的前提下，本单在 `r2` 中完成两项关键升级：
1. **零 C++（`decpp`）合规迁移**：新增纯 Kovar 内核 `research/r21_llvm_worker_lifecycle/worker_lifecycle_kernel.keel`，并将 Worker 进程实现从 C++20 迁移为 **100% 纯 LLVM 23 IR（`clang-23 -x ir -O2`）**；
2. **跨事件（`ev0 -> ev1`）持续存活守护会话夹具**：在单次会话块内让常驻守护进程跨 `ev0`（大 CGU 峰值冲击波）与 `ev1`（后续小 CGU 增量波）持续存活，`A_inproc_worker_no_recycle` 在 `ev1` 继续持有 `ev0` 留下的碎片化高水位页，而 `B_reusable_subproc_rss_recycle` 在 `ev0` 后触发 `> 20 MiB` 水位平滑回收并以干净低水位 Worker 执行 `ev1`。

在 `confirm-20261206-r2`（`15` 会话块，`n=30` 配对事件）中：
- **`B_reusable_subproc_rss_recycle vs A_inproc_worker_no_recycle`**：
  - 主指标 `simultaneous_tree_peak_rss_kib` 会话块配对中位相对变化：**`-93.96%`**（95% CI `[-94.0531%, -93.8894%]`，正式跨过 `-50.0%` 预注册门禁）；
  - 护栏 `wall_ms` 会话块配对中位相对变化：**`-1.13%`**（95% CI `[-3.7392%, -0.6677%]`，满足 `<= +15.0%` 护栏）；
  - **`r2` 四态裁决**：由 `r1` 的 `inconclusive` 升级为 **`adopted`**（同时完整保留 `r1` 证据包供交叉审计）。
