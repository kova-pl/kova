# DWU 008: RFC 7541 HPACK

This directory validates the Kova standard-library HPACK package in
`std/http/hpack/`.

## Coverage

- RFC 7541 Appendix C.2 literal and indexed representations.
- Appendix C.3 and C.4 request sequences without and with Huffman coding.
- Appendix C.5 and C.6 response sequences, including 256-byte dynamic-table
  eviction behavior.
- Integer prefix round-trips and overflow rejection.
- Huffman EOS, padding, and malformed-payload rejection.
- Dynamic table resizing, FIFO eviction, oversized-entry clearing, and strict
  negotiated-max enforcement.
- Invalid indices, truncated blocks, post-field size updates, and size updates
  above the negotiated limit.
- Decoded header-list limits for indexed, raw literal, and Huffman-coded fields.
- Opaque octets in raw and Huffman literals, indexed fields, and indexed names.
- Encoder allocation failures, including retrying queued size updates and
  preserving the live dynamic table after staged evictions.

`HpackDecoder.create` defaults to a 64 KiB decoded header-list limit per block.
`HpackDecoder.create_with_header_list_limit` takes `ByteSize` values for the dynamic table and decoded header list.
Decoded fields own their name and value `Bytes`. Use `Bytes.to_str()` when a
caller needs UTF-8 text, and `destroy_decoded_headers` to release the list.
`HeaderField.new` accepts text and `HeaderField.from_bytes` borrows byte buffers
for encoding. The dynamic table copies inserted fields into its own storage.

## Run

The compilable test sources use the `.kova` suffix because the current bootstrap
`kova` consumes `.kova`; documentation for the Kova project uses `.kova`.

```sh
tests/dwu/008/run.sh
```

The runner builds both test binaries in a fresh temporary directory, executes
them, and runs the package-local encoder rollback test before cleanup. It looks for `build/kova`, then an
executable `build/*/kova` in the repository, then `kova` on `PATH`. Set `KOVA`
to override compiler discovery with a command name or a compiler path. Relative
compiler paths are resolved from the repository root.
