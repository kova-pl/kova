# ADR-F-04：缓存索引事务、恢复日志与按需轻量 Broker 形态裁决

- **关联工单**：`KOV-352`（`https://linear.app/jihuayu/issue/KOV-352`）
- **实验编号与阶段**：`F-04`（Stage A 崩溃与 GC 竞态门禁 + `1/4/16/32` 并发扩展矩阵 + Stage B `pilot` + Stage C `confirm`）
- **关联设计依据**：
  - `01｜共享语义、缓存身份与编译资源基础设计`（`https://linear.app/jihuayu/document/01共享语义缓存身份与编译资源基础设计-9ba587afa8dd`）
  - `05｜研究参考、证据边界与实验登记`（`https://linear.app/jihuayu/document/05研究参考证据边界与实验登记-a476af4e6353`）
- **上游契约关联**：`KOV-97`（统一语义查询与共享构建存储）、`KOV-334`（`v0.5.1 C2` 共享 CAS 并发单飞、原子发布、取消与 GC 故障回归）
- **固定源码审计基线**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`
- **边界声明**：本单交付可替换 `CacheIndexAdapter` 事务协议、实测证据与架构裁决；采纳项由后续对应工程工单实施，**不自动扩入 `v0.5.1` 默认产品承诺**。

## 1. 现状审计与最小 `CacheIndexAdapter` 事务合同

审计 `include/keel/build/global_cache.hpp:40-69,171-194` 与 `src/build/step_dag.cpp:1293-1324` 可知：现有共享缓存采用 `cas/<2>/<digest>`、`ac/<2>/<key>` 与 `locks/<2>/<key>.lock`（POSIX `flock(LOCK_EX)` / Windows `LockFileEx`），并通过同目录临时文件 `chmod(0444)` + 原子 `rename` 发布（`publish_cache_file`）。该布局具备**读路径无锁、零外部数据库依赖**的核心优势，但在多 worktree 并发单飞抢占、崩溃恢复与在线 `keelc cache gc` 交错时缺少三项显式事务契约：

1. **单调栅栏令牌（Monotonic `fence_token`）**：慢速或被取消的旧生产者若在超时后苏醒执行 `rename`，可能覆盖新生产者已发布的 `AC` 记录；
2. **可信提交日志恢复边界（Commit-Journal-Only Recovery）**：暂存 manifest 写入后但未完成提交前崩溃时，恢复流程必须隔离清理孤儿 manifest，绝不允许将其复活为可见命中；
3. **发布租约与世代退役事务（Publication Lease + `retired_generation`）**：GC 与发布者必须共享同一世代边界；一旦租约过期并推进 `retired_generation`，即便磁盘上仍有残留或重写的同名 blob 文件，退役代租约也**绝不能仅凭文件存在性检查重新发布**。

为此，`research/f04_index_tx_broker/index_adapters.py` 将本地缓存索引抽象为统一的五操作契约：`lookup`、`acquire_lease`、`publish`、`recover`、`retire_and_gc`，并在相同持久性与访问序列下对照六种组合（`A/B/C × inproc/broker`）与反例 `X`：

- **`A_loose_index_recoverable`（默认候选）**：保留现有 `ac/<2>/<key>.ac`（8 字节 CRC32 帧头 + 不可变只读文件原子替换）无锁读路径，仅在写路径增加 `flock` 保护的 `fence_token`、CRC32 追加提交日志 `commit_journal.log` 与 `retired_generation` 生命周期校验；
- **`B_sealed_segment_tx_log`**：追加 CRC32 事务日志 + 满阈值（32 条）封口只读段 `segments/seg_*.json` + 截断检查点快照索引；
- **`C_local_sqlite_wal`**：本机 SQLite3 `WAL` 模式（`BEGIN IMMEDIATE` 事务，显式拦截并禁止在 NFS/SMB 网络文件系统运行）；
- **协调拓扑（`inproc` vs `broker`）**：对比进程内直接文件锁/WAL 访问与按需拉起的短生命周期本地 `AF_UNIX` 流式套接字 `ShortLivedUnixBroker`（含运行中重启恢复）；
- **`X_uncoordinated_loose_no_fence`（诊断反例）**：模拟无栅栏令牌、无世代租约的裸原子写，验证故障门禁否决能力。

## 2. Stage A：四阶段崩溃注入与暂停发布者 GC 竞态门禁

完整机器可读结果见 `research/f04_index_tx_broker/concurrency_and_fault_report.json`：

| 故障门禁项 | 注入点与判定准则 | `A` 可恢复松散索引 | `B` 封口段+日志+快照 | `C` 本机 SQLite WAL | `X` 无栅栏裸写（反例） |
| :--- | :--- | :---: | :---: | :---: | :---: |
| `KP1` 暂存 Manifest 后崩溃 | `staging_manifests/` 已落盘但未进提交日志时 kill：`recover()` 必须隔离删除孤儿 manifest，`lookup == None` | 通过（隔离 `1` 个孤儿，零复活） | 通过（隔离 `1` 个孤儿，零复活） | 通过（隔离 `1` 个孤儿，零复活） | **否决（无提交边界）** |
| `KP2` 过期生产者栅栏拒绝时崩溃 | 新生产者已提交 `fence=2`，旧生产者持 `fence=1` 提交并在拒绝点 kill：胜出记录不被回滚或覆盖 | 通过 | 通过 | 通过 | **否决（后写覆盖新记录）** |
| `KP3` 提交日志持久化后、AC 可见前崩溃 | `commit_journal` / WAL 已落盘但可见索引未更新时 kill：`recover()` 仅重放 CRC 有效且未退役提交，恢复可见命中 | 通过 | 通过 | 通过 | **否决** |
| `KP4` AC 可见后、租约释放前崩溃 | 重复执行 `recover()` 幂等清理残留租约，可见记录完整保留 | 通过 | 通过 | 通过 | 通过 |
| `GC_RACE` 暂停发布者 + GC 世代退役竞态 | 发布者写完临时 blob 并持短租约暂停 -> `retire_and_gc` 在同一事务中回收过期租约、推进 `retired_generation` 并清扫孤儿 blob -> 发布者苏醒并重新落盘同名 blob 试图发布：**必须因世代已退役被拒绝** | 通过（`StaleFenceRejectedError`） | 通过（`StaleFenceRejectedError`） | 通过（`StaleFenceRejectedError`） | **否决（发布指向已删/复活代 blob 的悬空 AC！）** |
| 网络盘安全阻断 | `is_network_fs=True` 时禁止运行 WAL 共享内存索引 | 支持降级 | 支持降级 | 通过（显式抛出 `ValueError` 拒绝挂载） | — |

## 3. `1 / 4 / 16 / 32` 并发客户端扩展性与 Stage B/C 配对统计结果

### 3.1 `1 / 4 / 16 / 32` 客户端同序列并发矩阵（含 25% 同键热点争用 + 恢复扫描）

| 变体 | `1` 客户端总耗时 (`ms`) | `4` 客户端总耗时 (`ms`) | `16` 客户端总耗时 (`ms`) | `32` 客户端总耗时 (`ms`) | `32` 客户端读 `lookup` 中位 (`ms`) | `32` 客户端写 `commit p95` (`ms`) | 恢复耗时 (`ms`) | `32` 客户端磁盘实占 (`st_blocks*512`) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`A_loose__inproc`（默认基线）** | **`2.96`** | **`13.02`** | **`55.46`** | **`139.38`** | **`0.082`** | **`42.04`** | `7.08` | `67,743,744 B`（注：XFS 预分配，见 3.3） |
| `A_loose__broker` | `6.87` | `35.73` | `140.53` | `311.33` | `13.790` | `42.03` | `6.21` | `67,743,744 B` |
| `B_segment__inproc` | `4.17` | `23.70` | `100.97` | `238.13` | `9.684` | `56.28` | **`0.58`** | **`106,496 B` (`104 KiB`)** |
| `B_segment__broker` | `8.50` | `42.38` | `187.89` | `403.33` | `21.232` | `51.20` | `0.65` | `106,496 B` (`104 KiB`) |
| `C_sqlite_wal__inproc` | `78.43` | `78.78` | `196.54` | `243.35` | `0.330` | `83.71` | `6.08` | `118,784 B` (`116 KiB`) |
| `C_sqlite_wal__broker` | `83.32` | `291.02` | `1,175.91` | `2,370.77` | `51.179` | `396.70` | `7.76` | `114,688 B` (`112 KiB`) |

### 3.2 Stage C (`confirm-20261204-r1`) 会话分块配对比较（`n=15` 会话块 × `2` 事件 = `30` 配对观测点，`p95` 解锁 `stable_confirm_eligible`）

相对默认基线 `A_loose_inproc` 的 2000 次会话块自助法重采样结果：

- **4 客户端多 worktree 负载（`W1-c4-multi-worktree`）**：
  - `B_segment_inproc`：`wall_ms` 中位变化 **`+90.99%`**（`95% CI [+82.09%, +114.65%]`），磁盘实占降低 `-50.04%`；
  - `C_sqlite_wal_inproc`：`wall_ms` 中位变化 **`+644.81%`**（`95% CI [+584.93%, +691.43%]`）；
  - `A_loose_broker`：`wall_ms` 中位变化 **`+504.13%`**（`95% CI [+488.80%, +516.31%]`）。
- **16 客户端高争用负载（`W2-c16-high-contention`）**：
  - `B_segment_inproc`：`wall_ms` 中位变化 **`+86.89%`**（`95% CI [+79.03%, +94.81%]`），磁盘实占降低 `-99.92%`；
  - `C_sqlite_wal_inproc`：`wall_ms` 中位变化 **`+274.31%`**（`95% CI [+257.09%, +294.55%]`）；
  - `A_loose_broker`：`wall_ms` 中位变化 **`+260.74%`**（`95% CI [+244.97%, +266.31%]`）。

### 3.3 关键实证发现：XFS 追加日志预分配膨胀与检查点截断机制

E0 的 `st_blocks * 512` 真实物理块计量在宿主 XFS 文件系统（`/dev/vdb xfs`）上捕获到一项极有工程价值的底层现象：
- `A_loose` 的 `commit_journal.log` 逻辑内容不足 `20 KiB`，但因多线程反复 `open("ab") + write + close` 且未在检查点截断，触发了 Linux XFS 动态投机预分配（Speculative EOF Preallocation，单文件预留 `64 MiB = 67,108,864 B` 物理块）！
- 反观 `B_segment` 在快照持久化与 `recover()`/`retire_and_gc()` 时对已落盘的 `tx_journal.log` 执行检查点截断归零，立即释放全部 XFS 预分配块，使总磁盘实占稳定在 **`72–104 KiB`**，恢复耗时也从 `7.08 ms` 降至 **`0.58 ms`**。

### 3.4 维护、FFI 与自举成本对比

| 维度 | `A` 可恢复松散索引 + 检查点截断 | `B` 封口段 + 追加日志 + 快照 | `C` 本机 SQLite3 WAL |
| :--- | :--- | :--- | :--- |
| 外部 C/C++ 代码依赖 | **`0 LOC`**（100% 纯 Kovar 可自举） | **`0 LOC`**（100% 纯 Kovar 可自举） | **`~254,000 LOC` C 源码**（违背 `v0.4.2 De-C++` 极薄 C 层原则） |
| FFI 边界与 SDK 体积增量 | 零新增 FFI，`0 KiB` | 零新增 FFI，`0 KiB` | ~22 个 `sqlite3_*` C ABI 绑定，SDK 净增 `~1.15 MiB` |
| 网络文件系统回退 | 同一套代码平滑运行 | 同一套代码平滑运行 | **不支持**（`-shm` mmap 在 NFS/SMB 会损坏，仍需额外维护一套非 WAL 代码） |

## 4. 四态裁决结论与后续建议

| 候选方案 | 四态裁决 | 裁决理由与工程建议 |
| :--- | :---: | :--- |
| **`A_loose_inproc`（现有纯 Kovar 松散校验索引 + 可恢复提交日志 + 世代栅栏 + 检查点日志截断）** | **`adopted`（保留并演进为默认本地索引方案）** | 现有松散校验 `.ac` 布局在 `1/4/16/32` 并发下读 `lookup` 恒定 `0.04–0.08 ms`（无锁只读文件）、总耗时全面快于 `B` 和 `C`；只需补齐本单验证的 `fence_token`、`commit_journal`（仅重放已提交记录、隔离孤儿 manifest）、`retired_generation` GC 事务以及借鉴自 `B` 的**检查点日志截断**（消除 XFS `64 MiB` 投机预分配），即可零外部依赖闭合全部并发与崩溃门禁 |
| **`B_sealed_segment_tx_log`** | **`inconclusive`（暂不替换默认布局，保留为超大规模条目归档备选）** | 在常规多 worktree 规模下每次查快照+段文件比 `A` 无锁直读慢 `~87%–91%`；但其“封口段合并小文件 + 检查点截断日志”机制在单机缓存条目超过 `10^5` 触发 inode 压力时具有明确价值，可通过统一 `CacheIndexAdapter` 接口在未来按需切换 |
| **`C_local_sqlite_wal`** | **`rejected`（否决引入外部 SQLite 依赖）** | 在 `1–32` 客户端实测中总耗时比 `A_inproc` 慢 `1.7x–26x`（未达预注册 `-25%` 净收益门槛），同时引入 `~254K LOC` C 代码、`~1.15 MiB` 体积膨胀，且在网络盘上必须禁用并维护双套代码，净收益为负 |
| **独立短驻 `ShortLivedUnixBroker`** | **`rejected`（否决为纯本地缓存索引单独拉起 IPC Broker）** | 单次本地元数据操作耗时 `< 0.3 ms`，经 `AF_UNIX` 套接字往返与序列化反而带来 `+260% ~ +504%` 延迟膨胀；协调职责应仅在未来已有驻留语义守护进程（`R-21`）复同一进程内存时顺带挂载，不单独为索引启动短驻进程 |

### 复现与核验命令

```bash
python3 research/f04_index_tx_broker/run_f04_experiment.py
python3 research/harness/schema_validator.py
python3 research/harness/analyze_runs.py \
  --record research/runs/F-04/confirm-20261204-r1/experiment_record.json \
  --manifest research/runs/F-04/confirm-20261204-r1/manifest.json \
  --verify-existing research/runs/F-04/confirm-20261204-r1/analysis_summary.json
python3 -m unittest tests/test_kov352_f04_index_tx_broker.py -v
```
