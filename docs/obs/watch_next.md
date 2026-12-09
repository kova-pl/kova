# Kovar 标量站点 `watch-next` 纯 Kovar 生产取证规范（KOV-397）

## 1. 纯 Kovar 探针核与 G1–G3 原生收口

`KOV-397` 以 100% 纯 Kovar `@repr(.c) @no_suspend` 模块替代已冻结清退的 `runtime/native/rt_obs_stub.c`，原生消除 `KOV-387` 实测暴露的三项协议缺口：

- **`G1`（`max_hits` 原子停机）**：`runtime/obs/lease_kernel.kova` 通过 `rt.atomic` `model_claim_hit_budget` 扣减 `remaining_hits`，扣至 `0` 的同一原子步立即将 `active_site_id` 清零并转入 `Draining`，彻底杜绝并发多交付。
- **`G2`（剩余尝试预算导出）**：`runtime/obs/capture_ring.kova` 与 `compiler/obs_capture_adapter.kova` 原生导出每分片 `remaining_attempt_units` 与 `oldest_readable_seq`（`wire_remaining_attempts_known = true`），精确区分“条件未发生”与“尝试额度耗尽”。
- **`G3`（非静默槽保护与物理页回收）**：存在在途 writer 或 reader pin 时保持 `retirement_pending = 1` 并持续计入池配额，严禁超时强拆；仅在全分片静默后触发 `madvise(MADV_DONTNEED)` / `VirtualFree(MEM_DECOMMIT)` 归还物理页。

## 2. 安全边界与证据/假说分栏

- **32 指令无指针标量 VM（`runtime/obs/pred_vm.kova`）**：编译/提交期静态拒绝 `> 32` 条指令、任意裸指针解引用（`250`）与用户 getter/formatter 调用（`251`）。
- **准入预检与熔断降级**：提交前校验 manifest 白名单站点、默认拒绝敏感站点与 `minimal` 档位；单次求值耗时超阈值自动触发 `breaker_open` 熔断降级并标记 `Partial`。
- **证据与假说分栏**：导出信封强制分离 `observed_evidence_json`（绑定精确 `build_id` / `code_epoch` 的观测样本）与 `diagnosis_hypothesis_note`（明确标注单次命中不构成根因证明）。
