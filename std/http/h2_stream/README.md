# HTTP/2 stream bodies

`H2Multiplexer` wraps the transport-independent `H2Connection`. The transport
driver calls `feed` with received bytes, releases the returned control events
with `destroy_events`, and writes bytes drained by `take_output`.
`wait_output` parks the output driver until bytes are queued. Use one
connection-wide owner and keep it alive until the driver and body tasks
have returned. Construct it and run the driver outside temporary memory
scopes so connection buffers can survive across calls.

Clients create request streams with `open`. Servers obtain stream IDs from
the initial `Headers` events and send a response header block before writing
body bytes. Both endpoints use the same body operations.

- `read` appends up to the requested number of bytes and returns zero at
  clean EOF. Read credit is returned for the bytes actually delivered.
- `write` sends at most one DATA frame and returns the number of bytes
  accepted from the supplied offset. Continue at the next offset before
  sending the next body chunk. `finish` sends an empty END_STREAM, including
  when the DATA windows are exhausted. Ending with trailers uses
  `send_headers` with `end_stream` set.
- `wait_send_window` observes available credit. Another writer can spend
  this credit before the caller writes.
- Blocking operations take an absolute monotonic deadline in nanoseconds.
  Zero disables the deadline. Flow-control and body waits park on carrier
  completions and release the connection gate while parked.

`reset` sends RST_STREAM. A received RST_STREAM takes effect during `feed`.
Either direction wakes pending operations and preserves the first reset code
in `H2BodyError.Reset`. Reset discards unread DATA and returns its credit to
the connection. DATA already sent remains charged until the peer sends
WINDOW_UPDATE. The engine retires the reset stream's windows and frees its
protocol slot immediately. Call `release` after the body is closed and its
users have returned to reclaim the application-side record. This also
discards and returns credit for any unread bytes on normal closure.

## Bounded gzip

Import `std.http.h2_stream.gzip` to use `gzip_body_writer` and
`gzip_body_reader` with the limits from
`std.compress.bounded_stream.gzip_stream`. Select the content coding through
your HTTP headers. Write expanded chunks to the adapter, then call `finish`
to send the encoded body and END_STREAM through the multiplexer. The reader
accepts encoded chunks as DATA arrives and releases wire credit along the way.
It delivers bounded expanded chunks after the codec validates end-of-input.

Time limits apply to body and flow-control waits. A timed-out reader retains
the encoded input it has accepted, and a timed-out writer can resume
`finish` at the unsent byte. RST_STREAM wakes both kinds of wait, cancels
their codec state, and surfaces the original HTTP/2 error code. Codec calls
run synchronously outside the connection gate and check for reset between
steps. Close each adapter after its final operation.

## Bounded deflate

Import `std.http.h2_stream.deflate` to use `deflate_body_writer` and
`deflate_body_reader` with the limits from
`std.compress.bounded_stream.deflate_stream`. The HTTP content coding wraps
the raw Deflate stream in a zlib header and Adler-32 trailer. The compressed
limit includes that framing. The reader checks the zlib window and checksum
before delivering expanded bytes. A codec error leaves the stream available
for the application to send an error response or reset it to discard unread
DATA.

The bounded gzip codec supports stored Deflate blocks. The bootstrap compiler
requires the gzip and deflate adapters to be imported in separate compilation
units because their underlying bounded packages export the same type names.
