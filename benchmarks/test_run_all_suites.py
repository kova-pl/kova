"""Tests for the top-level benchmark suite orchestrator."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


RUNNER_PATH = Path(__file__).with_name("run_all_suites.py")
REPO_ROOT = RUNNER_PATH.parent.parent
SPEC = importlib.util.spec_from_file_location("benchmarks_run_all_suites", RUNNER_PATH)
assert SPEC is not None and SPEC.loader is not None
orchestrator = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = orchestrator
SPEC.loader.exec_module(orchestrator)


FAKE_RUNNER = """\
#!/usr/bin/env python3
import hashlib
import json
import sys
import time
from pathlib import Path

name = Path(__file__).resolve().parent.name
log = Path({log_path!r})
with log.open("a", encoding="utf-8") as stream:
    stream.write("BEGIN " + name + " " + " ".join(sys.argv[1:]) + "\\n")
if {write_reports!r}:
    payload = {{
        "schema_version": "1.0",
        "suite": name,
        "provenance": {{"git_head_sha": "0" * 40}},
        "metrics": {{}},
    }}
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\\n").encode()
    folder = Path(__file__).resolve().parent
    (folder / "results.json").write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    (folder / "results.md").write_text(
        "# " + name + "\\n\\nReport JSON SHA-256 `" + digest + "`\\n",
        encoding="utf-8",
    )
time.sleep(0.01)
with log.open("a", encoding="utf-8") as stream:
    stream.write("END " + name + "\\n")
raise SystemExit({exit_code})
"""


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp_dir = Path(temporary.name)
        self.benchmarks_dir = self.temp_dir / "benchmarks"
        self.benchmarks_dir.mkdir()
        self.log_path = self.temp_dir / "execution.log"

    def create_suite(
        self, name: str, *, exit_code: int = 0, write_reports: bool = False
    ) -> Path:
        folder = self.benchmarks_dir / name
        folder.mkdir()
        runner_name = "run_all.py" if name == "cross_lang" else "run.py"
        runner = folder / runner_name
        runner.write_text(
            FAKE_RUNNER.format(
                log_path=str(self.log_path),
                write_reports=write_reports,
                exit_code=exit_code,
            ),
            encoding="utf-8",
        )
        runner.chmod(0o755)
        return folder

    def write_reports(self, folder: Path, embedded_hash: str | None = None) -> None:
        payload = {
            "schema_version": "1.0",
            "suite": folder.name,
            "provenance": {"git_head_sha": "0" * 40},
            "metrics": {},
        }
        data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()
        digest = hashlib.sha256(data).hexdigest()
        (folder / "results.json").write_bytes(data)
        (folder / "results.md").write_text(
            f"# {folder.name}\n\nReport JSON SHA-256 `{embedded_hash or digest}`\n",
            encoding="utf-8",
        )

    def run_cli(self, *arguments: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = orchestrator.main(
                list(arguments), benchmarks_dir=self.benchmarks_dir
            )
        return status, stdout.getvalue(), stderr.getvalue()

    def log_lines(self) -> list[str]:
        if not self.log_path.exists():
            return []
        return self.log_path.read_text(encoding="utf-8").splitlines()

    def suite_arguments(self) -> dict[str, list[str]]:
        arguments = {}
        for line in self.log_lines():
            fields = line.split()
            if fields and fields[0] == "BEGIN":
                arguments[fields[1]] = fields[2:]
        return arguments

    def test_real_cli_list_succeeds(self) -> None:
        completed = subprocess.run(
            [sys.executable, str(RUNNER_PATH), "--list"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("FOLDER_EXISTS", completed.stdout)
        for suite in orchestrator.SUITES:
            self.assertIn(suite.name, completed.stdout)

    def test_list_reports_folder_and_runner_existence(self) -> None:
        self.create_suite("cross_lang")

        status, stdout, stderr = self.run_cli("--list")

        self.assertEqual(status, 0, stderr)
        rows = {
            line.split()[0]: line.split()[-2:]
            for line in stdout.splitlines()
            if line and not line.startswith(("SUITE", "-"))
        }
        self.assertEqual(rows["cross_lang"], ["yes", "yes"])
        self.assertEqual(rows["b7_json_string_cow"], ["no", "no"])

    def test_suites_filtering_selects_only_requested_suite(self) -> None:
        self.create_suite("cross_lang")
        self.create_suite("b7_json_string_cow")
        self.create_suite("b8_c10k_io")

        status, stdout, stderr = self.run_cli(
            "--suites", "b8_c10k_io", "--rounds", "5"
        )

        self.assertEqual(status, 0, stderr)
        self.assertEqual(self.suite_arguments()["b8_c10k_io"], ["--rounds", "5"])
        self.assertEqual(
            [line.split()[1] for line in self.log_lines() if line.startswith("BEGIN")],
            ["b8_c10k_io"],
        )
        self.assertIn("status: PASS", stdout)
        self.assertNotIn("[1/1] cross_lang", stdout)

    def test_suites_run_sequentially_in_canonical_order(self) -> None:
        for name in ("cross_lang", "b7_json_string_cow", "b8_c10k_io"):
            self.create_suite(name)

        status, stdout, stderr = self.run_cli(
            "--suites", "b8_c10k_io,cross_lang,b7_json_string_cow"
        )

        self.assertEqual(status, 0, stderr)
        events = [(line.split()[0], line.split()[1]) for line in self.log_lines()]
        self.assertEqual(
            events,
            [
                ("BEGIN", "cross_lang"),
                ("END", "cross_lang"),
                ("BEGIN", "b7_json_string_cow"),
                ("END", "b7_json_string_cow"),
                ("BEGIN", "b8_c10k_io"),
                ("END", "b8_c10k_io"),
            ],
        )
        self.assertEqual(stdout.count("status: PASS"), 3)
        self.assertRegex(stdout, r"exit 0, \d+\.\d{3}s")

    def test_keelc_and_rounds_are_forwarded_only_when_supported(self) -> None:
        self.create_suite("cross_lang")
        self.create_suite("b7_json_string_cow")
        keelc = self.temp_dir / "custom-keelc"

        status, _, stderr = self.run_cli(
            "--suites",
            "cross_lang,b7_json_string_cow",
            "--keelc",
            str(keelc),
            "--rounds",
            "4",
        )

        self.assertEqual(status, 0, stderr)
        arguments = self.suite_arguments()
        self.assertEqual(arguments["cross_lang"], ["--rounds", "4"])
        self.assertEqual(
            arguments["b7_json_string_cow"],
            ["--keelc", str(keelc.resolve()), "--rounds", "4"],
        )

    def test_smoke_skips_cross_lang_unless_explicitly_selected(self) -> None:
        self.create_suite("cross_lang")
        self.create_suite("b7_json_string_cow")

        status, _, stderr = self.run_cli("--smoke", "--allow-missing")

        self.assertEqual(status, 0, stderr)
        self.assertEqual(list(self.suite_arguments()), ["b7_json_string_cow"])
        self.assertEqual(
            self.suite_arguments()["b7_json_string_cow"], ["--rounds", "3", "--smoke"]
        )
        self.assertIn("--smoke skips cross_lang", stderr)

        self.log_path.unlink()
        status, _, stderr = self.run_cli(
            "--smoke", "--suites", "cross_lang,b7_json_string_cow"
        )

        self.assertEqual(status, 0, stderr)
        arguments = self.suite_arguments()
        self.assertEqual(arguments["cross_lang"], ["--rounds", "3"])
        self.assertEqual(
            arguments["b7_json_string_cow"], ["--rounds", "3", "--smoke"]
        )

    def test_verify_sync_forwards_flag_and_checks_both_reports(self) -> None:
        self.create_suite("cross_lang", write_reports=True)
        self.create_suite("b7_json_string_cow", write_reports=True)

        status, stdout, stderr = self.run_cli(
            "--verify-sync",
            "--suites",
            "cross_lang,b7_json_string_cow",
            "--rounds",
            "9",
            "--keelc",
            str(self.temp_dir / "ignored-keelc"),
        )

        self.assertEqual(status, 0, stderr)
        self.assertEqual(
            self.suite_arguments(),
            {
                "cross_lang": ["--verify-sync"],
                "b7_json_string_cow": ["--verify-sync"],
            },
        )
        self.assertEqual(stdout.count("report integrity: PASS"), 2)
        self.assertIn("results.json sha256", stdout)
        self.assertIn("results.md sha256", stdout)

    def test_verify_sync_rejects_mismatched_report_hash(self) -> None:
        folder = self.create_suite("cross_lang")
        self.write_reports(folder, embedded_hash="f" * 64)

        status, stdout, stderr = self.run_cli(
            "--verify-sync", "--suites", "cross_lang"
        )

        self.assertNotEqual(status, 0)
        self.assertIn("report integrity: FAIL", stdout)
        self.assertIn("different results.json SHA-256", stdout)
        self.assertIn("failed suites: cross_lang", stderr)

    def test_failure_returns_nonzero_and_reports_remaining_suites(self) -> None:
        self.create_suite("cross_lang")
        self.create_suite("b7_json_string_cow", exit_code=7)
        self.create_suite("b8_c10k_io")

        status, stdout, stderr = self.run_cli(
            "--suites", "cross_lang,b7_json_string_cow,b8_c10k_io"
        )

        self.assertEqual(status, 1)
        self.assertEqual(
            [line.split()[1] for line in self.log_lines() if line.startswith("BEGIN")],
            ["cross_lang", "b7_json_string_cow", "b8_c10k_io"],
        )
        self.assertIn("status: FAIL (exit 7,", stdout)
        self.assertIn("status: PASS (exit 0,", stdout)
        self.assertIn("summary: 2/3 suites passed", stdout)
        self.assertIn("failed suites: b7_json_string_cow", stderr)

    def test_missing_suite_is_fatal_without_allow_missing(self) -> None:
        self.create_suite("cross_lang")

        status, _, stderr = self.run_cli(
            "--suites", "cross_lang,b7_json_string_cow"
        )

        self.assertEqual(status, 2)
        self.assertEqual(self.log_lines(), [])
        self.assertIn("folder does not exist", stderr)
        self.assertIn("--allow-missing", stderr)

        status, _, stderr = self.run_cli(
            "--allow-missing", "--suites", "cross_lang,b7_json_string_cow"
        )

        self.assertEqual(status, 0, stderr)
        self.assertIn("warning: skipping suite 'b7_json_string_cow'", stderr)
        self.assertEqual(list(self.suite_arguments()), ["cross_lang"])

    def test_unknown_suite_is_rejected(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            orchestrator.main(
                ["--suites", "not_a_suite"], benchmarks_dir=self.benchmarks_dir
            )
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("unknown suite(s): not_a_suite", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
