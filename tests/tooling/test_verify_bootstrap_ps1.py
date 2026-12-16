"""Guard Windows bootstrap staging even on hosts without PowerShell."""

import shutil
import subprocess
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "verify_bootstrap.ps1"
PWSH = shutil.which("pwsh")


class VerifyBootstrapPowerShellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script = SCRIPT.read_text(encoding="utf-8").replace("\\", "/")

    def test_both_builds_share_one_staged_distribution(self):
        steps = [
            "Assert-Hello $stage1 $hello",
            "$sources = Join-Path $workDir 'sources'",
            "$stagedCompiler = Join-Path $sources 'bin/kova.exe'",
            "$stagedSource = Join-Path $sources 'compiler/kova_s1.kova'",
            "$pythonArgs = @('-B', (Join-Path $rootDir 'tests/stage_stage1_test_harness.py')",
            "'--stage1-compiler', $stage1, '--keep-main', $sources",
            "Invoke-CheckedNative $launcher ($prefix + $pythonArgs)",
            "Build-Stage $kir2",
            'Copy-Item -LiteralPath $stage2 -Destination "$stagedCompiler.next"',
            'Move-Item -LiteralPath "$stagedCompiler.next" -Destination $stagedCompiler -Force',
            "Build-Stage $kir3",
            "Assert-Hello $stage3 $hello",
        ]
        remaining = self.script
        for step in steps:
            _, found, remaining = remaining.partition(step)
            self.assertTrue(found, f"Missing or out of order: {step}")
        self.assertNotIn("Join-Path $rootDir 'compiler/kova_s1.kova'", self.script)

    def test_public_and_staged_environments(self):
        for setting in (
            "KEEL_SOURCE_ROOT = $rootDir",
            "KEEL_INSTALLED_ROOT = $null",
            "KOVA_STD_DIR = Join-Path $rootDir 'std'",
            "KEEL_STD_DIR = Join-Path $rootDir 'std'",
            "KEEL_BACKEND_RSP = Join-Path $BuildDir 'keel_backend_libs.rsp'",
            "KEEL_KEEP_SELF_LINK_ARCHIVE = '1'",
            "KEEL_CGU_CACHE = '0'",
            "KEEL_FRONTEND_CACHE = '0'",
            "$rtLib = Join-Path $BuildDir 'keel_rt.lib'",
            "$rtLib = Join-Path $BuildDir 'libkeel_rt.a'",
        ):
            self.assertIn(setting, self.script)

        build = self.script.split("function Build-Stage {", 1)[1].split("\n}", 1)[0]
        setup, cleanup = build.split("finally", 1)
        self.assertIn("Push-Location -LiteralPath $rootDir", setup)
        self.assertIn("$env:KEEL_INSTALLED_ROOT = $sources", setup)
        self.assertIn("$env:KOVA_STD_DIR = Join-Path $sources 'std'", setup)
        self.assertIn("$env:KEEL_STD_DIR = $env:KOVA_STD_DIR", setup)
        self.assertIn("$env:KEEL_RT_LIB = $rtLib", setup)
        self.assertIn("Invoke-CheckedNative $stagedCompiler @('build', $stagedSource", setup)
        for name in ("KEEL_INSTALLED_ROOT", "KOVA_STD_DIR", "KEEL_STD_DIR"):
            self.assertIn(f"$env:{name} = $settings.{name}", cleanup)
        self.assertIn("$env:KEEL_RT_LIB = $priorRtLib", cleanup)
        self.assertIn("Pop-Location", cleanup)

    def test_single_object_coff_allows_explicit_cgu_count(self):
        build = self.script.split("function Build-Stage {", 1)[1].split("\n}", 1)[0]
        self.assertIn(
            "if ($members -ne [Math]::Max(1, $total) -or $members -lt 1 -or $members -gt 64 -or "
            "($total -gt 0 -and $cguCount -cne 'auto' -and $members -ne [int]$cguCount))",
            " ".join(build.split()),
        )

    @unittest.skipUnless(PWSH, "pwsh is unavailable")
    def test_powershell_syntax(self):
        result = subprocess.run(
            [PWSH, "-NoProfile", "-Command", """
                $errors = $null
                $null = [System.Management.Automation.Language.Parser]::ParseFile(
                    (Resolve-Path './verify_bootstrap.ps1'), [ref]$null, [ref]$errors)
                if ($errors) { $errors; exit 1 }
            """],
            cwd=SCRIPT.parent,
            capture_output=True,
            text=True,
            timeout=240,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
