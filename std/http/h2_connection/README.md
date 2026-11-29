# `std.http.h2_connection`

An RFC 9113 HTTP/2 connection engine with explicit HPACK, flow-control,
scheduling, and reset-admission state.

## Core API

```keel
let mut client = H2Connection.client() catch |error| { ... }
defer client.destroy()

let wire = client.take_output() catch |error| { ... }
// Write `wire`, then destroy it.

let events = client.feed(received_bytes) catch |error| { ... }
// Release every event.
destroy_events(events)
```

`feed()` accepts complete or partial frame octets and buffers an incomplete
frame until more data arrives. `take_output()` returns all currently serialized
frames and resets the outbound queue. Received DATA and header-field payloads
are owned by the caller through events.

Local SETTINGS take effect for incoming frames when the peer acknowledges
them. `local_settings()` reports the most recently advertised values. The
acknowledged `max_header_list_size` also raises the decoder's hard per-block
allocation limit. Advertised decreases are enforced after HPACK decoding as
stream-level errors so an in-flight block cannot desynchronize HPACK state or
tear down unrelated streams.

- `H2Connection.create(H2ConnectionConfig)` constructs either endpoint.
- `open_stream()` / `open_stream_ends()` initiate client streams.
- `send_headers()` sends response headers, trailers, or additional response
  blocks.
- `queue_data()` / `queue_text()` enqueue DATA and `pump()` emits fair,
  flow-controlled DATA frames.
- `acknowledge_data(stream_id, amount)` returns credit for bytes delivered by
  DATA events on that stream. Acknowledge each byte once, in whole events or
  in batches. The engine credits padding and discarded DATA automatically.
  Credit for delivered bytes still outstanding after the receive side closes
  updates the connection window.
- `stream_count()` and `active_stream_count()` count live streams. Closed
  stream IDs remain queryable through `stream_state()` after the engine
  releases their window and queue records.
- `begin_goaway()` / `finish_goaway()` implement graceful draining.
- `request_shutdown()` / `poll_shutdown()` provide the runtime-independent
  shutdown hook.

## Optional adapters

- `std.http.h2_connection.transport.H2Transport` wraps split TCP halves.
- `std.http.h2_connection.shutdown_bridge` adds methods for
  `std.sync.shutdown.ShutdownController`.

Connection errors return `H2Error`. When an error is connection-scoped the
engine also queues a GOAWAY carrying `error.code`; stream-scoped failures send
RST_STREAM and leave the connection usable.

## Boundaries

- `frame.keel`: RFC frame headers and serialization.
- `settings.keel`: SETTINGS codec and effective-value merging.
- `flow.keel`: signed connection and stream windows.
- `header_block.keel`: HPACK synchronization and pseudo-header validation.
- `reset_guard.keel`: burst and sliding-window rapid-reset admission.
- `stream.keel`: stream state, queue, and lifecycle.
- `connection.keel`: handshake, frame dispatch, state machine, and scheduler.

The engine deliberately owns no socket. TCP integration is optional through
`transport.keel`, and shutdown integration is optional through
`shutdown_bridge.keel`.
