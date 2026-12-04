# KOV-320 / 321 / 322 / 333 / 334 现有证据核验台账（E0 第 1 步）

- **核验基准时间**：`2026-12-04`
- **GitHub 远端可读快照**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`（`main`）
- **Swarm 局域已合入快照（待推送远端）**：`v0.4.2-decpp @ 8340c9a477cd4677f52cea698d7989adfbfb1b83`（含 `KOV-169 @ d390c465378c`、`KOV-317`、`KOV-318`）
- **不干扰原则**：本次核验严格只读检查源码与工单状态，**未修改任何进行中（`In Progress` / `In Review`）或 `Backlog` 任务**。

## 1. 五项核心关联工单证据三态矩阵

| 工单 | 当前状态 | 可直接复用（已在 `main @ 8bea5cd6` 核实存在） | 待合流（Swarm 局域已进泳道或开放 Draft PR） | 仅设计 / 待实施缺口（不可在研究报告中假定已完成） |
| :--- | :--- | :--- | :--- | :--- |
| **`KOV-320`**<br>v0.5.1 S0 基准与回归报告 | `Backlog` | 1. `include/keel/build/build_timings.hpp`（`keel.build-timings.v1`：8 阶段微秒计时、`cgu_hits/misses`、Chrome Trace 导出）<br>2. `scripts/bench_incremental_monorepo.py`（冷构建 / 叶包正文改动 / 根包签名改动 / 第二 worktree 复用 + `--verify-cache`）<br>3. `kovar-benchmarks@2277df8d`（`stats.py` Welch + Holm-Bonferroni、`abba.py`） | `KOV-317`（`stage1/build_engine.keel`）与 `KOV-318`（`stage1/driver_main.keel`）已在 Swarm 本地合入 `8340c9a4`，待推远端并切 CMake 后重跑全套 S0 | 1. 编译器内建报告尚未区分“真正跳过后端执行的工作”与“仅日志命中”<br>2. 既有脚本未采进程树**同时存活** RSS/PSS 峰值（不可累加各子进程 `ru_maxrss`）<br>3. 既有脚本未报 `st_blocks*512` 物理分配字节、去重 inode、临时空间高水位与 `/proc/<pid>/io` 实际读写字节 |
| **`KOV-321`**<br>v0.5.1 S1 前端发射缓冲与短命内存 | `Backlog`<br>（被 `KOV-320` 阻塞） | 1. `stage1/bmeta.keel`、`stage1/hir_kir.keel`、`stage1/sema_json.keel`（纯 Kovar 序列化现状代码）<br>2. `include/keel/runtime/rt_perf_counters.h`（运行时分配与峰值计数宏、`--track-alloc`） | `v0.4.2-decpp` 与 `v0.4.2-syntax` 波次（`KOV-319` 等进行中）完成后锁定最新前端行号 | 1. 尚未基于 S0 证据锁定高分配热点栈<br>2. 复用有界 `ByteBuf` 流式发射与按批次短命对象即时释放尚未实现 |
| **`KOV-322`**<br>v0.5.1 R1 LLVM CGU 生命周期与进程树预算 | `Backlog`<br>（被 `KOV-320` 阻塞） | `src/codegen/llvm_backend.cpp`（`KEEL_CGU_COUNT` 分片、`-O0` CGU 缓存快路径、`read/write_cgu_cache_index`） | 1. `KOV-24`（Draft PR #105 `e6d64af7`：泛型等价合并与并行 CGU）<br>2. `KOV-342`（`In Progress`：`native/llvm_bridge` 职责台账与 C ABI 头文件） | 1. `LLVMContext` / `Module` / `TargetMachine` 有界队列与生成后即时销毁尚未闭合<br>2. 外层 `--jobs` 与内层 LLVM/LLD 线程的共同进程树预算调度器尚未落地 |
| **`KOV-333`**<br>v0.5.1 C1 Action 输入指纹与跨 worktree 路径契约 | `Backlog` | 1. `include/keel/build/bmeta_bin.hpp` + `src/build/bmeta_bin.cpp`（`KBM2` 确定性二进制信封、`semantic_fingerprint` / `link_fingerprint` 分离、泛型/comptime 正文折叠、`UsedSymbols` 正负向查找）<br>2. `include/keel/build/global_cache.hpp`（`GlobalCacheLayout`、`PathVirtualizer` `/keel-pkg` 与 `/keel-ws`） | 1. `KOV-169`（`d390c465`：`stage1/build_dag.keel`、`build_cas.keel`）与 `KOV-317`（`8340c9a4`）<br>2. `KOV-24`（PR #105：修复仅用符号名/指令数作为 CGU key 的碰撞隐患） | 1. 完整 `ActionInput`（编译器身份、target/ABI、有效编译/检查开关、comptime 闭包）在纯 Kovar 构建引擎中的统一闭合<br>2. 可观察源码路径与诊断路径映射分离及稳定 `miss_reason` 编码 |
| **`KOV-334`**<br>v0.5.1 C2 共享 CAS 单飞、原子发布、取消与 GC 回归 | `Backlog`<br>（被 `320`/`333` 阻塞） | `include/keel/build/global_cache.hpp`（`locks/<2>/<key>.lock` 单飞锁路径与带校验和的 CGU 缓存索引原子写出） | `KOV-27`（Draft PR #69 `b154bca0`：RFC-0009 多盘四区目录规范）与 `KOV-169`（`stage1/build_cas.keel`） | 1. 多订阅者同 key 并发下局部取消隔离<br>2. `staging -> blob -> manifest` 发布与 GC 读者租约竞态回归夹具<br>3. 崩溃锁恢复与同 key 非确定性字节冲突检测 |

## 2. 回馈给 `KOV-320` 的通用测量能力建议（避免重复造平台）

为严格遵守“复用 `KOV-320` 测量能力，不另建第二个基准平台”的边界，`KOV-348` 仅提供极薄 Python 标准库包装脚本 `research/harness/e0_pilot_runner.py` 补齐操作系统层采样，并将以下两项编译器内建需求反馈给 `KOV-320` 后续实施时统一收敛：

1. **内建跳过工作量与未命中原因结构化字段**：建议 `keel.build-timings.v1` 扩展 `actions_eligible`、`actions_skipped_codegen`、`actions_log_only_hit` 及按 `miss_reason` 分类的计数映射，供 `F-01`、`F-03`、`F-10`、`R-20` 直接读取。
2. **统一字段命名对接**：`research/schemas/experiment_record.schema.json` 已按 `KOV-320` 规格固定了 `simultaneous_tree_peak_rss_kib`、`simultaneous_tree_peak_pss_kib`、`os_single_child_maxrss_kib`、`allocated_bytes`（`st_blocks * 512`）、`unique_inode_count` 与 `/proc/<pid>/io` 字段名；`KOV-320` 落地后各研究卡无需更改记录模板即可直接切换数据源。
