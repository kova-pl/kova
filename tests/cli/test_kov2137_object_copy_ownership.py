"""KOV-2137 fixture-only ownership baseline test."""

from __future__ import annotations

import json
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "tools/baselines/object-copy-ownership"
DEFAULT_KOVA = Path(r"C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe")
BASELINE_COMMIT = "729c4aa8bc315dd7d6f0a166f6dbfbb56e74ac38"
# The pinned sanitizer aborts the nested-clone probe on several platforms. Accept
# POSIX signal exits (128 + SIGTRAP/SIGABRT/SIGBUS/SIGSEGV), the matching negative
# codes (Python reports -signal when the child itself is signalled), and Windows
# STATUS_HEAP_CORRUPTION (0xC0000374).
CRASH_STATUSES = {133, 134, 138, 139, -5, -6, -10, -11, 3221226356}
TRAIN_E_PATHS = [
    Path(__file__).resolve(),
    *sorted(path for path in PACKAGE.rglob("*") if path.is_file()),
    ROOT / "tests/kov2147/test_matrix.py",
    ROOT / "tests/cli/resource-facts-identity/test_source_graph.py",
    ROOT / "tests/cli/test_kov1978_nested_invariant_coverage.py",
]
SCAN_PATHS = [
    *TRAIN_E_PATHS,
    ROOT / "tools/baselines/resource-facts-identity/source_graph.py",
]


def _load_runner():
    spec = importlib.util.spec_from_file_location(
        "kov2137_object_copy_ownership_runner", PACKAGE / "run.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _has_revision(revision: str) -> bool:
    return (
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", revision],
            cwd=ROOT,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _has_merge_base(base: str) -> bool:
    return (
        subprocess.run(
            ["git", "merge-base", base, "HEAD"],
            cwd=ROOT,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _changed_files(base: str) -> list[str] | None:
    # KOV-2137 ships its baseline on `main`; this guard inspects that landed
    # change. `HEAD` now also carries unrelated branches (e.g. a stacked PR that
    # fixes compiler bugs), so `base...HEAD` would mis-attribute their edits.
    # Compare the incoming `base` history directly and skip when unavailable,
    # matching the shallow `actions/checkout` behavior in CI.
    if not _has_revision(base):
        return None
    merge_base = subprocess.run(
        ["git", "merge-base", base, "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if merge_base.returncode != 0:
        return None
    range_start = merge_base.stdout.strip()
    if not range_start or not _has_revision(range_start):
        return None
    # A shallow `merge_group` fetch can leave `origin/main` resolvable while no
    # parent commit exists; `git diff merge-base..base` then exits 128.
    try:
        out = subprocess.check_output(
            ["git", "diff", "--name-only", f"{range_start}..{base}"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError:
        return None
    return out.splitlines()


class ObjectCopyOwnership(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kova = Path(os.environ.get("KOVA_BIN", DEFAULT_KOVA))
        cls.result = subprocess.run(
            [sys.executable, "-B", str(PACKAGE / "run.py"), "--kovabin", str(cls.kova)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
        cls.report = json.loads((PACKAGE / "report.json").read_text(encoding="utf-8"))

    def test_envelope(self):
        schema = json.loads((PACKAGE / "schema-v1.json").read_text(encoding="utf-8"))
        self.assertEqual(set(self.report), set(schema["required"]))
        self.assertEqual(self.report["schema_version"], 1)
        self.assertEqual(self.report["artifact_id"], "object-copy-ownership")
        self.assertEqual(self.report["commit"], BASELINE_COMMIT)
        self.assertEqual(self.report["targets_checked"], ["native"])
        self.assertIsInstance(self.report["uncovered_items"], list)
        self.assertIn("Vec.clone copyability enforcement", self.report["uncovered_items"])

    def test_required_cases(self):
        names = {row["case"] for row in self.report["records"]}
        self.assertEqual(
            names,
            {
                "small_value_int",
                "fixed_array_1mib",
                "unique_field",
                "drop_type",
                "option_result",
                "shared_exclusive_view",
                "view_exclusive_mismatch",
                "vec_int_clone",
                "vec_file_clone",
                "nested_vec_clone",
                "map_move",
                "set_move",
                "shell_16b_identical_capabilities",
                "shell_32b_identical_capabilities",
            },
        )

    def test_all_rows_honestly_pass(self):
        self.assertEqual(len(self.report["records"]), 14)
        for row in self.report["records"]:
            with self.subTest(case=row["case"]):
                self.assertIs(row["passed"], True, row)
                self.assertIn("source_after_assignment", row)
                self.assertIn("clone_allowed", row)
                self.assertIn("owner_after_failure", row)
                self.assertIn("drop_sequence", row)
                self.assertIn("observed", row)
                self.assertIn("check_rc", row["observed"])
                self.assertIn("run_rc", row["observed"])
        self.assertEqual(self.result.returncode, 0, self.result.stderr + self.result.stdout)

    def test_clone_boundary_is_observed_not_invented(self):
        rows = {row["case"]: row for row in self.report["records"]}
        self.assertIs(rows["vec_int_clone"]["clone_allowed"], True)
        self.assertEqual(rows["vec_int_clone"]["observed"]["stdout"], "1 1\n")
        self.assertIs(rows["vec_file_clone"]["clone_allowed"], True)
        self.assertEqual(rows["vec_file_clone"]["observed"]["check_rc"], 0)
        self.assertIsNone(rows["vec_file_clone"]["observed"]["run_rc"])
        self.assertIn(rows["nested_vec_clone"]["observed"]["run_rc"], CRASH_STATUSES)
        self.assertTrue(
            _load_runner()._crash_stdout(rows["nested_vec_clone"]["observed"]["stdout"]),
            rows["nested_vec_clone"]["observed"]["stdout"],
        )
        self.assertEqual(rows["unique_field"]["observed"]["diagnostics"][0]["code"], "E0208")
        self.assertEqual(rows["map_move"]["observed"]["diagnostics"][0]["code"], "E0208")
        self.assertEqual(rows["set_move"]["observed"]["diagnostics"][0]["code"], "E0208")
        self.assertEqual(rows["drop_type"]["observed"]["stdout"], "moved\ndrop5\ndone\n")
        self.assertEqual(
            rows["shell_16b_identical_capabilities"]["observed"]["stdout"],
            "size 16\ndrop1\n",
        )
        self.assertEqual(
            rows["shell_32b_identical_capabilities"]["observed"]["stdout"],
            "size 32\ndrop2\n",
        )
        view = rows["view_exclusive_mismatch"]["observed"]
        self.assertEqual(view["check_rc"], 1)
        self.assertEqual(view["run_rc"], 1)
        self.assertEqual([d["code"] for d in view["diagnostics"]], ["E0202"])
        self.assertIn("expects `[]mut i64`, got `[]i64`", view["stdout"])

    def test_view_lowering_failure_accepts_linux_payload(self):
        runner = _load_runner()
        linux_observed = {
            "check_rc": 0,
            "diagnostics": [],
            "run_rc": 1,
            "stdout": (
                "[stderr]\nkova: error: lower CBPIR to LLVM IR (bridge status 4): "
                "Call parameter type does not match function signature!\n"
                "  %41 = extractvalue { ptr, i64 } %36, 1, !dbg !20\n"
                " ptr  %44 = call ptr %40(i64 %41, ptr %\"$ctx.1\", "
                "{ ptr, i64 } %38, ptr %39) #7, !dbg !20\n\n"
            ),
        }
        row = runner._row(
            "view_exclusive_mismatch",
            "view",
            "tools/baselines/object-copy-ownership/fixtures/view_exclusive_mismatch.kova",
            {
                "source_after_assignment": "shared_borrow_blocks_exclusive_borrow",
                "clone_allowed": False,
                "owner_after_failure": "original_owner",
                "drop_sequence": "no_owner_drop_for_view",
            },
            runner._expected(
                0,
                runner._nonzero_run_rc,
                runner._contains_all(
                    "lower CBPIR to LLVM IR",
                    "Call parameter type does not match function signature",
                ),
                [],
            ),
            linux_observed,
            "overlapping shared/exclusive borrows must be rejected before lowering",
            "check accepts two arr[..] borrows; run fails in CBPIR->LLVM lowering",
            "missing earlier borrow-conflict diagnostic",
        )
        self.assertIs(row["passed"], True, row)

    def test_zero_conflict_markers_and_no_production_edits(self):
        for path in SCAN_PATHS:
            text = path.read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("<" * 7, text, path)
            self.assertNotIn(">" * 7, text, path)
            self.assertNotIn("=" * 7, text, path)

        base = "origin/main"
        if not _has_revision(base):
            self.skipTest("origin/main is unavailable in this shallow checkout")
        if not _has_merge_base(base):
            self.skipTest(
                "origin/main shares no merge base with HEAD (shallow merge_group checkout)"
            )
        diff = _changed_files(base)
        if diff is None:
            self.skipTest("git diff against origin/main is unavailable in this checkout")
        self.assertFalse(
            [path for path in diff if path.startswith(("compiler/", "std/", "runtime/"))],
            diff,
        )
        for path in diff:
            text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("<" * 7, text, path)
            self.assertNotIn(">" * 7, text, path)
            self.assertNotIn("=" * 7, text, path)


if __name__ == "__main__":
    unittest.main()
