"""Inject probes into a verified std copy. Never execute unauthorized writes."""
from pathlib import Path
import shutil
import sys
import tempfile

from test_kov2069_manager_slots import check


def main():
    source = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        (root / "bin").mkdir()
        compiler = Path(shutil.copy2(Path(sys.argv[1]).resolve(), root / "bin"))
        shutil.copytree(source / "std", root / "std")
        path = root / "std/io/write_buf.kova"
        original = path.read_text(encoding="utf-8")
        check(compiler, root, path, [])
        for body in (
            "unsafe { self.advance(1) }",
            "unsafe { self.set_init(1) }",
            "return unsafe { self.unfilled_ptr() }",
            "unsafe { let _ = WriteBuf.fill_pinned(buffer, 0, 0, false) }",
            "unsafe { let _ = write_buf_slice(buffer.address(), 1) }",
            "unsafe { let _ = write_buf_slice_mut(buffer.address(), 1) }",
            "self.filled = 1",
            "self.initialized = 1",
            "unsafe { let _ = self.data }",
            "let _ = WriteBuf { backing: None, slots: None, data: 1, cap: 4, filled: 4, initialized: 4 }",
        ):
            result = " -> *mut u8" if body.startswith("return") else ""
            probe = "impl WriteBuf { fn unrelated(mut self, buffer: ArenaDmaBuffer)" + result + " { " + body + " } }"
            path.write_text(original + "\n" + probe + "\n", encoding="utf-8")
            try:
                check(compiler, root, path, ["E0223"])
            except AssertionError as error:
                raise AssertionError(body) from error

        for probe in (
            "impl WriteBuf { fn unrelated(move self) -> usize { "
            "let WriteBuf { data, .. } = move self; return data } }",
            "impl ArenaDmaBuffer { fn unrelated(mut self) { self.size = 16384 } }",
            "impl ArenaDmaBuffer { fn unrelated(mut self, p: *const u8) { self.data = p } }",
            "impl ArenaDmaBuffer { fn unrelated(mut self, p: *mut u8) { self.arena = p } }",
            "impl ArenaDmaBuffer { fn unrelated(move self) -> usize { "
            "let ArenaDmaBuffer { size, .. } = move self; return size } }",
            "impl ArenaDmaBuffer { fn unrelated(a: *mut u8, p: *const u8) -> ArenaDmaBuffer { "
            "return ArenaDmaBuffer { arena: a, data: p, size: 16384 } } }",
            "impl PinnedRead { fn unrelated(mut self) { self.progress = Ok(16384) } }",
            "impl PinnedBytes { fn unrelated(mut self) { self.count = 16384 } }",
        ):
            path.write_text(original + "\n" + probe + "\n", encoding="utf-8")
            check(compiler, root, path, ["E0223"])

        path.write_text(original, encoding="utf-8")
        outside = root / "escape.kova"
        outside.write_text("""package escape
import std.io.{PinnedBytes}
fn bad(move p: PinnedBytes) -> []u8 { return p.filled() }
fn main() -> i64 { return 0 }
""", encoding="utf-8")
        check(compiler, root, outside, ["E0201"])


if __name__ == "__main__":
    main()
