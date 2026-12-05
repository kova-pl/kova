# ADR-C3-01：零 VFS 单帧流式 `KBIR` 远程代码生成协议与常驻无状态 Worker（KOV-765）

## 1. 背景与痛点
传统 Bazel RBE 与 `distcc` 针对黑盒命令行编译器设计，每次远程编译必须收集数百个传递头文件或上游元数据并物化远端沙箱目录（VFS Materialization），使细粒度 CGU 的网络上行与磁盘解压耗时远超代码生成本身。

## 2. 核心设计（`include/keel/compile_v3/remote_kbir_rpc.hpp`）
1. **自包含 8B 对齐二进制帧（`KbirRpcRequestHeader` / `KbirRpcResponseHeader`）**：前端本地依据 `std.kbm3` 与最小使用集完成类型推导与标量化后，直接把自包含 `KBIR` 切片经 `TCP_NODELAY` 长连接单帧打给远端 Worker。
2. **零磁盘 VFS 常驻代码生成（`StatelessKbirCodegenEngine`）**：远端 Worker 不挂载源码仓库、不写任何临时文件（`worker_temp_files == 0`），直接对接收缓冲区校验 FNV-1a 64 位摘要并在内存生成机器码流式回传。
