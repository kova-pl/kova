import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_kov1927_bmc_transition import contracts
from tools.fv_verify import bmc_cli

ROOT = Path(__file__).resolve().parents[1]
KOVA = Path(os.getenv("KOVA_BIN", ROOT / "build/local-dev/kova")).resolve()
MODEL = ROOT / "tests/fixtures/bmc_model/counter.json"


class CliTests(unittest.TestCase):
    def invoke(self, code, *args, model=MODEL):
        p = subprocess.run([KOVA, "verify", "--backend=z3-bmc", "--json", *args, model],
                           capture_output=True, encoding="utf-8", timeout=240)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        report = json.loads(p.stdout)
        self.assertEqual(report["exit_code"], code)
        self.assertFalse(report["proved"])
        self.assertEqual(report["ok"], code == 0)
        return report

    def test_helper_wire_format(self):
        helper = ROOT / "tools/fv_verify/bmc_cli.py"
        run = subprocess.run([sys.executable, "-B", helper, KOVA, "--json"],
                             env=dict(os.environ, PYTHONIOENCODING="utf-16"),
                             capture_output=True, timeout=240)
        self.assertEqual(run.returncode, 2)
        self.assertNotIn(b"\r", run.stdout)
        body, marker = run.stdout.decode("utf-8").splitlines(keepends=True)
        self.assertEqual(json.loads(body)["status"], "invalid_arguments")
        self.assertEqual(marker, "KOVA_BMC_END_2\n")

    def test_native_marker_newlines(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "tools/fv_verify/bmc_cli.py"
            helper.parent.mkdir(parents=True)
            for newline in (b"\n", b"\r\n"):
                payload = b"body" + newline + b"KOVA_BMC_END_10" + newline
                helper.write_text(f"import sys\nsys.stdout.buffer.write({payload!r})\nsys.exit(10)\n",
                                  encoding="utf-8")
                run = subprocess.run([KOVA, "verify", "--backend=z3-bmc", "--depth=0", MODEL],
                                     env=dict(os.environ, KOVA_SOURCE_ROOT=tmp),
                                     capture_output=True, timeout=240)
                self.assertEqual(run.returncode, 10, run.stderr)
                self.assertEqual(run.stdout.splitlines(), [b"body"])

    def test_grounding_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "typed.json"
            doc = contracts()
            inputs = doc["contracts"]["step"]["inputs"]
            for upper, code, status in ((9999, 10, "budget_exceeded"), (65536, 2, "invalid_model")):
                inputs["extra"] = ["u16", 0, upper]
                path.write_text(json.dumps(doc), encoding="utf-8")
                report = self.invoke(code, "--depth=1", "--solver=/missing/z3", model=path)
                self.assertEqual(report["status"], status)

    def test_errors(self):
        for args in ([], ["--depth=-1"], ["--depth=1.0"], ["--depth=1", "--emit-facts", "x"],
                     ["--depth=1", "--depth=0"]):
            self.invoke(2, *args)
        for k in (3, 257):
            self.assertEqual(self.invoke(10, f"--depth={k}")["status"], "budget_exceeded")
        self.invoke(2, "--depth=0", model=MODEL.with_name("liveness.json"))
        self.assertEqual(self.invoke(2, "--depth=0", "--solver=/missing/z3")["status"], "solver_unavailable")

    @unittest.skipUnless(shutil.which("z3"), "requires Z3")
    def test_text_and_default_backend(self):
        text = subprocess.run([KOVA, "verify", "--backend=z3-bmc", "--depth=2", MODEL],
                              capture_output=True, encoding="utf-8", timeout=240)
        self.assertEqual(text.returncode, 10)
        self.assertIn("counterexample:", text.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "ordinary.kova"
            source.write_text("package ordinary\n@ensures(res => res == x)\n"
                              "pub fn identity(x: i64) -> i64 { return x }\n", encoding="utf-8")
            default = subprocess.run([KOVA, "verify", "--json", source],
                                     capture_output=True, encoding="utf-8", timeout=240)
            self.assertEqual(default.returncode, 0, default.stderr)
            self.assertEqual(json.loads(default.stdout)["schema"], "kova.verify.v1")

    @unittest.skipUnless(os.name == "posix", "shell solver fixture")
    def test_native_contract_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "typed.json"
            path.write_text(json.dumps(contracts()), encoding="utf-8")
            native = Path(tmp) / "native"
            for status, code, expected, exit_code in (
                    ("infra_error", 2, "solver_error", 2),
                    ("timeout", 10, "solver_timeout", 2),
                    ("failed", 10, "contract_mismatch", 10)):
                report = dict(schema="kova.verify.v1", status=status, exit_code=code, results=[])
                native.write_text(f"#!/bin/sh\necho '{json.dumps(report)}'\nexit {code}\n",
                                  encoding="utf-8")
                native.chmod(0o755)
                run = subprocess.run([sys.executable, "-B", ROOT / "tools/fv_verify/bmc_cli.py",
                                      native, "--backend=z3-bmc", "--json", "--depth=1",
                                      "--solver", native, path],
                                     capture_output=True, encoding="utf-8", timeout=240)
                self.assertEqual(run.returncode, exit_code, run.stderr)
                self.assertEqual(json.loads(run.stdout.splitlines()[0])["status"], expected)

    @unittest.skipUnless(os.name == "posix", "shell solver fixture")
    def test_truncated_solver(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "solver"
            stub.write_text("""#!/bin/sh
read version
echo '(:version "1.0")'
while read line; do
    if [ "$line" = "(check-sat)" ]; then echo sat; exit 0; fi
done
""", encoding="utf-8")
            stub.chmod(0o755)
            self.assertEqual(self.invoke(2, "--depth=0", "--solver", stub)["status"], "solver_error")

    @unittest.skipUnless(shutil.which("z3"), "requires Z3")
    def test_receipt_hardlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp) / "model.json"
            dest = Path(tmp) / "receipt.json"
            shutil.copyfile(MODEL, model)
            os.link(model, dest)
            self.invoke(2, "--depth=1", "--emit-receipt", dest, model=model)
            self.assertEqual(model.read_bytes(), MODEL.read_bytes())
            self.assertTrue(dest.samefile(model))
            dest.unlink()
            old = Path(tmp) / "old.json"
            old.write_text("old", encoding="utf-8")
            os.link(old, dest)
            report = self.invoke(0, "--depth=1", "--emit-receipt", dest, model=model)
            self.assertEqual(old.read_text(encoding="utf-8"), "old")
            self.assertEqual(json.loads(dest.read_text(encoding="utf-8")), report["receipt"])

    @unittest.skipUnless(shutil.which("z3"), "requires Z3")
    def test_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / "receipt.json"
            report = self.invoke(0, "--depth=1", "--emit-receipt", receipt)
            self.assertEqual(report["status"], "bounded_safe")
            self.invoke(0, "--depth=1", "--check-receipt", receipt)
            self.invoke(11, "--depth=0", "--check-receipt", receipt)
            self.invoke(11, "--depth=1", "--deadlock", "--check-receipt", receipt)
            self.invoke(2, "--depth=1", "--check-receipt", receipt, "--solver=/missing/z3")
            receipt.write_text("{", encoding="utf-8")
            self.invoke(11, "--depth=1", "--check-receipt", receipt)
            failed = self.invoke(10, "--depth=2")
            self.assertEqual(failed["counterexamples"][0]["states"], ["s0", "s1", "s2"])

    @unittest.skipUnless(shutil.which("z3"), "requires Z3")
    def test_native_contract_and_wd(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "typed.json"
            doc = contracts()
            path.write_text(json.dumps(doc), encoding="utf-8")
            self.invoke(0, "--depth=1", model=path)
            report = self.invoke(10, "--depth=2", model=path)
            self.assertEqual(report["counterexamples"][0]["steps"][0]["inputs"], {"n": 1})
            step = doc["contracts"]["step"]
            step["writes"]["count"] = ["div", ["old", "count"], ["input", "n"]]
            path.write_text(json.dumps(doc), encoding="utf-8")
            self.assertEqual(self.invoke(10, "--depth=1", model=path)["status"], "trap")
            step["requires"] = ["const", "bool", False]
            path.write_text(json.dumps(doc), encoding="utf-8")
            self.invoke(0, "--depth=1", model=path)
            self.assertEqual(self.invoke(10, "--depth=1", "--deadlock", model=path)
                             ["counterexamples"][0]["goal"], "deadlock")

    def test_format_flag_parsing(self):
        self.assertTrue(bmc_cli.wants_json(["--json", "m.json"]))
        self.assertTrue(bmc_cli.wants_json(["--format=json", "m.json"]))
        self.assertTrue(bmc_cli.wants_json(["--format", "json", "m.json"]))
        self.assertFalse(bmc_cli.wants_json(["--format=text", "m.json"]))
        self.assertFalse(bmc_cli.wants_json(["--format", "text", "json"]))
        self.assertFalse(bmc_cli.wants_json(["--format", "text", "--", "--json"]))
        self.assertFalse(bmc_cli.wants_json(["--format", "--json", "m.json"]))
        self.assertFalse(bmc_cli.wants_json(["--format"]))
        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp) / "json"
            model.write_text("{}", encoding="utf-8")
            run = subprocess.run(
                [sys.executable, "-B", ROOT / "tools/fv_verify/bmc_cli.py",
                 KOVA, "--backend=z3-bmc", "--depth=0", "--format", "text", model],
                capture_output=True, encoding="utf-8", timeout=60,
            )
            self.assertEqual(run.returncode, 2)
            self.assertTrue(run.stdout.startswith("z3-bmc "), run.stdout)
            self.assertNotIn('"schema"', run.stdout)
