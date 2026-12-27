"""KOV-2098: O(1) consuming Vec iterator construction and exact cleanup."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
PROBE = ROOT / "tests" / "kov2098" / "vec_into_iter_o1_probe.kova"

EXPECTED = """\
copy,total=1024,yielded=1024,allocations=0,backing_live=0
construction_cost,total=1024,allocations=0,payload_moves=0,payload_drops=0
scenario,full,total=1024,yielded=1024,consumer_drops=1024,iterator_drops=0,backing_live=0
drop_cost,full,unconsumed=0,drop_calls=0
scenario,take0,total=1024,yielded=0,consumer_drops=0,iterator_drops=1024,backing_live=0
drop_cost,take0,unconsumed=1024,drop_calls=1024
scenario,early,total=1024,yielded=10,consumer_drops=10,iterator_drops=1014,backing_live=0
drop_cost,early,unconsumed=1014,drop_calls=1014
scenario,callback_error,total=1024,yielded=10,consumer_drops=10,iterator_drops=1014,backing_live=0
drop_cost,callback_error,unconsumed=1014,drop_calls=1014
scenario,allocating_drop,total=4,yielded=2,consumer_drops=2,iterator_drops=2,backing_live=0
drop_cost,allocating_drop,unconsumed=2,drop_calls=2
scenario,direct_owner,total=4,yielded=1,consumer_drops=1,iterator_drops=3,backing_live=0
drop_cost,direct_owner,unconsumed=3,drop_calls=3
scenario,drop_order,yielded=1,consumer_drops=1,iterator_drops=3,order=0,1,2,3,backing_live=0
"""


def compiler_env():
    env = dict(os.environ)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    return env


class VecIntoIterO1(unittest.TestCase):
    def test_executable_output_and_drop_accounting(self):
        result = subprocess.run(
            [str(KOVA), "run", str(PROBE)],
            cwd=ROOT,
            env=compiler_env(),
            capture_output=True,
            text=True,
            encoding="utf8",
            timeout=240,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stdout, EXPECTED)

    def test_construction_is_owner_handoff_without_reverse(self):
        core = (ROOT / "std" / "iter" / "generic" / "core.kova").read_text(encoding="utf8")
        vec = (ROOT / "std" / "collections" / "vec.kova").read_text(encoding="utf8")
        from_vec_start = core.index("pub fn from_vec")
        from_vec = core[from_vec_start : core.index("\n}", from_vec_start) + 2]
        self.assertNotIn("reverse()", from_vec)
        self.assertIn("values.__into_iter_owner()", from_vec)
        owner_start = vec.index("pub fn __into_iter_owner")
        owner = vec[owner_start : vec.index("\n    }", owner_start) + 6]
        self.assertNotIn("reverse", owner)
        self.assertNotIn("alloc", owner)
        self.assertNotIn("clone", owner)
        self.assertIn("let Vec { data: data, count: count, tagged: tagged } = move self", owner)
        self.assertIn("head: 0", owner)
        self.assertIn("tail: count", owner)
        self.assertIn("@internal\n@unique\npub struct VecIterOwner[T]", vec)
        self.assertIn("impl[T] Drop for VecIterOwner[T]", vec)
        take_next_start = vec.index("pub fn take_next")
        take_next_annotations = vec[vec.rfind("\n\n", 0, take_next_start) : take_next_start]
        self.assertNotIn("@no_alloc", take_next_annotations)
        self.assertIn("@no_suspend", take_next_annotations)
        remaining_start = vec.index("pub fn remaining")
        remaining_annotations = vec[vec.rfind("\n\n", 0, remaining_start) : remaining_start]
        self.assertIn("@no_alloc", remaining_annotations)
        owner_drop_start = vec.index("impl[T] Drop for VecIterOwner[T]")
        owner_drop = vec[owner_drop_start : vec.index("\n}\n", owner_drop_start) + 3]
        self.assertIn("while cursor < tail", owner_drop)
        self.assertNotIn("cursor -= 1", owner_drop)
        self.assertIn("buffer_destroy(data, tagged, contiguous_align[T]())", owner_drop)
        self.assertNotIn("impl[T] Drop for VecIntoIter[T]", core)

    def test_internal_handoff_is_not_public_query_surface(self):
        with tempfile.TemporaryDirectory(prefix="kov2098-internal-") as directory:
            out = Path(directory) / "std_query.index"
            examples = Path(directory) / "std_query_examples.kova"
            result = subprocess.run(
                [
                    str(KOVA),
                    "query",
                    "--reindex",
                    "--root",
                    str(ROOT),
                    "--out",
                    str(out),
                    "--doc-examples",
                    str(examples),
                ],
                cwd=ROOT,
                env=compiler_env(),
                capture_output=True,
                text=True,
                encoding="utf8",
                timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            index = out.read_bytes()
            self.assertIn(b"std.collections.Vec.push", index)
            self.assertNotIn(b"__into_iter_owner", index)
            self.assertNotIn(b"VecIterOwner", index)

    def test_registration_and_lf_fingerprints(self):
        registration = (ROOT / "cmake" / "KovaTestRegistration.cmake").read_text(encoding="utf8")
        suites = (ROOT / "cmake" / "KovaTestSuites.cmake").read_text(encoding="utf8")
        self.assertIn("kova_kov2098_vec_into_iter_o1", registration)
        self.assertIn("tests/kov2098/vec_into_iter_o1_probe.kova", registration)
        self.assertIn("kova_kov2098_vec_into_iter_o1", suites)
        self.assertIn("tests/cli/test_kov2098_vec_into_iter_o1.py", suites)

        fingerprints = self.git_blob("compiler/query_fingerprints.kova")
        if fingerprints is not None:
            self.assertNotIn(b"\r", fingerprints)
        for path in (
            ROOT / "std" / "collections" / "vec.kova",
            ROOT / "std" / "iter" / "generic" / "core.kova",
            PROBE,
            Path(__file__),
        ):
            blob = self.git_blob(path.relative_to(ROOT).as_posix())
            if blob is not None:
                self.assertNotIn(b"\r", blob, path)

    @staticmethod
    def git_blob(relpath):
        probe = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if probe.returncode != 0 or probe.stdout.strip() != "true":
            return None
        blob = subprocess.run(
            ["git", "show", f"HEAD:{relpath}"],
            cwd=ROOT,
            capture_output=True,
            timeout=30,
        )
        if blob.returncode != 0:
            raise AssertionError(
                f"git show HEAD:{relpath} failed: {blob.stderr.decode('utf8', 'replace')}"
            )
        return blob.stdout


if __name__ == "__main__":
    unittest.main()
