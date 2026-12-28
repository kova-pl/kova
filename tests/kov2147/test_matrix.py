"""KOV-2147 · MVS same-source snapshot observation matrix (standalone baseline).

Drives a supplied Kova compiler over the fixtures in ``tests/kov2147/fixtures`` and
compares live ``run``/``check`` results with ``tests/kov2147/baseline.json``.

``baseline.json`` separates, for every row:
  * ``existing_assertion``   — the legacy verdict already pinned by
    ``tests/cli/test_call_site_exclusivity.py`` / ``tests/stage1_conformance/r35_call_borrow_test.kova``
  * ``r26_target_verdict``   — the desired MVS behaviour
  * ``live_observed``        — what the supplied compiler actually did

KOV-2149 keeps both historical gap observations intact. The live compiler
must now snapshot the plain Copy value and still reject the mutable view.

Usage (worktree root):
    python -B tests/kov2147/test_matrix.py <path/to/kova.exe>
    KOVA_BIN=<path> python -B -m unittest -v tests/kov2147/test_matrix.py
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DATA = json.loads((HERE / "baseline.json").read_text(encoding="utf8"))

# SDK bin directory that provides the platform linker/assembler; prepended to PATH.
SDK_BIN = Path(os.environ.get(
    "KOV2147_SDK_BIN", "C:/Users/jihua/kova-ci-parity-1091cec1/keel-llvm-sdk/bin"))


def compiler_from_argv():
    if __name__ == "__main__":
        for arg in list(sys.argv[1:]):
            candidate = Path(arg)
            if candidate.is_file():
                sys.argv.remove(arg)
                return candidate.resolve()
    value = os.environ.get("KOVA_BIN")
    if value:
        return Path(value).resolve()
    return None


COMPILER = compiler_from_argv()


def augmented_env():
    env = os.environ.copy()
    if SDK_BIN.is_dir():
        env["PATH"] = str(SDK_BIN) + os.pathsep + env.get("PATH", "")
    std = ROOT / "std"
    env.setdefault("KOVA_STD_DIR", str(std))
    env.setdefault("KEEL_STD_DIR", str(std))
    env.setdefault("KOVA_SOURCE_ROOT", str(ROOT))
    env.setdefault("KEEL_FRONTEND_CACHE", "0")
    return env


def normalize(text):
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


class SnapshotMatrix(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        if COMPILER is None or not COMPILER.is_file():
            raise unittest.SkipTest("no Kova compiler: pass one as argv or set KOVA_BIN")
        cls.compiler = Path(COMPILER)
        cls.env = augmented_env()
        cls.matrix = DATA["matrix"]
        cls.fixtures = sorted(p.name for p in (HERE / "fixtures").glob("*.kova"))
        # Every fixture on disk must be represented, and vice versa.
        referenced = {Path(row["fixture"]).name for row in cls.matrix.values()}
        if referenced ^ set(cls.fixtures):
            raise AssertionError(f"baseline/fixture drift: {referenced ^ set(cls.fixtures)}")

    def invoke(self, *args):
        return subprocess.run(
            [str(self.compiler), *args],
            cwd=str(HERE),
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf8",
            errors="replace",
            timeout=180,
        )

    def fixture(self, row):
        return str(HERE / row["fixture"])

    def check_positive(self, name, row, expected=None):
        observed = expected if expected is not None else row["live_observed"]
        self.assertEqual(observed["mode"], "run", f"{name}: positives must be observed via run")
        run = self.invoke("run", self.fixture(row))
        self.assertEqual(run.returncode, 0, f"{name}: run failed\n{run.stdout}\n{run.stderr}")
        lines = [line for line in normalize(run.stdout).split("\n") if line]
        self.assertEqual(lines, observed["steps"],
                         f"{name}: live stdout != pinned observation\nstdout={run.stdout}")
        # A second, independent check must also accept the program.
        chk = self.invoke("check", self.fixture(row))
        self.assertEqual(chk.returncode, 0, f"{name}: check failed\n{chk.stdout}\n{chk.stderr}")

    def check_rejection(self, name, row):
        observed = row["live_observed"]
        self.assertEqual(observed["mode"], "check", f"{name}: rejections are compile-only (check)")
        chk = self.invoke("check", "--format=json", self.fixture(row))
        self.assertEqual(chk.returncode, observed.get("exit", 1),
                         f"{name}: expected exit {observed.get('exit', 1)}\n{chk.stdout}\n{chk.stderr}")
        report = json.loads(chk.stdout)
        target, = [t for t in report["targets"] if Path(t["path"]).name == Path(row["fixture"]).name]
        # Single-file reports have no "status"; multi-file reports say "fail". Accept both.
        if "status" in target:
            self.assertEqual(target["status"], "fail", f"{name}: expected a failing target")
        self.assertTrue(target["diagnostics"], f"{name}: expected at least one diagnostic")
        actual = [(d["code"], d["message"]) for d in target["diagnostics"]]
        expected = [(d["code"], d["message"]) for d in observed["diagnostics"]]
        self.assertEqual(actual, expected, f"{name}: diagnostics drift\n{actual}")
        # Every diagnostic must be a real error, never a warning masquerading as a rejection.
        for diag in target["diagnostics"]:
            self.assertEqual(diag["severity"], "error", f"{name}: non-error diagnostic {diag}")

    def run_row(self, name):
        row = self.matrix[name]
        if name == "gap_implicit24":
            self.assertTrue(row["pins_gap"])
            self.assertEqual(row["live_observed"]["diagnostics"][0]["code"], "E0944")
            self.check_positive(name, row, {"mode": "run", "steps": ["7", "9", "11"]})
        elif row["kind"] == "positive":
            self.check_positive(name, row)
        else:
            self.check_rejection(name, row)
        # Provenance: every row must name its legacy verdict and its target verdict separately.
        self.assertTrue(row.get("existing_assertion"), f"{name}: missing existing_assertion")
        self.assertTrue(row.get("r26_target_verdict"), f"{name}: missing r26_target_verdict")
        if row.get("pins_gap"):
            self.assertIn("NOT observed", row["r26_target_verdict"], f"{name}: a gap must not assert the target")
            self.assertTrue(row.get("gap"), f"{name}: a pinned gap must explain itself")

    # ── matrix rows ──────────────────────────────────────────────────────────
    def test_argument_orders(self):
        for name in ("orders_mut_first", "orders_snapshot_first", "method_receiver"):
            with self.subTest(row=name):
                self.run_row(name)

    def test_copy_and_move_forms(self):
        for name in ("ordinary_copy", "move_copy", "move_mut_local_write"):
            with self.subTest(row=name):
                self.run_row(name)

    def test_concrete_sizes(self):
        for name in ("copy16", "copy16_reversed", "move24", "move_1mib"):
            with self.subTest(row=name):
                self.run_row(name)

    def test_sequencing(self):
        self.run_row("early_snapshot_side_effects")

    def test_required_rejections(self):
        for name in ("reject_unique_same_source", "reject_double_mut",
                     "reject_invalidated_view", "reject_local_projection_escape"):
            with self.subTest(row=name):
                self.run_row(name)

    def test_cross_check_controls(self):
        for name in ("legacy_pair_positive", "legacy_r35_scalar",
                     "legacy_large_negative", "legacy_unique_negative"):
            with self.subTest(row=name):
                self.run_row(name)

    def test_observed_gaps_are_pinned_not_faked(self):
        for name in ("gap_implicit24", "gap_implicit_1mib"):
            with self.subTest(row=name):
                self.run_row(name)

    # ── structural guards ────────────────────────────────────────────────────
    def test_every_required_case_is_present(self):
        required = {
            "argument_order": {"orders_mut_first", "orders_snapshot_first"},
            "receiver": {"method_receiver"},
            "copy_form": {"ordinary_copy", "move_copy"},
            "move_form": {"move_mut_local_write"},
            "size": {"copy16", "copy16_reversed", "move24", "move_1mib"},
            "sequencing": {"early_snapshot_side_effects"},
            "rejection": {"reject_unique_same_source", "reject_double_mut",
                          "reject_invalidated_view", "reject_local_projection_escape"},
            "gap": {"gap_implicit24", "gap_implicit_1mib"},
            "cross_check": {"legacy_pair_positive", "legacy_r35_scalar",
                            "legacy_large_negative", "legacy_unique_negative"},
        }
        for category, names in required.items():
            with self.subTest(category=category):
                present = {k for k, row in self.matrix.items() if row["category"] == category}
                self.assertTrue(names <= present, f"{category}: missing {names - present}")

    def test_cross_check_sources_are_real(self):
        for rel in DATA["cross_check_sources"]:
            with self.subTest(source=rel):
                self.assertTrue((ROOT / rel).is_file(), f"missing cross-check source {rel}")

    def test_no_production_edits(self):
        # This ticket is baseline/fixtures/matrix only: protected trees must have no diff.
        protected = ["compiler", "std", "runtime", "sdk"]
        result = subprocess.run(
            ["git", "status", "--porcelain=v1", "--", *protected],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf8")
        self.assertEqual(normalize(result.stdout), "",
                         f"production trees changed: {result.stdout}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
