# `std.http.file_server`

`std.http.file_server` serves static assets from any
`std.fs.capability.Fs` backend. The same service runs over a rooted `OsFs`,
an immutable `EmbedFs`, or another capability implementation.

## Usage

```keel
import std.fs.os.{OsFs}
import std.http.{HttpRequest}
import std.http.file_server.{FileServer, FileServerConfig}

fn serve(root: String, request: HttpRequest) {
    let fs = OsFs.rooted(root) catch |_| { return }
    defer fs.destroy()
    let server = FileServer.with_config(
        fs,
        FileServerConfig.defaults().with_chunk_bytes(65536),
    )
    let response = server.handle(request) catch |_| { return }
    // Send `response.response` plus `response.extra_headers`.
}
```

`FileServer.new(fs)` and `file_server(fs)` use the defaults: `index.html`
then `index.htm`, directory listings enabled, a 64 KiB streaming chunk, and
no fallback document. `with_fallback("fallback.html")` enables a fallback for
missing paths.

## HTTP Behavior

- `GET` and `HEAD` are served; every other method returns `405` with
  `Allow: GET, HEAD`.
- Full responses and conditional evaluations include `ETag`,
  `Accept-Ranges: bytes`, and inferred `Content-Type`. Unconditional range
  responses omit `ETag`: the generic `Fs` contract has no cheap version token,
  so producing one would require reading the whole representation before a
  small range.
- `If-None-Match` supports exact, weak, list, `*`, and repeated fields, and
  returns `304`.
- `Range: bytes=...` supports bounded, open-ended, and suffix ranges. A
  single range returns `206`; malformed, multiple, or unsatisfiable ranges
  return `416` with `Content-Range: bytes */<size>`. Repeated `Range` fields
  are rejected rather than implicitly choosing one.
- Directories without a trailing slash redirect to a canonical origin-relative
  path with exactly one leading slash, percent-encoded segments, and the
  original query preserved.
  A directory with an index file serves it; otherwise a bounded HTML listing
  is generated unless listings are disabled.
- Missing paths use the configured fallback when present.

`handle()` returns the full representation body for `HEAD` so the HTTP
transport can emit the correct `Content-Length` while suppressing the body.
Use `stream()` when the caller writes the body itself. It writes file,
listing, redirect, and error bodies to the sink for `GET`, emits zero chunks
for `HEAD`, and reports an error rather than success when a file ends before
the advertised length.

## Path Confinement

The request path is percent-decoded exactly once. Raw or encoded NUL,
encoded `/` and `\`, raw `\`, dot segments, encoded dots, control bytes, and
invalid or overlong UTF-8 are rejected before the first filesystem call.
The resulting relative path is passed only to `Fs.open`, `Fs.metadata`, and
`Fs.open_dir`; confinement and `O_NOFOLLOW`-equivalent symlink-race checks
remain the backend's responsibility.

## Streaming and Cancellation

```keel
import std.http.file_server.{ByteSink, CancelToken, FileServer, FileServerErr, Prepared}

fn send(server: FileServer, request: HttpRequest, sink: dyn ByteSink,
    cancel: dyn CancelToken) -> Result[void, FileServerErr] {
    let prepared = try server.prepare(request, cancel)
    match prepared {
        Prepared.Response(response) => {
            // Send the error, redirect, listing, or 304 response.
        },
        Prepared.Body(body) => {
            // Send status, content type, and body.extra_headers first.
            let written = try body.stream(sink, cancel)
        },
    }
    return Ok(void)
}
```

`FileBody.stream()` reads at most `chunk_bytes` per backend call and checks
the cancellation token before every read and after every sink write.
Length comes from the opened file handle. A content ETag uses the SHA-256
digest of the full representation. Preparation hashes the selected bytes
for every file body, including unconditional ranges. Buffered reads verify
the selected digest before returning. Streams check the file length and
selected digest before writing the final chunk, so a changed file
cannot complete a response with stale framing or a stale validator.
`FileServer.stream()` also chunks generated bodies. File handles are closed on
success, cancellation, sink failure, backend read errors, and premature EOF.
`FileBody.stream()` and `FileServer.stream()` return
`FileServerErr.Canceled` immediately at those checkpoints. Use `prepare()`
when the transport needs to send headers before reading the body;
`FileServer.stream()` is the convenience form for sinks that buffer or label
the body themselves.

`respond()` and `serve_conn()` bridge the service to
`std.http.HttpKeepAliveConn`. They share the 1 MiB body limit used by
`handle()`. A matching `If-None-Match` returns `304` before the limit applies.
Explicit tags require a full-file digest. An oversized unconditional response
returns `HttpErr.MessageTooLarge` before reading file data. A selected range
within the limit can still be served from a larger file.

## Tests

`tests/dwu/099/run_tests.sh` runs the same behavioral suite against rooted
`OsFs` and `EmbedFs`, then adds OS symlink confinement, a live symlink-swap
race, truncation/EOF handling, bounded range reads, loopback HTTP exchange,
regular mode, and `--sanitize=mem`.
