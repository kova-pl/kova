"""Exercise LLVM stack probing and finite-loop metadata through the public CLI."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


KOVA = Path(os.environ.get("KOVA_BIN", Path(__file__).resolve().parents[2] / "build/kova")).resolve()
PROBE = '"probe-stack"="inline-asm"'
SOURCE = """\
package probe_loops

fn sample(data: []u8, i: i64) -> u8 { return data[i] }

pub fn buffer(i: i64) -> u8 {
    let data: [16384]u8 = [7; 16384]
    return sample(data, i)
}

pub fn counted(n: i64) -> i64 {
    let values: [32]i64 = [n; 32]
    let mut sum: i64 = 0
    for i in 0..n { sum += values[i] }
    for j in 0..=n { sum += j }
    while n < 0 {}
    return sum
}

fn main() -> i64 {
    let index = counted(3)
    if buffer(index) == 7 && index == 15 { return 0 }
    return 1
}
"""


class ProbeStackLoopTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src = self.root / "main.kova"
        self.src.write_text(SOURCE, encoding="utf-8")

    def invoke(self, *args):
        result = subprocess.run(
            args, cwd=self.root, capture_output=True, encoding="utf-8", timeout=240,
            env=dict(os.environ, KOVA_NO_CACHE="1", KOVA_NO_DAEMON="1",
                     KOVA_GLOBAL_CACHE_DIR=str(self.root / "cache")),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout[-2000:])
        return result.stdout

    def emit(self, *flags):
        return self.invoke(KOVA, "check", self.src, "--backend=llvm", "--verify-llvm",
                           "--emit-llvm", "-O0", *flags)

    def test_targets(self):
        checked = 0
        for target in ("x86_64-unknown-linux-musl", "aarch64-unknown-linux-musl",
                       "x86_64-apple-macosx", "arm64-apple-macosx",
                       "x86_64-pc-windows-msvc", "wasm32-unknown-unknown", "wasm64-unknown-unknown"):
            with self.subTest(target=target):
                result = subprocess.run(
                    (KOVA, "check", self.src, "--backend=llvm", "--verify-llvm",
                     "--emit-llvm", "-O0", "--target=" + target),
                    cwd=self.root, capture_output=True, encoding="utf-8", timeout=240,
                    env=dict(os.environ, KOVA_NO_CACHE="1", KOVA_NO_DAEMON="1",
                             KOVA_GLOBAL_CACHE_DIR=str(self.root / "cache")),
                )
                if result.returncode != 0 and "No available targets are compatible with triple" in result.stderr:
                    self.skipTest(f"LLVM SDK does not include target {target}")
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout[-2000:])
                ir = result.stdout
                self.assertIn("alloca [16384 x i8]", ir)
                self.assertEqual(PROBE in ir, "linux" in target or "apple" in target)
                checked += 1
        self.assertGreaterEqual(checked, 1)

    def test_backedges(self):
        ir = self.emit()
        loops = set()
        for latch, header in (("for.step", "for.head"), ("for.inc", "for.head"),
                              ("arrep.b", "arrep.h"), ("while.body", "while.head")):
            block = re.search(rf"^{re.escape(latch)}\.\d+:.*\n((?:  .*\n)+)", ir, re.M)
            self.assertIsNotNone(block, latch)
            branch = re.search(rf"br label %{re.escape(header)}\.\d+.*", block[1])
            self.assertIsNotNone(branch, latch)
            if latch == "while.body":
                self.assertNotIn("!llvm.loop", branch[0])
                continue
            loop = re.search(r"!llvm.loop (!\d+)", branch[0])
            self.assertIsNotNone(loop, latch)
            node = loop[1]
            self.assertNotIn(node, loops)
            loops.add(node)
            match = re.search(rf"^{node} = distinct !\{{{node}, (!\d+)\}}$", ir, re.M)
            self.assertIsNotNone(match, node)
            self.assertIn(match[1] + ' = !{!"llvm.loop.mustprogress"}', ir)

    def test_native_buffer(self):
        ir = self.emit()
        if os.name == "nt":
            self.assertNotIn(PROBE, ir)
        else:
            self.assertIn(PROBE, ir)
        for opt in ("-O0", "-O2"):
            with self.subTest(opt=opt):
                exe = self.root / ("probe" + opt + (".exe" if os.name == "nt" else ""))
                self.invoke(KOVA, "build", self.src, "--backend=llvm", "--verify-llvm", opt, "-o", exe)
                self.invoke(exe)


if __name__ == "__main__":
    unittest.main()
