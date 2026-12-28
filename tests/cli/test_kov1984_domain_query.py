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
        current = index.read_bytes()
        self.assertIn(b"query-v3-workspace-origin-4-", current)
        previous = current.replace(b"query-v3-workspace-origin-4-", b"query-v3-workspace-origin-3-", 1)
        self.assertNotEqual(previous, current)
        index.write_bytes(previous)
        self.assertEqual(self.query("Percentage", *args)["results"][0]["construction"], old_construction)
        self.assertIn(b"query-v3-workspace-origin-4-", index.read_bytes())
        index.write_bytes(index.read_bytes()[:-1])
        self.assertEqual(self.query("Percentage", *args)["results"][0]["construction"], old_construction)

        # Same-length edit must invalidate a cached recommendation.
        self.provider.write_text(PROVIDER.replace("pub fn try_new", "pub fn try_old"), encoding="utf-8")
        refreshed = self.query("Percentage", *args)["results"][0]["construction"]
        self.assertEqual(refreshed["recommended_constructor"], "unknown")
        self.assertEqual(refreshed["checked_constructors"], [])
        self.assertIn("public_constructor", refreshed["coverage_gaps"])

    def test_compact_query_keeps_row_when_construction_exceeds_budget(self):
        fields = "".join(f"    pub default_field_{i:03}: i64 = 0,\n" for i in range(240))
        self.provider.write_text(PROVIDER + f"\npub struct WideDefaults {{\n{fields}}}\n", encoding="utf-8")

        payload = self.query("WideDefaults", "--workspace", "--schema=3")
        self.assertEqual(payload["schema_version"], 3)
        row, = payload["results"]
        self.assertEqual(row["symbol"], "app.domain.WideDefaults")
        self.assertEqual(row["signature"], "pub struct WideDefaults")
        self.assertNotIn("construction", row)
        complete = self.query("WideDefaults", "--workspace", "--semantic")
        self.assertEqual(len(complete["construction"]["defaults"]), 240)

    def test_nested_private_constructor_error_is_redacted(self):
        self.provider.write_text(PROVIDER + """
enum HiddenError { Rejected }
pub struct ErrWrap[T] { value: T }
pub struct Wrapped { value: i64 }
impl Wrapped {
    pub fn try_new(value: i64) -> Result[Wrapped, ErrWrap[Option[HiddenError]]] {
        if value < 0 { return Err(ErrWrap[Option[HiddenError]] { value: Some(HiddenError.Rejected) }) }
        return Ok(Wrapped { value: value })
    }
}
pub struct PublicWrapped { value: i64 }
impl PublicWrapped {
    pub fn try_new(value: i64) -> Result[PublicWrapped, ErrWrap[Option[DomainError]]] {
        if value < 0 { return Err(ErrWrap[Option[DomainError]] { value: Some(DomainError.Invalid) }) }
        return Ok(PublicWrapped { value: value })
    }
}
""", encoding="utf-8")
        for args in (("--file", str(self.consumer)), ("--workspace", "--semantic"), ("--workspace", "--schema=3")):
            with self.subTest(args=args):
                for name, expected in (("Wrapped", "unknown"), ("PublicWrapped", "ErrWrap[Option[DomainError]]")):
                    row, = self.query(name, *args)["results"]
                    construction = row["construction"]
                    self.assertEqual(construction["error_type"], expected)
                    self.assertEqual(construction["checked_constructors"][0]["error_type"], expected)
                    self.assertNotIn("HiddenError", json.dumps(row))

        owner_view = self.query("Wrapped", "--file", str(self.provider))["construction"]
        self.assertEqual(owner_view["error_type"], "ErrWrap[Option[HiddenError]]")

    def test_public_invariants_survive_public_query_views(self):
        self.provider.write_text(PROVIDER + """
pub const COUNT_MIN: i64 = 0
const HIDDEN_LIMIT: i64 = 5
type HiddenCount = i64
@pure
@no_suspend
pub fn public_check(value: i64) -> bool { return value >= 0 }

@invariant(self.count >= 0)
@invariant(public_check(count) && self.count >= COUNT_MIN)
@invariant(self.internal >= 0)
@invariant(private_predicate(self.count))
@invariant(self.count <= HIDDEN_LIMIT)
@invariant(builtin.size_of[HiddenCount]() > 0)
pub struct Counter { pub count: i64, internal: i64 }
impl Counter {
    pub fn read(self) -> i64 { return self.count }
}
""", encoding="utf-8")
        expected = ["self.count >= 0", "public_check(count) && self.count >= COUNT_MIN"]
        for args in (("--file", str(self.consumer)), ("--workspace", "--semantic")):
            for symbol in ("Counter", "Counter.read"):
                with self.subTest(args=args, symbol=symbol):
                    row, = self.query(symbol, *args)["results"]
                    self.assertEqual(row["contracts"]["public_guarantees"]["invariants"], expected)
                    serialized = json.dumps(row)
                    for private in ("self.internal", "private_predicate", "HIDDEN_LIMIT", "HiddenCount"):
                        self.assertNotIn(private, serialized)

        local = self.query("Counter", "--file", str(self.provider))["contracts"]["invariants"]
        self.assertEqual(len(local), 6)

    def test_each_trusted_premise_has_a_location(self):
        source = PROVIDER + """
pub struct Audited { value: i64 }
impl Audited {
    @trusted_premise(value >= 0, "header")
    pub fn new(value: i64) -> Audited {
        unsafe {
            @trusted_premise(value < 100, "first body premise")
            @trusted_premise(value != 42, "second body premise")
        }
        return Audited { value: value }
    }
    pub fn from_value(value: i64) -> Audited {
        unsafe {
            @trusted_premise(value >= 0, "third body premise")
            @trusted_premise(value < 100, "fourth body premise")
        }
        return Audited { value: value }
    }
}
"""
        self.provider.write_text(source, encoding="utf-8")
        auditors = {
            "app.domain.Audited.new": ("header", "first body premise", "second body premise"),
            "app.domain.Audited.from_value": ("third body premise", "fourth body premise"),
        }
        for args in (("--file", str(self.consumer)), ("--workspace", "--semantic")):
            with self.subTest(args=args):
                construction = self.query("Audited", *args)["construction"]
                promises = construction["trusted_promises"]
                self.assertEqual(len(promises), 5)
                self.assertEqual(construction["recommended_constructor"], "unknown")
                for symbol, labels in auditors.items():
                    sites = [p["location"] for p in promises if p["symbol"] == symbol]
                    self.assertTrue(all(s["file"].endswith("src/domain/lib.kova") for s in sites))
                    self.assertCountEqual(
                        [source.splitlines()[s["line"] - 1].split('"')[1] for s in sites], labels,
                    )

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
