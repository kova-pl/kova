"""KOV-2122 cold-start third-party rule lock, opt-in, policy and isolation matrix."""
from __future__ import annotations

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

MAIN = """package consumer
import rules
fn main() -> i64 { return rules.marker() }
"""

VERIFY_MAIN = """package consumer
fn ident(x: i32) -> i32 { return x }
@ensures(r => r == x)
pub fn same(x: i32) -> i32 { return ident(x) }
fn main() -> i64 { return 0 }
"""

NO_RULE_MAIN = """package consumer
fn main() -> i64 { return 1 }
"""


def resolve_kova_bin() -> Path:
    suffix = ".exe" if sys.platform == "win32" else ""
    value = os.environ.get("KOVA_BIN", "").strip()
    if value:
        path = Path(value).resolve()
        if suffix and not path.suffix:
            path = path.with_suffix(suffix)
        if path.is_file():
            return path
    for candidate in sorted(ROOT.glob("build*/kova" + suffix)):
        if candidate.is_file():
            return candidate.resolve()
    found = shutil.which("kova")
    if found:
        return Path(found).resolve()
    raise FileNotFoundError("set KOVA_BIN to a built kova compiler")


KOVA = resolve_kova_bin()


def unwrap_marker(text: str) -> dict:
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{") and '"targets"' in line:
            return json.loads(line)
    raise AssertionError("check --format=json emitted no JSON target: " + text[:800])


class Workspace:
    """Deterministic cold consumer workspace with one locked rule package."""

    def __init__(self, root: Path, name: str, *, transitive: bool = False, unsafe: bool = False,
                 rule: str = RULE, helper: bool = False) -> None:
        self.app = root / name
        package = self.app / "rules"
        package.mkdir(parents=True)
        source = rule.replace("FINDING", "finding-" + name)
        if helper:
            (package / "helper").mkdir()
            (package / "helper/helper.kova").write_text(
                "package rules.helper\n@pure\n@no_io\npub fn decide() -> i64 { return 1 }\n",
                encoding="utf-8", newline="\n")
            source = source.replace("package rules", "package rules\nimport rules.helper.{decide}")
        if unsafe:
            source = source.replace("let items =", "let _ = unsafe { 7 }\n    let items =")
        (package / "rules.kova").write_text(source, encoding="utf-8", newline="\n")
        (package / "mod.kova").write_text('Mod { name: "rules", version: "1.0.0" }\n',
                                          encoding="utf-8", newline="\n")
        dependency = "rules"
        if transitive:
            dependency = "bridge"
            bridge = self.app / dependency
            bridge.mkdir()
            (bridge / "mod.kova").write_text(
                'Mod { name: "bridge", version: "1.0.0", deps: { rules: { path: "../rules" } } }\n',
                encoding="utf-8", newline="\n")
            (bridge / "bridge.kova").write_text(
                "package bridge\nimport rules\npub fn marker() -> i64 { return rules.marker() }\n",
                encoding="utf-8", newline="\n")
        (self.app / "mod.kova").write_text(
            'Mod { name: "consumer", deps: { %s: { path: "./%s" } } }\n' % (dependency, dependency),
            encoding="utf-8", newline="\n")
        (self.app / "main.kova").write_text(
            "package consumer\nimport %s\nfn main() -> i64 { return %s.marker() }\n" %
            (dependency, dependency), encoding="utf-8", newline="\n")


class Runner:
    def cli(self, app: Path, *args: str, code: int | None = 0,
            error: str | None = None, env_extra: dict[str, str] | None = None) -> str:
        lock = app / "kova.lock"
        before = stamp(lock) if lock.exists() else None
        trace = app / "git.trace"
        env = offline._clean_env({
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "GIT_TRACE2_EVENT": str(trace),
            "GIT_ALLOW_PROTOCOL": "file",
        })
        env.pop("KOVA_COMPTIME_CHECK_BUDGET", None)
        if env_extra:
            env.update(env_extra)
        result = subprocess.run([*SANDBOX, str(KOVA), *args], cwd=app, env=env,
                                text=True, encoding="utf-8", capture_output=True, timeout=120)
        text = result.stdout + result.stderr
        self.assertFalse(trace.exists(), "unexpected network-capable Git invocation: " + text)
        if before is not None:
            self.assertEqual(before, stamp(lock), "implicit lock mutation: " + text)
        if error is not None:
            self.assertNotEqual(result.returncode, 0, text)
            self.assertIn(error, text)
        elif code is not None:
            self.assertEqual(result.returncode, code, text)
        return text


class ThirdPartyRuleLock(Runner, unittest.TestCase):
    def setUp(self) -> None:
        work = tempfile.TemporaryDirectory(prefix="kov2122-")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()

    def workspace(self, name: str, **options) -> tuple[Path, dict]:
        workspace = Workspace(self.root, name, **options)
        app = workspace.app
        self.cli(app, "fetch")
        self.cli(app, "fetch", "--offline")
        entries = json.loads((app / "kova.lock").read_text(encoding="utf-8"))["packages"]
        pin = next(entry for entry in entries if entry["name"] == "rules")
        discovery = unwrap_marker(self.cli(app, "check", "main.kova", "--format=json"))
        target = discovery["targets"][0]
        rows = target["comptime_checks"]
        self.assertTrue(all(row["status"] == "NOT_CHECKED" for row in rows), rows)
        audit = [row for row in rows if row["id"] == "vendor.audit"]
        self.assertEqual(len(audit), 1, rows)
        match = re.search(r"ki_[0-9a-f]{64}\.rules$", audit[0]["reason"])
        self.assertIsNotNone(match, audit)
        return app, {
            "package": pin["name"],
            "instance": match.group(),
            "version": pin["vers"],
            "source": pin["url"],
            "digest": pin["hash"],
            "facts": "v1",
            "scope": "project",
            "budget": 5000,
            "policy": "required",
        }

    def configure(self, app: Path, pin: dict, **changes) -> None:
        values = {**pin, **changes}
        fields = ", ".join(f"{key} = {json.dumps(value)}" for key, value in values.items())
        (app / "kova.toml").write_text('[checks.rules] # consumer grants\n"vendor.audit" = { ' + fields + ' }\n',
                                       encoding="utf-8", newline="\n")

    def check(self, app: Path, status: str, text: str | None = None,
              code: int | None = 0) -> list[dict]:
        output = self.cli(app, "check", "main.kova", "--format=json", code=code)
        if text is not None:
            self.assertIn(text, output)
        target = unwrap_marker(output)["targets"][0]
        rows = [row for row in target.get("comptime_checks", []) if row["id"] == "vendor.audit"]
        self.assertEqual([row["status"] for row in rows], [status], output)
        return target["diagnostics"]

    def test_standalone_subdirectory_checker(self) -> None:
        (self.root / "rules").mkdir()
        (self.root / "rules/rules.kova").write_text(RULE, encoding="utf-8", newline="\n")
        (self.root / "main.kova").write_text(MAIN, encoding="utf-8", newline="\n")
        self.check(self.root, "EXECUTED", "FINDING", code=1)

    def test_checker_arity(self) -> None:
        for name, rule in (
            ("zero", RULE.split("pub fn audit")[0] + "pub fn audit() -> void {}\n"),
            ("two", RULE.replace("ctx: AnalysisCtx", "ctx: AnalysisCtx, extra: bool")),
        ):
            with self.subTest(name=name):
                app, pin = self.workspace(name, rule=rule)
                for policy, code in (("required", 1), ("advisory", 0)):
                    self.configure(app, pin, policy=policy)
                    self.check(app, "NOT_CHECKED", "exactly one AnalysisCtx", code=code)

    def test_identity_and_explicit_opt_in(self) -> None:
        first, first_pin = self.workspace("identity-a")
        second, second_pin = self.workspace("identity-b")
        self.assertEqual(first_pin["package"], second_pin["package"])
        self.assertNotEqual(first_pin["instance"], second_pin["instance"])
        self.assertNotEqual(first_pin["digest"], second_pin["digest"])
        self.check(first, "NOT_CHECKED")

        # Passive annotations and ordinary transitive dependencies cannot grant.
        nested, nested_pin = self.workspace("transitive", transitive=True)
        self.check(nested, "NOT_CHECKED")
        self.configure(nested, nested_pin)
        self.check(nested, "EXECUTED", "finding-transitive", code=1)

        self.configure(first, first_pin)
        self.check(first, "EXECUTED", "finding-identity-a", code=1)
        self.configure(second, first_pin)
        text = self.cli(second, "check", "main.kova", error="identity mismatch")
        self.assertNotIn("finding-identity-b", text)
        self.configure(second, second_pin)
        self.check(second, "EXECUTED", "finding-identity-b", code=1)

    def test_policy_matrix_and_missing_rule(self) -> None:
        app, pin = self.workspace("policy")
        mod = app / "mod.kova"
        original_mod = mod.read_text(encoding="utf-8")
        mod.write_text('Mod { name: "consumer" }\n', encoding="utf-8", newline="\n")
        (app / "main.kova").write_text(NO_RULE_MAIN, encoding="utf-8", newline="\n")
        for policy, status, diagnostic in (
            ("required", "NOT_CHECKED", "missing rule artifact or locked package identity mismatch"),
            ("advisory", "NOT_CHECKED", "missing rule artifact or locked package identity mismatch"),
            ("disabled", "DISABLED", None),
        ):
            with self.subTest(policy=policy):
                self.configure(app, pin, policy=policy)
                diagnostics = self.check(app, status, diagnostic,
                                         code=1 if policy == "required" else 0)
                verdicts = [item["severity"] for item in diagnostics
                            if item["code"] == "E0298"]
                self.assertEqual(verdicts, [] if policy == "disabled" else
                                 (["warning"] if policy == "advisory" else ["error"]), diagnostics)
                self.cli(app, "verify", "--emit-only", "main.kova",
                         error=diagnostic if policy == "required" else None)

        # Advisory rule findings warn without failing check.
        mod.write_text(original_mod, encoding="utf-8", newline="\n")
        (app / "main.kova").write_text(MAIN, encoding="utf-8", newline="\n")
        self.configure(app, pin, policy="advisory")
        diagnostics = self.check(app, "EXECUTED", "finding-policy", code=0)
        self.assertTrue(any(item["severity"] == "warning" and "finding-policy" in item["message"]
                            for item in diagnostics), diagnostics)

        # Verification must reject both a required finding and a missing artifact.
        self.configure(app, pin, policy="required")
        self.cli(app, "verify", "--emit-only", "main.kova", error="finding-policy")
        mod.write_text('Mod { name: "consumer" }\n', encoding="utf-8", newline="\n")
        (app / "main.kova").write_text(NO_RULE_MAIN, encoding="utf-8", newline="\n")
        self.cli(app, "check", "main.kova", "--format=json", error="missing rule artifact")
        self.cli(app, "verify", "--emit-only", "main.kova", error="missing rule artifact")

    def test_tamper_fact_version_budget_and_isolation(self) -> None:
        app, pin = self.workspace("guards")
        self.configure(app, pin)
        self.check(app, "EXECUTED", "finding-guards", code=1)
        shutil.copytree(app / "rules", app / "mirror")
        manifest = app / "mod.kova"
        manifest.write_text(manifest.read_text(encoding="utf-8").replace("./rules", "./mirror"),
                            encoding="utf-8", newline="\n")
        self.cli(app, "check", "main.kova", error="no lockfile pin")
        (app / "kova.lock").unlink()
        self.cli(app, "fetch")
        entry = json.loads((app / "kova.lock").read_text(encoding="utf-8"))["packages"][0]
        self.assertNotEqual(pin["source"], entry["url"])
        self.assertEqual(pin["digest"], entry["hash"])
        self.check(app, "NOT_CHECKED", "identity mismatch", code=1)

        # Exact digests detect byte tampering on a cold start.
        fresh, fresh_pin = self.workspace("tamper")
        self.configure(fresh, fresh_pin)
        (fresh / "rules/rules.kova").write_text(
            RULE.replace("finding-tamper", "finding-tampered"), encoding="utf-8", newline="\n")
        self.cli(fresh, "check", "main.kova", error="does not match kova.lock")

        for key in ("fact_version", "facts", "rule_version"):
            with self.subTest(interface=key):
                rule = RULE.replace("on: [", f'{key}: "v2", on: [')
                project, project_pin = self.workspace("fact-" + key, rule=rule)
                self.configure(project, project_pin)
                self.check(project, "NOT_CHECKED", "incompatible checker", code=1)

        budget, budget_pin = self.workspace("budget")
        self.configure(budget, budget_pin, budget=1)
        self.check(budget, "BUDGET_EXHAUSTED", "BUDGET_EXHAUSTED", code=1)

        sandbox, sandbox_pin = self.workspace("sandbox", unsafe=True)
        self.configure(sandbox, sandbox_pin)
        self.check(sandbox, "SANDBOX_VIOLATION", "SANDBOX_VIOLATION", code=1)

        delegated, delegated_pin = self.workspace(
            "helper",
            helper=True,
            rule=RULE.replace("items.len() > 0", "items.len() >= decide()"),
        )
        self.configure(delegated, delegated_pin)
        self.check(delegated, "SANDBOX_VIOLATION", "unsupported imported checker helper", code=1)

    def test_ordinary_build_is_unchanged(self) -> None:
        app, pin = self.workspace("build")
        source = """package consumer
import rules
fn read_at(i: i64) -> i64 {
    let values = [1, 2]
    return values[i]
}
fn main() -> i64 { let _ = rules.marker(); return read_at(3) }
"""
        (app / "main.kova").write_text(source, encoding="utf-8", newline="\n")

        def build() -> tuple[bytes, int]:
            executable = app / ("program.exe" if sys.platform == "win32" else "program")
            self.cli(app, "build", "main.kova", "--emit-cbpir", "out.cbpir", "-o", executable.name)
            result = subprocess.run([str(executable)], cwd=app, capture_output=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"out of bounds", result.stderr)
            return (app / "out.cbpir").read_bytes(), result.returncode

        self.cli(app, "check", "main.kova")
        baseline = build()
        self.configure(app, pin)
        self.check(app, "EXECUTED", "finding-build", code=1)
        built = build()
        self.assertEqual(baseline, built, "ordinary build changed IR, types or dynamic guards")
        self.assertFalse((app / "check-receipt").exists())

    def test_offline_and_network_control(self) -> None:
        app, pin = self.workspace("offline")
        self.configure(app, pin)
        self.cli(app, "fetch", "--offline")
        self.check(app, "EXECUTED", "finding-offline", code=1)
        if sys.platform == "darwin":
            self.assertEqual(network_isolation(), "verified")
        else:
            self.skipTest("macOS sandbox network control unavailable")


if __name__ == "__main__":
    unittest.main()
