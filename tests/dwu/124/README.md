# DWU w5-124: `std.rpc` core

This gate covers the versioned binary protocol and multiplexed session core
under `std/rpc/core/`.

## Wire contract

Every frame uses a 28-byte big-endian header:

| field | width |
| --- | --- |
| `magic` (`KRPC`) | 4 |
| `protocol_version` | 2 |
| `msg_kind` (`Request` / `Response` / `Cancel` / `Error` / `Ping` / `Close`) | 1 |
| reserved zero byte | 1 |
| `request_id` | 8 |
| `deadline_ms` | 8 |
| `payload_len` | 4 |

`deadline_ms` is an absolute Unix-epoch millisecond instant; zero disables the
deadline. A decoder validates the magic, version, message kind, deadline and
declared payload length before allocating the payload. `RpcConfig` bounds both
the payload size and the number of in-flight requests.

## Session behavior

`RpcClient` and `RpcServer` each own two transport coroutines. The reader feeds
an incremental `FrameDecoder`; the writer serializes complete frames. Client
callers register request IDs before enqueueing bytes, so out-of-order responses
resolve the matching waiter. Cancellation and expired deadlines enqueue a
`Cancel` frame. EOF, malformed frames, partial frames, write failures and
explicit shutdown complete all waiters and destroy queued payloads.

The server admits each request ID once, rejects duplicates while the original
is active, ignores unknown response IDs, and dispatches handlers concurrently
for out-of-order replies.

`RpcClient.open` and `RpcServer.open` create and own their task managers.
The `*_with_manager` constructors borrow a caller-owned manager. Call
`shutdown` (or `destroy` once all calls have returned) to close admission,
wake every waiter, cancel transport/handler tasks, and release queued payloads.

## Verification

Run the corpus from the repository root:

```sh
tests/dwu/124/run_tests.sh
```

The runner performs formatting and compile checks, then executes the corpus in
regular and `--sanitize=mem` modes. Expected result:

```text
DWU 124 RPC core PASS
DWU 124 RPC core PASS
dwu_124_rpc_core: suites=2 passed=2 failed=0 skipped=0
dirty_files=0
```
