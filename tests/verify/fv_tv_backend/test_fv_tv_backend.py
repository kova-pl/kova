"""Run with python3 -B -m unittest tests.verify.fv_tv_backend.test_fv_tv_backend."""

import unittest

from . import contracts, harness, llvm, numeric, vectors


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
                function = self.ir[probe[0]]
                llvm.refine(function, probe)
                contracts.check_lifetimes(probe[0], function[1])

    def test_direct_comparisons(self):
        for name, body, args, expected, _ in self.probes:
            if body is None:
                ty, rel = name.split("_")
                for backend in (numeric.win64, numeric.arm64):
                    with self.subTest(name=name, arch=backend.__name__):
                        actual = backend(rel, *args, ty == "i128")
                        llvm.prove(name, actual != expected)


class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ir = harness.emit(harness.read(harness.HERE / "contracts.kova"))

    def test_range(self):
        contracts.check_ranges(self.ir)
        contracts.check_interval(8, 0, 2, 2)  # plain bool, emitted as i1
        contracts.check_interval(64, 0, 1 << 63, 1 << 63)  # nonnegative lengths

    def test_no_overflow_and_assumptions(self):
        contracts.check_arithmetic(self.ir)

    def test_lifetimes(self):
        functions = llvm.functions(self.ir)
        for name, (_, body) in functions.items():
            with self.subTest(name=name):
                slots = contracts.check_lifetimes(name, body)
                if name != "main":
                    self.assertGreater(slots, 0)
        self.assertEqual(self.ir.count("call void @llvm.lifetime."),
                         sum(body.count("@llvm.lifetime.") for _, body in functions.values()))
        self.assertRegex(functions["branch"][1], r"for\.body\.[^:]+:[^:]+@llvm.lifetime.start")


class BackendTests(unittest.TestCase):
    def test_live_backends(self):
        source, cases = vectors.program()
        for backend in ("llvm", "direct"):
            with self.subTest(backend=backend):
                self.assertEqual(vectors.run(backend, source, cases), 0)
