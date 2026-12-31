"""Check shared definitions, KQEX hydration and warm object invalidation."""
import os
from pathlib import Path
import platform
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
MODES = [("--backend=llvm",), ("--backend=llvm", "--release")]
if platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64"):
    MODES.append(("--backend=direct",))


def llvm_definitions(ir, name_fragment):
    pattern = re.compile(
        rf"^define\b[^\n]*@[^\s(]*{re.escape(name_fragment)}[^\s(]*\([^\n]*\n.*?\n\}}",
        re.MULTILINE | re.DOTALL,
    )
    return pattern.findall(ir)


class ShareGenerics(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="share-generics-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.write("mod.kova", 'Mod { name: "share_test" }\n')
        self.exe = self.root / "app"
        self.cache = self.root / "cas"

    def write(self, name, src):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(src, encoding="utf-8")

    def cache_env(self, **options):
        # These tests inspect objects and warm hits in a private temporary
        # cache, even when the parent conformance suite disables caching.
        env = dict(os.environ, **options)
        for prefix in ("KEEL", "KOVA"):
            for flag in ("NO_CACHE", "FRONTEND_CACHE", "CGU_CACHE"):
                env.pop(f"{prefix}_{flag}", None)
        return env

    def build(self, flags, expected, *, sharing=True, prune=True):
        env = self.cache_env(KOVA_SOURCE_ROOT=str(ROOT), KOVA_ZERO_KIR_TRACE="1",
                   KOVA_SHARE_GENERICS=str(int(sharing)), KOVA_PRUNE_REACHABLE=str(int(prune)),
                   KOVA_CGU_TIMINGS="1", KOVA_CACHE_GC_INTERVAL_SECONDS="disabled")
        result = subprocess.run(
            [KOVA, "build", self.root / "main.kova", *flags, "-o", self.exe,
             f"--global-cache-dir={self.cache}"], env=env, capture_output=True,
            text=True, timeout=240)
        self.assertEqual(result.returncode, 0, result.stderr)
        run = subprocess.run([self.exe], capture_output=True, text=True, timeout=240)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.split(), expected)
        return result.stderr

    def check(self, flags, *, sharing=True, ir_dir=None):
        options = dict(KOVA_SOURCE_ROOT=str(ROOT), KOVA_SHARE_GENERICS=str(int(sharing)),
                       KOVA_CACHE_GC_INTERVAL_SECONDS="disabled")
        if ir_dir is not None:
            options["KOVA_EMIT_LLVM_DIR"] = str(ir_dir)
        env = self.cache_env(**options)
        result = subprocess.run(
            [KOVA, "check", self.root / "main.kova", *flags, "--emit-llvm"], env=env,
            capture_output=True, text=True, timeout=240)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stderr

    def objects(self, kind="m22-mono"):
        return set((self.cache / kind).rglob("*.o"))

    def symbols(self, objs):
        self.assertTrue(objs)
        return subprocess.check_output(["nm", *sorted(objs)], text=True, timeout=240)

    def test_siblings_batch_and_reuse(self):
        count = 24
        funcs = "".join(
            f"@inline(never)\npub fn mix{i}[T](x: i64, tag: T) -> i64 {{\n"
            f"    let mut acc = bias(x) + {i}\n"
            "    let mut j: i64 = 0\n"
            "    while j < 32 { acc = ((acc * 131) ^ j) & 65535; j += 1 }\n"
            "    return acc\n}\n"
            for i in range(count))
        self.write("provider/lib.kova",
                   "package provider\nfn bias(x: i64) -> i64 { return x + 7 }\n" + funcs)
        calls = " + ".join(f"provider.mix{i}[bool](x, true)" for i in range(count))
        for pkg in ("left", "right"):
            self.write(f"{pkg}/lib.kova", f"package {pkg}\nimport provider\n"
                       f"pub fn eval_{pkg}(x: i64) -> i64 {{ return {calls} }}\n")
        main = ("package main\nimport left\nimport right\n"
                "fn main() { print_i64(left.eval_left(1) + right.eval_right(2)) }\n")
        def evaluate(x):
            total = 0
            for i in range(count):
                acc = x + 7 + i
                for j in range(32):
                    acc = ((acc * 131) ^ j) & 65535
                total += acc
            return total

        expected = [str(evaluate(1) + evaluate(2))]
        pattern = r" [TtWw] _?kova_fn_\w+__(?:provider\$)?mix\d+\$m\$bool$"
        for flags in MODES:
            with self.subTest(flags=flags):
                self.write("main.kova", main)
                self.cache = self.root / ("local" + "".join(flags))
                self.build(flags, expected, sharing=False)
                local = self.objects("m22-obj")
                self.assertEqual(len(re.findall(pattern, self.symbols(local), re.M)), 2 * count)
                before = sum(p.stat().st_size for p in local)
                binary = self.exe.stat().st_size
                self.cache = self.root / ("shared" + "".join(flags))
                trace = self.build(flags, expected)
                mono = self.objects()
                self.assertEqual(len(mono), 1, trace)
                symbols = self.symbols(mono)
                self.assertEqual(len(re.findall(pattern, symbols, re.M)), count)
                self.assertIn("kova_fn_provider__mix0$m$bool", symbols)
                ordinary = self.objects("m22-obj")
                refs = self.symbols(ordinary)
                self.assertFalse(re.findall(pattern, refs, re.M))
                self.assertEqual(refs.count(" U _kova_fn_provider__mix0$m$bool") +
                                 refs.count(" U kova_fn_provider__mix0$m$bool"), 2)
                after = sum(p.stat().st_size for p in ordinary | mono)
                print(f"{flags} definitions {2*count}->{count}, object bytes {before}->{after}, "
                      f"executable bytes {binary}->{self.exe.stat().st_size}")
                self.assertLess(after, before)
                # Force a real link with green dependencies, bypassing the no-op manifest.
                self.write("main.kova", main.replace("eval_left(1)", "eval_left(2)"))
                trace = self.build(flags, [str(2 * evaluate(2))])
                self.assertEqual(self.objects(), mono)
                self.assertNotRegex(trace, r"cgu emit pkg=(left|right) ")
                self.assertRegex(trace, r"cas_hits=[1-9]")

    def test_shared_generic_fp_is_strict(self):
        self.write("provider/lib.kova", """package provider
@inline(never)
pub fn strict_mix[T](a: f64, b: f64, c: f64, tag: T) -> f64 {
    return a * b + c
}
pub fn local() -> f64 {
    return strict_mix[bool](1.0000000000000002, 0.9999999999999998, -1.0, true)
}
""")
        self.write("main.kova", """package main
import provider
fn main() {
    let a: f64 = 1.0000000000000002
    let b: f64 = 0.9999999999999998
    let x = provider.strict_mix[bool](a, b, -1.0, true)
    let y = provider.strict_mix[i64](a, b, -1.0, 7)
    print_i64(builtin.bitcast[i64](x))
    print_i64(builtin.bitcast[i64](y))
    print_i64(builtin.bitcast[i64](provider.local()))
}
""")
        prohibited = re.compile(r"\b(?:fast|reassoc|contract|nnan|ninf|nsz|arcp|afn)\b")
        fused = re.compile(r"llvm\.(?:fmuladd|fma)\.")
        traces = {}
        objects = {}
        for sharing in (False, True):
            with self.subTest(sharing=sharing):
                self.cache = self.root / ("shared-fp" if sharing else "local-fp")
                ir_dir = self.root / ("ir-shared" if sharing else "ir-local")
                self.check(("--backend=llvm",), sharing=sharing, ir_dir=ir_dir)
                for cold in (True, False):
                    trace = self.build(("--backend=llvm",), ["0", "0", "0"], sharing=sharing)
                    key = (sharing, cold)
                    traces[key] = trace
                    objects[key] = self.objects()
                if sharing:
                    symbols = self.symbols(self.objects())
                    self.assertRegex(symbols, r"strict_mix\$m\$bool")
                    self.assertRegex(symbols, r"strict_mix\$m\$i64")
                    self.assertEqual(len(self.objects()), 2, traces[(True, False)])
                    self.assertEqual(objects[(True, True)], objects[(True, False)])
                    self.assertRegex(traces[(True, False)], r"cas_hits=[1-9]")
                    ir = "\n".join(path.read_text(encoding="utf-8") for path in sorted(ir_dir.glob("*.ll")))
                    self.assertTrue(ir, f"no emitted LLVM IR under {ir_dir}")
                    for name in ("strict_mix$m$bool", "strict_mix$m$i64"):
                        definitions = llvm_definitions(ir, name)
                        self.assertEqual(len(definitions), 1, (name, ir))
                        self.assertEqual(sum("fmul" in item for item in definitions), 1, definitions)
                        self.assertIn("fadd", definitions[0], definitions)
                        self.assertNotRegex(definitions[0], prohibited)
                        self.assertNotRegex(definitions[0], fused)

    def test_warm_content_and_backend_keys(self):
        self.write("main.kova", """package main
import provider
import std.io.{println}
import std.fmt.{fmt_i64}
fn main() {
    println(fmt_i64(provider.answer[bool](true)))
    println(provider.label[bool](true))
    println(fmt_i64(provider.choose[bool](5, 8, true)))
}
""")
        source = """package provider
pub fn answer[T](tag: T) -> i64 { return 41 }
pub fn label[T](tag: T) -> String { return "alpha" }
pub fn choose[T](x: i64, y: i64, tag: T) -> i64 { return x - y }
"""
        seen = set()
        for flags in MODES:
            for old, new, expected in [
                ("", "", ["41", "alpha", "-3"]),
                ("41", "42", ["42", "alpha", "-3"]),
                ("alpha", "beta", ["42", "beta", "-3"]),
                ("beta", "zeta", ["42", "zeta", "-3"]),
                ("x - y", "y - x", ["42", "zeta", "3"]),
            ]:
                with self.subTest(flags=flags, edit=new):
                    source = source.replace(old, new)
                    self.write("provider/lib.kova", source)
                    trace = self.build(flags, expected)
                    self.assertEqual(len(self.objects() - seen), 1, trace)
                    seen = self.objects()
            source = source.replace("42", "41").replace("zeta", "alpha").replace("y - x", "x - y")

    def test_layout_and_kqex_round_trip(self):
        self.write("main.kova", """package main
import provider.{Pair, select_value}
fn main() {
    let p = Pair { a: 11, b: 22 }
    print_i64(select_value[bool](p, true))
}
""")
        source = """package provider
pub struct Pair { pub a: i64, pub b: i64 }
pub fn select_value[T](p: Pair, tag: T) -> i64 { return p.b }
"""
        self.write("provider/lib.kova", source)
        flags = ("--backend=llvm", "--release")
        self.build(flags, ["22"])
        first = self.objects()
        self.assertEqual(len(first), 1)
        sidecar, = (self.cache / "m22-qdb-rel").glob("provider-*.exports")
        data = sidecar.read_bytes()
        self.assertEqual(data[:6], b"KQEX\x08\x00")
        self.assertIn(b"KGT3", data)
        main = (self.root / "main.kova").read_text()
        self.write("main.kova", main.replace("b: 22", "b: 33"))
        trace = self.build(flags, ["33"])
        self.assertIn("recomputed=1 green=1", trace)
        seen = self.objects()
        self.write("provider/lib.kova", source.replace("pub a: i64, pub b: i64", "pub b: i64, pub a: i64"))
        self.build(flags, ["33"])
        self.assertEqual(len(self.objects() - seen), 1)

    def test_kgt3_high_expression_flag_round_trip(self):
        self.write("main.kova", """package main
import provider.{slice_mid_sum}
fn main() {
    let xs: [5]i64 = [1, 10, 20, 30, 5]
    print_i64(slice_mid_sum[bool](xs.as_slice(), true))
}
""")
        self.write("provider/lib.kova", """package provider
pub fn slice_mid_sum[T](xs: []i64, tag: T) -> i64 {
    let mid = xs[1..4]
    let _ = tag
    return mid[0] + mid[1] + mid[2]
}
""")
        flags = ("--backend=llvm", "--release")
        self.build(flags, ["60"])
        sidecar, = (self.cache / "m22-qdb-rel").glob("provider-*.exports")
        data = sidecar.read_bytes()
        self.assertEqual(data[:6], b"KQEX\x08\x00")
        self.assertIn(b"KGT3", data)
        # Warm consumer edit must hydrate the exported KGT3 template and keep matching output.
        main = (self.root / "main.kova").read_text()
        self.write("main.kova", main.replace("20, 30", "25, 35"))
        trace = self.build(flags, ["70"])
        self.assertIn("recomputed=1 green=1", trace)

    def test_fallback_body_invalidation(self):
        self.write("main.kova", """package main
import provider
fn main() { print_i64(provider.choose[i64](true, 0)) }
""")
        for value in (41, 42):
            self.write("provider/lib.kova", f"""package provider
pub fn choose[T](flag: bool, tag: T) -> i64 {{
    return match flag {{ true => {value}, false => 9 }}
}}
""")
            self.build(("--backend=llvm",), [str(value)])
        self.assertEqual(len(self.objects()), 2)

    def test_upstream_specialization(self):
        self.write("provider/lib.kova", """package provider
pub fn value[T](x: T) -> T { return x }
pub fn warm() -> i64 { return value[i64](7) }
""")
        self.write("main.kova", """package main
import provider
fn main() { print_i64(provider.warm() + provider.value[i64](8)) }
""")
        for prune in (False, True):
            self.cache = self.root / f"cas-{prune}"
            self.build(("--backend=llvm",), ["15"], prune=prune)
            self.assertEqual(len(self.objects()), 1)
            self.assertIn("kova_fn_provider__value$m$i64", self.symbols(self.objects()))


if __name__ == "__main__":
    unittest.main()
