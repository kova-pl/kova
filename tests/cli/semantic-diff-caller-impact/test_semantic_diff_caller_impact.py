#!/usr/bin/env python3
"""KOV-1910: semantic diff to caller impact and migration.

Test/tooling only. Connects KOV-1909 classifications to public-summary and
workspace-index call sites, distinguishes definite / potential / unknown
impact, and refuses alias rewriting without proof. Also runs the R25
dual-version fixtures for a `@unique` field addition and a Copy array
enlargement.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
R25 = HERE / "r25"
MIGRATION = HERE / "migration"
TOOL = ROOT / "tools" / "baselines" / "semantic-diff-caller-impact" / "impact.py"
SURFACE_TOOL = ROOT / "tools" / "baselines" / "substitutability-semantic-diff" / "classify.py"
EXE = "kova.exe" if os.name == "nt" else "kova"


def load_impact():
    spec = importlib.util.spec_from_file_location("kov1910_impact", TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {TOOL}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


IMPACT = load_impact()


def load_surface():
    spec = importlib.util.spec_from_file_location("kov1909_surface", SURFACE_TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {SURFACE_TOOL}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SURFACE = load_surface()


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_kova() -> Path:
    candidates = []
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        candidates.append(Path(env_bin))
    candidates.extend([
        ROOT / "build" / EXE,
        Path(r"C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"),
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise unittest.SkipTest("no kova compiler binary found; set KOVA_BIN")


def compiler_env() -> dict[str, str]:
    env = dict(os.environ)
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    env["PYTHONUTF8"] = "1"
    env.pop("KOVA_NO_CACHE", None)
    return env


class SemanticDiffCallerImpact(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.summary = read_json(FIXTURES / "public-summary-v1.json")
        cls.index = read_json(FIXTURES / "workspace-index-v1.json")
        cls.stale = read_json(FIXTURES / "stale-index-v1.json")
        cls.support = read_json(FIXTURES / "support-window-v1.json")
        cls.diffs = {
            name: read_json(FIXTURES / f"diff-{name}.json")
            for name in ("param-rename", "passing-mode", "role-swap", "unique-field", "copy-array")
        }
        cls.kova = resolve_kova()

    def impact(self, diff: dict, index: dict | None = None) -> dict:
        return IMPACT.build_impact_report(
            diff, self.summary, index or self.index, self.support
        )

    def declaration(self, report: dict, symbol: str) -> dict:
        for row in report["declarations"]:
            if row["symbol"] == symbol:
                return row
        self.fail(f"missing declaration {symbol}: {report}")

    def test_definite_potential_and_unknown_are_distinct(self) -> None:
        report = self.impact(self.diffs["passing-mode"])
        row = self.declaration(report, "payments.poll")
        self.assertEqual(row["impact"], IMPACT.DEFINITE, row)
        # Direct call site and the re-export alias are both located.
        paths = {(site["via"], site["file"]) for site in row["call_sites"]}
        self.assertIn(("direct", "packages/orders/src/lib.kova"), paths, row)
        self.assertIn(("reexport", "packages/facade/src/lib.kova"), paths, row)
        # The unresolved billing site is retained, never dropped.
        self.assertEqual(len(row["unresolved_call_sites"]), 1, row)

        review = self.impact(self.diffs["unique-field"])
        row = self.declaration(review, "payments.Row")
        self.assertEqual(row["impact"], IMPACT.POTENTIAL, row)
        self.assertIn("review", row["basis"])

    def test_stale_index_never_reports_zero_impact(self) -> None:
        report = self.impact(self.diffs["passing-mode"], self.stale)
        row = self.declaration(report, "payments.poll")
        self.assertEqual(row["impact"], IMPACT.UNKNOWN, row)
        self.assertIn("stale", " ".join(row["notes"]).lower())
        self.assertEqual(report["status"], "PARTIAL")
        self.assertGreaterEqual(report["counts"][IMPACT.UNKNOWN], 1)
        self.assertEqual(report["counts"][IMPACT.DEFINITE], 0, report)
        # The missing dependency is attributed to the caller it orphans.
        orphan = self.declaration(report, "orders.create")
        self.assertEqual(orphan["impact"], IMPACT.UNKNOWN)
        self.assertIn("missing dependency", " ".join(orphan["notes"]), report)

    def test_missing_dependency_representations(self) -> None:
        for dep in ("missing", {"name": "missing", "users": ["consumer.call"]}):
            with self.subTest(dep=dep):
                index = {**self.index, "missing_dependencies": [dep]}
                report = self.impact(self.diffs["unique-field"], index)
                self.assertEqual(report["status"], "PARTIAL")
                row = self.declaration(report, "payments.Row")
                self.assertEqual(row["impact"], IMPACT.UNKNOWN)
                self.assertIn("missing dependency `missing`", row["notes"])

    def test_alias_target_must_be_importable_and_canonical(self) -> None:
        rows = IMPACT.summary_symbols(self.summary)
        for change in ({"importable": False}, {"canonical_symbol": "other.poll"}, {"canonical_symbol": ""}):
            with self.subTest(change=change):
                altered = dict(rows)
                altered["payments.poll"] = {**rows["payments.poll"], **change}
                safe, _ = IMPACT.is_alias_rewrite_safe("payments.LegacyPoll", "payments.poll", altered)
                self.assertFalse(safe)

    def test_stale_compatible_is_not_silently_clean(self) -> None:
        report = self.impact(self.diffs["copy-array"], self.stale)
        row = self.declaration(report, "payments.Table")
        self.assertEqual(row["classification"], "derived_fact_change")
        self.assertEqual(row["impact"], IMPACT.UNKNOWN, row)
        self.assertNotEqual(report["status"], "CLEAN")

    def test_aliases_lookupable_but_not_rewritten_without_proof(self) -> None:
        report = self.impact(self.diffs["passing-mode"])
        row = self.declaration(report, "payments.poll")
        aliases = {alias["legacy_name"]: alias for alias in row["legacy_aliases"]}
        self.assertIn("payments.LegacyPoll", aliases)
        self.assertIn("payments.MaybeLegacyPoll", aliases)
        good = aliases["payments.LegacyPoll"]
        self.assertTrue(good["lookupable"])
        self.assertTrue(good["rewrite_allowed"], good)
        weak = aliases["payments.MaybeLegacyPoll"]
        self.assertTrue(weak["lookupable"])
        self.assertFalse(weak["rewrite_allowed"], weak)
        self.assertIn("proven equivalent", weak["rewrite_blocked_reason"])
        self.assertFalse(report["migration"]["auto_rewrite"])
        self.assertIn("never rewritten", report["migration"]["policy"])

    def test_r19_handoff_classifications(self) -> None:
        # Spelling-only rename still carries an incomparable classification,
        # but the caller impact must not be zero: the index cannot prove the
        # renamed declaration is the same symbol.
        rename = self.impact(self.diffs["param-rename"])
        row = self.declaration(rename, "payments.poll")
        self.assertEqual(row["classification"], "incomparable")
        self.assertIn(row["impact"], (IMPACT.POTENTIAL, IMPACT.UNKNOWN))
        self.assertIn("signature", row["changes"])

        # Passing-mode change is definite; a role swap is at least potential.
        mode = self.declaration(self.impact(self.diffs["passing-mode"]), "payments.poll")
        self.assertEqual(mode["impact"], IMPACT.DEFINITE)
        self.assertIn("precondition", mode["changes"])
        role = self.declaration(self.impact(self.diffs["role-swap"]), "payments.poll")
        self.assertEqual(role["impact"], IMPACT.DEFINITE)
        self.assertIn("semantics", role["changes"])

    def test_r25_unique_field_and_copy_array(self) -> None:
        unique = self.impact(self.diffs["unique-field"])
        row = self.declaration(unique, "payments.Row")
        self.assertIn("layout", row["changes"])
        self.assertEqual(row["impact"], IMPACT.POTENTIAL)
        # A cost-only hint never becomes a compatibility proof.
        copy = self.impact(self.diffs["copy-array"])
        table = self.declaration(copy, "payments.Table")
        self.assertEqual(table["classification"], "derived_fact_change")
        self.assertNotEqual(table["impact"], IMPACT.DEFINITE)
        self.assertNotIn("clone", json.dumps(copy).lower())

    def test_r25_sources_compile_and_show_the_real_transition(self) -> None:
        expected = {
            "unique_field_before": 15,
            "unique_field_after": 13,
            "copy_array_before": 20,
            "copy_array_after": 72,
        }
        for name, code in expected.items():
            with self.subTest(fixture=name):
                run = subprocess.run(
                    [str(self.kova), "run", str(R25 / f"{name}.kova"), "--obs=off"],
                    cwd=str(ROOT),
                    env=compiler_env(),
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        unique_before = self.snapshot_of("unique_field_before")
        unique_after = self.snapshot_of("unique_field_after")
        before_rows = {row["symbol"]: row for row in unique_before["symbols"]}
        after_rows = {row["symbol"]: row for row in unique_after["symbols"]}
        self.assertIn("r25_unique_before.Snapshot", before_rows)
        self.assertIn("r25_unique_after.Token", after_rows)
        self.assertNotIn("r25_unique_before.Token", before_rows)
        # Adding the non-Copy token made the whole struct non-Copy and unique;
        # that is exactly the post-assign read / capture-snapshot hazard.
        self.assertTrue(after_rows["r25_unique_after.Snapshot"]["contract"]["ownership"]["is_unique"])
        self.assertFalse(
            before_rows["r25_unique_before.Snapshot"]["contract"]["ownership"]["is_unique"]
        )
        copy_before = {row["symbol"]: row for row in self.snapshot_of("copy_array_before")["symbols"]}
        copy_after = {row["symbol"]: row for row in self.snapshot_of("copy_array_after")["symbols"]}
        self.assertIn("r25_copy_array_before.Table", copy_before)
        self.assertIn("r25_copy_array_after.Table", copy_after)

    def snapshot_of(self, name: str) -> dict:
        run = subprocess.run(
            [str(self.kova), "inspect", "api-surface", str(R25 / f"{name}.kova"), "--json"],
            cwd=str(ROOT),
            env=compiler_env(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return json.loads(run.stdout)

    def test_compilable_migration_example_and_legacy_name(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1910-migration-") as td:
            migration = Path(td) / "migration"
            shutil.copytree(MIGRATION, migration, ignore=shutil.ignore_patterns("target"))
            self.check_migration_example(migration)

    def check_migration_example(self, migration: Path) -> None:
        entry = migration / "packages" / "facade"
        check = subprocess.run(
            [str(self.kova), "run", str(entry), "--obs=off"],
            cwd=str(ROOT),
            env=compiler_env(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        # entry(41) = 42 and LegacyPoll(1) = 2, so the example exercises both
        # the migrated path and the legacy-name path in one process.
        self.assertEqual(check.returncode, 44, check.stdout + check.stderr)
        surface = subprocess.run(
            [str(self.kova), "inspect", "api-surface", str(migration), "--json"],
            cwd=str(migration),
            env=compiler_env(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(surface.returncode, 0, surface.stdout + surface.stderr)
        symbols = {row["symbol"] for row in json.loads(surface.stdout)["symbols"]}
        self.assertIn("payments.poll", symbols)
        self.assertIn("facade.entry", symbols)
        legacy = subprocess.run(
            [str(self.kova), "query", "LegacyPoll", "--workspace", "--json"],
            cwd=str(migration),
            env=compiler_env(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(legacy.returncode, 0, legacy.stdout + legacy.stderr)
        rows = json.loads(legacy.stdout)["results"]
        self.assertTrue(any(row["symbol"] == "facade.LegacyPoll" for row in rows), rows)

    def test_migration_states_support_window_and_rollback(self) -> None:
        report = self.impact(self.diffs["passing-mode"])
        self.assertIn("window", report["migration"]["support_window"])
        self.assertIn("rollback", report["migration"]["support_window"])
        self.assertTrue(report["rollback"]["required"])
        self.assertIn("workspace_query.index", " ".join(report["rollback"]["steps"]))

    def test_cli_contract(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1910-") as td:
            work = Path(td)
            args = [
                sys.executable, "-B", str(TOOL),
                "--diff", str(FIXTURES / "diff-passing-mode.json"),
                "--summary", str(FIXTURES / "public-summary-v1.json"),
                "--index", str(FIXTURES / "workspace-index-v1.json"),
                "--support-window", str(FIXTURES / "support-window-v1.json"),
            ]
            ok = subprocess.run(
                args,
                cwd=str(ROOT),
                env=compiler_env(),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            report = json.loads(ok.stdout)
            self.assertEqual(report["schema"], IMPACT.IMPACT_SCHEMA)
            self.assertEqual(report["ticket"], "KOV-1910")
            strict = subprocess.run(
                args + ["--strict"],
                cwd=str(ROOT),
                env=compiler_env(),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(strict.returncode, 1)
            for name in ("unique-field", "param-rename"):
                with self.subTest(name=name):
                    args[args.index("--diff") + 1] = str(FIXTURES / f"diff-{name}.json")
                    strict = subprocess.run(args + ["--strict"], cwd=str(ROOT), env=compiler_env(),
                                            capture_output=True, text=True, timeout=60)
                    self.assertEqual(strict.returncode, 1, strict.stdout + strict.stderr)
                    self.assertEqual(json.loads(strict.stdout)["status"], "IMPACTED")

    def test_no_auto_rewrite_and_unknown_never_zero(self) -> None:
        for name in ("param-rename", "passing-mode", "role-swap", "unique-field", "copy-array"):
            report = self.impact(self.diffs[name])
            self.assertFalse(report["migration"]["auto_rewrite"], name)
            for row in report["declarations"]:
                if row["classification"] not in ("compatible", "derived_fact_change"):
                    self.assertNotEqual(row["impact"], "compatible", (name, row))
                    self.assertNotIn(row["impact"], ("0", "none"), (name, row))


if __name__ == "__main__":
    unittest.main()
