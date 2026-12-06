# ADR-F-07：前端缓冲、批量写与对象内存传递的全链路裁决

- **关联工单**：`KOV-354`（对应研究卡：`F-07`）
- **绑定设计版本**：`01-shared-foundation#F-07` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（前端发射热点采用 `B_reusable_bounded_256k` + 多段输出采用 `C_scatter_gather_writev`；`D_memfd_ram_handoff` 在需保留 `.dwo`/`N_OSO` 调试契约或低内存模式下不作为默认）
- **证据目录**：`research/runs/F-07/confirm-20261206-r1/`

## 1. 背景与三本分项账单

- **可被否决的研究问题**：当前热点来自频繁小块系统调用还是磁盘落盘？把对象改为 `memfd` 内存交接是否真的减少总成本，还是仅把磁盘 IO 转嫁为 RAM 占用并破坏调试文件引用？
- **实测三本账（单模块 LLVM 23 IR + DWARF 验证，零 C++）**：
  - 单模块发射系统调用数：`A_unbuffered_small_writes = 99` -> `B_reusable_bounded_256k = 1` -> `C_scatter_gather_writev = 2`。
  - `llvm-dwarfdump-23` 校验 `DW_TAG_subprogram` 与输出源码字节 100% 一致；5 字节分片短写（short write）续传与 `ENOSPC` 临时文件清理零残留（`enospc_orphan_temp_files = 0`）。

## 2. 阶段 C（Confirm 15 会话 × 2 事件 = 30 配对样本）结果

| 对照组合 | `wall_ms` 中位变化 | `wall_ms` 95% CI | `cpu_sys_ms` 中位变化 | 裁决说明 |
| :--- | :--- | :--- | :--- | :--- |
| `B_reusable_bounded_256k` vs `A` | `-70.8933%` | `[-71.1244, -70.7165]` | `-98.9792%` | **主推默认**：固定 256 KiB 复用缓冲消除小块 `write` 开销 |
| `C_scatter_gather_writev` vs `A` | `-61.405%` | `[-61.7271, -61.1771]` | `-98.659%` | **多段写出采用**：免除多节 `.bmeta`/ELF 拼接拷贝 |
| `D_memfd_ram_handoff` vs `A` | `-95.2252%` | `[-95.407, -95.037]` | `-98.3395%` | 仅限无调试文件引用且内存充裕的短命检查路径，非默认 |

## 3. 后续产品 `TaskSpec`

```text
TaskSpec {
  problem_and_user_effect: Eliminate frontend per-record syscall overhead without breaking DWARF/N_OSO object paths
  implementation_commit_base: 8bea5cd6179acd7510cce291e7e3dad055606f1b
  design_document_and_sections: 01-shared-foundation#F-07
  upstream_contract_versions: kovar.research.experiment-manifest.v1
  write_set_and_explicit_non_goals: stage1/emit_buffer.keel (pure Kovar, zero C++); non-goal: forcing in-memory linker on debug builds
  default_algorithm_and_parameters: Reusable 256 KiB slab buffer + POSIX writev (64 iovecs) for multi-section artifacts
  supported_target_and_language_subset: Linux/macOS POSIX + Windows WriteFileGather fallback
  input_output_examples: EmitBufferConfig(262144, 64, true) -> byte-identical artifact
  failure_and_cancellation_semantics: Short-write loop completion + unlink temp staging file on ENOSPC/cancel
  tests_and_failure_injection_cases: 5-byte short-write torture, ENOSPC cleanup, llvm-dwarfdump equivalence
  experiment_id_and_preregistered_thresholds: F-07 (wall_ms <= -10% vs unbuffered, 0 orphan temps)
  rollout_flag_and_rollback: --emit-buffer-kib=256 (0 disables buffering)
  expected_receipt: CapabilityReceipt(id=stage1.reusable_emit_writev, state=experimental)
}
```
