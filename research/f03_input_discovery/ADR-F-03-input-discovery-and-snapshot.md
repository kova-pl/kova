# ADR-F-03：输入发现、受控内容哈希索引与变更提示的正确性和 IO 裁决

- **关联工单**：`KOV-351`（`https://linear.app/jihuayu/issue/KOV-351`）
- **实验编号与阶段**：`F-03`（Stage A 8 类故障注入门禁 + 单因素消融 + Stage B `pilot` + Stage C `confirm`）
- **关联设计依据**：
  - `01｜共享语义、缓存身份与编译资源基础设计`（`https://linear.app/jihuayu/document/01共享语义缓存身份与编译资源基础设计-9ba587afa8dd`）
  - `05｜研究参考、证据边界与实验登记`（`https://linear.app/jihuayu/document/05研究参考证据边界与实验登记-a476af4e6353`）
- **上游契约关联**：`KOV-27`（RFC-0009 四区目录路由）、`KOV-333`（`v0.5.1 C1` 动作输入指纹与跨 worktree 路径契约）
- **固定源码审计基线**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`
- **边界声明**：本实验结论仅交付证据、文件系统支持矩阵与架构裁决；采纳项的产品化改造归属相应工程实施工单，**不自动扩入 `v0.5.1` 产品承诺或静默改写主干默认路径**。

## 1. 现状源码核验与核心问题

对 `jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b` 现有输入哈希与路径虚拟化实现的审计（`include/keel/build/global_cache.hpp:104-169`、`src/build/step_dag.cpp:1325-1382`）确认了四处需要在下一代 `InputSnapshotStore` 中收紧的边界：

1. **缺少 `st_ctim` 与 racy-clean 时间窗防护**：现有 `FileStatKey`（`global_cache.hpp:125-132`）仅记录 `(device, inode, size, mtime_ns)`；在同大小原地覆盖并恢复/落在同一时钟 tick（或 Windows `_wstat64` 1 秒粒度截断，`step_dag.cpp:1363`）时，仅凭四元组会漏检内容篡改并造成错误缓存命中。
2. **`stat` 穿透符号链接且未摘要链接目标**：`stat_file_key`（`step_dag.cpp:1366`）直接调用 `::stat`，未记录符号链接自身的 `lstat` 与规范化目标相对路径，亦未在索引层对跳出工作树的外部链接做统一阻断。
3. **缺少目录级负查找（Negative Lookup）摘要**：当包搜索路径或可选覆盖目录从“文件不存在”变为“新增同名覆盖源文件”时，单文件哈希表无法表达“此前观察到该文件缺席”的负依赖失效。
4. **读源期间并发写入的一致性校验**：`read_whole_file`（`step_dag.cpp:1325-1352`）校验了 `EOF` 与初始长度，但若编辑器在读取中途做等长原地改写，缺少读前/读后双次 `lstat` 一致性比对重试。

## 2. 候选方案与单因素消融设计

所有候选共享同一保守语义前提：**每次动作启动先冻结输入集合与搜索目录列表，内容 SHA-256 与目录成员摘要是唯一缓存身份输入；`stat`、watcher 与 Git 索引仅作为“何时可安全跳过重读字节”的提示。**

- **`A_full_content_hash`（保守默认对照）**：逐目录枚举并对全部正则输入文件执行读前/读后双 `lstat` 校验的全量 SHA-256 计算与负查找目录摘要。
- **`B_controlled_snapshot_event_gen`（受控只读快照 + 事件世代）**：建立内容寻址只读快照副本（`0444` 密封）+ 守护型内容索引 + watcher 事件世代提示；遇到 `IN_Q_OVERFLOW` 或 `20ms` racy-clean 窗口强制重算。**会话耗时与磁盘指标完整计入快照建立与索引落盘成本**。
- **`C_git_object_bridge_verified`（Git 对象桥接 + 逐项工作树未改证明）**：查询 `git ls-files --stage` 与 `git status --porcelain=v1 --untracked-files=all`，对非脏且满足 `mtime_ns/ctime_ns + 20ms < git_index_mtime` 的条目复用已核验的 `git_oid -> sha256` 映射；脏文件、racy-Git 条目或非 Git 目录回退全量哈希。
- **`D_batch_dir_scan_guarded_index`（批量目录扫描 + 守护型内容索引）**：使用 `scandir`（对应 `getdents64`）批量遍历目录消除冗余父路径查找，配合包含 `(dev, ino, size, mtime_ns, ctime_ns, link_target, recorded_at_ns)` 的守护型持久化哈希索引、`20ms` racy-clean 重算窗口与目录级负查找摘要，不额外复制整份只读源文件树。
- **`X_unverified_stat_mtime_only`（诊断性反例对照）**：模拟未加 `ctime`、racy-clean 与 watcher 溢出重检的四元组 `(dev, ino, size, mtime_ns)` 盲信策略，用于验证 Stage A 故障门禁的否决灵敏度。
- **单因素正交消融（严禁三项同改后归因）**：在 `A` 基础上每次仅单独开启一项机制：`ABL_1_batch_dir_only`（仅开批量 `scandir`）、`ABL_2_content_index_only`（仅开守护型内容索引）、`ABL_3_ro_snapshot_only`（仅开只读物理快照副本）。

## 3. Stage A：八类确定性故障注入与双文件系统门禁结果

在真实多 Git worktree 本地 POSIX 环境（`local_posix_ext4_xfs`）与模拟网络文件系统（`simulated_network_nfs_smb`，模拟秒级粗糙时间戳、`ctime` 滞后与通知丢失）上运行共 `80` 组确定性故障用例（外加工作树越界符号链接阻断测试），结果归档于 `research/f03_input_discovery/filesystem_capability_matrix.json`：

| 故障编号与场景 | `A` 全量哈希 | `B` 受控快照+世代 | `C` Git 桥接核验 | `D` 批量目录+守护索引 | `X` 盲信 `stat/mtime`（反例） |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `FI-01` 同大小覆盖且恢复相同 `mtime_ns` | 通过 (`0` 误命中) | 通过（`ctime_ns`/racy 触发重算） | 通过（Git dirty + `ctime` 重算） | 通过（`ctime_ns`/racy 触发重算） | **否决（漏失效，产生陈旧摘要误命中！）** |
| `FI-02` 读取中途并发编辑改写 | 通过（双 `lstat` 重试） | 通过（双 `lstat` 重试） | 通过（双 `lstat` 重试） | 通过（双 `lstat` 重试） | 通过 |
| `FI-03` 临时文件写入后原子 `rename` | 通过 | 通过（`ino` 变化失效） | 通过 | 通过（`ino` 变化失效） | 通过 |
| `FI-04` Watcher 队列溢出丢事件 + 同 `mtime` 改写 | 通过 | 通过（`overflow` 强制全树复核） | 通过 | 通过（不依赖盲信事件流） | **否决（盲信旧世代，产生误命中！）** |
| `FI-05` 删除后重建新文件 | 通过 | 通过 | 通过 | 通过 | 通过 |
| `FI-06` 符号链接改指同目录另一目标（目标自身未改） | 通过 | 通过（`lstat`+`readlink` 摘要变化） | 通过（`120000` 模式不走盲信） | 通过（`link_target` 摘要变化） | 通过 |
| `FI-07` 大小写折叠与 Unicode NFC/NFD 同形异码冲突 | 通过（生成碰撞诊断并入摘要） | 通过 | 通过 | 通过 | 通过 |
| `FI-08` 缺失可选覆盖文件突然出现（负依赖失效） | 通过 | 通过（目录成员摘要变化） | 通过 | 通过（目录成员摘要变化） | 通过 |
| **模拟网络盘（`simulated_network_nfs_smb`）全部 8 项** | 通过 | **自动降级为 `A`，`0` 误命中** | **自动降级为 `A`，`0` 误命中** | **自动降级为 `A`，`0` 误命中** | **否决（2 项误命中）** |

此外，指向工作树根目录外部的符号链接（`escaped.kova -> ../outside_secret.kova`）被 `_resolve_confined_entry` 100% 确定性拦截（`symlink_escape_outside_worktree`）。**反例 `X` 因违反“零错误命中”硬门槛在 Stage A 即被一票否决。**

## 4. 单因素消融归因与 Stage B (`pilot`) / Stage C (`confirm`) 统计结果

### 4.1 单因素正交消融（`C5` 多包工作区：6 包 96 文件，源码总量 `2.36 MB`）

| 变体 | 开启的单因素 | 冷启动耗时 (`ms`) | 冷启动 `metadata_ops` | 单文件编辑热发现耗时 (`ms`) | 热发现读字节 (`B`) | 热发现 `metadata_ops` | 快照/索引额外磁盘占用 (`B`) |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `A_full_content_hash` | 基线（全关） | `4.87` | `398` | `4.79` | `2,364,948` | `398` | `0` |
| `ABL_1_batch_dir_only` | 仅批量 `scandir` | `4.69` | `302` (`-24.1%`) | `4.61` | `2,364,949` | `302` (`-24.1%`) | `0` |
| `ABL_2_content_index_only` | 仅守护内容索引 | `5.02` | `398` | `1.55` (`-67.7%`) | `24,667` (`-98.96%`) | `208` (`-47.7%`) | `16,384` (`16 KiB`) |
| `ABL_3_ro_snapshot_only` | 仅只读物理快照副本 | `12.49` (`+156.4%`) | `398` | `6.29` (`+31.3%`) | `2,364,951` | `398` | `2,781,184` (`2.65 MiB`) |
| `D_batch_dir_scan_guarded_index` | `ABL_1` + `ABL_2` | `4.68` | `302` | **`1.05` (`-78.1%`)** | **`24,673` (`-98.96%`)** | **`112` (`-71.9%`)** | **`16,384` (`16 KiB`)** |
| `B_controlled_snapshot_event_gen` | `D` + `ABL_3` + 事件世代 | `12.07` | `302` | `2.71` | `24,674` | `112` | `2,797,568` (`2.67 MiB`) |

**归因结论清晰无歧义**：读源字节暴降 `-98.96%` 完全来自**守护型内容索引（`ABL_2`）**；元数据系统调用进一步从 `208` 压到 `112` 来自**批量目录 `scandir`（`ABL_1`）**；而每次在本地额外落盘密封只读源文件副本（`ABL_3`）不仅占用 `2.65 MiB` 额外空间，还因写盘与 `chmod(0444)` + `rename` 把冷建仓耗时拉高了 `2.5` 倍。

### 4.2 Stage B (`pilot`) 与 Stage C (`confirm`) 会话分块配对比较（含冷初始化建快照总成本）

严格分离 `pilot-20261204-r1`（每负载 `4` 个会话块 = `8` 事件对，`p95` 自动标记为 `descriptive_low_sample_only`，仅用于校准预算与冻结参数）与 `confirm-20261204-r1`（每负载 `15` 个独立会话块 × `[ev0 冷初始化+热空跑, ev1 单文件编辑]` = `30` 个配对观测点，`p95_estimate_status = "stable_confirm_eligible"`，采用 `2000` 次会话块自助法重采样计算 95% 置信区间）。以下为 `confirm-20261204-r1` 相对 `A_full_content_hash` 的实测结果：

| 工作负载 | 对比候选 vs `A` | 主指标 `os_read_bytes` 中位变化（95% Block CI） | 护栏 `wall_ms`（含建快照成本）中位变化（95% Block CI） | 护栏 `scratch_allocated_bytes` 中位增量 | 错误失效率 |
| :--- | :--- | :--- | :--- | ---: | :---: |
| `C2`（25 文件，`~410 KiB`） | `B` 受控快照+世代 | `-72.99%` (`[-72.99%, -72.99%]`) | **`+126.67%` (`[+78.29%, +157.52%]`)**（建快照写盘拖累） | `+526,336 B` (`514 KiB`) | `0 / 30` |
| `C2`（25 文件，`~410 KiB`） | `C` Git 桥接核验 | `+0.50%` (`[+0.48%, +0.52%]`)（触发 `ctime` racy-Git 保护重算） | **`+220.91%` (`[+213.16%, +227.86%]`)**（`git` 子进程开销） | `0 B` | `0 / 30` |
| `C2`（25 文件，`~410 KiB`） | **`D` 批量扫描+守护索引** | **`-72.99%` (`[-72.99%, -72.99%]`)** | **`-21.96%` (`[-32.22%, +74.18%]`)** | **`+4,096 B` (`4 KiB`)** | `0 / 30` |
| `C5`（96 文件，`~2.36 MB`） | `B` 受控快照+世代 | `-74.48%` (`[-74.48%, -74.48%]`) | **`+42.96%` (`[+31.71%, +44.51%]`)**（违背耗时护栏） | `+2,783,232 B` (`2.65 MiB`) | `0 / 30` |
| `C5`（96 文件，`~2.36 MB`） | `C` Git 桥接核验 | `-66.86%` (`[-68.43%, -66.08%]`) | **`+5.67%` (`[+3.99%, +7.43%]`)** | `0 B` | `0 / 30` |
| `C5`（96 文件，`~2.36 MB`） | **`D` 批量扫描+守护索引** | **`-74.48%` (`[-74.48%, -74.48%]`)** | **`-40.14%` (`[-41.58%, -30.74%]`)** | **`+16,384 B` (`16 KiB`)** | `0 / 30` |

## 5. 四态裁决结论、文件系统能力矩阵与回退策略

| 候选方案 | 四态裁决 | 裁决依据与适用边界 |
| :--- | :---: | :--- |
| **`D_batch_dir_scan_guarded_index`** | **`adopted`（采纳为本地可证文件系统默认机制）** | Stage A 全部 8 类故障零误命中；`confirm` 阶段在 `C2`/`C5` 上将读源字节稳定削减 `-72.99%` / `-74.48%`（远超 `-50%` 预注册门槛），且在计入冷建索引成本后仍将 `C5` 发现耗时缩短 `-40.14%`，额外空间仅 `4–16 KiB` |
| **`A_full_content_hash`** | **`adopted`（采纳为强制保守回退底座）** | 在所有无法证明 `stat/ctime` 不变性的环境（NFS/SMB/SSHFS/FAT32/虚拟共享卷）或遇到 racy-clean / 索引校验失败时，作为唯一无条件正确回退路径 |
| **`B_controlled_snapshot_event_gen`** | **`rejected`（否决全量物理只读文件副本作为默认路径）** | 虽然长期热循环读源字节与 `D` 相同，但计入建立物理只读副本的写盘成本后，短会话 `wall_ms` 倒退 `+42.96% ~ +126.67%` 且磁盘占用翻倍；仅保留内存态 watcher 世代作为后续常驻进程（`R-21`）的可选脏路径窄化提示，不复制物理源文件树 |
| **`C_git_object_bridge_verified`** | **`rejected`（否决作为本地常规增量主路径）** | 为证明工作树逐项未改及防范 racy-Git（`st_ctime_ns >= .git/index mtime`），拉起或扫描 Git 索引在中小工作区带来 `+5.67% ~ +220.91%` 延迟开销，性价比全面劣于 `D` |
| **`X_unverified_stat_mtime_only`** | **`rejected`（因正确性否决）** | 在 `FI-01`（同大小同 `mtime` 覆盖）与 `FI-04`（watcher 溢出）下产生陈旧缓存误命中；后续升级现有 `WorkspaceHashIndex`（`global_cache.hpp:125`）时必须补齐 `ctime_ns`、20ms racy-clean 窗口、Windows 100ns `FileBasicInfo + FileId_128`、受限 `readlink` 摘要与目录负查找摘要 |

### 复现与核验命令

```bash
python3 research/f03_input_discovery/run_f03_experiment.py
python3 research/harness/schema_validator.py
python3 research/harness/analyze_runs.py \
  --record research/runs/F-03/confirm-20261204-r1/experiment_record.json \
  --manifest research/runs/F-03/confirm-20261204-r1/manifest.json \
  --verify-existing research/runs/F-03/confirm-20261204-r1/analysis_summary.json
python3 -m unittest tests/test_kov351_f03_input_discovery.py -v
```
