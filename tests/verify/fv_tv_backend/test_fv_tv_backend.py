"""Run with python3 -B -m unittest tests.verify.fv_tv_backend.test_fv_tv_backend."""

import platform
import re
import unittest

import z3 as z

if __package__:
    from . import contracts, harness, llvm, numeric, vectors, win64
else:
    # Direct invocation and unittest discover -s <this directory>.
    from pathlib import Path
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from fv_tv_backend import contracts, harness, llvm, numeric, vectors, win64


class MutantChecks(unittest.TestCase):
    def witness(self, check, *args):
        with self.assertRaises(llvm.Counterexample) as caught:
            check(*args)
        model = caught.exception.model
        self.assertTrue(any(z.is_bv_value(model[d]) for d in model.decls()), str(model))
        return {d.name(): model[d].as_long() for d in model.decls() if z.is_bv_value(model[d])}

    def mutate(self, text, pattern, replacement):
        changed, count = re.subn(pattern, replacement, text)
        self.assertEqual(count, 1, pattern)
        self.assertNotEqual(changed, text)
        return changed


class NumericTests(MutantChecks):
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

    def test_unexpected_trap(self):
        probe = next(p for p in self.probes if p[0] == "i64_shl")
        args, body = self.ir[probe[0]]
        trap = re.search(r"call void @keel_trap_with_kind\(.*\)", body).group()
        for call, term in ((trap, r"\1"), ("call void @llvm.trap()", "unreachable")):
            with self.subTest(call=call):
                mutant = self.mutate(body, r"(ret i64 %\w+)", f"{call}\n  {term}")
                model = self.witness(llvm.refine, (args, mutant), probe)
                self.assertLess(model["y"], 64)

    def test_unsupported_trap(self):
        for inst in ("call void @keel_trap_unknown()", "call void @llvm.trap(i32 0)", ""):
            with self.subTest(inst=inst), self.assertRaises(ValueError):
                list(llvm.execute(("", f"entry:\n  {inst}\n  unreachable\n"), ()))

    def test_shift_no_wrap(self):
        x, y = z.BitVecs("x y", 64)
        env = {"%x": x, "%y": y}
        for flag, value, count in (("nsw", 1, 63), ("nuw", 1 << 63, 1)):
            with self.subTest(flag=flag):
                path = z.And(x == value, y == count)
                model = self.witness(llvm.evaluate, f"shl {flag} i64 %x, %y", env, None, path)
                self.assertEqual((model["x"], model["y"]), (value, count))
        # The same high bit is valid for an unsigned 1 or a signed -1.
        for flag, value in (("nuw", 1), ("nsw", -1)):
            with self.subTest(flag=flag):
                path = z.And(x == value, y == 63)
                result = llvm.evaluate(f"shl {flag} i64 %x, %y", env, None, path)
                llvm.prove(flag, z.And(path, result != 1 << 63))

    def test_numeric_ir_mutants(self):
        edits = {
            "i64_shl": ("icmp uge i64", "icmp ugt i64"),
            "u64_to_u8": ("zext i8", "sext i8"),
            "i64_saturating_add": (
                r"call i64 @llvm\.sadd\.sat\.i64\(i64 (%\w+), i64 (%\w+)\)", r"add i64 \1, \2"),
        }
        probes = {probe[0]: probe for probe in self.probes}
        for name, edit in edits.items():
            with self.subTest(name=name):
                args, body = self.ir[name]
                mutant = (args, self.mutate(body, *edit))
                model = self.witness(llvm.refine, mutant, probes[name])
                if name == "i64_shl":
                    self.assertEqual(model["y"], 64)
                elif name == "i64_saturating_add":
                    total = sum(z.BitVecVal(model[key], 64).as_signed_long() for key in ("x", "y"))
                    self.assertFalse(-(1 << 63) <= total < 1 << 63)


class ContractTests(MutantChecks):
    @classmethod
    def setUpClass(cls):
        cls.ir = harness.emit(harness.read(harness.HERE / "contracts.kova"))

    def test_range(self):
        contracts.check_ranges(self.ir)
        # A range local to the Some arm need not include None.
        narrower = self.mutate(self.ir, r'(load i8, ptr %"some\$\w+", align 1, !range )!\d+',
                               r'\1!999')
        contracts.check_ranges(narrower + "\n!999 = !{i8 0, i8 2}\n")

    def test_interval_domains(self):
        for count in (3, 4):
            contracts.check_interval(8, 0, count, count)
        contracts.check_interval(8, 0, 2, 2)  # plain bool, emitted as i1
        contracts.check_interval(64, 0, 1 << 63, 1 << 63)  # nonnegative lengths
        model = self.witness(contracts.check_interval, 8, 0, 1, 2)
        self.assertEqual(model["source_tag"], 1)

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

    def test_range_mutants(self):
        for name, count in (("truth", 3), ("color", 4)):
            with self.subTest(name=name):
                mutant = self.mutate(self.ir, f"i8 0, i8 {count}", f"i8 0, i8 {count - 1}")
                model = self.witness(contracts.check_ranges, mutant)
                if name == "truth":
                    self.assertEqual(model["present"], 0)
                    # None ignores the payload bit.
                    inputs = (z.BoolVal(False), z.BoolVal(model["present"] == 1))
                else:
                    self.assertEqual(model["selector"], 3)
                    inputs = (z.BitVecVal(model["selector"], 8),)
                loads = []
                list(llvm.execute(llvm.functions(mutant)[name], inputs, range_loads=loads))
                self.assertEqual(len(loads), 1)
                self.assertEqual(z.simplify(loads[0].value).as_long(), count - 1)

    def test_precondition_mutants(self):
        mutant = self.mutate(self.ir, r"add i64 (%\w+), 1\n", r"add nsw i64 \1, 1\n")
        model = self.witness(contracts.check_arithmetic, mutant)
        self.assertEqual(model["x"], (1 << 63) - 1)
        self.assertEqual(model["take"], 1)
        mutant = self.mutate(self.ir, "icmp sge i64", "icmp sgt i64")
        model = self.witness(contracts.check_arithmetic, mutant)
        self.assertEqual(model["start"], model["end"])

    def test_lifetime_mutants(self):
        _, body = llvm.functions(self.ir)["branch"]
        # Insert a premature end before the load on just one arm.
        load = r'(  %\w+ = load i64, ptr (%"y\$\w+"), align 8\n  %\w+ = add i64 .*?, 1\n)'
        end = r'  call void @llvm.lifetime.end.p0(ptr \2)\n'
        early = self.mutate(body, load, end + r'\1')
        self.witness(contracts.check_lifetimes, "early", early)
        # Restarting restores liveness, but the previous value of y is gone.
        restart = self.mutate(body, load, end + r'  call void @llvm.lifetime.start.p0(ptr \2)\n\1')
        self.witness(contracts.check_lifetimes, "restart", restart)
        model = self.witness(contracts.check_arithmetic, self.ir.replace(body, restart))
        self.assertEqual(model["take"], 1)
        # Delete the loop-local end. The second iteration now starts a live slot.
        overlap = self.mutate(body, r'  call void @llvm\.lifetime\.end\.p0\(ptr %"temp\$\w+"\)\n', "")
        self.witness(contracts.check_lifetimes, "overlap", overlap)


class BackendTests(unittest.TestCase):
    def test_live_backends(self):
        source, cases = vectors.program()
        arch = platform.machine().lower()
        x64 = arch in ("amd64", "x86_64") and platform.system() in ("Linux", "Windows")
        backends = ("llvm", "direct") if x64 or arch in ("arm64", "aarch64") else ("llvm",)
        for backend in backends:
            with self.subTest(backend=backend):
                vectors.run(backend, source, cases)


class Win64Tests(MutantChecks):
    @classmethod
    def setUpClass(cls):
        cls.code = win64.object_code()

    def test_coff_comparisons(self):
        self.assertEqual(len(self.code), 12)
        x, y = z.BitVecs("x y", 128)
        for ty, ops in (("i128", numeric.REL), ("u128", numeric.UNSIGNED)):
            for rel, fn in ops.items():
                name = f"{ty}_{rel}"
                with self.subTest(name=name):
                    actual = win64.lift(self.code[name], x, y)
                    llvm.prove(name, actual != fn(x, y))

    def test_signed_low_mutant(self):
        x, y = z.BitVecs("x y", 128)
        code = self.code["i128_lt"]
        # SETB (unsigned) -> SETL (signed) in the low-word arm.
        self.assertEqual(code.count(bytes.fromhex("0f 92 c0")), 1)
        mutant = win64.lift(code.replace(bytes.fromhex("0f 92 c0"), bytes.fromhex("0f 9c c0")), x, y)
        model = self.witness(llvm.prove, "signed low", mutant != (x < y))
        self.assertEqual(model["x"] >> 64, model["y"] >> 64)
        self.assertEqual(((model["x"] ^ model["y"]) >> 63) & 1, 1)


if __name__ == "__main__":
    unittest.main()
