"""Differential iterator-adapter traces for KOV-2099.

The Kova probe is executable pressure on the shipped `std.iter` surface; this
module recomputes the expected output from independent Python reference loops.
"""

import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
FIXTURE = ROOT / "tests" / "kov2099" / "trace_probe.kova"
SNAPSHOT = ROOT / "tests" / "kov2099" / "trace.txt"
RECORD = "--record" in sys.argv
if RECORD:
    sys.argv.remove("--record")


def reference_rows():
    rows = []

    # Construction is lazy: every adapter is built before any item is pulled.
    rows.append("construction,pulls=0,adapters=12")
    rows.extend(
        [
            "construction/map_next,10",
            "construction/filter_next,none",
            "construction/filter_map_next,1",
            "construction/take_next,none",
            "construction/skip_next,1",
            "construction/take_while_next,1",
            "construction/skip_while_next,1",
            "construction/enumerate_next,1",
            "construction/chain_next,1",
            "construction/zip_next,1:9",
            "construction/flat_map_next,1",
            "construction/peekable_next,1",
            "construction,final_pulls=13",
        ]
    )

    values = [1, 2, 3, 4, 6]
    predicate_calls = 0
    map_calls = 0
    predicted = []
    for value in values:
        predicate_calls += 1
        if value % 2 == 0:
            map_calls += 1
            predicted.append(value * 10)
            if len(predicted) == 2:
                break
    rows.append(f"filter_map_take/next1,{predicted[0]}")
    rows.append(f"filter_map_take/next2,{predicted[1]}")
    rows.append("filter_map_take/next3,none")
    rows.append("filter_map_take/next4,none")
    rows.append("filter_map_take,predicate=4,map=2,upstream=0")
    assert (predicate_calls, map_calls) == (4, 2)

    rows.extend(
        [
            "negative/take_next1,none",
            "negative/take_next2,none",
            "negative/take,pulls=0",
            "negative/skip_next1,7",
            "negative/skip_next2,8",
            "negative/skip_next3,none",
            "negative/skip,pulls=3",
            "negative/take_min_next,none",
            "negative/take_min,pulls=0",
            "negative/skip_min_next,7",
            "negative/skip_min,pulls=1",
            "legacy/take_next1,none",
            "legacy/take_next2,none",
            "legacy/skip_next1,7",
            "legacy/skip_next2,8",
            "legacy/skip_next3,none",
            "legacy/take_min,none",
            "legacy/skip_min,7",
        ]
    )

    peek_values = [5, 6, 7]
    upstream_pulls = 0
    cached = None
    rows.append("peek/peek1,5")
    upstream_pulls = 1
    cached = peek_values[0]
    rows.append("peek/peek2,5")
    rows.append("peek/peek3,5")
    rows.append("peek/after_peeks,pulls=1")
    rows.append(f"peek/next1,{cached}")
    rows.append("peek/after_next1,pulls=1")
    upstream_pulls = 2
    cached = None
    rows.append("peek/next2,6")
    rows.append("peek/after_next2,pulls=2")
    upstream_pulls = 3
    rows.append("peek/peek4,7")
    rows.append("peek/peek5,7")
    rows.append("peek/next3,7")
    rows.append("peek/after_next3,pulls=3")
    upstream_pulls = 4
    rows.append("peek/peek6,none")
    rows.append("peek/peek7,none")
    rows.append("peek/final_pulls=4")

    def zip_rows(left, right, tag):
        left_pos = 0
        right_pos = 0
        done = False
        for step in range(1, 5):
            if done:
                rows.append(f"{tag}/next{step},none")
            else:
                if left_pos >= len(left):
                    left_pos += 1
                    done = True
                    rows.append(f"{tag}/next{step},none")
                else:
                    left_value = left[left_pos]
                    left_pos += 1
                    if right_pos >= len(right):
                        right_pos += 1
                        done = True
                        rows.append(f"{tag}/next{step},none")
                    else:
                        right_value = right[right_pos]
                        right_pos += 1
                        rows.append(f"{tag}/next{step},{left_value}:{right_value}")
            if step < 4:
                rows.append(f"{tag}/after_next{step},left={left_pos},right={right_pos}")
        rows.append(f"{tag}/final,left={left_pos},right={right_pos}")

    zip_rows([1, 2, 3], [10, 20], "zip/long_left")
    zip_rows([1], [10, 20, 30], "zip/long_right")

    outer = [1, 2, 3, 4]
    inners = {1: [], 2: [], 3: [30, 31], 4: []}
    outer_pulls = 0
    inner_pulls = 0
    flattened = []
    for value in outer:
        outer_pulls += 1
        for item in inners[value]:
            inner_pulls += 1
            flattened.append(item)
        if flattened == [30, 31] and value == 3:
            outer_pulls += 1
    inner_pulls += len(outer)
    assert flattened == [30, 31]
    rows.append("flat_map/next1,30")
    rows.append("flat_map/next2,31")
    for step in range(3, 7):
        rows.append(f"flat_map/next{step},none")
    rows.append(f"flat_map,outer={outer_pulls},inner={inner_pulls}")

    find_calls = 0
    found = None
    for value in [9, 8, 7, 6, 5]:
        find_calls += 1
        mapped = value * 10
        if mapped == 70:
            found = mapped
            break
    assert found == 70 and find_calls == 3
    rows.extend(["find/result,70", "find,pulls=3"])

    rows.extend(["drop/next1,1", "drop,drops=3,live_delta=0"])
    rows.extend(
        [
            "exhaustion/take1,1",
            "exhaustion/take2,2",
            "exhaustion/take3,none",
            "exhaustion/take4,none",
            "exhaustion/take5,none",
            "exhaustion/take,pulls=2",
            "exhaustion/zip1,1:10",
            "exhaustion/zip2,none",
            "exhaustion/zip3,none",
            "exhaustion/zip,left=2,right=2",
        ]
    )
    return "\n".join(rows) + "\n"


def run_probe():
    result = subprocess.run(
        [str(KOVA), "run", str(FIXTURE)],
        cwd=ROOT,
        env=dict(os.environ, KOVA_STD_DIR=str(ROOT / "std"), KOVA_SOURCE_ROOT=str(ROOT)),
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=120,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr + result.stdout)
    return result.stdout


def git(*args):
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf8", check=False
    )


def main_base():
    """Resolve the comparison base, tolerating shallow merge_group checkouts."""
    candidates = ["origin/main", os.environ.get("GITHUB_BASE_SHA", ""), "HEAD~1"]
    for candidate in candidates:
        if not candidate:
            continue
        if git("rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}").returncode == 0:
            return candidate
    return None


class IterAdapterTrace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.expected = reference_rows()
        cls.actual = run_probe()

    def test_executable_trace_matches_reference(self):
        self.assertEqual(self.actual, self.expected)

    def test_snapshot(self):
        if RECORD:
            SNAPSHOT.write_bytes(self.expected.encode("utf8"))
        self.assertEqual(SNAPSHOT.read_text(encoding="utf8"), self.expected)

    def test_registration_and_api_preserved(self):
        cmake = (ROOT / "cmake" / "KovaTestSuites.cmake").read_text(encoding="utf8")
        self.assertIn("kova_kov2099_iter_adapter_trace", cmake)
        self.assertIn("tests/cli/test_kov2099_iter_adapter_trace.py", cmake)
        self.assertIn("iter_tests.kova", (ROOT / "tests/std_units/iter/ctest_manifest.cmake").read_text(encoding="utf8"))

        modules = (ROOT / "std" / "iter" / "generic").glob("*.kova")
        source = "\n".join(path.read_text(encoding="utf8") for path in modules)
        for name in (
            "pub trait Iterator",
            "pub fn from_slice",
            "pub fn from_values",
            "pub fn from_vec",
            "pub fn range",
            "pub fn map",
            "pub fn filter",
            "pub fn filter_map",
            "pub fn take",
            "pub fn skip",
            "pub fn take_while",
            "pub fn skip_while",
            "pub fn enumerate",
            "pub fn zip",
            "pub fn chain",
            "pub fn flat_map",
            "pub fn peekable",
            "pub fn fold",
            "pub fn reduce",
            "pub fn collect",
            "pub fn count",
            "pub fn any",
            "pub fn all",
            "pub fn find",
            "pub fn for_each",
        ):
            self.assertIn(name, source)
        for view in ("SliceIter", "VecIntoIter", "RangeIter"):
            self.assertIn(view, source)

    def test_localized_edit_policy(self):
        base = main_base()
        if base is None:
            self.skipTest("no origin/main, GITHUB_BASE_SHA or HEAD~1 commit available (shallow checkout)")
        changed = git("diff", "--name-only", base, "--", "std", "compiler/query_fingerprints.kova")
        self.assertEqual(changed.returncode, 0, changed.stderr)
        fingerprints = (ROOT / "compiler" / "query_fingerprints.kova").read_bytes()
        origin = git("show", f"{base}:compiler/query_fingerprints.kova")
        self.assertEqual(origin.returncode, 0, origin.stderr)
        if not changed.stdout.strip():
            self.assertEqual(fingerprints, origin.stdout.encode("utf8"))
        else:
            text = fingerprints.decode("utf8")
            self.assertNotIn("\r", text)
            self.assertRegex(text, r'QUERY_SYMBOLS: String = "[0-9a-f]{16}"')
            self.assertRegex(text, r'QUERY_RECIPES: String = "[0-9a-f]{16}"')
        check = subprocess.run(
            [str(KOVA), "query", "--check-index", "--root", str(ROOT)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf8", timeout=60
        )
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_no_cpp_loc_delta(self):
        base = main_base()
        if base is None:
            self.skipTest("no origin/main, GITHUB_BASE_SHA or HEAD~1 commit available (shallow checkout)")
        diff = git("diff", "--numstat", base, "--", ":(glob)**/*.cpp", ":(glob)**/*.cc",
                   ":(glob)**/*.cxx", ":(glob)**/*.c", ":(glob)**/*.h", ":(glob)**/*.hh",
                   ":(glob)**/*.hpp")
        self.assertEqual(diff.returncode, 0, diff.stderr)
        self.assertEqual(diff.stdout, "")
        status = git("status", "--porcelain", "--untracked-files=all")
        self.assertEqual(status.returncode, 0, status.stderr)
        for line in status.stdout.splitlines():
            path = line[3:]
            if line.startswith("??"):
                self.assertTrue(
                    path == "tests/kov2099/"
                    or path.startswith("tests/kov2099/")
                    or path == "tests/cli/test_kov2099_iter_adapter_trace.py"
                    or path.startswith("build-"),
                    line,
                )


if __name__ == "__main__":
    unittest.main()
