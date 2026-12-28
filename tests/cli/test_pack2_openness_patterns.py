"""KOV-2084/2085/2086/2088 openness, diagnostics, and pattern sign-off."""

from __future__ import annotations

import json
import unittest

from _pack2_harness import Pack2TestCase, assert_seed_compat, load_baseline


OPEN_ENUM = """Mod {
    name: "keys",
    version: "0.1.0",
}
"""

OPEN_SOURCE = """package keys

@open
pub enum Mode {
    Fast,
    Safe,
}
"""

CLOSED_SOURCE = """package keys

pub enum Mode {
    Fast,
    Safe,
}
"""

MATCH_SOURCE = """package consumer

import keys.{Mode}

fn score(mode: Mode) -> i64 {
    return match mode {
        .Fast => 1,
        .Safe => 2,
        _ => 3,
    }
}

fn main() -> i64 {
    return score(Mode.Fast) + score(Mode.Safe) + score(Mode.New)
}
"""


class OpennessPatternTests(Pack2TestCase):
    def test_openness_baseline_and_api_surface(self) -> None:
        baseline = load_baseline("openness_upgrade_checklist.json")
        self.assertEqual(baseline["schema"], "kova.pack2.openness_upgrade_checklist.v1")
        self.assertEqual(
            baseline["tickets"],
            ["KOV-2084", "KOV-2085", "KOV-2086", "KOV-2088"],
        )
        workspace = self.runner.path("workspace")
        manifest = workspace / "keys" / "mod.kova"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(OPEN_ENUM, encoding="utf-8")
        source = workspace / "keys" / "src" / "lib.kova"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(OPEN_SOURCE, encoding="utf-8")
        assert_seed_compat(OPEN_SOURCE)
        surface = self.runner._run(
            [self.runner.kova_bin, "inspect", "api-surface", str(workspace / "keys"), "--json"],
            timeout=20.0,
        )
        surface.assert_ok()
        document = surface.json()
        self.assertEqual(document["schema"], "kova.api-surface.v1")
        modes = [row for row in document["symbols"] if row["symbol"] == "keys.Mode"]
        self.assertEqual(len(modes), 1)
        self.assertEqual(modes[0]["openness"], "open")
        self.assertEqual(modes[0]["wildcard_required"], True)
        self.assertEqual(modes[0]["upgrade_hint"], "match on open enum requires _")

    def test_api_diff_narrowing_is_breaking(self) -> None:
        workspace = self.runner.path("diff-workspace")
        old = workspace / "old" / "keys.kova"
        new = workspace / "new" / "keys.kova"
        old.parent.mkdir(parents=True, exist_ok=True)
        new.parent.mkdir(parents=True, exist_ok=True)
        old.write_text(OPEN_SOURCE, encoding="utf-8")
        new.write_text(CLOSED_SOURCE, encoding="utf-8")
        report = self.runner.run_api_diff(old, new)
        self.assertEqual(report.returncode, 1, report.output[-4000:])
        document = report.json()
        self.assertEqual(document["compatible"], False)
        codes = [finding["code"] for finding in document["findings"]]
        self.assertIn("API_DIFF_OPENNESS_BREAK", codes)
        self.assertEqual(document["findings"][0]["message"], "public type narrowed to sealed")

    def test_open_match_without_wildcard_has_structured_hint(self) -> None:
        workspace = self.runner.path("check-workspace")
        source = workspace / "consumer.kova"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            """package consumer

enum Closed {
    Fast,
    Safe,
}

fn score(mode: Closed) -> i64 {
    return match mode {
        .Fast => 1,
    }
}

fn main() -> i64 {
    return score(Closed.Fast)
}
""",
            encoding="utf-8",
        )
        check = self.runner.run_check_json(source)
        self.assertNotEqual(check.returncode, 0, check.output[-4000:])
        report = check.json()
        diagnostics = report["targets"][0]["diagnostics"]
        self.assertTrue(diagnostics)
        match = next(item for item in diagnostics if item["code"] == "E0846")
        self.assertIn("non-exhaustive match", match["message"])
        self.assertIn("Safe", match["message"])

    def test_pattern_or_and_rest_forms(self) -> None:
        source = self.runner.write(
            "patterns.kova",
            """package patterns

import std.validate.{val_i64_str}

struct Point {
    pub x: i64,
    pub y: i64,
}

enum Flag {
    On,
    Off,
}

fn main() {
    let point = Point { x: 3, y: 4 }
    match point {
        Point { x, .. } => print(val_i64_str(x)),
    }
    match Flag.On {
        .On | .Off => print(" ok"),
    }
    let value = 2
    match value {
        1 => print(" bad"),
        2 if true => print(" guarded"),
        _ => print(" bad"),
    }
    print("\\n")
}
""",
        )
        result = self.runner.compile_and_run(source, timeout=20.0)
        self.assertEqual(result.returncode, 0, result.output[-4000:])
        self.assertEqual(result.stdout.strip(), "3 ok guarded")


if __name__ == "__main__":
    unittest.main()
