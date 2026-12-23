# 研究：FFI 阻塞表闭合后的 `@no_block` 负效应与虚拟栈安全 Off-CPU 采样（KOV-1320 · S3-3）

> 本文使用迁移后的名称 `kova_stack_switch`。原始采样记录中的符号为 `keel_stack_switch`。

## 背景与动机

在协作式协程与系统级 C FFI 混布的运行时中，**协程挂起（`MaySuspend`）** 与 **阻塞底层 OS Carrier 线程（`MayBlock`）** 是两类截然不同的执行效应：前者安全让出执行核，后者在未卸载到阻塞线程池时会直接饿死同核其他就绪任务。但若在标准库与常用 C FFI 尚未建立完整阻塞契约表前贸然启用静态 `@no_block`（叠加 `KOV-1316` 的 `Unknown != No` 铁律），会导致大量合法非阻塞系统调用（如 `O_NONBLOCK` socket、`clock_gettime`）因缺少标注触发假阳性编译报错。

## 核心设计方案

1. **三态 FFI 阻塞分类表（晋级 `@no_block` 的前置条件）**：
   - `FFI_NONBLOCKING`：纯内存或内核保证非阻塞页（`clock_gettime` vDSO、原子指令、`epoll_ctl`）；
   - `FFI_MAY_SUSPEND`：经由 Reactor 托管挂起并让出 Carrier 的异步 I/O；
   - `FFI_MAY_BLOCK_OS_THREAD`：同步磁盘 `fsync`、DNS `getaddrinfo`、未卸载外部 C 库阻塞调用。
2. **`kova_stack_switch` 半态窗口与免锁 Off-CPU 采样安全边界**：
   - 在 `runtime/native/rt_carrier.c` 执行汇编栈切换的 6 条寄存器交换指令窗口内，`RSP`/`RBP` 处于新旧栈交界半态；此外异步信号处理器内调用 `dl_iterate_phdr` 会与动态链接器互斥锁死锁。
   - **安全铁律**：P0 Watchdog 严禁发送 `SIGPROF` 做异步栈展开；v0.6+ Off-CPU 采样仅在 `in_systemstack` 进出边界与 `futex`/`epoll_pwait` 显式埋点处读取已拍平的 `WorkerHeartbeatScalar.async_sites[0..3]`（或 Linux `perf_event_open` 内核态采样 + 离线 `SiteMapManifest` 映射）。

## 影响仓库与写集范围

- `repo:kovar`：`docs/rfcs/no_block_and_offcpu_research.md`、`tests/research/effect_no_block_probe.kova`（**不修改生产编译器默认语法**）。

## 备选方案与否决理由

- **否决方案 A**：立即在 v0.5 开放 `@no_block` 并将所有未标注 `extern "C"` 默认视为 non-blocking。否决理由：违背 `KOV-1316` `Unknown != No` 负契约健全性原则，一次漏标即可静默饿死 Reactor。
- **否决方案 B**：通过 `SIGUSR1`/`SIGPROF` 异步信号在 Worker 线程内跑 DWARF unwind。否决理由：在 `kova_stack_switch` 半态窗口与 `malloc`/`dl_iterate_phdr` 锁持有期间存在确定性崩溃与死锁反例。

## 验收门禁与开放问题

- 在 `tests/research/effect_no_block_probe.kova` 中完成 FFI 三态传播与假阳性率探针验证；待 `runtime/sys` 与 `std/{fs,net,crypto}` 的 `extern "C"` 阻塞标注覆盖率达到 100% 且假阳性率 `< 1%` 后，再提交 `P-KOV-6` 语法晋级提案。
