# ADR-C2-07：全仓零重链常驻测试宿主（`kovar test` UDS 热注入与 Arena 故障隔离运行器，KOV-739）

## 1. 背景与痛点
在多包工程执行 `kovar test` 时，传统模式（如 Cargo / Go 默认每包测试二进制）需为受影响的每个包分别拉起链接器（`ld.gold`/`lld`）写出数十兆测试可执行文件并逐个 `fork/exec`，导致单行代码 TDD 回归的大部分耗时消耗在 ELF 链接与磁盘写放大上。

## 2. 核心设计（`include/keel/compile_v2/persistent_test_host.hpp`）
1. **严格 `W^X` 槽位表（`WxCodeSlotTable`）**：每个包槽位持有独立匿名页，热补丁时严格执行 `PROT_READ|PROT_EXEC -> PROT_READ|PROT_WRITE -> memcpy + clear_cache -> PROT_READ|PROT_EXEC`，绝不同时开启 `W+X`，彻底绕过完整链接器调用。
2. **可重置测试沙箱内存岛（`TestSandboxArena`）**：每个测试用例执行前以 $O(\text{used})$ 清零已触达前缀并归零水位线，零堆分配泄漏。
3. **信号陷阱隔离（`sigsetjmp` + `SA_NODEFER`）**：单个测试用例触发断言或信号陷阱时自动回跳至宿主调度循环并记录 `trapped`，常驻 `AF_UNIX` 守护进程 PID 保持存活，继续服务后续增量补丁与反向依赖精准回归。
