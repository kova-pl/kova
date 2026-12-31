"""Check native KPGO consumption across lowering, optimization and linking."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class Consumption(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="kpgo s3 ")
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.env = dict(os.environ, KOVA_CGU_COUNT="1")

    def invoke(self, *args, error=None):
        result = subprocess.run(args, cwd=self.work, env=self.env, capture_output=True,
                                text=True, timeout=270)
        if error is not None:
            self.assertGreater(result.returncode, 0)
            self.assertIn(error, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, (args, result.stderr[-3000:]))
        return result

    def compile(self, source, output, *flags, error=None):
        return self.invoke(KOVA, "build", source, "--cpu=generic", "--global-cache-dir",
                           self.work / "cache", "-o", output, *flags, error=error).stderr

    def build(self, source, output, *flags):
        self.compile(source, output, *flags)
        return self.work / output

    def train(self, source, *flags):
        log = self.compile(source, "train", "--obs=train", "--pgo-profile=test.kpgo", *flags)
        self.invoke(self.work / "train")
        self.assertEqual((self.work / "test.kpgo").read_bytes()[:6], b"KPGO\x02\x00")
        return log

    @unittest.skipUnless(shutil.which("nm") and os.name != "nt", "requires native nm text symbols")
    def test_link_order_and_cache(self):
        source = ROOT / "tests/pgo/use.kova"
        self.train(source)
        cache = self.work / "cache"

        def link(mode):
            app = self.build(source, "app", "--pgo-use=test.kpgo", "--pgo-layout=" + mode)
            self.invoke(app)
            records = list((cache / "m22-link").glob("*.fp"))
            self.assertEqual(len(records), 1)
            # Compare only the link key, excluding the installed file identity.
            return records[0].read_text().split("|idv1|")[0]

        plain = link("off")
        objects = set((cache / "m22-obj").rglob("*.o"))
        self.assertTrue(objects)
        ordered = link("auto")
        self.assertNotEqual(plain, ordered)
        self.assertEqual(objects, set((cache / "m22-obj").rglob("*.o")))
        self.assertEqual(ordered, link("auto"))
        order, = (cache / "kpgo-layout").glob("*.order")
        prefix = "_" if sys.platform == "darwin" else ""
        names = [prefix + "kova_fn_" + name for name in ("mix", "choose", "refill", "Report")]
        desired = [name for name in order.read_text().splitlines() if name in names]
        self.assertCountEqual(desired[:2], names[:2])
        self.assertEqual(desired[2:], names[2:])
        symbols = self.invoke("nm", "-n", self.work / "app").stdout
        addresses = {name: int(pc, 16) for pc, name in
                     re.findall(r"^([0-9a-fA-F]+) [Tt] (\S+)$", symbols, re.M)}
        pcs = [addresses[name] for name in desired]
        self.assertEqual(pcs, sorted(set(pcs)))

    @unittest.skipUnless(shutil.which("nm") and os.name != "nt", "requires native nm")
    def test_icf_order(self):
        source = self.work / "twins.kova"
        source.write_text("""
@inline(.never)
fn zebra(x: i64) -> i64 { return x ^ 7 }
@inline(.never)
fn alpha(x: i64) -> i64 { return x ^ 7 }
fn main() {
    for i in 0..1000 { assert(zebra(i) >= 0) }
    for i in 0..200 { assert(alpha(i) >= 0) }
}
""")
        self.train(source, "-O3")
        flags = ("-O3", "--pgo-use=test.kpgo", "--pgo-layout=required")
        self.invoke(self.build(source, "twins", *flags))
        # Force reverse tie order even on hosts whose linker keeps both bodies.
        order, = (self.work / "cache/kpgo-layout").glob("*.order")
        names = [n for n in order.read_text().splitlines() if n.endswith(("alpha", "zebra"))]
        self.assertEqual(len(names), 2)
        self.env["PATH"] = str(self.work) + os.pathsep + self.env["PATH"]
        nm = self.work / "nm"
        nm.write_text(f"""#!/bin/sh
[ "$1" = "-n" ] && [ "$2" = "--" ] || exit 1
printf '00af T {names[1]}  \r\n%s t {names[0]}\t\r\n' "$TEST_PC"
""")
        nm.chmod(0o755)
        self.env["TEST_PC"] = "AF"
        self.invoke(self.build(source, "equal", *flags))
        self.env["TEST_PC"] = "b0"
        self.compile(source, "inverted", *flags, error="linker order mismatch")

    def test_uncached_required_order(self):
        source = ROOT / "tests/pgo/use.kova"
        self.train(source)
        scratch = self.work / "tmp"
        scratch.mkdir()
        self.env.update(TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch))
        flags = ("--no-cache", "--pgo-use=test.kpgo", "--pgo-layout=required")
        self.invoke(self.build(source, "app", *flags))
        self.assertFalse(list(scratch.glob("kova-m22-fb-*")))
        self.compile(source, "out.ll", *flags, "--emit-llvm", error="required linker ordering")

    def test_layout_planner(self):
        self.invoke(self.build(HERE / "layout.kova", "layout", "--opt=0"))

    def test_typed_lowering(self):
        compiler = ROOT / "compiler"
        driver = (compiler / "kova_query_build.kova").read_text()
        profile = (compiler / "pgo/kpgo_ir.kova").read_text()
        self.assertNotRegex(driver + profile, r"\bkpgo_(?:annotate|instrument|index|anchor)\b")
        self.assertIn("lil_cgu_lower_profiled(", driver)
        self.assertIn("kova_llvm_bridge_cgu_lower_pir_profiled(",
                      (compiler / "llvm_lower_cgu.kova").read_text())

    def test_image_tiers(self):
        src = self.work / "src"
        src.mkdir()
        (self.work / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n')
        (src / "helper.kova").write_text(
            "package helper\n@inline(.never)\npub fn rare(x: i64) -> i64 { return x ^ 9 }\n")
        source = src / "main.kova"
        source.write_text("""package app
import helper.{rare}
@inline(.never)
fn frequent(x: i64) -> i64 { return x ^ 3 }
fn main() {
    for i in 0..20000 { assert(frequent(i) >= 0) }
    for i in 0..100 { assert(rare(i) >= 0) }
}
""")
        self.train(source)
        directory = self.work / "ir"
        self.env["KOVA_EMIT_LLVM_DIR"] = str(directory)
        self.env["KOVA_BOOTSTRAP_WITHOUT_RT_CORE"] = "1"
        for flag in ("--obs=train", "--pgo-use=test.kpgo"):
            self.compile(source, "out.ll", "--emit-llvm", flag)
        modules = [p.read_text() for p in directory.glob("*.ll")]
        for name, tier in (("frequent", "hot"), ("rare", "cold")):
            ir, = [m for m in modules if re.search(rf"^define .*{name}\(", m, re.M)]
            group = re.search(rf"^define .*{name}\(.*? #(\d+)", ir, re.M)[1]
            self.assertRegex(ir, rf"(?m)^attributes #{group} = .*\b{tier}\b")

    def test_cross_package_icp(self):
        src = self.work / "src"
        src.mkdir()
        (self.work / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n')
        (src / "helper.kova").write_text("""package helper
@inline(.never)
fn plus(x: i64) -> i64 { return x + 7 }
@inline(.never)
pub fn callback() -> fn(i64) -> i64 { return plus }
""")
        source = src / "main.kova"
        source.write_text("""package app
import helper.{callback}
@inline(.never)
fn apply(f: fn(i64) -> i64, x: i64) -> i64 { return f(x) }
fn main() {
    for i in 0..1500 { assert(apply(callback(), i) == i + 7) }
}
""")
        self.env["KOVA_CGU_COUNT"] = "4"
        self.train(source)
        directory = self.work / "ir"
        self.env["KOVA_EMIT_LLVM_DIR"] = str(directory)
        self.compile(source, "use.ll", "--emit-llvm", "--pgo-use=test.kpgo")
        modules = [p.read_text() for p in directory.glob("*.ll")]
        caller, = [m for m in modules if "define i32 @main(" in m]
        self.assertNotIn("__plus", caller)
        self.assertRegex(caller, r'!"VP", i32 0, i64 1500, i64 -?\d+, i64 1500')
        self.invoke(self.build(source, "app", "-O3", "--pgo-use=test.kpgo"))

    def test_dyn_icp(self):
        source = self.work / "dynamic.kova"
        source.write_text("""
pub trait Op { @no_suspend fn step(self, x: i64) -> i64 }
struct Fast { delta: i64 }
impl Op for Fast {
    @no_suspend fn step(self, x: i64) -> i64 { return x + self.delta }
}
@inline(.never)
fn dispatch(op: dyn Op, x: i64) -> i64 { return op.step(x) }
fn main() {
    let op: dyn Op = Fast { delta: 3 }
    for i in 0..1500 { assert(dispatch(op, i) == i + 3) }
}
""")
        self.train(source)
        flags = ("--pgo-use=test.kpgo",)
        ir = self.build(source, "dyn.ll", "--emit-llvm", *flags).read_text()
        call = re.search(r"call i64 %\S+\(ptr .*\).* !prof !(\d+)", ir)
        self.assertIsNotNone(call)
        self.assertRegex(ir, rf'!{call[1]} = !\{{!"VP", i32 0, i64 1500, i64 -?\d+, i64 1500\}}')
        self.invoke(self.build(source, "app", "-O3", *flags))

    def test_empty_output_environment(self):
        self.env["KOVA_PGO_OUT"] = ""
        self.invoke(self.build(HERE / "indirect.kova", "app", "--obs=train"))
        self.assertEqual((self.work / "default.kpgo").read_bytes()[:6], b"KPGO\x02\x00")

    def test_capturing_closure(self):
        source = self.work / "closure.kova"
        source.write_text("""
@inline(.never)
fn apply(f: fn(i64) -> i64, x: i64) -> i64 { return f(x) }
fn main() {
    for i in 0..8 {
        let add = |x: i64| -> i64 { return i + x }
        assert(apply(add, 7) == i + 7)
    }
}
""")
        self.train(source)
        ir = self.build(source, "train.ll", "--obs=train", "--emit-llvm").read_text()
        self.assertIn("inv.cap", ir)
        self.assertRegex(ir, r"phi .*kpgo.done.*kpgo.done")
        self.invoke(self.build(source, "app", "--pgo-use=test.kpgo"))

    def test_switch_and_promotion(self):
        source = HERE / "indirect.kova"
        self.train(source)
        flags = ("--pgo-use=test.kpgo", "--emit-llvm")
        ir = self.build(source, "use.ll", *flags).read_text()
        # CBPIR stores canonical cases. LLVM emitted 8 before 2, default first.
        switch = re.search(r"switch i64 .*?\[([^]]+)\], !prof !(\d+)", ir)
        self.assertIsNotNone(switch)
        cases = re.findall(r"i64 (\d+), label", switch[1])
        self.assertEqual(cases, ["8", "2"])
        self.assertIn(f'!{switch[2]} = !{{!"branch_weights", i32 1286, i32 0, i32 214}}', ir)
        call = re.search(r"call ptr %\S+\(.*\).* !prof !(\d+)", ir)
        self.assertIsNotNone(call)
        self.assertRegex(ir, rf'!{call[1]} = !\{{!"VP", i32 0, i64 1500, '
                             r'i64 -?\d+, i64 1400, i64 -?\d+, i64 100\}')
        optimized = self.build(source, "opt.ll", *flags, "-O3").read_text()
        # Restrict the check to the caller. The thunk itself always calls plus.
        caller = re.search(r'^define .*@"kova_fn_apply\$sl_resume"\(.*\n([\s\S]*?)^}',
                           optimized, re.M)[1]
        self.assertIn('icmp eq ptr', caller)
        self.assertIn('@"kova_fn_plus$sl_sync_thunk"', caller)
        self.assertRegex(caller, r"call i64 @kova_fn_plus\(")
        self.assertRegex(caller, r"call ptr %\S+\(ptr ")
        self.invoke(self.build(source, "app", "-O3", "--pgo-use=test.kpgo"))

    def test_direct_strict(self):
        source = ROOT / "tests/pgo/use.kova"
        self.train(source)
        self.env["KOVA_DIRECT_TRACE"] = "1"
        flags = ("--backend=direct-strict", "--pgo-layout=off", "--opt=0")
        self.invoke(self.build(source, "plain", *flags))
        log = self.compile(source, "app", *flags, "--pgo-use=test.kpgo")
        self.invoke(self.work / "app")
        self.assertIn("backend=direct-", log)
        self.assertNotIn("backend=llvm", log)
        self.assertNotIn("fallback", log)
        # Disable the order file to isolate Direct Native branch selection.
        if sys.platform == "darwin" and os.uname().machine == "arm64":
            def branches(name):
                asm = self.invoke("objdump", "-d", self.work / name).stdout
                choose = asm.split("<_kova_fn_choose>:", 1)[1].split("\n\n", 1)[0]
                return re.findall(r"\b(cbz|cbnz)\b", choose)

            self.assertGreater(branches("app").count("cbnz"), branches("plain").count("cbnz"))

    def test_verified_lowering(self):
        src = self.work / "src"
        src.mkdir()
        (self.work / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n')
        (src / "helper.kova").write_text(
            "package helper\npub fn safe(x: i64) -> i64 { return x - x }\n")
        source = src / "main.kova"
        source.write_text("package app\nimport helper.{safe}\nfn main() { assert(safe(7) == 0) }\n")
        live = ("--use-verified-facts=live", "--prove-stats")
        train = self.train(source, *live)
        use = self.compile(source, "app", *live, "--pgo-use=test.kpgo")
        self.invoke(self.work / "app")

        def evidence(log, mode):
            self.assertIn("pco-stats: elided=1", log)
            receipts = [json.loads(line) for line in
                        re.findall(r"^translation-receipt: (.*)$", log, re.M)]
            proof, = [r for r in receipts if r["consumed_fact_count"]]
            self.assertTrue(proof["passed"])
            self.assertEqual(proof["consumed_fact_count"], 1)
            self.assertGreater(proof["checked_ops"], 0)
            self.assertEqual(proof["uncovered_ops"], 0)
            self.assertRegex(log, rf"kpgo-receipt: plan=\w+ input=\w+ output=\w+ mode={mode}")
            self.assertRegex(log, r"kpgo-object: [0-9a-f]{64} plans=[0-9a-f]{64}")
            return proof

        self.assertEqual(evidence(train, 1), evidence(use, 2))
        self.compile(source, "unverified", *live, "--pgo-use=test.kpgo", "--backend=direct-strict",
                     error="TV: profiled direct object output is uncovered")
        # Move the proof into a package with uncovered operations.
        source.write_text("package app\nfn safe(x: i64) -> i64 { return x - x }\n"
                          "fn main() -> i32 { return builtin.lossy_to[i32](safe(7)) }\n")
        self.compile(source, "uncovered", *live, "--obs=train",
                     error="TV: incomplete coverage in proof-consuming package")


if __name__ == "__main__":
    unittest.main()
