# ADR-C3-02：Spot 抢占免疫有界负载一致性哈希热池与关键路径 P90 自适应对冲投机调度器

- **关联工单**：`KOV-766`
- **总体设计文档**：[编译突破 Phase 3｜云端 Spot 分布式编译、分布式原地重定位链接与零冗余产物架构总体设计](https://linear.app/jihuayu/document/编译突破-phase-3云端-spot-分布式编译分布式原地重定位链接与零冗余产物架构总体设计-aec07c59ef11)
- **核心头文件**：`include/keel/compile_v3/spot_hedged_scheduler.hpp`

## 1. 背景与痛点
云端 Spot / Preemptible 实例成本仅为按需实例的 20%~30%，非常适合承载无状态 KBIR 代码生成池（`C3-01`），但存在两大固有风险：
1. **随机 Spot 驱逐断连**：节点随时可能收到云厂商 30 秒抢占通知或瞬时断连，传统 RBE 静态哈希/轮询需经历 TCP 超时退避才能重排；
2. **多租户宿主机尾抖动（Noisy Neighbor Straggler）**：单个编译 DAG 往往包含数十至数百个并发 CGU，关键路径上只要有 1 个 CGU 落到 CPU Steal / EBS 突发限速节点（如 28ms 停顿），整次增量构建就会被单个慢节点卡死。

## 2. 核心架构设计
1. **有界负载一致性哈希环（`BoundedLoadConsistentHashRing`, $c = 1.25$）**：
   - 每个 Worker 映射 64 个虚拟节点（SplitMix64 均匀打散），按 `affinity_key` 顺时针定位主副本 `primary` 与次副本 `secondary`（`secondary != primary`）；
   - 当某节点并发队列达到 $\lceil 1.25 \times \text{avg\_load} \rceil$ 时自动顺延至下一健康节点，防止热点倾斜；
   - 收到 `0xDEAD5007` Spot 驱逐帧或连接断开时，原子标记 `draining = true` 摘除节点，仅约 $1/N$ 的哈希键平滑迁移至顺时针后继。
2. **关键路径 P90 自适应对冲投机双发（`SpotHedgedSpeculativeScheduler`）**：
   - 滑动窗口实时统计最近 64 次已完成 RPC 的 `P50 / P90` 微秒耗时；
   - 仅对处于编译 DAG **关键路径（`on_critical_path == true`）** 且超过 $\max(\text{min\_trigger}, P90)$ 仍未返回的请求，向次副本 `secondary` 发起对冲投机请求，使用 `poll()` 双路竞速取最快校验通过的机器码；
   - 严格施加全局对冲预算硬上限 **`max_hedge_ratio = 0.10`（<= 10%）**，杜绝集群级重试风暴。
