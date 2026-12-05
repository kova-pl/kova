# ADR-E0-WEB-STAB-PGO：Web 预研外部对抗稳定性加固与 Agent-Driven PGO 编译器注解闭环

- **实验编号**：`E0-WEB-STAB-PGO`
- **关联工单**：`KOV-763`
- **状态**：`Adopted`（`confirm` `n=15` 配对会话 × `2` 事件 = `30` 次盲排对照验证通过）
- **关联设计文档**：[研究：Kovar Web 预研外部对抗场景稳定性实测与 Agent-Driven PGO 编译器注解闭环架构](https://linear.app/jihuayu/document/研究kovar-web-预研外部对抗场景稳定性实测与-agent-driven-pgo-编译器注解闭环架构-bcf8cb05ee37)

## 1. 背景与源码静态审计结论

对 `std/http/server.keel`、`src/runtime/rt_http_tls.c`、`rt/io/{in_flight_op,reactor}.keel` 与 `rt/mem/arena.keel` 的逐行审计与实测定位了 6 项外部对抗场景失稳根因：

1. `std/http/server.keel:222, 247-254`：`http_admit_peers` 缺少最大并发准入信号量，且 `http_serve_exchange` 在 Keep-Alive 每个请求上重复创建/销毁 `3.21 MiB` `ArenaMgr`；
2. `rt/mem/arena.keel:266-307`（实测发现关键退页抖动陷阱）：双峰流量（`8%` `128 KiB` 大载荷）下若每次请求重置时立即调用 `madvise(MADV_DONTNEED)`，会触发内核 `mm->mmap_lock` 争用、跨核 TLB Shootdown 与次级缺页清零风暴——实测吞吐从 `1,259.6k RPS` 跌至 `444.7k RPS`（`wall_ms` 从 `12.70 ms` 暴涨至 `35.98 ms`），`P99.9` 从 `38.25 µs` 恶化至 `168.37 µs`；引入 `quiet_hysteresis = 64` 静默窗口迟滞退页后消除 `99.5%` 的系统调用并在波峰过后 100% 归还冷物理页；
3. `src/runtime/rt_http_tls.c:1084, 1093, 1346`：请求体读取与响应写出在每次 `fill()` / `sendmsg()` 迭代时滑动重置 `deadline_after(wire->idle_ns)`，导致慢速滴灌 `1 B` 的 Slowloris 连接永不超时；
4. `src/runtime/rt_http_tls.c:98-222, 1024-1034`：全局 `http_buf_gate` 互斥锁争用与 `take()` 二次完整报文堆拷贝；
5. `src/runtime/rt_http_tls.c:479, 629-683`：每个托管请求抢占 4~5 次全服单一 `shutdown->mutex`；
6. 传统纯正常流量（Happy-Path）盲式 PGO 将正常工况 `0%` 触发、但外部攻击下高频触发的 `AdversarialWafMiddleware` 打入 `.text.unlikely` 冷段并启用 `-Oz` 尺寸压缩，引发外部对抗场景下比无 PGO `-O3` 更慢的逆优化（吞吐从 `785.4k RPS` 倒退至 `725.7k RPS`，相对 `D` 吞吐崩塌 `-17.74%`）。

## 2. 四候选实测结果摘要（Linux 6.12.105+ x86_64 · LLVM 22.1.8 `clang++` + `ld.gold` ThinLTO）

| 场景与候选方案 | 稳态耗时 `wall_ms`（32k 请求） | 吞吐量 `RPS` | `P50` | `P99` | `P99.9` | `Max` | `confirm` 中位变化（vs A） |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **W1 双峰突发** · `A` 现状预研基线 | `43.24 ms` | `740.1k` | `11.39 µs` | `28.51 µs` | `48.54 µs` | `263.64 µs` | 基线 |
| **W1 双峰突发** · `B` 运行时加固 (`-O3`) | `35.02 ms` | `913.9k` | `9.52 µs` | `21.83 µs` | `44.00 µs` | `1,401.93 µs` | `-18.84%` (`[-19.89%, -18.41%]`) |
| **W1 双峰突发** · `C` 加固 + 盲式 Happy PGO | `23.99 ms` | `1,334.1k` | `6.32 µs` | `16.69 µs` | `40.18 µs` | `319.50 µs` | `-49.65%`（W2 棘轮否决） |
| **W1 双峰突发** · `D` 加固 + Agent-Driven PGO | **`25.72 ms`** | **`1,244.1k`** | **`6.68 µs`** | **`18.49 µs`** | **`39.32 µs`** | **`96.52 µs`** | **`-46.46%` (`[-47.20%, -45.90%]`)** |
| **W2 外部对抗** · `A` 现状预研基线 | `64.74 ms` | `494.3k` | `13.52 µs` | `81.98 µs` | `136.18 µs` | `210.45 µs` | 基线（Slowloris `0/595` 驱逐） |
| **W2 外部对抗** · `B` 运行时加固 (`-O3`) | `40.75 ms` | `785.4k` | `10.91 µs` | `27.55 µs` | `48.43 µs` | `155.35 µs` | `-39.40%` (`[-39.97%, -38.98%]`) |
| **W2 外部对抗** · `C` 加固 + 盲式 Happy PGO | `44.10 ms` | `725.7k` | `11.63 µs` | `31.00 µs` | `49.47 µs` | `82.58 µs` | `-33.24%`（比无 PGO `B` 慢 `8.2%`！） |
| **W2 外部对抗** · `D` 加固 + Agent-Driven PGO | **`36.28 ms`** | **`882.1k`** | **`9.66 µs`** | **`26.66 µs`** | **`47.99 µs`** | **`90.00 µs`** | **`-47.32%` (`[-47.51%, -47.03%]`)** |

## 3. 架构采纳决议

1. **采纳 `include/keel/obs/agent_pgo_advisor.hpp` 四重外部稳定性防护契约**：
   - `AtomicAdmissionGate` 无锁有界准入卸载；
   - `ExchangeProgressGuard` 总交换绝对截止时间 + 最小字节速率下限（`595 / 595 = 100%` 驱逐 Slowloris 慢速连接，占用步数减少 `-89.3%`）；
   - `ShardedDrainTracker<16>` `64 B` 缓存行隔离分片活跃计数（消除每请求 4 次全局互斥锁）；
   - `BimodalConnectionArena` 带静默窗口迟滞（`quiet_hysteresis = 64`）的 `MADV_DONTNEED` 冷页退页机制（常驻内存峰值下降 `-77.8%` 且无 TLB 抖动风暴）。
2. **采纳 `AgentPgoAdvisor` + `StabilityRatchetGate` 编译器注解闭环**：
   - Agent 仅在无语义副作用的 Kovar 编译器注解层（`@hot`、`@cold`、`@inline(.always/.never)`、`@align(64)`、`@no_alloc`、`@no_suspend`）合成补丁；
   - 启用 `AdversarialWarmGuard` 保护正常流量低频但外部对抗高频的防御校验路径免受 `@cold` 冷放逐，并配合双目标去虚化内联（`-icp-max-prom=2`）；
   - 强制所有自动 PGO 补丁通过双工况（常规 + 对抗）吞吐与 `P99.9` 尾延迟棘轮、`cfg_hash` 防腐门禁与 `.text` 体积预算校验。
