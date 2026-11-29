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
declared payload length before copying body bytes. `FrameDecoder.feed` and
`feed_from` return the number of bytes consumed. Drain each completed frame
with `next` before feeding the unconsumed suffix. `RpcConfig` bounds payload
size and the number of in-flight requests. `Error` and `Cancel` can carry
their one-byte status code even when the data payload limit is zero.

## Session behavior

`RpcClient` and `RpcServer` each own two transport coroutines. The reader feeds
an incremental `FrameDecoder`; the writer serializes complete frames. Client
callers register request IDs before enqueueing bytes, so out-of-order responses
resolve the matching waiter. A call deadline covers both queue admission and
response waiting. On timeout or cancellation, the client removes any queued
request bytes and attempts to send `Cancel` for requests already taken by the
writer.

The server runs handlers concurrently and reserves each accepted request ID
through its terminal write. A request deadline cancels the handler and
suppresses its late result. On clean TCP read EOF, the server finishes accepted
requests and drains their replies before closing. A truncated frame, protocol
error, transport failure or explicit shutdown tears down the session and
releases queued payloads.

`RpcClient.open` and `RpcServer.open` create and own their task managers.
The `*_with_manager` constructors borrow a caller-owned manager. Call
`shutdown` (or `destroy` once all calls have returned) to close admission,
wake every waiter, cancel transport/handler tasks, and release queued payloads.

## Verification

Run the corpus from the repository root:

```sh
tests/dwu/124/run_tests.sh
```

The runner checks formatting and compiles the RPC module and corpus. It then
executes the corpus in regular and `--sanitize=mem` modes, with private temporary
paths and caches. The loopback tests bind an OS-assigned port.

The suite also has a standalone CTest entry point. Configure it with the path
to a built compiler:

```sh
cmake -S tests/dwu/124 -B /tmp/keel-dwu-124-ctest -DKEELC_BIN=/path/to/keelc
ctest --test-dir /tmp/keel-dwu-124-ctest --output-on-failure
```

Expected output from a clean checkout:

```text
DWU 124 RPC core PASS
DWU 124 RPC core PASS
dwu_124_rpc_core: suites=2 passed=2 failed=0 skipped=0
dirty_files=0
```
