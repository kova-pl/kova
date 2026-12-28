import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get('KOVA_BIN', ROOT / 'build' / 'kova')).resolve()


class BufMemoryWriterViews(unittest.TestCase):
    def invoke(self, source, *args):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.kova'
            path.write_text(source, encoding='utf-8')
            return subprocess.run(
                [str(KOVA), *args, str(path)], cwd=directory,
                env={**os.environ, 'KOVA_STD_DIR': str(ROOT / 'std'),
                     'KEEL_STD_DIR': str(ROOT / 'std')},
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120,
            )

    def test_snapshots_and_views(self):
        result = self.invoke(r'''
import std.fmt.{Buf}
import std.io.{MemoryWriter, Writer}
import std.bytes.{Bytes, BytesErr}

fn check_buf(text: String, size: i64) {
    let requested: i64 = 24
    let mut buf: Buf = Buf.with_capacity(requested)
    let capacity: i64 = buf.capacity()
    assert(capacity >= 24)
    assert(buf.try_reserve(-1).is_err())
    assert(buf.try_reserve_total(-1).is_err())
    assert(buf.try_reserve(9223372036854775807).is_err())
    assert(buf.capacity() == capacity)
    assert(buf.len() == 0)
    buf.push_str(text)
    let length: i64 = buf.len()
    assert(length == size)
    let first: String = buf.as_str()
    let second: String = buf.finish()
    buf.clear()
    buf.push_str("replacement")
    assert(first == text)
    assert(second == text)
    let last: String = buf.into_string()
    assert(last == "replacement")
    assert(first == text)
    assert(second == text)
}

fn main() {
    check_buf("", 0)
    check_buf("123456789012345678\0界", 22)
    check_buf("1234567890123456789\0界", 23)
    check_buf("12345678901234567890\0界", 24)
    let mut writer = MemoryWriter.new()
    assert((writer.to_str() catch { "error" }) == "")
    let text = "12345678901234567890\0界"
    assert((writer.write(text.as_bytes()) catch { 0 }) == 24)
    let copied: Result[Bytes, BytesErr] = writer.to_bytes()
    let snapshot = copied catch { assert(false); return }
    defer snapshot.drop()
    let view: []u8 = writer.as_slice()
    assert(snapshot.eq(view))
    assert(builtin.addr(snapshot.as_slice().as_ptr()) != builtin.addr(view.as_ptr()))
    assert(view.len() == 24 && view[20] == 0 && view[23] == 140)
    writer.clear()
    let truncated: [2]u8 = [231, 149]
    assert((writer.write(truncated[..]) catch { 0 }) == 2)
    assert(match writer.to_str() { Err(BytesErr.InvalidText) => true, _ => false })
    assert(snapshot.eq(text.as_bytes()))
    let address = builtin.addr(writer.as_slice().as_ptr())
    let moved: Bytes = writer.into_bytes()
    assert(builtin.addr(moved.as_slice().as_ptr()) == address)
    assert(moved.eq(truncated[..]))
    moved.drop()
    assert(snapshot.eq(text.as_bytes()))
}
''', 'run')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_invalid_uses(self):
        for setup, use, code in [
            ('let mut buf = Buf.with_capacity(24)\n    let owned = buf.into_string()',
             'assert(buf.finish() == "")', 'E0208'),
            ('let mut writer = MemoryWriter.new()\n    let owned = writer.into_bytes()',
             'writer.clear()', 'E0208'),
            ('let mut writer = MemoryWriter.new()\n    let view = writer.as_slice()',
             'writer.clear()\n    assert(view.len() == 0)', 'E0712'),
        ]:
            with self.subTest(use=use):
                source = f'''import std.fmt.{{Buf}}
import std.io.{{MemoryWriter}}
fn main() {{
    {setup}
    {use}
}}
'''
                result = self.invoke(source, 'check', '--format=json')
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                diagnostics = json.loads(result.stdout)['targets'][0]['diagnostics']
                self.assertIn(code, [item['code'] for item in diagnostics], str(diagnostics)[:400])
