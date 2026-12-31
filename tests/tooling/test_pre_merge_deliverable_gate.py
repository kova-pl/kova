"""Regression tests for the committed-range deliverable gate."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from scripts import pre_merge_deliverable_gate as gate


SCRIPT = Path(gate.__file__).resolve()
ROOT = SCRIPT.parents[1]
PIN = """\
    steps:
      - &read-pin
        id: pinned
        run: |
          lock = json.loads(Path("bootstrap.lock").read_text())
          print("version=" + lock["stage0_version"]) >> "$GITHUB_OUTPUT"
      - &install
        uses: kova-pl/setup-kova@main
        with:
          version: ${{ steps.pinned.outputs.version }}
"""


class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Gate Test")
        self.git("config", "user.email", "gate@example.invalid")
        self.put("existing.cc", f"// {gate.LOCAL_STRINGS[0]}\n")
        self.base = self.commit()
        self.git("update-ref", "refs/remotes/origin/dev/0.4.6", self.base)

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True)
        return result.stdout.strip()

    def put(self, path: str, contents: str) -> None:
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(contents, encoding="utf-8")

    def commit(self) -> str:
        self.git("add", ".")
        self.git("-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def run_gate(self, *args: str) -> tuple[int, dict]:
        result = subprocess.run([sys.executable, str(SCRIPT), "--json", *args], cwd=self.root,
                                capture_output=True, text=True)
        self.assertEqual(result.stderr, "")
        return result.returncode, json.loads(result.stdout)

    def test_hygiene_checks_committed_additions_only(self) -> None:
        self.put("existing.cc", f"// {gate.LOCAL_STRINGS[0]}\n// edited\n")
        self.put("new.cpp", "int x;\n")
        self.put("new.cxx", "int y;\n")
        self.put("a C++ file.cc", "int z;\n")
        self.put("README.md", "\n".join(gate.LOCAL_STRINGS) + " \n")
        head = self.commit()
        self.put("README.md", "dirty worktree now looks clean\n")
        code, report = self.run_gate("--base", self.base, "--head", head)
        self.assertEqual(code, 1)
        self.assertFalse(report["passed"])
        self.assertEqual(report["checks_run"], ["hygiene"])
        for index, literal in enumerate(gate.LOCAL_STRINGS, 1):
            self.assertIn(f"hygiene: README.md:{index} adds {literal!r}", report["failures"])
        self.assertEqual(sum("Strict De-C++" in failure for failure in report["failures"]), 3)
        self.assertTrue(any("trailing whitespace" in failure for failure in report["failures"]))
        self.assertFalse(any("existing.cc" in failure for failure in report["failures"]))

    def test_default_refs_and_clean_diff(self) -> None:
        self.put("existing.cc", "// edited\n")
        self.commit()
        self.assertEqual(self.run_gate(), (
            0, {"passed": True, "checks_run": ["hygiene"], "failures": [], "warnings": []},
        ))

    def test_advanced_base_does_not_trigger_upstream_gates_or_hygiene(self) -> None:
        self.put("existing.cc", f"// {gate.LOCAL_STRINGS[0]} \n")
        common = self.commit()

        self.put("CMakeLists.txt", "# upstream build change\n")
        self.put("bootstrap/上游.txt", "upstream bootstrap change\n")
        # A two-dot diff would reintroduce this deleted upstream file, including
        # its pre-existing C++ path, forbidden string, and trailing whitespace.
        (self.root / "existing.cc").unlink()
        upstream = self.commit()
        self.git("update-ref", "refs/remotes/origin/dev/0.4.6", upstream)

        self.git("checkout", "--detach", common)
        self.put("README.md", "Documentation change\n")
        self.put("scripts/check.py", 'print("tooling change")\n')
        head = self.commit()
        self.assertEqual(self.git("merge-base", upstream, head), common)
        self.assertEqual(self.run_gate("--base", "origin/dev/0.4.6", "--head", head), (
            0, {"passed": True, "checks_run": ["hygiene"], "failures": [], "warnings": []},
        ))

        self.put("README.md", "Documentation change \n")
        head = self.commit()
        self.assertEqual(self.run_gate("--base", "origin/dev/0.4.6", "--head", head), (
            1, {"passed": False, "checks_run": ["hygiene"], "failures": [
                "hygiene: git diff --check: README.md:1: trailing whitespace.",
                "hygiene: git diff --check: +Documentation change ",
            ], "warnings": []},
        ))

    def test_dry_run_selects_checks_without_running_them(self) -> None:
        self.put("runtime/native/rt_wasm_core.c", "void w(void) {}\n")
        self.put("runtime/abi/example.h", "#define A 1\n")
        self.put("scripts/gen.py", 'dest = root / "mod.kova"\ndest.write_text("{name: 1}")\n')
        self.put("something.cc", "int x; \n")
        self.commit()
        code, report = self.run_gate("--dry-run")
        self.assertEqual(code, 0)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["checks_run"], [
            "hygiene", "wasm_l0", "cold_seed_bootstrap", "migration_workflow_lock",
        ])
        self.assertEqual(report["failures"], [])

    def test_missing_wasm_artifacts_fail_with_build_instructions(self) -> None:
        self.put("runtime/obs/recorder.c", "void w(void) {}\n")
        self.commit()
        with patch.dict("os.environ", {"KOVA_GATE_BUILD_DIR": str(self.root / "missing")}):
            code, report = self.run_gate()
        self.assertEqual(code, 1)
        self.assertEqual(report["checks_run"], ["hygiene", "wasm_l0"])
        self.assertIn("--target kova kova_rt_wasm", report["failures"][0])

    def test_invalid_template_source_does_not_skip_hygiene(self) -> None:
        self.put("bootstrap.lock", '{"stage0_version": "v0.4.5"}\n')
        self.put("scripts/gen.py", 'write(root / "mod.kova",\n')
        self.put("new.cc", "int x;\n")
        self.commit()
        status, report = self.run_gate()
        self.assertEqual(status, 1)
        self.assertEqual(report["checks_run"], ["hygiene", "migration_workflow_lock"])
        self.assertTrue(any("cannot inspect generator" in failure for failure in report["failures"]))
        self.assertTrue(any("Strict De-C++" in failure for failure in report["failures"]))

    def test_cold_seed_parity_and_stage1_cache_invalidation(self) -> None:
        for path in ("bootstrap.lock", "scripts/ci_cache_helper.py", "scripts/bootstrap_lock.py",
                     "scripts/check_cpp_loc_guard.py", gate.PREPARATION,
                     gate.WAIT_EXPORTS + ".kova", gate.SEED_STUBS):
            self.put(path, (ROOT / path).read_text(encoding="utf-8"))
        path = self.root / gate.SEED_STUBS
        code = path.read_text(encoding="utf-8")
        # Use a known missing symbol regardless of whether the live repo fixes
        # the historical seed stubs later.
        code = re.sub(r"\nint32_t keel_wait_core_wake\([^)]*\)\s*\{[^}]*\}\n", "\n", code)
        code = re.sub(r"(?m)^SEED_WAIT_STUB\(int32_t, keel_wait_core_wake, [^\n]+\n", "", code)
        self.put(gate.SEED_STUBS, code)
        self.commit()
        status, report = self.run_gate()
        self.assertEqual(status, 1)
        self.assertEqual(report["failures"], [
            "cold_seed_bootstrap: missing seed stubs: keel_wait_core_wake",
        ])

        self.put(gate.SEED_STUBS, code + "\nint32_t keel_wait_core_wake(keel_wait_slot_core_t* slot, "
                 "uint64_t gen, uint64_t token, uint64_t op) { seed_wait_unavailable(); }\n")
        self.commit()
        self.assertEqual(self.run_gate()[0], 0)

        path = "scripts/ci_cache_helper.py"
        helper = (ROOT / path).read_text(encoding="utf-8")
        self.put(path, helper.replace(gate.PREPARATION, "cmake/untracked.py"))
        self.commit()
        status, report = self.run_gate()
        self.assertEqual(status, 1)
        self.assertIn("stage1_objects_action_key, stage1_exe_action_key", report["failures"][0])

    def test_migration_lock_and_mod_templates(self) -> None:
        self.put("bootstrap.lock", '{"stage0_version": "v0.4.5"}\n')
        self.put(".github/workflows/ci.yml", "jobs:\n  build:\n" + PIN)
        self.put("scripts/gen.py", textwrap.dedent('''\
            target = root / "mod.kova"
            body = f"Mod {{name: {name}}}"
            target.write_text(body)
            '''))
        self.commit()
        status, report = self.run_gate()
        self.assertEqual((status, report["checks_run"]), (0, ["hygiene", "migration_workflow_lock"]))

        self.put(".github/workflows/ci.yml", "jobs:\n  build:\n" +
                 PIN.replace("${{ steps.pinned.outputs.version }}", "'0.4.3'"))
        self.put("scripts/gen.py", textwrap.dedent('''\
            target = root / "mod.kova"
            body = """
            {name: "old"}
            """
            target.write_text(body)
            '''))
        self.put("tests/fixtures/good/mod.kova.in", 'Mod {name: "good"}\n')
        self.put("tests/fixtures/legacy/mod.kova", '{name: "legacy"}\n')
        self.commit()
        status, report = self.run_gate()
        self.assertEqual(status, 1)
        self.assertEqual(len(report["failures"]), 3)
        self.assertIn("version: 0.4.3", report["failures"][0])
        self.assertIn("scripts/gen.py:2: generated mod.kova must start with Mod {", report["failures"][1])
        self.assertIn("tests/fixtures/legacy/mod.kova:1: generated mod.kova must start with Mod {",
                      report["failures"][2])

    def test_workflow_step_anchors_require_a_pin_in_each_job(self) -> None:
        workflow = "jobs:\n  build:\n" + PIN + "  reuse:\n    steps:\n      - *read-pin\n      - *install\n"
        self.assertEqual([gate.workflow_errors(steps) for steps in gate.workflow_jobs(workflow)], [[], []])
        workflow = workflow.replace("      - *read-pin\n", "")
        self.assertTrue(gate.workflow_errors(gate.workflow_jobs(workflow)[1]))

    def test_shell_heredoc_template(self) -> None:
        source = 'cat <<\'MOD\' > "$project/mod.kova"\n{name: "old"}\nMOD\n'
        self.assertEqual(gate.generated_templates("scripts/gen.sh", source), [
            gate.Template("scripts/gen.sh", 1, "mod.kova", '{name: "old"}\n'),
        ])


class WasmTests(unittest.TestCase):
    def test_real_runner_contract_and_gzip_thresholds(self) -> None:
        revisions = gate.RevisionRange(ROOT, "base", "head")
        compiler = ROOT / "build" / "kova"
        for size, warns, fails in ((7800, False, False), (7801, True, False),
                                   (8192, True, False), (8193, False, True)):
            with self.subTest(size=size):
                output = ("    ok 1 - layered SHA-512, zeroize, and AES-GCM\n"
                          f"# L0 raw/gzip bytes: runtime 9000/5000, std_core 5000/3000, total 14000/{size}")
                verdict = gate.Verdict()
                with (patch.object(gate, "wasm_inputs", return_value=(compiler, compiler.parent)),
                      patch.object(gate.shutil, "which", return_value="node"),
                      patch.object(revisions, "extract"),
                      patch.object(gate, "run_logged", return_value=(0, output)) as run):
                    gate.check_wasm(revisions, verdict)
                command = run.call_args.args[0]
                self.assertEqual(command[1], "--test-reporter=tap")
                self.assertEqual(command[3:], ["layered-1", str(compiler)])
                self.assertEqual(bool(verdict.warnings), warns)
                self.assertEqual(bool(verdict.failures), fails)

    def test_wasm_cannot_pass_when_crypto_scenario_is_skipped(self) -> None:
        revisions = gate.RevisionRange(ROOT, "base", "head")
        output = "ok 1 - layered-1\n# L0 raw/gzip bytes: total 9000/7000"
        with (patch.object(gate, "wasm_inputs", return_value=(ROOT / "build/kova", ROOT / "build")),
              patch.object(gate.shutil, "which", return_value="node"),
              patch.object(revisions, "extract"),
              patch.object(gate, "run_logged", return_value=(0, output))):
            with self.assertRaisesRegex(gate.GateError, "passing crypto export test"):
                gate.check_wasm(revisions, gate.Verdict())


if __name__ == "__main__":
    unittest.main()
