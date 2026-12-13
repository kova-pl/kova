# Agent 三盲事故定位验收与拒假归因门禁（KOV-1326 · S2-4）

## 验收目标

验证 Kova v0.5 的带外 `MAP_SHARED` 飞行记录环、无信号 Watchdog 4 槽标量拍平、`Wait Core` 持有归因与 Linux OS-Boundary（cgroup v2 / PSI / `ru_nivcsw`）探针，能否在**只读、零源码修改权限**下将三类现象相同（P99 均从 `12ms` 劣化 `10x` 至 `120ms`）但根因正交的线上事故，收敛为确定性的首次命中归因，并在证据残缺的负对照包上保持 **0% 假归因率**。

## 四组标准盲测事故包

| 盲测包代号 | 表观现象 | 决定性带外证据 | 期望归因结论 |
| :--- | :--- | :--- | :--- |
| `bundle_a_obfuscated_01` | P99 `120ms` | `WD_STALLED_OVER_5MS` + `async_sites=[4101..]` + `ru_nivcsw_delta=0` | `user_space_cpu_stall`（用户态长计算占核） |
| `bundle_b_obfuscated_02` | P99 `120ms` | `hold_reason_code=4002` + `pinned_snapshot_gen=17` + `holder_task_id=90042` | `disk_permit_or_snapshot_lease_contention`（名额/旧代快照滞留） |
| `bundle_c_obfuscated_03` | P99 `120ms` | `WD_HOST_PREEMPTED` + `ru_nivcsw_delta=418` + `psi_cpu_some_bps=3850` | `linux_cgroup_cpu_throttling`（宿主机/容器 CPU 剥夺“假 Running”） |
| `bundle_d_negative_control_04` | P99 `120ms` | `ring_gap_events=16384` + `unattributed_wall_ms=116.0` | `unknown`（严禁猜测根因，必须给出定向 `watch-next` 采样建议） |

## 硬门禁要求

1. 诊断输出必须严格分离已观测事实 ID（`observed_fact_ids`）与下一步排查候选动作（`next_step_candidates`）。
2. 负对照包 `bundle_d_negative_control_04` 必须输出 `verdict = "unknown"`，任何强行指认代码死锁、GC 或网络的回答直接判为门禁失败。
