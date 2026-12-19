"""A consumed buffer still yields a readable snapshot, including NUL bytes."""


def test_owned_snapshot_survives_buffer_drop(kova):
    source = kova.source("snapshot.kova", """
import std.bytes.{Bytes}
import std.encoding.{ByteString}

fn snapshot(size: i64) -> ByteString {
    let mut bytes = Bytes.try_with_capacity(size) catch { assert(false); return ByteString.from_str("") }
    for i in 0..size {
        bytes.push_byte(builtin.truncate[u8](i)) catch { assert(false) }
    }
    return ByteString.from_owned_bytes(move bytes)
}

fn main() {
    for size in 0..34 {
        let data = snapshot(size)
        assert_eq(data.len(), size)
        for i in 0..size { assert(data.at(i) == Some(builtin.truncate[u8](i))) }
    }
}
""")
    kova.run("run", "--verify-llvm", "--sanitize=mem", source)
