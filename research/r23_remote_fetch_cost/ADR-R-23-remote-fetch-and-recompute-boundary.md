# ADR-R-23：远程取回、双偏移空间续传、压缩与本地重算净成本边界（`KOV-380`）

- **状态**：`Adopted`（研究层采纳 `D_cost_aware_hybrid_selector` 净成本选择规则与双偏移空间续传协议；不自动扩大 `v0.5.1` 产品范围，且显式排除远程执行 RBE 与分布式 ThinLTO）
- **关联工单**：`KOV-380`（`R-23`）
- **关联设计文档**：`04`（LLVM 层加速、远程缓存与安全治理设计）、`05`、`07`、`08`
- **基线源码修订**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 背景与源码审计基线

审计 `src/build/manifest.cpp` 与 `src/build/step_dag.cpp` 当前状态（见 `content_ref_and_protocol.json`）：

1. **`src/build/manifest.cpp:475-484`**：`WorkspaceManifest` 目前仅解析 `remote_cache { url = "grpcs://...", mode = ... }` 配置字段，尚未向 `ActionCache` 注入任何网络传输层。
2. **`src/build/step_dag.cpp:1254-1262, 1301-1330, 1955-2069`**：`ActionCache::run_keyed` 为纯本地 CAS 读写，依赖 `read_cas` 的完整内容摘要校验与 `publish_cache_file` 的同目录临时文件 + `chmod 0444` + 原子 `rename` 发布。

接入远程缓存前必须回答两个核心问题：① 断点续传与压缩流如何避免未压缩/压缩字节偏移混用与缓存污染？② 何时远程拉取反而比本地重算更慢？

## 2. 冻结协议契约与 Stage A 七项故障降级门禁

`research/r23_remote_fetch_cost/remote_transport_fixture.py` 在真实 TCP HTTP/1.1 回环套接字上冻结并验证了以下协议不变量（详见 `fault_and_resume_report.json`）：

1. **`ContentRef` 与能力协商**：绑定 `(namespace, digest_alg, uncompressed_sha256, uncompressed_size_bytes, artifact_class)`，通过 `GET /v1/capabilities` 协商编码与续传能力。
2. **双偏移空间严格隔离（禁止混用字节偏移）**：
   - `encoding = identity` 必须声明 `X-Kovar-Offset-Space: identity_uncompressed` 与 `If-Range: "id:<uncompressed_sha256>"`；
   - `encoding = zlib` 必须声明 `X-Kovar-Offset-Space: representation_wire` 与 `If-Range: "rep:zlib:<wire_sha256>:<wire_len>"`；
   - 混用偏移空间直接返回 `HTTP 400` 并安全回退本地重算（`F4` 通过）；服务端重编码导致表示层 `ETag` 轮换时，客户端自动丢弃半程缓冲重新拉取完整流（`F3` 通过）。
3. **零污染发布与确定性本地重算降级**：断流 `206` 续传（`F1`/`F2`）、单比特位翻转损坏（`F5`）、服务端超时挂起（`F6`）及跨 `namespace` 隔离未命中（`F7`）7 项注入全部通过，未通过完整未压缩摘要与长度校验的数据绝不进入本地 CAS（`corrupt_cas_blobs_published = 0`），100% 退回本地 `clang-23` 重算成功。

## 3. `confirm-20261204-r1` 净成本边界配对实测（每场景 `15` 会话块，`n=30`）

对照 `A_local_recompute_only`（纯本地编译）、`B_always_remote_identity`（无条件未压缩拉取）、`C_always_remote_zlib`（无条件压缩拉取）与 `D_cost_aware_hybrid_selector`（净成本边界选择器：`< 64 KiB` 且 `RTT >= 25 ms` 直接走本地重算，其余评估预测传输+解压成本 `< 0.85 * T_local` 后走 `zlib` 远程取回）：

| 工作负载场景 | 对照方案 vs `A` 本地重算 | `wall_ms` 中位相对变化 (`95% CI`) | `wall_ms` 绝对变化 | 远程网络传输字节 (`os_read_bytes`) |
| :--- | :--- | :---: | :---: | :---: |
| **`R23-small-cgu-wan-25mbps-80ms`**<br>（`2,464 B` 小 CGU `-O0`，本地约 `16.6 ms`） | `B_always_remote_identity` | **`+393.42%`** (`[+380.94%, +404.64%]`) | `+65.53 ms` | `2,464 B` |
| 同上 | `C_always_remote_zlib` | **`+389.40%`** (`[+376.14%, +400.69%]`) | `+64.91 ms` | `527 B` |
| 同上 | **`D_cost_aware_hybrid_selector`** | **`-1.11%`** (`[-7.10%, +4.70%]`) | **`-0.17 ms`** | **`0 B`**（自动绕开 WAN RTT 陷阱） |
| **`R23-large-bundle-ci-200mbps-12ms`**<br>（`98,848 B` 大产物 `-O2`，本地约 `691 ms`） | `B_always_remote_identity` | **`-97.46%`** (`[-97.49%, -97.43%]`) | `-673.69 ms` | `98,848 B` |
| 同上 | `C_always_remote_zlib` | **`-98.01%`** (`[-98.04%, -97.96%]`) | `-677.33 ms` | `4,865 B`（较未压缩省 `-95.1%` 流量） |
| 同上 | **`D_cost_aware_hybrid_selector`** | **`-98.02%`** (`[-98.04%, -98.01%]`) | **`-676.94 ms`** | **`4,865 B`** |

## 4. 裁决结论与边界声明

1. **采纳 `D_cost_aware_hybrid_selector` + 双偏移空间续传协议**：同时跨过两项预注册门禁（大产物 CI 耗时降低 `-98.02% <= -40%`，小 CGU WAN 耗时变化 `-1.11% <= +10%`），彻底消除小粒度增量编译在跨地域高 RTT 网络下盲目查远程导致的近 `5x` 负优化。
2. **明确范围边界**：本实验不涉及远程执行（RBE）与分布式 ThinLTO；多租户 CI 写权限与隔离推广交由下游 `KOV-385`（`R-28`）验证。

## 5. r2 零 C++ (`remote_cost_selector_kernel.keel`) 与 EWMA 故障熔断增量夹具验证

在 `r2` 增量夹具中，本单新增纯 Kovar 内核 `research/r23_remote_fetch_cost/remote_cost_selector_kernel.keel`，将本地重算调用统一迁移为零 C++ `/home/spark/.local/llvm-23/bin/clang-23 -x ir`，并新增第 8 项故障注入门禁 **`F8_ewma_rtt_drift_circuit_breaker_fallback`**（当连续远程传输故障 `>= 2` 次或 EWMA RTT 突增越过净成本阈值时，选择器自动熔断切换至本地重算），完成 `pilot-20261206-r2`（`n=8` 配对事件/负载）与 `confirm-20261206-r2`（`n=30` 配对事件/负载）：

- **`R23-small-cgu-wan-25mbps-80ms`（`D_cost_aware_hybrid_selector vs A_local_recompute_only`）**：
  - `wall_ms` 中位相对变化：**`+4.02%`**（95% CI `[-1.4122%, +8.2657%]`，满足 `<= +10.0%` 护栏，远程传输 `0 B`）。
- **`R23-large-bundle-ci-200mbps-12ms`（`D_cost_aware_hybrid_selector vs A_local_recompute_only`）**：
  - `wall_ms` 中位相对变化：**`-98.07%`**（95% CI `[-98.1001%, -98.0526%]`，满足 `<= -40.0%` 门禁）。
