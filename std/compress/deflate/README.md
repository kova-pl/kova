# `std.compress.deflate`

Bounded RFC 1951 raw Deflate block codec for
[Kova](https://github.com/kova-pl/kova). The checked-in source uses the `*.kova`
bootstrap extension; the public Kova source name is `deflate.kova`.

The module implements stored (`BTYPE=00`), fixed Huffman (`BTYPE=01`), and
dynamic Huffman (`BTYPE=10`) blocks. The encoder uses a 32 KiB sliding window,
canonical Huffman tables, and deterministic LZ77 matching. The dynamic encoder
emits a complete code-length alphabet and a complete 30-symbol distance tree.

## Binary API

```text
decode(input: ByteString, max_output: i64) -> Result[ByteBuffer, DeflateErr]
encode_stored(input: ByteString) -> Result[ByteBuffer, DeflateErr]
encode_stored_chunked(input: ByteString, chunk_bytes: i64) -> Result[ByteBuffer, DeflateErr]
encode_fixed(input: ByteString) -> Result[ByteBuffer, DeflateErr]
encode_dynamic(input: ByteString) -> Result[ByteBuffer, DeflateErr]
encode(input: ByteString) -> Result[ByteBuffer, DeflateErr]
```

`decode` returns a caller-owned `ByteBuffer`. `encode*` results are also
caller-owned and must be destroyed after their last use. `encode` chooses fixed
blocks for payloads below 512 bytes and dynamic blocks otherwise.

## Hex API

```text
decode_hex_bounded(encoded_hex: String, max_output: i64) -> Result[ByteBuffer, DeflateErr]
encode_stored_hex(data: String) -> Result[String, DeflateErr]
encode_fixed_hex(data: String) -> Result[String, DeflateErr]
encode_dynamic_hex(data: String) -> Result[String, DeflateErr]
encode_hex(data: String) -> Result[String, DeflateErr]
```

The hex facade exists because bootstrap `String` values are NUL-terminated while
Deflate payloads are arbitrary octets. Hex decoding is validated before the
compressed stream is inspected.

## Validation contract

- Every Huffman tree is canonical and checked for oversubscribed, incomplete,
  and out-of-range code lengths. A single one-bit literal/length or distance
  code is accepted as the RFC 1951 exception; a literal/length singleton must
  be EOB. An entirely unused distance alphabet is accepted but fails if a
  length token actually references it.
- Literal/length trees must contain the end-of-block symbol, and decode symbols
  `286`/`287` are rejected. Distance symbols `30`/`31` are rejected.
- Back-references must point into already produced output and must not exceed
  the 32 KiB window. Overlapping copies are supported.
- `max_output` is checked before every stored byte, literal, and match copy.
  Negative limits are rejected. `max_output == 0` permits empty streams only.
- Stored blocks require `LEN == ~NLEN`; truncated headers, payloads, and block
  bodies return `DeflateErr.Truncated`.
- `BTYPE=11` returns `DeflateErr.ReservedBlockType`.
- `decode` consumes exactly one raw stream. Bytes after the final block are
  rejected with `DeflateErr.TrailingData`.

This module does not parse zlib or gzip wrappers and does not expose an
incremental streaming API. The dynamic encoder favors deterministic, simple
tables over frequency-optimal Huffman construction; LZ77 still removes repeated
substrings.
