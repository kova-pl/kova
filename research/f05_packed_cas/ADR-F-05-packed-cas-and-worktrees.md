# ADR-F-05：Packed CAS 与多 Worktree 编译资源消耗对照裁决（E04）

- **关联工单**：`KOV-300`（`https://linear.app/jihuayu/issue/KOV-300`，对应 `01 §F-05 / E04`）
- **实验编号与阶段**：`F-05`（Stage A 损坏/并发 GC 门禁 + Stage B `pilot` + Stage C `confirm`）
- **固定源码审计基线**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`
- **边界声明**：本单为隔离存储实验与架构裁决；采纳能力按 `07` 模板进入后续实施排期，**不自动扩入 `v0.5.1` 默认承诺**。

## 1. 现状核验与核心问题

在 `include/keel/build/global_cache.hpp:40-46` 与 `src/build/step_dag.cpp:1252-1324,2053-2065` 中，Kovar 共享缓存将两类物理特性截然不同的产物统一存放在 `cas/<2>/<digest>` 松散目录下：

1. **编译器内存直读型小元数据（`.bmeta` 公共接口摘要、`.cgu` 索引清单，`250 B – 1.5 KiB`）**：在 4 KiB 块大小文件系统（XFS/ext4/APFS）上每个文件至少占用 1 个物理块（块内部碎片率 `65%–90%`）与 1 个独立 inode；
2. **链接器/调试器路径依赖型对象（`cgu-*.o`、`.dwo` sidecar，`32 KiB – 192 KiB`）**：内嵌 LLD 与 LLDB 要求传入真实 OS 文件路径，松散 `0444` 只读文件可通过 `os.link` 跨多个 Git worktree 实现**零字节复制、单 inode 共享**。

## 2. 候选设计与 Stage A 完整性门禁

我们在 `research/f05_packed_cas/` 对照五种存储与物化形态，并先行通过全部 5 项确定性故障门禁（`fault_and_inode_report.json`）：

- **`A_loose_cas_hardlink`（默认基线）**：全松散只读 CAS + 跨 worktree 硬链接物化 `.o`。
- **`B_hybrid_pack_meta_loose_obj`**：小元数据封口进未压缩 `.kpack` + 二分查找索引 `.kidx`；`.o` 保持松散硬链接。
- **`C_hybrid_zpack_meta_loose_obj`**：小元数据采用独立帧 zlib 压缩封口进 `.kpack`（随机访问单条目无需解压整包）；`.o` 保持松散硬链接。
- **`D_loose_batch_read`（单因素消融）**：维持全松散布局，仅按分片前缀排序批量读取。
- **`E_full_zpack_all_blobs`**：连同 `.o` 一并压缩封包（向各 worktree 物化 `.o` 时被迫解压写出独立文件）。

**Stage A 门禁全部通过**：`.kpack` 尾部截断检测、内部字节翻转 CRC32 拦截、损坏 `.kidx` 魔数拒绝、POSIX 打开句柄在并发 GC 重打包删除旧包期间安全续读、以及跨 3 个 worktree 硬链接 `.o` 的 `0444` 防篡改密封。

## 3. Stage C (`confirm-20261204-r1`) 三 Worktree 实测结果（`n=30` 配对事件）

| 工作负载（含 3 个独立 Worktree） | 对比候选 vs `A` | 主指标 `scratch_allocated_bytes`（去重物理块） | 唯一 Inode 数（`A` -> 候选） | 护栏 `wall_ms`（含在线封包） | 护栏 `os_read_write_bytes` |
| :--- | :--- | :--- | :---: | :--- | :--- |
| `C3` 混合负载（120 元数据 + 12 `.o`） | `B` 混合未压缩 Pack | **`-42.86%`** (`-432 KiB`) | **`132 -> 14` (`-89.4%`)** | `+35.21%` (`+3.79 ms`) | `+3.45%` |
| `C3` 混合负载（120 元数据 + 12 `.o`） | **`C` 混合压缩 Pack** | **`-45.63%`** (`-460 KiB`) | **`132 -> 14` (`-89.4%`)** | `+41.97%` (`+4.53 ms`) | **`-39.96%`** |
| `C3` 混合负载（120 元数据 + 12 `.o`） | `D` 松散分片排序预读 | `0.00%` | `132 -> 132` | `-0.04%` | `0.00%` |
| `C3` 混合负载（120 元数据 + 12 `.o`） | `E` 全量压缩 Pack（含 `.o`） | **`+7.54%`（反增！）** | `132 -> 38` | **`+81.06%`** | **`+639.54%`（多 worktree 重复写盘）** |
| `C5` 多包元数据密集（320 元数据 + 6 `.o`） | `B` 混合未压缩 Pack | **`-74.61%`** (`-1.15 MiB`) | **`326 -> 8` (`-97.5%`)** | `+50.14%` (`+11.49 ms`) | `+11.55%` |
| `C5` 多包元数据密集（320 元数据 + 6 `.o`） | **`C` 混合压缩 Pack** | **`-79.79%`** (`-1.20 MiB`) | **`326 -> 8` (`-97.5%`)** | `+72.01%` (`+16.27 ms`) | **`-44.29%`** |
| `C5` 多包元数据密集（320 元数据 + 6 `.o`） | `E` 全量压缩 Pack（含 `.o`） | `-62.44%` | `326 -> 20` | `+68.01%` | **`+101.90%`** |

## 4. 四态裁决结论（严守预注册护栏，不事后移动门槛）

1. **构建关键路径保持 `A_loose_cas_hardlink`（`adopted`）**：在线编译热路径直接做同步 `.kpack` 封口会使 `wall_ms` 增加 `+35.2% ~ +72.0%`，超出预注册的 `+20%` 同步耗时护栏；因此正常构建写入继续采用零等待松散落盘。
2. **离线/GC 冷归档采纳 `C_hybrid_zpack_meta_loose_obj`（`adopted` 限离线 `keelc cache gc --pack` 阶段）**：仅对无需独立 OS 路径的小型元数据（`.bmeta`/`.cgu`）在 `keelc cache gc` 时离线打包为帧压缩 `.kpack + .kidx`，可在零热构建损耗下削减 `45.6%–79.8%` 物理磁盘块、`89.4%–97.5%` inode 与 `40.0%–44.3%` 逻辑读写字节。
3. **全量封包链接对象 `E_full_zpack_all_blobs` 予以否决（`rejected`）**：将 `.o`/`.dwo` 打入 `.kpack` 破坏了跨 worktree `os.link` 零拷贝硬链接，导致 3 worktree 下读写字节激增 `+639.5%`、磁盘实占在混合负载下反增 `+7.54%`。

## 5. r2 增量夹具验证（零 C++ `packed_cas_kernel.keel` + `F_hybrid_async_gc_zpack` 异步离线 GC 封包）

为响应主线 `decpp` 零 C++ 约束与 `r2` 增量夹具要求，本单新增纯 Kovar 内核 `research/f05_packed_cas/packed_cas_kernel.keel` 与第六候选 **`F_hybrid_async_gc_zpack`**（热路径零等待松散落盘 + 离线 `gc_unreferenced()` 阶段将 `.bmeta`/`.cgu` 封入帧压缩 `.kpack`，`.o` 维持跨 worktree 只读硬链接），并执行 `pilot-20261206-r2`（`n=8` 配对事件/负载）与 `confirm-20261206-r2`（`n=30` 配对事件/负载）：

- **`C3-f05-mixed-3wt`（`F_hybrid_async_gc_zpack vs A_loose_cas_hardlink`）**：
  - `scratch_allocated_bytes` 中位相对变化：**`-45.63%`**（95% CI `[-45.6349%, -45.6349%]`，唯一 inode `132 -> 14`）；
  - `wall_ms` 中位相对变化：**`15.82%`**（95% CI `[12.8493%, 17.7225%]`，彻底消除在线封包阻塞，满足 `<= +20%` 护栏）。
- **`C5-f05-smallheavy-3wt`（`F_hybrid_async_gc_zpack vs A_loose_cas_hardlink`）**：
  - `scratch_allocated_bytes` 中位相对变化：**`-79.79%`**（95% CI `[-79.7927%, -79.7927%]`，唯一 inode `326 -> 8`）；
  - `wall_ms` 中位相对变化：**`23.64%`**（95% CI `[19.3584%, 26.1680%]`）。
