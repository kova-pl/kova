# B12 · Error hot-path and observability overhead

This suite measures two Keel v1.0 zero-overhead claims on native macOS arm64:

1. A deterministic three-level error chain in Keel, Rust, Go, and C++.
2. The same live HTTP/1.1 keep-alive server with observability disabled, enabled
   but idle, and connected to a running `keel-obsd`.

All outputs are built in a temporary directory. The suite never downloads
dependencies and writes only `results.json` and `results.md` to `--out-dir`.

## Requirements

- Apple Silicon macOS, `/usr/bin/time`, and Apple Clang with C++23 support.
- Go, Rust, and OpenSSL on `PATH`.
- A prebuilt `kova`, `libkeel_rt.a`, `libkeel_rt_obs_stub.a`, and `keel-obsd`.
  `run.py` looks beside `--kova`, then beside the repository build directories.
- No Python packages outside the standard library.

Keel v1.0 has no `KEEL_OBS` build flag. `obs=off` means the site is not called;
`obs=stub_idle` initializes the exported `rt_obs_stub` C ABI and calls the event
site without a lease; `obs=live_obsd` additionally starts the Unix-socket
listener, opens an active lease, and polls its ring. The small
`obs_overhead/obs_bridge.c` file is the C ABI shim that exposes those two states
to Keel.

## Workload A · Error hot path

All profiles use the same three-function call chain:

```text
root -> middle -> leaf
```

Kova 0.5.0 leaves inlining to the optimizer, so the native frame count can vary.
Go, Rust and C++ mark all three functions as non-inlined. The C++
profiles additionally use `[[clang::not_tail_called]]` so `-O3` cannot replace
the middle or root frame with sibling calls.

`leaf(index, fail)` returns `Err(Expected)` when `fail`, otherwise
`Ok(index * 3 + 7)`. `middle` and `root` propagate the typed error without a
heap allocation. The driver sets `fail = index % 100 < rate` for the target
rate. Error results contribute `1` to the checksum; successes contribute
`index * 3 + 7`.

Keel uses `Result[i64, ErrCode]` and `try` inside an err-manager scope:

```keel
with (err: manager) {
    result.set(hot_loop(calls, rate))
}
```

In Keel v1.0 a `with(err: ...)` body is `void` and cannot directly return the
loop statistics or mutate captured locals. The benchmark uses `UnsafeCell` only
to carry the completed `Stats` out of that scope; the hot chain itself is the
normal typed `Result` path.

The five profiles are:

| Profile | Build |
| --- | --- |
| `keel-o3` | `kova build main.kova -O3` |
| `rust-release` | `rustc --edition=2024 -C opt-level=3 -C debug-assertions=no` |
| `go` | `go build -trimpath` |
| `cpp-expected` | Apple `clang++ -std=c++23 -O3` with `std::expected` |
| `cpp-exceptions` | Apple `clang++ -std=c++23 -O3` with `try/catch` |

`cpp-expected` uses explicit return/error propagation. `cpp-exceptions` throws a
typed `ErrCode` from `leaf`, unwinds through both callers, and catches once in
the loop. This distinction makes throwing errors visible rather than treating
all C++ implementations as equivalent.

### Exact verification

Before accepting a timing, the driver independently computes:

```text
err = count of indices where index % 100 < rate
ok = calls - err
checksum = sum(success indices of 3 * index + 7) + sum(error indices of 1)
```

All five languages must report the exact same `ok`, `err`, and checksum for a
given `(calls, rate)`. The smoke run uses 200,000 calls; full runs use
5,000,000. Rates are `0%`, `1%`, `10%`, and `50%`.

Reported metrics per profile are internal `ns/call`, externally observed wall
milliseconds, and Peak RSS from Darwin `time -l`. The markdown table also shows
the median ratio to Keel.

## Workload B · Live HTTP observability

`obs_overhead/server.kova` mirrors B3's order workload: the same POST
`/orders` validation and response construction with `HttpKeepAliveConn` and an
isolated 32-worker task manager. The load generator opens 32 keep-alive
connections, performs 16 warmup requests per connection, then measures 2,000
requests in smoke or 10,000 in a full run. It validates every status, body,
content type, and HTTP/1.1 connection reuse; any error or measured reconnect
fails the run.

The three server rows are:

| Row | Server state |
| --- | --- |
| `obs=off` | `obs_bridge.c` compiled with `BENCH_OBS_DISABLED`; no event call and no `rt_obs_stub` link |
| `obs=stub_idle` | `rt_obs_stub` initialized; every request executes the `KEEL_OBS_IO_COMPLETE` event call with no active lease |
| `obs=live_obsd` | `keel-obsd` running; mTLS discovery and lease admission; an active lease records every request; a ring poller drains while load runs |

For `live_obsd`, ephemeral CA/server/client certificates are generated in the
temporary directory with OpenSSL. `run.py` verifies that `keel-obsd` discovers
the target socket and its 32-byte build ID, opens the active lease through the
daemon's mTLS instance route, polls through that route while load runs, drains
the ring through it, and closes the lease through it. The benchmark never opens
or polls the target's Unix socket directly; an mTLS control failure fails the
live row cleanly.

The active lease covers every request, including the one invalid-order preflight
and all warmup requests. The driver asserts the exact observed count:

```text
measured requests + 1 preflight + 32 connections * 16 warmup
```

HTTP metrics are QPS, P50, P99, P99.9, and server Peak RSS. Raw values are
reported with per-round samples in JSON. Percentage deltas are calculated from
the medians as:

```text
(profile - obs=off) / obs=off * 100
```

The value is signed and kept unrounded in JSON. A positive QPS delta means more
throughput; a positive latency or RSS delta means more overhead.

## Fairness and ordering

- Every row starts a fresh server process; the load generator and keep-alive
  workload are otherwise identical.
- One warmup round is run before measurements in both smoke and full mode. This
  removes one-time binary and Go-runtime page-in effects from the baseline.
- Profiles are rotated each round and each error rate to avoid a fixed thermal
  or scheduler position.
- Peak server RSS is measured with `/usr/bin/time -l`; the `keel-obsd` process
  RSS is not attributed to the HTTP server.
- Build artifacts, Go caches, certificates, sockets, audit logs, and server
  binaries live under a temporary directory and are removed on exit.
- Smoke and full reports are intentionally not committed. The coordinator runs
  the canonical unloaded measurements after merge.

## CLI

```text
python3 benchmarks/b12_err_obs_overhead/run.py [options]

--kova PATH     prebuilt compiler (auto-detected by default)
--rounds N       measured full-run rounds (default 3)
--smoke          one reduced measured round: 200k calls / 2k HTTP requests
--verify-sync    verify results.json and results.md without running
--out-dir DIR    output directory (default: this suite folder)
```

Smoke always uses one measured round and one warmup round. Full mode uses the
requested number of measured rounds and one warmup.

Examples:

```sh
python3 benchmarks/b12_err_obs_overhead/run.py \
  --kova ./build/macos-arm64-release/kova \
  --smoke --out-dir /tmp/bench-smoke-b12

python3 benchmarks/b12_err_obs_overhead/run.py \
  --kova ./build/macos-arm64-release/kova \
  --rounds 3 --out-dir /tmp/bench-b12

python3 benchmarks/b12_err_obs_overhead/run.py \
  --verify-sync --out-dir /tmp/bench-b12

python3 -m unittest benchmarks/b12_err_obs_overhead/test_run.py
```

## Report contract

`results.json` uses schema `1.0` and contains:

- Provenance: git HEAD and dirty state, `kova` and runtime hashes, platform,
  CPU, logical CPUs, memory, rounds, warmup, smoke flag, timestamp, and
  toolchain versions.
- Per-rate, per-profile error metrics and deterministic verification counts.
- Per-profile live HTTP metrics, HTTP verification, and signed deltas versus
  `obs=off`.

`results.md` embeds the exact provenance JSON block and the SHA-256 of the JSON
bytes. Both files are staged under the exclusive report lock, with the previous
versions retained so either rename can be rolled back on any failure or
interrupt.
`--verify-sync` regenerates the complete Markdown from the parsed JSON and the
original JSON byte digest, then requires an exact byte-for-byte match. It
rejects stale or manually edited pairings, including edits to table cells.
