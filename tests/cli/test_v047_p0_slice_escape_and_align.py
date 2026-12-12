"""Exercise v0.4.7 borrow and layout rules through the compiler CLI."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]


class SliceEscapeAndAlignTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="kova-v047-p0-"))
        executable = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.kova = Compiler(executable, Path(directory))

    def test_stack_slice_cannot_escape_inside_struct(self):
        for expression in ("return Wrap { s: items[..] }", "Wrap { s: items[..] }"):
            with self.subTest(expression=expression):
                source = self.kova.source("stack_slice.kova", f"""\
struct Wrap {{ s: []u8 }}
fn leak() -> Wrap {{
    let items: [2]u8 = [1, 2]
    {expression}
}}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_struct_parameters_cannot_launder_borrows(self):
        for field_type in ("[]u8", "ref Entry"):
            with self.subTest(field_type=field_type):
                source = self.kova.source("borrowed_parameter.kova", f"""\
struct Entry {{ value: i64 }}
struct Wrap {{ item: Option[{field_type}] }}
fn leak(input: Wrap) -> Option[Wrap] {{ Some(input) }}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_struct_slice_can_be_read_locally(self):
        source = self.kova.source("local_slice.kova", """\
struct Wrap { s: []u8 }
fn copy_first(input: Wrap) -> u8 { input.s[0] }
fn main() -> i64 {
    let items: [2]u8 = [1, 2]
    let wrapped = Wrap { s: items[..] }
    assert_eq(copy_first(wrapped), 1u8)
    return 0
}
""")
        self.kova.run("run", source)
