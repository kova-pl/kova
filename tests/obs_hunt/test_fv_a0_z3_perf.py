from __future__ import annotations

import copy
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts.obs_hunt import proof_artifacts
from scripts.obs_hunt.kir_vc import (
    function_input_digest,
    lower_analysis,
    read_capture,
)
from scripts.obs_hunt.vc_backends import (
    GOAL_ASSERTION_NAME,
    PersistentZ3Worker,
    VCValidationError,
    check_vc,
    emit_smtlib2,
    parse_unsat_core,
    validate_vc,
)

Z3_PATH = os.environ.get("RFC12_Z3", "/opt/homebrew/bin/z3")
REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
SOURCE = FIXTURES / "rfc12_contracts.keel"
CAPTURE = FIXTURES / "rfc12_analysis.json"
HEX_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def base_vc(**overrides):
    vc = {
        "version": 1,
        "id": "index_guard",
        "scope": "program",
        "profile": "QF_LIA",
        "origin": {
            "build_id": "test-build",
            "input_digest": "sha256:test",
        },
        "symbols": {"i": "Int", "len": "Int"},
        "premises": [
            {
                "id": "p0",
                "basis": "path",
                "ref": "op:index:guard",
                "expr": ["in_bounds", ["v", "i"], ["v", "len"]],
            }
        ],
        "goal": ["lt", ["v", "i"], ["v", "len"]],
        "bound": None,
    }
    vc.update(overrides)
    return vc


def countermodel_vc(vc_id):
    return base_vc(
        id=vc_id,
        symbols={"i": "Int"},
        premises=[],
        goal=["lt", ["v", "i"], ["int", "0"]],
    )


def write_executable(path, body):
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(
        path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )
    return path


def pid_exists(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_for_exit(pid, timeout=2.0):
    deadline = time.monotonic() + timeout
    while pid_exists(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def tool_map(z3_path):
    return {
        "z3": {
            "name": "z3",
            "path": str(z3_path),
            "available": True,
            "version": "Z3 fixture",
        },
        "why3": {
            "name": "why3",
            "path": None,
            "available": False,
            "version": None,
        },
        "cvc5": {
            "name": "cvc5",
            "path": None,
            "available": False,
            "version": None,
        },
        "alt-ergo": {
            "name": "alt-ergo",
            "path": None,
            "available": False,
            "version": None,
        },
    }


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


@unittest.skipUnless(Path(Z3_PATH).is_file(), f"real Z3 CLI not found at {Z3_PATH}")
class PersistentWorkerIsolationTests(unittest.TestCase):
    def worker(self, path=Z3_PATH):
        worker = PersistentZ3Worker(path)
        self.addCleanup(worker.close)
        return worker

    def test_reset_isolates_symbols_assertions_and_sorts(self):
        worker = self.worker()
        first = worker.query(
            "(set-logic QF_LIA)\n"
            "(declare-const x Int)\n"
            "(assert (= x 1))\n"
            "(check-sat)\n"
        )
        pid = worker.pid
        second = worker.query(
            "(set-logic QF_LIA)\n"
            "(declare-const x Bool)\n"
            "(assert x)\n"
            "(check-sat)\n"
        )
        third = worker.query(
            "(set-logic QF_LIA)\n"
            "(declare-const x Int)\n"
            "(assert (= x 2))\n"
            "(check-sat)\n"
        )

        self.assertEqual(first.status, "sat")
        self.assertEqual(second.status, "sat")
        self.assertEqual(third.status, "sat")
        self.assertEqual(first.stdout, "sat\n")
        self.assertEqual(second.stdout, "sat\n")
        self.assertEqual(third.stdout, "sat\n")
        self.assertEqual(worker.generation, 1)
        self.assertEqual(worker.pid, pid)

    def test_sticky_unsat_core_option_uses_a_clean_context(self):
        worker = self.worker()
        baseline = worker.query(
            "(set-logic QF_LIA)\n(check-sat)\n"
        )
        pid = worker.pid
        generation = worker.generation
        core = worker.query(
            "(set-option :print-success false)\n"
            "(set-option :produce-models true)\n"
            "(set-option :produce-unsat-cores true)\n"
            "(set-logic QF_LIA)\n"
            "(declare-const x Int)\n"
            "(assert (! (= x 0) :named a))\n"
            "(assert (! (= x 1) :named b))\n"
            "(check-sat)\n"
            "(get-unsat-core)\n",
            request="get-unsat-core",
        )
        after = worker.query(
            "(set-logic QF_LIA)\n(check-sat)\n"
        )

        self.assertEqual(baseline.status, "sat")
        self.assertEqual(core.status, "unsat")
        self.assertEqual(parse_unsat_core(core.stdout), ("a", "b"))
        self.assertEqual(after.status, "sat")
        self.assertEqual(worker.pid, pid)
        self.assertEqual(worker.generation, generation)

    def test_model_option_does_not_leak_into_the_next_query(self):
        worker = self.worker()
        with_model = worker.query(
            "(set-logic QF_LIA)\n"
            "(set-option :produce-models true)\n"
            "(declare-const x Int)\n"
            "(check-sat)\n"
            "(get-model)\n",
            request="get-model",
        )
        without_model = worker.query(
            "(set-logic QF_LIA)\n"
            "(declare-const y Int)\n"
            "(check-sat)\n"
            "(get-model)\n",
            request="get-model",
        )

        self.assertEqual(with_model.status, "sat")
        self.assertIn("define-fun x", with_model.stdout)
        self.assertEqual(without_model.status, "error")
        self.assertIn("model is not available", without_model.stdout)
        self.assertEqual(worker.generation, 1)

    def test_dead_process_is_replaced_before_the_next_query(self):
        worker = self.worker()
        query = "(set-logic QF_LIA)\n(check-sat)\n"
        self.assertEqual(worker.query(query).status, "sat")
        first_pid = worker.pid
        self.assertIsNotNone(first_pid)

        os.kill(first_pid, signal.SIGKILL)
        deadline = time.monotonic() + 2.0
        while worker._process is not None and worker._process.poll() is None:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

        self.assertEqual(worker.query(query).status, "sat")
        self.assertEqual(worker.generation, 2)
        self.assertNotEqual(worker.pid, first_pid)

    def test_timeout_retires_the_process_and_recovers(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            count_file = root / "count"
            count_file.write_text("0", encoding="utf-8")
            fake = write_executable(
                root / "z3",
                """
import json
import os
import sys
import time

if "--version" in sys.argv:
    print("Z3 fake timeout wrapper 1.0")
    raise SystemExit(0)

count_path = os.environ["COUNT_FILE"]
count = int(open(count_path, encoding="utf-8").read()) + 1
open(count_path, "w", encoding="utf-8").write(str(count))
if count > 1:
    real = os.environ["REAL_Z3"]
    os.execv(real, [real, *sys.argv[1:]])

for line in sys.stdin:
    line = line.strip()
    if line.startswith("(echo "):
        print(json.loads(line[6:-1]), flush=True)
    elif line == "(check-sat)":
        time.sleep(60)
""",
            )
            env = {
                "COUNT_FILE": str(count_file),
                "REAL_Z3": Z3_PATH,
            }
            with mock.patch.dict(os.environ, env):
                worker = self.worker(str(fake))
                timed_out = worker.query(
                    "(check-sat)\n", timeout=1.0
                )
                recovered = worker.query(
                    "(check-sat)\n", timeout=5.0
                )

        self.assertTrue(timed_out.timed_out)
        self.assertEqual(timed_out.status, "unknown")
        self.assertEqual(recovered.status, "sat")
        self.assertEqual(recovered.stdout, "sat\n")
        self.assertEqual(worker.generation, 2)

    def test_crash_is_structured_and_the_next_query_recovers(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            count_file = root / "count"
            count_file.write_text("0", encoding="utf-8")
            fake = write_executable(
                root / "z3",
                """
import json
import os
import sys

if "--version" in sys.argv:
    print("Z3 fake crash wrapper 1.0")
    raise SystemExit(0)

count_path = os.environ["COUNT_FILE"]
count = int(open(count_path, encoding="utf-8").read()) + 1
open(count_path, "w", encoding="utf-8").write(str(count))
if count > 1:
    real = os.environ["REAL_Z3"]
    os.execv(real, [real, *sys.argv[1:]])

for line in sys.stdin:
    line = line.strip()
    if line.startswith("(echo "):
        print(json.loads(line[6:-1]), flush=True)
    elif line == "(check-sat)":
        print("injected crash", file=sys.stderr, flush=True)
        raise SystemExit(9)
""",
            )
            env = {
                "COUNT_FILE": str(count_file),
                "REAL_Z3": Z3_PATH,
            }
            with mock.patch.dict(os.environ, env):
                worker = self.worker(str(fake))
                crashed = worker.query("(check-sat)\n")
                recovered = worker.query("(check-sat)\n")

        self.assertEqual(crashed.status, "error")
        self.assertIn("exited with status 9", crashed.reason)
        self.assertEqual(recovered.status, "sat")
        self.assertEqual(worker.generation, 2)

    def test_result_waits_for_the_stderr_completion_boundary(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            fake = write_executable(
                root / "z3",
                """
import json
import sys

if "--version" in sys.argv:
    print("Z3 delayed stderr wrapper 1.0")
    raise SystemExit(0)

for line in sys.stdin:
    line = line.strip()
    if line.startswith("(echo "):
        print(json.loads(line[6:-1]), flush=True)
    elif line == "(check-sat)":
        print("diagnostic before result", file=sys.stderr, flush=True)
        print("sat", flush=True)
""",
            )
            original_pump = PersistentZ3Worker._pump_stream

            def delayed_pump(
                fd,
                kind,
                events,
                stop_event,
                drain_request=None,
            ):
                if kind == "stderr":
                    time.sleep(0.15)
                return original_pump(
                    fd,
                    kind,
                    events,
                    stop_event,
                    drain_request,
                )

            with mock.patch.object(
                PersistentZ3Worker,
                "_pump_stream",
                staticmethod(delayed_pump),
            ):
                worker = self.worker(str(fake))
                run = worker.query("(check-sat)\n", timeout=2.0)

        self.assertFalse(run.timed_out)
        self.assertEqual(run.status, "unknown")
        self.assertEqual(run.stderr, "diagnostic before result\n")
        self.assertEqual(worker.generation, 1)

    def test_write_deadline_stops_a_solver_that_does_not_read_stdin(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            fake = write_executable(
                root / "z3",
                """
import json
import sys
import time

if "--version" in sys.argv:
    print("Z3 blocked-stdin wrapper 1.0")
    raise SystemExit(0)

for line in sys.stdin:
    if line.strip().startswith("(echo "):
        print(json.loads(line.strip()[6:-1]), flush=True)
        break

time.sleep(60)
""",
            )
            worker = self.worker(str(fake))
            started = time.monotonic()
            run = worker.query(
                "(check-sat)\n; " + ("x" * 1_000_000) + "\n",
                timeout=0.5,
            )
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 3.0)
        self.assertTrue(run.timed_out)
        self.assertEqual(run.status, "unknown")
        self.assertEqual(run.reason, "Z3 timed out")

    def test_timeout_kills_descendants_holding_solver_streams(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            child_pid_file = root / "child-pid"
            fake = write_executable(
                root / "z3",
                """
import json
import os
import subprocess
import sys
import time

if "--version" in sys.argv:
    print("Z3 descendant wrapper 1.0")
    raise SystemExit(0)

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"]
)
with open(os.environ["CHILD_PID_FILE"], "w", encoding="utf-8") as log:
    log.write(str(child.pid))

for line in sys.stdin:
    line = line.strip()
    if line.startswith("(echo "):
        print(json.loads(line[6:-1]), flush=True)
    elif line == "(check-sat)":
        time.sleep(60)
""",
            )
            env = {"CHILD_PID_FILE": str(child_pid_file)}
            child_pid = None
            try:
                with mock.patch.dict(os.environ, env):
                    worker = self.worker(str(fake))
                    started = time.monotonic()
                    run = worker.query("(check-sat)\n", timeout=0.5)
                    elapsed = time.monotonic() - started
                    child_pid = int(
                        child_pid_file.read_text(encoding="utf-8")
                    )
                    exited = wait_for_exit(child_pid)
            finally:
                if child_pid is not None and pid_exists(child_pid):
                    os.kill(child_pid, signal.SIGKILL)

        self.assertLess(elapsed, 3.0)
        self.assertTrue(run.timed_out)
        self.assertEqual(run.status, "unknown")
        self.assertTrue(exited)
        self.assertEqual(worker.generation, 1)

    def test_batch_cli_reuses_one_process_across_verification_conditions(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            pid_log = root / "pids"
            fake = write_executable(
                root / "z3",
                """
import os
import sys

if "--version" in sys.argv:
    print("Z3 persistent wrapper 1.0")
    raise SystemExit(0)

with open(os.environ["PID_LOG"], "a", encoding="utf-8") as log:
    log.write(f"{os.getpid()}\\n")
    log.flush()
real = os.environ["REAL_Z3"]
os.execv(real, [real, *sys.argv[1:]])
""",
            )
            batch = root / "batch.json"
            batch.write_text(
                json.dumps(
                    [
                        countermodel_vc("persistent_one"),
                        countermodel_vc("persistent_two"),
                    ]
                ),
                encoding="utf-8",
            )
            out = root / "out"
            env = {
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "RFC12_Z3": str(fake),
                "PID_LOG": str(pid_log),
                "REAL_Z3": Z3_PATH,
            }
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.obs_hunt.solver_runner",
                    "--vc",
                    str(batch),
                    "--out",
                    str(out),
                    "--no-differential",
                ],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

            self.assertEqual(completed.returncode, 1, completed.stderr)
            results = json.loads(completed.stdout)
            self.assertEqual(
                [item["status"] for item in results],
                ["countermodel", "countermodel"],
            )
            self.assertEqual(len(pid_log.read_text().splitlines()), 1)
            for result in results:
                query = out / result["evidence"]["queries"]["feasibility"][
                    "path"
                ]
                transcript = out / result["evidence"]["transcripts"][
                    "feasibility"
                ]["path"]
                self.assertTrue(query.is_file())
                payload = read_json(transcript)
                self.assertEqual(payload["stdout"], "sat\n")
                self.assertEqual(payload["query"], result["evidence"]["queries"]["feasibility"]["path"])


@unittest.skipUnless(Path(Z3_PATH).is_file(), f"real Z3 CLI not found at {Z3_PATH}")
class LazyUnsatCoreTests(unittest.TestCase):
    def test_emitter_enables_cores_only_for_core_requests(self):
        plain = emit_smtlib2(base_vc(), include_goal_negation=True)
        model = emit_smtlib2(
            base_vc(),
            include_goal_negation=True,
            request="get-model",
        )
        core = emit_smtlib2(
            base_vc(),
            include_goal_negation=True,
            request="get-unsat-core",
        )

        for text in (plain, model):
            self.assertNotIn(
                "(set-option :produce-unsat-cores true)", text
            )
            self.assertNotIn("(get-unsat-core)", text)
        self.assertIn(
            "(set-option :produce-unsat-cores true)", core
        )
        self.assertIn("(get-unsat-core)", core)

    def test_proof_captures_authentic_core_transcript_lazily(self):
        vc = base_vc()
        with tempfile.TemporaryDirectory() as tempdir:
            out = Path(tempdir)
            result = check_vc(vc, out, z3_path=Z3_PATH)
            evidence = result["evidence"]
            base_query_paths = (
                out / evidence["queries"]["feasibility"]["path"],
                out / evidence["queries"]["refutation"]["path"],
            )
            core_query_path = (
                out / evidence["queries"]["refutation-core"]["path"]
            )
            core_transcript_path = (
                out / evidence["transcripts"]["refutation-core"]["path"]
            )

            for path in base_query_paths:
                text = path.read_text(encoding="utf-8")
                self.assertNotIn(
                    "(set-option :produce-unsat-cores true)", text
                )
            core_query = core_query_path.read_text(encoding="utf-8")
            self.assertIn(
                "(set-option :produce-unsat-cores true)", core_query
            )
            self.assertIn("(get-unsat-core)", core_query)

            transcript = read_json(core_transcript_path)
            self.assertFalse(transcript["timed_out"])
            self.assertEqual(transcript["exit_code"], 0)
            self.assertEqual(transcript["stderr"], "")
            self.assertEqual(
                parse_unsat_core(transcript["stdout"]),
                tuple(evidence["unsat_core"]["assertions"]),
            )
            self.assertTrue(
                proof_artifacts.is_cacheable_result(result, vc=vc)
            )

    def test_countermodel_does_not_pay_for_core_extraction(self):
        vc = countermodel_vc("lazy_countermodel")
        with tempfile.TemporaryDirectory() as tempdir:
            out = Path(tempdir)
            result = check_vc(vc, out, z3_path=Z3_PATH)
            self.assertEqual(result["status"], "countermodel")
            self.assertNotIn("unsat_core", result["evidence"])
            self.assertFalse(
                any("core" in label for label in result["evidence"]["queries"])
            )
            for record in result["evidence"]["queries"].values():
                text = (out / record["path"]).read_text(encoding="utf-8")
                self.assertNotIn(
                    "(set-option :produce-unsat-cores true)", text
                )


class FunctionDigestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source_bytes = SOURCE.read_bytes()
        cls.report = read_capture(CAPTURE)
        cls.output = lower_analysis(cls.report, SOURCE)

    def vcs_for(self, output, function):
        vcs = [
            vc
            for vc in output.vcs
            if vc["id"].startswith(f"rfc12.contracts.{function}:")
        ]
        self.assertTrue(vcs)
        return vcs

    def target_vc(self, output):
        return self.vcs_for(output, "index_guarded")[0]

    def test_origin_records_function_digest_and_file_digest(self):
        guarded = self.vcs_for(self.output, "index_guarded")
        weak = self.vcs_for(self.output, "index_weak")
        digests = {
            vc["origin"]["input_digest"] for vc in guarded
        }
        self.assertEqual(len(digests), 1)
        digest = next(iter(digests))
        self.assertRegex(digest, HEX_DIGEST)
        self.assertNotEqual(digest, guarded[0]["origin"]["file_digest"])
        self.assertNotEqual(
            digest, weak[0]["origin"]["input_digest"]
        )
        for vc in guarded + weak:
            self.assertEqual(
                vc["origin"]["file_digest"],
                self.report["sources"][0]["content_sha256"],
            )
            self.assertRegex(vc["origin"]["file_digest"], HEX_DIGEST)

    def test_unrelated_function_change_preserves_digest_and_cache_key(self):
        original = self.target_vc(self.output)
        changed_report = copy.deepcopy(self.report)
        changed_function = next(
            function
            for function in changed_report["functions"]
            if function["name"] == "require_ready"
        )
        changed_function["unrelated_test_change"] = True
        changed_output = lower_analysis(changed_report, SOURCE)
        changed = self.target_vc(changed_output)

        self.assertNotEqual(
            original["origin"]["build_id"],
            changed["origin"]["build_id"],
        )
        self.assertEqual(
            original["origin"]["input_digest"],
            changed["origin"]["input_digest"],
        )
        solver = {
            "binary": Z3_PATH,
            "version": "Z3 fixture",
            "options": ["-smt2", "-in"],
            "timeout_seconds": 10,
        }
        original_key = proof_artifacts.compute_cache_key(
            original,
            prelude_digest="prelude",
            emitter_digest="emitter",
            solver=solver,
        )
        changed_key = proof_artifacts.compute_cache_key(
            changed,
            prelude_digest="prelude",
            emitter_digest="emitter",
            solver=solver,
        )
        self.assertEqual(original_key, changed_key)

    def test_semantic_change_updates_only_the_changed_function(self):
        original_guarded = self.target_vc(self.output)
        original_weak = self.vcs_for(self.output, "index_weak")[0]
        changed_report = copy.deepcopy(self.report)
        target = next(
            function
            for function in changed_report["functions"]
            if function["name"] == "index_guarded"
        )
        target["kir_body"].append(["RET"])
        changed_output = lower_analysis(changed_report, SOURCE)
        changed_guarded = self.target_vc(changed_output)
        changed_weak = self.vcs_for(changed_output, "index_weak")[0]

        self.assertNotEqual(
            original_guarded["origin"]["input_digest"],
            changed_guarded["origin"]["input_digest"],
        )
        self.assertEqual(
            original_weak["origin"]["input_digest"],
            changed_weak["origin"]["input_digest"],
        )
        solver = {
            "binary": Z3_PATH,
            "version": "Z3 fixture",
            "options": ["-smt2", "-in"],
            "timeout_seconds": 10,
        }
        self.assertNotEqual(
            proof_artifacts.compute_cache_key(
                original_guarded,
                prelude_digest="prelude",
                emitter_digest="emitter",
                solver=solver,
            ),
            proof_artifacts.compute_cache_key(
                changed_guarded,
                prelude_digest="prelude",
                emitter_digest="emitter",
                solver=solver,
            ),
        )

    def test_span_movement_does_not_change_function_digest(self):
        function = next(
            function
            for function in self.report["functions"]
            if function["name"] == "index_guarded"
        )
        original = function_input_digest(
            self.source_bytes, function, self.report
        )
        prefix = b"// unrelated line inserted before the function\n"
        moved = copy.deepcopy(function)
        moved["span"]["offset"] += len(prefix)
        moved["span"]["end_offset"] += len(prefix)
        self.assertEqual(
            function_input_digest(
                prefix + self.source_bytes, moved, self.report
            ),
            original,
        )

    def test_global_semantics_change_the_function_digest(self):
        function = next(
            function
            for function in self.report["functions"]
            if function["name"] == "index_guarded"
        )
        original = function_input_digest(
            self.source_bytes, function, self.report
        )
        moved_span = copy.deepcopy(self.report)
        moved_span["structs"][0]["annotations"][0]["span"]["line"] += 10
        self.assertEqual(
            function_input_digest(
                self.source_bytes, function, moved_span
            ),
            original,
        )
        changed_layout = copy.deepcopy(self.report)
        changed_layout["structs"][0]["fields"][0]["type_ref"] = "i32"
        self.assertNotEqual(
            function_input_digest(
                self.source_bytes, function, changed_layout
            ),
            original,
        )

    def test_cross_function_dependency_uses_file_digest_context(self):
        solver = {
            "binary": Z3_PATH,
            "version": "Z3 fixture",
            "options": ["-smt2", "-in"],
            "timeout_seconds": 10,
        }
        dependency = {
            "version": 1,
            "id": "dependency",
            "scope": "program",
            "profile": "QF_LIA",
            "origin": {
                "build_id": "build",
                "input_digest": "dependency-function",
                "file_digest": "shared-file",
            },
            "symbols": {"i": "Int"},
            "premises": [],
            "goal": ["bool", True],
            "bound": None,
        }
        result = {
            "version": 1,
            "vc_id": "dependency",
            "scope": "program",
            "status": "proved",
            "reason": "fixture proof",
            "evidence": {
                "solver": solver,
                "feasibility": {"status": "sat"},
                "refutation": {"status": "unsat"},
                "unsat_core": {
                    "assertions": [GOAL_ASSERTION_NAME],
                    "premise_ids": [],
                    "includes_negated_goal": True,
                    "minimal": False,
                    "deletion_checks": [],
                },
            },
        }
        artifact = proof_artifacts.build_proof_artifact(
            dependency,
            result,
            prelude_digest="prelude",
            emitter_digest="emitter",
            solver=solver,
        )
        consumer = {
            "version": 1,
            "id": "consumer",
            "scope": "program",
            "profile": "QF_LIA",
            "origin": {
                "build_id": "build",
                "input_digest": "consumer-function",
                "file_digest": "shared-file",
            },
            "symbols": {"i": "Int"},
            "premises": [
                {
                    "id": "p0",
                    "basis": "proved",
                    "ref": "dependency",
                    "expr": ["bool", True],
                }
            ],
            "goal": ["bool", True],
            "bound": None,
        }
        validate_vc(consumer, proof_registry={"dependency": artifact})

        different_file = copy.deepcopy(consumer)
        different_file["origin"]["file_digest"] = "other-file"
        with self.assertRaisesRegex(
            VCValidationError, "different semantic origin"
        ):
            validate_vc(
                different_file,
                proof_registry={"dependency": artifact},
            )


if __name__ == "__main__":
    unittest.main()
