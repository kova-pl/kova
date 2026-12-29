"""Exercise the same inline expressions in sync and stackless test bodies."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel/kova")).resolve()


class EvalOnce(unittest.TestCase):
    def run_case(self, fixture, *, release, coroutine, replace=None, failure=None):
        source = (HERE / fixture).read_text(encoding="utf-8")
        test_name = "check_" + Path(fixture).stem
        if not coroutine:
            self.assertEqual(source.count("    yield()\n"), 1)
            # Keep the assertion in its own sync function even if the test
            # runner uses a stackless entry point.
            source = source.replace("    yield()\n", "")
            source = source.replace(
                f"fn {test_name}()",
                f"fn {test_name}() {{ sync_body() }}\n\n@no_suspend\n@inline(never)\nfn sync_body()",
            )
        if replace:
            old, new = replace
            self.assertEqual(source.count(old), 1)
            source = source.replace(old, new)

        with tempfile.TemporaryDirectory(prefix="kova-eval-once-") as tmp:
            path = Path(tmp) / fixture
            path.write_text(source, encoding="utf-8", newline="\n")
            args = [KOVA, "test", path]
            if release:
                args.append("--release")
            result = subprocess.run(
                args, cwd=tmp, timeout=240, encoding="utf-8",
                env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT),
                         KOVA_STD_DIR=str(ROOT / "std"), KOVA_NO_CACHE="1"),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )

        output = result.stdout
        if failure:
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn(failure, output)
        else:
            self.assertEqual(result.returncode, 0, output)
            self.assertIn("[PASS] " + test_name, output)
        return output

    def test_inline_owned_string(self):
        # stderr is observable even when the assertion traps before returning.
        for release in (False, True):
            for coroutine in (False, True):
                for fail in (False, True):
                    with self.subTest(release=release, coroutine=coroutine, fail=fail):
                        log = self.run_case(
                            "owned.kova", release=release, coroutine=coroutine,
                            replace=('"expected"', '"wrong"') if fail else None,
                            failure='assertion failed: "expected" != "wrong"' if fail else None,
                        )
                        events = [line for line in log.splitlines() if line.startswith("event ")]
                        expected = ["event move", "event eval", "event drop"]
                        if not fail:
                            expected.append("event done")
                        self.assertEqual(events, expected, log)

    def test_direct_operands(self):
        # Count each operand on stderr, including paths that never return.
        lhs, rhs, done = "event drop lhs", "event drop rhs", "event done"
        cases = {
            "pass": (None, [rhs, lhs, done]),
            "fresh": (None, [rhs, lhs, done]),
            "mixed": (None, [lhs, done, rhs]),
            "fail": ("assertion failed: left != right", [rhs, lhs]),
            "borrow": (None, [done, rhs, lhs]),
            "panic": ("rhs panic", ["event panic", lhs]),
            "early": (None, ["event return", lhs]),
        }
        self.check_operand_cases("direct.kova", cases)

    def test_fresh_generic_operands(self):
        # No local of this type can prime the destructor cache before assert_eq.
        for release in (False, True):
            for coroutine in (False, True):
                with self.subTest(release=release, coroutine=coroutine):
                    log = self.run_case("generic.kova", release=release, coroutine=coroutine)
                    events = [line for line in log.splitlines() if line.startswith("event ")]
                    self.assertEqual(events, ["event drop", "event drop", "event done"], log)

    def test_moved_wrapper_operands(self):
        lhs = ["event lhs second", "event lhs first"]
        rhs = ["event rhs second", "event rhs first"]
        cases = {
            "pass": (None, rhs + lhs + ["event done"]),
            "fail": ("assertion failed: left != right", rhs + lhs),
            "early": (None, ["event return"] + lhs),
            "panic": ("rhs panic", ["event panic"] + lhs),
        }
        self.check_operand_cases("wrapper.kova", cases)

    def check_operand_cases(self, fixture, cases):
        for release in (False, True):
            for coroutine in (False, True):
                for mode, (failure, expected) in cases.items():
                    with self.subTest(release=release, coroutine=coroutine, mode=mode):
                        log = self.run_case(
                            fixture, release=release, coroutine=coroutine,
                            replace=('let mode = "pass"', f'let mode = "{mode}"'),
                            failure=failure,
                        )
                        events = [line for line in log.splitlines() if line.startswith("event ")]
                        self.assertEqual(events, expected, log)

    def test_operand_order_and_views(self):
        for release in (False, True):
            for coroutine in (False, True):
                with self.subTest(release=release, coroutine=coroutine):
                    self.run_case("operands.kova", release=release, coroutine=coroutine)


if __name__ == "__main__":
    unittest.main()
