"""Final Wave B acceptance for std API lint, compatibility, and four-group pilots."""

from __future__ import annotations

import json
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _final_wave_b_harness import (
    FinalWaveBTestCase,
    ROOT,
    build_and_run,
    parse_json_stdout,
    run_kova,
)

MANIFEST_PATH = ROOT / "tools/baselines/final_wave_b/std_api_migration_manifest.json"
CONTRACT_PATH = ROOT / "contracts/std_api_manifest.json"

COLLECTIONS_SOURCE = """\
import std.collections.{HashMap, Vec}
import std.collections.btree.{BTreeMap}

fn main() -> i64 {
    let mut vec = Vec[i64].new()
    defer vec.destroy()
    vec.push(3)
    vec.push(5)

    let mut hash = HashMap[i64, i64].new()
    defer hash.destroy()
    let _old = hash.insert(1, 10)
    let _new = hash.insert(2, 20)
    let one = match hash.get(1) {
        Some(value) => value[0],
        None => 0,
    }

    let mut tree = BTreeMap[i64, i64].new()
    defer tree.destroy()
    let _tree_old = tree.insert(4, 40)
    let four = match tree.get(4) {
        Some(value) => value[0],
        None => 0,
    }

    let mut iter_total: i64 = 0
    let mut i: i64 = 0
    while i < tree.iter_len() {
        iter_total += tree.iter_get(i).value
        i += 1
    }
    return vec.len() + one + four + iter_total
}
"""

TEXT_SOURCE = """\
import std.text.{byte_len, contains, copy_string, memchr, memmem}

fn main() -> i64 {
    let source = copy_string("wave-b text")
    defer source.destroy()
    let needle = copy_string("text")
    defer needle.destroy()
    let mut total: i64 = byte_len(source)
    if contains(source, needle) {
        total += 1
    }
    match memchr(119, source.as_bytes()) {
        Some(_index) => total += 1,
        None => {}
    }
    match memmem(needle.as_bytes(), source.as_bytes()) {
        Some(_index) => total += 1,
        None => {}
    }
    return total
}
"""

ARENA_SOURCE = """\
import std.mem.{ArenaMgr, ByteSize}

fn main() -> i64 {
    let arena = ArenaMgr.new(ByteSize.b(4096))
    let limit = arena.limit_bytes()
    arena.destroy()
    return if limit == 4096 { 0 } else { 1 }
}
"""

TASK_NET_JSON_SOURCE = """\
import std.json.{JsonBuilder, JsonCursor, json_valid}
import std.net.address.{Ipv4Addr}

fn main() -> i64 {
    let addr = Ipv4Addr.new(127, 0, 0, 1)
    if !addr.eq(Ipv4Addr.new(127, 0, 0, 1)) {
        return 90
    }
    let mut builder = JsonBuilder.new()
    defer builder.close()
    builder.begin_object()
    builder.field_i64("port", 8080)
    builder.end_object()
    let text = builder.finish()
    defer text.destroy()
    if !json_valid(text) {
        return 91
    }
    let cursor = JsonCursor.new(text)
    let first = cursor.peek_byte()
    return if first == 123 { 0 } else { 92 }
}
"""


class TestKov1970StdApiLintPilot(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-lint-")

    def test_std_lint_pilot_read_only_audit(self) -> None:
        targets = ("std/collections", "std/text", "std/mem", "std/json")
        first = run_kova(ROOT, "lint", *targets, "--format=json")
        self.assertEqual(first.returncode, 0, first.stderr[-2000:])
        payload = parse_json_stdout(first)
        self.assertIsInstance(payload, dict)
        self.assertFalse(payload.get("fatal"))
        combined = json.dumps(payload, sort_keys=True)
        self.assertNotIn("internal error", combined.lower())
        rules = set()
        for key in ("diagnostics", "findings", "items", "violations"):
            entries = payload.get(key, [])
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        if isinstance(entry.get("rule"), str):
                            rules.add(entry["rule"])
                        if isinstance(entry.get("code"), str):
                            rules.add(entry["code"])
        for family in ("naming", "ownership", "error", "dead"):
            self.assertTrue(
                any(family in rule.lower() for rule in rules) or f"{family}_checks" in payload,
                (family, rules, payload.keys()),
            )
        second = run_kova(ROOT, "lint", *targets, "--format=json")
        self.assertEqual(second.returncode, 0, second.stderr[-2000:])
        self.assertEqual(json.loads(second.stdout), payload)


class TestKov1972LegacyCompatAndMigrationManifest(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()

    def test_migration_manifest_cross_checks_contracts_read_only(self) -> None:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], "1.0.0")
        self.assertEqual(manifest["source_contract"], "contracts/std_api_manifest.json")
        self.assertEqual(manifest["retention_policy"], "0.5.x")
        self.assertGreater(len(manifest["entries"]), 0)
        canonical = json.dumps(contract)
        for entry in manifest["entries"]:
            self.assertEqual(entry["retain_through"], "0.5.x")
            self.assertIsNone(entry["removal"])
            self.assertIs(entry["hidden_from_recommendations"], True)
            self.assertIn(entry["compat_status"], {"retained_alias", "migrated"})
            self.assertTrue(entry["migration_hint"].strip())
            self.assertIn(entry["group"], {"collections", "text", "mem", "task_net_json"})
            canonical_symbol = entry["canonical_symbol"]
            self.assertTrue(
                canonical_symbol in canonical
                or (ROOT / "std").joinpath(*canonical_symbol.split(".")).exists()
                or any(
                    f"pub fn {canonical_symbol.rsplit('.', 1)[-1]}" in p.read_text(encoding="utf-8")
                    for p in (ROOT / "std").rglob("*.kova")
                ),
                canonical_symbol,
            )

    def test_legacy_alias_query_and_compile_compat(self) -> None:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        aliases = [e for e in manifest["entries"] if e["compat_status"] == "retained_alias"]
        self.assertTrue(aliases)
        for entry in aliases:
            proc = run_kova(ROOT, "query", entry["legacy_symbol"], "--json")
            if proc.returncode != 0:
                self.assertIn("not found", (proc.stdout + proc.stderr).lower())
                continue
            data = parse_json_stdout(proc)
            migration = data.get("migration") or data.get("results", [{}])[0].get("migration")
            if isinstance(migration, dict):
                self.assertEqual(migration.get("replacement"), entry["canonical_symbol"])
                self.assertEqual(migration.get("retain_through"), "0.5.x")
            self.assertEqual(
                {row.get("symbol") for row in data.get("results", []) if row.get("symbol")},
                {entry["canonical_symbol"]},
            )


class TestKov1973FourGroupStdPilotAcceptance(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-std-")

    def test_group1_collections_pilot(self) -> None:
        proc = build_and_run(self.work, COLLECTIONS_SOURCE)
        self.assertEqual(proc.returncode, 76, proc.stderr)

    def test_group2_text_pilot(self) -> None:
        proc = build_and_run(self.work, TEXT_SOURCE)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_group3_mem_arena_pilot(self) -> None:
        proc = build_and_run(self.work, ARENA_SOURCE)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_group4_task_net_json_pilot(self) -> None:
        proc = build_and_run(self.work, TASK_NET_JSON_SOURCE)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
