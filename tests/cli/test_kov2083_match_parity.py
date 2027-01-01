"""Run the same match oracles through HIR, verified CBPIR and executable targets."""

import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from .test_r35_wrapping_builtin import _find_func, _parse_cbpir


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "kov2083"
DIRECT_STRICT_SUPPORTED = (
    sys.platform == "darwin" and platform.machine().lower() in ("arm64", "aarch64")
)
NATIVE = (
    (("llvm", 0), ("llvm", 2), ("direct-strict", 0))
    if DIRECT_STRICT_SUPPORTED
    else (("llvm", 0), ("llvm", 2), ("direct", 0))
)
# Keep the Memory64/Table64 module in sync with tests/wasm/test_wasm_cli.mjs.
WASM64_PROBE = """
const wasm64Probe = Uint8Array.of(
    0, 97, 115, 109, 1, 0, 0, 0,
    4, 4, 1, 0x70, 0x04, 0, // One 64-bit funcref table.
    5, 3, 1, 0x04, 1,       // One 64-bit memory.
)
console.log(WebAssembly.validate(wasm64Probe))
"""
NODE = """
const bytes = require('fs').readFileSync(process.argv[1]);
WebAssembly.instantiate(bytes).then(({instance}) => {
    require('node:assert/strict').equal(instance.exports.kova_fn_main(), 42n);
}).catch(error => { console.error(error); process.exitCode = 1; });
"""


class MatchParity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="match-parity-")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.compiler = Path(os.environ["KOVA_BIN"]).resolve()

    def invoke(self, *args, status=0):
        result = subprocess.run(args, cwd=self.work, capture_output=True, text=True,
                                env=dict(os.environ, KOVA_CLEANUP_VERIFY="1"), timeout=120)
        self.assertEqual(result.returncode, status, (args, result.stdout, result.stderr))
        return result.stdout + result.stderr

    def test_frontend(self):
        src = self.work / "reject.kova"
        for result, body in ((" -> i64", "return match x { _ if x => 7 }"),
                             ("", "match x { true => void }")):
            src.write_text(f"fn probe(x: bool){result} {{ {body} }}")
            self.assertIn("E0846", self.invoke(self.compiler, "check", src, status=1))

        # Even after reassignment to the scalar variant the whole enum is affine.
        for first, second in (("Owned(Item { id: 1 })", "Number(2)"),
                              ("Number(2)", "Owned(Item { id: 1 })")):
            src.write_text("""
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
enum Mixed { Number(i64), Owned(Item) }
fn take(move m: Mixed) {}
fn probe() {
    let mut m = Mixed.FIRST
    m = Mixed.SECOND
    take(move m)
    take(move m)
}
""".replace("FIRST", first).replace("SECOND", second))
            self.assertIn("E0208", self.invoke(self.compiler, "check", src, status=1))

    def test_lowering(self):
        for name in ("dispatch", "cleanup", "task"):
            src = FIXTURES / (name + ".kova")
            pir = self.work / (name + ".pir")
            self.invoke(self.compiler, "check", src)
            self.invoke(self.compiler, "check", src, "--emit-cbpir", pir)
            blob = pir.read_bytes()
            funcs = _parse_cbpir(blob)["funcs"]
            if name != "dispatch":
                self.assertIn(b"$mpending_", blob)
                continue
            # Isolated value producers. Each arm writes once. Only match has
            # a defensive impossible edge before the final result load.
            load, store, branch, unreachable = 5, 6, 19, 21
            for fn, writes, tail in (("width", 3, [unreachable, branch, load]),
                                     ("single", 2, [branch, load])):
                ops = [i["opcode"] for i in _find_func(funcs, fn)["insts"]
                       if i["opcode"] in (load, store, branch, unreachable)]
                self.assertEqual(ops.count(store), writes)
                self.assertEqual(ops.count(load), 1)
                self.assertEqual(ops[-len(tail):], tail)

    def test_native(self):
        for backend, level in NATIVE:
            for name in ("dispatch", "cleanup", "task"):
                with self.subTest(backend=backend, opt=level, fixture=name):
                    exe = self.work / (name + ".exe")
                    flags = ["--verify-llvm"] if backend == "llvm" else []
                    self.invoke(self.compiler, "build", FIXTURES / (name + ".kova"),
                                "--backend=" + backend, f"--opt={level}", *flags, "-o", exe)
                    self.invoke(exe, status=42)

    def test_wasm(self):
        targets = os.environ.get("KOVA_MATCH_WASM", "").split()
        if not targets:
            self.skipTest("no configured Node/Wasm runtime")
        node = os.environ.get("KOVA_MATCH_NODE", "node")
        for arch in targets:
            if arch == "wasm64":
                supported = self.invoke(node, "-e", WASM64_PROBE).strip()
                if supported == "false":
                    with self.subTest(arch=arch):
                        self.skipTest("wasm64: Node lacks memory64 or table64 support")
                    continue
                self.assertEqual(supported, "true")
            for name in ("dispatch", "cleanup"):
                with self.subTest(arch=arch, fixture=name):
                    module = self.work / (name + ".wasm")
                    self.invoke(self.compiler, "build", FIXTURES / (name + ".kova"),
                                f"--target={arch}-unknown-unknown", "--wasm-chunks=single",
                                "--verify-llvm", "-o", module)
                    self.invoke(node, "-e", NODE, module)


class WasmCapabilityTest(unittest.TestCase):
    @mock.patch.dict(os.environ, KOVA_MATCH_WASM="wasm64 wasm32", KOVA_MATCH_NODE="test-node",
                     KOVA_BIN="test-compiler")
    def test_wasm64_probe(self):
        for supported in (True, False):
            with self.subTest(supported=supported):
                case = MatchParity("test_wasm")
                with mock.patch.object(case, "invoke", return_value=str(supported).lower()) as invoke:
                    result = case.run()
                self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
                self.assertEqual(len(result.skipped), 0 if supported else 1)
                calls = invoke.call_args_list
                self.assertEqual(calls[0], mock.call("test-node", "-e", WASM64_PROBE))
                targets = [c.args[3] for c in calls if c.args[1] == "build"]
                expected = ["--target=wasm64-unknown-unknown"] * 2 if supported else []
                self.assertEqual(targets, expected + ["--target=wasm32-unknown-unknown"] * 2)
                self.assertEqual(sum(c.args[2] == NODE for c in calls), len(targets))
