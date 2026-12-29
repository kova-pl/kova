"""Run with python3 -B -m unittest tests.verify.fv_tv_backend.test_fv_tv_backend."""

import unittest

from . import harness, llvm, numeric


class NumericTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probes = list(numeric.probes())
        source = harness.read(harness.HERE / "numeric.kova")
        source += "\n".join(f"pub fn {name}{body}" for name, body, *_ in cls.probes if body)
        cls.ir = llvm.functions(harness.emit(source + "\nfn main() -> i64 { return 0 }\n"))

    def test_numeric_ir(self):
        self.assertEqual(len(self.probes), 172)
        for probe in self.probes:
            with self.subTest(name=probe[0]):
                llvm.refine(self.ir[probe[0]], probe)

    def test_direct_comparisons(self):
        for name, body, args, expected, _ in self.probes:
            if body is None:
                ty, rel = name.split("_")
                for backend in (numeric.win64, numeric.arm64):
                    with self.subTest(name=name, arch=backend.__name__):
                        actual = backend(rel, *args, ty == "i128")
                        llvm.prove(name, actual != expected)
