# `std.compress.bounded_stream`

Bounded, chunk-oriented adapters over the repository's Deflate and gzip
codecs. Sources use the `*.kova` extension for the active bootstrap toolchain;
the package contract is written in [Kova](https://github.com/kova-pl/kova)
`*.kova` sources.

The adapters are split into two packages:

- `std.compress.bounded_stream.deflate_stream`
- `std.compress.bounded_stream.gzip_stream`

The bootstrap compiler flattens private top-level names from imported packages
into one namespace. Importing `std.compress.deflate` and `std.compress.gzip`
into the same compilation unit therefore collides on helpers such as
`input_byte`, `decode`, and `encode_stored`. The split keeps each adapter on a
single compression import while exposing the same `BoundedError` and
`BoundedLimits` contract.

## Deflate

```kova
import std.compress.bounded_stream.deflate_stream.{
    BoundedError, BoundedLimits, DeflateReader, DeflateWriter,
}
```

`DeflateWriter.create(limits)` accepts uncompressed chunks with `write`, emits
one RFC 1951 stream on `finish`, and exposes the compressed bytes in bounded
`read(dst, max_bytes)` calls. `DeflateReader.create(limits)` accepts compressed
chunks with `feed`, validates the complete stream on `finish_input`, and
exposes expanded bytes through `read`.

The writer searches back-references only within `max_window_bytes` and checks
`max_compressed_bytes` before each emitted byte reaches its output buffer.
Output is never materialized past the compressed quota; an oversized stream
fails without first building a complete temporary encoder buffer.

The reader validates the same stored, fixed, and dynamic Huffman blocks as
`std.compress.deflate`, but uses a non-materializing walker first. That walker
returns `TrailingData` unless the final block ends exactly at the last input
byte and enforces `max_window_bytes` against every back-reference distance.
The actual expansion is delegated to `std.compress.deflate.decode`.

## Gzip

```kova
import std.compress.bounded_stream.gzip_stream.{
    BoundedError, BoundedLimits, GzipMemberPolicy, GzipReader, GzipWriter,
}
```

`GzipWriter` emits one RFC 1952 member using `std.compress.gzip` stored blocks.
The writer computes CRC32 and ISIZE from the buffered payload. gzip finalizers
copy codec output into independently owned buffers before entering the finished
state, so destroying an enclosing arena cannot invalidate later reads or close.

`GzipReader.create(limits)` accepts exactly one member. Use
`GzipReader.create_with_policy(limits, GzipMemberPolicy.Concatenated)` to
accept concatenated members, bounded by `max_members`.

Every member header is parsed by `std.compress.gzip.read_header`; every trailer
is verified by `std.compress.gzip.decode`, including CRC32 and ISIZE. A
non-gzip byte after a valid member returns `TrailingData`; a second member under
the single-member policy returns `MultiMemberUnsupported`; a truncated header,
body, or trailer returns `Truncated`.

The gzip package currently owns stored-block Deflate framing only. Fixed and
dynamic blocks return `UnsupportedDeflate`; use `deflate_stream` for the raw
RFC 1951 codecs.

## Limits

`BoundedLimits.new()` installs conservative defaults. Each field is
independent:

| Field | Meaning |
| --- | --- |
| `max_compressed_bytes` | Total bytes accepted by `feed` / emitted by the writer |
| `max_expanded_bytes` | Absolute expanded-output ceiling |
| `max_window_bytes` | Maximum Deflate back-reference distance, `0..=32768` |
| `max_chunk_bytes` | Largest single `write` / `feed` chunk; `0` disables |
| `max_expansion_ratio` | Expanded bytes per compressed byte; `0` disables |
| `max_members` | Gzip member ceiling |
| `max_header_bytes` | Gzip header and optional-field ceiling |

Limit failures are explicit: `CompressedLimitExceeded`,
`ExpandedLimitExceeded`, `ExpansionRatioExceeded`, `WindowLimitExceeded`,
`ChunkLimitExceeded`, `MemberLimitExceeded`, and `HeaderLimitExceeded`.

## Cancellation and ownership

`DeflateWriter`, `DeflateReader`, `GzipWriter`, and `GzipReader` are `@unique`
linear owners. Copying one is a compile error; transfer it with `move` and pass
the owner itself across helper boundaries rather than duplicating its buffer
handles.

`cancel()` is sticky. It records `BoundedError.Cancelled`, releases buffered
input/output immediately, and every later borrowed operation returns that same
error. Fatal validation, quota, CRC, and ISIZE failures are sticky in the same
way.

`close(move self)` consumes the adapter and releases all remaining buffers.
Register it with `defer` immediately after construction or bind the adapter with
`using`. Do not retain an adapter after close. Adapter `read` results are
appended to the caller's destination buffer; the adapters own their internal
buffers and never return borrowed slices.
