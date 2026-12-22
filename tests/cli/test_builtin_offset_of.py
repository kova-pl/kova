"""CLI coverage for builtin.offset_of validation and legacy-name rejection."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class BuiltinOffsetOfTests(unittest.TestCase):
    def check_rejected(self, expression: str, message: str) -> None:
        source = f"""\
package builtin_offset_of_negative

struct Inner {{ value: i64 }}
struct Outer {{ inner: Inner, scalar: i64, items: [2]i64 }}
enum Choice {{ Empty }}

fn main() -> i64 {{ return {expression} }}
"""
        with tempfile.TemporaryDirectory(prefix="kova-offset-of-") as directory:
            path = Path(directory) / "case.kova"
            path.write_text(source, encoding="utf-8")
            result = subprocess.run(
                [str(KOVA), "check", str(path)],
                cwd=directory,
                env={**os.environ, "KEEL_FRONTEND_CACHE": "0"},
                capture_output=True,
                text=True,
                timeout=90,
            )
        self.assertNotEqual(result.returncode, 0, message)

    def test_unknown_field_is_rejected(self) -> None:
        self.check_rejected(
            "builtin.offset_of[Outer](missing)", "unknown offset_of field must fail"
        )

    def test_non_struct_target_is_rejected(self) -> None:
        self.check_rejected(
            "builtin.offset_of[i64](value)", "scalar offset_of target must fail"
        )

    def test_enum_target_is_rejected(self) -> None:
        self.check_rejected(
            "builtin.offset_of[Choice](Empty)", "enum offset_of target must fail"
        )

    def test_indexed_path_is_rejected(self) -> None:
        self.check_rejected(
            "builtin.offset_of[Outer](items[0])", "indexed offset_of path must fail"
        )

    def test_extra_type_arguments_are_rejected(self) -> None:
        self.check_rejected(
            "builtin.offset_of[Outer, i64](inner)",
            "offset_of must reject extra type arguments",
        )

    def test_private_field_from_another_package_is_rejected(self) -> None:
        source = """\
package builtin_offset_of_private_negative
import std.bytes.{Bytes}
fn main() -> i64 { return builtin.offset_of[Bytes](data) }
"""
        with tempfile.TemporaryDirectory(prefix="kova-offset-private-") as directory:
            path = Path(directory) / "case.kova"
            path.write_text(source, encoding="utf-8")
            result = subprocess.run(
                [str(KOVA), "check", str(path)],
                cwd=directory,
                env={**os.environ, "KEEL_FRONTEND_CACHE": "0"},
                capture_output=True,
                text=True,
                timeout=90,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("private", result.stderr)

    def test_legacy_layout_names_are_rejected(self) -> None:
        self.check_rejected("sizeof[i64]()", "bare sizeof must fail")
        self.check_rejected("builtin.sizeof[i64]()", "builtin.sizeof must fail")
        self.check_rejected("alignof[i64]()", "bare alignof must fail")
        self.check_rejected("builtin.alignof[i64]()", "builtin.alignof must fail")

