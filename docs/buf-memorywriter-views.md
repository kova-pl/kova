# Buf and MemoryWriter: snapshots and views

Use `Buf` from `std.fmt` for text and `MemoryWriter` from `std.io` for bytes.

| Method | Result | Can the source be reused? |
| --- | --- | --- |
| `Buf.as_str()` or `Buf.finish()` | Independent `String` snapshot | Yes, even while the snapshot is live |
| `Buf.into_string()` | Owned `String` | No, consumes the buffer |
| `MemoryWriter.as_slice()` | Borrowed byte view | Mutate or consume only after the last use of the view |
| `MemoryWriter.to_bytes()` | Independent byte snapshot | Yes, even while the snapshot is live |
| `MemoryWriter.into_bytes()` | Transferred byte storage | No, consumes the writer |

`Buf.with_capacity(capacity: i64)` requests a minimum capacity in bytes, not an initial length. Negative requests and totals exceeding the runtime u32 length or native allocation including the terminator fail with `BufferFull` in fallible methods. `Buf.capacity()` and `Buf.len()` return `i64` byte counts. For example, `"a\0界"` occupies five bytes: one for `a`, one for the embedded zero and three for `界`.

Both snapshot APIs on `Buf` preserve the full text, including embedded zeros. Snapshots survive clearing, rewriting or dropping the source. For arbitrary bytes, use the byte APIs rather than a text conversion.
