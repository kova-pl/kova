# `std.http.mw_compress`

Negotiated, bounded response compression for the HTTP middleware layer.

```kovar
import std.http.mw_compress.{Compress, CompressionLimits}

let middleware = try Compress.create(CompressionLimits.new())
let outcome = try middleware.apply(request, response, extra_headers)
defer outcome.close()

// `outcome.extra_headers` carries Content-Encoding and Vary.
// `outcome.body_bytes()` returns the negotiated payload bytes.
```

## Negotiation

`Accept-Encoding` is parsed as an RFC 9110 list. Matching is
case-insensitive, repeated fields are combined, and `x-gzip` is accepted as
an alias for `gzip`.

- `gzip` is preferred over `deflate` when their weights tie.
- An explicit `identity` weight competes with compression weights.
- An unlisted identity coding is the fallback when no supported compressor
  is acceptable; it is not an implicit preference over an explicitly accepted
  compressor.
- `q=0` excludes a coding. Explicit coding entries override `*`.
- If every coding, including identity, is excluded, the middleware returns
  `CompressError.NotAcceptable`.
- Malformed q-values are ignored rather than rounded.

## Response policy

Compression is skipped for `HEAD`; 1xx, 204, 205, 206, and 304 responses;
empty or sub-threshold bodies; response bodies that already carry
`Content-Encoding`; and non-compressible media types. Text, JSON, XML,
JavaScript, SVG, WebAssembly, GraphQL, form data, and OpenType fonts are
compressible. `text/event-stream` and pre-compressed media types are not.

Responses that remain eligible but negotiate identity are returned unchanged
except that `Vary: Accept-Encoding` is added. If the encoded body would not
be smaller, identity is used when acceptable; when the request excludes
identity, the acceptable encoded body is retained instead. Existing `Vary`
fields are preserved, case-insensitive duplicates are avoided, and
`Vary: *` is not rewritten.

## Bounds

`CompressionLimits` bounds the source size, encoded size, total middleware
working memory, streaming chunk size, and Deflate window:

| Field | Meaning |
| --- | --- |
| `min_bytes` | Smallest body considered for compression |
| `max_input_bytes` | Uncompressed body ceiling |
| `max_output_bytes` | Encoded body ceiling, including gzip or zlib framing |
| `max_memory_bytes` | Caller-owned source plus encoder input/output buffers, chunk copies, framing, and encoder scratch |
| `max_chunk_bytes` | Largest write chunk; `0` disables chunk splitting |
| `max_window_bytes` | Deflate back-reference distance, `0..=32768` |

The caller-owned source String is part of the working-memory budget together
with the encoder input copy, both output buffers, the chunk copy, framing
bytes, the drain scratch buffer, and the encoder's fixed 32 KiB hash table.
Peak live allocations are accounted for before work starts. Limit failures
return a typed `CompressError`; they never publish a partial encoded body.

## Binary output

The bootstrap HTTP response type carries `String` bodies, while compressed
payloads can contain NUL bytes. `CompressedResponse` therefore keeps status,
content type, and extra headers beside an owned byte buffer. `body_bytes()`
exposes the payload to a byte-oriented wire layer; `text_body()` is available
only for identity outcomes.

The bootstrap compiler flattens package declarations into one namespace and
the bounded gzip and Deflate packages both export `BoundedError` and
`BoundedLimits`. This package uses the bounded Deflate writer for both
content codings, adds RFC 1952 framing around it for gzip, and adds RFC 1950
zlib framing with an Adler-32 trailer for deflate.
