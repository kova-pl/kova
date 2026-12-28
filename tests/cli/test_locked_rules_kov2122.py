"""Cold RFC 0033/0044/0055 consumer checks against real offline locks."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

# CLI helpers are siblings when run as a script or by CTest.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from locked_replay_kov2032 import SANDBOX, network_isolation, offline, stamp


RULE = """package rules
import std.collections.vec.{Vec}
import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct passive {}

@passive
pub fn marker() -> i64 { return 0 }

@comptime_check(id: "vendor.audit", on: ["passive"])
@pure
@no_io
pub fn audit(ctx: AnalysisCtx) -> void {
    let items = ctx.items_with_attr("*")
    if items.len() > 0 {
        let mut notes = Vec[String].new()
        notes.push("consumer audit")
        ctx.report_error(items.index_get(0).span, "E0298", "FINDING", notes)
    }
}
"""


class Consumer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kov2122-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def cli(self, app, *args, error=None):
        lock = app / "kova.lock"
        before = stamp(lock) if lock.exists() else None
        trace = app / "git.trace"
        env = offline._clean_env(dict(KOVA_SOURCE_ROOT=str(offline.ROOT),
                                      KOVA_STD_DIR=str(offline.ROOT / "std"),
                                      GIT_TRACE2_EVENT=str(trace), GIT_ALLOW_PROTOCOL="file"))
        env.pop("KOVA_COMPTIME_CHECK_BUDGET", None)
        result = subprocess.run([*SANDBOX, offline._kova_bin(), *args], cwd=app, env=env,
                                text=True, capture_output=True, timeout=90)
        text = result.stdout + result.stderr
        self.assertFalse(trace.exists(), "unexpected offline git invocation")
        if before:
            self.assertEqual(before, stamp(lock))
        if error:
            self.assertGreater(result.returncode, 0, text)
            self.assertIn(error, text)
        else:
            self.assertEqual(result.returncode, 0, text)
        return text

    def workspace(self, name, transitive=False, unsafe=False, rule=RULE, helper=False, subpackage=False):
        app = self.root / name
        pkg = app / "rules"
        pkg.mkdir(parents=True)
        src = rule.replace("FINDING", "finding-" + name)
        if helper:
            (pkg / "helper").mkdir()
            (pkg / "helper/helper.kova").write_text(
                "package rules.helper\n@pure\n@no_io\npub fn decide() -> i64 { return 1 }\n")
            src = src.replace("package rules", "package rules\nimport rules.helper.{decide}")
        if unsafe:
            src = src.replace("let items =", "let _ = unsafe { 7 }\n    let items =")
        if subpackage:
            (pkg / "audit").mkdir()
            (pkg / "audit/audit.kova").write_text(src.replace("package rules", "package rules.audit"))
        else:
            (pkg / "rules.kova").write_text(src)
        (pkg / "mod.kova").write_text('Mod { name: "rules", version: "1.0.0" }\n')
        dep = "rules"
        if transitive:
            dep = "bridge"
            bridge = app / dep
            bridge.mkdir()
            (bridge / "mod.kova").write_text(
                'Mod { name: "bridge", version: "1.0.0", deps: { rules: { path: "../rules" } } }\n')
            (bridge / "bridge.kova").write_text(
                "package bridge\nimport rules\npub fn marker() -> i64 { return rules.marker() }\n")
        (app / "mod.kova").write_text(
            'Mod { name: "consumer", deps: { %s: { path: "./%s" } } }\n' % (dep, dep))
        (app / "main.kova").write_text(
            "package consumer\nimport %s\nfn main() -> i64 { return %s.marker() }\n" % (dep, dep))
        if subpackage:
            (app / "main.kova").write_text(
                "package consumer\nimport rules.audit.{marker}\nfn main() -> i64 { return marker() }\n")
        self.cli(app, "fetch")
        self.cli(app, "fetch", "--offline")
        entries = json.loads((app / "kova.lock").read_text())["packages"]
        pin = next(p for p in entries if p["name"] == "rules")
        discovery = self.cli(app, "check", "main.kova", "--format=json")
        rows = json.loads(discovery)["targets"][0]["comptime_checks"]
        self.assertTrue(all(r["status"] == "NOT_CHECKED" for r in rows), rows)
        rows = [r for r in rows if r["id"] == "vendor.audit"]
        self.assertEqual(len(rows), 1)
        instance = re.search(r"ki_[0-9a-f]{64}\.rules(?:\.audit)?$", rows[0]["reason"])
        self.assertIsNotNone(instance, rows)
        return app, dict(package=pin["name"], instance=instance.group(),
                         source=pin["url"], version=pin["vers"],
                         digest=pin["hash"], scope="project", facts="v1", budget=5000, policy="required")

    def configure(self, app, pin, **changes):
        fields = ", ".join(f"{k} = {json.dumps(v)}" for k, v in {**pin, **changes}.items())
        (app / "kova.toml").write_text('[checks.rules]\n"vendor.audit" = { ' + fields + ' }\n')

    def check(self, app, status, error=None):
        text = self.cli(app, "check", "main.kova", "--format=json", error=error)
        target = json.JSONDecoder().raw_decode(text)[0]["targets"][0]
        rows = [r for r in target["comptime_checks"] if r["id"] == "vendor.audit"]
        self.assertEqual([r["status"] for r in rows], [status], text)
        return target["diagnostics"]


class LockedRules(Consumer):
    def test_padded_required_table(self):
        app, pin = self.workspace("padded")
        self.configure(app, pin, instance="ki_" + "0" * 64 + ".rules")
        config = app / "kova.toml"
        original = config.read_text()
        for header in ("[ checks . rules ]", '[ "checks" . "rules" ]'):
            config.write_text(original.replace("[checks.rules]", header))
            self.check(app, "NOT_CHECKED", "missing rule artifact")
        for header in ("[[ checks . rules ]]", "[checks..rules]", "[checks.rules"):
            config.write_text(original.replace("[checks.rules]", header))
            self.cli(app, "check", "main.kova", error="malformed checks table")

    def test_disabled_entrypoint(self):
        rule = RULE.replace("let items =", "blocked(ctx)\n    let items =") + """
@comptime_check(id: "vendor.blocked", on: ["passive"])
@pure
@no_io
pub fn blocked(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("*").len()
}
"""
        app, pin = self.workspace("blocked", rule=rule)
        self.configure(app, pin)
        config = app / "kova.toml"
        line = config.read_text().splitlines()[1]
        with config.open("a") as out:
            out.write(line.replace("vendor.audit", "vendor.blocked").replace("required", "disabled") + "\n")
        self.check(app, "SANDBOX_VIOLATION", "direct call to @comptime_check")

    def test_duplicate_checker_entrypoint(self):
        rule = RULE.replace("let items =", "duplicate(ctx)\n    let items =") + """
@comptime_check(id: "vendor.audit", on: ["passive"])
@pure
@no_io
pub fn duplicate(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("*").len()
}
"""
        app, pin = self.workspace("duplicate", rule=rule)
        self.configure(app, pin)
        self.check(app, "SANDBOX_VIOLATION", "direct call to @comptime_check")

    def test_lock_version_only(self):
        app, pin = self.workspace("reversion")
        self.configure(app, pin)
        lock = app / "kova.lock"
        data = json.loads(lock.read_text())
        data["packages"][0]["vers"] = "2.0.0"
        lock.write_text(json.dumps(data))
        self.cli(app, "check", "main.kova", error="path package identity differs")

    def test_checker_versions(self):
        for key in ("fact_version", "facts", "rule_version"):
            with self.subTest(key=key):
                rule = RULE.replace("on: [", f'{key}: "v2", on: [')
                app, pin = self.workspace(key, rule=rule)
                self.configure(app, pin)
                self.check(app, "NOT_CHECKED", "incompatible checker")

    def test_imported_helper(self):
        rule = RULE.replace("items.len() > 0", "items.len() >= decide()")
        app, pin = self.workspace("delegated", rule=rule, helper=True)
        self.configure(app, pin)
        self.check(app, "SANDBOX_VIOLATION", "unsupported imported checker helper")

    def test_imported_function_reference(self):
        for name, use in (("reference", "let _ = callback"), ("indirect", "let _ = callback()")):
            with self.subTest(name=name):
                rule = RULE.replace("let items =", f"let callback: fn() -> i64 = decide\n    {use}\n    let items =")
                app, pin = self.workspace(name, rule=rule, helper=True)
                self.configure(app, pin)
                self.check(app, "SANDBOX_VIOLATION", "unsupported function reference")

    def test_subpackage_owner(self):
        app, pin = self.workspace("subpkg", subpackage=True)
        self.assertTrue(pin["instance"].endswith(".rules.audit"))
        self.configure(app, pin)
        self.check(app, "EXECUTED", "finding-subpkg")
        self.configure(app, pin, package="rules.audit")
        self.check(app, "NOT_CHECKED", "identity mismatch")
        self.configure(app, pin, instance=pin["instance"][:-6])
        self.check(app, "NOT_CHECKED", "identity mismatch")

    def test_identity_and_policy(self):
        a, first = self.workspace("alpha")
        b, second = self.workspace("beta")
        self.assertNotEqual(first["digest"], second["digest"])
        self.check(a, "NOT_CHECKED")
        self.configure(a, first, policy="disabled")
        self.check(a, "DISABLED")
        self.configure(a, first, policy="advisory")
        diagnostics = self.check(a, "EXECUTED")
        self.assertTrue(any("finding-alpha" in d["message"] and d["severity"] == "warning"
                            for d in diagnostics), diagnostics)
        self.configure(b, first)
        self.check(b, "NOT_CHECKED", "identity mismatch")
        for app, pin in ((a, first), (b, second)):
            self.configure(app, pin)
            self.check(app, "EXECUTED", "finding-" + app.name)
        self.assertNotIn("finding-beta", self.cli(b, "build", "main.kova", "-o", "program"))

    def test_rejected_pins_and_tamper(self):
        app, pin = self.workspace("reject")
        for field, value, reason in [
            ("instance", "ki_" + "0" * 64 + ".rules", "identity mismatch"),
            ("source", "path:other", "identity mismatch"),
            ("version", "2.0.0", "identity mismatch"),
            ("digest", "0" * 64, "identity mismatch"),
            ("facts", "v2", "fact version"),
            ("scope", "host", "unsupported scope"),
            ("policy", "implicit", "invalid policy"),
        ]:
            with self.subTest(field=field):
                self.configure(app, pin, **{field: value})
                self.cli(app, "check", "main.kova", error=reason)
        self.configure(app, pin, budget=1)
        self.check(app, "BUDGET_EXHAUSTED", "BUDGET_EXHAUSTED")
        self.configure(app, pin)
        (app / "rules/rules.kova").write_text(RULE)
        self.cli(app, "check", "main.kova", error="does not match kova.lock")

    def test_source_swap_with_identical_bytes(self):
        app, pin = self.workspace("swap")
        self.configure(app, pin)
        shutil.copytree(app / "rules", app / "mirror")
        manifest = app / "mod.kova"
        manifest.write_text(manifest.read_text().replace("./rules", "./mirror"))
        self.cli(app, "check", "main.kova", error="no lockfile pin")
        # Even after a legitimate re-lock, the old project grant is invalid.
        (app / "kova.lock").unlink()
        self.cli(app, "fetch")
        entry = json.loads((app / "kova.lock").read_text())["packages"][0]
        self.assertEqual(pin["digest"], entry["hash"])
        self.assertNotEqual(pin["source"], entry["url"])
        self.check(app, "NOT_CHECKED", "identity mismatch")

    def test_transitive_and_sandbox(self):
        app, pin = self.workspace("nested", transitive=True)
        self.check(app, "NOT_CHECKED")
        (app / "kova.toml").write_text('[checks]\nenable = ["vendor.audit"]\n')
        self.cli(app, "check", "main.kova", error="unknown @comptime_check")
        self.configure(app, pin)
        self.check(app, "EXECUTED", "finding-nested")
        bad, pin = self.workspace("unsafeop", unsafe=True)
        self.configure(bad, pin)
        self.check(bad, "SANDBOX_VIOLATION", "SANDBOX_VIOLATION")


class Isolation(Consumer):
    @unittest.skipUnless(SANDBOX, "requires macOS network sandbox")
    def test_network_control(self):
        self.assertEqual(network_isolation(), "verified")

    def test_missing_artifact_preserves_core(self):
        _, pin = self.workspace("producer")
        app = self.root / "missing"
        app.mkdir()
        (app / "mod.kova").write_text('Mod { name: "consumer" }\n')
        main = app / "main.kova"
        source = """package consumer
fn read_at(i: i64) -> i64 {
    let values = [1, 2]
    return values[i]
}
fn main() -> i64 { return read_at(3) }
"""

        def build():
            self.cli(app, "build", "main.kova", "--emit-cbpir", "out.cbpir", "-o", "program")
            exe = app / ("program.exe" if os.name == "nt" else "program")
            run = subprocess.run([exe], cwd=app, capture_output=True, timeout=10)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn(b"out of bounds", run.stderr)
            return (app / "out.cbpir").read_bytes(), run.returncode

        main.write_text(source)
        self.cli(app, "check", "main.kova")
        baseline = build()
        self.configure(app, pin)
        self.check(app, "NOT_CHECKED", "missing rule artifact")
        self.assertEqual(baseline, build())
        self.configure(app, pin, policy="advisory")
        self.assertIn("warning", self.cli(app, "check", "main.kova"))
        main.write_text(source.replace("read_at(3)", "missing_function()"))
        self.configure(app, pin)
        self.cli(app, "check", "main.kova", error="unresolved identifier")


if __name__ == "__main__":
    unittest.main()
