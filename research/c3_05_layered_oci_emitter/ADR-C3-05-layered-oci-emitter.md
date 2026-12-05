# ADR-C3-05：编译器原生直出 4 层确定性分层 OCI 容器镜像构建器（`kovar build --emit=oci`）

- **关联工单**：`KOV-768`
- **总体设计文档**：[编译突破 Phase 3｜云端 Spot 分布式编译、分布式原地重定位链接与零冗余产物架构总体设计](https://linear.app/jihuayu/document/编译突破-phase-3云端-spot-分布式编译分布式原地重定位链接与零冗余产物架构总体设计-aec07c59ef11)
- **核心头文件**：`include/keel/compile_v3/layered_oci_emitter.hpp`

## 1. 背景与痛点
现代云原生 CI/CD 流水线中，即使编译器在数百毫秒内完成了增量编译链接，紧随其后的 `docker build` 仍须拉起容器守护进程、将数十兆单体静态可执行文件重新流式 `tar + gzip` 压缩并整层上传至容器镜像仓库——哪怕只改了 1 行业务代码，全部生产 K8s 节点也必须重新拉取完整大镜像层。

## 2. 核心架构设计
1. **按变更频率正交解耦的 4 层确定性架构**：
   - `Layer 0`（`usr/lib/kovar/libkovar_rt.so`）：Arena 运行时底座；
   - `Layer 1`（`usr/lib/kovar/libkovar_std.so`）：40 模块预编标准库冻结层；
   - `Layer 2`（`usr/lib/kovar/libdeps_vendor.so`）：三方锁定依赖层；
   - `Layer 3`（`usr/bin/app_service`，内置 `$ORIGIN/../lib/kovar` `DT_RUNPATH`）：几十 KiB 极薄热业务可执行层。
2. **零外部依赖流式 FIPS 180-4 SHA-256 + 确定性 POSIX `ustar`（`mtime=0, uid=0, gid=0`）**：
   - 编译器后端内存直出符合 OCI Image Spec v1.1 的 `oci-layout`、`index.json`、`manifest`、`config` 与 4 层 `ustar` Blobs；
   - 推送时先按内容寻址 SHA-256 执行 `HEAD` 探活去重，热业务修改时 `Layer 0..2` 100% 恒定命中免传，仅需上传约 `17 KiB` 的 `Layer 3` 与 JSON 清单。
