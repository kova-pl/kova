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
        self.assertIn("@doc(hidden)\n    @internal\n    pub fn __into_iter_owner", vec)
        self.assertIn("@internal\n@unique\npub struct VecIterOwner[T]", vec)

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

        fingerprints = (ROOT / "compiler" / "query_fingerprints.kova").read_bytes()
        self.assertNotIn(b"\r", fingerprints)
        for path in (
            ROOT / "std" / "collections" / "vec.kova",
            ROOT / "std" / "iter" / "generic" / "core.kova",
            PROBE,
            Path(__file__),
        ):
            self.assertNotIn(b"\r", path.read_bytes(), path)


if __name__ == "__main__":
    unittest.main()
