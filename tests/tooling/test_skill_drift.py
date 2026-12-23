from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_skill_drift.py"
SPEC = importlib.util.spec_from_file_location("check_skill_drift", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
CHECKER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECKER)


class SkillDriftTests(unittest.TestCase):
    def write_fixture(self, skill: str, source: str) -> tuple[Path, Path, tempfile.TemporaryDirectory[str]]:
        temporary_directory = tempfile.TemporaryDirectory()
        root = Path(temporary_directory.name)
        skill_path = root / "SKILL.md"
        std_path = root / "std"
        (std_path / "demo").mkdir(parents=True)
        skill_path.write_text(skill, encoding="utf-8")
        (std_path / "demo" / "demo.kova").write_text(source, encoding="utf-8")
        return skill_path, std_path, temporary_directory

    def test_repository_skill_has_no_drift(self) -> None:
        self.assertEqual(CHECKER.validate(), [])

    def test_matches_package_free_function_and_impl_method(self) -> None:
        skill = """## Core APIs
- `std.demo.make(value: i64) -> Thing`
- `std.demo.Thing.read(self) -> i64`
## Write vs Not
| Write | Not |
| --- | --- |
| `std.demo.make(...)` | `std.demo.missing(...)` |
"""
        source = """package std.demo
pub struct Thing {}
pub fn make(value: i64) -> Thing { return Thing {} }
impl Thing {
    pub fn read(self) -> i64 { return 1 }
}
"""
        skill_path, std_path, temporary_directory = self.write_fixture(skill, source)
        self.addCleanup(temporary_directory.cleanup)
        self.assertEqual(CHECKER.validate(skill_path, std_path), [])

    def test_reports_missing_positive_api_and_banned_positive(self) -> None:
        skill = """## Core APIs
- `std.demo.missing() -> void`
- `std.demo.bad() -> void`
## Write vs Not
| Write | Not |
| --- | --- |
| `std.demo.ok(...)` | `std.demo.bad() -> void` |
"""
        source = "package std.demo\npub fn ok() -> void { }\n"
        skill_path, std_path, temporary_directory = self.write_fixture(skill, source)
        self.addCleanup(temporary_directory.cleanup)
        errors = CHECKER.validate(skill_path, std_path)
        self.assertIn("documented API is absent from std: std.demo.missing() -> void", errors)
        self.assertIn("banned form is also recommended as a positive API: std.demo.bad() -> void", errors)

    def test_private_function_cannot_satisfy_documented_api(self) -> None:
        skill = """## Core APIs
- `std.demo.hidden() -> void`
"""
        source = "package std.demo\nfn hidden() -> void { }\n"
        skill_path, std_path, temporary_directory = self.write_fixture(skill, source)
        self.addCleanup(temporary_directory.cleanup)
        self.assertEqual(
            CHECKER.validate(skill_path, std_path),
            ["documented API is absent from std: std.demo.hidden() -> void"],
        )


if __name__ == "__main__":
    unittest.main()
