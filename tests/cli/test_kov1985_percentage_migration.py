"""KOV-1985 replay, DTO compatibility and RFC-0059 input classification."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parent
ROOT = CLI.parents[1]
HERE = CLI / "percentage-migration"
ORDER = ROOT / "examples/order_refund"
FIXTURE = json.loads((HERE / "replay.v1.json").read_text())
sys.path[:0] = [str(ROOT / "tools/baselines/substitutability-semantic-diff"),
                str(CLI / "substitutability-semantic-diff/fixtures")]
try:
    from classify import classify_pair
    from gen_fixtures import decl, snap
finally:
    del sys.path[:2]


def snapshot(limit):
    return snap(decl(
        symbol="domain.Percentage.try_new",
        signature="pub fn try_new(value: i64) -> Result[Percentage, MigrationError]",
        params=[{"name": "value", "type": "i64", "mode": "copy"}],
        nominal={"name": "Percentage",
                 "layout": {"size": 8, "align": 8, "fields": ["value"]},
                 "input": {"accepts": f"0 <= value <= {limit}"}},
    ))


def expect(call, outcome):
    if isinstance(outcome, str):
        success = "false"
        failure = f"err == MigrationError.{outcome}"
    elif isinstance(outcome, list):
        success = f"item.version == {outcome[0]} && item.value == {outcome[1]}"
        failure = "false"
    else:
        success = f"item.value == {outcome}"
        failure = "false"
    return f"""    match {call} {{
        Ok(item) => {{ assert({success}) }},
        Err(err) => {{ assert({failure}) }},
    }}"""


class PercentageMigration(unittest.TestCase):
    def run_program(self, program):
        kova = os.environ.get("KOVA_BIN", ROOT / "build/kova")
        env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"))
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "main.kova"
            source.write_text(program)
            for command in (["check"], ["run", "--opt=0"]):
                subprocess.run([kova, *command, source], env=env, check=True)

    def test_same_layout_breaking_input(self):
        bounds = FIXTURE["bounds"]
        self.assertEqual(bounds, {"1": 100, "2": 90})
        before, after = snapshot(bounds["1"]), snapshot(bounds["2"])
        result, = classify_pair(before, after)["declarations"]
        self.assertEqual(result["classification"], "breaking")
        self.assertIn({"relation": "input", "classification": "breaking",
                       "reason": "input domain tightened",
                       "before": "0 <= value <= 100", "after": "0 <= value <= 90"},
                      result["changes"])

    def test_replay(self):
        self.assertEqual(FIXTURE["schema"], "kova.percentage.replay.v1")
        source, marker, _ = (HERE / "migration.kova").read_text().partition("pub fn main() -> i64 {")
        self.assertTrue(marker)
        program = [source, marker]
        cases = FIXTURE["cases"]
        self.assertTrue({(1, n) for n in (-1, 0, 47, 90, 91, 95, 100, 101)}
                        | {(2, -1), (2, 0), (2, 90), (2, 95), (3, 47)}
                        <= {tuple(row["event"]) for row in cases})
        for i, row in enumerate(cases):
            version, value = row["event"]
            event = f"PercentageEvent {{ version: {version}, value: {value} }}"
            program.append(expect(f"read_current({event})", row["read"]))
            if version != 1:
                program.append(expect(f"decode_legacy({event})", "UnknownVersion"))
                continue
            if not 0 <= value <= 100:
                self.assertEqual(row["migration"], "InvalidInput")
                program.append(expect(f"decode_legacy({event})", "InvalidInput"))
                continue
            self.assertEqual(row["migration"], [2, value] if value <= 90 else "MigrationRejected")
            program.extend([
                f"    let old{i} = decode_legacy({event}) catch {{ return 1 }}",
                f"    let replay{i} = encode_legacy(old{i})",
                f"    assert(replay{i}.version == 1 && replay{i}.value == {value})",
                expect(f"migrate(old{i})", row["migration"]),
            ])
        self.run_program("\n".join(program + ["    return 0", "}"]))

    def test_existing_order_dto(self):
        model = (ORDER / "order.kova").read_text().replace(
            "package order_refund", """package order_refund
import std.validate.{ValidationErrors, is_valid_email}
import std.text.{contains}""", 1)
        self.run_program("\n".join([model, (ORDER / "dto.kova.in").read_text(),
                                   "pub fn main() -> i64 { dto_checks(); return 0 }"]))


if __name__ == "__main__":
    unittest.main()
