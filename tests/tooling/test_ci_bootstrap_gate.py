"""Check the full-bootstrap gate against the active CI workflows."""

import ast
import json
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]

try:
    import yaml
except ImportError:
    yaml = None


@unittest.skipUnless(yaml, "PyYAML is required to validate workflows")
class BootstrapGateTests(unittest.TestCase):
    def test_active_workflows_route_the_release_gate(self):
        ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        for job in ("macos-arm64-build", "windows-x64-tests"):
            steps = ci["jobs"][job]["steps"]
            step = next(s for s in steps if s.get("name") == "Test Stage-1, external std imports, and native libraries")
            self.assertIn("-LE release_bootstrap", step["run"])
        script = (ROOT / "scripts/run_ctest_shard.py").read_text()
        self.assertIn('"-LE", "release_bootstrap"', script)
        for workflow in ("_nightly-build.yml", "release.yml"):
            data = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
            gates = [step for job in data["jobs"].values() for step in job.get("steps", [])
                     if step.get("name") == "Full stage 2/3 bootstrap reproducibility"]
            self.assertEqual(len(gates), 3, workflow)
            for gate in gates:
                self.assertIn("-L release_bootstrap --no-tests=error", gate["run"])

    def test_memory_shards_cover_each_fixture_once(self):
        tree = ast.parse((ROOT / "tests/cli/test_compiler_and_lint_memory_budget.py").read_text())
        suite = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                     and node.name == "CompilerAndLintMemoryBudgetTests")
        expected = {node.name for node in suite.body if isinstance(node, ast.FunctionDef)
                    and node.name.startswith("test_")}
        cmake = (ROOT / "cmake/KovaTestRegistration.cmake").read_text()
        section = cmake.split("# Each RSS fixture has its own compiler invocation budget.", 1)[1]
        section = section.split("set_tests_properties(kova_progressive_lint_phase2_cfg", 1)[0]
        listed = re.findall(r"\$\{_keel_memory_test_class\}\.(test_\w+)", section)
        cases, = re.findall(r"foreach\(_keel_memory_case IN ITEMS ([^)]+)\)", section)
        listed.extend("test_" + name for name in cases.split())
        self.assertEqual(len(listed), len(set(listed)))
        self.assertEqual(set(listed), expected)

    def test_release_bootstrap_tests_are_active_in_zerokir_ctests(self):
        reg = (ROOT / "cmake/KovaTestRegistration.cmake").read_text()
        suites = (ROOT / "cmake/KovaTestSuites.cmake").read_text()
        active_block = suites.split("set(_kova_zerokir_active_ctests", 1)[1].split(")", 1)[0]
        active = set(active_block.split())
        labeled = set(re.findall(
            r"set_tests_properties\(\s*(\S+)\s+PROPERTIES[^)]*LABELS[^)]*release_bootstrap",
            reg,
        ))
        self.assertTrue(labeled, "expected at least one release_bootstrap-labeled CTest")
        self.assertTrue(
            labeled.issubset(active),
            f"release_bootstrap CTests missing from _kova_zerokir_active_ctests: {sorted(labeled - active)}",
        )

    def test_cost_balanced_shard_excludes_release_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "CTestTestfile.cmake").write_text(
                'add_test(fast "ctest" --version)\n'
                'add_test(heavy "ctest" --version)\n'
                'set_tests_properties(heavy PROPERTIES LABELS release_bootstrap)\n')
            result = json.loads(subprocess.check_output(
                ["ctest", "--test-dir", str(root), "-LE", "release_bootstrap", "--show-only=json-v1"], text=True))
            self.assertEqual([t["name"] for t in result["tests"]], ["fast"])


class VerifyBootstrapScriptParityTests(unittest.TestCase):
    def test_verify_bootstrap_ps1_matches_sh_cgu_member_check(self):
        sh_text = (ROOT / "scripts/verify_bootstrap.sh").read_text(encoding="utf-8")
        ps1_text = (ROOT / "scripts/verify_bootstrap.ps1").read_text(encoding="utf-8")

        self.assertIn("if members != max(1, total):", sh_text)
        self.assertIn("if ($members -ne [Math]::Max(1, $total)) {", ps1_text)
        self.assertNotIn("-gt 64", ps1_text)
        self.assertNotIn("-ne [int]$cguCount", ps1_text)

    def test_verify_bootstrap_ps1_parses_and_validates_multipackage_cgus(self):
        pwsh = shutil.which("pwsh")
        if not pwsh:
            self.skipTest("pwsh not installed")
        script = ROOT / "scripts/verify_bootstrap.ps1"
        harness = r"""
$ErrorActionPreference = 'Stop'
$scriptPath = $args[0]
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($scriptPath, [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) {
    throw "Parse errors in $scriptPath`: $($errors | Out-String)"
}
$fnAst = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Build-Stage' }, $true)
if (-not $fnAst) {
    throw 'Build-Stage function not found'
}
Invoke-Expression $fnAst.Extent.Text

$compilerSource = 'compiler/kova_s1.kova'
$linkOutput = 'kova.exe'
$linkArchive = 'stage3.lib'
$optFlag = '--release'
$archiver = 'fake-lib'
$archiveListArgs = @('/nologo', '/list', $linkArchive)
$cguCount = '4'

function Invoke-CheckedNative {
    param([string] $Executable, [string[]] $ArgumentList)
    if ($Executable -eq $archiver) {
        return $script:mockMembers
    }
    return @($script:mockReport)
}

# Multi-package build: cgu_total > requested cguCount and > 64 must pass.
$script:mockReport = '{"cgu_total":72,"cgu_hits":0}'
$script:mockMembers = 1..72 | ForEach-Object { "cgu_$_.obj" }
Build-Stage 'fake-kova' 'stage2.cbpir'

# Single-object build: cgu_total=0 expects 1 member.
$script:mockReport = '{"cgu_total":0,"cgu_hits":0}'
$script:mockMembers = @('single.obj')
Build-Stage 'fake-kova' 'stage2.cbpir'

# Mismatch between members and max(1, cgu_total) must throw.
$script:mockReport = '{"cgu_total":20,"cgu_hits":0}'
$script:mockMembers = 1..19 | ForEach-Object { "cgu_$_.obj" }
$threw = $false
try {
    Build-Stage 'fake-kova' 'stage2.cbpir'
} catch {
    if ($_.Exception.Message -ne 'Requested 4 CGUs, emitted 19 archive members (cgu_total=20).') {
        throw "Unexpected error message: $($_.Exception.Message)"
    }
    $threw = $true
}
if (-not $threw) {
    throw 'Expected Build-Stage to throw on archive member mismatch'
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            harness_path = Path(tmp) / "test_build_stage.ps1"
            harness_path.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                [pwsh, "-NoProfile", "-File", str(harness_path), str(script)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")


if __name__ == "__main__":
    unittest.main()
