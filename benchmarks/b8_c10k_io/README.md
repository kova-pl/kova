# B8 C10K I/O and task spawn

B8 measures Keel `-O3`, Go, Rust release, and Clang `-O3` on macOS and Linux. It uses the prebuilt Keel compiler and runtime with the committed Keel standard library at `HEAD`. The driver and load generator use their standard libraries, and builds require no package downloads.

## A. Persistent connections and I/O tail latency

Each fresh server binds an ephemeral IPv4 loopback port. The Go load generator opens and verifies 1,000, 5,000, or 10,000 TCP connections before starting the clock. Each socket carries sequential HTTP/1.1 keep-alive exchanges, with one request in flight and no reconnects or retries. Smoke uses 128 and 512 connections.

- The active cohort is 20% rounded up. Each active socket sends 48 requests. `GET /io?<seed>` waits on a 5 ms non-blocking timer, then returns a JSON checksum of `(seed * 6789 + 17) % 1000003`. All sockets cycle through the same eight seeds, 12345 through 12352, starting at a seed offset based on their socket index.
- The idle cohort gets staggered 100 ms heartbeat slots on a common monotonic clock. Every idle socket must complete a measured `GET /heartbeat`. A slot missed while the socket or client is busy is counted and skipped. All sockets stay open until the active cohort finishes and in-flight heartbeats drain. After verification the client resets sockets on close to free Darwin's finite ephemeral port pool between rounds.
- Keel uses `HttpKeepAliveConn`, a fiber per connection, and `Reactor.sleep_ns`. Go uses `net/http`, goroutines and Go timers. Rust uses zero-dependency std networking plus Darwin `kevent64` FFI. Rust and C each use a single non-blocking kqueue event loop with one-shot timers and a bounded parser for the two benchmark requests.
- Linux runs the Keel and Go HTTP profiles and all four task-spawn profiles. The Darwin kqueue HTTP baselines are listed as skipped on Linux.

The driver reports total successful QPS including heartbeats, delayed-request QPS, and nearest-rank P50, P99, P99.9 and max delayed-request latency in microseconds. Latency includes loopback transport, server queueing, the timer and response verification. The timed window excludes connection setup and includes the final heartbeat drain. Every response must have the expected status, framing and exact body. The fixed number of delayed replies also yields a deterministic aggregate checksum.

Darwin `time -l` and Linux GNU `/usr/bin/time` measure the server's process-lifetime peak RSS, including startup and connection establishment, with the client in a separate process. The report uses bytes on both hosts. KiB per connection divides this peak by the configured width and by 1,024. The 10,000-connection row gives the measured peak at C10K. Go and Keel can use multiple scheduler threads, the C and Rust servers use one, and all share the host with the load generator. The results describe these implementations and runtime configurations.

## B. Concurrent spawn, barrier and teardown

Each of 10,000 tasks (1,000 in smoke) computes `(i*i*17 + i*31 + 7) % 1000003` for its index. Every task reaches its waiting state before the batch is reduced and torn down. The expected sums are 4,966,622,851 and 454,645,343 respectively. Wall milliseconds cover setup, spawn, the barrier, reduction and teardown. Peak RSS covers the process lifetime.

Keel schedules 10,000 fibers on a four-worker `TaskMgr`; Go schedules 10,000 goroutines with `GOMAXPROCS=4`. The zero-dependency C and Rust baselines enqueue 10,000 task records and let four OS workers claim one task at a time. Keel, Go, C and Rust all send per-task completions back to the caller through channels or shared result queues, and only the caller performs the final reduction. The report labels these scheduling models explicitly so the wall-time and RSS columns are not read as equivalent task representations.

## C. Keel positional file I/O

The driver compiles `c/file_io.c` against the same Keel runtime archive used by the suite. It measures 16,384 buffered reads (1,024 in smoke), each 4 KiB, with up to 16 in flight. It cycles through a 1 MiB fixture and verifies each block's contents and the final checksum. The timed intervals cover submission and await for each batch. Fixture setup, byte verification, and loop startup are outside those intervals.

`--io-backends auto` selects kqueue on macOS and epoll plus io_uring on Linux. An explicit comma-separated list, such as `--io-backends epoll,io_uring`, selects the requested positional I/O profiles. Linux uses `KEEL_IO_URING=0` for epoll and `KEEL_IO_URING=1` for the io_uring opt-in. The helper probes the runtime's actual backend. Keel uses raw syscalls for ring setup and checks the required kernel operations, so liburing is unnecessary. If the kernel or container prevents activation and Keel falls back to epoll, the report records io_uring as skipped. Each measured process also verifies the selected backend. The HTTP socket reactor continues to use its platform backend.

## Run

Builds require Go 1.25 or later, Rust 1.85 or later, and Clang. Linux also
requires GNU `/usr/bin/time`.

```sh
python3 benchmarks/b8_c10k_io/run.py --keelc /path/to/keelc --rounds 3 --out-dir /tmp/bench-b8
python3 benchmarks/b8_c10k_io/run.py --smoke --out-dir /tmp/bench-smoke-b8
python3 benchmarks/b8_c10k_io/run.py --verify-sync --out-dir /tmp/bench-smoke-b8
python3 -m unittest benchmarks/b8_c10k_io/test_run.py
```

Normal runs default to three measured rounds. Smoke uses one measured round. Each profile and width runs one verified warmup whose timings are omitted. The driver raises the inherited soft `RLIMIT_NOFILE` toward 32,768 when needed and reports the effective budget. Widths above the per-process budget are reported as skipped. An unusable budget or any workload verification failure exits nonzero.

The driver detects `build/keelc`, the release preset build directories, or the shared prebuilt compiler when `--keelc` is omitted. Builds and caches use a temporary directory that is removed at exit. To keep provenance authoritative, the driver copies the selected compiler into an isolated install root, extracts `HEAD:std` there, and copies the selected full and compact runtime archives into its `lib/` directory before compiling. The report records the resolved stdlib path and tree SHA-256 plus both runtime archive SHA-256 values when present, alongside the original compiler installation's stdlib tree for comparison. The driver publishes `results.json` and `results.md` under one lock and rolls both back if publication is interrupted. JSON includes raw rounds, median/min/max aggregates, checksums and run provenance. Markdown embeds the JSON SHA-256 and the provenance block. Keep measured reports outside the worktree during development.
