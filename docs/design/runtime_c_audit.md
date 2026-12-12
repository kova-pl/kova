# C runtime audit

## RT-1

The baseline at `1f494dcf` was 34,708 physical lines in 38 C files and 5,233 lines in 28 public headers. The wave reduced the C files to 34,382 lines. With private headers and includes counted as well, the total fell from 40,810 to 40,618 lines.

Run `python3 scripts/check_c_runtime_loc.py` from the repository root for the per-file inventory. The combined budget includes private `.h` and `.inc` files.

## How to check callers

Build the native, compact, observation and Wasm archives, then collect their external definitions with `llvm-nm --defined-only --extern-only --print-file-name`. Check candidate names against all tracked paths with `git grep -w <symbol>`. Include the undefined symbol list from `llvm-nm --undefined-only bootstrap/stage1_seed.bc` and the textual seed in that review. Search `compiler/` for both specific symbol names and lowering code that constructs symbol families. Check platform branches and public headers before treating a missing local archive symbol as dead.

| Area | RT-1 decision |
| --- | --- |
| Filesystem | The only callers of five undocumented `keel_fs_*` bindings were in `examples/comprehensive_feature_test.kova`. The example now uses Kova `std.fs.mem`. The C filesystem interfaces in `rt_fs.h` retain their ABI. |
| I/O and HTTP | The legacy TCP and buffered wire paths have different receive contracts. They now share field validation and header serialization. Raw TCP, addressed sockets and TLS share readiness, connect and platform socket helpers. |
| Scheduling and synchronization | The three select ABI forms now share ordered wait preparation. The Kova waiter-queue conformance suite covers stale tickets after timeout and reuse, FIFO ordering, and grant handoff. |
| Diagnostics, observation and SQL | Crash packets, observation wire frames and SQL storage records share IEEE CRC-32. Each path retains its layout and checksum coverage. |
| Collections, memory, math and Wasm | Keep the generated, seed and C-test entry points. Kova interfaces and model suites coexist with these runtime implementations, and name similarity alone does not establish compatible ownership or layout. |

## RT-2

The starting revision is `9b43ec00`. The after column is the physical line count
from `python3 scripts/check_c_runtime_loc.py`. The combined cap can be checked
with `--max-lines 39591`.

| Runtime path or inventory | Before | After | Change |
| --- | ---: | ---: | ---: |
| `runtime/native/rt_mem_legacy.c` | 541 | 272 | −269 |
| `runtime/native/rt_types_legacy.c` | 365 | 132 | −233 |
| `runtime/native/rt_obs_stub.c` | 1,436 | 1,428 | −8 |
| `runtime/native/rt_collections.c` | 333 | 281 | −52 |
| `runtime/native/rt_io.c` | 3,300 | 3,049 | −251 |
| `runtime/native/rt_debug.c` | 1,354 | 1,354 | 0 |
| `runtime/native/rt_mem_arena.c` | 1,432 | 1,431 | −1 |
| `runtime/native/rt_types_core.c` | 663 | 674 | +11 |
| **All C sources** | **34,382** | **33,579** | **−803** |
| Private headers and includes | 1,003 | 977 | −26 |
| Public headers | 5,233 | 5,035 | −198 |
| **Combined runtime** | **40,618** | **39,591** | **−1,027** |

| Area | RT-2 decision |
| --- | --- |
| Seed and collections | Keep the C entry points imported by the bitcode seed and by Stage-1, including the handle-based integer and string vectors, status-returning buffer appends, and native JSON numeric conversions. Share vector allocation and growth and keep the buffer implementations in the core. Retire the older C-only integer Vec, Map, Set and FixedVec, the unused map control-byte allocation, and the duplicate buffer clear. Type-buffer sizing, pins and version checks still run in the native C suites. Stdlib fixtures cover the language collections. |
| Memory | Retire the test-only raw fixed-object slab and its borrow branch. Arena-generation, borrow and reclamation coverage stays on the live runtime. The system allocator and supervisor chunk-freeze path still have native callers. Fixed-buffer and fault-injection allocator tests use the implementations in `std.alloc`. |
| Observation | Preserve the UDS identity and exchange ABI used by `compiler/obs_client.kova` and the audit and signal entry points used by the daemon. The POSIX and Windows transports share request validation and reply framing. The ring-window test now exercises the existing request opcode for every page. The C lease and event paths remain in use by the observation benchmark and transport fixtures. |
| I/O and diagnostics | The linear I/O driver now uses epoll or kqueue directly. Retire the test-only readiness facade, stream transfer and connection-pool helpers, and unused legacy HTTP accessors. Keep generated and library I/O calls. The fatal packet encoder in `rt_debug.c` still has an internal caller. |

## RT-3 migration targets

| Stage-1 call sites | Kova migration |
| --- | --- |
| `compiler/obs_client.kova` `obs_encode_frame`, `obs_decode_frame`, and `obs_client_ring_slice` | Start with header fields and validation from `rt.obs.wire`. Share ring-window accounting with `rt.obs.event_ring` and the existing `compiler/obs_capture_adapter.kova` integration. Keep the CRC, legacy reply decoding and lease replay behavior covered by the wire fixtures. |
| `compiler/obs_client.kova` `obs_uds_identify` and `obs_uds_exchange`, plus `compiler/host_obs_cli.kova` `hoc_unix_exchange` | Move framing and the deadline loop onto `rt.io.reactor` and `rt.sys` after providing directory-relative connect and peer-identity primitives with the current Darwin and Linux behavior. Preserve the pinned directory, pre/post identity checks and cancellation cleanup. |
| `compiler/host_obs_cli.kova` `hoc_connect` and `compiler/obs_mtls.kova` `obs_mtls_accept_fd` | Replace the one-worker C scope used for deadlines with `rt.io.reactor` and `rt.io.in_flight_op` as the socket backends gain equivalent cancellation and completion ownership. Keep the existing TLS authentication and deadline fixtures as gates. |
| `compiler/state.kova`, `compiler/lexer.kova` and `compiler/parser.kova` callers of the `compiler/runtime_abi.kova` vector wrappers | Start with one bounded scratch table. Move its arena ownership through `rt.mem.arena` and its operations to `std.collections.Vec`. Check handle aliasing, cleanup and OOM behavior before applying the change to other tables. Removing the old C entry points requires a separate seed refresh. |

## RT-7

`python3 scripts/check_c_runtime_loc.py` reports the following physical line counts
from the starting revision `1091cec1` and after the Stage-1 migration.

| Runtime path or inventory | Before | After | Change |
| --- | ---: | ---: | ---: |
| `runtime/native/rt_obs_stub.c` | 1,428 | 1,428 | 0 |
| `runtime/abi/include/keel/runtime/rt_obs_stub.h` | 456 | 456 | 0 |
| All C sources | 32,959 | 32,959 | 0 |
| Private headers and includes | 1,006 | 1,006 | 0 |
| Public headers | 5,035 | 5,035 | 0 |
| **Combined runtime** | **39,000** | **39,000** | **0** |

- Stage-1 and the daemon use `rt.obs.wire` for the native stub's 32-byte
  little-endian header, opcode and status validation, and IEEE CRC-32 with
  bytes 28–31 treated as zero. The epoch-bearing `ObsWireHeader` retains its
  own format. Lease admission and replay flags pass through the codec.
- `rt.obs.event_ring` validates contiguous page progress against each worker's
  next sequence, sampled head and cumulative drops. Stage-1 still decodes both
  legacy and windowed replies, enforces per-page worker identity, and keeps
  validated records when a later page fails.
- `git grep -w` and `llvm-nm --undefined-only bootstrap/stage1_seed.bc` confirmed
  the seed still imports `keel_obs_uds_identify` and `keel_obs_uds_exchange`.
  The POSIX and Windows native transports and C tests still call
  `keel_obs_wire_crc32`. `read_ring` still serves both native poll reply formats.
  At that revision the daemon still imported the C audit and signal functions.
  The migrated code was already Kova, and every candidate C framing and ring
  helper still had a caller, so that step removed zero C runtime lines. RT-11
  subsequently retired the daemon audit and signal exports.

## RT-11

The starting revision is `55492472`; the after column is commit `8c23d7dd`.
Counts come from `python3 scripts/check_c_runtime_loc.py`.

| Runtime path or inventory | Before | After | Change |
| --- | ---: | ---: | ---: |
| `runtime/native/rt_obs_stub.c` | 1,428 | 1,225 | −203 |
| `runtime/abi/include/keel/runtime/rt_obs_stub.h` | 456 | 434 | −22 |
| `runtime/native/rt_host_os.c` | 842 | 843 | +1 |
| **All C sources** | **33,199** | **32,997** | **−202** |
| Private headers and includes | 1,006 | 1,006 | 0 |
| Public headers | 5,042 | 5,020 | −22 |
| **Combined runtime** | **39,247** | **39,023** | **−224** |

| Area | RT-11 decision |
| --- | --- |
| Daemon audit | `compiler/obs_audit.kova` now owns the durable append path: `flock`, `lseek`, `pread`, `ftruncate`, append-only `write`, file and directory `fsync`, incomplete-tail repair, and failure rollback all use `rt.sys.posix`. `compiler/obsd_main.kova` passes the checked directory and file descriptors to `obs_audit_append_fd`; `compiler/obs_server.kova` no longer exposes a C-backed audit helper. `keel_rt_host_audit_open` adds `O_APPEND` so the append fd is kernel-serialized after the lock is acquired. |
| Daemon shutdown | The daemon uses `keel_signal_watch_shutdown` and `keel_signal_wait_current` instead of the retired C stop flag. The exported `keel_obs_install_stop_signals` and `keel_obs_stop_requested` interfaces and their POSIX signal handler are deleted. |
| Predicate VM | The exported `keel_obs_pred_verify` and `keel_obs_pred_eval` ABI is retired; `rt.obs.pred_vm` remains the public evaluator. The observation stub keeps private `obs_pred_verify` and `obs_pred_eval` helpers because the still-live C `keel_obs_emit` path evaluates plans internally. The C-only predicate tests are deleted. |
| Audit tests | The C-only audit append, torn-tail, file-size-limit, fork, signal, and shutdown tests are deleted. Keel audit coverage now runs through `compiler/obs_audit.kova` and the obsd end-to-end fixture, including empty appends, permission rejection, symlink and directory rejection, torn-tail repair, and no-complete-record repair. |
| Residual C engine | `keel_obs_wire_crc32`, `keel_obs_init`, `keel_obs_destroy`, `keel_obs_worker_tick`, `keel_obs_emit`, `keel_obs_health`, `keel_obs_request`, `keel_obs_listen`, `keel_obs_serve_once`, `keel_obs_uds_identify`, and `keel_obs_uds_exchange` remain. The B12 observation bridge, the mTLS test fixture, `tests/rt_c99/test_rt_obs_stub.c`, the Windows transport, and the pinned UDS calls in `compiler/obs_client.kova` still call them. Moving the UDS framing onto `rt.io.reactor` and `rt.sys` remains an RT-3 follow-up because the corresponding cancellation and peer-identity primitives are not yet available. |
| Legacy files | `runtime/native/rt_mem_legacy.c` (272 lines) and `runtime/native/rt_types_legacy.c` (134 lines) were re-audited and retained. Their remaining exports still have seed, Stage-1, stdlib, runtime, or test callers. |

The Stage-0 seed still imports `keel_obs_uds_identify`,
`keel_obs_uds_exchange`, and `keel_rt_host_audit_write`. Those entry points
remain; no seed-pinned symbol was removed. `keel_rt_host_audit_write` is kept
for `compiler/host_obs_cli.kova`, not as part of the retired daemon append path.

Verification used a Release build on macOS arm64 with pinned Stage-0
`v0.4.3`. The isolated build passed `kova_rt_obs_stub_tests`,
`kova_rt_obs_event_ledger`, `kova_obs_capture_integration`,
`kova_obs_agent_stream_tests`, `kova_obs_manifest_gov_tests`,
`kova_obs_client_cursor_tests`, `kova_stage1_obs_agent_stream_test`,
`obsd_mtls_tests`, `kova_obsd_mtls_tests`, `kova_rt_io_fs_tests`, and
`kova_runtime_tests`.
The standalone obs/obsd C99 end-to-end fixture passed on the same build.
`scripts/verify_bootstrap.sh` produced byte-identical Stage-2 and Stage-3 KIR,
objects, and executables. `scripts/check_decpp_budget.py --strict` passed with
zero added C++ lines.

Untested consumers in that configuration are the Windows
`KEEL_OBS_TEST_WINDOWS_TRANSPORT` path and `tests/dwu/054/socketpair_probe.c`,
the Linux raw-syscall audit path, and the B12 observation benchmark bridge.

## KOV-1431 native runtime core

The native runtime now links the 131 exports from the retired 1,877-line
`runtime/native/rt_core.c` through `kova_rt_core`. The `runtime/core/*.kova`
modules own the runtime behavior. `rt_core_pal.c` provides storage and the
platform calls used by those modules. The combined runtime C/ASM and header
budget falls from 44,050 to 42,718 physical lines.

The unchanged portable seed imports `keel_cap_require` and reaches domain
startup and shutdown through the native entry point. Its private bootstrap
archive supplies those operations and the startup hooks they need while it
builds the Kova core. The final native runtime gets those exports from
`kova_rt_core`. The freestanding Wasm runtime uses its existing separate core.
