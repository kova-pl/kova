# DWU w4-073: RFC 9113 HTTP/2 connection engine

This gate covers the transport-independent HTTP/2 connection engine under
`std/http/h2_connection/`.

## Coverage

- Client connection preface and bidirectional SETTINGS handshake, including
  automatic ACKs and frame-header validation.
- SETTINGS identifier/value layout, negotiated header-table limits, frame-size
  limits, initial stream-window deltas, and overflow rejection.
- HPACK dynamic-table size updates on both encoder and decoder boundaries,
  decoded field ownership, and pseudo-header/request/response validation.
- HEADERS/CONTINUATION locking, fragmented header blocks, END_HEADERS
  invariants, PRIORITY no-op handling, and stream-ID parity/monotonicity.
- Connection and per-stream flow-control accounting, WINDOW_UPDATE saturation,
  zero increments, receive-window exhaustion, and negative send windows after
  a SETTINGS_INITIAL_WINDOW_SIZE reduction.
- Fair round-robin DATA scheduling so a stream with exhausted send credit does
  not block writable peers.
- Rapid open-then-RST_STREAM admission with configurable burst and sliding
  windows; excess resets produce `ENHANCE_YOUR_CALM` and a GOAWAY.
- GOAWAY draining, `finish_goaway`, and the runtime-independent shutdown hook.
  `shutdown_bridge.keel` is the optional adapter for `std.sync.shutdown`
  consumers.

The connection engine accepts serialized octets with `feed()` and exposes
serialized frames with `take_output()`. This keeps protocol behavior testable
without owning a socket. The optional
`std.http.h2_connection.transport.H2Transport` adapter exposes split
`TcpReadHalf`/`TcpWriteHalf` I/O without taking ownership of the engine.
Buffers returned by `take_output()` and events returned by `feed()` are owned;
release them with `Bytes.destroy()` and `destroy_events()` respectively.

Applications using carrier shutdown can import
`std.http.h2_connection.shutdown_bridge` and call
`poll_shutdown_signal()` or `wait_shutdown_signal()` on their connection.

## Run

From the repository root:

```sh
tests/dwu/073/run_tests.sh
```

The runner resolves `KEELC`, then a local build compiler, then the sibling
development checkout, then `PATH`. It formats and checks every module and test,
runs both suites under the regular and `--sanitize=mem` paths, and finishes with
`git diff --check`.

Expected final line:

```text
tests=2 skipped=0 diff_check=clean
```
