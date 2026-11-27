# Cross-language benchmarks

Run from the repository root on macOS arm64.

```sh
bash benchmarks/cross_lang/run_all.sh
```

The runner needs Python 3.11 or later, Xcode command-line tools, the Git history containing the pinned standard library, and the existing read-only `build/macos-arm64-release/{keelc,libkeel_rt.a}` artifacts. It checks for Go 1.27.3, Rust 1.96.1, and Apple Clang 21.0.0 build `clang-2100.1.1.101`. It fingerprints the exact Keel compiler, runtime archive, benchmark sources, and standard library snapshot. The supplied compiler predates `keelc --version`, so its SHA-256 identifies the executable.

The runner creates and removes `build/wave-prod-bench/`. A successful run stages [results.md](results.md) and [results.json](results.json) together and publishes each file by atomic rename. Both reports contain the same provenance, per-round measurements, and median, minimum, and maximum values. Run `python3 benchmarks/cross_lang/run_all.py --verify-sync` to check whether the reports came from the same run without measuring again.

Use `--rounds N` and `--warmup N` to set the round counts. The defaults are three measured rounds and one warmup per profile. Runs use fresh processes and rotate language order. Use `--b3-conns 32,64,128` to add a connection level to the default 32 and 64. Use `--wasm-closure` with a WASM-capable compiler and Node.js to include standalone and layered startup size measurements. The report sums gzip sizes per file and lists the manifest and chunks fetched by the layered app on its first run.

## Workloads and validation

| ID | Work performed | Correctness check |
| --- | --- | --- |
| B1 | Two producers and two consumers share two bounded 64-slot queues. The producers process 10,000 logical tasks of ten transfers each. Keel and Go use language-level `select`. Rust uses two `sync_channel` receivers and a condition-variable readiness gate. C uses two pthread-protected rings and a condition variable. | Transfer count, sum, and sum of squares for IDs 1–100,000. |
| B2 | Retain a linked graph of 262,144 separately allocated 1 KiB nodes. Parse, validate, and format 32 canonical order records with 256-byte SKUs for each of 50,000 requests. Keel allocates the graph through the system allocator and scopes short-lived request memory to `std.mem.ArenaMgr`. Rust and C release order strings explicitly through ownership or `free`. Go uses its default GC policy. | Traverse the retained graph after the timed requests. Check graph and response checksums, sample count, and Go GC activity during the requests. |
| B3 | One Go client implementation drives 10,000 `POST /orders` requests over 32 and 64 concurrent HTTP/1.1 connections. Each connection warms up with 16 requests before the timed round. Go uses `net/http`, Rust uses `std` threads and TCP sockets, and C uses pthreads and buffered POSIX sockets. | Reject a malformed order during preflight. Check each success response for HTTP version, status, content type, and exact body. Require zero errors and zero new connections in the measured round. |
| B4 | Chain 2,000 SHA-256 hashes and 2,000 BLAKE3 hashes from the same 32-byte input. Run 5,000 matches on precompiled Thompson NFAs for `^(a+)+b$` and `^(ab\|a)c$`. Each variant implements fixed-length scalar compression and the same state-set traversal in its own language. | Check both final digests and the weighted regex match checksum. |
| B5 | Advance the same recurrence through 5,000,000 iterations in each phase. Compare virtual calls with concrete or generic calls, then generator-style traversal with a plain loop. Keel also measures `Key[i64]` context lookup and runs both optimization levels. Go uses a range function, Rust an `Iterator`, and C an explicit iterator state. | An input byte selects one of two implementations. Verify the independent recurrence checksum after every phase. |
| B6 | Cold compile the same combined B4+B2 binary. Compare Keel at `-O0` and `-O3`, Rust dev and release profiles, Go defaults, and C at `-O3`. | Run the final stripped executable of each profile and verify both workloads again. |

When the Keel runtime exports the HTTP framing ABI, the runner builds the native adapter against the committed standard library at HEAD using `HttpServer.accept_conn()`, `next_request()`, and `respond()`. The pre-hardening runtime uses its pinned standard library commit and the compatibility adapter, which frames sequential requests on blocking loopback sockets and uses `std.http` for parsing and formatting. The legacy runtime requires one carrier per active connection and its HTTP parser allocates temporary heap strings. The report records the adapter and its standard library tree alongside the provenance tree at HEAD.

## Measurement boundaries

- Reported wall time for B1 measures worker dispatch through completion. B2 request latency includes format checksum consumption and request cleanup. Graph setup, traversal, and output happen outside the request timers. B4 excludes digest printing. B5 reports each individual phase.
- Darwin `/usr/bin/time -l` provides process Peak RSS in bytes. B3 measures the server process separately from the load generator. Both occupy the same host. RSS includes runtime and allocator overhead. The report displays MiB.
- Each latency sample is recorded in integer nanoseconds. The summary uses nearest rank on each measured round. Markdown shows the median of round metrics, and JSON preserves each round, including B3 request count and elapsed nanoseconds behind QPS.
- B6 measures a clean build with a fresh output for each profile. Go also gets an empty `GOCACHE` for each compile, so its time includes compiling standard-library dependencies. Keel parses and compiles its imported library sources, and the distributed Rust/C toolchains supply prebuilt system libraries. The Rust commands apply the equivalent default single-crate dev or release optimization settings through `rustc`. Every executable uses the same Apple `strip -S -x` command. SLOC counts nonblank, non-comment lines in the application sources, including reused workload and order codec files.
- The baseline captures host load at start and finish. Results include normal scheduling noise and co-resident processes. Use the report as a dated measurement of this host and the recorded toolchain.

## Coroutine connection-density ablation

```sh
python3 scripts/bench_coro_ablation.py --dry-run
python3 scripts/bench_coro_ablation.py --keelc build/keelc --conns 32,64,256,1024 --json ablation.json --md ablation.md
```

This sweep uses the native Keel B3 server and a Python standard-library client. Every profile uses the same worker count and keeps the requested sockets open while the driver warms them, samples server RSS and Linux VMA count, and sends requests in bounded batches. The default uses Tier 4 auto-lowering, with the compiler's stackful fallback for native TCP/HTTP waits. The other profiles force stackful lowering and vary the runtime stack controls.

On Linux, `--conns 50000,100000,500000,1000000` requests the high-density matrix. File descriptor and VMA limits and available memory govern which cases reach their target. Failed cases retain their error and completion counts in the reports.
