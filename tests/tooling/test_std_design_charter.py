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
        manifest = json.loads((ROOT / "contracts/std_core_manifest.json").read_text())
        packages = manifest["packages"]
        self.assertEqual(packages["x.config_core"]["tier"], "MOVE_TO_X")
        self.assertEqual(manifest["known_scc_cycles"], [])
        internal = {name for name, row in packages.items() if row.get("visibility") == "internal"}
        self.assertEqual(internal, {"std.sys", "std.internal", "std.contracts", "std.recipes"})
        experimental = set()
        for source in (ROOT / "std").rglob("*.kova"):
            experimental.update(re.findall(
                r"^@experimental\(.*\)\s+package (std\.\w+)(?:\.\w+)*$", source.read_text(), re.M))
        expected = {}
        for name, row in packages.items():
            expected.setdefault(row["tier"], set()).add(name)
        self.assertEqual(expected["STD_EXPERIMENTAL"], experimental)
        self.assertEqual(expected["INTERNAL_ONLY"], internal)
        rows = table("Tier")
        self.assertCountEqual([row[0] for row in rows], expected.keys())
        counts = {"TIER1_FREEZE": 24, "STD_EXPERIMENTAL": 15,
                  "MOVE_TO_X": 18, "INTERNAL_ONLY": 4}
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
            "IndexMap": ("index_map", "insert_reserved", "CapacityRejected[MapEntryView[K, V]]"),
            "Deque": ("deque_heap", "push_back_reserved", "CapacityRejected[T]"),
            "SlotMap": ("slotmap", "insert_reserved", "CapacityRejected[T]"),
            "PriorityQueue": ("priority", "push_reserved", "CapacityRejected[PriorityItem[T]]"),
            "ArrayVec": ("array_vec", "push", "CapacityRejected[T]"),
            "SmallVec": ("small_vec", "push_reserved", "CapacityRejected[T]"),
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
                drop = re.search(rf"^impl(?:\[[^\n]*?\])? Drop for {name}\b.*?^}}", source, re.M | re.S)
                self.assertIsNotNone(drop)
                self.assertIn("fn drop(move self) -> void", drop.group())
                self.assertNotIn("destroy", methods)
                self.assertNotIn("release", methods)
                self.assertNotIn("dispose", methods)
                for verb, argument in (("reserve", "additional"), ("reserve_total", "capacity")):
                    signature = f"mut self, {argument}: usize) -> "
                    self.assertTrue(methods[verb].startswith(signature + "void"))
                    self.assertTrue(methods["try_" + verb].startswith(signature + "Result[void,"))
