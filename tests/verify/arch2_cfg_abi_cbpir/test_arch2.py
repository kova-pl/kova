"""Arch-2 compiler contracts and cross-CGU calling convention regressions."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("KOVA_SOURCE_ROOT", HERE.parents[2])).resolve()
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class Arch2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="arch2-")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.env = dict(
            os.environ,
            KOVA_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=os.environ.get("KOVA_STD_DIR", str(ROOT / "std")),
            KOVA_NO_CACHE="1",
            KEEL_NO_CACHE="1",
        )

    def command(self, *args, expect_failure=False, **env):
        with (self.work / "command.log").open("w+", encoding="utf-8", newline="\n") as log:
            result = subprocess.run(
                args, cwd=ROOT, env={**self.env, **env}, timeout=240,
                stdout=log, stderr=subprocess.STDOUT,
            )
            log.seek(0)
            output = log.read()
        if expect_failure:
            self.assertGreater(result.returncode, 0, f"{args}\n{output}")
        else:
            self.assertEqual(result.returncode, 0, f"{args}\n{output}")
        return output

    def run_suite(self, name, *cases):
        output = self.command(KOVA, "test", HERE / f"{name}.kova")
        for case in cases:
            self.assertIn(f"[PASS] {case}", output)

    def test_abi_table(self):
        self.run_suite("abi", "test_profiles", "test_private_aggregate")

    def test_stackless_thunks(self):
        self.run_suite("thunk", "test_thunks")

    def test_place_state(self):
        self.run_suite("cfg", "test_edges", "test_transfers")

    def test_loop_defer(self):
        self.run_suite("loop_defer", "test_loop_defer", "test_try_success", "test_try_assignment")

    def test_loop_errdefer_moved(self):
        for edge in ("break", "continue"):
            with self.subTest(edge=edge):
                output = self.command(
                    KOVA, "check", HERE / f"errdefer_{edge}.kova", expect_failure=True,
                )
                self.assertIn("error[E0208]", output)
                self.assertIn("use of moved field `value`", output)
                self.assertIn("errdefer { print_i64(item.value) }", output)

    def test_cleanup_metadata(self):
        self.run_suite("metadata", "test_metadata", "test_rebind", "test_contradictions",
                       "test_missing_guard", "test_copied_guard", "test_result_guard", "test_call_rebind",
                       "test_false_payload", "test_spawn_cleanup", "test_early_call_operand")

    def run_cleanup(self, name):
        exe = self.work / (name + (".exe" if os.name == "nt" else ""))
        self.command(
            KOVA, "build", HERE / f"{name}.kova", "--backend=llvm", "--verify-llvm",
            "-O0", "-o", exe, KOVA_CLEANUP_VERIFY="1",
        )
        return self.command(exe)

    def test_explicit_root_drop(self):
        self.assertEqual(self.run_cleanup("root_drop").split(), ["1", "2"])

    def test_guarded_field_replace(self):
        self.run_cleanup("field_replace")

    def run_multi_cgu(self, name):
        exe = self.work / (name + (".exe" if os.name == "nt" else ""))
        trace = self.command(
            KOVA, "build", HERE / f"{name}.kova", "--backend=llvm", "--verify-llvm",
            "--coro-mode=stackless", "-O0", "-o", exe,
            KOVA_CGU_COUNT="4", KEEL_CGU_COUNT="4", KOVA_DIRECT_TRACE="1",
        )
        # The package builder lowers each shard as a separate LLVM module.
        # Count only this fixture's objects, excluding std dependencies.
        emitted = trace.count(f"kova cgu emit pkg=arch2_{name} backend=llvm ")
        self.assertGreaterEqual(emitted, 2, trace)
        self.command(exe)

    def test_vec_aggregate(self):
        self.run_multi_cgu("aggregate")

    def test_indirect_send_result(self):
        self.run_multi_cgu("send_result")
