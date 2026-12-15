"""Check typed atomic diagnostics, LLVM instructions, and executable behavior."""

import itertools
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/conformance/rt_atomic_inline.kova"
ADAPTERS = ROOT / "tests/conformance/rt_atomic_adapters.kova"
ORDERS = ("Relaxed", "Acquire", "Release", "AcqRel", "SeqCst")
VALID = {
    ("Relaxed", "Relaxed"),
    ("Acquire", "Relaxed"), ("Acquire", "Acquire"),
    ("Release", "Relaxed"),
    ("AcqRel", "Relaxed"), ("AcqRel", "Acquire"),
    ("SeqCst", "Relaxed"), ("SeqCst", "Acquire"), ("SeqCst", "SeqCst"),
}
LLVM_ORDER = dict(zip(ORDERS, ("monotonic", "acquire", "release", "acq_rel", "seq_cst")))
TARGETS = {
    "x86_64-unknown-linux-gnu": (64, "pause"),
    "aarch64-unknown-linux-gnu": (64, "yield"),
    "x86_64-pc-windows-msvc": (64, "pause"),
    "wasm32-unknown-unknown": (32, None),
}
PREAMBLE = """package rt.atomic
enum MemoryOrder { Relaxed, Acquire, Release, AcqRel, SeqCst }
extern "C" fn __kova_atomic_load_u64(addr: usize, order: MemoryOrder) -> u64
extern "C" fn __kova_atomic_store_u64(addr: usize, value: u64, order: MemoryOrder)
extern "C" fn __kova_atomic_fence(order: MemoryOrder)
extern "C" fn __kova_atomic_cmpxchg_u64(addr: usize, old: u64, new: u64, out: usize,
    success: MemoryOrder, failure: MemoryOrder) -> bool
extern "C" fn __kova_atomic_cmpxchg_weak_u64(addr: usize, old: u64, new: u64, out: usize,
    success: MemoryOrder, failure: MemoryOrder) -> bool
"""


class InlineLLVMAtomics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kova = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        distribution = tempfile.TemporaryDirectory(prefix="kov1432-dist-")
        cls.addClassCleanup(distribution.cleanup)
        cls.distribution = Path(distribution.name)
        cls.bundled_kova = cls.distribution / "bin" / cls.kova.name
        cls.bundled_kova.parent.mkdir()
        shutil.copy2(cls.kova, cls.bundled_kova)
        for name in ("keel_llvm_bridge.dll", "libkeel_llvm_bridge.dylib", "libkeel_llvm_bridge.so"):
            bridge = cls.kova.with_name(name)
            if bridge.is_file():
                shutil.copy2(bridge, cls.bundled_kova.parent)
        # The compiler identifies its distribution from its executable path.
        (cls.distribution / "std").mkdir()
        (cls.distribution / "runtime").mkdir()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kov1432-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def run_kova(self, *args, diagnostic=None, bundled=True, source_root=ROOT):
        stdout = self.directory / "stdout.log"
        stderr = self.directory / "stderr.log"
        compiler = self.bundled_kova if bundled else self.kova
        with stdout.open("wb") as output, stderr.open("wb") as errors:
            result = subprocess.run(
                [compiler, *args], cwd=self.directory, stdout=output, stderr=errors,
                env={**os.environ, "KEEL_SOURCE_ROOT": str(source_root),
                     "KEEL_INSTALLED_ROOT": str(source_root)},
                timeout=120, check=False,
            )
        if diagnostic is not None or result.returncode:
            details = stderr.read_text(errors="replace")
            tail = "\n".join(details.splitlines()[-80:])
            if diagnostic is not None:
                self.assertNotEqual(result.returncode, 0, args)
                self.assertIn(diagnostic, details, tail)
                return details
            self.fail(f"{args} exited {result.returncode}\n{tail}")
        return stdout.read_text(errors="replace")

    def source(self, text, *, bundled=True):
        path = (self.distribution / "runtime" if bundled else self.directory) / "test.kova"
        path.write_text(text, encoding="utf-8")
        return path

    def test_native_all_widths_and_adapters(self):
        self.run_kova("run", self.source(FIXTURE.read_text(encoding="utf-8")))
        self.run_kova("test", ADAPTERS, bundled=False)

    def test_inline_ir_on_four_targets(self):
        fixture = self.source(FIXTURE.read_text(encoding="utf-8"))
        for target, (bits, hint) in TARGETS.items():
            with self.subTest(target=target):
                ir = self.run_kova("check", fixture, "--emit-llvm", "--opt=0", f"--target={target}")
                for width in (8, 16, 32, 64):
                    self.assertRegex(ir, rf"load atomic i{width}, ptr [^\n]+ acquire, align {width // 8}")
                    self.assertRegex(ir, rf"store atomic i{width} [^\n]+ release, align {width // 8}")
                    for op in ("xchg", "add", "sub", "and", "or", "xor", "umin", "umax"):
                        self.assertRegex(ir, rf"atomicrmw {op} ptr [^\n]+, i{width} [^\n]+ acq_rel")
                    self.assertRegex(ir, rf"cmpxchg ptr [^\n]+, i{width} [^\n]+ release monotonic")
                    self.assertRegex(ir, rf"cmpxchg weak ptr [^\n]+, i{width} [^\n]+ acq_rel acquire")
                self.assertRegex(ir, rf"inttoptr i{bits} [^\n]+ to ptr")
                self.assertIn("fence seq_cst", ir)
                self.assertIn('fence syncscope("singlethread") acq_rel', ir)
                if hint:
                    self.assertIn(f'asm sideeffect "{hint}"', ir)
                else:
                    self.assertNotRegex(ir, r'asm sideeffect "(pause|yield)"')
                self.assertNotRegex(ir, r"__(kova_atomic_|kovar_llvm_atomic_|atomic_load_8)")

    def test_wasm_links_without_atomic_helpers(self):
        artifact = self.directory / "atomic.wasm"
        fixture = self.source(FIXTURE.read_text(encoding="utf-8"))
        self.run_kova("build", fixture, "--target=wasm32-unknown-unknown", "-o", artifact)
        binary = artifact.read_bytes()
        self.assertEqual(binary[:4], b"\0asm")
        self.assertNotIn(b"__kovar_llvm_atomic_", binary)
        self.assertNotIn(b"__atomic_load_8", binary)

    def test_runtime_min_max_use_signedness_of_operand(self):
        for target, (pointer_bits, _) in TARGETS.items():
            ir = self.run_kova("check", ROOT / "runtime/atomic.kova", "--emit-llvm", "--opt=0",
                               f"--target={target}", bundled=False)
            for width, bits in (("8", 8), ("16", 16), ("32", 32), ("64", 64), ("size", pointer_bits)):
                for op in ("min", "max"):
                    for sign, opcode in (("i", op), ("u", "u" + op)):
                        name = f"atomic_fetch_{op}_{sign}{width}"
                        with self.subTest(target=target, function=name):
                            body = re.search(rf'^define [^\n]*@"?keel_fn_{name}"?\([^\n]*\n(.*?)\n}}', ir, re.M | re.S)
                            self.assertIsNotNone(body, name)
                            self.assertEqual(re.findall(r"atomicrmw (\w+)", body[1]), [opcode])
                            self.assertRegex(body[1], rf", i{bits} [^\n]+ acq_rel, align {bits // 8}")
                            self.assertNotIn("cmpxchg", body[1])

    def test_nine_compare_exchange_pairs_and_defaults(self):
        body = []
        for op in ("cmpxchg", "cmpxchg_weak"):
            for success, failure in sorted(VALID):
                body.append(
                    f"    assert(!__kova_atomic_{op}_u64(addr, 0, 1, 0, .{success}, .{failure}))"
                )
            for success in ORDERS:
                body.append(f"    assert(!__kova_atomic_{op}_u64(addr, 0, 1, 0, .{success}))")
        path = self.source(PREAMBLE + "fn pairs(addr: usize) { unsafe {\n"
                           + "\n".join(body) + "\n} }\n")
        ir = self.run_kova("check", path, "--emit-llvm", "--opt=0")
        for weak in ("", " weak"):
            actual = re.findall(rf"cmpxchg{weak} ptr [^\n]*? (\w+) (\w+), align 8", ir)
            expected = [(LLVM_ORDER[succ], LLVM_ORDER[fail]) for succ, fail in VALID]
            expected += [
                ("monotonic", "monotonic"), ("acquire", "acquire"), ("release", "monotonic"),
                ("acq_rel", "acquire"), ("seq_cst", "seq_cst"),
            ]
            self.assertCountEqual(actual, expected)

    def test_invalid_compare_exchange_pairs(self):
        body = [
            f"    let _ = __kova_atomic_{op}_u64(addr, 0, 1, 0, .{success}, .{failure})"
            for op in ("cmpxchg", "cmpxchg_weak")
            for success, failure in itertools.product(ORDERS, repeat=2)
            if (success, failure) not in VALID
        ]
        path = self.source(PREAMBLE + "fn bad(addr: usize) { unsafe {\n"
                           + "\n".join(body) + "\n} }\n")
        errors = self.run_kova("check", path, diagnostic="E0923")
        self.assertEqual(errors.count("E0923"), len(body))

    def test_rejects_invalid_order_type_width_and_alignment(self):
        cases = {
            "dynamic": "let _ = __kova_atomic_load_u64(addr, order)",
            "load release": "let _ = __kova_atomic_load_u64(addr, .Release)",
            "store acquire": "__kova_atomic_store_u64(addr, 1, .Acquire)",
            "relaxed fence": "__kova_atomic_fence(.Relaxed)",
            "bad order type": "let _ = __kova_atomic_load_u64(addr, 7)",
            "signed operand": "__kova_atomic_store_u64(addr, signed, .Release)",
            "misalignment": "let _ = __kova_atomic_load_u64(3, .Relaxed)",
            "lossy conversion": "let _ = __kova_atomic_load_u64(builtin.lossy_to[usize](3), .Relaxed)",
            "lossless conversion": (
                "let _ = __kova_atomic_load_u64(builtin.to[usize](builtin.lossy_to[u8](3)), .Relaxed)"
            ),
        }
        for label, body in cases.items():
            with self.subTest(case=label):
                path = self.source(PREAMBLE + "fn bad(addr: usize, order: MemoryOrder, signed: i64) {\n"
                                   + f"    unsafe {{ {body} }}\n}}\n")
                details = self.run_kova("check", path, diagnostic="E0923")
                if label in {"misalignment", "lossy conversion", "lossless conversion"}:
                    self.assertIn("atomic address requires 8-byte alignment", details)
        path = self.source(PREAMBLE + """
extern "C" fn __kova_atomic_load_u128(addr: usize, order: MemoryOrder) -> u128
""")
        self.run_kova("check", path, diagnostic="E0923")

    def test_rejects_unauthorized_intrinsic_declaration(self):
        path = self.source('extern "C" fn __kova_atomic_spin_hint()\n', bundled=False)
        self.run_kova("check", path, diagnostic="E0926")

    def test_rejects_external_rt_atomic_package(self):
        path = self.source(PREAMBLE + """
fn read(addr: usize) -> u64 {
    return unsafe { __kova_atomic_load_u64(addr, .Acquire) }
}
""", bundled=False)
        self.run_kova("check", path, diagnostic="E0926")

    def test_source_override_cannot_confer_atomic_provenance(self):
        path = self.source(PREAMBLE)
        self.run_kova("check", path, diagnostic="E0926", bundled=False, source_root=self.distribution)

    def test_atomic_intrinsics_are_impure(self):
        path = self.source(PREAMBLE + """
@pure
fn write(addr: usize) {
    unsafe { __kova_atomic_store_u64(addr, 1, .Release) }
}
""")
        details = self.run_kova("check", path, diagnostic="E0209")
        self.assertIn("__kova_atomic_store_u64", details)

    def test_atomic_intrinsics_guarantee_no_alloc_and_no_suspend(self):
        path = self.source(PREAMBLE + """
@no_alloc
@no_suspend
fn write(addr: usize) {
    unsafe { __kova_atomic_store_u64(addr, 1, .Release) }
}
""")
        self.run_kova("check", path)

    def test_threaded_wasm_requires_atomics_and_shared_memory(self):
        path = self.source(PREAMBLE + """
fn read(addr: usize) -> u64 {
    return unsafe { __kova_atomic_load_u64(addr, .Acquire) }
}
""")
        details = self.run_kova("check", path, "--target=wasm32-unknown-wasip1-threads", diagnostic="E0938")
        self.assertIn("+atomics and shared memory", details)


if __name__ == "__main__":
    unittest.main()
