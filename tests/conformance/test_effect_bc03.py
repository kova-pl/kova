"""Run with the path to the Stage-1 kova executable."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


COMPILER = Path(sys.argv.pop(1)).resolve()
FIXTURES = Path(__file__).resolve().parent
ROOT = FIXTURES.parents[1]
ENV = {**os.environ, "KEEL_SOURCE_ROOT": str(ROOT), "KEEL_FRONTEND_CACHE": "0"}


class EffectPolarity(unittest.TestCase):
    def test_configured_std_dir_does_not_exempt_user_code(self):
        with tempfile.TemporaryDirectory() as directory:
            std_dir = Path(directory)
            (std_dir / "app.kova").write_text(
                'package std.impostor\n'
                'pub fn publish() { println("message") }\n'
            )
            (std_dir / "library.kova").write_text(
                'package library\n'
                'pub fn publish() { println("message") }\n'
            )
            (std_dir / "consumer.kova").write_text('import library\n')
            for entry in ("app.kova", "consumer.kova"):
                with self.subTest(entry=entry):
                    result = subprocess.run(
                        [COMPILER, "check", std_dir / entry, "--format=json"],
                        env={**ENV, "KOVA_STD_DIR": directory},
                        text=True,
                        capture_output=True,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    errors = [
                        item for item in json.loads(result.stdout)["diagnostics"]
                        if item["severity"] == "error"
                    ]
                    self.assertEqual([item["code"] for item in errors], ["E0238"], errors)
                    self.assertIn("publish -> println", errors[0]["message"])

    def invoke(self, fixture, command, *arguments):
        return subprocess.run(
            [COMPILER, command, FIXTURES / f"effect_bc03_{fixture}.kova", *arguments],
            env=ENV,
            text=True,
            capture_output=True,
        )

    def test_accepted_contracts(self):
        for fixture in ("io_positive", "scc_positive", "log_positive", "callback_positive", "alloc_positive"):
            with self.subTest(fixture=fixture):
                result = self.invoke(fixture, "check")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_rejected_contracts(self):
        expectations = {
            "alloc_negative": {"E0219": ["create", "push", "with_capacity"]},
            "callback_negative": {"E0238": ["publish -> closure -> println"]},
            "io_negative": {
                "E0238": [
                    "write_message -> println", "process_id -> getpid",
                    "wall_time -> unix_now_ms", "invoke_unknown -> function value (unknown callback)",
                ],
            },
            "scc_negative": {
                "E0238": ["publish -> visit -> finish -> println"],
                "E0220": ["wait -> opaque_wait"],
            },
            "log_negative": {
                "E0219": ["render -> fmt_i64"],
                "E0220": ["render_after_wait -> opaque_wait"],
                "E0238": [
                    "file_log -> write -> write_all", "net_log -> write -> send", "stdout_log -> log template",
                    "submission_time -> export_log_submit",
                ],
            },
            "task_local_negative": {"E0209": ["Local.get"]},
        }
        for fixture, expected in expectations.items():
            with self.subTest(fixture=fixture):
                result = self.invoke(fixture, "check", "--format=json")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                diagnostics = json.loads(result.stdout)["diagnostics"]
                errors = [item for item in diagnostics if item["severity"] == "error"]
                self.assertEqual(len(errors), sum(map(len, expected.values())), errors)
                for code, traces in expected.items():
                    messages = [item["message"] for item in errors if item["code"] == code]
                    for trace in traces:
                        self.assertTrue(any(trace in message for message in messages), messages)

    def test_unused_generic_contracts_before_metadata_emission(self):
        result = self.invoke("generic_negative", "check", "--emit-bmeta")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("emit -> println", result.stderr)
        self.assertIn("emit_via_helper -> helper -> println", result.stderr)
        self.assertIn("emit_via_callback -> helper -> println", result.stderr)
        self.assertEqual(result.stderr.count("[E0238]"), 3, result.stderr)

    def test_unused_generic_local_callable_contracts(self):
        positive = self.invoke("generic_local_positive", "check", "--emit-bmeta")
        self.assertEqual(positive.returncode, 0, positive.stdout + positive.stderr)

        negative = self.invoke("generic_local_negative", "check", "--emit-bmeta")
        self.assertEqual(negative.returncode, 1, negative.stdout + negative.stderr)
        traces = (
            "emit_via_binding -> io_helper -> println",
            "emit_via_closure -> println",
            "emit_via_reassigned_binding -> f (unknown callback)",
            "emit_via_forwarded_binding -> io_helper -> println",
            "emit_via_bound_forwarder -> io_helper -> println",
            "emit_via_parenthesized_binding -> io_helper -> println",
            "emit_via_returned_callback -> function value (unknown callback)",
            "emit_via_indexed_callback -> function value (unknown callback)",
            "emit_via_callback_field -> cb (unknown callback)",
        )
        for trace in traces:
            with self.subTest(trace=trace):
                self.assertIn(trace, negative.stderr)
        self.assertEqual(negative.stderr.count("[E0238]"), len(traces), negative.stderr)

    def test_unused_generic_constructor_resolution(self):
        positive = self.invoke("generic_constructors_positive", "check")
        self.assertEqual(positive.returncode, 0, positive.stdout + positive.stderr)

        negative = self.invoke("generic_constructor_shadow_negative", "check", "--format=json")
        self.assertEqual(negative.returncode, 1, negative.stdout + negative.stderr)
        errors = [item for item in json.loads(negative.stdout)["diagnostics"]
                  if item["severity"] == "error"]
        self.assertEqual([item["code"] for item in errors], ["E0220"], errors)
        self.assertIn("wrap -> Ok -> opaque_wait", errors[0]["message"])

    def test_runtime(self):
        for fixture in ("state_o2", "scc_positive", "log_positive", "buffer_positive"):
            with self.subTest(fixture=fixture):
                result = self.invoke(fixture, "run", "-O2")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_noop_sink_preserves_argument_trap(self):
        result = self.invoke("noop_trap", "run", "-O2")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("sink argument evaluated", result.stderr)


if __name__ == "__main__":
    unittest.main()
