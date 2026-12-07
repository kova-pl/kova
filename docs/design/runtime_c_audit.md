# C runtime audit for RT-1

The baseline at `1f494dcf` was 34,708 physical lines in 38 C files and 5,233 lines in 28 public headers. The wave reduced the C files to 34,382 lines. With private headers and includes counted as well, the total fell from 40,810 to 40,618 lines.

Run `python3 scripts/check_c_runtime_loc.py` from the repository root for the per-file inventory. CI can pass `--max-lines 40618` to enforce the combined budget, including private `.h` and `.inc` files.

## How to check callers

Build the native, compact, observation and Wasm archives, then collect their external definitions with `llvm-nm --defined-only --extern-only --print-file-name`. Check candidate names against all tracked paths with `git grep -w <symbol>`. Include the undefined symbol list from `llvm-nm --undefined-only bootstrap/stage1_seed.bc` and the textual seed in that review. Search `stage1/` for both specific symbol names and lowering code that constructs symbol families. Check platform branches and public headers before treating a missing local archive symbol as dead.

| Area | RT-1 decision |
| --- | --- |
| Filesystem | The only callers of five undocumented `keel_fs_*` bindings were in `examples/comprehensive_feature_test.keel`. The example now uses Kova `std.fs.mem`. The C filesystem interfaces in `rt_fs.h` retain their ABI. |
| I/O and HTTP | The legacy TCP and buffered wire paths have different receive contracts. They now share field validation and header serialization. Raw TCP, addressed sockets and TLS share readiness, connect and platform socket helpers. |
| Scheduling and synchronization | The three select ABI forms now share ordered wait preparation. The Kova waiter-queue conformance suite covers stale tickets after timeout and reuse, FIFO ordering, and grant handoff. |
| Diagnostics, observation and SQL | Crash packets, observation wire frames and SQL storage records share IEEE CRC-32. Each path retains its layout and checksum coverage. |
| Collections, memory, math and Wasm | Keep the generated, seed and C-test entry points. Kova interfaces and model suites coexist with these runtime implementations, and name similarity alone does not establish compatible ownership or layout. |
