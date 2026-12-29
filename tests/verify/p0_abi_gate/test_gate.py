"""Exercise real release codegen and the pre-emission CBPIR verifier."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel/kova")).resolve()


class AbiGate(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.env = dict(os.environ, KOVA_CGU_COUNT="4", KOVA_CGU_TIMINGS="1",
                        KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                        KOVA_GLOBAL_CACHE_DIR=str(self.work / "cache"))
        self.exe = self.work / "probe"

    def fixture(self, name, extra=""):
        path = self.work / name
        path.write_text((HERE / name).read_text(encoding="utf-8") + extra,
                        encoding="utf-8", newline="\n")
        return path

    def invoke(self, *args, success=True):
        with tempfile.TemporaryFile() as log:
            result = subprocess.run(args, cwd=self.work, env=self.env, stdout=log,
                                    stderr=subprocess.STDOUT, timeout=240)
            log.seek(0)
            output = log.read().decode("utf-8", errors="replace")
        self.assertEqual(result.returncode == 0, success, output[-4000:])
        return output

    def test_private_specializations_and_vector(self):
        libs = []
        for module in ("left", "right"):
            obj = self.work / f"{module}.o"
            self.invoke(KOVA, "build", self.fixture(f"{module}.kova"), "--release",
                        "--emit-obj", "-o", obj)
            self.assertNotIn("pick_value", self.invoke("nm", "-g", obj))
            libs.append(f"--link-lib={obj}")
        # Keep at least 48 live functions in the entry package. Smaller release
        # inputs are automatically folded into a single CGU, even with count=4.
        body = "\nfn check_shards() -> i64 { return step0(0) - 52 }\n"
        for i in range(52):
            expr = f"step{i + 1}(x + 1)" if i < 51 else "x + 1"
            body += f"@inline(never)\nfn step{i}(x: i64) -> i64 {{ return {expr} }}\n"
        source = self.fixture("main.kova", body)
        log = self.invoke(KOVA, "build", source, "--release", *libs, "-o", self.exe)
        self.assertGreaterEqual(len(re.findall(r"kova cgu emit pkg=.*main\.kova backend=llvm", log)), 4, log[-3000:])
        self.invoke(self.exe)

    def test_replicated_body_invalidates_consumers(self):
        src = self.work / "incremental.kova"
        body = """@inline(never)
fn inner[T: Copy](x: T, n: i64) -> i64 { return n + 1 }
@inline(never)
fn outer[T: Copy](x: T, n: i64) -> i64 { return inner[T](x, n) }
fn main() -> i64 { return step0(52) }
"""
        for i in range(52):
            call = "outer[i64](x, x)"
            expr = f"step{i + 1}({call})" if i < 51 else call
            body += f"@inline(never)\nfn step{i}(x: i64) -> i64 {{ return {expr} }}\n"
        # All four shards use outer -> inner. Keep the IDs and constants fixed.
        for op, expected in (("+", 104), ("-", 0)):
            src.write_text(body.replace("n + 1", f"n {op} 1"), encoding="utf-8", newline="\n")
            log = self.invoke(KOVA, "build", src, "--release", "-o", self.exe)
            self.assertGreaterEqual(len(re.findall(r"kova cgu emit pkg=.*incremental\.kova", log)), 4,
                                    log[-3000:])
            self.assertEqual(subprocess.run([self.exe], timeout=240).returncode, expected)

    def test_replicated_operand_order_invalidates_consumers(self):
        src = self.work / "operands.kova"
        body = """fn first(a: i64, b: i64) -> i64 { return a }
@inline(never)
fn pick[T: Copy](x: T, callback: @no_suspend fn(i64, i64) -> i64, a: i64, b: i64) -> i64 {
    let pair = [a, b]
    let tuple = (a, b)
    return callback(a, b) + pair[0] + tuple.0
}
fn main() -> i64 { return step0(0) }
"""
        for i in range(52):
            call = "x + pick[i64](x, first, 0, 1)"
            expr = f"step{i + 1}({call})" if i < 51 else call
            body += f"@inline(never)\nfn step{i}(x: i64) -> i64 {{ return {expr} }}\n"
        build = (KOVA, "build", src, "--release", "--emit-cbpir", "operands.cbpir", "-o", self.exe)
        # Change one operand table at a time, keeping all constants and sizes fixed.
        swapped = body.replace("callback(a, b)", "callback(b, a)")
        for text, expected in ((body, 0), (swapped, 52), (swapped.replace("[a, b]", "[b, a]"), 104)):
            src.write_text(text, encoding="utf-8", newline="\n")
            log = self.invoke(*build)
            if text == body:
                self.assertNotRegex(self.invoke(*build), r"kova cgu emit pkg=.*operands\.kova")
            self.assertGreaterEqual(len(re.findall(r"kova cgu emit pkg=.*operands\.kova", log)), 4,
                                    log[-3000:])
            self.assertEqual(subprocess.run([self.exe], timeout=240).returncode, expected)

        # A source swap may also reorder VAR instructions. Isolate the operand
        # tables in the emitted module and check each consumer's actual digest.
        self.invoke(KOVA, "build", self.fixture("operand_tables.kova"), "--release", "-o", self.exe)
        self.invoke(self.exe)

    def test_stackless_resume_invalidates_parent(self):
        # No generic specializations. Only the arithmetic in the resume body changes.
        src = self.work / "suspending.kova"
        body = """@inline(never)
fn compute(x: i64) -> i64 {
    yield()
    return x + 3
}
fn main() -> i64 { return compute(11) }
"""
        blob = self.work / "suspending.cbpir"
        build = (KOVA, "build", src, "--release", "--coro-mode=stackless",
                 "--emit-cbpir", blob, "-o", self.exe)
        for op, expected in (("+", 14), ("-", 8)):
            src.write_text(body.replace("x + 3", f"x {op} 3"), encoding="utf-8", newline="\n")
            log = self.invoke(*build)
            self.assertIn(b"compute$sl_resume", blob.read_bytes())
            self.assertEqual(subprocess.run([self.exe], timeout=240).returncode, expected)
            self.assertRegex(log, r"kova cgu emit pkg=.*suspending\.kova")
            if op == "+":
                self.assertNotRegex(self.invoke(*build), r"kova cgu emit pkg=.*suspending\.kova")

    def test_cross_package_cached_export(self):
        self.check_cached_export()

    def check_cached_export(self):
        (self.work / "provider.kova").write_text(
            'package provider\npub fn anchor() -> i64 { return 0 }\n'
            '@export("abi_probe")\nfn provide(x: i64) -> i64 { return x }\n',
            encoding="utf-8", newline="\n")
        src = self.work / "caller.kova"
        for ty in ("i64", "i32"):
            src.write_text('import provider.{anchor}\n'
                           f'extern "C" fn abi_probe(x: {ty}) -> i64\n'
                           'fn main() -> i64 { return anchor() + unsafe { abi_probe(0) } }\n',
                           encoding="utf-8", newline="\n")
            log = self.invoke(KOVA, "build", src, "--release", "-o", self.exe, success=ty == "i64")
            if ty == "i64":
                self.invoke(self.exe)
                self.exe.unlink()
        self.assertRegex(log, r"abi_consistency_gate.*abi_probe.*caller fingerprint.*callee fingerprint")
        self.assertFalse(self.exe.exists())

    def test_direct_rejects_before_object_write(self):
        self.env.update(KOVA_PRUNE_REACHABLE="0", KOVA_DIRECT_TRACE="1")
        src = self.fixture("collision.kova")
        log = self.invoke(KOVA, "build", src, "--backend=direct-strict", "-o", self.exe, success=False)
        self.assertRegex(log, r"abi_consistency_gate.*kova_fn_main")
        self.assertNotIn("kova cgu emit pkg=", log)
        self.assertFalse(self.exe.exists())

    def test_cached_objects_still_checked(self):
        # The unpruned DAG lowers packages independently. Both objects are
        # cached before the first link fails, so the retry needs no emission.
        self.env.update(KOVA_PRUNE_REACHABLE="0", KOVA_DIRECT_TRACE="1")
        self.check_cached_export()
        log = self.invoke(KOVA, "build", self.work / "caller.kova", "--release",
                          "-o", self.exe, success=False)
        self.assertRegex(log, r"abi_consistency_gate.*abi_probe")
        self.assertNotIn("kova cgu emit pkg=", log)
        self.assertFalse(self.exe.exists())

    def test_stackless_output_layout(self):
        self.invoke(KOVA, "build", self.fixture("stackless.kova"), "--release", "-o", self.exe)
        log = self.invoke(self.exe)
        self.assertRegex(log, r"abi_consistency_gate.*probe\$sl_sync_thunk.*out=.*vs callee fingerprint.*out=")

    def test_reject_before_emission(self):
        src = self.fixture("collision.kova")
        obj = self.work / "probe.o"
        errors = []
        for _ in range(2):
            log = self.invoke(KOVA, "build", src, "--release", f"--keep-obj={obj}",
                              "-o", self.exe, success=False)
            self.assertNotRegex(log, r"kova cgu emit pkg=.*collision\.kova")
            self.assertFalse(obj.exists())
            self.assertFalse(self.exe.exists())
            self.assertRegex(log, r"abi_consistency_gate.*kova_fn_main.*caller fingerprint.*callee fingerprint")
            errors.append(next(line for line in log.splitlines() if "abi_consistency_gate" in line))
        self.assertEqual(*errors)


if __name__ == "__main__":
    unittest.main()
