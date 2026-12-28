"""Compare stage1 VCs with KOV-1925 and exhaustive two's-complement arithmetic."""
from concurrent.futures import ThreadPoolExecutor
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from tools.fv_verify.bmc_vc import Binding, BoundedGoal, run_smt2

ORACLE = ROOT / "tests/cli/fixed-int-semantics"


def find_z3_bin():
    z3_env = os.environ.get("Z3_BIN")
    if z3_env and shutil.which(z3_env):
        return shutil.which(z3_env)
    return shutil.which("z3")


def verify(path, *options):
    run = subprocess.run([os.environ["KOVA_BIN"], "verify", "--json", *options, str(path)],
                         capture_output=True, text=True, timeout=90)
    report = json.loads(run.stdout)
    if run.returncode not in (0, 10) or not report["results"]:
        raise AssertionError((run.returncode, run.stderr, report))
    return report["results"]


def expected(x, y, width, signed):
    modulus = 1 << width
    low = -modulus // 2 if signed else 0
    high = low + modulus - 1
    for value in (x + y, x - y, x * y):
        yield low <= value <= high
        yield value % modulus if low <= value <= high else 0
        yield value % modulus
        yield min(high, max(low, value)) % modulus
        yield low <= value <= high  # checked Option tag
        yield value % modulus if low <= value <= high else 0  # payload or fallback
    # Python // floors negatives. Compute the magnitude first for truncation.
    q = abs(x) // abs(y) if y else 0
    if (x < 0) != (y < 0):
        q = -q
    valid = y != 0 and low <= q <= high
    yield valid
    yield q % modulus if valid else 0
    yield y != 0
    yield (x - q * y) % modulus if y else 0


def probes(ty):
    for name, op in zip(("add", "sub", "mul", "div", "rem"), "+-*/%"):
        yield name, f"x {op} y"
        if op in "+-*":
            for mode in ("wrapping", "saturating"):
                yield mode + name, f"x.{mode}_{name}(y)"
            checked = f"x.checked_{name}(y)"
            yield "tag" + name, f"if {checked}.is_some() {{ 1{ty} }} else {{ 0{ty} }}"
            yield "payload" + name, f"{checked} ?? 0{ty}"


def packed_terms(folder, ty):
    # Each straight-line probe emits a result definition and a negated goal.
    # Pack results together for a single Z3 ground reduction per input pair.
    bindings = dict(x=Binding("p_x_1", ty), y=Binding("p_y_2", ty))
    width = int(ty[1:])
    terms = []
    for name, _ in probes(ty):
        files = list(folder.glob(f"*__{name}__*.smt2"))
        goals = [BoundedGoal(p.read_text(), bindings) for p in files]
        # Stage1 emits one assertion per line. Only extract straight-line SSA
        # definitions here. The solver evaluates the complete BV expressions.
        assertions = [re.findall(r"^\(assert (.*)\)$", g.prefix, re.M) for g in goals]
        definitions, = [g[:-1] for g in assertions if len(g) >= 2]
        definition = definitions.pop()
        value = re.fullmatch(r"\(= result_\d+ (.*)\)", definition).group(1)
        # Option tests may merge the two branches through SSA phi bindings.
        for assignment in reversed(definitions):
            symbol, expr = re.fullmatch(r"\(= (phi_\d+) (.*)\)", assignment).groups()
            value = f"(let (({symbol} {expr})) {value})"
        if name in ("add", "sub", "mul", "div", "rem"):
            failure, = [g[0] for g in assertions if len(g) == 1]
            terms.append(f"(ite {failure} (_ bv0 {width}) (_ bv1 {width}))")
            terms.append(f"(ite {failure} (_ bv0 {width}) {value})")
        else:
            terms.append(value)
    sort = f"(_ BitVec {width})"
    return (f"(define-fun packed ((p_x_1 {sort}) (p_y_2 {sort})) "
            f"(_ BitVec {width * len(terms)}) (concat {' '.join(terms)}))\n")


def evaluate_pairs(packed, domain, width):
    values = {v: f"(_ bv{v % (1 << width)} {width})" for v in domain}
    def batch(xs):
        commands = "".join(f"(simplify (packed {x} {y}))\n"
                           for x, y in itertools.product(xs, values.values()))
        return run_smt2(packed + commands)

    xs = list(values.values())
    if width == 8:
        # Independent ordered batches bound each solver's memory usage.
        with ThreadPoolExecutor(max_workers=4) as pool:
            chunks = (xs[i:i + 64] for i in range(0, len(xs), 64))
            results = list(itertools.chain.from_iterable(pool.map(batch, chunks)))
    else:
        results = batch(xs)
    if len(results) != len(values) ** 2:
        raise AssertionError("incomplete exhaustive batch")
    for result in results:
        if not result.startswith("#x"):
            raise AssertionError(result)
        yield int(result[2:], 16)


class Numeric(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.z3 = find_z3_bin()
        if not cls.z3:
            raise unittest.SkipTest("z3 not installed in environment")

    def test_oracle(self):
        cases = json.loads((ORACLE / "oracle-v1.json").read_text())["cases"]
        rows = verify(ORACLE / "fixtures")
        for case in cases:
            goals = [r for r in rows if r["function"] == case["witness"]]
            self.assertTrue(goals, case)
            outcome = case["expected_outcome"]
            if outcome["kind"] == "failure" and outcome["value"] != "checked_overflow":
                self.assertTrue(any(r["kind"] == "safety" and r["status"] == "failed"
                                    for r in goals), case)
            else:
                self.assertEqual({r["status"] for r in goals}, {"proved"}, case)

    def test_paths_conversions_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = verify(ROOT / "tests/verify/kov2041_numeric.kova", "--emit-smt2", tmp)
            for name in ("unreachable_rhs", "guarded", "optional", "payload", "same_width", "low_bits",
                         "early", "fallback", "measure_or", "measure_and",
                         "wrap_add", "wrap_sub", "wrap_mul", "contract_none", "contract_safe"):
                self.assertEqual({r["status"] for r in rows if r["function"] == name}, {"proved"}, name)
            bad, = [r for r in rows if r["function"] == "stale_payload" and r["goal"] != "premise_consistency"]
            self.assertEqual((bad["goal"], bad["status"]), ("ensures_1", "failed"))
            self.assertEqual({b["name"]: int(b["value"]) for b in bad["counterexample"]},
                             {"x": 256, "result": 7})
            for fn in ("successor", "checked_cast", "div_trap", "after_trap"):
                self.assertIn(("ensures_1", "proved"),
                              [(r["goal"], r["status"]) for r in rows if r["function"] == fn])
            guarded_wd = [r["status"] for r in rows if r["function"] == "contract_guarded"
                          and r["goal"] == "wd_narrow"]
            self.assertEqual(guarded_wd, ["proved", "proved"])
            for fn, failure in (("successor", "overflow_add"), ("checked_cast", "narrow"),
                                ("div_trap", "div_by_zero"), ("after_trap", "narrow"),
                                ("guarded_narrow", None), ("live_narrow", "narrow"),
                                ("nested_safe", None), ("contract_guarded", None),
                                ("and_safe", None), ("or_safe", None),
                                ("and_bad", "narrow"), ("or_bad", "narrow"),
                                ("contract_bad", "wd_narrow")):
                goals = [r for r in rows if r["function"] == fn]
                self.assertTrue(goals, fn)
                for row in goals:
                    if row["kind"] == "safety" and row["status"] == "failed":
                        self.assertNotIn("result", [b["kind"] for b in row["counterexample"]])
                self.assertEqual([r["goal"] for r in goals if r["status"] != "proved"],
                                 [failure] if failure else [], fn)
            fp, = [r for r in rows if r["function"] == "unsupported_fp"]
            self.assertIn("unsupported", fp["detail"])
            self.assertIn(fp["status"], ("unsupported", "unknown"))
            for goal, ty, good in (("overflow_add", "i8", 126), ("narrow", "i16", 255)):
                row, = [r for r in rows if r["goal"] == goal and
                        r["function"] in ("successor", "checked_cast")]
                self.assertEqual(row["status"], "failed")
                x, = [int(v["value"]) for v in row["counterexample"] if v["name"] == "x"]
                if ty == "i8":
                    self.assertEqual(x, 127)
                vc = BoundedGoal(Path(row["smt2_path"]).read_text(), {"x": Binding("p_x_1", ty)})
                witness = vc.first_violation([{"x": good}, {"x": x}])
                self.assertEqual(witness["step"], 1)
                self.assertEqual(run_smt2(witness["smt2"])[0], "sat")

    def test_runtime_replay(self):
        fixture = ROOT / "tests/verify/kov2041_numeric.kova"
        for fn, goal, trap in (("successor", "overflow_add", "arithmetic overflow"),
                               ("checked_cast", "narrow", "numeric narrow out of range")):
            rows = verify(fixture, "--replay-counterexamples", "--fn", fn)
            row, = [r for r in rows if r["status"] == "failed"]
            self.assertEqual((row["kind"], row["goal"]), ("safety", goal))
            self.assertEqual(row["replay"]["status"], "confirmed")
            self.assertFalse(row["replay"]["model_divergence"])
            # Replay reports a generic trap. Execute the exact one-line function
            # at the reported source location to check the diagnostic as well.
            source = fixture.read_text().splitlines()[row["line"] - 1]
            self.assertTrue(source.startswith(f"pub fn {fn}("))
            x, = [b["value"] for b in row["counterexample"] if b["name"] == "x"]
            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "replay.kova"
                src.write_text(f"package main\n{source}\npub fn main() {{ let _ = {fn}({x}) }}\n")
                run = subprocess.run([os.environ["KOVA_BIN"], "run", str(src)],
                                     capture_output=True, text=True, timeout=30)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("runtime trap: " + trap, run.stderr + run.stdout)

    def test_conversion_domains(self):
        for width, sign in itertools.product((8, 16, 32, 64), "iu"):
            ty = sign + str(width)
            dst = "u8" if sign == "i" else "i8"
            with self.subTest(ty=ty), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                src = folder / "conversion.kova"
                src.write_text(f"""package conversion
@ensures(r => r == builtin.lossy_to[{dst}](x))
pub fn narrow_value(x: {ty}) -> {dst} {{ return builtin.narrow[{dst}](x) }}
@ensures(r => r)
pub fn fits(x: {ty}) -> bool {{ return builtin.try_to[{dst}](x).is_some() }}
""")
                verify(src, "--emit-only", "--emit-smt2", tmp)
                binding = dict(x=Binding("p_x_1", ty))
                narrow, = folder.glob("*__narrow_value__narrow_*.smt2")
                fits, = folder.glob("*__fits__ensures*.smt2")
                guard = BoundedGoal(narrow.read_text(), binding)
                if ty == "i8":
                    with self.assertRaisesRegex(ValueError, "signedness"):
                        BoundedGoal(narrow.read_text(), {"x": Binding("p_x_1", "u8")}).check({"x": 255})
                tag = BoundedGoal(fits.read_text(), binding)
                lo = -(1 << (width - 1)) if sign == "i" else 0
                hi = lo + (1 << width) - 1
                domain = range(lo, hi + 1) if width == 8 else (lo, hi, -1, 0, 127, 128, 255, 256)
                states = [{"x": x} for x in domain if lo <= x <= hi]
                for goal in (guard, tag):
                    for state, violation in zip(states, goal.check_many(states)):
                        x = state["x"]
                        valid = 0 <= x <= 255 if dst == "u8" else -128 <= x <= 127
                        self.assertEqual(violation is None, valid, x)

    def test_domains(self):
        for width, sign in itertools.product((8, 16, 32, 64), "iu"):
            ty = sign + str(width)
            with self.subTest(ty=ty), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                src = folder / "domain.kova"
                src.write_text("package domain\n" + "".join(
                    f"@ensures(r => r == x)\npub fn {name}(x: {ty}, y: {ty}) -> {ty} "
                    f"{{ return {expr} }}\n" for name, expr in probes(ty)))
                verify(src, "--emit-only", "--emit-smt2", tmp)
                if width == 8:
                    # Bind by state key, in reverse declaration order. Subtraction
                    # distinguishes swapped operands as well as signedness.
                    safety, = folder.glob("*__sub__overflow_sub_*.smt2")
                    vc = BoundedGoal(safety.read_text(), {
                        "rhs": Binding("p_y_2", ty), "lhs": Binding("p_x_1", ty)})
                    low = -128 if sign == "i" else 0
                    for x, y in ((low, 1), (1, low), (3, 2), (0, 1)):
                        violation = vc.check({"lhs": x, "rhs": y})
                        self.assertEqual(violation is None, low <= x - y <= low + 255)
                packed = packed_terms(folder, ty)
                lo = -(1 << (width - 1)) if sign == "i" else 0
                hi = lo + (1 << width) - 1
                domain = range(lo, hi + 1) if width == 8 else {lo, lo + 1, hi - 1, hi, 0, 1, 2, max(lo, -1)}
                actuals = evaluate_pairs(packed, domain, width)
                for actual, (x, y) in zip(actuals, itertools.product(domain, repeat=2)):
                    want = 0
                    for part in expected(x, y, width, sign == "i"):
                        want = (want << width) | part
                    self.assertEqual(actual, want, (ty, x, y))


if __name__ == "__main__":
    unittest.main()
