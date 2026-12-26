"""KOV-1938 deterministic coverage for the optional herd7 AArch64 runner."""

import copy
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
import unittest.mock


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASELINE = ROOT / "tools/baselines/herd7-aarch64"
RUNNER = runpy.run_path(str(BASELINE / "run.py"))
SHIM = HERE / "herd7_shim.py"
MANIFEST = json.loads((BASELINE / "manifest-v1.json").read_text(encoding="utf-8"))
STATUS_KEYS = {"ok", "missing_tool", "bad_model", "timeout", "parse_error"}


def write_shim(directory: Path) -> Path:
    if sys.platform == "win32":
        shim = directory / "herd7.cmd"
        shim.write_text(
            f'@echo off\n"{sys.executable}" "{SHIM}" %*\n', encoding="utf-8")
    else:
        shim = directory / "herd7"
        shim.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{SHIM}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
    return shim


def write_model(root: Path, manifest: dict = MANIFEST) -> None:
    for record in manifest["model"]["files"]:
        target = root / record["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(model_text(record).encode("utf-8"))


def model_text(record: dict) -> str:
    includes = "".join(f'include "{include}"\n' for include in record["includes"])
    body = f"(* KOV-1938 test fixture: {record['path']} *)\n{includes}"
    padding = record["bytes"] - len(body.encode("utf-8"))
    if padding < 0:
        raise ValueError(f"fixture template exceeds pinned size: {record['path']}")
    if padding:
        body = body + " " * (padding - 1) + "\n" if padding else body
    return body


def entry_text(record: dict) -> str:
    name = record["path"]
    body = f"(* KOV-1938 test fixture: {name} *)\n"
    body += "".join(f'include "{include}"\n' for include in record["includes"])
    return body


def write_litmus(directory: Path, expected: str = "forbidden") -> Path:
    statement = "exists (1:X0=1)" if expected == "forbidden" else "forall (1:X0=1)"
    path = directory / "SB.litmus"
    path.write_text("\n".join([
        "AArch64 SB",
        "{",
        "int x=0; int y=0;",
        "0:X0=x; 0:X1=y;",
        "1:X0=y; 1:X1=x;",
        "}",
        " P0          | P1          ;",
        " MOV W2,#1   | MOV W2,#1   ;",
        " STR W2,[X0] | STR W2,[X0] ;",
        " LDR W3,[X1] | LDR W3,[X1] ;",
        statement,
        "",
    ]), encoding="utf-8")
    return path


def fixture_manifest(root: Path) -> dict:
    model = root / "model"
    files = []
    for record in MANIFEST["model"]["files"]:
        source = model / record["path"]
        files.append({**record, "bytes": source.stat().st_size,
                      "sha256": hashlib.sha256(source.read_bytes()).hexdigest()})
    altered = {**MANIFEST, "model": {**MANIFEST["model"], "files": files}}
    path = root / "fixture-manifest.json"
    path.write_text(json.dumps(altered), encoding="utf-8")
    return RUNNER["load_manifest"](path)


class RunnerCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kov1938-test-")
        self.root = Path(self.temp.name)
        self.model = self.root / "model"
        self.model.mkdir()
        write_model(self.model)
        self.litmus = write_litmus(self.root)
        self.capture = self.root / "capture.json"
        self.shim = write_shim(self.root)
        self.fixture_manifest = fixture_manifest(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def run_case(self, mode="ok", *, herd7=None, model=None, litmus=None,
                 expect="forbidden", sleep=5, manifest=None, version=None):
        environment = os.environ.copy()
        environment.update({
            "HERD7_SHIM_MODE": mode,
            "HERD7_SHIM_ARGV": str(self.root / "argv.json"),
            "HERD7_SHIM_SLEEP": str(sleep),
        })
        if version is not None:
            environment["HERD7_SHIM_VERSION"] = version
        with unittest.mock.patch.dict(os.environ, environment):
            report, errors = RUNNER["classify"](
                str(herd7 or self.shim), (manifest or self.fixture_manifest)["model"],
                model or self.model, manifest or self.fixture_manifest, litmus or self.litmus,
                expect, self.capture)
        return report, errors


class Herd7EnvironmentLockTests(RunnerCase):
    def test_manifest_schema_and_include_closure(self):
        manifest = RUNNER["load_manifest"](BASELINE / "manifest-v1.json")
        files = {record["path"]: record for record in manifest["model"]["files"]}
        self.assertEqual(len(files), 14)
        self.assertEqual(files["aarch64.cat"]["role"], "entry")
        self.assertEqual(files["aarch64.cat"]["sha256"],
                         "c5040e8b7de20a68d9e0ee67e950013d85c1747fd63983faf9ce830651cfef1b")
        for record in files.values():
            self.assertEqual(record["version"], "7.59")
            for include in record["includes"]:
                self.assertIn(include, files)
        self.assertEqual(manifest["base_commit"],
                         "cb700b51991ddd4e9539717f11bea70e86f6081d")
        self.assertEqual(manifest["tool"]["version"], "7.59")
        self.assertIn(manifest["source"]["commit"], manifest["tool"]["expected_version_line"])
        self.assertEqual(manifest["source"]["archive_sha256"],
                         "b66037448dbab4e63499e63ca73db0e7697b6aebd9bd1077174d887daa148626")
        self.assertFalse(manifest["raw_output"]["hardware_verified"])

    def test_manifest_rejects_unlocked_include_and_unknown_fields(self):
        altered = copy.deepcopy(MANIFEST)
        altered["model"]["files"][0]["includes"].append("not-locked.cat")
        with self.assertRaisesRegex(RUNNER["ManifestError"], "unlocked"):
            self.validate(altered)
        escaped = copy.deepcopy(MANIFEST)
        escaped["model"]["files"][0]["path"] = "../aarch64.cat"
        with self.assertRaisesRegex(RUNNER["ManifestError"], "inside its root"):
            self.validate(escaped)
        cyclic = copy.deepcopy(MANIFEST)
        cyclic["model"]["files"][0]["includes"].append("aarch64.cat")
        with self.assertRaisesRegex(RUNNER["ManifestError"], "cycle"):
            self.validate(cyclic)

    def validate(self, document):
        path = self.root / "manifest.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return RUNNER["load_manifest"](path)

    def test_all_five_statuses_are_distinct(self):
        self.assertEqual(STATUS_KEYS, set(RUNNER["EXIT_CODES"]) & STATUS_KEYS)
        self.assertEqual(len(STATUS_KEYS), 5)
        self.assertEqual(set(RUNNER["STATUSES"]), STATUS_KEYS)

    def test_ok_reports_model_only_evidence(self):
        report, errors = self.run_case()
        self.assertEqual(report["status"], "ok", errors)
        self.assertEqual(report["outcome"]["herd_outcome"], "Never")
        self.assertEqual(report["outcome"]["state_count"], 3)
        self.assertEqual((report["outcome"]["observation_positive"],
                          report["outcome"]["observation_negative"]), (0, 3))
        self.assertEqual((report["outcome"]["witness_positive"],
                          report["outcome"]["witness_negative"]), (0, 3))
        self.assertEqual(report["evidence"], {"kind": "model", "hardware_verified": False})
        self.assertEqual(report["model"]["digest_status"], "verified")
        self.assertEqual(report["litmus"]["test"], "SB")
        self.assertTrue(all(record["kind"] == "model" for record in report["raw"]["records"]))
        self.assertEqual(self.capture.exists(), True)

    def test_allowed_expectation(self):
        report, errors = self.run_case(mode="allowed", expect="allowed")
        self.assertEqual(report["status"], "ok", errors)
        self.assertEqual(report["outcome"]["herd_outcome"], "Sometimes")
        self.assertEqual(report["outcome"]["observation_positive"], 1)
        self.assertEqual(report["litmus"]["expected"], "allowed")

    def test_missing_tool_is_graceful_and_never_runs(self):
        report, errors = self.run_case(herd7=self.root / "absent-herd7")
        self.assertEqual(report["status"], "missing_tool")
        self.assertEqual(report["invocation"]["argv"], [])
        self.assertEqual(report["raw"]["records"], [])
        self.assertEqual(report["model"]["digest_status"], "verified")
        self.assertEqual(len(report["model"]["files"]), len(MANIFEST["model"]["files"]))
        self.assertEqual(report["diagnostics"], ["herd7 executable not found"])

    def test_bad_digest_is_bad_model(self):
        (self.model / "aarch64util.cat").write_text("tampered\n", encoding="utf-8")
        report, errors = self.run_case()
        self.assertEqual(report["status"], "bad_model")
        self.assertIn("aarch64util.cat", " ".join(errors))
        self.assertEqual(report["model"]["digest_status"], "mismatch")

    def test_missing_include_is_bad_model(self):
        (self.model / "aarch64loc.cat").unlink()
        report, errors = self.run_case()
        self.assertEqual(report["status"], "bad_model")
        self.assertTrue(any("aarch64loc.cat" in error for error in errors))

    def test_unlocked_actual_include_is_bad_model(self):
        manifest = dict(self.fixture_manifest)
        manifest["model"] = dict(manifest["model"])
        manifest["model"]["files"] = [dict(record) for record in manifest["model"]["files"]]
        entry = next(record for record in manifest["model"]["files"]
                     if record["path"] == "aarch64.cat")
        data = entry_text({**entry, "includes": [
            *entry["includes"], "surprise.cat"]})
        (self.model / "aarch64.cat").write_bytes(data.encode("utf-8"))
        entry["bytes"] = len(data.encode("utf-8"))
        entry["sha256"] = hashlib.sha256(data.encode("utf-8")).hexdigest()
        (self.model / "surprise.cat").write_text("(* unexpected *)\n", encoding="utf-8")
        report, errors = self.run_case(model=self.model, manifest=manifest)
        self.assertEqual(report["status"], "bad_model")
        self.assertIn("surprise.cat", " ".join(errors))

    def test_model_root_must_be_explicit_when_not_beside_herd7(self):
        report, errors = self.run_case(model=self.root / "missing-model")
        self.assertEqual(report["status"], "bad_model")
        self.assertEqual(report["model"]["digest_status"], "mismatch")

    def test_version_mismatch_is_missing_tool(self):
        report, errors = self.run_case(
            version="7.58, Rev: deadbeef")
        self.assertEqual(report["status"], "missing_tool")
        self.assertEqual(report["tool"]["version_line"], "7.58, Rev: deadbeef")
        self.assertIn("does not match", " ".join(errors))

    def test_exported_tarball_version_is_accepted(self):
        report, errors = self.run_case(version="7.59, Rev: exported")
        self.assertEqual(report["status"], "ok", errors)
        self.assertEqual(report["tool"]["version_line"], "7.59, Rev: exported")

    def test_timeout_is_bounded(self):
        modified = {**MANIFEST, "budget": {**MANIFEST["budget"], "wall_timeout_seconds": 0.1}}
        modified_manifest = {**self.fixture_manifest, "budget": modified["budget"]}
        report, errors = self.run_case(mode="timeout", sleep=2, manifest=modified_manifest)
        self.assertEqual(report["status"], "timeout")
        self.assertEqual(report["budget"]["exceeded"], "wall_timeout")
        self.assertIn("wall-clock", " ".join(errors))

    def test_garbage_output_is_parse_error(self):
        report, errors = self.run_case(mode="garbage")
        self.assertEqual(report["status"], "parse_error")
        self.assertIn("Observation", " ".join(errors))

    def test_incomplete_output_is_parse_error(self):
        report, errors = self.run_case(mode="partial")
        self.assertEqual(report["status"], "parse_error")
        self.assertIn("witness", " ".join(errors).lower())

    def test_nonzero_exit_is_parse_error(self):
        report, errors = self.run_case(mode="nonzero")
        self.assertEqual(report["status"], "parse_error")
        self.assertIn("exited 1", " ".join(errors))

    def test_memory_budget_failure_is_timeout(self):
        report, errors = self.run_case(mode="memory_error")
        self.assertEqual(report["status"], "timeout")
        self.assertEqual(report["budget"]["exceeded"], "memory")
        self.assertIn("memory", " ".join(errors))

    def test_forbidden_outcome_must_be_absent(self):
        report, errors = self.run_case(mode="allowed", expect="forbidden")
        self.assertEqual(report["status"], "parse_error")

    def test_negated_exists_witness_swapping_is_accepted(self):
        report, errors = self.run_case(mode="forbid_negated")
        self.assertEqual(report["status"], "ok", errors)
        self.assertEqual(report["outcome"]["herd_outcome"], "Never")
        self.assertEqual(report["outcome"]["observation_positive"], 0)
        self.assertEqual(report["outcome"]["witness_positive"], 3)

    def test_invocation_captures_argv(self):
        report, errors = self.run_case()
        self.assertEqual(report["status"], "ok", errors)
        argv = json.loads((self.root / "argv.json").read_text())
        self.assertEqual(argv[0], "-cat")
        self.assertEqual(Path(argv[1]), self.model / "aarch64.cat")
        self.assertIn("-o", argv)

    def test_static_litmus_fixture_is_pinned_negative_case(self):
        fixture = HERE / "MP-dmb-sy.litmus"
        text = fixture.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("AArch64 MP+dmb.sy\n"))
        self.assertIn("exists (1:X0=1 /\\ 1:X2=0)", text)
        report, errors = self.run_case(litmus=fixture, mode="ok")
        self.assertEqual(report["status"], "ok", errors)

    def test_no_network_or_download_in_runner(self):
        source = (BASELINE / "run.py").read_text(encoding="utf-8")
        for forbidden in ("urllib.request", "requests", "http.client", "wget", "curl"):
            self.assertNotIn(forbidden, source)

    def test_cli_report_schema_shape(self):
        result = subprocess.run(
            [sys.executable, "-B", str(BASELINE / "run.py"),
             "--manifest", str(BASELINE / "manifest-v1.json"),
             "--herd7", str(self.root / "absent-herd7"),
             "--libdir", str(self.model), "--litmus", str(self.litmus),
             "--json", "--capture", str(self.root / "missing.json")],
            text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, RUNNER["EXIT_CODES"]["missing_tool"], result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "missing_tool")
        self.assertEqual(set(report), {
            "schema", "status", "run_id", "source_revision", "tool", "model",
            "budget", "invocation", "litmus", "outcome", "raw", "evidence",
            "diagnostics"})
        self.assertTrue((self.root / "missing.json").is_file())

    def test_cli_ok_with_fixture_manifest(self):
        environment = os.environ.copy()
        environment.update({
            "HERD7_SHIM_MODE": "ok",
            "HERD7_SHIM_ARGV": str(self.root / "cli-argv.json"),
        })
        result = subprocess.run(
            [sys.executable, "-B", str(BASELINE / "run.py"),
             "--manifest", str(self.root / "fixture-manifest.json"),
             "--herd7", str(self.shim), "--libdir", str(self.model),
             "--litmus", str(HERE / "MP-dmb-sy.litmus"),
             "--expect", "forbidden", "--json",
             "--capture", str(self.root / "ok.json")],
            text=True, capture_output=True, check=False, env=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["outcome"]["herd_outcome"], "Never")
        self.assertEqual(report["evidence"], {"kind": "model", "hardware_verified": False})
        self.assertTrue((self.root / "ok.json").is_file())


class ProcessLimitTests(unittest.TestCase):
    class FakeResource:
        RLIM_INFINITY = 10**9
        RLIMIT_CPU = 0
        RLIMIT_AS = 1

        def __init__(self, hard, *, setrlimit_error=None, failing=None):
            self.hard = hard
            self.setrlimit_error = setrlimit_error
            self.failing = failing
            self.calls = []

        def getrlimit(self, res):
            return (-1, self.hard)

        def setrlimit(self, res, limits):
            if self.setrlimit_error is not None:
                if self.failing is None or res == self.failing:
                    raise self.setrlimit_error
            self.calls.append((res, limits))

    BUDGET = {"timeout_seconds": 10, "memory_mib": 64}
    MEMORY = 64 * 1024 * 1024

    def test_darwin_setrlimit_rejection_is_swallowed(self):
        fake = self.FakeResource(10**9, setrlimit_error=ValueError("invalid rlimit"))
        RUNNER["_apply_process_limits"](self.BUDGET, resource_module=fake,
                                        platform="darwin")
        self.assertEqual(fake.calls, [])

    def test_oserror_rejection_is_swallowed(self):
        fake = self.FakeResource(10**9, setrlimit_error=OSError("unsupported"))
        RUNNER["_apply_process_limits"](self.BUDGET, resource_module=fake,
                                        platform="linux")
        self.assertEqual(fake.calls, [])

    def test_as_rejection_does_not_block_cpu_limit(self):
        fake = self.FakeResource(10**9, setrlimit_error=OSError("unsupported"),
                                 failing=1)
        RUNNER["_apply_process_limits"](self.BUDGET, resource_module=fake,
                                        platform="linux")
        self.assertEqual(fake.calls, [(fake.RLIMIT_CPU, (10, 11))])

    def test_darwin_skips_rlimit_as(self):
        fake = self.FakeResource(10**9)
        RUNNER["_apply_process_limits"](self.BUDGET, resource_module=fake,
                                        platform="darwin")
        self.assertEqual([res for res, _ in fake.calls], [fake.RLIMIT_CPU])

    def test_linux_clamps_requests_to_current_hard_limit(self):
        fake = self.FakeResource(2)
        RUNNER["_apply_process_limits"](self.BUDGET, resource_module=fake,
                                        platform="linux")
        self.assertEqual(len(fake.calls), 2)
        self.assertTrue(all(soft == hard == 2 for _, (soft, hard) in fake.calls))

    def test_requests_within_hard_limit_are_unchanged(self):
        fake = self.FakeResource(10**9)
        RUNNER["_apply_process_limits"](self.BUDGET, resource_module=fake,
                                        platform="linux")
        self.assertEqual(fake.calls, [
            (fake.RLIMIT_CPU, (10, 11)),
            (fake.RLIMIT_AS, (self.MEMORY, self.MEMORY)),
        ])

    def test_child_launch_survives_darwin_setrlimit_failure(self):
        """Darwin preexec_fn raising SubprocessError is the PR #996 failure."""
        if os.name != "posix":
            self.skipTest("preexec_fn is POSIX-only")
        fake = self.FakeResource(10**9, setrlimit_error=ValueError("invalid rlimit"))
        with unittest.mock.patch.dict(sys.modules, {"resource": fake}):
            with unittest.mock.patch.object(sys, "platform", "darwin"):
                with tempfile.TemporaryDirectory(prefix="kov1938-limit-") as directory:
                    result = RUNNER["_run_process"](
                        [sys.executable, "-c", "print('survived')"],
                        Path(directory), self.BUDGET, 30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("survived", result.stdout)


class SchemaTests(unittest.TestCase):
    def test_schema_locks_five_statuses_and_model_evidence(self):
        schema = json.loads((BASELINE / "schema-v1.json").read_text(encoding="utf-8"))
        self.assertEqual(set(schema["properties"]["status"]["enum"]), STATUS_KEYS)
        self.assertEqual(schema["properties"]["evidence"]["properties"]["kind"]["const"], "model")
        self.assertEqual(schema["properties"]["raw"]["properties"]["records"]["items"]["$ref"],
                         "#/$defs/raw_record")
        self.assertEqual(set(schema["$defs"]["raw_record"]["required"]),
                         {"schema", "kind", "run_id", "stream", "seq", "text"})
        outcome = schema["properties"]["outcome"]["properties"]
        self.assertEqual(outcome["herd_outcome"]["enum"],
                         ["Never", "Sometimes", "Always", None])
        self.assertIn("diagnostics", schema["required"])


if __name__ == "__main__":
    unittest.main()
