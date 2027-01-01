# `std.compress.zstd_stream`

Incremental Zstandard frame adapters written in
[Kova](https://github.com/kova-pl/kova).

## Decoder

`ZstdDecoder` accepts compressed bytes with `write`, exposes decoded bytes with
`read`, and requires `finish` before reporting a complete stream. It handles:

- raw, RLE, and compressed blocks;
- predefined, RLE, compressed, and repeated FSE tables;
- Huffman literals, including one-stream and four-stream forms;
- optional XXH64 content checksums;
- skippable frames (single skippable frame under `ZstdTrailingPolicy.Reject`, or concatenated data/skippable frames under `ZstdTrailingPolicy.Concatenated`);
- strict truncation, trailing-garbage, reserved-bit, and reserved-block checks.

`ZstdLimits` independently bounds the advertised window, compressed input,
expanded output, and expansion ratio. The matching limit error is sticky.

## Encoder

`ZstdEncoder` writes a valid single Zstandard frame incrementally. It chooses
raw or RLE blocks, emits a final empty block from `finish`, and can append an
XXH64 content checksum.

```kova
import std.bytes.bytesize.{ByteSize}

fn encode_chunks() -> Result[void, ZstdErr] {
    let limits = ZstdLimits.defaults()
    let options = ZstdOptions.defaults()
    let mut encoder = try ZstdEncoder.create(limits, options)
    defer encoder.close()
    try encoder.write(ByteString.from_str("first chunk"))
    let first = try encoder.read(ByteSize.b(builtin.lossy_to[u64](encoder.available())))
    defer first.drop()
    try encoder.finish()
    let tail = try encoder.read(ByteSize.b(builtin.lossy_to[u64](encoder.available())))
    defer tail.drop()
    return Ok(void)
}
```

Use `finish`/`finalize` exactly once for a successful frame, drain `read` as
often as needed, and call `close` on every non-completed path. No implicit
destructor is provided by the language, so `close` is the deterministic
resource-release point.

`encode_all` and `decode_all` are convenience wrappers for one complete input.
