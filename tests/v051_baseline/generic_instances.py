"""Check specialization identity in emitted KIR and definition diagnostics.

Run with python3 tests/v051_baseline/generic_instances.py build/kova [--root .].
The compiler must be able to link the native host target.
"""

import argparse
from collections import Counter
import os
from pathlib import Path
import re
import tempfile
import unittest

from run import diagnostics, invoke


NATIVE = """struct Box[T] { field: T }
struct Slot[T] { field: T }
fn single[T: Copy](x: T) -> T { return x }
fn duo[A: Copy, B: Copy](a: A, b: B) -> A { return a }
fn relay[T: Copy](x: T) -> T { return single(x) }
fn unused[T: Copy](x: T) -> T { return relay(x) }
fn main() -> i64 {
    let a = single(10)
    let b = single[i64](11)
    let c = relay(12)
    let d = single(Box[i64] { field: 9 })
    let e = single[Box[i64]](d)
    let f = single(Slot[i64] { field: 42 })
    if single(true) && duo(true, 1) && f.field == 42 {
        return duo(a + b, true) + duo[i64, bool](c + e.field, false)
    }
    return 1
}
"""

# Expected numbers of call instructions per concrete specialization.
CALLS = {
    "single[i64]": 3,
    "single[bool]": 1,
    "single[Box[i64]]": 2,
    "single[Slot[i64]]": 1,
    "duo[bool,i64]": 1,
    "duo[i64,bool]": 2,
    "relay[i64]": 1,
}

MISSING = """fn single[T: Copy](x: T) -> T { return x }
fn relay[U](x: U) -> U { return single(x) }
fn main() -> i64 {
    let a = relay(10)
    let b = relay[i64](32)
    if relay(true) { return a + b }
    return 1
}
"""

CONFLICT = """fn single[T: Copy](x: T) -> T { return x }
fn relay[A, B](x: A, y: B) -> A { return single(if true { x } else { y }) }
fn main() -> i64 { return 42 }
"""


class Instances(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
                        KEEL_STD_DIR=str(ROOT / "std"), KOVA_STD_DIR=str(ROOT / "std"),
                        KEEL_CGU_CACHE="0", KEEL_FRONTEND_CACHE="0",
                        KEEL_GLOBAL_CACHE_DIR=str(self.work / "cache"))
        self.source = self.work / "main.kova"
        self.exe = self.work / "app"

    def test_emitted_instances(self):
        self.source.write_text(NATIVE)
        kir = self.work / "module.kir"
        build = invoke([CLI, "build", self.source, "--opt=0", f"--emit-cbpir={kir}",
                        "--format=json", "-o", self.exe], self.work, self.env)
        self.assertEqual(build["exit"], 0, build)
        native = invoke([self.exe], self.work, self.env)
        self.assertEqual(native["exit"], 42, native)
        text = kir.read_text()
        prefix = r"(?:single|duo|relay|unused)\$\S+"
        records = re.findall(r'^; @specialization (' + prefix + r') "([^"]+)"$', text, re.M)
        self.assertCountEqual([name for _, name in records], list(CALLS))
        emitted = re.findall(r"^FN (" + prefix + r") ", text, re.M)
        self.assertEqual(len(set(emitted)), len(CALLS))
        self.assertCountEqual(emitted, [symbol for symbol, _ in records])
        calls = Counter(re.findall(r"\(call (" + prefix + r") ", text))
        self.assertEqual(calls, {symbol: CALLS[name] for symbol, name in records})

    def assert_single_error(self, source):
        self.source.write_text(source)
        for phase in ("check", "build"):
            with self.subTest(phase=phase):
                args = [CLI, phase, self.source, "--format=json"]
                if phase == "build":
                    args.extend(["--opt=0", "-o", self.exe])
                result = invoke(args, self.work, self.env)
                self.assertEqual(result["exit"], 1, result)
                errors = [d for d in diagnostics(result) if d["severity"] == "error"]
                self.assertEqual(len(errors), 1, errors)
                error = errors[0]
                self.assertEqual((self.work / error["file"]).resolve(), self.source.resolve())
                self.assertEqual((error["code"], error["line"]), ("E0913", 2))
                self.assertIn("Copy", error["message"])

    def test_definition_is_diagnosed_once_across_instances(self):
        self.assert_single_error(MISSING)

    def test_invalid_binding_is_not_reported_again_as_missing_evidence(self):
        self.assert_single_error(CONFLICT)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--root", type=Path)
    options, rest = parser.parse_known_args()
    CLI = options.compiler.resolve(strict=True)
    ROOT = options.root.resolve() if options.root else CLI.parent.parent
    unittest.main(argv=[__file__, *rest])
