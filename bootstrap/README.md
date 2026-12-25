# Kova Cold-Seed Bootstrap Assets & Compatibility Stubs

## Externalized Portable Bootstrap Seeds

The portable LLVM 23 bitcode (`stage1_seed.bc`, 43.4 MB) and matching CBPIR (`stage1_seed.cbpir`, 32.5 MB) are **not tracked in Git**. They are pinned by exact byte size and SHA-256 digest in [`SEED_MANIFEST.txt`](SEED_MANIFEST.txt) and hosted as immutable GitHub Release assets under the tag `seed_tag`:

- Release: `https://github.com/kova-pl/kova/releases/tag/bootstrap-v0.5.0-ff18886743c95b0df1e4cfa34b23efcac987e548`
- Assets: `stage1_seed.bc`, `stage1_seed.cbpir`, `SHA256SUMS.txt`

### Deterministic Resolution & Offline Cache Order

`scripts/fetch_bootstrap_seeds.py` (invoked automatically by CMake when `KEEL_BOOTSTRAP_FROM_SEED=ON` with the default seed path, and by `scripts/verify_bootstrap.{sh,ps1}`) resolves the pinned seeds in the following order:

1. Explicit `--seed-dir`, `KOVA_BOOTSTRAP_SEED_DIR`, or `KOVA_SEED_DIR` (strict offline mode — zero network requests, fails closed on missing or corrupt files).
2. Local `bootstrap/stage1_seed.{bc,cbpir}` beside `SEED_MANIFEST.txt` (gitignored, supports local offline drops and `scripts/extract_bootstrap_seed.sh`).
3. Pre-populated content-addressed offline cache at `~/.cache/kova/bootstrap-seeds/<bitcode_sha256>/`.
4. Managed local cache (`$KEEL_GLOBAL_CACHE_DIR/seeds/<seed_tag>`, or OS cache dir: `~/.cache/kova/seeds/<seed_tag>` on Linux, `~/Library/Caches/kova/seeds/<seed_tag>` on macOS, `%LOCALAPPDATA%\kova\seeds\<seed_tag>` on Windows).
5. On cache miss, downloads from `seed_url_template` (or `KOVA_SEED_BASE_URL` mirror) with retry, verifies exact byte length and SHA-256 on a temporary file, and atomically places into cache via `os.replace`. Existing corrupt cache files fail closed without silent overwrite.

For manual/airgapped prefetching:

```sh
python3 scripts/fetch_bootstrap_seeds.py --manifest bootstrap/SEED_MANIFEST.txt
# or POSIX shell:
sh scripts/fetch_bootstrap_seed.sh bootstrap/SEED_MANIFEST.txt "$HOME/.cache/kova/bootstrap-seeds/<bitcode_sha256>"
```

## Audit of `bootstrap/*.c` Seed Stubs & Compatibility Shims (20 Files)

All 20 C source files in `bootstrap/` are private to the cold-seed bootstrap link (`kova-seed-boot`, `keel_bootstrap_wait_core`, and `stage1-bin/kova-bootstrap`) and are stripped from final self-hosted binaries by `scripts/gen_backend_rsp.py` and verified absent by `scripts/verify_stage2_no_stage0.py`.

Every file was audited against `llvm-nm --undefined-only stage1_seed.bc` (279 undefined symbols), `runtime/native/*.c`, `std/`, and `cmake/KovaBootstrapSources.cmake`:

| File | Role & Required Link Consumers |
| --- | --- |
| `boot_from_bc.c` | Cold-seed entry driver (`kova-seed-boot`): compiles `verified-seed.bc` via `kova_llvm_bridge` and links `stage1-seed-bin/kova-seed`. |
| `seed_debug_os_stubs.c` | Satisfies 35 undefined symbols in `stage1_seed.bc` (`keel_bytes_*`, `keel_process_capture_*`, `keel_crypto_random_buffer`, etc.) plus 32 runtime/bridge C shims. |
| `seed_fs_cache_stubs.c` | Satisfies 15 undefined symbols in `stage1_seed.bc` (`keel_fs_os_*`, `keel_cap_require`, etc.) plus 18 runtime C shims. |
| `seed_sched_stubs.c` | Satisfies 4 undefined symbols in `stage1_seed.bc` (`keel_vthread_*`) plus 85 runtime/carrier scheduler C shims before `libkova_rt_core.a` is built. |
| `seed_core_compat.c` | Satisfies 3 undefined symbols in `stage1_seed.bc` (`keel_cap_require`, `keel_monotonic_now_ns`, `keel_rt_fatal_trap`) plus 20 runtime core C shims. |
| `seed_mem_stubs.c` | Satisfies 3 undefined symbols in `stage1_seed.bc` (`keel_chunk_mgr_create`, `keel_mem_scoped_alloc`, `keel_stage_mem_trace`) plus 20 runtime allocator C shims. |
| `seed_types_stubs.c` | Satisfies 33 text/buffer/JSON string symbols in `stage1_seed.bc` (`keel_str_value_*`, `keel_buf_*`, `keel_json_*`, `keel_utf8_validate`) before pure-Kova `runtime/types/{text_core,json_strings}.kova` are compiled into `libkova_rt_core.a`. |
| `seed_cancel_stubs.c` | Satisfies `keel_vscope_spawn` in `stage1_seed.bc` plus 13 cancellation/channel runtime C shims. |
| `seed_io_stubs.c` | Satisfies `keel_tcp_close` in `stage1_seed.bc` plus 16 reactor/offload runtime C shims. |
| `seed_rt_core_compat.c` | Satisfies `keel_tcp_connect_addr` in `stage1_seed.bc` plus 12 runtime core/obs/net C shims. |
| `seed_context_compat.c` | Satisfies 5 runtime C cleanup/evidence/trap symbols (`keel_cleanup_*`, `keel_evidence_manager_get`, `keel_trap`) before `libkova_rt_core.a` exists. |
| `seed_carrier_wait_stubs.c` | Satisfies 4 runtime carrier wait-op C symbols (`keel_wait_op_*`) for COFF/ELF/Mach-O seed link. |
| `seed_causal_stubs.c` | Satisfies 4 runtime causal-error C symbols (`keel_obs_record_err_*`, `keel_task_causal_*`). |
| `seed_flight_compat.c` | Linux-only flight-recorder C shims (`keel_obs_flight_*`) referenced by `kova_rt` on Linux before self-hosted `runtime/obs` is built. |
| `seed_wait_stubs.c` | Required fail-fast wait-core C stubs paired with `runtime/sync/wait_core_exports.kova` (enforced by `scripts/pre_merge_deliverable_gate.py`). |
| `seed_cold_stubs.c` | Cold error-storage C shims (`keel_cold_err_*`) referenced by `std/err/err.kova` during `kova-bootstrap` link before `libkova_rt_core.a` is compiled. |
| `seed_sim_stubs.c` | Simulated-storage C shims (`keel_sim_storage_*`) required by `kova_rt` filesystem views during `kova-seed-boot` / `kova-bootstrap` link (asserted by `tests/tooling/test_cmake_cache_hooks.py`). |
| `seed_udp_stubs.c` | Link-only UDP C stubs (`keel_udp_bind_addr`, `keel_udp_send_to_addr`) required by `std/net/udp.kova` during `kova-bootstrap` link before `libkova_rt_core.a` is compiled. |
| `seed_hooks/kova_sl_arm_comutex_uninterruptible.c` | Stackless comutex hook referenced by `runtime/native/` during seed link. |
| `seed_hooks/kova_sl_arm_semaphore_uninterruptible.c` | Stackless semaphore hook referenced by `runtime/native/` during seed link. |

**Conclusion**: All 20 C files are actively required by the current `v0.5.0` cold-seed bootstrap graph (`kova-seed-boot` and `kova-bootstrap` prior to building `libkova_rt_core.a`); none can be safely deleted until the pinned seed is refreshed past the corresponding pure-Kova runtime migrations.
