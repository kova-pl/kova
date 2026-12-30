from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]


class PythonInventoryTest(unittest.TestCase):
    def test_inventory_matches_scripts(self):
        scripts = ROOT / "scripts"
        expected = [p.relative_to(scripts).as_posix() for p in scripts.rglob("*.py")
                    if not p.name.startswith("test_")]
        status = (ROOT / "docs/tooling/python-removal-status.md").read_text(encoding="utf-8")
        entries = [name for line in status.splitlines() if line.startswith("| ")
                   for name in re.findall(r"`([^`]+\.py)`", line.split("|")[1])]
        self.assertCountEqual(entries, expected)


if __name__ == "__main__":
    unittest.main()
