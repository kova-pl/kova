# `std.compress.gzip`

RFC 1952 gzip framing for [Kova](https://github.com/kova-pl/kova). The package
is written against the `*.kova` source layout and is compiled here from
`*.kova` files for the current bootstrap toolchain.

## API

- `GzipHeader`, `GzipHeaderRead`, and `GzipLimits` describe a bounded member
  header and its parse limits.
- `read_header` parses one header at a caller-selected byte offset. Its result
  owns copies of optional header fields; call `destroy()` on the returned
  `GzipHeaderRead` (or its `header`) once all header copies are out of use.
- `write_header` serializes a header and recomputes `FHCRC` when requested.
- `encode_stored` emits one member with a CRC32 and `ISIZE` trailer.
- `decode` validates every concatenated member and returns their combined
  payload.
- `crc32_bytes` exposes the IEEE 802.3 CRC used by the trailer.

Every parse checks the magic, compression method, reserved flag bits, optional
field bounds, header CRC, trailer length, CRC32, and ISIZE. Errors are reported
with distinct `GzipError` variants.

## DEFLATE boundary

This package owns the gzip member container. Its bundled encoder and decoder
currently use RFC 1951 stored (`BTYPE=00`) blocks so the framing and checksum
tests are independent of Huffman table construction. Fixed and dynamic Huffman
blocks report `GzipError.UnsupportedDeflate`; the separate
`std.compress.deflate` package owns those RFC 1951 codecs. The reserved
`BTYPE=11` encoding reports `GzipError.MalformedDeflate`.
