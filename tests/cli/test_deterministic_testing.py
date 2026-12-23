"""Native deterministic test failures must round-trip through the real CLI."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class DeterministicTesting(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "example_test.kova"

    def cli(self, *args):
        return subprocess.run(
            [KOVA, *args], cwd=self.source.parent, text=True, capture_output=True,
            env={**os.environ, "KOVA_STD_DIR": str(ROOT / "std")}, timeout=300,
        )

    def failure(self, kind):
        run = self.cli("test", self.source)
        self.assertNotEqual(run.returncode, 0)
        match = re.search(r"trace_hash=([a-f0-9]+) --replay (" + kind + r"-v1:\S+)", run.stderr)
        self.assertIsNotNone(match, run.stderr)
        return match.group(0), match.group(2)

    def test_property_replays_minimized_choices_without_generation(self):
        source = """
import std.testing.snapshot.prop.{check_property, PropCtx}

fn fails(ctx: PropCtx) -> bool {
    let _ = ctx.gen_int_range(0, 100)
    return false
}

@test("property")
fn property_test() -> void {
    let result = check_property(99, 10, 50, fails) catch { assert(false) return }
    if let Some(failure) = result {
        failure.replay.destroy()
        assert(false)
    }
}
"""
        self.source.write_text(source)
        message, token = self.failure("prop")
        self.assertEqual(token, "prop-v1:99:0:99.100,0.")
        self.assertEqual((message, token), self.failure("prop"))
        self.source.write_text(source.replace("10, 50", "0, 0"))
        replay = self.cli("test", "--replay", token, self.source)
        self.assertNotEqual(replay.returncode, 0)
        self.assertIn("[replay] " + token, replay.stderr)
        self.assertIn(message, replay.stderr)
        wrong_bound = self.cli("test", self.source, "--replay=" + token.replace("100,", "10,"))
        self.assertNotEqual(wrong_bound.returncode, 0)
        self.assertNotIn("[replay]", wrong_bound.stderr)

    def test_rejects_invalid_or_unused_tokens(self):
        self.source.write_text('@test("plain") fn plain() -> void {}\n')
        for args in [("test", "--replay"), ("test", "--replay=invalid"),
                     ("check", "--replay=prop-v1:1:0:1.")]:
            self.assertNotEqual(self.cli(*args).returncode, 0)
        run = self.cli("test", self.source, "--json", "--replay", "prop-v1:1:0:1.")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("no matching test", json.loads(run.stdout)["data"]["stderr"])
