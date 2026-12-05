# ADR-C3-03：预分区确定性虚拟地址簿（GlobalAddressMap）与远端分布式原地重定位并行链接器

- **关联工单**：`KOV-769`
- **总体设计文档**：[编译突破 Phase 3｜云端 Spot 分布式编译、分布式原地重定位链接与零冗余产物架构总体设计](https://linear.app/jihuayu/document/编译突破-phase-3云端-spot-分布式编译分布式原地重定位链接与零冗余产物架构总体设计-aec07c59ef11)
- **核心头文件**：`include/keel/compile_v3/distributed_parallel_linker.hpp`

## 1. 背景与痛点
在万包级超大单体仓库中，即使 100 台远端 Spot Worker 在 1 秒内并发编完所有 `.o`，传统链接阶段仍必须把数 GB `.o` 拉回中心机器，交由单机 `ld.gold` / `lld` 做全局符号表归并与全量重定位——形成**终局单机链接墙（Monorepo Link Wall）**。

## 2. 核心架构设计
1. **轻量 24B 符号段范围头（`SymbolExtentHeader`）与预分区确定性虚拟地址簿（`GlobalAddressMap`）**：
   - 远端 Worker 代码生成完毕后不回传 `.o`，仅先回传 24 字节 `SymbolExtentHeader`；
   - 主控单趟前缀和在微秒级算出每个包的确定性虚拟基址 `vaddr` 与文件偏移 `file_offset`，并预留 64 字节对齐的**增量弹性空洞（Slack Padding，填充 `0xCC INT3` 陷阱）**。
2. **远端原地重定位（`RemoteInPlaceRelocator`）与无锁并行 `pwrite` 合成（`ParallelPwriteImageAssembler`）**：
   - 主控广播轻量 `GlobalAddressMap`，各远端 Worker 在各自内存中并行修补 `REL32 / ABS64` 跨包重定位；
   - 主控接收已重定位完成的定长裸机器码槽位后，零 ELF 解析、无锁并发调用 `pwrite(fd, slot, len, file_offset)` 直写输出映像；
   - 当增量修改某包且新代码体积未超出预留空洞时，所有下游包的 `vaddr` **零漂移**，仅需拉取并 `pwrite` 覆写该包对应的 128B 槽位即可完成增量链接。
