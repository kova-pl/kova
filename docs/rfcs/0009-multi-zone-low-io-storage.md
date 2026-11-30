# RFC-0009：Debug 多盘四区目录路由与四态物理存储引擎（`loose_mmap` / `immutable_pack` / `stream_bundle` / `virtual_ro_tree`）规范

- **RFC 编号**：0009
- **状态**：Active Draft（设计定稿 · 待实装 · Tracked by [GitHub Issue #68](https://github.com/jihuayu/keel/issues/68)）
- **归属模块**：`keel_build`（`src/build/step_dag.cpp`、`include/keel/build/step_dag.hpp`）、`keel_driver`（`src/driver/driver.cpp`、`src/driver/loader.cpp`）、`stage1/`（`loader.keel`、`keelc_s1.keel`）、`keel_codegen`（`src/codegen/llvm_backend.cpp`）
- **前置与关联文档**：[`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md)（核心设计目标 §一.2 与演进守则 §二.2）、[`docs/keel_v0.1_build_spec.md`](../keel_v0.1_build_spec.md)、[`docs/keel_v0.1_compiler_query_spec.md`](../keel_v0.1_compiler_query_spec.md)、[GitHub Issue #60（跨项目全局缓存）](https://github.com/jihuayu/keel/issues/60)、[GitHub Issue #63（Debug 三层聚合动态快链）](https://github.com/jihuayu/keel/issues/63)、[RFC-0006（`--timings` 构建可观测性）](0006-agent-first-debug-perf-observability.md)

---

## 1. 背景与核心痛点：异构多盘环境与多沙箱并发下的五个 IO 瓶颈

在实际企业研发机、远程开发服务器、超算/集群节点以及 AI Coding Agent 并发沙箱环境中，文件系统的物理拓扑往往并非“整机单一高速本地 NVMe”，而是典型的**异构多分区挂载**：

- **编译目录（源码树）**可能位于 SMB / NFS 远程共享盘、SSHFS / VirtioFS / WSL 跨系统挂载盘、大容量机械硬盘（HDD），或由数十个 `git worktree` / Linux **OverlayFS**（`lowerdir` + `tmpfs upperdir`）并发挂载组成；
- **`$HOME` 目录**在企业与集群环境中经常统一挂载于受配额限制且随机 IOPS 极弱的 NFS / CephFS 网络存储上；
- **本机高速介质**则独立存在于 `/dev/shm`、`$XDG_RUNTIME_DIR` 内存盘（`tmpfs`）或 `/var/tmp`、`/mnt/nvme` 等本机快盘分区；
- **大容量共享归档区**可能挂载在多客户端并发读写的 NAS（NFS / SMB）、OS 层挂载的 WebDAV 目录（`davfs2` / `rclone mount`）或机械盘阵列上。

审计当前 `keelc`（`main` @ `3af626f`）在 Debug 模式下的文件读写链路，所有缓存与中间状态均假设单一散装小文件目录模型，在上述环境下会触发五类严重的性能退化与并发隐患：

1. **目录角色耦合，单一慢盘拖慢全编译管线**：
   - `src/build/step_dag.cpp:2094` 将进程锁 `locks/`、数以万计的 KB 级记录 `ac/` 与 `early/`、散装目标分片 `cas/cgu-*.o`、需 `mmap(PROT_EXEC)` 加载的共享动态库 `rt/` 以及三方包源码 `p/` 全部混置于单一 `$HOME/.cache/keel`；
   - `src/driver/driver.cpp:4507` 硬编码将前端增量状态写入 `<project>/.keel-cache`（未遵循 `KEEL_LOCAL_CACHE_DIR`）。只要 `$HOME` 或项目根目录落在网络盘或机械盘上，高频锁竞争、百次小文件创建改名与链接器随机写便全部压在最慢的存储介质上。
2. **多客户端共享 NFS / SMB 且文件锁不可靠时的四个真实破坏点**：
   - **阻塞 `flock` 挂死或报错退出**：`SingleflightLock`（`step_dag.cpp:2380`、`llvm_backend.cpp:8800`）直接执行 `flock(LOCK_EX)` 且失败即抛异常终止，遇到挂载了 `nolock` 的 NFS 或禁字节锁的 SMB 直接报 `ENOLCK` 中断构建，遇到 `rpc.statd` 异常则阻塞数十秒；
   - **多客户端/多容器临时文件名碰撞**：`publish_cache_file`（`step_dag.cpp:1185`）仅按 `pid + 进程内递增序号` 生成 `.tmp` 文件名，在多容器（普遍为 `pid=1` 或小 PID）并发写共享盘时会打开同一 `.tmp` 互相覆盖写花数据；
   - **缺少 `fsync` 落盘提交栅栏**：写完 `.tmp` 仅调用用户态 `ofstream::flush()` 即执行 `rename`，未触发 NFS `COMMIT`，另一台客户端立即读取新目录项时极易读到全零空洞或半截文件；
   - **冲突回退强删已发布 CAS 对象**：`step_dag.cpp:1198` 在 `rename` 失败时执行 `make_writable + remove + rename`，在 SMB 上触发文件占用报错，在 NFS 上制造 `.nfs*` 幽灵文件并破坏其他客户端正在进行的 `mmap` 读取。
3. **前端启动全仓重读源码与模块导入负向 `stat` 风暴**：
   - `begin_frontend_cache`（`driver.cpp:4521-4532`）每次 CLI 启动均递归遍历项目树并对每个 `.keel` 文件调用 `hash_file_contents` 全文读取计算 BLAKE3（未接入已有的 `WorkspaceHashIndex`）；
   - `src/driver/loader.cpp:116-198` 与 `stage1/loader.keel:180-325` 按多个候选前缀拼接 `.keel` / `.bmeta` 逐次 `stat` 探测，在高 RTT 网络盘上造成大量 `ENOENT` 元数据往返。
4. **CGU 碎文件校验放大与同进程 `LLVM -> lld` 落盘往返**：
   - `src/codegen/llvm_backend.cpp:8643-8835` 在 `-O0` 下单模块最多拆 16 个分片，缓存命中时仍需读取 `.cgu` 清单与 16 个 `.digests` 小文件，并对 16 个 `cgu-*.o`（及 `.dwo`）全文重读重算哈希；同进程 `LlvmBackend` 与嵌入式 `lld::lldMain` 之间通过磁盘临时 `.o` 中转，且 `lld` 默认直接在目标输出路径 `keel-out/bin/` 上执行 `mmap` 随机页回填。
5. **多 Git Worktree 与 OverlayFS 沙箱的复用断层**：
   - Stage-1 加载器与调试位置表仍携带工作树真实路径，破坏跨目录 `.kir` 与 DWARF 字节一致性；
   - Linux OverlayFS 下只要对 `lowerdir` 中的缓存文件做 `O_RDWR` 打开（如加锁）或 `chmod`，内核即触发整文件 **Copy-Up** 写放大；同时不同 OverlayFS 挂载实例的虚拟超级块 `st_dev` 漂移会使基于 `(dev, ino)` 的 `WorkspaceHashIndex` 100% 失效；新建 `git worktree` 也因新 `inode` 与检出时刻 `mtime` 退化为全仓冷读。

---

## 2. 设计目标与非目标

### 2.1 设计目标

1. **源码区零中间写入与极低随机 IO**：Debug 模式下，无论源码位于 NFS / SMB / SSHFS / 机械盘还是 OverlayFS，日常 `keelc check / test / run` 对源码盘实现 **0 次写操作**；`keelc build` 仅在最终交付时执行 **1 次大块顺序流写出**（或同本地盘 CoW `reflink`），将慢盘随机 IO 次数削减 **90%–98%**。
2. **四区目录正交路由与介质自适应存储**：将编译器目录按读写生命周期拆分为 **4 个逻辑分区（Zone 1–4）**，并将逻辑存取接口与 **4 种物理存储方式（`loose_mmap` / `immutable_pack` / `stream_bundle` / `virtual_ro_tree`）** 解耦，允许不同区绑定不同物理盘并各自采用顺应介质物理规律的落盘形态。
3. **多 Git Worktree 与 OverlayFS 沙箱 100% 零拷贝复用**：贯通全链路路径虚拟化（`/keel-ws/<pkg>`），配合只读对齐单包 `immutable_pack`（`O_RDONLY + mmap(MAP_SHARED)`），使单机 10–64 个并发 Agent Worktree 或 OverlayFS 容器共享同一份宿主机内核物理 Page Cache，实现 **0 Copy-Up、0 干净源码重读、0 重复编译**，且保持 `lldb`/`gdb` 源码断点开箱可用。
4. **多客户端共享慢盘 100% 零锁并发安全（Zero-Lock Safety）**：在完全禁用跨机 `flock` / `fcntl`（容忍 `nolock` NFS、SMB 与 OS 挂载的 WebDAV）的前提下，保证多客户端并发读写源码区与共享归档区时**零死锁、零半截脏读、零缓存撕裂与零整包重传写放大**。

### 2.2 明确非目标（克制边界）

- **不在编译器内核自研复杂分布式缓存协议或专有网盘客户端**：所有分区均面向标准操作系统挂载路径（本地盘、`tmpfs`、OverlayFS、NFS、SMB、FUSE/WebDAV 挂载点），通过物理存储格式适配介质特性，不引入驻留协调服务或跨机分布式锁。
- **不在网络盘上做多客户端实时细粒度可变文件共写**：不在 Zone 4 上运行多机共写 SQLite WAL 或原地追加写同一 `.pack` 文件；工作树级高频细碎增量始终收敛于本机 Zone 2 内存盘，跨客户端仅共享不可变整包归档。

---

## 3. 核心架构一：四区目录路由模型（Four-Zone Directory Topology）

编译器将所有文件系统交互严格划分为四个正交分区，彻底解除 `$HOME`、源码树、动态库运行池与大容量共享盘之间的强绑定：

```mermaid
flowchart LR
    Z1["Zone 1: workspace (源码与交付区)<br/>存储方式: virtual_ro_tree<br/>介质: 多 Worktree / OverlayFS / NFS / HDD"]
    ROUTER["keelc 分区路由器 + 全链路虚拟路径<br/>(/keel-ws/pkg · /keel-pkg/name@ver-hash)"]
    Z2["Zone 2: scratch (瞬态热工作区)<br/>存储方式: loose_mmap<br/>介质: /dev/shm · $XDG_RUNTIME_DIR (tmpfs)"]
    Z3["Zone 3: hot_exec (本机热池与 @rpath 执行区)<br/>存储方式: loose_mmap + 只读 base (immutable_pack)<br/>介质: 本机 NVMe SSD / OverlayFS lowerdir"]
    Z4["Zone 4: cold_shared (不可变共享归档区)<br/>存储方式: stream_bundle (零锁顺序整包)<br/>介质: NFS / SMB / 挂载 WebDAV / 大容量 HDD"]

    Z1 -->|"只读批量扫描 + 乐观读栅栏"| ROUTER
    ROUTER -->|"本机 flock / lld 暂存 / 工作树热锚点"| Z2
    Z2 -->|"build 成品 4MiB 顺序流或 reflink"| Z1
    ROUTER <-->|"mmap(PROT_EXEC) 动态库 + 零拷贝 .o"| Z3
    Z4 <-->|"命中整包顺序拉入 / 显式或异步无锁封包写出"| Z3
```

### 3.1 四区职责、生命周期与 `@rpath` 边界

| 分区标识 | 承载内容 | 生命周期与正确性边界 | `@rpath` 与 OS 加载器关系 |
| :--- | :--- | :--- | :--- |
| **Zone 1 `workspace`** | 项目源码树、`keel.mod`/`keel.lock`、`keel-out/` 最终交付产物 | 编译期纯只读（**不再默认向项目树内写 `.keel-cache/`**）；仅 `keelc build` 交付阶段单次顺序写出目标文件 | `keelc run` / `keelc test` 完全不在 Zone 1 生成可执行文件 |
| **Zone 2 `scratch`** | 本机进程间 `Singleflight` 锁文件、`lld` 随机写输出缓冲、`keelc run/test` 瞬态程序、按 `blake3(canonical_ws_root)` 隔离的工作树热状态与增量缓冲 | **纯本机独占、断电即焚**；重启或清理后可由 Zone 3 / Zone 4 无损重建 | 承载 `run` / `test` 瞬态宿主可执行镜像（要求支持本机执行权限） |
| **Zone 3 `hot_exec`** | [Issue #63](https://github.com/jihuayu/keel/issues/63) Debug `L0`（`libkeel_rt_shared` + `std`）与 `L1`（`libkeel_deps_<hash>`）共享动态库、本机热编译缓存，以及可选挂载的只读 `read_only_base_dirs` 列表 | 本机持久热池，受 `hot_max_size`（默认 `4 GiB`）LRU 配额治理；只读基线层永不执行写打开或改权限 | **Debug 可执行文件的 `-rpath` / `$ORIGIN` 唯一指向本区**，彻底规避企业 NFS `noexec` 挂载限制与运行期网络缺页 `SIGBUS` |
| **Zone 4 `cold_shared`** | 单文件化的三方依赖源码包（`deps/*.ksrc`）、封包后的 `L0/L1` 动态库归档（`dylibs/*.kdylib`）与工作区基线整包（`packs/*.kpack`）及分槽指针 `refs/` | 多客户端共享持久归档，**100% Write-Once 不可变、零文件锁**；支持离线/断网退化（不可达时仅降级为本机编译，绝不阻塞主流程） | 动态加载器永不直接映射 Zone 4；命中归档后一次顺序流解入 Zone 3 执行 |

### 3.2 启动期介质自动探测（`statfs` + `rotational`）与慢盘逃逸规则

当分区路径或存储模式设为 `.auto` 时，编译器在每次会话启动时仅对最多 4 个分区根目录执行一次 `O(1)` 文件系统属性探测（Linux `statfs` + `/sys/dev/block/<maj>:<min>/queue/rotational`；macOS `statfs` `MNT_LOCAL`；Windows `GetVolumeInformationByHandleW` / `GetDriveTypeW`）：

1. **识别网络与虚拟共享盘（Remote / FUSE Mount）**：魔数命中 `NFS_SUPER_MAGIC (0x6969)`、`SMB_SUPER_MAGIC` / `SMB2_MAGIC_NUMBER`、`CIFS_MAGIC_NUMBER`、`FUSE_SUPER_MAGIC (0x65735546)`（涵盖 SSHFS、`davfs2`、`rclone mount` WebDAV、VirtioFS）、`V9FS_MAGIC (0x01021997)`（WSL 9P）或 `CEPH_SUPER_MAGIC` / `LUSTRE_SUPER_MAGIC`；
2. **识别叠瓦联合文件系统（OverlayFS）**：魔数命中 `OVERLAYFS_SUPER_MAGIC (0x794c7630)`；
3. **识别旋转机械硬盘（Spinning HDD）**：本机文件系统中块设备 `rotational == 1`；
4. **零配置自动避险路由**：
   - **源码盘位于网络盘 / HDD / OverlayFS 时**：自动禁用项目树内 `.keel-cache`，将工作树级状态路由至 **Zone 2**（优先 `$XDG_RUNTIME_DIR/keel` $\rightarrow$ `/dev/shm/keel-<uid>` $\rightarrow$ 系统本机临时目录）；
   - **`$HOME` 本身位于网络盘（如集群 NFS `$HOME`）时**：自动将 `$HOME/.cache/keel` 降级为 **Zone 4（`stream_bundle` 无锁整包归档区）**，并在本机 `/var/tmp/keel-<uid>` 自动建立 **Zone 3（`hot_exec`）**，确保动态库映射、热编译与文件锁完全脱离慢速 `$HOME`！

---

## 4. 核心架构二：四种物理存储方式（`ZoneStorageFormat`）与二进制规范

上层构建图（`StepDag`）、Stage-1 前端缓存与 `CguObjectCache` 统一面向抽象的 `ZoneStore` 读写，底层按分区介质绑定四种物理存储实现：

### 4.1 `loose_mmap`：散装对齐直映引擎（面向 `tmpfs` 与本机 NVMe）

适配高随机 IOPS、支持原生 `flock` 与可执行映射的本机高速文件系统（Zone 2 与 Zone 3 可写热池）：

- **物理布局**：保留两字符十六进制前缀分桶目录（`cas/<2char>/<blake3>`、`rt/<target_abi>/libkeel_rt_shared.{so,dylib,dll}`、`deps/libkeel_deps_<hash>.{so,dylib,dll}`），省去封包与解包 CPU 开销。
- **消除小文件读放大**：
  - 废除当前 `CguObjectCache::lookup`（`llvm_backend.cpp:8647`）每次命中时对 16 个 `cgu-*.o` 全文重读重算 BLAKE3 的行为，改为直接核对紧凑索引记录中的 `(file_size, mtime_ns)`（全量字节校验仅在 `keelc cache verify` 时执行）；
  - 本机同盘交付可执行产物时优先调用 CoW 克隆（macOS `clonefile`、Linux Btrfs/XFS `ioctl(FICLONE)`、Windows ReFS `FSCTL_DUPLICATE_EXTENTS_TO_FILE`），实现零字节拷贝秒级落盘。

### 4.2 `immutable_pack`：64B 对齐单包零拷贝映射引擎（面向多 Worktree 与 OverlayFS `lowerdir`）

针对多 Git Worktree 共享基线与 Linux OverlayFS 只读 `lowerdir`（严防写打开引发 Copy-Up 与散装文件 `stat` 开销），定义 **`KPK1`（`.kpack`）单文件对齐容器格式**：

```text
+-----------------------------------------------------------------------+
| 0x0000: KPK1 Fixed Header (64 Bytes)                                  |
|   magic = "KPK1" (4B) | version = 1 (2B) | arch_os_id (2B)            |
|   entry_count (4B)    | flags (4B)       | index_bytes (8B)           |
|   data_offset (8B)    | pack_blake3 (32B, 覆盖索引表与数据区全量摘要)  |
+-----------------------------------------------------------------------+
| 0x0040: Sorted Compact Index Table (entry_count * 48 Bytes, 按键升序) |
|   kind: u8 (1=TreeManifest, 2=Bmeta, 3=Ac, 4=Early,                   |
|             5=VirtualKir, 6=AlignedArObj, 7=IfsStub)                  |
|   codec: u8 (0=RawAligned64) | reserved: u16                          |
|   lookup_key_192: [u8; 24] (BLAKE3 前 192 位定长查找键)               |
|   rel_offset: u64 | stored_bytes: u32 | raw_bytes: u32                |
+-----------------------------------------------------------------------+
| data_offset (64-Byte Page/Cacheline Aligned): Read-Only Data Arena    |
|   - [TreeManifest] 排序源码清单: rel_path -> (size, git_oid, blake3)  |
|   - [Bmeta / Ac / Early / IfsStub] 紧凑元数据与动态库符号链接桩       |
|   - [VirtualKir] 虚拟路径归一化后的 Stage-1 KIR 模块快照              |
|   - [AlignedArObj] 冠以 60B BSD/GNU ar 成员头、载荷 64B 对齐的 CGU .o |
+-----------------------------------------------------------------------+
```

**三项核心工程特性**：

1. **零 Copy-Up 与宿主机内核页缓存共享**：编译器对 `immutable_pack` 严格仅执行 **1 次 `open(O_RDONLY | O_CLOEXEC)` + `mmap(nullptr, size, PROT_READ, MAP_SHARED, fd, 0)`**，绝不申请文件锁、绝不调用 `chmod` 或写打开。在单机运行 50 个 OverlayFS Agent 容器时，宿主机 Linux 内核对同一 `lowerdir` inode 复用同一份物理 Page Cache 页表，内存与磁盘 Copy-Up 开销双双为 **0**。
2. **同进程 `lld` 内存切片直链与免散装 `.o` 调试符号自洽**：
   - Linux（ELF `ld.lld`）与 Windows（COFF `lld-link`）在低 IO 模式下默认关闭 `-gsplit-dwarf`（不生成 `.dwo` sidecar），由链接器从 `mmap` 视图（或 Zone 2 内存句柄）直接将 DWARF 合并进输出程序；
   - macOS（Mach-O `ld64.lld`）利用 `AlignedArObj` 预设的标准 `ar` 归档头部，使整个 `.kpack` 同时具备合法静态归档身份，`N_OSO` 调试映射直接记录 `/path/to/base.kpack(cgu-03.o)` 单一路径，彻底解除 `llvm_backend.cpp:9085` 对保留散装临时 `.o` 的依赖，`lldb` 可直接从单包内定位源码行号。
3. **头部轻量动态库符号桩（`IfsStub`，`.ifs` / `.tbd` / `.lib`）**：为 `L0` / `L1` 共享动态库同步生成仅含导出动态符号表的 `8–40 KiB` 接口桩。执行 `keelc build`（无需立即在本机启动子进程）时，`lld` 仅需链接内存中几十 KB 的符号桩即可完成可执行文件构建。

### 4.3 `stream_bundle`：无锁大块顺序流整包引擎（面向 NFS / SMB / 挂载 WebDAV / HDD）

适配高元数据延迟、无随机重写能力（如 OS 挂载的 WebDAV 修改 4 KB 会触发整文件重传 `PUT`）且文件锁不可靠的共享慢盘（Zone 4）：

1. **禁止碎文件与禁止原地追加**：Zone 4 仅存储经 LZ4 / Zstd 流式压缩后的 MB 级不可变整包——包括单文件化的依赖源码归档 `deps/src-<blake3>.ksrc`（消除 `p/` 下解压数千个源码小文件）、动态库归档 `dylibs/l1-<hash>.kdylib` 以及压缩态工作区快照包 `packs/pack-<blake3>.kpack.zst`。
2. **零文件锁幂等原子发布四步协议（Zero-Lock Publish）**：
   - **全程禁调 `flock` / `fcntl`**：单机并发防重仅使用本机 Zone 2 锁；跨客户端罕见同时编译同一未命中归档时，依赖 Keel 确定性构建允许良性幂等重算；
   - **步骤 1（判重短路）**：`stat` 目标哈希路径，若已存在且字节数大于最小包头（64B），直接跳过写出；
   - **步骤 2（CSPRNG 唯一临时流式写）**：在同目录创建 `.<target>.tmp.<128bit_csprng_hex>`（彻底消除多机/多容器同 PID 撞车），使用 `4 MiB` 连续用户态缓冲区**一次性顺序流式写完**；
   - **步骤 3（`fsync` 提交栅栏）**：关闭前强制执行 `fsync(fd)`（Windows `_commit`），确保 NFS 服务端完成 `COMMIT` 落盘后再暴露目录项，根除跨客户端读空洞问题；
   - **步骤 4（幂等转正，严禁强删目标）**：优先尝试 `link(tmp, final) + unlink(tmp)`，不支持硬链接的文件系统（如部分 SMB / WebDAV 挂载）回退 `rename(tmp, final)`。**若返回 `EEXIST`、`EACCES` 或共享冲突且 `stat(final)` 已就绪，判定为另一客户端已抢先发布同一内容寻址包，直接 `unlink(tmp)` 并返回成功，严禁像旧实现那样 `chmod + remove` 删改线上已发布文件！**
3. **无冲突分槽位基线指针（Slot-Sharded Refs）**：
   - 为避免多客户端争抢更新同一个 `latest.json` 产生覆盖丢失，分支快照引用采用每客户端独立槽位文件：`refs/<workspace_fingerprint>/<branch_slug>/<client_short_id>.json`（小于 `512 B`，记录该节点最近发布的 1–2 个 `pack_blake3` 与时间戳）；
   - 读取端一次顺序 `readdir` 读取该分支下最近更新的若干槽位取并集，命中包以 `4 MiB` 顺序流拉入本机 Zone 3 解压为 `immutable_pack` / 动态库后本地高速复用；
   - 日常改代码跑 `build/test` 仅读写 Zone 2 / Zone 3，仅在执行 `keelc cache push`、首次产出新 `L1` 依赖库或开启后台空闲归档（`async_push`）时向 Zone 4 顺序写包；`keelc cache gc` 采用 `48h` 宽限期清理无引用旧包与超时 `.tmp.*`。

### 4.4 `virtual_ro_tree`：全链路虚拟只读源码树与自适应变更引擎（面向 Zone 1）

针对不同底层文件系统的工作树，消除重复扫描、绝对路径污染与并发编辑脏读：

1. **全链路路径虚拟化贯通**：
   - 将 `PathVirtualizer` 从构建图扩展至 Stage-1 `loader.keel`、`.kir` `FILE` 位置指令及 LLVM `DIBuilder`（`DW_AT_comp_dir` 固定为 `/keel-ws/<pkg>`，外部包固定为 `/keel-pkg/<name>@<ver>-<hash8>`）；
   - 编译器诊断输出与运行时故障包按当前工作树根目录实时逆映射，Debug 构建在 Zone 2 自动生成调试器映射脚本（LLDB `settings set target.source-map` / GDB `set substitute-path`），保证跨 Worktree、跨机器复用的二进制可直接源码级单步调试。
2. **按工作树介质自动切换的三路源码指纹感知**：
   - **路径 A（本地多 `git worktree` —— Git Index 免读桥接）**：解析 `.git/worktrees/<wt>/index`（或 `.git/index` v2/v3/v4），凡工作树文件 `(ctime, mtime, size)` 与 Git Index 一致且未落入 Racy 窗口者，直接查表复用 `git_blob_oid -> blake3`（优先匹配基线包内嵌的 `TreeManifest`），**新拉起 `git worktree` 首次构建实现 0 次干净源文件打开读取**；
   - **路径 B（OverlayFS 沙箱 —— `upperdir` 差集直扫 + 免 `dev/ino` 索引）**：识别 `OVERLAYFS_SUPER_MAGIC` 后，持久化 `stat` 索引改以相对路径 `(rel_path, size, mtime_ns)` 为键（免疫挂载间 `st_dev`/`st_ino` 漂移）；若配置或 `/proc/self/mountinfo` 可直访 `upperdir`，编译器直接加载 `immutable_pack` 中的 `TreeManifest`，**仅 `readdir` 遍历 `upperdir` 中的增量改动文件与字符设备 `0:0` whiteout 删除标记**，将启动扫描复杂度从 $O(\text{全仓文件数})$ 压降至 $O(\text{本沙箱修改文件数})$；
   - **路径 C（NFS / SMB / 通用挂载盘 —— 单次 `readdir` 内存目录表 + 乐观读栅栏）**：
     - 启动时对源码树做**单次顺序 `opendir/readdir`**（触发 NFS 目录级 Close-to-Open 属性刷新）建立内存模块路径映射表，`ModuleLoader` 纯内存查表，**0 次负向 `ENOENT` `stat` 探测**；
     - **乐观前后双 `stat` 防撕裂读栅栏（Optimistic Read Fence）**：读取源文件前记录 `(size_1, mtime_ns_1)`，全文读完后立即对同一 `fd` 执行 `fstat` 核对 `(size_2, mtime_ns_2)`；若不一致（说明另一台客户端编辑器正在并发保存），自动退避 `20ms` 重试最多 3 次，零文件锁杜绝读入半截源码；
     - **Racy-Clean `3s` 时间窗**：凡 `mtime` 距当前文件系统时间不足 `3s`（覆盖 NFS 属性缓存窗口与多机时钟微偏）的源文件，强制重读校验一次内容 BLAKE3，杜绝漏编远端刚保存的修改。
3. **最终产物 `tmpfs` 链接 + 顺序流式交付**：执行 `keelc build` 时，`lld` 始终在 Zone 2（`tmpfs`）内完成高频 `mmap` 随机重定位写出；校验摘要变化后，再以 `4 MiB` 缓冲区单次顺序流（或同盘 `reflink`）原子发布至 `keel-out/bin/`。

---

## 5. 配置契约、CLI 接口与构建遥测扩展

### 5.1 多盘分区配置文件与优先级（规避慢速 `$HOME` 阻塞）

为避免 `$HOME` 本身挂在慢速/断连 NFS 上时读取配置卡顿，分区配置按以下无阻塞优先级加载：
`CLI 参数` > `环境变量` > `KEEL_CONFIG 指定文件` > `/etc/keel/zones.keel`（本机级宿主机预设） > `~/.config/keel/zones.keel` > `statfs 自动推导默认值`。

```keel
// /etc/keel/zones.keel 或 ~/.config/keel/zones.keel
.{
    zones: .{
        // Zone 1 源码树策略: .auto | .git_worktree | .overlay | .remote_safe
        workspace_mode: .auto,
        overlay_upper_dir: "", // 可选显式传入 upperdir 开启 O(|Changed|) 差集直扫

        // Zone 2 瞬态热工作区（锁、lld 暂存、run/test 程序、工作树热锚点）
        scratch: .{
            dir: "/dev/shm/keel",
            storage: .loose_mmap,
        },

        // Zone 3 本机热缓存与 @rpath 动态库执行池
        hot_exec: .{
            dir: "/var/tmp/keel-hot",
            storage: .loose_mmap,
            max_size: "6GiB",
            // 可选叠加多个只读 KPK1 基线包或目录（供多 Worktree / OverlayFS 零拷贝共享）
            read_only_bases: [
                "/mnt/overlay_lower/keel-base/main.kpack",
            ],
        },

        // Zone 4 多客户端共享不可变归档区（NFS / SMB / 挂载 WebDAV / 机械盘）
        cold_shared: .{
            dir: "/mnt/nfs_shared/keel-archive",
            storage: .stream_bundle,       // 可选 .auto | .stream_bundle | .immutable_pack
            sync: .pull_and_explicit_push, // .off | .pull_only | .pull_and_explicit_push | .async_push
        },
    },
}
```

### 5.2 环境变量、CLI 命令与 `--timings` 遥测契约

- **快捷环境变量与 CLI 开关**：
  - `KEEL_SCRATCH_DIR`、`KEEL_HOT_CACHE_DIR`、`KEEL_BASE_CACHE_DIRS`（冒号/分号分隔）、`KEEL_SHARED_ARCHIVE_DIR`、`KEEL_IO_PROFILE=auto|local-worktree|overlay|remote-low-io`；
  - `keelc build / run / test --io-profile=<mode>`；
  - `keelc cache seal --out <path.kpack>`：将当前工作区热缓存与 `TreeManifest` 打包为单个 64B 对齐只读 `KPK1` 基线包；
  - `keelc cache push` / `keelc cache pull`：显式在 Zone 3 与 Zone 4 之间无锁同步 `stream_bundle` 归档包。
- **AI Agent 与性能诊断遥测（扩展 RFC-0006）**：
  - `keelc cache info --format=json` 新增 `zones` 数组，输出四个分区的解析路径、文件系统魔数类型、激活的 `storage` 引擎及占用字节；
  - `keelc build --timings --format=json` 新增 `io_stats` 字段：`source_files_total`、`source_files_hashed_full`、`source_stat_calls`、`racy_rechecks`、`optimistic_read_retries`、`zone4_bundle_bytes_pulled` 与 `output_sequential_spill_us`，支撑构建性能门禁精确断言 IO 次数。

---

## 6. 分阶段落地路线与验收门禁

遵循 [`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md) §二「数据驱动优化」与「验证即契约」铁律，分三个独立可验收阶段推进（追踪于 [Issue #68](https://github.com/jihuayu/keel/issues/68)）：

1. **Phase 1（无锁安全修复 + 四区路由与 `tmpfs` 快轨）**：修复 `step_dag.cpp` / `llvm_backend.cpp` 的 4 项无锁并发隐患（本机锁隔离与 `ENOLCK` 降级、128-bit 随机 `.tmp`、`fsync` 栅栏、CAS 幂等跳过不强删 + 源码双 `stat` 乐观重试）；实装 `CacheZones` 四区路径路由与 `statfs`/`rotational` 自动避险；修复 `begin_frontend_cache` 接入 `WorkspaceHashIndex` 与单次 `readdir` 目录索引，消除 `CguObjectCache` 命中全文重读校验，实现 `lld` `tmpfs` 暂存 + `4 MiB` 顺序写回。
2. **Phase 2（全链路虚拟路径 + 多 Worktree / OverlayFS `immutable_pack` 复用）**：贯通 Stage-1 $\rightarrow$ `.kir` $\rightarrow$ LLVM DWARF `/keel-ws/<pkg>` 虚拟根与调试器 `source-map`；实装 `KPK1`（`immutable_pack`）64B 对齐单包映射、`ar` 兼容 `N_OSO` 寻址、Git Index 免读桥接与 OverlayFS `upperdir` 差集扫描。
3. **Phase 3（Zone 4 `stream_bundle` 无锁整包归档与可观测门禁）**：实装依赖包/动态库（含 `IfsStub` 符号桩）/基线包的压缩流式归档、分槽位 `refs/` 无冲突发布、`keelc cache push/pull/gc` 以及 `--timings` `io_stats` 回归门禁测试套件。
