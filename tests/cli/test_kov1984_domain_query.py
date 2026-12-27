"""Public construction metadata in the live and workspace v3 query paths."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ["KOVA_BIN"]).resolve()
PILOT = ROOT / "tests/cli/first-party-newtype-derive-pilot/newtype.kova"

PROVIDER = """package app.domain

pub enum DomainError { Invalid }
@pure
@no_suspend
fn private_predicate(value: i64) -> bool { return value >= 0 && value <= 100 }

@invariant(private_predicate(self.hidden_field))
pub struct Percentage {
    hidden_field: i64 = 615284,
    pub label: i64 = 42,
}

impl Percentage {
    pub fn try_new(value: i64) -> Result[Percentage, DomainError] {
        if !private_predicate(value) { return Err(DomainError.Invalid) }
        return Ok(Percentage { hidden_field: value })
    }
    fn private_bypass(value: i64) -> Percentage { return Percentage { hidden_field: value } }
    pub fn from_trusted(value: i64) -> Percentage {
        unsafe {
            @trusted_premise(private_predicate(value), "internal promise reason")
        }
        return Percentage { hidden_field: value }
    }
}

pub struct HiddenCtor { field: i64 }
impl HiddenCtor {
    fn try_new(value: i64) -> Result[HiddenCtor, DomainError] {
        return Ok(HiddenCtor { field: value })
    }
}
"""


class DomainQuery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n', encoding="utf-8")
        self.provider = self.root / "src/domain/lib.kova"
        self.provider.parent.mkdir(parents=True)
        self.provider.write_text(PROVIDER, encoding="utf-8")
        self.consumer = self.root / "src/main.kova"
        self.consumer.write_text("package app.main\nimport domain.{Percentage}\n", encoding="utf-8")

    def query(self, name, *args):
        result = subprocess.run(
            [BIN, "query", name, *args, "--json"],
            cwd=self.root, capture_output=True, encoding="utf-8", timeout=90,
            env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std")),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def test_live_and_workspace_hide_implementation_and_separate_origins(self):
        for args in (("--file", str(self.consumer)), ("--workspace", "--semantic"), ("--workspace", "--schema=3")):
            with self.subTest(args=args):
                payload = self.query("app.domain.Percentage", *args)
                row = payload["results"][0]
                construction = row["construction"]
                self.assertEqual(construction["nominal_identity"], "app.domain.Percentage")
                self.assertEqual(construction["visibility"], "pub")
                self.assertEqual(construction["recommended_constructor"], "app.domain.Percentage.try_new")
                self.assertEqual(construction["error_type"], "DomainError")
                self.assertEqual(construction["predicate_provenance"]["kind"], "declared_invariant")
                self.assertEqual(construction["proof_status"], "unknown")
                self.assertIn("constructor_proof", construction["coverage_gaps"])
                checked, = construction["checked_constructors"]
                self.assertEqual(checked["construction_origin"], "handwritten")
                self.assertEqual(checked["visibility"], "pub")
                self.assertIn("pub fn try_new", PROVIDER.splitlines()[checked["location"]["line"] - 1])
                self.assertTrue(checked["location"]["file"].endswith("src/domain/lib.kova"))
                if "--workspace" in args:
                    self.assertEqual(checked["location"]["file"], "src/domain/lib.kova")
                defaults = construction["defaults"]
                self.assertIn({"visibility": "private", "construction_origin": "field_default"}, defaults)
                self.assertIn({"visibility": "pub", "construction_origin": "field_default", "field": "label"}, defaults)
                promise, = construction["trusted_promises"]
                self.assertEqual(promise["symbol"], "app.domain.Percentage.from_trusted")
                self.assertEqual(promise["construction_origin"], "trusted_premise")
                self.assertEqual(promise["visibility"], "pub")
                serialized = json.dumps(row)
                for private in ("615284", "hidden_field", "private_predicate", "private_bypass",
                                "internal promise reason"):
                    self.assertNotIn(private, serialized)

    def test_handwritten_and_derived_locations_and_unknown_predicate(self):
        for name, origin in (("HandId", "handwritten"), ("UserId", "derived")):
            with self.subTest(name=name):
                row = self.query(name, "--file", str(PILOT))["results"][0]
                construction = row["construction"]
                ctor, = construction["infallible_constructors"]
                self.assertEqual(ctor["construction_origin"], origin)
                self.assertTrue(ctor["location"]["file"].endswith("newtype.kova"))
                lines = PILOT.read_text(encoding="utf-8").splitlines()
                line = ctor["location"]["line"] - 1
                if origin == "handwritten":
                    self.assertIn("fn new", lines[line])
                else:
                    self.assertIn("struct UserId", "\n".join(lines[line:line + 2]))
                self.assertEqual(construction["predicate_provenance"]["kind"], "unknown")
                self.assertEqual(construction["proof_status"], "unknown")

        checked = self.query("HandPositiveAmount", "--file", str(PILOT))["construction"]
        self.assertEqual(checked["predicate_provenance"]["kind"], "unknown")
        self.assertEqual(checked["checked_constructors"][0]["error_type"], "CorrespondenceError")

    def test_cache_refresh_replaces_removed_constructor_and_keeps_legacy_row(self):
        args = ("--workspace", "--schema=3")
        old = self.query("Percentage", *args)
        again = self.query("Percentage", *args)
        self.assertEqual(old["schema_version"], 3)
        old_construction = old["results"][0]["construction"]
        self.assertEqual(old_construction, again["results"][0]["construction"])
        legacy = self.query("Percentage", "--workspace")
        self.assertEqual(legacy["schema_version"], 2)
        self.assertEqual(legacy["results"][0]["symbol"], old["results"][0]["symbol"])
        self.assertNotIn("construction", legacy["results"][0])

        index = self.root / "target/.kova/workspace_query.index"
        previous = index.read_bytes().replace(b"query-v3-workspace-construction-1-", b"query-v3-workspace-", 1)
        index.write_bytes(previous)
        self.assertEqual(self.query("Percentage", *args)["results"][0]["construction"], old_construction)
        self.assertIn(b"query-v3-workspace-construction-1-", index.read_bytes())
        index.write_bytes(index.read_bytes()[:-1])
        self.assertEqual(self.query("Percentage", *args)["results"][0]["construction"], old_construction)

        # Same-length edit must invalidate a cached recommendation.
        self.provider.write_text(PROVIDER.replace("pub fn try_new", "pub fn try_old"), encoding="utf-8")
        refreshed = self.query("Percentage", *args)["results"][0]["construction"]
        self.assertEqual(refreshed["recommended_constructor"], "unknown")
        self.assertEqual(refreshed["checked_constructors"], [])
        self.assertIn("public_constructor", refreshed["coverage_gaps"])

    def test_cross_package_private_constructor_is_not_recommended(self):
        for args in (("--file", str(self.consumer)), ("--workspace", "--semantic")):
            with self.subTest(args=args):
                construction = self.query("HiddenCtor", *args)["construction"]
                self.assertEqual(construction["recommended_constructor"], "unknown")
                self.assertEqual(construction["error_type"], "unknown")
                self.assertEqual(construction["checked_constructors"], [])
                self.assertEqual(construction["predicate_provenance"]["kind"], "unknown")
                self.assertFalse(self.query("HiddenCtor.try_new", *args)["found"])


if __name__ == "__main__":
    unittest.main()
