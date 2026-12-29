"""End-to-end tests for stackless coroutine activation storage."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel/kova")).resolve()


def run(*args):
    result = subprocess.run(
        args, cwd=ROOT, env=dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KOVA_CGU_JOBS="2"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", timeout=240,
    )
    if result.returncode:
        raise AssertionError(
            f"{args} exited with {result.returncode}\n{result.stdout[-2000:]}\n{result.stderr[-4000:]}"
        )
    return result.stdout


def build(source, output, *flags):
    run(KOVA, "build", source, "--coro-mode=stackless", "--opt=0", "--verify-llvm",
        *flags, "-o", output)


class FrameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "frames"
            source = HERE / "frames.kova"
            build(source, exe)
            run(exe)
            llvm = exe.with_suffix(".ll")
            build(source, llvm, "--emit-llvm")
            cls.ir = llvm.read_text(encoding="utf-8")

    def body(self, name, entry):
        symbol = re.escape(f'@"kova_fn_vt_frames__{name}$sl_{entry}"')
        match = re.search(rf"^define [^\n]*{symbol}\(.*?^}}", self.ir, re.M | re.S)
        self.assertIsNotNone(match, f"missing {name}$sl_{entry}")
        return match.group()

    def frame_size(self, name):
        # Measure actual arena reservations, including the header and alignment.
        sizes = re.findall(r"@keel_task_frame_alloc\(ptr [^,]+, i64 (\d+),", self.body(name, "init"))
        self.assertEqual(len(sizes), 1, name)
        return int(sizes[0])

    def test_disjoint_branches(self):
        largest = self.frame_size("largest")
        self.assertEqual(largest, self.frame_size("baseline") + 512 * 8)
        for name in ("branches", "matched"):
            with self.subTest(name=name):
                self.assertEqual(self.frame_size(name), largest)

    def test_dead_before_suspend(self):
        self.assertIn("alloca [512 x i64]", self.body("scratch", "resume"))
        self.assertEqual(self.frame_size("scratch"), self.frame_size("baseline"))

    def test_static_children_use_parent_storage(self):
        resume = self.body("parent", "resume")
        self.assertEqual(resume.count('__child$sl_init_in_place"('), 2)
        self.assertNotIn('__child$sl_init"(', resume)
        # The yield primitive itself owns a separate runtime frame. Only the
        # child activation must avoid the arena on both calls.
        self.assertNotIn("@keel_task_frame_alloc", resume)
        self.assertNotIn("@keel_task_frame_alloc", self.body("child", "init_in_place"))
        self.assertGreaterEqual(self.frame_size("parent"),
                                self.frame_size("baseline") + self.frame_size("child"))

    def test_recursive_child_uses_arena(self):
        # The native fixture also checks the result after unwinding 4096 frames.
        resume = self.body("recursive", "resume")
        self.assertIn('__recursive$sl_init"(', resume)
        self.assertNotIn("__recursive$sl_init_in_place", resume)
        self.assertGreater(self.frame_size("recursive"), 0)


if __name__ == "__main__":
    unittest.main()
