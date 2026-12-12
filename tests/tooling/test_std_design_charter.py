"""Check the Option A projection and the B0 starting point for each B1 migration."""

import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
CHARTER = (ROOT / "docs/std-design-charter-v050.md").read_text()


def table(heading):
    body = CHARTER.split("| " + heading + " |", 1)[1].split("\n\n", 1)[0]
    return [[cell.strip() for cell in row.strip("|").split("|")]
            for row in body.splitlines()[2:]]


class CharterTests(unittest.TestCase):
    def test_manifest_cutover(self):
        packages = json.loads((ROOT / "contracts/std_core_manifest.json").read_text())["packages"]
        internal = {name for name, row in packages.items() if row.get("visibility") == "internal"}
        self.assertEqual(internal, {"std.sys", "std.internal", "std.contracts"})
        experimental = set()
        for source in (ROOT / "std").rglob("*.kova"):
            experimental.update(re.findall(
                r"^@experimental\(.*\)\s+package (std\.\w+)(?:\.\w+)*$", source.read_text(), re.M))
        removed = {"std.wasm", "std.web", "std.config", "std.extract"}
        moves = "archive cache csv decimal diag dotenv resilience schema semver validate".split()
        moved = {"std." + name for name in moves}
        existing = {"x.config", "x.yaml", "x.toml"}
        self.assertTrue(removed | moved | existing | experimental <= packages.keys())
        expected = {
            "TIER1_FREEZE": packages.keys() - internal - experimental - removed - moved - existing,
            "STD_EXPERIMENTAL": experimental,
            "MOVE_TO_X": existing | {"x." + name for name in moves},
            "INTERNAL_ONLY": internal,
        }
        rows = table("Tier")
        self.assertCountEqual([row[0] for row in rows], expected.keys())
        counts = {"TIER1_FREEZE": 23, "STD_EXPERIMENTAL": 12,
                  "MOVE_TO_X": 13, "INTERNAL_ONLY": 3}
        for tier, count, names in rows:
            with self.subTest(tier=tier):
                self.assertEqual(int(count), counts[tier])
                self.assertEqual(len(expected[tier]), int(count))
                self.assertCountEqual(names.split(", "), expected[tier])

    def test_container_audit(self):
        # Source file, insertion method and result payload.
        cases = {
            "Vec": ("vec", "try_push", "CapacityRejected[T]"),
            "Bytes": ("bytes", "push_byte", "BytesErr"),
            "HashMap": ("map", "insert_reserved", "CapacityRejected[MapEntryView[K, V]]"),
            "IndexMap": ("inline_vec/index_map", "insert_reserved", "CapacityRejected[MapEntryView[K, V]]"),
            "Deque": ("deque_heap", "push_back_reserved", "CapacityRejected[T]"),
            "SlotMap": ("slotmap", "insert_reserved", "CapacityRejected[T]"),
            "PriorityQueue": ("priority", "push_reserved", "CapacityRejected[PriorityItem[T]]"),
            "ArrayVec": ("inline_vec/array_vec", "push", "CapacityRejected[T]"),
            "SmallVec": ("inline_vec/small_vec", "push_reserved", "CapacityRejected[T]"),
            "RingBuf": ("ring_buf/ring_buf", "push", "CapacityRejected[T]"),
        }
        rows = table("Container")
        self.assertCountEqual([row[0] for row in rows], cases.keys())
        for name, _, ownership, _ in rows:
            with self.subTest(container=name):
                path, method, payload = cases[name]
                package = "bytes" if name == "Bytes" else "collections"
                source = (ROOT / "std" / package / (path + ".kova")).read_text()
                impl = re.search(rf"^impl(?:\[[^\n]*?\])? {name}\b.*?^}}", source, re.M | re.S)
                self.assertIsNotNone(impl)
                methods = dict(re.findall(r"^    pub fn (\w+)\(([^\n{]+)", impl.group(), re.M))
                self.assertIn(payload, methods[method])
                self.assertIn(method.split("_reserved")[0], ownership)
                self.assertRegex(source, rf"@unique\s+pub struct {name}\b")
                self.assertTrue(methods["new"].startswith(")"))
                self.assertTrue(methods["destroy"].startswith("move self)"))
                self.assertNotIn("release", methods)
                self.assertNotIn("dispose", methods)
                for verb, argument in (("reserve", "additional"), ("reserve_total", "capacity")):
                    signature = f"mut self, {argument}: usize) -> "
                    self.assertTrue(methods[verb].startswith(signature + "void"))
                    self.assertTrue(methods["try_" + verb].startswith(signature + "Result[void,"))
