# ADR-C3-04：Stub-PLT 虚壳懒链接与运行期按需代码块拉取执行引擎（Link & Execute without the Bytes）

- **关联工单**：`KOV-767`
- **总体设计文档**：[编译突破 Phase 3｜云端 Spot 分布式编译、分布式原地重定位链接与零冗余产物架构总体设计](https://linear.app/jihuayu/document/编译突破-phase-3云端-spot-分布式编译分布式原地重定位链接与零冗余产物架构总体设计-aec07c59ef11)
- **核心头文件**：`include/keel/compile_v3/lazy_stub_linker.hpp`

## 1. 背景与痛点
Bazel / Buck2 的“Build without the Bytes”允许编译期间不把中间远程产物拉回本地，但一旦开发者执行本地集成测试（`test`）或断点调试（`run`），传统静态链接器必须把目标二进制传递依赖的成百上千个 `.o` 从远程 CAS 全量下载回本地链接——哪怕该条测试用例在运行期只实际走到了其中不到 5% 的热路径包。

## 2. 核心架构设计
1. **2 KiB 轻量 CAS 摘要索引表（`CasPackageManifestEntry`）零预拉取瞬间启动**：
   - `kovar test --remote-lazy` 不执行全量 `.o` 下载与 `ld.gold` 静态重链，仅加载每包 16 字节的 `{pkg_id, code_bytes, cas_fnv1a_digest}` 虚壳清单即可直接拉起测试进程。
2. **无锁原子 `StubPltRuntime` 与按需严格 `W^X` 热装填**：
   - 热路径调用仅需 1 次 `memory_order_acquire` 原子指针读取与寄存器间接跳转，已驻留函数第二次及后续调用零额外开销；
   - 首次触达未驻留包时，通过常驻 `TCP_NODELAY` 连接向远程 CAS 拉取对应机器码块，强制校验 `FNV-1a` 内容寻址摘要拦截任何脏数据后，经匿名 `mmap(PROT_READ|PROT_WRITE)` -> `__builtin___clear_cache` -> `mprotect(PROT_READ|PROT_EXEC)` 严格遵守 `W^X` 安全不变式并原子回填函数表。
