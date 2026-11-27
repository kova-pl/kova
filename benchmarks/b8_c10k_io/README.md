# B8 C10K I/O and task spawn

B8 measures Keel `-O3`, Go, Rust release, and Apple Clang `-O3` on native macOS arm64. It uses the prebuilt Keel compiler and runtime and the worktree's committed Keel standard library. The driver and load generator use their standard libraries, and builds require no package downloads.

## A. Persistent connections and I/O tail latency

Each fresh server binds an ephemeral IPv4 loopback port. The Go load generator opens and verifies 1,000, 5,000, or 10,000 TCP connections before starting the clock. Each socket carries sequential HTTP/1.1 keep-alive exchanges, with one request in flight and no reconnects or retries. Smoke uses 128 and 512 connections.

- The active cohort is 20% rounded up. Each active socket sends 48 requests. `GET /io?<seed>` waits on a 5 ms non-blocking timer, then returns a JSON checksum of `(seed * 6789 + 17) % 1000003`. All sockets cycle through the same eight seeds, 12345 through 12352, starting at a seed offset based on their socket index.
- The idle cohort gets staggered 100 ms heartbeat slots on a common monotonic clock. Every idle socket must complete a measured `GET /heartbeat`. A slot missed while the socket or client is busy is counted and skipped. All sockets stay open until the active cohort finishes and in-flight heartbeats drain. After verification the client resets sockets on close to free Darwin's finite ephemeral port pool between rounds.
- Keel uses `HttpKeepAliveConn`, a fiber per connection, and `Reactor.sleep_ns`. Go uses `net/http`, goroutines and Go timers. Rust uses zero-dependency std networking plus Darwin `kevent64` FFI. Rust and C each use a single non-blocking kqueue event loop with one-shot timers and a bounded parser for the two benchmark requests.

The driver reports total successful QPS including heartbeats, delayed-request QPS, and nearest-rank P50, P99, P99.9 and max delayed-request latency in microseconds. Latency includes loopback transport, server queueing, the timer and response verification. The timed window excludes connection setup and includes the final heartbeat drain. Every response must have the expected status, framing and exact body. The fixed number of delayed replies also yields a deterministic aggregate checksum.

Darwin `time -l` measures the server's process-lifetime peak RSS in bytes, including startup and connection establishment, with the client in a separate process. KiB per connection divides this peak by the configured width and by 1,024. The 10,000-connection row gives the measured peak at C10K. Go and Keel can use multiple scheduler threads, the C and Rust servers use one, and all share the host with the load generator. The results describe these implementations and runtime configurations.

## B. Concurrent spawn, barrier and teardown

Each of 10,000 tasks (1,000 in smoke) computes `(i*i*17 + i*31 + 7) % 1000003` for its index. All tasks reach a barrier before results are reduced and the batch is torn down. The expected sums are 4,966,622,851 and 454,645,343 respectively. Wall milliseconds cover setup, spawn, the barrier, reduction and teardown. Peak RSS covers the process lifetime.

Keel uses a four-worker `TaskMgr` and channels. Go uses goroutines, channels, and `GOMAXPROCS=4`. The zero-dependency Rust std and C pthread baselines create lightweight task states and use four OS workers. Each worker advances its own slice to the barrier, then reduces the slice after every task has arrived. These baselines measure the state-machine approach with a bounded thread pool.

## Run

```sh
python3 benchmarks/b8_c10k_io/run.py --keelc /path/to/keelc --rounds 3 --out-dir /tmp/bench-b8
python3 benchmarks/b8_c10k_io/run.py --smoke --out-dir /tmp/bench-smoke-b8
python3 benchmarks/b8_c10k_io/run.py --verify-sync --out-dir /tmp/bench-smoke-b8
python3 -m unittest benchmarks/b8_c10k_io/test_run.py
```

Normal runs default to three measured rounds. Smoke uses one measured round. Each profile and width runs one verified warmup whose timings are omitted. The driver raises the inherited soft `RLIMIT_NOFILE` toward 32,768 when needed and reports the effective budget. Widths above the per-process budget are reported as skipped. An unusable budget or any workload verification failure exits nonzero.

The driver detects `build/keelc`, `build/macos-arm64-release/keelc`, or the shared prebuilt compiler when `--keelc` is omitted. Builds and caches use a temporary directory that is removed at exit. The driver atomically publishes `results.json` and `results.md` to `--out-dir`, which defaults to this suite's directory. JSON includes raw rounds, median/min/max aggregates, checksums and run provenance. Markdown embeds the JSON SHA-256 and the provenance block. Keep measured reports outside the worktree during development.
