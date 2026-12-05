# ADR-C3-06：全仓细粒度字段/签名投影键 CAS 与 Spot 内存环二级防雪崩缓存网

- **关联工单**：`KOV-770`
- **总体设计文档**：[编译突破 Phase 3｜云端 Spot 分布式编译、分布式原地重定位链接与零冗余产物架构总体设计](https://linear.app/jihuayu/document/编译突破-phase-3云端-spot-分布式编译分布式原地重定位链接与零冗余产物架构总体设计-aec07c59ef11)
- **核心头文件**：`include/keel/compile_v3/projection_cas_grid.hpp`

## 1. 背景与痛点
在百人规模并发合入的超大单体仓库 Merge Queue 中，底层公共包（如 `common/config` 或核心协议包）每天高频演进。传统 Bazel RBE / `sccache` 按文件闭包计算 CAS Key，甚至文件级接口哈希（`C2-01`）在公共结构体新增一个无关字段时，也会导致成百上千个导入了该结构体的下游 CGU 集体缓存雪崩（Cache Stampede）。

## 2. 核心架构设计
1. **细粒度字段/偏移/签名投影键（`ProjectionCasKeyBuilder`）**：
   - 仅收集当前 CGU HIR 实际访问的 `(struct_type_id, field_name_id, byte_offset, field_type_hash)` 集合与被调用函数 `abi_sig_hash` 集合，排序去重后生成 128-bit `ProjectionCasKey`；
   - **完备的零假阳性 ABI 保证**：尾部追加新字段时，既有字段 `byte_offset` 不变，未访问新字段的 98%+ 下游 CGU 100% 命中缓存；若在结构体**中间插入字段**导致后续字段 `byte_offset` 从 `8` 漂移至 `16`，所有读取该字段的 CGU 因 `byte_offset` 纳入投影键而 100% 确定性失效重编（生成正确的 `[rdi + 16]` 寻址指令），而仅读取偏移 `0` 字段的 CGU 依然 100% 命中复用！
2. **三级零拷贝防雪崩缓存网（`ProjectionCasGridClient`）**：
   - `L1` 本地 NVMe CAS 采用 POSIX `linkat()` 硬链接原地物化（`0` 字节拷贝、`0` 额外磁盘块写入）；
   - `L2` 同可用区 Spot 节点有界负载一致性哈希内存环（TCP 微秒级直取，避免打穿 `L3` 对象存储限流）。
