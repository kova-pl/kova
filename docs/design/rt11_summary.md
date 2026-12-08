# RT-11 observation C-runtime migration

Starting revision `55492472`; measured after `8c23d7dd` on
`feat/v045-rt11-dec-obs-io`.

## C runtime LOC

| Inventory | Before | After | Change |
| --- | ---: | ---: | ---: |
| `runtime/native/rt_obs_stub.c` | 1,428 | 1,225 | −203 |
| `runtime/abi/include/keel/runtime/rt_obs_stub.h` | 456 | 434 | −22 |
| `runtime/native/rt_host_os.c` | 842 | 843 | +1 |
| **All C sources** | **33,199** | **32,997** | **−202** |
| Private headers and includes | 1,006 | 1,006 | 0 |
| Public headers | 5,042 | 5,020 | −22 |
| **Combined runtime** | **39,247** | **39,023** | **−224** |

## Deleted C surface

- Exported daemon helpers: `keel_obs_audit_append`,
  `keel_obs_install_stop_signals`, and `keel_obs_stop_requested`, including
  the Windows fallback stubs and the POSIX stop-signal handler.
- Exported predicate ABI: `keel_obs_pred_verify` and `keel_obs_pred_eval`.
  The private stub helpers remain because the live C `keel_obs_emit` path still
  evaluates plans internally; `rt.obs.pred_vm` is the public evaluator.
- Audit internals: `audit_complete_length`, `audit_file_size_allowed`,
  `audit_change_size`, `audit_truncate`, and `audit_append_locked`.
- Stage-1 helper `obs_server_audit_append`; daemon startup-audit assumptions;
  C-only predicate, audit, fork, file-limit, signal, and shutdown tests.

## Seed-pinned surface retained

`bootstrap/stage1_seed.bc` still imports `keel_obs_uds_identify`,
`keel_obs_uds_exchange`, and `keel_rt_host_audit_write`. The first two remain
in `rt_obs_stub.c`; the audit writer remains for `compiler/host_obs_cli.keel`.

The residual C observation engine remains because B12, the mTLS fixture, the C
runtime tests, the Windows transport, and the pinned UDS client still call it:
`keel_obs_wire_crc32`, `keel_obs_init`, `keel_obs_destroy`,
`keel_obs_worker_tick`, `keel_obs_emit`, `keel_obs_health`,
`keel_obs_request`, `keel_obs_listen`, `keel_obs_serve_once`,
`keel_obs_uds_identify`, and `keel_obs_uds_exchange`.

`rt_mem_legacy.c` (272 lines) and `rt_types_legacy.c` (134 lines) were audited
and retained because their exports still have seed, Stage-1, stdlib, runtime,
or test callers.

## Verification

Release build on macOS arm64 with pinned Stage-0 `v0.4.3`, in an isolated
temporary build directory. The pinned seed archive matched `bootstrap.lock`.

- CTests passed: `keelc_rt_obs_stub_tests`, `keelc_rt_obs_event_ledger`,
  `keelc_obs_capture_integration`, `keelc_obs_agent_stream_tests`,
  `keelc_obs_manifest_gov_tests`, `keelc_obs_client_cursor_tests`,
  `keelc_stage1_obs_agent_stream_test`, `obsd_mtls_tests`,
  `keelc_obsd_mtls_tests`, `keelc_rt_io_fs_tests`, and
  `keelc_runtime_tests`.
- Standalone obs/obsd C99 end-to-end fixture passed.
- `scripts/verify_bootstrap.sh`: Stage-2 and Stage-3 KIR, objects, and
  executables are byte-identical.
- `scripts/check_decpp_budget.py --strict`: passed with zero added C++ lines.
- `scripts/check_c_runtime_loc.py`: 39,247 → 39,023 combined runtime lines.

Untested consumers: Windows `KEEL_OBS_TEST_WINDOWS_TRANSPORT` and
`tests/dwu/054/socketpair_probe.c`, the Linux raw-syscall audit path, and the
B12 observation benchmark bridge.

## Commits

- `0a84342a` `refactor(obs): retire the exported C predicate VM`
- `8c23d7dd` `refactor(obs): migrate daemon audit and shutdown to Kova`
