# ADR-E0-SPEC-SHADOW: Keystroke-Pause Speculative Shadow Compilation and Two-Phase UDS Pre-Staging

- **Status**: Proposed (`confirm` validated under `KOV-348` E0 Compilation Research)
- **Experiment ID**: `E0-SPEC-SHADOW` (`confirm-20261205-r1`, `n=30` paired events across `15` session blocks)
- **Parent Layer**: `E0-JIT-COMPTIME` (`ed51fe8`, PR `#163`)

## 1. Breaking the Post-`Ctrl+S` Human Perception Barrier

Even with out-of-process `LLVMJITLink` + `keel_hotpatch_rt` (`KOV-370`, `~3.5 ms` UI hot-reload), compilation previously began *after* `Ctrl+S`. Meanwhile, IDE users naturally pause `60–200 ms` (`LSP textDocument/didChange` debounce window) before pressing `Ctrl+S`. Because `N-10` bounded single-function `ScratchArena` memory to `< 128 KiB` and `N-04` single-function native codegen takes `< 0.4 ms`, the daemon can speculatively compile and pre-stage the edited function *before* `Ctrl+S`.

## 2. Two-Phase UDS Protocol & Oracle Verification (`speculative_shadow_oracle_report.json`)

- **`CMD_STAGE_PREPARE (1)`**: Maps an isolated shadow page (`PROT_READ | PROT_WRITE` -> copy machine code -> `PROT_READ | PROT_EXEC` + I-cache flush) in `keel_hotpatch_rt` tagged with `snapshot_hash`, **without modifying `_Atomic(HotFn) live_fn`**. Any prior uncommitted shadow page is `munmap`'d immediately (`active_wx_pages <= 2`).
- **`CMD_COMMIT_PREPARED (2)`**: Transmits a `16`-byte header `{ cmd, 0, snapshot_hash }` on `Ctrl+S`. If `staged_valid && staged_hash == snapshot_hash`, atomically flips `live_fn` (`memory_order_release`) in **`12.01 µs` (`0.012 ms`)**; if `snapshot_hash` mismatches, returns `ERR_STALE_HASH (21)` with zero state change.
- **Oracle**: Verified `v_initial == 52`, `v_during_uncommitted == 52` while `+99` speculative code was staged, `ERR_STALE_HASH` rejection on mismatched hash, and immediate transition to `87` upon matching `CMD_COMMIT_PREPARED`.

## 3. Confirm-Phase Results (`confirm-20261205-r1`, `n=30` Paired Events)

| Workload | Candidate | vs `A` Post-Save `wall_ms` (`95% CI`) | UDS Critical-Path Bytes | Miss / Memory Guardrail |
| :--- | :--- | ---: | ---: | :--- |
| `E0-SPEC-save-after-pause-hit` | `B_lsp_shadow_sema_on_save_codegen` | **`-78.82%`** (`[-79.40%, -78.19%]`) | `43 B` | `+128 KiB` RSS |
| `E0-SPEC-save-after-pause-hit` | **`C_speculative_shadow_uds_prestage_commit`** | **`-98.23%`** (`[-98.27%, -98.22%]`, **`~12–18 µs`**) | **`16 B` (`-62.79%`)** | `+256 KiB` RSS (`<= 2` W^X pages) |
| `E0-SPEC-last-ms-keystroke-miss` | **`C_speculative_shadow_uds_prestage_commit`** | **`-1.69%`** (`[-2.77%, +1.39%]`, zero penalty) | `43 B` | `0` leaked shadow pages |
