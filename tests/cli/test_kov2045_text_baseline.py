import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
DATA = json.loads(Path(__file__).with_name('text_baseline.json').read_text(encoding='utf8'))


def probe():
    yield 'import std.unicode.text.{graphemes, grapheme_count}'
    yield 'import std.bytes.{Bytes}'
    yield 'import std.text.{byte_len, byte_at, char_count}'
    for index, row in enumerate(DATA['valid']):
        name, text, encoded, offsets, clusters = row
        raw = bytes.fromhex(encoded)
        yield f'fn check_{name}() -> i64 {{'
        yield 'let mut buf = Bytes.new()'
        for value in raw:
            yield f'buf.push_byte({value} as u8) catch {{ return 1 }}'
        if name == 'nul':
            yield 'let rejected = buf.to_str() catch { return 0 }'
            yield 'return 12\n}'
            continue
        yield 'let text = buf.to_str() catch { return 2 }'
        yield f'if byte_len(text) != {len(raw)} {{ return 3 }}'
        for offset, value in enumerate(raw):
            yield f'if byte_at(text, {offset}) as i64 != {value} {{ return 4 }}'
        yield f'if char_count(text) != {len(offsets)-1} {{ return 5 }}'
        yield f'if (grapheme_count(text) catch -1) != {len(clusters)-1} {{ return 6 }}'
        yield 'let mut cursor = graphemes(text) catch { return 7 }'
        for position, (start, end) in enumerate(zip(clusters, clusters[1:])):
            yield f'let Some(part{position}) = cursor.next() else {{ return 8 }}'
            yield f'if part{position}.cluster.start != {start} || part{position}.cluster.end != {end} {{ return 9 }}'
            yield f'cursor = part{position}.rest'
        yield 'if let Some(extra) = cursor.next() { return 10 }'
        yield 'return 0\n}'
    for name, encoded in DATA['invalid'].items():
        yield f'fn check_{name}() -> i64 {{'
        yield 'let mut buf = Bytes.new()'
        for value in bytes.fromhex(encoded):
            yield f'buf.push_byte({value} as u8) catch {{ return 1 }}'
        yield 'let unexpected = buf.to_str() catch { return 0 }'
        yield 'return 11\n}'
    yield 'fn main() -> i64 {'
    names = [row[0] for row in DATA['valid']] + list(DATA['invalid'])
    for index, name in enumerate(names):
        yield f'let result{index} = check_{name}()'
        yield f'if result{index} != 0 {{ return {index*16} + result{index} }}'
    yield 'return 0\n}'


class TextBaseline(unittest.TestCase):
    def test_inventory(self):
        from tests.cli.text_inventory import inventory

        entries = inventory()['entries']
        actual = sorted(f"{location} {entry['name']}" for location, entry in entries.items())
        self.assertCountEqual(Path(__file__).with_name('text_entries.txt').read_text().splitlines(), actual)

    def test_vectors(self):
        self.assertCountEqual([row[0] for row in DATA['valid']],
                              ['empty', 'nul', 'inline', 'heap', 'accent', 'supplementary', 'family'])
        self.assertEqual(set(DATA['invalid']), {'truncated', 'overlong', 'surrogate', 'continuation'})
        for name, text, encoded, offsets, clusters in DATA['valid']:
            with self.subTest(name=name):
                self.assertEqual(text.encode().hex(), encoded)
                self.assertEqual(offsets, [len(text[:pos].encode()) for pos in range(len(text)+1)])
                self.assertEqual(clusters, offsets if text.isascii() else [0, offsets[-1]])
        for name, encoded in DATA['invalid'].items():
            with self.subTest(name=name), self.assertRaises(UnicodeDecodeError):
                bytes.fromhex(encoded).decode()

    def test_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'baseline.kova'
            source.write_text('\n'.join(probe()), encoding='utf8')
            result = subprocess.run([os.environ['KOVA_BIN'], 'run', str(source)], cwd=ROOT,
                                    capture_output=True, timeout=180)
            self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode(errors='replace')[:1500])
